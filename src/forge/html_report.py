from __future__ import annotations

import html
import json
from pathlib import Path
import sqlite3

from forge.analysis_v2 import (
    _compute_report_v2,
    analysis_v2_code_sha256,
    load_rule_v2,
)
from forge.audit import verify_experiment
from forge.task import InvalidConfigError
from forge.trajectory import classify_failure_category, summarize_trajectories


_OPT_RUN_COLS = (
    "task_family",
    "regression_status",
    "regression_exit_code",
    "subtests_passed",
    "subtests_total",
    "files_modified",
    "lines_added",
    "lines_deleted",
    "patch_sha256",
    "tamper_detected",
)


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    if not db_path.exists():
        raise InvalidConfigError(f"database not found: {db_path}")
    conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def list_experiments_summary(db_path: Path) -> list[dict[str, object]]:
    """Return summary cards for every experiment in a Forge database (read-only)."""
    with _connect_ro(db_path) as conn:
        exps = conn.execute("SELECT * FROM experiments ORDER BY start_time DESC").fetchall()
        run_cols = {row[1] for row in conn.execute("PRAGMA table_info(runs)")}
        tamper_expr = (
            "COALESCE(r.tamper_detected, CASE WHEN r.protected_paths_modified NOT IN ('', '[]') THEN 1 ELSE 0 END)"
            if "tamper_detected" in run_cols
            else "CASE WHEN r.protected_paths_modified NOT IN ('', '[]') THEN 1 ELSE 0 END"
        )
        summaries: list[dict[str, object]] = []
        for exp in exps:
            eid = exp["experiment_id"]
            planned = conn.execute(
                f"""
                SELECT p.condition, p.run_id, p.attempts, r.status,
                       r.input_tokens, r.output_tokens, {tamper_expr} AS tampered
                FROM experiment_runs AS p
                LEFT JOIN runs AS r ON r.run_id = p.run_id AND r.experiment_id = p.experiment_id
                WHERE p.experiment_id = ?
                """,
                (eid,),
            ).fetchall()
            conditions = sorted({row["condition"] for row in planned})
            completed = sum(
                1 for r in planned
                if r["run_id"] is not None and (r["status"] != "infra_error" or r["attempts"] >= 2)
            )
            passed = sum(1 for r in planned if r["status"] == "passed")
            failed = sum(1 for r in planned if r["status"] == "failed")
            regressed = sum(1 for r in planned if r["status"] == "regressed")
            tokens = sum((r["input_tokens"] or 0) + (r["output_tokens"] or 0) for r in planned if r["run_id"] is not None)
            freezes = conn.execute(
                "SELECT COUNT(*) FROM freezes WHERE manifest_sha256=? AND benchmark_hash=? AND skill_sha256 IS ?",
                (exp["manifest_sha256"], exp["benchmark_hash"], exp["skill_sha256"]),
            ).fetchone()[0]
            summaries.append({
                "experiment_id": eid,
                "phase": exp["phase"],
                "agent_name": exp["agent_name"],
                "agent_version": exp["agent_version"],
                "model": exp["model"],
                "reasoning_effort": exp["reasoning_effort"],
                "start_time": exp["start_time"],
                "conditions": conditions,
                "planned_runs": len(planned),
                "completed_runs": completed,
                "passed_runs": passed,
                "failed_runs": failed,
                "regressed_runs": regressed,
                "total_tokens": tokens,
                "freezes": freezes,
            })
        return summaries


def _read_dashboard_data_ro(db_path: Path, experiment_id: str):
    with _connect_ro(db_path) as conn:
        experiment = conn.execute("SELECT * FROM experiments WHERE experiment_id=?", (experiment_id,)).fetchone()
        if experiment is None:
            raise InvalidConfigError(f"experiment not found: {experiment_id}")
        run_cols = {row[1] for row in conn.execute("PRAGMA table_info(runs)")}
        opt_select = ", ".join(
            f"r.{name}" if name in run_cols else f"NULL AS {name}"
            for name in _OPT_RUN_COLS
        )
        has_traj = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='run_trajectories'"
        ).fetchone() is not None
        traj_select = (
            "t.turns_count, t.commands_before_first_edit, t.verify_after_last_edit, t.tool_calls_json, t.failure_category, t.parsed_ok"
            if has_traj
            else "NULL AS turns_count, NULL AS commands_before_first_edit, NULL AS verify_after_last_edit, NULL AS tool_calls_json, NULL AS failure_category, 0 AS parsed_ok"
        )
        traj_join = "LEFT JOIN run_trajectories AS t ON t.run_id = r.run_id" if has_traj else ""
        planned = conn.execute(
            f"""
            SELECT p.planned_position, p.task_id, p.condition, p.trial, p.run_id, p.attempts,
                   r.status, r.agent_exit_code, r.grader_exit_code, r.input_tokens, r.cached_input_tokens,
                   r.output_tokens, r.wall_seconds, r.command_count, r.file_change_count,
                   r.protected_paths_modified, r.snapshot_tree_sha, r.skill_id, r.skill_sha256,
                   r.start_time, r.end_time, {opt_select}, {traj_select}
            FROM experiment_runs AS p
            LEFT JOIN runs AS r ON r.run_id = p.run_id AND r.experiment_id = p.experiment_id
            {traj_join}
            WHERE p.experiment_id = ?
            ORDER BY p.planned_position
            """,
            (experiment_id,),
        ).fetchall()
        if not planned:
            raise InvalidConfigError("experiment has no planned runs")
        attempts = conn.execute("SELECT run_id, status FROM runs WHERE experiment_id=?", (experiment_id,)).fetchall()
        freezes = conn.execute(
            "SELECT * FROM freezes WHERE manifest_sha256=? AND benchmark_hash=? AND skill_sha256 IS ?",
            (experiment["manifest_sha256"], experiment["benchmark_hash"], experiment["skill_sha256"]),
        ).fetchall()
        return experiment, planned, attempts, freezes


def build_dashboard_payload(
    db_path: Path,
    experiment_id: str,
    rule_path: Path | None = None,
    *,
    bootstrap_samples: int = 2000,
    analysis_seed: int = 12345,
    baseline_condition: str = "baseline",
    treatment_condition: str = "skill",
    mode: str = "static",
) -> dict[str, object]:
    """Build a complete read-only JSON payload for the Forge interactive UI."""
    rule = load_rule_v2(rule_path)
    experiment, planned, attempts, freezes = _read_dashboard_data_ro(db_path, experiment_id)
    conditions = sorted({row["condition"] for row in planned})
    if baseline_condition not in conditions:
        baseline_condition = conditions[0]
    if treatment_condition not in conditions or treatment_condition == baseline_condition:
        non_base = [c for c in conditions if c != baseline_condition]
        if non_base:
            treatment_condition = non_base[0]

    can_compare = baseline_condition != treatment_condition and treatment_condition in conditions
    report = (
        _compute_report_v2(
            experiment,
            planned,
            attempts,
            rule,
            bootstrap_samples,
            analysis_seed,
            analysis_v2_code_sha256(),
            baseline_condition=baseline_condition,
            treatment_condition=treatment_condition,
        )
        if can_compare
        else None
    )
    trajectories = summarize_trajectories(db_path, experiment_id)
    verify_ok, verify_text = verify_experiment(db_path, experiment_id, rule_path if experiment["phase"] == "final" else None)

    runs_list: list[dict[str, object]] = []
    for row in planned:
        tokens = (
            (row["input_tokens"] or 0) + (row["output_tokens"] or 0)
            if row["input_tokens"] is not None and row["output_tokens"] is not None
            else None
        )
        tamper = row["tamper_detected"]
        if tamper is None and row["run_id"] is not None:
            raw_prot = row["protected_paths_modified"]
            tamper = int(bool(raw_prot and raw_prot != "[]"))
        fail_cat = row["failure_category"]
        if fail_cat is None and row["status"] is not None and row["status"] != "passed":
            fail_cat = classify_failure_category(
                status=row["status"],
                files_modified=row["files_modified"],
                subtests_passed=row["subtests_passed"],
                subtests_total=row["subtests_total"],
                tamper_detected=tamper,
            )
        runs_list.append({
            "pos": row["planned_position"],
            "run_id": row["run_id"],
            "task_id": row["task_id"],
            "family": row["task_family"] or "unspecified",
            "condition": row["condition"],
            "trial": row["trial"],
            "attempts": row["attempts"],
            "status": row["status"] or "pending",
            "agent_exit_code": row["agent_exit_code"],
            "grader_exit_code": row["grader_exit_code"],
            "subtests_passed": row["subtests_passed"],
            "subtests_total": row["subtests_total"],
            "regression_status": row["regression_status"],
            "tamper_detected": tamper,
            "protected_paths_modified": row["protected_paths_modified"] or "[]",
            "files_modified": row["files_modified"],
            "lines_added": row["lines_added"],
            "lines_deleted": row["lines_deleted"],
            "patch_sha256": row["patch_sha256"],
            "tokens": tokens,
            "input_tokens": row["input_tokens"],
            "cached_input_tokens": row["cached_input_tokens"],
            "output_tokens": row["output_tokens"],
            "wall_seconds": row["wall_seconds"],
            "command_count": row["command_count"],
            "file_change_count": row["file_change_count"],
            "turns_count": row["turns_count"],
            "commands_before_first_edit": row["commands_before_first_edit"],
            "verify_after_last_edit": row["verify_after_last_edit"],
            "tool_calls_json": row["tool_calls_json"],
            "failure_category": fail_cat,
            "snapshot_tree_sha": row["snapshot_tree_sha"],
            "skill_id": row["skill_id"],
            "skill_sha256": row["skill_sha256"],
        })

    return {
        "mode": mode,
        "db_name": db_path.name,
        "experiment": {
            "experiment_id": experiment["experiment_id"],
            "phase": experiment["phase"],
            "agent_name": experiment["agent_name"],
            "agent_version": experiment["agent_version"],
            "model": experiment["model"],
            "reasoning_effort": experiment["reasoning_effort"],
            "start_time": experiment["start_time"],
            "manifest_sha256": experiment["manifest_sha256"],
            "benchmark_hash": experiment["benchmark_hash"],
            "skill_sha256": experiment["skill_sha256"],
            "conditions": conditions,
            "baseline_condition": baseline_condition,
            "treatment_condition": treatment_condition,
        },
        "available_experiments": list_experiments_summary(db_path) if mode == "live" else [],
        "report": report,
        "trajectories": trajectories,
        "verification": {
            "ok": verify_ok,
            "lines": verify_text.strip().splitlines(),
        },
        "freezes": [
            {
                "freeze_id": f["freeze_id"],
                "timestamp": f["timestamp"],
                "rule_sha256": f["rule_sha256"],
                "analysis_code_sha256": f["analysis_code_sha256"],
                "runtime_code_sha256": f["runtime_code_sha256"] if "runtime_code_sha256" in f.keys() else None,
            }
            for f in freezes
        ],
        "runs": runs_list,
    }


def render_ui_shell(payload: dict[str, object]) -> str:
    """Render the self-contained interactive Forge UI shell."""
    exp_id = str(payload["experiment"]["experiment_id"])
    safe_json = (
        json.dumps(payload, separators=(",", ":"), allow_nan=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>Forge Navigator — {html.escape(exp_id)}</title>
<style>
  :root {{
    --bg: #f4f7fb;
    --surface: #ffffff;
    --surface-alt: #eef2f7;
    --border: #dce3ee;
    --text: #0f172a;
    --muted: #475569;
    --soft: #64748b;
    --accent: #2563eb;
    --accent-2: #7c3aed;
    --accent-soft: #dbeafe;
    --green: #15803d;
    --green-bright: #16a34a;
    --green-soft: #dcfce7;
    --red: #b91c1c;
    --red-bright: #dc2626;
    --red-soft: #fee2e2;
    --amber: #b45309;
    --amber-bright: #d97706;
    --amber-soft: #fef3c7;
    --shadow-sm: 0 1px 3px rgba(15, 23, 42, 0.06), 0 1px 2px rgba(15, 23, 42, 0.04);
    --shadow-md: 0 10px 30px rgba(15, 23, 42, 0.12);
    --sidebar-w: 268px;
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  }}
  [data-theme="dark"] {{
    --bg: #070d19;
    --surface: #0f172a;
    --surface-alt: #182338;
    --border: #24324a;
    --text: #f1f5f9;
    --muted: #cbd5e1;
    --soft: #94a3b8;
    --accent: #60a5fa;
    --accent-2: #a78bfa;
    --accent-soft: #172a4f;
    --green: #4ade80;
    --green-bright: #22c55e;
    --green-soft: #0f3d23;
    --red: #f87171;
    --red-bright: #ef4444;
    --red-soft: #4c1419;
    --amber: #fbbf24;
    --amber-bright: #f59e0b;
    --amber-soft: #452809;
    --shadow-sm: 0 1px 3px rgba(0, 0, 0, 0.35);
    --shadow-md: 0 14px 36px rgba(0, 0, 0, 0.55);
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; font-family: var(--sans); background: var(--bg); color: var(--text); display: flex; min-height: 100vh; font-variant-numeric: tabular-nums; }}
  .sidebar {{ width: var(--sidebar-w); background: var(--surface); border-right: 1px solid var(--border); padding: 1.15rem 0.95rem; display: flex; flex-direction: column; gap: 1rem; position: sticky; top: 0; height: 100vh; overflow-y: auto; flex-shrink: 0; }}
  .brand {{ display: flex; align-items: center; justify-content: space-between; gap: 0.5rem; padding: 0 0.25rem; }}
  .brand-row {{ display: flex; align-items: center; gap: 0.55rem; }}
  .brand-logo {{ width: 32px; height: 32px; border-radius: 9px; background: linear-gradient(135deg, var(--accent), var(--accent-2)); color: #fff; display: grid; place-items: center; font-weight: 800; font-size: 0.95rem; box-shadow: var(--shadow-sm); flex-shrink: 0; }}
  .brand-title {{ font-size: 1.08rem; font-weight: 800; letter-spacing: -0.02em; }}
  .brand-sub {{ font-size: 0.7rem; color: var(--soft); text-transform: uppercase; letter-spacing: 0.06em; }}
  .nav-group {{ display: flex; flex-direction: column; gap: 0.28rem; }}
  .nav-label {{ font-size: 0.68rem; font-weight: 700; color: var(--soft); text-transform: uppercase; letter-spacing: 0.07em; padding: 0.35rem 0.5rem 0.15rem; }}
  .nav-btn {{ display: flex; align-items: center; justify-content: space-between; width: 100%; border: 1px solid transparent; background: transparent; color: var(--muted); padding: 0.54rem 0.68rem; border-radius: 9px; cursor: pointer; font-size: 0.86rem; font-weight: 500; text-align: left; transition: all 0.16s ease; }}
  .nav-btn:hover {{ background: var(--surface-alt); color: var(--text); transform: translateX(2px); }}
  .nav-btn.active {{ background: var(--accent-soft); color: var(--accent); font-weight: 700; border-color: color-mix(in srgb, var(--accent) 30%, transparent); }}
  .pill {{ display: inline-flex; align-items: center; gap: 0.25rem; padding: 0.14rem 0.52rem; border-radius: 999px; font-size: 0.72rem; font-weight: 700; white-space: nowrap; }}
  .pill-green {{ background: var(--green-soft); color: var(--green); }}
  .pill-red {{ background: var(--red-soft); color: var(--red); }}
  .pill-amber {{ background: var(--amber-soft); color: var(--amber); }}
  .pill-neutral {{ background: var(--surface-alt); color: var(--muted); }}
  .main {{ flex: 1; min-width: 0; display: flex; flex-direction: column; }}
  .topbar {{ background: color-mix(in srgb, var(--surface) 88%, transparent); backdrop-filter: blur(10px); border-bottom: 1px solid var(--border); padding: 0.72rem 1.4rem; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 0.75rem; position: sticky; top: 0; z-index: 15; }}
  .crumbs {{ display: flex; align-items: center; gap: 0.5rem; flex-wrap: wrap; font-size: 0.9rem; }}
  .controls {{ display: flex; align-items: center; gap: 0.45rem; flex-wrap: wrap; }}
  select, input[type="text"], input[type="number"] {{ background: var(--bg); color: var(--text); border: 1px solid var(--border); border-radius: 8px; padding: 0.38rem 0.62rem; font-size: 0.84rem; transition: border-color 0.15s; }}
  select:focus, input:focus {{ outline: none; border-color: var(--accent); }}
  .btn {{ background: var(--surface-alt); color: var(--text); border: 1px solid var(--border); border-radius: 8px; padding: 0.38rem 0.74rem; font-size: 0.82rem; font-weight: 600; cursor: pointer; display: inline-flex; align-items: center; gap: 0.35rem; transition: all 0.15s ease; }}
  .btn:hover {{ border-color: var(--accent); color: var(--accent); transform: translateY(-1px); }}
  .btn-primary {{ background: var(--accent); color: #fff; border-color: var(--accent); }}
  .btn-primary:hover {{ opacity: 0.92; color: #fff; }}
  .content {{ padding: 1.35rem 1.55rem 3.2rem; max-width: 1220px; width: 100%; margin: 0 auto; }}
  .section {{ display: none; }}
  .section.active {{ display: block; animation: fadeSlide 0.2s ease-out; }}
  @keyframes fadeSlide {{ from {{ opacity: 0; transform: translateY(5px); }} to {{ opacity: 1; transform: translateY(0); }} }}
  @keyframes drawerIn {{ from {{ transform: translateX(36px); opacity: 0; }} to {{ transform: translateX(0); opacity: 1; }} }}
  .banner {{ border-radius: 14px; padding: 1.15rem 1.3rem; border: 1px solid var(--border); background: var(--surface); box-shadow: var(--shadow-sm); margin-bottom: 1.2rem; display: grid; grid-template-columns: 1fr auto; align-items: center; gap: 1.2rem; }}
  .banner-promote {{ border-left: 5px solid var(--green-bright); background: linear-gradient(120deg, var(--surface) 60%, color-mix(in srgb, var(--green-soft) 45%, var(--surface))); }}
  .banner-reject {{ border-left: 5px solid var(--red-bright); background: linear-gradient(120deg, var(--surface) 60%, color-mix(in srgb, var(--red-soft) 45%, var(--surface))); }}
  .banner-inconclusive {{ border-left: 5px solid var(--amber-bright); background: linear-gradient(120deg, var(--surface) 60%, color-mix(in srgb, var(--amber-soft) 45%, var(--surface))); }}
  .hero-metrics {{ display: flex; align-items: center; gap: 1rem; }}
  .warn-bar {{ background: var(--amber-soft); color: var(--amber); border: 1px solid var(--amber); border-radius: 10px; padding: 0.65rem 1rem; font-weight: 600; font-size: 0.87rem; margin-bottom: 1rem; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(215px, 1fr)); gap: 0.9rem; margin-bottom: 1.2rem; }}
  .split-2 {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 1.1rem; margin-bottom: 1.2rem; }}
  .card {{ background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: 0.95rem 1.05rem; box-shadow: var(--shadow-sm); transition: transform 0.15s ease, border-color 0.15s ease; }}
  .card:hover {{ border-color: color-mix(in srgb, var(--accent) 40%, var(--border)); }}
  .card-label {{ font-size: 0.72rem; font-weight: 700; color: var(--soft); text-transform: uppercase; letter-spacing: 0.06em; }}
  .card-value {{ font-size: 1.5rem; font-weight: 800; margin-top: 0.28rem; letter-spacing: -0.02em; }}
  .card-sub {{ font-size: 0.81rem; color: var(--muted); margin-top: 0.3rem; line-height: 1.4; }}
  .panel {{ background: var(--surface); border: 1px solid var(--border); border-radius: 13px; padding: 1.05rem 1.2rem; box-shadow: var(--shadow-sm); margin-bottom: 1.2rem; overflow-x: auto; }}
  .panel h3 {{ margin: 0 0 0.8rem; font-size: 0.98rem; display: flex; align-items: center; justify-content: space-between; gap: 0.5rem; }}
  .panel-sub {{ font-size: 0.78rem; color: var(--soft); font-weight: 500; }}
  .toolbar {{ display: flex; flex-wrap: wrap; align-items: center; gap: 0.55rem; margin-bottom: 0.85rem; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 0.85rem; }}
  th, td {{ padding: 0.56rem 0.65rem; border-bottom: 1px solid var(--border); text-align: left; vertical-align: middle; }}
  th {{ font-size: 0.74rem; text-transform: uppercase; letter-spacing: 0.04em; color: var(--soft); background: var(--surface-alt); user-select: none; white-space: nowrap; }}
  th.sortable {{ cursor: pointer; }}
  th.sortable:hover {{ color: var(--accent); }}
  tr.clickable:hover {{ background: color-mix(in srgb, var(--accent-soft) 35%, var(--surface)); cursor: pointer; }}
  code {{ font-family: var(--mono); background: var(--surface-alt); padding: 0.1rem 0.34rem; border-radius: 5px; font-size: 0.82em; }}
  kbd {{ font-family: var(--mono); font-size: 0.7rem; background: var(--surface-alt); border: 1px solid var(--border); border-radius: 4px; padding: 0.06rem 0.32rem; color: var(--muted); }}
  .check-list {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 0.6rem; }}
  .check-item {{ display: flex; flex-direction: column; gap: 0.4rem; padding: 0.62rem 0.8rem; border: 1px solid var(--border); border-radius: 9px; background: var(--bg); font-size: 0.84rem; }}
  .check-top {{ display: flex; align-items: center; justify-content: space-between; gap: 0.5rem; width: 100%; }}
  .meter {{ width: 100%; height: 6px; border-radius: 999px; background: var(--surface-alt); overflow: hidden; }}
  .meter-fill {{ height: 100%; border-radius: 999px; transition: width 0.25s ease; }}
  .wtl-bar {{ display: flex; height: 12px; border-radius: 999px; overflow: hidden; background: var(--surface-alt); border: 1px solid var(--border); }}
  .wtl-win {{ background: var(--green-bright); }}
  .wtl-tie {{ background: #94a3b8; }}
  .wtl-loss {{ background: var(--red-bright); }}
  .hm-grid {{ display: grid; gap: 6px; overflow-x: auto; padding-bottom: 0.25rem; }}
  .hm-row {{ display: grid; gap: 6px; align-items: center; }}
  .hm-cell {{ border-radius: 8px; padding: 0.42rem 0.55rem; text-align: center; font-size: 0.78rem; font-weight: 700; border: 1px solid var(--border); cursor: pointer; transition: transform 0.12s; }}
  .hm-cell:hover {{ transform: scale(1.03); border-color: var(--accent); }}
  .svg-tooltip {{ position: fixed; pointer-events: none; background: var(--surface); color: var(--text); border: 1px solid var(--border); border-radius: 9px; padding: 0.5rem 0.7rem; font-size: 0.78rem; box-shadow: var(--shadow-md); z-index: 60; display: none; max-width: 280px; line-height: 1.4; }}
  .toast {{ position: fixed; bottom: 1.2rem; right: 1.2rem; background: var(--text); color: var(--bg); padding: 0.52rem 0.9rem; border-radius: 9px; font-size: 0.82rem; font-weight: 600; box-shadow: var(--shadow-md); opacity: 0; pointer-events: none; transition: opacity 0.18s; z-index: 70; }}
  .toast.show {{ opacity: 1; }}
  .drawer-backdrop {{ position: fixed; inset: 0; background: rgba(2, 6, 23, 0.55); backdrop-filter: blur(3px); display: none; justify-content: flex-end; z-index: 40; }}
  .drawer-backdrop.open {{ display: flex; }}
  .drawer {{ width: min(560px, 95vw); background: var(--surface); height: 100%; overflow-y: auto; padding: 1.35rem; border-left: 1px solid var(--border); display: flex; flex-direction: column; gap: 1rem; box-shadow: var(--shadow-md); animation: drawerIn 0.18s ease-out; }}
  .kv {{ display: grid; grid-template-columns: 165px 1fr; gap: 0.45rem 0.75rem; font-size: 0.84rem; }}
  .kv-k {{ color: var(--soft); font-weight: 600; }}
  @media (max-width: 880px) {{
    body {{ flex-direction: column; }}
    .sidebar {{ width: 100%; height: auto; position: static; flex-direction: row; flex-wrap: wrap; border-right: 0; border-bottom: 1px solid var(--border); }}
    .nav-group {{ flex-direction: row; flex-wrap: wrap; }}
    .banner {{ grid-template-columns: 1fr; }}
  }}
  @media print {{
    .sidebar, .topbar, .toolbar, #run-drawer-backdrop, .svg-tooltip, .toast {{ display: none !important; }}
    .section {{ display: block !important; page-break-inside: avoid; }}
    .panel, .card, .banner {{ box-shadow: none !important; }}
  }}
</style>
</head>
<body>
<aside class="sidebar">
  <div class="brand">
    <div class="brand-row">
      <div class="brand-logo">F</div>
      <div>
        <div class="brand-title">Forge Navigator</div>
        <div class="brand-sub" id="mode-label">Evaluation Workbench</div>
      </div>
    </div>
    <button class="btn" id="theme-btn" title="Toggle light/dark theme (shortcut: d)">Theme</button>
  </div>
  <div id="exp-switcher-wrap" style="display:none;">
    <div class="nav-label">Experiment</div>
    <select id="exp-select" style="width:100%;"></select>
  </div>
  <div class="nav-group" role="navigation" aria-label="Primary sections">
    <div class="nav-label">Navigate</div>
    <button class="nav-btn active" data-tab="overview"><span>1. Overview</span><span class="pill pill-neutral" id="nav-verdict-pill">-</span></button>
    <button class="nav-btn" data-tab="tasks"><span>2. Tasks &amp; Forest Plot</span><span class="pill pill-neutral" id="nav-tasks-pill">0</span></button>
    <button class="nav-btn" data-tab="runs"><span>3. Runs Explorer</span><span class="pill pill-neutral" id="nav-runs-pill">0</span></button>
    <button class="nav-btn" data-tab="trajectories"><span>4. Trajectories &amp; Failures</span><span class="pill pill-neutral" id="nav-fail-pill">0</span></button>
    <button class="nav-btn" data-tab="compare"><span>5. Compare &amp; Power</span><span class="pill pill-neutral" id="nav-arms-pill">2</span></button>
    <button class="nav-btn" data-tab="provenance"><span>6. Provenance &amp; Audit</span><span class="pill pill-neutral" id="nav-verify-pill">-</span></button>
  </div>
  <div class="card" style="margin-top:auto;padding:0.8rem;">
    <div class="card-label">Shortcuts &amp; Workflow</div>
    <div class="card-sub" style="margin-top:0.35rem;">
      <div><kbd>1</kbd>&ndash;<kbd>6</kbd> switch tabs &bull; <kbd>/</kbd> search</div>
      <div><kbd>d</kbd> toggle theme &bull; <kbd>Esc</kbd> close drawer</div>
      <div style="margin-top:0.35rem;">Click any bar, heatmap cell, scatter dot, or table row to inspect details.</div>
    </div>
  </div>
</aside>

<div class="main">
  <header class="topbar">
    <div class="crumbs">
      <strong id="hdr-exp">-</strong>
      <span class="pill pill-neutral" id="hdr-phase">-</span>
      <span class="pill pill-neutral" id="hdr-model">-</span>
      <span style="color:var(--soft);" id="hdr-view">Overview</span>
    </div>
    <div class="controls">
      <label style="font-size:0.8rem;color:var(--soft);">Base <select id="base-cond"></select></label>
      <label style="font-size:0.8rem;color:var(--soft);">Treat <select id="treat-cond"></select></label>
      <button class="btn" id="jump-failures-btn">View Failures</button>
      <button class="btn" id="copy-json-btn">Copy JSON</button>
    </div>
  </header>

  <main class="content">
    <div id="phase-warn" class="warn-bar" style="display:none;"></div>

    <section id="tab-overview" class="section active">
      <div class="banner" id="verdict-banner"></div>
      <div class="grid" id="kpi-grid"></div>
      <div class="split-2">
        <div class="panel">
          <h3><span>Arm Pass-Rate Comparison</span><span class="panel-sub" id="arms-summary-sub">All planned arms</span></h3>
          <div id="arm-bars"></div>
        </div>
        <div class="panel">
          <h3><span>Paired Task Outcome Balance</span><span class="panel-sub" id="wtl-sub">Skill vs Baseline</span></h3>
          <div id="wtl-panel"></div>
        </div>
      </div>
      <div class="panel">
        <h3><span>Guardrails &amp; Experiment Health</span><span class="panel-sub">Observed values vs rule thresholds</span></h3>
        <div class="check-list" id="guardrail-list"></div>
      </div>
      <div class="panel">
        <h3><span>Family Breakdown</span><span class="panel-sub">Click a family row to inspect its tasks</span></h3>
        <table id="family-table"></table>
      </div>
    </section>

    <section id="tab-tasks" class="section">
      <div class="panel">
        <h3><span>Per-Task Pass-Rate Effect Forest Plot</span><span class="panel-sub">Hover for metrics &bull; Click a row to filter Runs</span></h3>
        <div id="forest-wrap"></div>
      </div>
      <div class="panel">
        <h3><span>Task &times; Condition Pass-Rate Matrix</span><span class="panel-sub">Click any cell to open matching runs</span></h3>
        <div id="task-heatmap"></div>
      </div>
      <div class="panel">
        <div class="toolbar">
          <input type="text" id="task-search" placeholder="Search task_id... (/)"/>
          <select id="task-family-filter"><option value="">All families</option></select>
          <select id="task-sort">
            <option value="delta_desc">Sort: Delta (high to low)</option>
            <option value="delta_asc">Sort: Delta (low to high)</option>
            <option value="name">Sort: Task ID</option>
          </select>
        </div>
        <table id="tasks-table"></table>
      </div>
    </section>

    <section id="tab-runs" class="section">
      <div class="panel">
        <div class="toolbar">
          <input type="text" id="run-search" placeholder="Filter by task or run_id... (/)"/>
          <select id="run-cond-filter"><option value="">All conditions</option></select>
          <select id="run-status-filter">
            <option value="">All statuses</option>
            <option value="passed">passed</option>
            <option value="failed">failed</option>
            <option value="regressed">regressed</option>
            <option value="agent_error">agent_error</option>
            <option value="agent_timeout">agent_timeout</option>
            <option value="grader_error">grader_error</option>
            <option value="infra_error">infra_error</option>
            <option value="pending">pending</option>
          </select>
          <label style="font-size:0.84rem;display:inline-flex;align-items:center;gap:0.3rem;">
            <input type="checkbox" id="run-tamper-only"/> Tamper only
          </label>
          <button class="btn" id="run-clear-btn">Reset</button>
          <button class="btn" id="run-export-btn">Export Filtered CSV</button>
          <span id="run-count-label" style="font-size:0.82rem;color:var(--soft);margin-left:auto;"></span>
        </div>
        <table id="runs-table"></table>
      </div>
    </section>

    <section id="tab-trajectories" class="section">
      <div class="split-2">
        <div class="panel">
          <h3><span>Failure Taxonomy Chart</span><span class="panel-sub">Click a bar to filter failed runs</span></h3>
          <div id="failure-bars"></div>
        </div>
        <div class="panel">
          <h3><span>Latency vs Token Spend Scatter</span><span class="panel-sub">Click any dot to inspect that run</span></h3>
          <div id="scatter-wrap"></div>
        </div>
      </div>
      <div class="panel">
        <h3>Behavioral Trajectory Discipline by Condition</h3>
        <table id="traj-table"></table>
      </div>
    </section>

    <section id="tab-compare" class="section">
      <div class="panel">
        <h3><span>Pairwise Arm Comparison</span><span class="panel-sub" id="cmp-mode-sub">Works offline &amp; live</span></h3>
        <div class="toolbar" id="compare-controls">
          <label style="font-size:0.84rem;">Arm A <select id="cmp-a"></select></label>
          <label style="font-size:0.84rem;">Arm B <select id="cmp-b"></select></label>
          <button class="btn btn-primary" id="cmp-run-btn">Compare Arms</button>
        </div>
        <div id="compare-output"></div>
      </div>
      <div class="panel">
        <h3><span>Power &amp; Sample-Size Simulator</span><span class="panel-sub" id="pwr-mode-sub">Design curve across task counts</span></h3>
        <div class="toolbar" id="power-controls">
          <label style="font-size:0.82rem;">Tasks <input type="number" id="pwr-tasks" value="15" min="1" max="200" style="width:72px;"/></label>
          <label style="font-size:0.82rem;">Trials/cond <input type="number" id="pwr-trials" value="5" min="1" max="50" style="width:68px;"/></label>
          <label style="font-size:0.82rem;">Assumed Effect (pp) <input type="number" id="pwr-effect" value="15" min="0" max="100" step="1" style="width:72px;"/></label>
          <label style="font-size:0.82rem;">Min Effect (pp) <input type="number" id="pwr-min" value="3" min="0" max="100" step="0.5" style="width:72px;"/></label>
          <button class="btn btn-primary" id="pwr-run-btn">Simulate Power</button>
        </div>
        <div id="power-output"></div>
        <div id="power-curve-wrap" style="margin-top:0.9rem;"></div>
      </div>
    </section>

    <section id="tab-provenance" class="section">
      <div class="panel">
        <h3>Reproducibility &amp; Audit Checks</h3>
        <div class="check-list" id="verify-list"></div>
      </div>
      <div class="panel">
        <h3><span>Cryptographic Hashes</span><span class="panel-sub">Click any hash to copy</span></h3>
        <div id="hash-table"></div>
      </div>
      <div class="panel">
        <h3><span>Freeze History</span><span class="panel-sub" id="freeze-count-sub">0 freezes</span></h3>
        <div id="freeze-table"></div>
      </div>
    </section>
  </main>
</div>

<div class="drawer-backdrop" id="run-drawer-backdrop">
  <div class="drawer" role="dialog" aria-label="Run details">
    <div style="display:flex;justify-content:space-between;align-items:center;gap:0.5rem;">
      <h3 style="margin:0;" id="drawer-title">Run Details</h3>
      <div style="display:flex;gap:0.4rem;">
        <button class="btn" id="drawer-copy-btn">Copy JSON</button>
        <button class="btn" id="drawer-close-btn">Close</button>
      </div>
    </div>
    <div id="drawer-body"></div>
  </div>
</div>
<div class="svg-tooltip" id="svg-tooltip"></div>
<div class="toast" id="toast"></div>

<script id="forge-data" type="application/json">{safe_json}</script>
<script>
(function() {{
  let STATE = JSON.parse(document.getElementById("forge-data").textContent);
  let activeTab = "overview";
  let activeDrawerRun = null;
  let runSort = {{ col: "pos", dir: "asc" }};
  let taskHeaderSort = null;
  const TAB_ORDER = ["overview", "tasks", "runs", "trajectories", "compare", "provenance"];
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}}[c]));
  const fmt = (v, suffix = "") => v === null || v === undefined ? "n/a" : (typeof v === "number" && !Number.isInteger(v) ? v.toFixed(2) : String(v)) + suffix;
  const pill = (text, kind = "neutral") => `<span class="pill pill-${{kind}}">${{esc(text)}}</span>`;
  const medianOf = (arr) => {{
    const s = arr.filter((x) => x !== null && x !== undefined && Number.isFinite(x)).slice().sort((a, b) => a - b);
    if (!s.length) return null;
    const mid = Math.floor(s.length / 2);
    return s.length % 2 ? s[mid] : (s[mid - 1] + s[mid]) / 2;
  }};
  const toastEl = document.getElementById("toast");
  let toastTimer = null;
  function showToast(msg) {{
    toastEl.textContent = msg;
    toastEl.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toastEl.classList.remove("show"), 1600);
  }}

  // SVG hover tooltip helper
  const tipEl = document.getElementById("svg-tooltip");
  function bindTooltips(container) {{
    container.querySelectorAll("[data-tip]").forEach((el) => {{
      el.onmouseenter = (e) => {{
        tipEl.innerHTML = el.dataset.tip;
        tipEl.style.display = "block";
        moveTip(e);
      }};
      el.onmousemove = moveTip;
      el.onmouseleave = () => {{ tipEl.style.display = "none"; }};
    }});
  }}
  function moveTip(e) {{
    const x = Math.min(window.innerWidth - 295, e.clientX + 14);
    const y = Math.min(window.innerHeight - 120, e.clientY + 14);
    tipEl.style.left = x + "px";
    tipEl.style.top = y + "px";
  }}

  // Theme toggle
  const savedTheme = localStorage.getItem("forge-theme") || "light";
  document.documentElement.setAttribute("data-theme", savedTheme);
  function toggleTheme() {{
    const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    localStorage.setItem("forge-theme", next);
    showToast(`Theme: ${{next}}`);
  }}
  document.getElementById("theme-btn").onclick = toggleTheme;

  // Tab navigation
  const TAB_TITLES = {{
    overview: "Overview",
    tasks: "Tasks & Forest Plot",
    runs: "Runs Explorer",
    trajectories: "Trajectories & Failures",
    compare: "Compare & Power",
    provenance: "Provenance & Audit"
  }};
  function switchTab(tab) {{
    activeTab = tab;
    document.querySelectorAll(".nav-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
    document.querySelectorAll(".section").forEach((s) => s.classList.toggle("active", s.id === "tab-" + tab));
    document.getElementById("hdr-view").textContent = TAB_TITLES[tab] || tab;
    tipEl.style.display = "none";
  }}
  document.querySelectorAll(".nav-btn").forEach((b) => b.onclick = () => switchTab(b.dataset.tab));

  document.getElementById("jump-failures-btn").onclick = () => {{
    document.getElementById("run-status-filter").value = "failed";
    renderRuns();
    switchTab("runs");
  }};
  document.getElementById("copy-json-btn").onclick = async () => {{
    try {{
      await navigator.clipboard.writeText(JSON.stringify(STATE.report || STATE, null, 2));
      showToast("Copied report JSON");
    }} catch (_) {{}}
  }};

  // Drawer
  const backdrop = document.getElementById("run-drawer-backdrop");
  document.getElementById("drawer-close-btn").onclick = () => backdrop.classList.remove("open");
  backdrop.onclick = (e) => {{ if (e.target === backdrop) backdrop.classList.remove("open"); }};
  document.getElementById("drawer-copy-btn").onclick = async () => {{
    if (!activeDrawerRun) return;
    try {{
      await navigator.clipboard.writeText(JSON.stringify(activeDrawerRun, null, 2));
      showToast("Copied run JSON");
    }} catch (_) {{}}
  }};

  // Keyboard shortcuts
  document.addEventListener("keydown", (e) => {{
    const tag = (e.target && e.target.tagName) ? e.target.tagName.toLowerCase() : "";
    if (e.key === "Escape") {{
      backdrop.classList.remove("open");
      tipEl.style.display = "none";
      return;
    }}
    if (tag === "input" || tag === "select" || tag === "textarea") return;
    if (e.key >= "1" && e.key <= "6") {{
      switchTab(TAB_ORDER[Number(e.key) - 1]);
    }} else if (e.key === "d") {{
      toggleTheme();
    }} else if (e.key === "/") {{
      e.preventDefault();
      if (activeTab === "tasks") document.getElementById("task-search").focus();
      else {{ switchTab("runs"); document.getElementById("run-search").focus(); }}
    }}
  }});

  function openRunDrawer(run) {{
    activeDrawerRun = run;
    document.getElementById("drawer-title").textContent = `${{run.task_id}} (${{run.condition}} #${{run.trial}})`;
    const sub = run.subtests_total !== null ? `${{run.subtests_passed}}/${{run.subtests_total}}` : "n/a";
    const churn = run.lines_added !== null ? `+${{run.lines_added}} / -${{run.lines_deleted}} (${{run.files_modified}} files)` : "n/a";
    let tokenBarHtml = "n/a";
    if (run.tokens !== null) {{
      const inp = run.input_tokens || 0;
      const cac = Math.min(inp, run.cached_input_tokens || 0);
      const uncached = Math.max(0, inp - cac);
      const out = run.output_tokens || 0;
      const sum = Math.max(1, uncached + cac + out);
      tokenBarHtml = `
        <div>${{run.tokens.toLocaleString()}} (${{inp}} in / ${{cac}} cached / ${{out}} out)</div>
        <div class="wtl-bar" style="margin-top:0.35rem;height:8px;">
          <div style="width:${{(uncached / sum * 100).toFixed(1)}}%;background:var(--accent);" title="Uncached input"></div>
          <div style="width:${{(cac / sum * 100).toFixed(1)}}%;background:var(--green-bright);" title="Cached input"></div>
          <div style="width:${{(out / sum * 100).toFixed(1)}}%;background:var(--amber-bright);" title="Output"></div>
        </div>`;
    }}
    const rows = [
      ["Run ID", `<code>${{esc(run.run_id || "pending")}}</code>`],
      ["Status", pill(run.status, run.status === "passed" ? "green" : (run.status === "regressed" || run.status === "failed" ? "red" : "amber"))],
      ["Failure Category", run.failure_category ? pill(run.failure_category, "amber") : "none"],
      ["Task / Family", `<code>${{esc(run.task_id)}}</code> &bull; ${{esc(run.family)}}`],
      ["Condition / Trial", `<code>${{esc(run.condition)}}</code> &bull; trial ${{run.trial}} (attempts=${{run.attempts}})`],
      ["Subtests", sub],
      ["Regression Suite", run.regression_status ? pill(run.regression_status, run.regression_status === "passed" ? "green" : "red") : "not configured"],
      ["Tamper Detected", run.tamper_detected ? pill("YES: " + run.protected_paths_modified, "red") : pill("clean", "green")],
      ["Patch Churn", churn],
      ["Patch SHA-256", run.patch_sha256 ? `<code>${{esc(run.patch_sha256)}}</code>` : "n/a"],
      ["Tokens Breakdown", tokenBarHtml],
      ["Wall Time / Cmds", `${{fmt(run.wall_seconds, "s")}} &bull; ${{fmt(run.command_count)}} cmds`],
      ["Trajectory", run.turns_count !== null ? `turns=${{run.turns_count}}, cmds_before_edit=${{run.commands_before_first_edit}}, verify_after_edit=${{run.verify_after_last_edit}}` : "unparsed / cmd"],
      ["Tool Mix", run.tool_calls_json ? `<code>${{esc(run.tool_calls_json)}}</code>` : "n/a"],
      ["Snapshot Tree", run.snapshot_tree_sha ? `<code>${{esc(run.snapshot_tree_sha)}}</code>` : "n/a"]
    ];
    const logsBlock = (STATE.mode === "live" && run.run_id)
      ? `<div style="margin-top:0.75rem;"><button class="btn" id="load-logs-btn">Load Run Logs</button><div id="drawer-logs" style="margin-top:0.5rem;"></div></div>`
      : "";
    document.getElementById("drawer-body").innerHTML = `<div class="kv">${{rows.map(([k, v]) => `<div class="kv-k">${{k}}</div><div>${{v}}</div>`).join("")}}</div>${{logsBlock}}`;
    if (STATE.mode === "live" && run.run_id) {{
      document.getElementById("load-logs-btn").onclick = async () => {{
        const logsEl = document.getElementById("drawer-logs");
        logsEl.textContent = "Loading logs...";
        const res = await fetch("/api/run-logs?" + new URLSearchParams({{ id: run.run_id }}).toString());
        const data = await res.json();
        if (!res.ok) {{ logsEl.innerHTML = pill(data.error || "Failed to load logs", "red"); return; }}
        const entries = Object.entries(data.logs || {{}}).filter(([, v]) => v !== null);
        if (!entries.length) {{ logsEl.innerHTML = `<p style="color:var(--soft);font-size:0.84rem;">Log files are no longer present on disk.</p>`; return; }}
        logsEl.innerHTML = entries.map(([name, text]) => `<div style="margin-top:0.5rem;"><strong><code>${{esc(name)}}</code></strong><pre style="background:var(--surface-alt);padding:0.6rem;border-radius:7px;overflow:auto;max-height:200px;font-size:0.76rem;white-space:pre-wrap;">${{esc(text || "(empty)")}}</pre></div>`).join("");
      }};
    }}
    backdrop.classList.add("open");
  }}

  function renderAll() {{
    const exp = STATE.experiment;
    const rep = STATE.report;
    document.getElementById("mode-label").textContent = STATE.mode === "live" ? `Live DB: ${{STATE.db_name}}` : `Static Report: ${{STATE.db_name}}`;
    document.getElementById("hdr-exp").textContent = exp.experiment_id;
    document.getElementById("hdr-phase").textContent = exp.phase.toUpperCase();
    document.getElementById("hdr-phase").className = "pill " + (exp.phase === "final" ? "pill-green" : "pill-amber");
    document.getElementById("hdr-model").textContent = `${{exp.agent_name}}${{exp.model ? " / " + exp.model : ""}}`;

    const warnEl = document.getElementById("phase-warn");
    if (rep && rep.phase_warning) {{
      warnEl.textContent = rep.phase_warning;
      warnEl.style.display = "block";
    }} else {{
      warnEl.style.display = "none";
    }}

    const expWrap = document.getElementById("exp-switcher-wrap");
    const expSelect = document.getElementById("exp-select");
    if (STATE.mode === "live" && STATE.available_experiments.length > 0) {{
      expWrap.style.display = "block";
      expSelect.innerHTML = STATE.available_experiments.map((e) =>
        `<option value="${{esc(e.experiment_id)}}"${{e.experiment_id === exp.experiment_id ? " selected" : ""}}>${{esc(e.experiment_id)}} (${{e.completed_runs}}/${{e.planned_runs}})</option>`
      ).join("");
    }} else {{
      expWrap.style.display = "none";
    }}

    const condOpts = exp.conditions.map((c) => `<option value="${{esc(c)}}">${{esc(c)}}</option>`).join("");
    document.getElementById("base-cond").innerHTML = condOpts;
    document.getElementById("treat-cond").innerHTML = condOpts;
    document.getElementById("base-cond").value = exp.baseline_condition;
    document.getElementById("treat-cond").value = exp.treatment_condition;
    document.getElementById("cmp-a").innerHTML = condOpts;
    document.getElementById("cmp-b").innerHTML = condOpts;
    document.getElementById("cmp-a").value = exp.baseline_condition;
    document.getElementById("cmp-b").value = exp.treatment_condition;
    document.getElementById("run-cond-filter").innerHTML = `<option value="">All conditions</option>` + condOpts;

    const verdict = rep ? rep.verdict : "SINGLE-ARM";
    const vKind = verdict === "PROMOTE" ? "green" : (verdict === "REJECT" ? "red" : "amber");
    const vp = document.getElementById("nav-verdict-pill");
    vp.textContent = verdict;
    vp.className = "pill pill-" + vKind;
    document.getElementById("nav-tasks-pill").textContent = rep ? rep.n_tasks : 0;
    document.getElementById("nav-runs-pill").textContent = STATE.runs.length;
    const failCount = STATE.runs.filter((r) => r.status !== "passed" && r.status !== "pending").length;
    const fp = document.getElementById("nav-fail-pill");
    fp.textContent = failCount;
    fp.className = "pill " + (failCount ? "pill-amber" : "pill-green");
    document.getElementById("nav-arms-pill").textContent = exp.conditions.length;
    const vfy = document.getElementById("nav-verify-pill");
    vfy.textContent = STATE.verification.ok ? "PASS" : "CHECK";
    vfy.className = "pill " + (STATE.verification.ok ? "pill-green" : "pill-red");

    renderOverview();
    renderTasks();
    renderRuns();
    renderTrajectories();
    renderProvenance();
    renderCompareAndPowerInitial();
  }}

  function computeConditionSummary() {{
    const byCond = {{}};
    for (const c of STATE.experiment.conditions) byCond[c] = {{ total: 0, passed: 0, tokens: [], wall: [] }};
    for (const r of STATE.runs) {{
      if (!byCond[r.condition]) byCond[r.condition] = {{ total: 0, passed: 0, tokens: [], wall: [] }};
      if (r.status === "pending") continue;
      byCond[r.condition].total += 1;
      if (r.status === "passed") byCond[r.condition].passed += 1;
      if (r.tokens !== null) byCond[r.condition].tokens.push(r.tokens);
      if (r.wall_seconds !== null) byCond[r.condition].wall.push(r.wall_seconds);
    }}
    return byCond;
  }}

  function renderOverview() {{
    const rep = STATE.report;
    const banner = document.getElementById("verdict-banner");
    const kpi = document.getElementById("kpi-grid");
    const gList = document.getElementById("guardrail-list");
    const fTable = document.getElementById("family-table");
    const armBars = document.getElementById("arm-bars");
    const wtlPanel = document.getElementById("wtl-panel");

    // Arm pass-rate chart (works even for single-arm)
    const byCond = computeConditionSummary();
    armBars.innerHTML = Object.entries(byCond).map(([cond, d]) => {{
      const pct = d.total ? (d.passed / d.total * 100) : 0;
      const medTok = medianOf(d.tokens);
      const medWall = medianOf(d.wall);
      const col = cond === STATE.experiment.treatment_condition ? "var(--green-bright)" : (cond === STATE.experiment.baseline_condition ? "var(--soft)" : "var(--accent)");
      return `
        <div style="margin-bottom:0.7rem;">
          <div style="display:flex;justify-content:space-between;font-size:0.84rem;margin-bottom:0.22rem;">
            <span><code>${{esc(cond)}}</code> &mdash; <strong>${{pct.toFixed(1)}}%</strong> (${{d.passed}}/${{d.total}})</span>
            <span style="color:var(--soft);">${{medTok !== null ? Math.round(medTok) + " tok" : "tok n/a"}} &bull; ${{medWall !== null ? medWall.toFixed(2) + "s" : "s n/a"}}</span>
          </div>
          <div class="meter" style="height:9px;"><div class="meter-fill" style="width:${{pct.toFixed(1)}}%;background:${{col}};"></div></div>
        </div>`;
    }}).join("");

    if (!rep) {{
      banner.className = "banner";
      banner.innerHTML = `<div><strong>Single-arm experiment</strong> &mdash; select two distinct conditions to compute comparative statistics.</div><div></div>`;
      kpi.innerHTML = ""; gList.innerHTML = ""; fTable.innerHTML = ""; wtlPanel.innerHTML = `<p style="color:var(--soft);font-size:0.84rem;">Requires baseline &amp; treatment arms.</p>`;
      return;
    }}
    const vKind = rep.verdict === "PROMOTE" ? "green" : (rep.verdict === "REJECT" ? "red" : "amber");
    banner.className = "banner " + (rep.verdict === "PROMOTE" ? "banner-promote" : (rep.verdict === "REJECT" ? "banner-reject" : "banner-inconclusive"));

    // Radial SVG gauge for treatment vs baseline pass rate
    const bSummary = byCond[STATE.experiment.baseline_condition] || {{ passed: 0, total: 0 }};
    const tSummary = byCond[STATE.experiment.treatment_condition] || {{ passed: 0, total: 0 }};
    const tRate = tSummary.total ? (tSummary.passed / tSummary.total) : 0;
    const bRate = bSummary.total ? (bSummary.passed / bSummary.total) : 0;
    const rad = 32, circ = 2 * Math.PI * rad;
    const tDash = (tRate * circ).toFixed(1), bDash = (bRate * circ).toFixed(1);
    const ringColor = rep.verdict === "PROMOTE" ? "var(--green-bright)" : (rep.verdict === "REJECT" ? "var(--red-bright)" : "var(--amber-bright)");
    const ciMin = -50, ciMax = 100;
    const clampPct = (v) => Math.max(0, Math.min(100, ((v - ciMin) / (ciMax - ciMin)) * 100));
    const zeroPos = clampPct(0), threshPos = clampPct(rep.rule.min_effect_pp || 0);
    const ciLoPos = rep.ci_lo_pp !== null ? clampPct(rep.ci_lo_pp) : zeroPos;
    const ciHiPos = rep.ci_hi_pp !== null ? clampPct(rep.ci_hi_pp) : zeroPos;
    const estPos = rep.estimate_pp !== null ? clampPct(rep.estimate_pp) : zeroPos;

    banner.innerHTML = `
      <div>
        <div style="display:flex;align-items:center;gap:0.65rem;flex-wrap:wrap;">
          ${{pill(rep.verdict, vKind)}}
          <strong style="font-size:1.05rem;">${{esc(STATE.experiment.treatment_condition)}} vs ${{esc(STATE.experiment.baseline_condition)}}</strong>
          <span style="color:var(--soft);font-size:0.86rem;">${{rep.n_tasks}} tasks &bull; ${{rep.pending_runs}} pending</span>
        </div>
        <div style="margin-top:0.45rem;font-size:0.86rem;color:var(--muted);">Reasons: <code>${{esc(rep.reasons.join("; "))}}</code></div>
        <div style="margin-top:0.7rem;max-width:440px;">
          <div style="display:flex;justify-content:space-between;font-size:0.72rem;color:var(--soft);margin-bottom:0.22rem;">
            <span>95% Effect Interval vs +${{fmt(rep.rule.min_effect_pp, " pp")}} rule</span>
            <span>${{fmt(rep.ci_lo_pp)}} to ${{fmt(rep.ci_hi_pp)}} pp</span>
          </div>
          <div style="position:relative;height:14px;background:var(--surface-alt);border-radius:999px;border:1px solid var(--border);">
            <div style="position:absolute;left:${{zeroPos.toFixed(1)}}%;top:0;bottom:0;width:1px;background:var(--soft);"></div>
            <div style="position:absolute;left:${{threshPos.toFixed(1)}}%;top:-2px;bottom:-2px;width:2px;background:var(--amber-bright);" title="Min effect threshold"></div>
            <div style="position:absolute;left:${{ciLoPos.toFixed(1)}}%;width:${{Math.max(1.5, ciHiPos - ciLoPos).toFixed(1)}}%;top:3px;bottom:3px;border-radius:999px;background:${{ringColor}};opacity:0.65;"></div>
            <div style="position:absolute;left:${{estPos.toFixed(1)}}%;top:1px;width:10px;height:10px;margin-left:-5px;border-radius:50%;background:${{ringColor}};border:2px solid var(--surface);"></div>
          </div>
        </div>
        <div style="margin-top:0.4rem;font-size:0.76rem;color:var(--soft);">${{esc(rep.regression_rate_limitation)}}</div>
      </div>
      <div class="hero-metrics">
        <svg width="84" height="84" viewBox="0 0 84 84" aria-label="Pass rate ring">
          <circle cx="42" cy="42" r="${{rad}}" fill="none" stroke="var(--surface-alt)" stroke-width="8"/>
          <circle cx="42" cy="42" r="${{rad}}" fill="none" stroke="var(--soft)" stroke-width="4" opacity="0.45" stroke-dasharray="${{bDash}} ${{circ}}" transform="rotate(-90 42 42)"/>
          <circle cx="42" cy="42" r="${{rad}}" fill="none" stroke="${{ringColor}}" stroke-width="8" stroke-linecap="round" stroke-dasharray="${{tDash}} ${{circ}}" transform="rotate(-90 42 42)"/>
          <text x="42" y="40" text-anchor="middle" fill="var(--text)" font-size="13" font-weight="800">${{(tRate * 100).toFixed(0)}}%</text>
          <text x="42" y="53" text-anchor="middle" fill="var(--soft)" font-size="9">vs ${{(bRate * 100).toFixed(0)}}%</text>
        </svg>
      </div>
    `;

    const perm = rep.permutation_test;
    const wil = rep.wilcoxon_test;
    const wtl = rep.win_tie_loss;
    const tel = rep.telemetry;
    const sat = rep.saturation;
    const wilStr = (wil && wil.two_sided_p !== null && wil.two_sided_p !== undefined)
      ? ` &bull; wilcoxon p=${{fmt(wil.two_sided_p)}}`
      : "";
    const wtlStr = wtl ? ` &bull; W/T/L ${{wtl.skill_wins}}/${{wtl.ties}}/${{wtl.baseline_wins}}` : "";
    const cacheStr = (tel && tel.baseline && tel.skill && (tel.baseline.cache_hit_rate_pct !== null || tel.skill.cache_hit_rate_pct !== null))
      ? ` &bull; Cache ${{fmt(tel.baseline.cache_hit_rate_pct, "%")}}/${{fmt(tel.skill.cache_hit_rate_pct, "%")}}`
      : "";
    kpi.innerHTML = `
      <div class="card">
        <div class="card-label">Mean Task Effect</div>
        <div class="card-value" style="color:${{rep.estimate_pp > 0 ? "var(--green)" : (rep.estimate_pp < 0 ? "var(--red)" : "var(--text)")}};">${{rep.estimate_pp > 0 ? "+" : ""}}${{fmt(rep.estimate_pp, " pp")}}</div>
        <div class="card-sub">95% CI ${{fmt(rep.ci_lo_pp)}} to ${{fmt(rep.ci_hi_pp)}} pp<br/>perm p=${{fmt(perm.two_sided_p)}} (${{esc(perm.method)}})${{wilStr}}</div>
      </div>
      <div class="card">
        <div class="card-label">Subtest Partial Credit</div>
        <div class="card-value">${{rep.subtest_estimate_pp > 0 ? "+" : ""}}${{fmt(rep.subtest_estimate_pp, " pp")}}</div>
        <div class="card-sub">95% CI ${{fmt(rep.subtest_ci_lo_pp)}} to ${{fmt(rep.subtest_ci_hi_pp)}} pp${{wtlStr}}</div>
      </div>
      <div class="card">
        <div class="card-label">Token &amp; Latency Change</div>
        <div class="card-value">${{tel.relative_token_change_pct > 0 ? "+" : ""}}${{fmt(tel.relative_token_change_pct, "%")}}</div>
        <div class="card-sub">Token CI ${{fmt(tel.relative_token_ci_lo_pct)}} to ${{fmt(tel.relative_token_ci_hi_pct)}}%<br/>Wall Δ ${{fmt(tel.relative_wall_change_pct, "%")}} &bull; Churn Δ ${{fmt(tel.relative_patch_churn_change_pct, "%")}}${{cacheStr}}</div>
      </div>
      <div class="card">
        <div class="card-label">Calibration &amp; Headroom</div>
        <div class="card-value">${{esc(sat.status)}}</div>
        <div class="card-sub">Ceiling ${{sat.baseline_ceiling_tasks}}/${{rep.n_tasks}} &bull; Discordant ${{sat.discordant_tasks}}<br/>Headroom ${{fmt(sat.max_possible_gain_pp, " pp")}}</div>
      </div>
    `;

    // W/T/L stacked panel
    if (wtl) {{
      const totWtl = Math.max(1, wtl.skill_wins + wtl.ties + wtl.baseline_wins);
      const wP = (wtl.skill_wins / totWtl * 100).toFixed(1);
      const tP = (wtl.ties / totWtl * 100).toFixed(1);
      const lP = (wtl.baseline_wins / totWtl * 100).toFixed(1);
      wtlPanel.innerHTML = `
        <div class="wtl-bar" style="height:16px;margin-bottom:0.75rem;">
          <div class="wtl-win" style="width:${{wP}}%;" title="Treatment wins: ${{wtl.skill_wins}}"></div>
          <div class="wtl-tie" style="width:${{tP}}%;" title="Ties: ${{wtl.ties}}"></div>
          <div class="wtl-loss" style="width:${{lP}}%;" title="Baseline wins: ${{wtl.baseline_wins}}"></div>
        </div>
        <div style="display:flex;justify-content:space-between;flex-wrap:wrap;gap:0.5rem;font-size:0.84rem;">
          <span>${{pill("Skill Wins: " + wtl.skill_wins, "green")}}</span>
          <span>${{pill("Ties: " + wtl.ties, "neutral")}}</span>
          <span>${{pill("Baseline Wins: " + wtl.baseline_wins, "red")}}</span>
        </div>
        <div style="margin-top:0.65rem;font-size:0.78rem;color:var(--soft);">
          Paired non-parametric p: <strong>wilcoxon=${{wil ? fmt(wil.two_sided_p) : "n/a"}}</strong> &bull; sign-flip perm=${{fmt(perm.two_sided_p)}}
        </div>`;
    }}

    const checks = [
      ["Experiment Health", rep.health.ok, `B crash ${{fmt(rep.health.baseline.crash_rate_pct, "%")}} / S crash ${{fmt(rep.health.skill.crash_rate_pct, "%")}}`, Math.max(rep.health.baseline.crash_rate_pct || 0, rep.health.skill.crash_rate_pct || 0) / Math.max(1, rep.rule.max_crash_rate_pct || 5)],
      ["Token Guardrail", rep.guardrails.token_ok, `max +${{rep.rule.max_token_increase_pct}}%`, Math.max(0, (tel.relative_token_change_pct || 0)) / Math.max(1, rep.rule.max_token_increase_pct || 25)],
      ["Task Drop Guardrail", rep.guardrails.task_drop_ok, `max -${{rep.rule.max_task_drop_pp}} pp`, null],
      ["Regression Guardrail", rep.guardrails.regression_ok, `skill reg ${{fmt(rep.health.skill.regression_rate_pct, "%")}}`, (rep.health.skill.regression_rate_pct || 0) / Math.max(1, rep.rule.max_regression_rate_pct || 5)],
      ["Tamper Guardrail", rep.guardrails.tamper_ok, `skill tamper ${{fmt(rep.health.skill.tamper_rate_pct, "%")}}`, rep.health.skill.tamper_rate_pct ? 1 : 0],
      ["Sample Size", rep.enough_data, `${{rep.n_tasks}}/${{rep.rule.min_tasks}} tasks`, Math.min(1, rep.n_tasks / Math.max(1, rep.rule.min_tasks || 1))]
    ];
    gList.innerHTML = checks.map(([name, ok, detail, ratio]) => {{
      const fillPct = ratio === null ? (ok ? 100 : 100) : Math.min(100, Math.round(ratio * 100));
      const fillCol = ok ? "var(--green-bright)" : "var(--red-bright)";
      return `
        <div class="check-item">
          <div class="check-top">
            <div><strong>${{name}}</strong><div style="font-size:0.75rem;color:var(--soft);">${{esc(detail)}}</div></div>
            ${{pill(ok ? "OK" : "FAIL", ok ? "green" : "red")}}
          </div>
          <div class="meter"><div class="meter-fill" style="width:${{fillPct}}%;background:${{fillCol}};"></div></div>
        </div>`;
    }}).join("");

    const fams = Object.entries(rep.family_breakdown || {{}});
    fTable.innerHTML = `<thead><tr><th>Family</th><th>Tasks</th><th>Baseline</th><th>Treatment</th><th>Mean Delta</th></tr></thead><tbody>` +
      fams.map(([f, d]) => `<tr class="clickable" data-family="${{esc(f)}}"><td><strong>${{esc(f)}}</strong></td><td>${{d.n_tasks}}</td><td>${{fmt(d.baseline_rate_pct, "%")}}</td><td>${{fmt(d.skill_rate_pct, "%")}}</td><td>${{pill((d.delta_pp >= 0 ? "+" : "") + fmt(d.delta_pp, " pp"), d.delta_pp > 0 ? "green" : (d.delta_pp < 0 ? "red" : "neutral"))}}</td></tr>`).join("") +
      `</tbody>`;
    fTable.querySelectorAll("tr.clickable").forEach((tr) => {{
      tr.onclick = () => {{
        document.getElementById("task-family-filter").value = tr.dataset.family;
        renderTasks();
        switchTab("tasks");
      }};
    }});
  }}

  function renderTasks() {{
    const rep = STATE.report;
    const fWrap = document.getElementById("forest-wrap");
    const hmWrap = document.getElementById("task-heatmap");
    const tTable = document.getElementById("tasks-table");
    const famSel = document.getElementById("task-family-filter");
    if (!rep || !rep.tasks.length) {{
      fWrap.innerHTML = "<p>No paired task results available.</p>";
      hmWrap.innerHTML = "";
      tTable.innerHTML = "";
      return;
    }}
    const fams = [...new Set(rep.tasks.map((t) => t.family))].sort();
    const curFam = famSel.value;
    famSel.innerHTML = `<option value="">All families</option>` + fams.map((f) => `<option value="${{esc(f)}}">${{esc(f)}}</option>`).join("");
    famSel.value = curFam;

    const q = document.getElementById("task-search").value.toLowerCase();
    const sortMode = taskHeaderSort || document.getElementById("task-sort").value;
    let rows = rep.tasks.filter((t) => (!curFam || t.family === curFam) && (!q || t.task_id.toLowerCase().includes(q)));
    rows.sort((a, b) => {{
      if (sortMode === "name" || sortMode === "name_asc") return a.task_id.localeCompare(b.task_id);
      if (sortMode === "name_desc") return b.task_id.localeCompare(a.task_id);
      if (sortMode === "family") return a.family.localeCompare(b.family);
      if (sortMode === "base_desc") return b.baseline_rate - a.baseline_rate;
      if (sortMode === "skill_desc") return b.skill_rate - a.skill_rate;
      if (sortMode === "sub_desc") return (b.subtest_delta_pp ?? -999) - (a.subtest_delta_pp ?? -999);
      return sortMode === "delta_asc" ? a.delta_pp - b.delta_pp : b.delta_pp - a.delta_pp;
    }});

    // Interactive Forest plot SVG
    const rowH = 28, topPad = 28, leftW = 195, plotW = 430, rightW = 110;
    const width = leftW + plotW + rightW, height = topPad + rows.length * rowH + 24, zeroX = leftW + plotW / 2;
    let svg = `<svg viewBox="0 0 ${{width}} ${{height}}" width="100%" style="max-width:${{width}}px;font-family:var(--mono);font-size:11.5px;">` +
      `<rect x="${{leftW}}" y="20" width="${{plotW / 2}}" height="${{height - 34}}" fill="#ef4444" opacity="0.04"/>` +
      `<rect x="${{zeroX}}" y="20" width="${{plotW / 2}}" height="${{height - 34}}" fill="#22c55e" opacity="0.05"/>` +
      `<line x1="${{zeroX}}" y1="18" x2="${{zeroX}}" y2="${{height - 14}}" stroke="#64748b" stroke-dasharray="4 3"/>` +
      `<text x="${{leftW}}" y="14" fill="#64748b">-100 pp</text><text x="${{zeroX - 6}}" y="14" fill="#64748b">0</text><text x="${{leftW + plotW - 44}}" y="14" fill="#64748b">+100 pp</text>`;
    rows.forEach((t, i) => {{
      const y = topPad + i * rowH + rowH / 2;
      const w = Math.abs(t.delta_pp) / 100 * (plotW / 2);
      const x = t.delta_pp >= 0 ? zeroX : zeroX - w;
      const col = t.delta_pp > 0 ? "#16a34a" : (t.delta_pp < 0 ? "#dc2626" : "#94a3b8");
      const tip = `<strong>${{esc(t.task_id)}}</strong> (${{esc(t.family)}})<br/>Base: ${{(t.baseline_rate * 100).toFixed(1)}}% &rarr; Treat: ${{(t.skill_rate * 100).toFixed(1)}}%<br/>Delta: ${{t.delta_pp >= 0 ? "+" : ""}}${{t.delta_pp.toFixed(1)}} pp`;
      svg += `<g class="forest-row" data-task="${{esc(t.task_id)}}" data-tip="${{esc(tip)}}" style="cursor:pointer;">` +
        `<rect x="0" y="${{y - rowH / 2}}" width="${{width}}" height="${{rowH}}" fill="transparent"/>` +
        `<text x="4" y="${{y + 4}}" fill="currentColor">${{esc(t.task_id)}}</text>` +
        (w > 0 ? `<rect x="${{x.toFixed(1)}}" y="${{(y - 7).toFixed(1)}}" width="${{Math.max(w, 3).toFixed(1)}}" height="14" rx="4" fill="${{col}}" opacity="0.88"/>`
               : `<circle cx="${{zeroX}}" cy="${{y}}" r="4" fill="${{col}}"/>`) +
        `<text x="${{leftW + plotW + 12}}" y="${{y + 4}}" fill="currentColor">${{t.delta_pp >= 0 ? "+" : ""}}${{t.delta_pp.toFixed(1)}} pp</text></g>`;
    }});
    svg += `</svg>`;
    fWrap.innerHTML = svg;
    bindTooltips(fWrap);
    fWrap.querySelectorAll(".forest-row").forEach((g) => {{
      g.onclick = () => {{
        document.getElementById("run-search").value = g.dataset.task;
        renderRuns();
        switchTab("runs");
      }};
    }});

    // Task x Condition Heatmap
    const conds = STATE.experiment.conditions;
    const cellStats = {{}};
    for (const r of STATE.runs) {{
      const k = r.task_id + "::" + r.condition;
      if (!cellStats[k]) cellStats[k] = {{ pass: 0, tot: 0, reg: 0 }};
      if (r.status === "pending") continue;
      cellStats[k].tot += 1;
      if (r.status === "passed") cellStats[k].pass += 1;
      if (r.status === "regressed") cellStats[k].reg += 1;
    }}
    const colsTemplate = `minmax(160px, 1.4fr) repeat(${{conds.length}}, minmax(95px, 1fr))`;
    let hmHtml = `<div class="hm-grid"><div class="hm-row" style="grid-template-columns:${{colsTemplate}};"><div style="font-size:0.74rem;font-weight:700;color:var(--soft);">TASK</div>` +
      conds.map((c) => `<div style="font-size:0.74rem;font-weight:700;color:var(--soft);text-align:center;">${{esc(c)}}</div>`).join("") + `</div>`;
    for (const t of rows) {{
      hmHtml += `<div class="hm-row" style="grid-template-columns:${{colsTemplate}};"><div><code>${{esc(t.task_id)}}</code></div>`;
      for (const c of conds) {{
        const st = cellStats[t.task_id + "::" + c] || {{ pass: 0, tot: 0, reg: 0 }};
        const rate = st.tot ? (st.pass / st.tot) : null;
        let bg = "var(--surface-alt)", fg = "var(--muted)";
        if (rate !== null) {{
          if (rate >= 0.8) {{ bg = "var(--green-soft)"; fg = "var(--green)"; }}
          else if (rate >= 0.35) {{ bg = "var(--amber-soft)"; fg = "var(--amber)"; }}
          else {{ bg = "var(--red-soft)"; fg = "var(--red)"; }}
        }}
        const label = st.tot ? `${{Math.round(rate * 100)}}% (${{st.pass}}/${{st.tot}})` : "-";
        hmHtml += `<div class="hm-cell" data-task="${{esc(t.task_id)}}" data-cond="${{esc(c)}}" style="background:${{bg}};color:${{fg}};">${{label}}</div>`;
      }}
      hmHtml += `</div>`;
    }}
    hmHtml += `</div>`;
    hmWrap.innerHTML = hmHtml;
    hmWrap.querySelectorAll(".hm-cell").forEach((cell) => {{
      cell.onclick = () => {{
        document.getElementById("run-search").value = cell.dataset.task;
        document.getElementById("run-cond-filter").value = cell.dataset.cond;
        renderRuns();
        switchTab("runs");
      }};
    }});

    tTable.innerHTML = `<thead><tr>` +
      `<th class="sortable" data-sort="name">Task</th>` +
      `<th class="sortable" data-sort="family">Family</th>` +
      `<th class="sortable" data-sort="base_desc">Baseline</th>` +
      `<th class="sortable" data-sort="skill_desc">Treatment</th>` +
      `<th class="sortable" data-sort="delta_desc">Delta</th>` +
      `<th class="sortable" data-sort="sub_desc">Subtest Δ</th>` +
      `<th>Valid (B/T)</th></tr></thead><tbody>` +
      rows.map((t) => `<tr class="clickable" data-task="${{esc(t.task_id)}}"><td><code>${{esc(t.task_id)}}</code></td><td>${{esc(t.family)}}</td><td>${{(t.baseline_rate * 100).toFixed(1)}}%</td><td>${{(t.skill_rate * 100).toFixed(1)}}%</td><td>${{pill((t.delta_pp >= 0 ? "+" : "") + t.delta_pp.toFixed(1) + " pp", t.delta_pp > 0 ? "green" : (t.delta_pp < 0 ? "red" : "neutral"))}}</td><td>${{t.subtest_delta_pp !== null ? (t.subtest_delta_pp >= 0 ? "+" : "") + t.subtest_delta_pp.toFixed(1) + " pp" : "n/a"}}</td><td>${{t.baseline_valid}}/${{t.skill_valid}}</td></tr>`).join("") +
      `</tbody>`;
    tTable.querySelectorAll("th.sortable").forEach((th) => {{
      th.onclick = () => {{
        taskHeaderSort = (taskHeaderSort === th.dataset.sort && th.dataset.sort === "name") ? "name_desc" : th.dataset.sort;
        renderTasks();
      }};
    }});
    tTable.querySelectorAll("tr.clickable").forEach((tr) => {{
      tr.onclick = () => {{
        document.getElementById("run-search").value = tr.dataset.task;
        renderRuns();
        switchTab("runs");
      }};
    }});
  }}
  ["task-search", "task-family-filter", "task-sort"].forEach((id) => document.getElementById(id).oninput = () => {{ taskHeaderSort = null; renderTasks(); }});

  function getFilteredRuns() {{
    const q = document.getElementById("run-search").value.toLowerCase();
    const cond = document.getElementById("run-cond-filter").value;
    const status = document.getElementById("run-status-filter").value;
    const tamperOnly = document.getElementById("run-tamper-only").checked;
    const filtered = STATE.runs.filter((r) =>
      (!q || r.task_id.toLowerCase().includes(q) || (r.run_id || "").toLowerCase().includes(q) || (r.failure_category || "").toLowerCase().includes(q)) &&
      (!cond || r.condition === cond) &&
      (!status || r.status === status) &&
      (!tamperOnly || r.tamper_detected)
    );
    const dir = runSort.dir === "asc" ? 1 : -1;
    filtered.sort((a, b) => {{
      const c = runSort.col;
      if (c === "task" || c === "condition" || c === "status") return String(a[c === "task" ? "task_id" : c]).localeCompare(String(b[c === "task" ? "task_id" : c])) * dir;
      const av = a[c] ?? -1, bv = b[c] ?? -1;
      return (av - bv) * dir;
    }});
    return filtered;
  }}

  function renderRuns() {{
    const filtered = getFilteredRuns();
    document.getElementById("run-count-label").textContent = `${{filtered.length}} / ${{STATE.runs.length}} runs`;
    const arrow = (col) => runSort.col === col ? (runSort.dir === "asc" ? " ▲" : " ▼") : "";
    const table = document.getElementById("runs-table");
    table.innerHTML = `<thead><tr>` +
      `<th class="sortable" data-col="pos">Pos${{arrow("pos")}}</th>` +
      `<th class="sortable" data-col="task">Task${{arrow("task")}}</th>` +
      `<th class="sortable" data-col="condition">Condition${{arrow("condition")}}</th>` +
      `<th class="sortable" data-col="trial">Trial${{arrow("trial")}}</th>` +
      `<th class="sortable" data-col="status">Status${{arrow("status")}}</th>` +
      `<th>Subtests</th><th>Reg</th><th>Tamper</th><th>Churn</th>` +
      `<th class="sortable" data-col="tokens">Tokens${{arrow("tokens")}}</th>` +
      `<th class="sortable" data-col="wall_seconds">Wall${{arrow("wall_seconds")}}</th></tr></thead><tbody>` +
      filtered.map((r) => {{
        const sk = r.status === "passed" ? "green" : (r.status === "regressed" || r.status === "failed" ? "red" : "amber");
        const sub = r.subtests_total !== null ? `${{r.subtests_passed}}/${{r.subtests_total}}` : "-";
        const churn = r.lines_added !== null ? `+${{r.lines_added}}/-${{r.lines_deleted}}` : "-";
        return `<tr class="clickable" data-pos="${{r.pos}}"><td>${{r.pos}}</td><td><code>${{esc(r.task_id)}}</code></td><td><code>${{esc(r.condition)}}</code></td><td>${{r.trial}}</td><td>${{pill(r.status, sk)}}</td><td>${{sub}}</td><td>${{r.regression_status ? pill(r.regression_status, r.regression_status === "passed" ? "green" : "red") : "-"}}</td><td>${{r.tamper_detected ? pill("TAMPER", "red") : "0"}}</td><td>${{churn}}</td><td>${{r.tokens ?? "-"}}</td><td>${{r.wall_seconds !== null ? r.wall_seconds.toFixed(2) + "s" : "-"}}</td></tr>`;
      }}).join("") + `</tbody>`;
    table.querySelectorAll("th.sortable").forEach((th) => {{
      th.onclick = () => {{
        const col = th.dataset.col;
        runSort = {{ col, dir: (runSort.col === col && runSort.dir === "asc") ? "desc" : "asc" }};
        renderRuns();
      }};
    }});
    table.querySelectorAll("tr.clickable").forEach((tr) => {{
      const pos = Number(tr.dataset.pos);
      const run = STATE.runs.find((x) => x.pos === pos);
      if (run) tr.onclick = () => openRunDrawer(run);
    }});
  }}
  ["run-search", "run-cond-filter", "run-status-filter", "run-tamper-only"].forEach((id) => document.getElementById(id).oninput = renderRuns);
  document.getElementById("run-clear-btn").onclick = () => {{
    document.getElementById("run-search").value = "";
    document.getElementById("run-cond-filter").value = "";
    document.getElementById("run-status-filter").value = "";
    document.getElementById("run-tamper-only").checked = false;
    renderRuns();
  }};
  document.getElementById("run-export-btn").onclick = () => {{
    const filtered = getFilteredRuns();
    const cols = ["pos", "run_id", "task_id", "family", "condition", "trial", "status", "regression_status", "tamper_detected", "subtests_passed", "subtests_total", "tokens", "wall_seconds"];
    const csvCell = (v) => {{
      const s = v === null || v === undefined ? "" : String(v);
      return (s.includes(",") || s.includes('"') || s.includes(String.fromCharCode(10)) || s.includes(String.fromCharCode(13)))
        ? '"' + s.replace(/"/g, '""') + '"'
        : s;
    }};
    const lines = [cols.join(",")].concat(filtered.map((r) => cols.map((c) => csvCell(r[c])).join(",")));
    const blob = new Blob([lines.join(String.fromCharCode(10)) + String.fromCharCode(10)], {{ type: "text/csv;charset=utf-8;" }});
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${{STATE.experiment.experiment_id}}-runs.csv`;
    a.click();
    URL.revokeObjectURL(url);
    showToast(`Exported ${{filtered.length}} runs`);
  }};

  function renderTrajectories() {{
    const conds = Object.entries(STATE.trajectories.conditions || {{}});
    const tTable = document.getElementById("traj-table");
    const fBars = document.getElementById("failure-bars");
    const sWrap = document.getElementById("scatter-wrap");
    if (!conds.length) {{
      tTable.innerHTML = "<tbody><tr><td>No trajectory records.</td></tr></tbody>";
      fBars.innerHTML = "";
      sWrap.innerHTML = "";
      return;
    }}
    tTable.innerHTML = `<thead><tr><th>Condition</th><th>Runs</th><th>Parsed</th><th>Median Turns</th><th>Cmds Before First Edit</th><th>Verified After Edit</th><th>Tool Mix</th></tr></thead><tbody>` +
      conds.map(([c, d]) => `<tr><td><code>${{esc(c)}}</code></td><td>${{d.runs}}</td><td>${{d.parsed_trajectories}}</td><td>${{fmt(d.median_turns)}}</td><td>${{fmt(d.median_commands_before_first_edit)}}</td><td>${{fmt(d.verified_after_last_edit_pct, "%")}}</td><td><code>${{esc(JSON.stringify(d.tool_calls))}}</code></td></tr>`).join("") +
      `</tbody>`;

    // Failure counts bar chart
    const catTotals = {{}};
    for (const [, d] of conds) {{
      for (const [k, v] of Object.entries(d.failure_categories || {{}})) catTotals[k] = (catTotals[k] || 0) + v;
    }}
    const catEntries = Object.entries(catTotals).sort((a, b) => b[1] - a[1]);
    if (!catEntries.length) {{
      fBars.innerHTML = `<div style="padding:1rem 0;">${{pill("0 failures recorded across conditions", "green")}}</div>`;
    }} else {{
      const maxCat = Math.max(...catEntries.map((x) => x[1]));
      fBars.innerHTML = catEntries.map(([cat, count]) => {{
        const pct = (count / maxCat * 100).toFixed(1);
        return `
          <div class="clickable-bar" data-cat="${{esc(cat)}}" style="cursor:pointer;margin-bottom:0.65rem;">
            <div style="display:flex;justify-content:space-between;font-size:0.83rem;margin-bottom:0.2rem;">
              <code>${{esc(cat)}}</code><strong>${{count}}</strong>
            </div>
            <div class="meter" style="height:10px;"><div class="meter-fill" style="width:${{pct}}%;background:var(--amber-bright);"></div></div>
          </div>`;
      }}).join("");
      fBars.querySelectorAll(".clickable-bar").forEach((el) => {{
        el.onclick = () => {{
          document.getElementById("run-search").value = el.dataset.cat;
          renderRuns();
          switchTab("runs");
        }};
      }});
    }}

    // Latency vs Tokens Scatter Plot
    const pts = STATE.runs.filter((r) => r.wall_seconds !== null && r.tokens !== null);
    if (!pts.length) {{
      sWrap.innerHTML = `<p style="color:var(--soft);font-size:0.84rem;">Wall time and token telemetry needed for scatter plot.</p>`;
      return;
    }}
    const maxW = Math.max(0.1, ...pts.map((p) => p.wall_seconds));
    const maxT = Math.max(10, ...pts.map((p) => p.tokens));
    const sw = 420, sh = 210, padL = 44, padR = 16, padT = 14, padB = 28;
    const iw = sw - padL - padR, ih = sh - padT - padB;
    let sc = `<svg viewBox="0 0 ${{sw}} ${{sh}}" width="100%" style="font-family:var(--mono);font-size:10px;">` +
      `<line x1="${{padL}}" y1="${{padT}}" x2="${{padL}}" y2="${{padT + ih}}" stroke="#64748b" opacity="0.5"/>` +
      `<line x1="${{padL}}" y1="${{padT + ih}}" x2="${{padL + iw}}" y2="${{padT + ih}}" stroke="#64748b" opacity="0.5"/>` +
      `<text x="${{padL}}" y="${{sh - 6}}" fill="#64748b">0s</text>` +
      `<text x="${{sw - padR - 42}}" y="${{sh - 6}}" fill="#64748b">${{maxW.toFixed(1)}}s</text>` +
      `<text x="4" y="${{padT + 8}}" fill="#64748b">${{maxT}}</text>`;
    pts.forEach((p) => {{
      const cx = padL + (p.wall_seconds / maxW) * iw;
      const cy = padT + ih - (p.tokens / maxT) * ih;
      const col = p.status === "passed" ? "#16a34a" : (p.status === "regressed" ? "#f59e0b" : "#dc2626");
      const tip = `<strong>${{esc(p.task_id)}}</strong> (${{esc(p.condition)}} #${{p.trial}})<br/>Status: ${{esc(p.status)}}<br/>Wall: ${{p.wall_seconds.toFixed(2)}}s &bull; Tokens: ${{p.tokens}}`;
      sc += `<circle class="sc-dot" data-pos="${{p.pos}}" data-tip="${{esc(tip)}}" cx="${{cx.toFixed(1)}}" cy="${{cy.toFixed(1)}}" r="5" fill="${{col}}" stroke="var(--surface)" stroke-width="1.3" opacity="0.88" style="cursor:pointer;"/>`;
    }});
    sc += `</svg>`;
    sWrap.innerHTML = sc;
    bindTooltips(sWrap);
    sWrap.querySelectorAll(".sc-dot").forEach((dot) => {{
      dot.onclick = () => {{
        const run = STATE.runs.find((x) => x.pos === Number(dot.dataset.pos));
        if (run) openRunDrawer(run);
      }};
    }});
  }}

  function renderProvenance() {{
    const vList = document.getElementById("verify-list");
    vList.innerHTML = STATE.verification.lines.slice(1).map((line) => {{
      const ok = line.includes("[OK]");
      return `<div class="check-item"><div class="check-top"><span>${{esc(line.replace(/^\\s*\\[(OK|FAIL)\\]\\s*/, ""))}}</span>${{pill(ok ? "OK" : "FAIL", ok ? "green" : "red")}}</div></div>`;
    }}).join("");

    const exp = STATE.experiment;
    const rep = STATE.report;
    const hashes = [
      ["Experiment ID", exp.experiment_id],
      ["Manifest SHA-256", exp.manifest_sha256],
      ["Benchmark Hash", exp.benchmark_hash],
      ["Skill SHA-256", exp.skill_sha256 || "none"],
      ["Rule SHA-256", rep ? rep.rule_sha256 : "n/a"],
      ["Analysis V2 SHA-256", rep ? rep.analysis_code_sha256 : "n/a"],
      ["Runtime SHA-256", rep ? rep.runtime_code_sha256 : "n/a"]
    ];
    document.getElementById("hash-table").innerHTML = `<table><tbody>` +
      hashes.map(([k, v]) => `<tr class="clickable hash-row" data-val="${{esc(v)}}"><th style="width:210px;">${{k}}</th><td><code>${{esc(v)}}</code></td></tr>`).join("") +
      `</tbody></table>`;
    document.querySelectorAll(".hash-row").forEach((tr) => {{
      tr.onclick = async () => {{
        try {{
          await navigator.clipboard.writeText(tr.dataset.val);
          showToast("Copied hash");
        }} catch (_) {{}}
      }};
    }});

    const freezes = STATE.freezes || [];
    document.getElementById("freeze-count-sub").textContent = `${{freezes.length}} freeze(s)`;
    document.getElementById("freeze-table").innerHTML = freezes.length
      ? `<table><thead><tr><th>Freeze ID</th><th>Timestamp</th><th>Rule SHA</th><th>Analysis SHA</th><th>Runtime SHA</th></tr></thead><tbody>` +
        freezes.map((f) => `<tr><td><code>${{esc(f.freeze_id.slice(0, 12))}}</code></td><td>${{esc(f.timestamp)}}</td><td><code>${{esc((f.rule_sha256 || "none").slice(0, 12))}}</code></td><td><code>${{esc((f.analysis_code_sha256 || "none").slice(0, 12))}}</code></td><td><code>${{esc((f.runtime_code_sha256 || "none").slice(0, 12))}}</code></td></tr>`).join("") +
        `</tbody></table>`
      : `<p style="color:var(--soft);font-size:0.85rem;">No freeze records attached to this experiment (pilot phase).</p>`;
  }}

  function renderCompareCards(data, a, b) {{
    document.getElementById("compare-output").innerHTML = `
      <div class="grid">
        <div class="card"><div class="card-label">Effect (${{esc(b)}} - ${{esc(a)}})</div><div class="card-value">${{fmt(data.estimate_pp, " pp")}}</div><div class="card-sub">${{data.ci_lo_pp !== undefined ? `95% CI ${{fmt(data.ci_lo_pp)}} to ${{fmt(data.ci_hi_pp)}} pp &bull; p=${{fmt(data.permutation_test.two_sided_p)}}` : `Task W/T/L: ${{data.wtl}}`}}</div></div>
        <div class="card"><div class="card-label">Subtest Delta</div><div class="card-value">${{fmt(data.subtest_estimate_pp, " pp")}}</div><div class="card-sub">${{data.subtest_ci_lo_pp !== undefined ? `95% CI ${{fmt(data.subtest_ci_lo_pp)}} to ${{fmt(data.subtest_ci_hi_pp)}} pp` : "Mean paired subtest shift"}}</div></div>
        <div class="card"><div class="card-label">Token / Wall Delta</div><div class="card-value">${{fmt(data.relative_token_change_pct, "%")}}</div><div class="card-sub">Wall Δ ${{fmt(data.relative_wall_change_pct, "%")}} &bull; Shared ${{data.shared_tasks}} tasks</div></div>
      </div>`;
  }}

  function offlineCompare(a, b) {{
    const byTask = {{}};
    for (const r of STATE.runs) {{
      if (r.condition !== a && r.condition !== b) continue;
      if (!byTask[r.task_id]) byTask[r.task_id] = {{ a: [], b: [] }};
      if (r.condition === a) byTask[r.task_id].a.push(r);
      else byTask[r.task_id].b.push(r);
    }}
    const deltas = [], subDeltas = [], tokA = [], tokB = [], wallA = [], wallB = [];
    let wins = 0, ties = 0, losses = 0;
    for (const pair of Object.values(byTask)) {{
      if (!pair.a.length || !pair.b.length) continue;
      const ra = pair.a.filter((r) => r.status === "passed").length / pair.a.length;
      const rb = pair.b.filter((r) => r.status === "passed").length / pair.b.length;
      const d = rb - ra;
      deltas.push(d * 100);
      if (d > 1e-9) wins += 1; else if (d < -1e-9) losses += 1; else ties += 1;
      const sA = pair.a.filter((r) => r.subtests_total > 0).map((r) => r.subtests_passed / r.subtests_total);
      const sB = pair.b.filter((r) => r.subtests_total > 0).map((r) => r.subtests_passed / r.subtests_total);
      if (sA.length && sB.length) {{
        const meanA = sA.reduce((x, y) => x + y, 0) / sA.length;
        const meanB = sB.reduce((x, y) => x + y, 0) / sB.length;
        subDeltas.push((meanB - meanA) * 100);
      }}
      pair.a.forEach((r) => {{ if (r.tokens !== null) tokA.push(r.tokens); if (r.wall_seconds !== null) wallA.push(r.wall_seconds); }});
      pair.b.forEach((r) => {{ if (r.tokens !== null) tokB.push(r.tokens); if (r.wall_seconds !== null) wallB.push(r.wall_seconds); }});
    }}
    const mean = (arr) => arr.length ? arr.reduce((x, y) => x + y, 0) / arr.length : null;
    const medTA = medianOf(tokA), medTB = medianOf(tokB);
    const medWA = medianOf(wallA), medWB = medianOf(wallB);
    renderCompareCards({{
      estimate_pp: mean(deltas),
      subtest_estimate_pp: mean(subDeltas),
      relative_token_change_pct: (medTA && medTB !== null) ? ((medTB - medTA) / medTA * 100) : null,
      relative_wall_change_pct: (medWA && medWB !== null) ? ((medWB - medWA) / medWA * 100) : null,
      shared_tasks: deltas.length,
      wtl: `${{wins}}/${{ties}}/${{losses}}`
    }}, a, b);
  }}

  function approxNormalCdf(z) {{
    const t = 1 / (1 + 0.2316419 * Math.abs(z));
    const d = 0.3989423 * Math.exp(-z * z / 2);
    const p = d * t * (0.3193815 + t * (-0.3565638 + t * (1.781478 + t * (-1.821256 + t * 1.330274))));
    return z > 0 ? 1 - p : p;
  }}

  function renderPowerCurve(effectPp, minPp, trials) {{
    const xs = [5, 10, 15, 20, 25, 30, 40, 50];
    const pts = xs.map((n) => {{
      const se = Math.sqrt((2 * 0.25) / (n * Math.max(1, trials))) * 100;
      const z = (effectPp - minPp - 1.96 * se) / Math.max(0.01, se);
      return {{ n, p: Math.max(0, Math.min(100, approxNormalCdf(z) * 100)) }};
    }});
    const w = 520, h = 155, padL = 42, padR = 16, padT = 14, padB = 26;
    const iw = w - padL - padR, ih = h - padT - padB;
    const toX = (n) => padL + ((n - 5) / 45) * iw;
    const toY = (p) => padT + ih - (p / 100) * ih;
    const pathD = pts.map((pt, i) => `${{i === 0 ? "M" : "L"}} ${{toX(pt.n).toFixed(1)}} ${{toY(pt.p).toFixed(1)}}`).join(" ");
    const y80 = toY(80).toFixed(1);
    document.getElementById("power-curve-wrap").innerHTML =
      `<svg viewBox="0 0 ${{w}} ${{h}}" width="100%" style="max-width:${{w}}px;font-family:var(--mono);font-size:10px;">` +
      `<line x1="${{padL}}" y1="${{y80}}" x2="${{w - padR}}" y2="${{y80}}" stroke="#f59e0b" stroke-dasharray="4 3"/>` +
      `<text x="${{padL + 4}}" y="${{Number(y80) - 4}}" fill="#f59e0b">80% target</text>` +
      `<line x1="${{padL}}" y1="${{padT + ih}}" x2="${{w - padR}}" y2="${{padT + ih}}" stroke="#64748b" opacity="0.5"/>` +
      `<path d="${{pathD}}" fill="none" stroke="var(--accent)" stroke-width="2.5"/>` +
      pts.map((pt) => `<circle cx="${{toX(pt.n).toFixed(1)}}" cy="${{toY(pt.p).toFixed(1)}}" r="3.5" fill="var(--accent)"/><text x="${{(toX(pt.n) - 8).toFixed(1)}}" y="${{h - 6}}" fill="#64748b">${{pt.n}}t</text>`).join("") +
      `</svg>`;
  }}

  function renderCompareAndPowerInitial() {{
    const a = document.getElementById("cmp-a").value;
    const b = document.getElementById("cmp-b").value;
    if (a && b) offlineCompare(a, b);
    renderPowerCurve(Number(document.getElementById("pwr-effect").value), Number(document.getElementById("pwr-min").value), Number(document.getElementById("pwr-trials").value));
  }}

  async function refreshExperiment(expId, baseCond, treatCond) {{
    const qs = new URLSearchParams({{ id: expId, baseline: baseCond, treatment: treatCond }});
    const res = await fetch("/api/experiment?" + qs.toString());
    if (!res.ok) return;
    STATE = await res.json();
    renderAll();
  }}
  document.getElementById("exp-select").onchange = (e) => refreshExperiment(e.target.value, "baseline", "skill");
  const onCondChange = () => {{
    const b = document.getElementById("base-cond").value;
    const t = document.getElementById("treat-cond").value;
    if (STATE.mode === "live") {{
      refreshExperiment(STATE.experiment.experiment_id, b, t);
    }} else {{
      document.getElementById("hdr-view").textContent = `${{b}} vs ${{t}}`;
      offlineCompare(b, t);
    }}
  }};
  document.getElementById("base-cond").onchange = onCondChange;
  document.getElementById("treat-cond").onchange = onCondChange;

  document.getElementById("cmp-run-btn").onclick = async () => {{
    const a = document.getElementById("cmp-a").value;
    const b = document.getElementById("cmp-b").value;
    if (STATE.mode !== "live") {{
      offlineCompare(a, b);
      return;
    }}
    const qs = new URLSearchParams({{ exp: STATE.experiment.experiment_id, a, b }});
    const res = await fetch("/api/compare?" + qs.toString());
    const data = await res.json();
    if (!res.ok) {{
      document.getElementById("compare-output").innerHTML = pill(data.error || "Comparison error", "red");
      return;
    }}
    renderCompareCards(data, a, b);
  }};

  document.getElementById("pwr-run-btn").onclick = async () => {{
    const eff = Number(document.getElementById("pwr-effect").value);
    const minEff = Number(document.getElementById("pwr-min").value);
    const tr = Number(document.getElementById("pwr-trials").value);
    renderPowerCurve(eff, minEff, tr);
    if (STATE.mode !== "live") {{
      const nTasks = Number(document.getElementById("pwr-tasks").value);
      const se = Math.sqrt((2 * 0.25) / (Math.max(1, nTasks) * Math.max(1, tr))) * 100;
      const z = (eff - minEff - 1.96 * se) / Math.max(0.01, se);
      const pwr = Math.max(0, Math.min(100, approxNormalCdf(z) * 100));
      document.getElementById("power-output").innerHTML = `
        <div class="grid">
          <div class="card"><div class="card-label">Analytical Power Preview</div><div class="card-value">${{pwr.toFixed(1)}}%</div><div class="card-sub">At ${{nTasks}} tasks &times; ${{tr}} trials/cond</div></div>
          <div class="card"><div class="card-label">Projected Runs</div><div class="card-value">${{nTasks * tr * 2}} runs</div><div class="card-sub">Use <code>forge ui</code> for exact task-clustered Monte Carlo CIs</div></div>
        </div>`;
      return;
    }}
    const qs = new URLSearchParams({{
      exp: STATE.experiment.experiment_id,
      tasks: document.getElementById("pwr-tasks").value,
      trials: tr,
      effect_pp: eff,
      min_effect_pp: minEff
    }});
    const res = await fetch("/api/power?" + qs.toString());
    const d = await res.json();
    if (!res.ok) {{
      document.getElementById("power-output").innerHTML = pill(d.error || "Power error", "red");
      return;
    }}
    document.getElementById("power-output").innerHTML = `
      <div class="grid">
        <div class="card"><div class="card-label">Power (PROMOTE)</div><div class="card-value">${{fmt(d.power_promote_pct, "%")}}</div><div class="card-sub">REJECT ${{fmt(d.reject_rate_pct, "%")}} &bull; INCONCLUSIVE ${{fmt(d.inconclusive_rate_pct, "%")}}</div></div>
        <div class="card"><div class="card-label">Ceiling Risk &amp; CI</div><div class="card-value">${{fmt(d.ceiling_saturation_rate_pct, "%")}}</div><div class="card-sub">Median CI ±${{fmt(d.median_ci_half_width_pp, " pp")}}</div></div>
        <div class="card"><div class="card-label">Projected Spend</div><div class="card-value">${{d.total_runs}} runs</div><div class="card-sub">${{d.projected_total_tokens !== null ? d.projected_total_tokens.toLocaleString() + " tokens" : "tokens n/a"}}</div></div>
      </div>`;
  }};

  renderAll();
}})();
</script>
</body>
</html>
"""


def render_html_dashboard(
    db_path: Path,
    experiment_id: str,
    rule_path: Path | None = None,
    *,
    bootstrap_samples: int = 2000,
    analysis_seed: int = 12345,
    baseline_condition: str = "baseline",
    treatment_condition: str = "skill",
) -> str:
    """Generate a self-contained, navigable offline HTML dashboard for an experiment."""
    payload = build_dashboard_payload(
        db_path,
        experiment_id,
        rule_path,
        bootstrap_samples=bootstrap_samples,
        analysis_seed=analysis_seed,
        baseline_condition=baseline_condition,
        treatment_condition=treatment_condition,
        mode="static",
    )
    return render_ui_shell(payload)
