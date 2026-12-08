from __future__ import annotations

from collections import defaultdict
import json
from pathlib import Path
import sqlite3
from statistics import fmean, median

from forge.analysis import _relative_tokens
from forge.analysis_v2 import (
    _bootstrap_metric_relative_ci,
    _bootstrap_task_deltas,
    _patch_churn,
    _sign_flip_permutation_p,
    _subtest_rate,
    _token_total,
    _wilcoxon_signed_rank,
)
from forge.task import InvalidConfigError


def _load_arm(db_path: Path, experiment_id: str, condition: str) -> tuple[dict[str, list[sqlite3.Row]], str]:
    if not db_path.exists():
        raise InvalidConfigError(f"database not found: {db_path}")
    with sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True) as conn:
        conn.row_factory = sqlite3.Row
        exp = conn.execute("SELECT * FROM experiments WHERE experiment_id=?", (experiment_id,)).fetchone()
        if exp is None:
            raise InvalidConfigError(f"experiment not found: {experiment_id}")
        cols = {row[1] for row in conn.execute("PRAGMA table_info(runs)")}
        opt = lambda name: f"r.{name}" if name in cols else f"NULL AS {name}"
        rows = conn.execute(
            f"""
            SELECT p.task_id, p.condition, p.trial, p.run_id,
                   r.status, r.input_tokens, r.output_tokens, r.wall_seconds, r.command_count,
                   {opt("task_family")}, {opt("subtests_passed")}, {opt("subtests_total")},
                   {opt("lines_added")}, {opt("lines_deleted")}
            FROM experiment_runs AS p
            JOIN runs AS r ON r.run_id = p.run_id AND r.experiment_id = p.experiment_id
            WHERE p.experiment_id = ? AND p.condition = ?
            ORDER BY p.planned_position
            """,
            (experiment_id, condition),
        ).fetchall()
    if not rows:
        raise InvalidConfigError(f"no runs for {experiment_id} condition={condition}")
    by_task: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in rows:
        if row["status"] != "infra_error":
            by_task[row["task_id"]].append(row)
    return by_task, f"{experiment_id}:{condition}"


def compare_arms(
    db_a: Path,
    exp_a: str,
    cond_a: str,
    db_b: Path,
    exp_b: str,
    cond_b: str,
    *,
    bootstrap_samples: int = 5000,
    seed: int = 12345,
) -> dict[str, object]:
    """Paired task-clustered comparison between any two conditions across experiments/DBs."""
    if bootstrap_samples < 1:
        raise InvalidConfigError("bootstrap_samples must be positive")
    arm_a, label_a = _load_arm(db_a, exp_a, cond_a)
    arm_b, label_b = _load_arm(db_b, exp_b, cond_b)

    shared = sorted(set(arm_a) & set(arm_b))
    only_a = sorted(set(arm_a) - set(arm_b))
    only_b = sorted(set(arm_b) - set(arm_a))
    if not shared:
        raise InvalidConfigError("no shared valid tasks between compared arms")

    task_rows: list[dict[str, object]] = []
    deltas: list[float] = []
    subtest_deltas: list[float] = []
    tokens_by_task: dict[str, dict[str, list[float]]] = {}
    wall_by_task: dict[str, dict[str, list[float]]] = {}
    churn_by_task: dict[str, dict[str, list[float]]] = {}

    all_tokens_a: list[float] = []
    all_tokens_b: list[float] = []
    all_wall_a: list[float] = []
    all_wall_b: list[float] = []
    all_churn_a: list[float] = []
    all_churn_b: list[float] = []

    for task_id in shared:
        ra = arm_a[task_id]
        rb = arm_b[task_id]
        rate_a = sum(r["status"] == "passed" for r in ra) / len(ra)
        rate_b = sum(r["status"] == "passed" for r in rb) / len(rb)
        delta = rate_b - rate_a
        deltas.append(delta)

        sub_a = [s for r in ra if (s := _subtest_rate(r)) is not None]
        sub_b = [s for r in rb if (s := _subtest_rate(r)) is not None]
        sub_delta = (fmean(sub_b) - fmean(sub_a)) if (sub_a and sub_b) else None
        if sub_delta is not None:
            subtest_deltas.append(sub_delta)

        ta = [float(v) for r in ra if (v := _token_total(r)) is not None]
        tb = [float(v) for r in rb if (v := _token_total(r)) is not None]
        wa = [float(r["wall_seconds"]) for r in ra if r["wall_seconds"] is not None]
        wb = [float(r["wall_seconds"]) for r in rb if r["wall_seconds"] is not None]
        ca = [float(v) for r in ra if (v := _patch_churn(r)) is not None]
        cb = [float(v) for r in rb if (v := _patch_churn(r)) is not None]
        tokens_by_task[task_id] = {"baseline": ta, "skill": tb}
        wall_by_task[task_id] = {"baseline": wa, "skill": wb}
        churn_by_task[task_id] = {"baseline": ca, "skill": cb}
        all_tokens_a.extend(ta)
        all_tokens_b.extend(tb)
        all_wall_a.extend(wa)
        all_wall_b.extend(wb)
        all_churn_a.extend(ca)
        all_churn_b.extend(cb)

        task_rows.append({
            "task_id": task_id,
            "a_rate": rate_a,
            "b_rate": rate_b,
            "delta_pp": delta * 100,
            "subtest_delta_pp": sub_delta * 100 if sub_delta is not None else None,
            "a_valid": len(ra),
            "b_valid": len(rb),
        })

    estimate_pp = fmean(deltas) * 100
    ci_lo, ci_hi = _bootstrap_task_deltas(deltas, bootstrap_samples, seed)
    perm = _sign_flip_permutation_p(deltas, bootstrap_samples, seed)
    wilcoxon = _wilcoxon_signed_rank(deltas)
    improved_tasks = [r["task_id"] for r in task_rows if r["delta_pp"] > 1e-9]
    regressed_tasks = [r["task_id"] for r in task_rows if r["delta_pp"] < -1e-9]
    tied_tasks = [r["task_id"] for r in task_rows if abs(r["delta_pp"]) <= 1e-9]
    win_tie_loss = {"b_wins": len(improved_tasks), "ties": len(tied_tasks), "a_wins": len(regressed_tasks)}
    sub_est = fmean(subtest_deltas) * 100 if subtest_deltas else None
    sub_lo, sub_hi = _bootstrap_task_deltas(subtest_deltas, bootstrap_samples, seed + 1)

    rel_tokens, _ = _relative_tokens(median(all_tokens_a) if all_tokens_a else None, median(all_tokens_b) if all_tokens_b else None)
    tok_lo, tok_hi, _ = _bootstrap_metric_relative_ci(tokens_by_task, shared, bootstrap_samples, seed + 2)
    rel_wall, _ = _relative_tokens(median(all_wall_a) if all_wall_a else None, median(all_wall_b) if all_wall_b else None)
    wall_lo, wall_hi, _ = _bootstrap_metric_relative_ci(wall_by_task, shared, bootstrap_samples, seed + 3)
    rel_churn, _ = _relative_tokens(median(all_churn_a) if all_churn_a else None, median(all_churn_b) if all_churn_b else None)
    churn_lo, churn_hi, _ = _bootstrap_metric_relative_ci(churn_by_task, shared, bootstrap_samples, seed + 4)

    return {
        "arm_a": label_a,
        "arm_b": label_b,
        "shared_tasks": len(shared),
        "only_a": only_a,
        "only_b": only_b,
        "tasks": task_rows,
        "estimate_pp": estimate_pp,
        "ci_lo_pp": ci_lo,
        "ci_hi_pp": ci_hi,
        "permutation_test": perm,
        "wilcoxon_test": wilcoxon,
        "win_tie_loss": win_tie_loss,
        "improved_tasks": improved_tasks,
        "regressed_tasks": regressed_tasks,
        "tied_tasks": tied_tasks,
        "subtest_estimate_pp": sub_est,
        "subtest_ci_lo_pp": sub_lo,
        "subtest_ci_hi_pp": sub_hi,
        "relative_token_change_pct": rel_tokens,
        "relative_token_ci_lo_pct": tok_lo,
        "relative_token_ci_hi_pct": tok_hi,
        "relative_wall_change_pct": rel_wall,
        "relative_wall_ci_lo_pct": wall_lo,
        "relative_wall_ci_hi_pct": wall_hi,
        "relative_patch_churn_change_pct": rel_churn,
        "relative_patch_churn_ci_lo_pct": churn_lo,
        "relative_patch_churn_ci_hi_pct": churn_hi,
    }


def _fmt(v: object, suffix: str = "") -> str:
    if v is None:
        return "undefined"
    return f"{v:.2f}{suffix}" if isinstance(v, float) else f"{v}{suffix}"


def render_comparison(report: dict[str, object], markdown: bool = False) -> str:
    lines = [
        f"Comparison: {report['arm_b']} vs {report['arm_a']} (shared_tasks={report['shared_tasks']})"
    ]
    if report["only_a"] or report["only_b"]:
        lines.append(f"Excluded non-shared tasks: only_a={report['only_a']}, only_b={report['only_b']}")
    if markdown:
        lines.append("| Task | Arm A | Arm B | Delta (pp) | Valid (A/B) |")
        lines.append("| --- | ---: | ---: | ---: | ---: |")
    else:
        lines.append("task_id arm_a arm_b delta_pp valid_a valid_b")
    for task in report["tasks"]:
        if markdown:
            lines.append(
                f"| {task['task_id']} | {_fmt(task['a_rate'] * 100, '%')} | "
                f"{_fmt(task['b_rate'] * 100, '%')} | {_fmt(task['delta_pp'])} | "
                f"{task['a_valid']}/{task['b_valid']} |"
            )
        else:
            lines.append(
                f"{task['task_id']} {_fmt(task['a_rate'] * 100, '%')} "
                f"{_fmt(task['b_rate'] * 100, '%')} {_fmt(task['delta_pp'])} "
                f"{task['a_valid']} {task['b_valid']}"
            )
    perm = report["permutation_test"]
    wil = report.get("wilcoxon_test", {})
    wtl = report.get("win_tie_loss", {})
    lines.append(
        f"Effect (B - A): {_fmt(report['estimate_pp'], ' pp')} "
        f"(95% CI {_fmt(report['ci_lo_pp'])} to {_fmt(report['ci_hi_pp'])} pp; "
        f"permutation p={_fmt(perm['two_sided_p'])} [{perm['method']}]; "
        f"wilcoxon p={_fmt(wil.get('two_sided_p'))}; "
        f"B/T/A={wtl.get('b_wins', 0)}/{wtl.get('ties', 0)}/{wtl.get('a_wins', 0)})"
    )
    if report.get("regressed_tasks"):
        lines.append(f"Regressed vs Arm A: {', '.join(report['regressed_tasks'])}")
    if report["subtest_estimate_pp"] is not None:
        lines.append(
            f"Subtest delta: {_fmt(report['subtest_estimate_pp'], ' pp')} "
            f"(95% CI {_fmt(report['subtest_ci_lo_pp'])} to {_fmt(report['subtest_ci_hi_pp'])} pp)"
        )
    lines.append(
        f"Relative changes (B vs A): "
        f"tokens={_fmt(report['relative_token_change_pct'], '%')} "
        f"(95% CI {_fmt(report['relative_token_ci_lo_pct'])} to {_fmt(report['relative_token_ci_hi_pct'])}%), "
        f"wall={_fmt(report['relative_wall_change_pct'], '%')} "
        f"(95% CI {_fmt(report['relative_wall_ci_lo_pct'])} to {_fmt(report['relative_wall_ci_hi_pct'])}%), "
        f"patch_churn={_fmt(report['relative_patch_churn_change_pct'], '%')} "
        f"(95% CI {_fmt(report['relative_patch_churn_ci_lo_pct'])} to {_fmt(report['relative_patch_churn_ci_hi_pct'])}%)"
    )
    return "\n".join(lines) + "\n"
