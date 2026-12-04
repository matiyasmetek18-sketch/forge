from __future__ import annotations

from collections import defaultdict
import json
import math
from pathlib import Path
import random
import sqlite3
from statistics import fmean, median

from forge.analysis import _percentile
from forge.task import InvalidConfigError


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def _load_pilot_rates(db_path: Path, experiment_id: str) -> tuple[list[float], float | None]:
    if not db_path.exists():
        raise InvalidConfigError(f"database not found: {db_path}")
    with sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True) as conn:
        conn.row_factory = sqlite3.Row
        exp = conn.execute("SELECT * FROM experiments WHERE experiment_id=?", (experiment_id,)).fetchone()
        if exp is None:
            raise InvalidConfigError(f"experiment not found: {experiment_id}")
        rows = conn.execute(
            """
            SELECT r.task_id, r.status, r.input_tokens, r.output_tokens
            FROM experiment_runs AS p
            JOIN runs AS r ON r.run_id = p.run_id AND r.experiment_id = p.experiment_id
            WHERE p.experiment_id = ? AND p.condition = 'baseline' AND r.status != 'infra_error'
            """,
            (experiment_id,),
        ).fetchall()
    if not rows:
        raise InvalidConfigError(f"no valid baseline runs found in {experiment_id}")
    by_task: dict[str, list[int]] = defaultdict(list)
    tokens: list[int] = []
    for row in rows:
        by_task[row["task_id"]].append(1 if row["status"] == "passed" else 0)
        if row["input_tokens"] is not None and row["output_tokens"] is not None:
            tokens.append(row["input_tokens"] + row["output_tokens"])
    rates = [fmean(vals) for vals in by_task.values()]
    med_tokens = float(median(tokens)) if tokens else None
    return rates, med_tokens


def simulate_power(
    *,
    tasks: int,
    trials: int,
    effect_pp: float,
    min_effect_pp: float = 3.0,
    baseline_rate: float = 0.5,
    task_spread: float = 0.2,
    simulations: int = 300,
    bootstrap_samples: int = 300,
    seed: int = 12345,
    db_path: Path | None = None,
    experiment_id: str | None = None,
    tokens_per_run: float | None = None,
) -> dict[str, object]:
    """Estimate statistical power to clear `min_effect_pp` via task-clustered bootstrap."""
    if tasks < 1 or trials < 1:
        raise InvalidConfigError("tasks and trials must be positive")
    if not (math.isfinite(effect_pp) and math.isfinite(min_effect_pp) and math.isfinite(baseline_rate) and math.isfinite(task_spread)):
        raise InvalidConfigError("numeric power parameters must be finite")
    if not 0.0 <= baseline_rate <= 1.0:
        raise InvalidConfigError("baseline_rate must be between 0.0 and 1.0")
    if simulations < 1 or bootstrap_samples < 1:
        raise InvalidConfigError("simulations and bootstrap_samples must be positive")

    pilot_rates: list[float] | None = None
    inferred_tokens = tokens_per_run
    if db_path is not None:
        if not experiment_id:
            raise InvalidConfigError("--experiment-id is required when --db is provided")
        pilot_rates, pilot_tokens = _load_pilot_rates(db_path, experiment_id)
        if inferred_tokens is None:
            inferred_tokens = pilot_tokens

    rng = random.Random(seed)
    effect = effect_pp / 100.0
    promote_hits = 0
    reject_hits = 0
    inconclusive_hits = 0
    ceiling_hits = 0
    half_widths: list[float] = []

    for _ in range(simulations):
        task_deltas: list[float] = []
        base_passes_all = True
        for _t in range(tasks):
            if pilot_rates is not None:
                p_base = rng.choice(pilot_rates)
            else:
                p_base = _clamp(baseline_rate + rng.uniform(-task_spread, task_spread))
            p_skill = _clamp(p_base + effect)
            b_rate = sum(1 if rng.random() < p_base else 0 for _ in range(trials)) / trials
            s_rate = sum(1 if rng.random() < p_skill else 0 for _ in range(trials)) / trials
            if b_rate < 1.0:
                base_passes_all = False
            task_deltas.append(s_rate - b_rate)

        if base_passes_all:
            ceiling_hits += 1

        boot = [fmean(rng.choice(task_deltas) for _ in range(tasks)) * 100 for _ in range(bootstrap_samples)]
        ci_lo = _percentile(boot, 0.025)
        ci_hi = _percentile(boot, 0.975)
        half_widths.append((ci_hi - ci_lo) / 2.0)

        if ci_lo > min_effect_pp:
            promote_hits += 1
        elif ci_hi < min_effect_pp:
            reject_hits += 1
        else:
            inconclusive_hits += 1

    projected_runs = tasks * trials * 2
    projected_tokens = int(round(projected_runs * inferred_tokens)) if inferred_tokens is not None else None
    return {
        "tasks": tasks,
        "trials_per_condition": trials,
        "total_runs": projected_runs,
        "assumed_effect_pp": effect_pp,
        "min_effect_pp": min_effect_pp,
        "baseline_source": f"pilot:{experiment_id}" if pilot_rates is not None else "synthetic",
        "baseline_mean_pct": fmean(pilot_rates) * 100 if pilot_rates is not None else baseline_rate * 100,
        "simulations": simulations,
        "bootstrap_samples": bootstrap_samples,
        "power_promote_pct": promote_hits / simulations * 100,
        "reject_rate_pct": reject_hits / simulations * 100,
        "inconclusive_rate_pct": inconclusive_hits / simulations * 100,
        "ceiling_saturation_rate_pct": ceiling_hits / simulations * 100,
        "median_ci_half_width_pp": median(half_widths),
        "projected_total_tokens": projected_tokens,
    }


def render_power_report(result: dict[str, object]) -> str:
    tokens_line = (
        f"projected_total_tokens={result['projected_total_tokens']:,}"
        if result["projected_total_tokens"] is not None
        else "projected_total_tokens=unknown"
    )
    return (
        f"Forge Power Simulation ({result['baseline_source']}): "
        f"tasks={result['tasks']}, trials/cond={result['trials_per_condition']} (total_runs={result['total_runs']})\n"
        f"  baseline_mean={result['baseline_mean_pct']:.1f}%, assumed_effect=+{result['assumed_effect_pp']:.1f} pp, "
        f"threshold=>{result['min_effect_pp']:.1f} pp\n"
        f"  power (PROMOTE)={result['power_promote_pct']:.1f}%, REJECT={result['reject_rate_pct']:.1f}%, "
        f"INCONCLUSIVE={result['inconclusive_rate_pct']:.1f}%\n"
        f"  ceiling_saturation_risk={result['ceiling_saturation_rate_pct']:.1f}%, "
        f"median_CI_half_width=±{result['median_ci_half_width_pp']:.2f} pp, {tokens_line}\n"
    )
