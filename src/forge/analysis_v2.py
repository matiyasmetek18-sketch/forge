from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import itertools
import json
import math
from pathlib import Path
import random
import sqlite3
from statistics import fmean, median, stdev
import tomllib
import uuid

from forge import __version__
from forge.analysis import PILOT_WARNING, AnalysisMismatchError, _percentile, _relative_tokens
from forge.db import _ensure_schema, insert_analysis
from forge.task import InvalidConfigError


DEFAULT_RULE_V2_TOML = (
    'rule_version = "v2"\n'
    "min_effect_pp = 3.0\n"
    "max_token_increase_pct = 25.0\n"
    "max_task_drop_pp = 40.0\n"
    "max_crash_rate_pct = 5.0\n"
    "max_regression_rate_pct = 5.0\n"
    "max_tamper_rate_pct = 0.0\n"
    "min_tasks = 10\n"
    "min_trials_per_condition = 3\n"
)

KNOWN_STATUSES_V2 = {
    "passed",
    "failed",
    "regressed",
    "agent_error",
    "agent_timeout",
    "grader_error",
    "infra_error",
    "invalid_config",
}


@dataclass(frozen=True)
class RuleV2:
    sha256: str
    rule_version: str
    min_effect_pp: float
    max_token_increase_pct: float
    max_task_drop_pp: float
    max_crash_rate_pct: float
    max_regression_rate_pct: float
    max_tamper_rate_pct: float
    min_tasks: int
    min_trials_per_condition: int


def analysis_v2_code_sha256() -> str:
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def runtime_code_sha256() -> str:
    """Deterministic SHA-256 across all Forge runtime Python source modules."""
    package_dir = Path(__file__).resolve().parent
    hasher = hashlib.sha256()
    for path in sorted(package_dir.glob("*.py"), key=lambda item: item.name):
        hasher.update(path.name.encode("utf-8") + b"\0" + path.read_bytes() + b"\0")
    return hasher.hexdigest()


def load_rule_v2(path: Path | None) -> RuleV2:
    try:
        raw = path.read_bytes() if path is not None else DEFAULT_RULE_V2_TOML.encode("utf-8")
        data = tomllib.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise InvalidConfigError("cannot read valid UTF-8 rule TOML") from exc
    defaults = tomllib.loads(DEFAULT_RULE_V2_TOML)
    unknown = set(data) - set(defaults)
    if unknown:
        raise InvalidConfigError("unknown rule fields: " + ", ".join(sorted(unknown)))
    merged = defaults | data
    if merged["rule_version"] not in {"v1", "v2"}:
        raise InvalidConfigError("unsupported rule_version")
    for key in (
        "min_effect_pp",
        "max_token_increase_pct",
        "max_task_drop_pp",
        "max_crash_rate_pct",
        "max_regression_rate_pct",
        "max_tamper_rate_pct",
    ):
        value = merged[key]
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise InvalidConfigError(f"{key} must be a finite nonnegative number")
    for key in ("max_task_drop_pp", "max_crash_rate_pct", "max_regression_rate_pct", "max_tamper_rate_pct"):
        if merged[key] > 100:
            raise InvalidConfigError("percentage guardrails must not exceed 100")
    for key in ("min_tasks", "min_trials_per_condition"):
        if type(merged[key]) is not int or merged[key] < 1:
            raise InvalidConfigError(f"{key} must be a positive integer")
    return RuleV2(
        sha256=hashlib.sha256(raw).hexdigest(),
        rule_version=str(merged["rule_version"]),
        min_effect_pp=float(merged["min_effect_pp"]),
        max_token_increase_pct=float(merged["max_token_increase_pct"]),
        max_task_drop_pp=float(merged["max_task_drop_pp"]),
        max_crash_rate_pct=float(merged["max_crash_rate_pct"]),
        max_regression_rate_pct=float(merged["max_regression_rate_pct"]),
        max_tamper_rate_pct=float(merged["max_tamper_rate_pct"]),
        min_tasks=merged["min_tasks"],
        min_trials_per_condition=merged["min_trials_per_condition"],
    )


def _token_total(row: sqlite3.Row) -> int | None:
    if row["input_tokens"] is None or row["output_tokens"] is None:
        return None
    return row["input_tokens"] + row["output_tokens"]


def _patch_churn(row: sqlite3.Row) -> int | None:
    if row["lines_added"] is None or row["lines_deleted"] is None:
        return None
    return row["lines_added"] + row["lines_deleted"]


def _is_tampered(row: sqlite3.Row) -> bool:
    if row["tamper_detected"] is not None:
        return bool(row["tamper_detected"])
    raw = row["protected_paths_modified"]
    if not raw:
        return False
    try:
        parsed = json.loads(raw)
        return isinstance(parsed, list) and len(parsed) > 0
    except json.JSONDecodeError:
        return False


def _subtest_rate(row: sqlite3.Row) -> float | None:
    passed = row["subtests_passed"]
    total = row["subtests_total"]
    if passed is None or total is None or total <= 0:
        return None
    return passed / total


def _sign_flip_permutation_p(deltas: list[float], samples: int, seed: int) -> dict[str, object]:
    if not deltas:
        return {"method": None, "two_sided_p": None, "one_sided_positive_p": None, "permutations": 0}
    observed = fmean(deltas)
    if all(abs(d) <= 1e-15 for d in deltas):
        return {"method": "exact", "two_sided_p": 1.0, "one_sided_positive_p": 1.0, "permutations": 1}
    n = len(deltas)
    if n <= 14:
        total = 1 << n
        ge_two = 0
        ge_one = 0
        for signs in itertools.product((-1.0, 1.0), repeat=n):
            mean_val = sum(s * d for s, d in zip(signs, deltas)) / n
            if abs(mean_val) >= abs(observed) - 1e-15:
                ge_two += 1
            if mean_val >= observed - 1e-15:
                ge_one += 1
        return {
            "method": "exact",
            "two_sided_p": ge_two / total,
            "one_sided_positive_p": ge_one / total,
            "permutations": total,
        }
    rng = random.Random(seed + 1)
    ge_two = 0
    ge_one = 0
    for _ in range(samples):
        mean_val = sum((1.0 if rng.getrandbits(1) else -1.0) * d for d in deltas) / n
        if abs(mean_val) >= abs(observed) - 1e-15:
            ge_two += 1
        if mean_val >= observed - 1e-15:
            ge_one += 1
    return {
        "method": "monte_carlo",
        "two_sided_p": (ge_two + 1) / (samples + 1),
        "one_sided_positive_p": (ge_one + 1) / (samples + 1),
        "permutations": samples,
    }


def _wilcoxon_signed_rank(deltas: list[float]) -> dict[str, object]:
    """Compute Wilcoxon signed-rank statistic and p-value across non-zero task deltas."""
    nonzero = [d for d in deltas if abs(d) > 1e-15]
    n = len(nonzero)
    if n == 0:
        return {"n_nonzero": 0, "w_plus": 0.0, "w_minus": 0.0, "two_sided_p": 1.0 if deltas else None}
    indexed = sorted(enumerate(nonzero), key=lambda item: abs(item[1]))
    ranks = [0.0] * n
    tie_adj = 0.0
    i = 0
    while i < n:
        j = i + 1
        while j < n and abs(abs(indexed[j][1]) - abs(indexed[i][1])) <= 1e-15:
            j += 1
        avg_rank = (i + 1 + j) / 2.0
        for k in range(i, j):
            ranks[indexed[k][0]] = avg_rank
        t = j - i
        tie_adj += t * (t * t - 1)
        i = j

    w_plus = sum(rank for rank, d in zip(ranks, nonzero) if d > 0)
    w_minus = sum(rank for rank, d in zip(ranks, nonzero) if d < 0)
    if n <= 14:
        total = 1 << n
        extreme = 0
        observed = min(w_plus, w_minus)
        for mask in range(total):
            wp = sum(ranks[idx] for idx in range(n) if (mask >> idx) & 1)
            wm = (n * (n + 1) / 2.0) - wp
            if min(wp, wm) <= observed + 1e-12:
                extreme += 1
        p_val = extreme / total
    else:
        mean_w = n * (n + 1) / 4.0
        var_w = (n * (n + 1) * (2 * n + 1) - tie_adj / 2.0) / 24.0
        if var_w <= 0:
            p_val = 1.0
        else:
            z = (abs(w_plus - mean_w) - 0.5) / math.sqrt(var_w)
            z = max(0.0, z)
            p_val = math.erfc(z / math.sqrt(2.0))
    return {"n_nonzero": n, "w_plus": w_plus, "w_minus": w_minus, "two_sided_p": p_val}


def _bootstrap_metric_relative_ci(
    values_by_task: dict[str, dict[str, list[float]]],
    task_ids: list[str],
    samples: int,
    seed: int,
) -> tuple[float | None, float | None, int]:
    if not task_ids:
        return None, None, 0
    rng = random.Random(seed)
    changes: list[float] = []
    for _ in range(samples):
        sampled = [rng.choice(task_ids) for _ in task_ids]
        baseline = [v for task in sampled for v in values_by_task[task]["baseline"]]
        skill = [v for task in sampled for v in values_by_task[task]["skill"]]
        relative, _ = _relative_tokens(
            median(baseline) if baseline else None,
            median(skill) if skill else None,
        )
        if relative is not None:
            changes.append(relative)
    if not changes:
        return None, None, 0
    return _percentile(changes, 0.025), _percentile(changes, 0.975), len(changes)


def _bootstrap_task_deltas(deltas: list[float], samples: int, seed: int) -> tuple[float | None, float | None]:
    if not deltas:
        return None, None
    rng = random.Random(seed)
    boot = [fmean(rng.choice(deltas) for _ in deltas) * 100 for _ in range(samples)]
    return _percentile(boot, 0.025), _percentile(boot, 0.975)


def _telemetry_summary(rows: list[sqlite3.Row]) -> dict[str, object]:
    tokens = [_token_total(row) for row in rows]
    output_toks = [row["output_tokens"] for row in rows]
    cached_pairs = [
        (row["input_tokens"], row["cached_input_tokens"])
        for row in rows
        if row["input_tokens"] is not None and row["cached_input_tokens"] is not None and row["input_tokens"] > 0
    ]
    total_in = sum(inp for inp, _ in cached_pairs)
    total_cached = sum(c for _, c in cached_pairs)
    wall = [row["wall_seconds"] for row in rows]
    commands = [row["command_count"] for row in rows]
    churn = [_patch_churn(row) for row in rows]
    files = [row["files_modified"] for row in rows]
    return {
        "runs": len(rows),
        "median_tokens": median(v for v in tokens if v is not None) if any(v is not None for v in tokens) else None,
        "median_output_tokens": median(v for v in output_toks if v is not None) if any(v is not None for v in output_toks) else None,
        "cache_hit_rate_pct": (total_cached / total_in * 100) if total_in > 0 else None,
        "median_wall_seconds": median(v for v in wall if v is not None) if any(v is not None for v in wall) else None,
        "median_command_count": median(v for v in commands if v is not None) if any(v is not None for v in commands) else None,
        "median_patch_churn": median(v for v in churn if v is not None) if any(v is not None for v in churn) else None,
        "median_files_modified": median(v for v in files if v is not None) if any(v is not None for v in files) else None,
        "missing_tokens": sum(v is None for v in tokens),
        "missing_wall_seconds": sum(v is None for v in wall),
        "missing_command_count": sum(v is None for v in commands),
        "missing_patch_churn": sum(v is None for v in churn),
    }


def _read_data_v2(db_path: Path, experiment_id: str):
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        _ensure_schema(conn)
        experiment = conn.execute("SELECT * FROM experiments WHERE experiment_id=?", (experiment_id,)).fetchone()
        if experiment is None:
            raise InvalidConfigError(f"experiment not found: {experiment_id}")
        planned = conn.execute(
            """
            SELECT p.task_id, p.condition, p.trial, p.run_id, p.attempts,
                   r.status, r.input_tokens, r.cached_input_tokens, r.output_tokens, r.wall_seconds, r.command_count,
                   r.file_change_count, r.protected_paths_modified, r.task_family,
                   r.regression_status, r.regression_exit_code, r.subtests_passed, r.subtests_total,
                   r.files_modified, r.lines_added, r.lines_deleted, r.tamper_detected
            FROM experiment_runs AS p
            LEFT JOIN runs AS r ON r.run_id=p.run_id AND r.experiment_id=p.experiment_id
            WHERE p.experiment_id=? ORDER BY p.planned_position
            """,
            (experiment_id,),
        ).fetchall()
        if not planned:
            raise InvalidConfigError("experiment has no planned runs")
        attempts = conn.execute("SELECT run_id, status FROM runs WHERE experiment_id=?", (experiment_id,)).fetchall()
        stored = conn.execute(
            "SELECT * FROM analyses WHERE experiment_id=? AND phase='final' LIMIT 1", (experiment_id,)
        ).fetchone()
        freezes = conn.execute(
            "SELECT * FROM freezes WHERE manifest_sha256=? AND benchmark_hash=? AND skill_sha256 IS ?",
            (experiment["manifest_sha256"], experiment["benchmark_hash"], experiment["skill_sha256"]),
        ).fetchall()
    return experiment, planned, attempts, stored, freezes


def _compute_report_v2(
    experiment: sqlite3.Row,
    planned: list[sqlite3.Row],
    attempts: list[sqlite3.Row],
    rule: RuleV2,
    samples: int,
    seed: int,
    code_sha: str,
    baseline_condition: str = "baseline",
    treatment_condition: str = "skill",
) -> dict[str, object]:
    if baseline_condition == treatment_condition:
        raise InvalidConfigError("baseline and treatment conditions must differ")
    by_task: dict[str, dict[str, list[sqlite3.Row]]] = defaultdict(lambda: {"baseline": [], "skill": []})
    by_condition: dict[str, list[sqlite3.Row]] = {"baseline": [], "skill": []}
    status_counts: dict[str, Counter[str]] = {"baseline": Counter(), "skill": Counter()}
    final_infra = Counter()
    pending = 0
    linked_ids = set()
    all_planned_conditions = {row["condition"] for row in planned}
    if baseline_condition not in all_planned_conditions or treatment_condition not in all_planned_conditions:
        raise InvalidConfigError(f"experiment missing required conditions: {baseline_condition}, {treatment_condition}")

    for row in planned:
        raw_condition = row["condition"]
        if raw_condition == baseline_condition:
            condition = "baseline"
        elif raw_condition == treatment_condition:
            condition = "skill"
        else:
            continue
        by_task[row["task_id"]][condition].append(row)
        if row["run_id"] is None:
            pending += 1
            continue
        if row["status"] is None:
            raise InvalidConfigError("planned run links to a missing record")
        if row["status"] not in KNOWN_STATUSES_V2:
            raise InvalidConfigError(f"unknown run status: {row['status']}")
        linked_ids.add(row["run_id"])
        by_condition[condition].append(row)
        status_counts[condition][row["status"]] += 1
        if row["status"] == "infra_error":
            if row["attempts"] >= 2:
                final_infra[condition] += 1
            else:
                pending += 1

    task_rows: list[dict[str, object]] = []
    dropped: list[str] = []
    deltas: list[float] = []
    subtest_deltas: list[float] = []
    by_family: dict[str, list[dict[str, object]]] = defaultdict(list)

    for task_id in sorted(by_task):
        baseline = [r for r in by_task[task_id]["baseline"] if r["status"] is not None and r["status"] != "infra_error"]
        skill = [r for r in by_task[task_id]["skill"] if r["status"] is not None and r["status"] != "infra_error"]
        if not baseline or not skill:
            dropped.append(task_id)
            continue
        base_rate = sum(r["status"] == "passed" for r in baseline) / len(baseline)
        skill_rate = sum(r["status"] == "passed" for r in skill) / len(skill)
        delta = skill_rate - base_rate
        deltas.append(delta)

        base_sub = [rate for r in baseline if (rate := _subtest_rate(r)) is not None]
        skill_sub = [rate for r in skill if (rate := _subtest_rate(r)) is not None]
        base_sub_rate = fmean(base_sub) if base_sub else None
        skill_sub_rate = fmean(skill_sub) if skill_sub else None
        sub_delta = (skill_sub_rate - base_sub_rate) if (base_sub_rate is not None and skill_sub_rate is not None) else None
        if sub_delta is not None:
            subtest_deltas.append(sub_delta)

        family = next((r["task_family"] for r in baseline + skill if r["task_family"]), None) or "unspecified"
        entry = {
            "task_id": task_id,
            "family": family,
            "baseline_rate": base_rate,
            "skill_rate": skill_rate,
            "delta_pp": delta * 100,
            "baseline_valid": len(baseline),
            "skill_valid": len(skill),
            "baseline_subtest_rate": base_sub_rate,
            "skill_subtest_rate": skill_sub_rate,
            "subtest_delta_pp": sub_delta * 100 if sub_delta is not None else None,
        }
        task_rows.append(entry)
        by_family[family].append(entry)

    estimate = fmean(deltas) * 100 if deltas else None
    ci_lo, ci_hi = _bootstrap_task_deltas(deltas, samples, seed)
    permutation = _sign_flip_permutation_p(deltas, samples, seed)
    wilcoxon = _wilcoxon_signed_rank(deltas)
    win_tie_loss = {
        "skill_wins": sum(d > 1e-9 for d in deltas),
        "ties": sum(abs(d) <= 1e-9 for d in deltas),
        "baseline_wins": sum(d < -1e-9 for d in deltas),
    }

    subtest_estimate = fmean(subtest_deltas) * 100 if subtest_deltas else None
    subtest_ci_lo, subtest_ci_hi = _bootstrap_task_deltas(subtest_deltas, samples, seed + 2)

    telemetry = {condition: _telemetry_summary(rows) for condition, rows in by_condition.items()}
    task_ids = sorted(by_task)

    def collect_metric(extractor):
        return {
            tid: {
                cond: [float(v) for r in entries[cond] if r["run_id"] is not None if (v := extractor(r)) is not None]
                for cond in ("baseline", "skill")
            }
            for tid, entries in by_task.items()
        }

    relative_tokens, token_undefined = _relative_tokens(
        telemetry["baseline"]["median_tokens"], telemetry["skill"]["median_tokens"],
    )
    token_ci_lo, token_ci_hi, token_samples_used = _bootstrap_metric_relative_ci(
        collect_metric(_token_total), task_ids, samples, seed,
    )
    relative_wall, wall_undefined = _relative_tokens(
        telemetry["baseline"]["median_wall_seconds"], telemetry["skill"]["median_wall_seconds"],
    )
    wall_ci_lo, wall_ci_hi, _ = _bootstrap_metric_relative_ci(
        collect_metric(lambda r: r["wall_seconds"]), task_ids, samples, seed + 3,
    )
    relative_cmds, cmds_undefined = _relative_tokens(
        telemetry["baseline"]["median_command_count"], telemetry["skill"]["median_command_count"],
    )
    cmds_ci_lo, cmds_ci_hi, _ = _bootstrap_metric_relative_ci(
        collect_metric(lambda r: r["command_count"]), task_ids, samples, seed + 4,
    )
    relative_churn, churn_undefined = _relative_tokens(
        telemetry["baseline"]["median_patch_churn"], telemetry["skill"]["median_patch_churn"],
    )
    churn_ci_lo, churn_ci_hi, _ = _bootstrap_metric_relative_ci(
        collect_metric(_patch_churn), task_ids, samples, seed + 5,
    )

    telemetry.update({
        "relative_token_change_pct": relative_tokens,
        "relative_token_undefined_reason": token_undefined,
        "relative_token_ci_lo_pct": token_ci_lo,
        "relative_token_ci_hi_pct": token_ci_hi,
        "token_bootstrap_samples_used": token_samples_used,
        "relative_wall_change_pct": relative_wall,
        "relative_wall_undefined_reason": wall_undefined,
        "relative_wall_ci_lo_pct": wall_ci_lo,
        "relative_wall_ci_hi_pct": wall_ci_hi,
        "relative_command_change_pct": relative_cmds,
        "relative_command_undefined_reason": cmds_undefined,
        "relative_command_ci_lo_pct": cmds_ci_lo,
        "relative_command_ci_hi_pct": cmds_ci_hi,
        "relative_patch_churn_change_pct": relative_churn,
        "relative_patch_churn_undefined_reason": churn_undefined,
        "relative_patch_churn_ci_lo_pct": churn_ci_lo,
        "relative_patch_churn_ci_hi_pct": churn_ci_hi,
    })

    health: dict[str, object] = {}
    for condition, raw_name in (("baseline", baseline_condition), ("skill", treatment_condition)):
        cond_rows = by_condition[condition]
        total = sum(row["condition"] == raw_name for row in planned)
        crashes = sum(status_counts[condition][s] for s in ("agent_error", "agent_timeout", "grader_error"))
        reg_evaluated = [r for r in cond_rows if r["regression_status"] is not None]
        regressed_count = sum(r["status"] == "regressed" or r["regression_status"] == "failed" for r in reg_evaluated)
        tamper_count = sum(_is_tampered(r) for r in cond_rows)
        health[condition] = {
            "planned_runs": total,
            "status_counts": dict(sorted(status_counts[condition].items())),
            "agent_error": status_counts[condition]["agent_error"],
            "agent_timeout": status_counts[condition]["agent_timeout"],
            "grader_error": status_counts[condition]["grader_error"],
            "regressed": status_counts[condition]["regressed"],
            "regression_evaluated_runs": len(reg_evaluated),
            "regression_rate_pct": (regressed_count / len(reg_evaluated) * 100) if reg_evaluated else None,
            "tamper_runs": tamper_count,
            "tamper_rate_pct": (tamper_count / len(cond_rows) * 100) if cond_rows else None,
            "final_infra_errors": final_infra[condition],
            "crash_rate_pct": crashes / total * 100 if total else None,
            "final_infra_rate_pct": final_infra[condition] / total * 100 if total else None,
        }

    base_health = health["baseline"]
    skill_health = health["skill"]
    health_ok = (
        base_health["crash_rate_pct"] is not None
        and skill_health["crash_rate_pct"] is not None
        and base_health["crash_rate_pct"] < rule.max_crash_rate_pct
        and skill_health["crash_rate_pct"] < rule.max_crash_rate_pct
        and abs(base_health["final_infra_rate_pct"] - skill_health["final_infra_rate_pct"]) <= rule.max_crash_rate_pct
    )
    health["ok"] = health_ok

    token_ok = relative_tokens is None or relative_tokens <= rule.max_token_increase_pct
    task_drop_ok = all(row["delta_pp"] >= -rule.max_task_drop_pp for row in task_rows)
    skill_reg_rate = skill_health["regression_rate_pct"]
    regression_ok = skill_reg_rate is None or skill_reg_rate <= rule.max_regression_rate_pct
    skill_tamper_rate = skill_health["tamper_rate_pct"]
    tamper_ok = skill_tamper_rate is None or skill_tamper_rate <= rule.max_tamper_rate_pct
    guardrails = {
        "ok": token_ok and task_drop_ok and regression_ok and tamper_ok,
        "token_ok": token_ok,
        "task_drop_ok": task_drop_ok,
        "regression_ok": regression_ok,
        "tamper_ok": tamper_ok,
    }

    enough_tasks = len(task_rows) >= rule.min_tasks
    enough_trials = all(
        row["baseline_valid"] >= rule.min_trials_per_condition
        and row["skill_valid"] >= rule.min_trials_per_condition
        for row in task_rows
    )
    enough_data = enough_tasks and enough_trials

    baseline_ceiling = sum(row["baseline_rate"] == 1.0 for row in task_rows)
    baseline_floor = sum(row["baseline_rate"] == 0.0 for row in task_rows)
    discordant = sum(abs(row["delta_pp"]) > 1e-9 for row in task_rows)
    headroom_pp = fmean(1.0 - row["baseline_rate"] for row in task_rows) * 100 if task_rows else None
    if task_rows and baseline_ceiling == len(task_rows):
        saturation_status = "ceiling_saturated"
    elif task_rows and baseline_floor == len(task_rows) and all(row["skill_rate"] == 0.0 for row in task_rows):
        saturation_status = "floor_saturated"
    elif headroom_pp is not None and headroom_pp < rule.min_effect_pp:
        saturation_status = "headroom_limited"
    else:
        saturation_status = "ok"
    saturation = {
        "status": saturation_status,
        "baseline_ceiling_tasks": baseline_ceiling,
        "baseline_floor_tasks": baseline_floor,
        "discordant_tasks": discordant,
        "max_possible_gain_pp": headroom_pp,
    }

    baseline_all_pass = sum(row["baseline_rate"] == 1.0 for row in task_rows)
    skill_all_pass = sum(row["skill_rate"] == 1.0 for row in task_rows)
    baseline_flaky = sum(0.0 < row["baseline_rate"] < 1.0 for row in task_rows)
    skill_flaky = sum(0.0 < row["skill_rate"] < 1.0 for row in task_rows)
    n_t = len(task_rows)
    stability = {
        "baseline_all_pass_tasks": baseline_all_pass,
        "skill_all_pass_tasks": skill_all_pass,
        "baseline_flaky_tasks": baseline_flaky,
        "skill_flaky_tasks": skill_flaky,
        "baseline_pass_pow_k_pct": (baseline_all_pass / n_t * 100) if n_t else None,
        "skill_pass_pow_k_pct": (skill_all_pass / n_t * 100) if n_t else None,
    }

    delta_pps = sorted(row["delta_pp"] for row in task_rows)
    if delta_pps:
        p25 = _percentile(delta_pps, 0.25)
        p75 = _percentile(delta_pps, 0.75)
        effect_distribution = {
            "min_delta_pp": delta_pps[0],
            "p25_delta_pp": p25,
            "median_delta_pp": median(delta_pps),
            "p75_delta_pp": p75,
            "max_delta_pp": delta_pps[-1],
            "iqr_pp": p75 - p25,
            "sd_pp": stdev(delta_pps) if len(delta_pps) >= 2 else 0.0,
        }
    else:
        effect_distribution = {
            "min_delta_pp": None,
            "p25_delta_pp": None,
            "median_delta_pp": None,
            "p75_delta_pp": None,
            "max_delta_pp": None,
            "iqr_pp": None,
            "sd_pp": None,
        }

    def _tokens_per_pass(rows: list[sqlite3.Row]) -> float | None:
        solved = sum(1 for r in rows if r["status"] == "passed")
        toks = [v for r in rows if (v := _token_total(r)) is not None]
        if solved == 0 or not toks:
            return None
        return sum(toks) / solved

    base_tpp = _tokens_per_pass(by_condition["baseline"])
    skill_tpp = _tokens_per_pass(by_condition["skill"])
    tpp_change_pct, _ = _relative_tokens(base_tpp, skill_tpp)
    efficiency = {
        "baseline_tokens_per_pass": base_tpp,
        "skill_tokens_per_pass": skill_tpp,
        "tokens_per_pass_change_pct": tpp_change_pct,
    }

    family_breakdown = {}
    for family, entries in sorted(by_family.items()):
        family_breakdown[family] = {
            "n_tasks": len(entries),
            "baseline_rate_pct": fmean(e["baseline_rate"] for e in entries) * 100,
            "skill_rate_pct": fmean(e["skill_rate"] for e in entries) * 100,
            "delta_pp": fmean(e["delta_pp"] for e in entries),
        }

    reasons: list[str] = []
    if not health_ok:
        reasons.append("health_failure")
    if not enough_tasks:
        reasons.append("insufficient_tasks")
    if not enough_trials:
        reasons.append("insufficient_trials")
    if dropped:
        reasons.append("dropped_tasks")
    if pending:
        reasons.append("incomplete_plan")
    if not token_ok:
        reasons.append("token_guardrail")
    if not task_drop_ok:
        reasons.append("task_drop_guardrail")
    if not regression_ok:
        reasons.append("regression_guardrail")
    if not tamper_ok:
        reasons.append("tamper_guardrail")

    if not health_ok or not enough_data or dropped or pending or ci_lo is None:
        verdict = "INCONCLUSIVE"
    elif ci_lo > rule.min_effect_pp and guardrails["ok"]:
        verdict = "PROMOTE"
        reasons.append("effect_exceeds_threshold")
    elif ci_hi < rule.min_effect_pp or (ci_lo > rule.min_effect_pp and not guardrails["ok"]):
        verdict = "REJECT"
        if ci_hi < rule.min_effect_pp:
            reasons.append("effect_below_threshold")
    else:
        verdict = "INCONCLUSIVE"
    if verdict == "INCONCLUSIVE":
        reasons.append("add tasks or trials; do not rerun until significant")

    unlinked = Counter(row["status"] for row in attempts if row["run_id"] not in linked_ids)
    reg_evaluated_total = (base_health["regression_evaluated_runs"] or 0) + (skill_health["regression_evaluated_runs"] or 0)
    regression_note = (
        "Regression suite evaluated on all valid runs."
        if reg_evaluated_total > 0 and reg_evaluated_total == len(by_condition["baseline"]) + len(by_condition["skill"])
        else (
            f"Regression suite evaluated on {reg_evaluated_total}/{len(by_condition['baseline']) + len(by_condition['skill'])} valid runs."
            if reg_evaluated_total > 0
            else "No regression suites configured on tasks in this experiment."
        )
    )

    return {
        "analysis_version": "v2",
        "experiment_id": experiment["experiment_id"],
        "phase": experiment["phase"],
        "phase_warning": PILOT_WARNING if experiment["phase"] == "pilot" else None,
        "rule_sha256": rule.sha256,
        "rule_version": rule.rule_version,
        "analysis_code_sha256": code_sha,
        "runtime_code_sha256": runtime_code_sha256(),
        "bootstrap_samples": samples,
        "analysis_seed": seed,
        "n_tasks": len(task_rows),
        "tasks": task_rows,
        "family_breakdown": family_breakdown,
        "dropped_tasks": dropped,
        "pending_runs": pending,
        "estimate_pp": estimate,
        "ci_lo_pp": ci_lo,
        "ci_hi_pp": ci_hi,
        "permutation_test": permutation,
        "wilcoxon_test": wilcoxon,
        "win_tie_loss": win_tie_loss,
        "subtest_estimate_pp": subtest_estimate,
        "subtest_ci_lo_pp": subtest_ci_lo,
        "subtest_ci_hi_pp": subtest_ci_hi,
        "saturation": saturation,
        "stability": stability,
        "effect_distribution": effect_distribution,
        "efficiency": efficiency,
        "telemetry": telemetry,
        "health": health,
        "guardrails": guardrails,
        "enough_data": enough_data,
        "unlinked_runs": dict(sorted(unlinked.items())),
        "rule": {
            "min_effect_pp": rule.min_effect_pp,
            "max_token_increase_pct": rule.max_token_increase_pct,
            "max_task_drop_pp": rule.max_task_drop_pp,
            "max_crash_rate_pct": rule.max_crash_rate_pct,
            "max_regression_rate_pct": rule.max_regression_rate_pct,
            "max_tamper_rate_pct": rule.max_tamper_rate_pct,
            "min_tasks": rule.min_tasks,
            "min_trials_per_condition": rule.min_trials_per_condition,
        },
        "verdict": verdict,
        "reasons": reasons,
        "regression_rate_limitation": regression_note,
    }


def analyze_experiment_v2(
    db_path: Path,
    experiment_id: str,
    rule_path: Path | None,
    bootstrap_samples: int = 10000,
    analysis_seed: int = 12345,
    baseline_condition: str = "baseline",
    treatment_condition: str = "skill",
) -> dict[str, object]:
    if bootstrap_samples < 1:
        raise InvalidConfigError("bootstrap_samples must be positive")
    rule = load_rule_v2(rule_path)
    code_sha = analysis_v2_code_sha256()
    runtime_sha = runtime_code_sha256()
    experiment, planned, attempts, stored, freezes = _read_data_v2(db_path, experiment_id)
    phase = experiment["phase"]
    if phase not in {"pilot", "final"}:
        raise InvalidConfigError("unknown experiment phase")
    if phase == "final":
        if rule_path is None:
            raise InvalidConfigError("final analysis requires --rule")
        matching = any(
            row["rule_sha256"] == rule.sha256
            and row["analysis_code_sha256"] == code_sha
            and (row["runtime_code_sha256"] is None or row["runtime_code_sha256"] == runtime_sha)
            and row["timestamp"] <= experiment["start_time"]
            for row in freezes
        )
        if not matching:
            raise InvalidConfigError("final analysis requires matching pre-run freeze, rule, and analysis code hashes")
        if stored is not None and baseline_condition == "baseline" and treatment_condition == "skill":
            if stored["rule_sha256"] != rule.sha256 or stored["analysis_code_sha256"] != code_sha:
                raise AnalysisMismatchError("stored final analysis rule or code hash mismatch")
            bootstrap_samples = stored["bootstrap_samples"]
            analysis_seed = stored["analysis_seed"]
    report = _compute_report_v2(
        experiment, planned, attempts, rule, bootstrap_samples, analysis_seed, code_sha,
        baseline_condition=baseline_condition, treatment_condition=treatment_condition,
    )
    serialized = json.dumps(report, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if stored is not None and phase == "final" and baseline_condition == "baseline" and treatment_condition == "skill":
        if serialized != stored["report"]:
            raise AnalysisMismatchError("stored final analysis result mismatch")
        return report
    if baseline_condition == "baseline" and treatment_condition == "skill":
            insert_analysis(db_path, {
            "analysis_id": str(uuid.uuid4()),
            "experiment_id": experiment_id,
            "phase": phase,
            "rule_sha256": rule.sha256,
            "rule_version": rule.rule_version,
            "analysis_code_sha256": code_sha,
            "bootstrap_samples": bootstrap_samples,
            "analysis_seed": analysis_seed,
            "n_tasks": report["n_tasks"],
            "estimate_pp": report["estimate_pp"],
            "ci_lo_pp": report["ci_lo_pp"],
            "ci_hi_pp": report["ci_hi_pp"],
            "verdict": report["verdict"],
            "reasons": json.dumps(report["reasons"]),
            "report": serialized,
            "timestamp": datetime.now(UTC).isoformat(),
            "forge_version": __version__,
        })
    return report


def _fmt(value: object, suffix: str = "") -> str:
    if value is None:
        return "undefined"
    return f"{value:.2f}{suffix}" if isinstance(value, float) else f"{value}{suffix}"


def render_report_v2(report: dict[str, object], markdown: bool = False) -> str:
    lines: list[str] = []
    if report["phase_warning"]:
        lines.append(f"**{PILOT_WARNING}**" if markdown else PILOT_WARNING)
    lines.append(
        f"Experiment {report['experiment_id']} ({report['phase']}, analysis=v2); "
        f"tasks={report['n_tasks']}; dropped={', '.join(report['dropped_tasks']) or 'none'}"
    )
    if markdown:
        lines.append("| Task | Family | Baseline | Skill | Delta (pp) | Subtest Delta (pp) | Valid (B/S) |")
        lines.append("| --- | --- | ---: | ---: | ---: | ---: | ---: |")
    else:
        lines.append("task_id family baseline skill delta_pp subtest_delta_pp valid_b valid_s")
    for task in report["tasks"]:
        sub = _fmt(task["subtest_delta_pp"]) if task["subtest_delta_pp"] is not None else "n/a"
        if markdown:
            fields = (
                task["task_id"],
                task["family"],
                _fmt(task["baseline_rate"] * 100, "%"),
                _fmt(task["skill_rate"] * 100, "%"),
                _fmt(task["delta_pp"]),
                sub,
                f"{task['baseline_valid']}/{task['skill_valid']}",
            )
            lines.append("| " + " | ".join(fields) + " |")
        else:
            fields = (
                task["task_id"],
                task["family"],
                _fmt(task["baseline_rate"] * 100, "%"),
                _fmt(task["skill_rate"] * 100, "%"),
                _fmt(task["delta_pp"]),
                sub,
                str(task["baseline_valid"]),
                str(task["skill_valid"]),
            )
            lines.append(" ".join(fields))

    perm = report["permutation_test"]
    wtl = report["win_tie_loss"]
    wil = report["wilcoxon_test"]
    lines.append(
        f"Mean task effect: {_fmt(report['estimate_pp'], ' pp')} "
        f"(95% task-bootstrap CI {_fmt(report['ci_lo_pp'])} to {_fmt(report['ci_hi_pp'])} pp; "
        f"permutation p={_fmt(perm['two_sided_p'])} [{perm['method']}]; "
        f"wilcoxon p={_fmt(wil['two_sided_p'])}; "
        f"W/T/L={wtl['skill_wins']}/{wtl['ties']}/{wtl['baseline_wins']})"
    )
    if report["subtest_estimate_pp"] is not None:
        lines.append(
            f"Partial-credit (subtest) effect: {_fmt(report['subtest_estimate_pp'], ' pp')} "
            f"(95% CI {_fmt(report['subtest_ci_lo_pp'])} to {_fmt(report['subtest_ci_hi_pp'])} pp)"
        )
    sat = report["saturation"]
    lines.append(
        f"Calibration/saturation: {sat['status']} "
        f"(baseline ceiling={sat['baseline_ceiling_tasks']}/{report['n_tasks']}, "
        f"floor={sat['baseline_floor_tasks']}/{report['n_tasks']}, "
        f"discordant={sat['discordant_tasks']}, max headroom={_fmt(sat['max_possible_gain_pp'], ' pp')})"
    )
    stab = report.get("stability")
    eff = report.get("efficiency")
    if stab and eff:
        lines.append(
            f"Consistency (pass^k): baseline={_fmt(stab['baseline_pass_pow_k_pct'], '%')} ({stab['baseline_flaky_tasks']} flaky), "
            f"skill={_fmt(stab['skill_pass_pow_k_pct'], '%')} ({stab['skill_flaky_tasks']} flaky); "
            f"tokens/solve: B={_fmt(eff['baseline_tokens_per_pass'])}, S={_fmt(eff['skill_tokens_per_pass'])} "
            f"({_fmt(eff['tokens_per_pass_change_pct'], '%')})"
        )
    for condition in ("baseline", "skill"):
        data = report["telemetry"][condition]
        lines.append(
            f"{condition} telemetry: median tokens={_fmt(data['median_tokens'])}, "
            f"wall={_fmt(data['median_wall_seconds'])}s, "
            f"commands={_fmt(data['median_command_count'])}, "
            f"patch_churn={_fmt(data['median_patch_churn'])} lines, "
            f"files={_fmt(data['median_files_modified'])}"
        )
    telemetry = report["telemetry"]
    lines.append(
        f"Relative changes (skill vs baseline): "
        f"tokens={_fmt(telemetry['relative_token_change_pct'], '%')} "
        f"(95% CI {_fmt(telemetry['relative_token_ci_lo_pct'])} to {_fmt(telemetry['relative_token_ci_hi_pct'])}%), "
        f"wall={_fmt(telemetry['relative_wall_change_pct'], '%')} "
        f"(95% CI {_fmt(telemetry['relative_wall_ci_lo_pct'])} to {_fmt(telemetry['relative_wall_ci_hi_pct'])}%), "
        f"patch_churn={_fmt(telemetry['relative_patch_churn_change_pct'], '%')} "
        f"(95% CI {_fmt(telemetry['relative_patch_churn_ci_lo_pct'])} to {_fmt(telemetry['relative_patch_churn_ci_hi_pct'])}%)"
    )
    for condition in ("baseline", "skill"):
        health = report["health"][condition]
        lines.append(
            f"{condition} health: crash={_fmt(health['crash_rate_pct'], '%')}, "
            f"regression={_fmt(health['regression_rate_pct'], '%') if health['regression_rate_pct'] is not None else 'n/a'}, "
            f"tamper={_fmt(health['tamper_rate_pct'], '%')}, "
            f"final_infra={_fmt(health['final_infra_rate_pct'], '%')} ({health['final_infra_errors']}); "
            f"statuses={json.dumps(health['status_counts'], sort_keys=True)}"
        )
    lines.append(
        f"Health: {'ok' if report['health']['ok'] else 'failed'}; "
        f"guardrails: {'ok' if report['guardrails']['ok'] else 'failed'}; "
        f"enough data: {report['enough_data']}"
    )
    lines.append(f"Rule: {report['rule_version']} sha256={report['rule_sha256']}; analysis_v2 sha256={report['analysis_code_sha256']}")
    lines.append(f"Verdict: {report['verdict']}")
    lines.append("Reasons: " + "; ".join(report["reasons"]))
    lines.append(str(report["regression_rate_limitation"]))
    return "\n".join(lines) + "\n"
