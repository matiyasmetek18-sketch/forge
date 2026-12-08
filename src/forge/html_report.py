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
    """Render a calm, uncluttered, self-contained 4-view interactive Forge UI."""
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
<title>Forge — {html.escape(exp_id)}</title>
<style>
  :root {{
    --bg: #fafafa;
    --surface: #ffffff;
    --surface-alt: #f3f4f6;
    --border: #e5e7eb;
    --text: #111827;
    --muted: #4b5563;
    --soft: #6b7280;
    --accent: #2563eb;
    --accent-soft: #eff6ff;
    --green: #15803d;
    --green-bright: #16a34a;
    --green-soft: #dcfce7;
    --red: #b91c1c;
    --red-bright: #dc2626;
    --red-soft: #fee2e2;
    --amber: #b45309;
    --amber-bright: #d97706;
    --amber-soft: #fef3c7;
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  }}
  [data-theme="dark"] {{
    --bg: #090d16;
    --surface: #111827;
    --surface-alt: #1f2937;
    --border: #1f2a3d;
    --text: #f3f4f6;
    --muted: #cbd5e1;
    --soft: #9ca3af;
    --accent: #60a5fa;
    --accent-soft: #172554;
    --green: #4ade80;
    --green-bright: #22c55e;
    --green-soft: #0f3d23;
    --red: #f87171;
    --red-bright: #ef4444;
    --red-soft: #4c1419;
    --amber: #fbbf24;
    --amber-bright: #f59e0b;
    --amber-soft: #452809;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; font-family: var(--sans); background: var(--bg); color: var(--text); display: flex; min-height: 100vh; font-variant-numeric: tabular-nums; line-height: 1.45; }}
  .sidebar {{ width: 216px; background: var(--surface); border-right: 1px solid var(--border); padding: 1.25rem 0.85rem; display: flex; flex-direction: column; gap: 1.25rem; position: sticky; top: 0; height: 100vh; flex-shrink: 0; }}
  .brand {{ display: flex; align-items: center; gap: 0.55rem; padding: 0 0.4rem; }}
  .brand-mark {{ width: 26px; height: 26px; border-radius: 7px; background: var(--accent); color: #fff; display: grid; place-items: center; font-weight: 800; font-size: 0.85rem; }}
  .brand-title {{ font-size: 1rem; font-weight: 700; letter-spacing: -0.02em; }}
  .nav-group {{ display: flex; flex-direction: column; gap: 0.2rem; }}
  .nav-btn {{ width: 100%; border: 0; background: transparent; color: var(--muted); padding: 0.52rem 0.7rem; border-radius: 8px; cursor: pointer; font-size: 0.88rem; font-weight: 500; text-align: left; transition: background 0.14s, color 0.14s; }}
  .nav-btn:hover {{ background: var(--surface-alt); color: var(--text); }}
  .nav-btn.active {{ background: var(--accent-soft); color: var(--accent); font-weight: 600; }}
  .side-foot {{ margin-top: auto; padding: 0 0.45rem; font-size: 0.73rem; color: var(--soft); }}
  .main {{ flex: 1; min-width: 0; display: flex; flex-direction: column; }}
  .topbar {{ background: var(--surface); border-bottom: 1px solid var(--border); padding: 0.75rem 1.75rem; display: flex; align-items: center; justify-content: space-between; gap: 0.75rem; position: sticky; top: 0; z-index: 10; }}
  .crumbs {{ display: flex; align-items: center; gap: 0.55rem; flex-wrap: wrap; font-size: 0.9rem; }}
  .controls {{ display: flex; align-items: center; gap: 0.5rem; }}
  .pill {{ display: inline-flex; align-items: center; gap: 0.25rem; padding: 0.14rem 0.55rem; border-radius: 999px; font-size: 0.72rem; font-weight: 600; white-space: nowrap; }}
  .pill-green {{ background: var(--green-soft); color: var(--green); }}
  .pill-red {{ background: var(--red-soft); color: var(--red); }}
  .pill-amber {{ background: var(--amber-soft); color: var(--amber); }}
  .pill-neutral {{ background: var(--surface-alt); color: var(--muted); }}
  select, input[type="text"], input[type="number"] {{ background: var(--bg); color: var(--text); border: 1px solid var(--border); border-radius: 8px; padding: 0.38rem 0.6rem; font-size: 0.84rem; }}
  select:focus, input:focus {{ outline: none; border-color: var(--accent); }}
  .btn {{ background: var(--surface); color: var(--text); border: 1px solid var(--border); border-radius: 8px; padding: 0.38rem 0.75rem; font-size: 0.82rem; font-weight: 500; cursor: pointer; transition: border-color 0.14s, color 0.14s; }}
  .btn:hover {{ border-color: var(--accent); color: var(--accent); }}
  .btn-primary {{ background: var(--accent); color: #fff; border-color: var(--accent); }}
  .btn-primary:hover {{ opacity: 0.9; color: #fff; }}
  .content {{ padding: 1.6rem 2rem 3rem; max-width: 1040px; width: 100%; margin: 0 auto; }}
  .section {{ display: none; }}
  .section.active {{ display: block; animation: fadeIn 0.16s ease-out; }}
  @keyframes fadeIn {{ from {{ opacity: 0; transform: translateY(3px); }} to {{ opacity: 1; transform: translateY(0); }} }}
  .warn-bar {{ background: var(--amber-soft); color: var(--amber); border-radius: 9px; padding: 0.6rem 0.95rem; font-size: 0.85rem; font-weight: 600; margin-bottom: 1.1rem; }}
  .hero {{ background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: 1.25rem 1.4rem; margin-bottom: 1.15rem; display: flex; align-items: center; justify-content: space-between; gap: 1.25rem; flex-wrap: wrap; }}
  .hero-promote {{ border-left: 4px solid var(--green-bright); }}
  .hero-reject {{ border-left: 4px solid var(--red-bright); }}
  .hero-inconclusive {{ border-left: 4px solid var(--amber-bright); }}
  .kpi-row {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(195px, 1fr)); gap: 0.85rem; margin-bottom: 1.15rem; }}
  .card {{ background: var(--surface); border: 1px solid var(--border); border-radius: 11px; padding: 0.95rem 1.1rem; }}
  .card-label {{ font-size: 0.72rem; font-weight: 600; color: var(--soft); text-transform: uppercase; letter-spacing: 0.05em; }}
  .card-value {{ font-size: 1.45rem; font-weight: 700; margin-top: 0.25rem; letter-spacing: -0.02em; }}
  .card-sub {{ font-size: 0.8rem; color: var(--soft); margin-top: 0.22rem; }}
  .panel {{ background: var(--surface); border: 1px solid var(--border); border-radius: 11px; padding: 1.1rem 1.25rem; margin-bottom: 1.1rem; overflow-x: auto; }}
  .panel-title {{ margin: 0 0 0.85rem; font-size: 0.95rem; font-weight: 600; display: flex; justify-content: space-between; align-items: center; gap: 0.5rem; }}
  .subtle {{ font-size: 0.78rem; color: var(--soft); font-weight: 400; }}
  details {{ background: var(--surface); border: 1px solid var(--border); border-radius: 11px; margin-bottom: 1rem; }}
  details summary {{ padding: 0.9rem 1.2rem; cursor: pointer; font-weight: 600; font-size: 0.93rem; list-style: none; display: flex; justify-content: space-between; align-items: center; }}
  details summary::-webkit-details-marker {{ display: none; }}
  details summary::after {{ content: "+"; color: var(--soft); font-weight: 700; }}
  details[open] summary::after {{ content: "−"; }}
  .details-body {{ padding: 0 1.2rem 1.15rem; border-top: 1px solid var(--border); padding-top: 1rem; overflow-x: auto; }}
  .toolbar {{ display: flex; flex-wrap: wrap; align-items: center; gap: 0.55rem; margin-bottom: 0.85rem; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 0.85rem; }}
  th, td {{ padding: 0.54rem 0.6rem; border-bottom: 1px solid var(--border); text-align: left; vertical-align: middle; }}
  th {{ font-size: 0.72rem; text-transform: uppercase; letter-spacing: 0.04em; color: var(--soft); font-weight: 600; white-space: nowrap; }}
  th.sortable {{ cursor: pointer; }}
  th.sortable:hover {{ color: var(--accent); }}
  tr.clickable:hover {{ background: var(--surface-alt); cursor: pointer; }}
  code {{ font-family: var(--mono); background: var(--surface-alt); padding: 0.1rem 0.3rem; border-radius: 4px; font-size: 0.82em; }}
  .meter {{ width: 100%; height: 8px; border-radius: 999px; background: var(--surface-alt); overflow: hidden; }}
  .meter-fill {{ height: 100%; border-radius: 999px; }}
  .wtl-bar {{ display: flex; height: 10px; border-radius: 999px; overflow: hidden; background: var(--surface-alt); }}
  .hm-grid {{ display: grid; gap: 5px; overflow-x: auto; }}
  .hm-row {{ display: grid; gap: 5px; align-items: center; }}
  .hm-cell {{ border-radius: 6px; padding: 0.36rem 0.5rem; text-align: center; font-size: 0.76rem; font-weight: 600; cursor: pointer; }}
  .svg-tooltip {{ position: fixed; pointer-events: none; background: var(--surface); color: var(--text); border: 1px solid var(--border); border-radius: 8px; padding: 0.45rem 0.65rem; font-size: 0.76rem; z-index: 60; display: none; max-width: 260px; box-shadow: 0 8px 20px rgba(0,0,0,0.12); }}
  .toast {{ position: fixed; bottom: 1rem; right: 1rem; background: var(--text); color: var(--bg); padding: 0.45rem 0.85rem; border-radius: 8px; font-size: 0.8rem; opacity: 0; pointer-events: none; transition: opacity 0.16s; z-index: 70; }}
  .toast.show {{ opacity: 1; }}
  .drawer-backdrop {{ position: fixed; inset: 0; background: rgba(0, 0, 0, 0.35); display: none; justify-content: flex-end; z-index: 40; }}
  .drawer-backdrop.open {{ display: flex; }}
  .drawer {{ width: min(500px, 95vw); background: var(--surface); height: 100%; overflow-y: auto; padding: 1.35rem; border-left: 1px solid var(--border); display: flex; flex-direction: column; gap: 0.9rem; }}
  .kv {{ display: grid; grid-template-columns: 145px 1fr; gap: 0.42rem 0.75rem; font-size: 0.84rem; }}
  .kv-k {{ color: var(--soft); font-weight: 500; }}
  @media (max-width: 820px) {{
    body {{ flex-direction: column; }}
    .sidebar {{ width: 100%; height: auto; position: static; flex-direction: row; align-items: center; justify-content: space-between; padding: 0.75rem 1rem; border-right: 0; border-bottom: 1px solid var(--border); }}
    .nav-group {{ flex-direction: row; flex-wrap: wrap; }}
    .side-foot {{ display: none; }}
    .content {{ padding: 1rem; }}
  }}
  @media print {{
    .sidebar, .topbar, .toolbar, #run-drawer-backdrop, .svg-tooltip, .toast {{ display: none !important; }}
    .section {{ display: block !important; }}
  }}
</style>
</head>
<body>
<aside class="sidebar">
  <div class="brand">
    <div class="brand-mark">F</div>
    <div>
      <div class="brand-title">Forge Navigator</div>
      <div class="subtle" id="mode-label" style="font-size:0.7rem;">Report</div>
    </div>
  </div>
  <nav class="nav-group" aria-label="Primary sections">
    <button class="nav-btn active" data-tab="overview">1. Overview</button>
    <button class="nav-btn" data-tab="tasks">2. Tasks</button>
    <button class="nav-btn" data-tab="runs">3. Runs</button>
    <button class="nav-btn" data-tab="lab">4. Lab &amp; Audit</button>
  </nav>
  <div class="side-foot">Keys: 1&ndash;4 · / search · d theme</div>
</aside>

<div class="main">
  <header class="topbar">
    <div class="crumbs">
      <strong id="hdr-exp">-</strong>
      <select id="exp-select" style="display:none;"></select>
      <span class="pill pill-neutral" id="hdr-phase">-</span>
      <span class="subtle" id="hdr-model">-</span>
    </div>
    <div class="controls">
      <span id="cond-wrap" style="display:none;gap:0.35rem;align-items:center;">
        <select id="base-cond" title="Baseline condition"></select>
        <span class="subtle">vs</span>
        <select id="treat-cond" title="Treatment condition"></select>
      </span>
      <button class="btn" id="theme-btn">Dark</button>
    </div>
  </header>

  <main class="content">
    <div id="phase-warn" class="warn-bar" style="display:none;"></div>

    <section id="tab-overview" class="section active">
      <div class="hero" id="verdict-banner"></div>
      <div class="kpi-row" id="kpi-grid"></div>
      <div class="panel">
        <div class="panel-title"><span>Pass Rate by Condition</span><span class="subtle" id="arms-sub"></span></div>
        <div id="arm-bars"></div>
        <div id="wtl-panel" style="margin-top:0.9rem;"></div>
      </div>
      <div class="panel">
        <div class="panel-title"><span>Guardrails</span><span class="subtle">Rule safety checks</span></div>
        <div id="guardrail-list" style="display:flex;flex-wrap:wrap;gap:0.45rem;"></div>
      </div>
      <details>
        <summary>Statistical &amp; Family Details</summary>
        <div class="details-body">
          <div id="deep-stats-grid" style="margin-bottom:0.9rem;font-size:0.84rem;color:var(--muted);"></div>
          <table id="family-table"></table>
        </div>
      </details>
    </section>

    <section id="tab-tasks" class="section">
      <div class="panel">
        <div class="panel-title"><span>Task Effect Forest Plot</span><span class="subtle">Hover for details · Click a bar to inspect runs</span></div>
        <div id="forest-wrap"></div>
      </div>
      <details open>
        <summary>Task &times; Condition Matrix</summary>
        <div class="details-body" id="task-heatmap"></div>
      </details>
      <div class="panel">
        <div class="toolbar">
          <input type="text" id="task-search" placeholder="Search task_id... (/)"/>
          <select id="task-family-filter"><option value="">All families</option></select>
          <select id="task-sort">
            <option value="delta_desc">Delta (high to low)</option>
            <option value="delta_asc">Delta (low to high)</option>
            <option value="name">Task ID</option>
          </select>
        </div>
        <table id="tasks-table"></table>
      </div>
    </section>

    <section id="tab-runs" class="section">
      <div class="panel">
        <div class="toolbar">
          <input type="text" id="run-search" placeholder="Filter task or run_id... (/)"/>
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
          <button class="btn" id="run-clear-btn">Reset</button>
          <button class="btn" id="run-export-btn">Export CSV</button>
          <span class="subtle" id="run-count-label" style="margin-left:auto;"></span>
        </div>
        <table id="runs-table"></table>
      </div>
    </section>

    <section id="tab-lab" class="section">
      <details open>
        <summary>Compare Arms &amp; Power Curve</summary>
        <div class="details-body">
          <div class="toolbar">
            <label class="subtle">Arm A <select id="cmp-a"></select></label>
            <label class="subtle">Arm B <select id="cmp-b"></select></label>
            <button class="btn btn-primary" id="cmp-run-btn">Compare</button>
          </div>
          <div id="compare-output" style="margin-bottom:1.1rem;"></div>
          <div class="toolbar" style="padding-top:0.8rem;border-top:1px solid var(--border);">
            <label class="subtle">Tasks <input type="number" id="pwr-tasks" value="15" min="1" max="200" style="width:66px;"/></label>
            <label class="subtle">Trials <input type="number" id="pwr-trials" value="5" min="1" max="50" style="width:60px;"/></label>
            <label class="subtle">Effect pp <input type="number" id="pwr-effect" value="15" min="0" max="100" style="width:66px;"/></label>
            <label class="subtle">Min pp <input type="number" id="pwr-min" value="3" min="0" max="100" step="0.5" style="width:64px;"/></label>
            <button class="btn btn-primary" id="pwr-run-btn">Simulate</button>
          </div>
          <div id="power-output"></div>
          <div id="power-curve-wrap" style="margin-top:0.75rem;"></div>
        </div>
      </details>

      <details>
        <summary>Trajectories, Failure Taxonomy &amp; Latency Scatter</summary>
        <div class="details-body">
          <div id="failure-bars" style="margin-bottom:1rem;"></div>
          <div id="scatter-wrap" style="margin-bottom:1rem;"></div>
          <table id="traj-table"></table>
        </div>
      </details>

      <details>
        <summary>Provenance, Integrity Verification &amp; Freeze History</summary>
        <div class="details-body">
          <div id="verify-list" style="display:flex;flex-wrap:wrap;gap:0.45rem;margin-bottom:1rem;"></div>
          <div id="hash-table" style="margin-bottom:1rem;"></div>
          <div id="freeze-table"></div>
        </div>
      </details>
    </section>
  </main>
</div>

<div class="drawer-backdrop" id="run-drawer-backdrop">
  <div class="drawer" role="dialog" aria-label="Run details">
    <div style="display:flex;justify-content:space-between;align-items:center;gap:0.5rem;">
      <strong id="drawer-title" style="font-size:0.98rem;">Run Details</strong>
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
  const TAB_ORDER = ["overview", "tasks", "runs", "lab"];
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
    toastTimer = setTimeout(() => toastEl.classList.remove("show"), 1400);
  }}

  const tipEl = document.getElementById("svg-tooltip");
  function bindTooltips(container) {{
    container.querySelectorAll("[data-tip]").forEach((el) => {{
      el.onmouseenter = (e) => {{ tipEl.innerHTML = el.dataset.tip; tipEl.style.display = "block"; moveTip(e); }};
      el.onmousemove = moveTip;
      el.onmouseleave = () => {{ tipEl.style.display = "none"; }};
    }});
  }}
  function moveTip(e) {{
    tipEl.style.left = Math.min(window.innerWidth - 275, e.clientX + 12) + "px";
    tipEl.style.top = Math.min(window.innerHeight - 100, e.clientY + 12) + "px";
  }}

  const themeBtn = document.getElementById("theme-btn");
  function applyTheme(t) {{
    document.documentElement.setAttribute("data-theme", t);
    localStorage.setItem("forge-theme", t);
    themeBtn.textContent = t === "dark" ? "Light" : "Dark";
  }}
  applyTheme(localStorage.getItem("forge-theme") || "light");
  themeBtn.onclick = () => applyTheme(document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark");

  function switchTab(tab) {{
    activeTab = tab;
    document.querySelectorAll(".nav-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
    document.querySelectorAll(".section").forEach((s) => s.classList.toggle("active", s.id === "tab-" + tab));
    tipEl.style.display = "none";
  }}
  document.querySelectorAll(".nav-btn").forEach((b) => b.onclick = () => switchTab(b.dataset.tab));

  const backdrop = document.getElementById("run-drawer-backdrop");
  document.getElementById("drawer-close-btn").onclick = () => backdrop.classList.remove("open");
  backdrop.onclick = (e) => {{ if (e.target === backdrop) backdrop.classList.remove("open"); }};
  document.getElementById("drawer-copy-btn").onclick = async () => {{
    if (!activeDrawerRun) return;
    try {{ await navigator.clipboard.writeText(JSON.stringify(activeDrawerRun, null, 2)); showToast("Copied JSON"); }} catch (_) {{}}
  }};

  document.addEventListener("keydown", (e) => {{
    const tag = (e.target && e.target.tagName) ? e.target.tagName.toLowerCase() : "";
    if (e.key === "Escape") {{ backdrop.classList.remove("open"); tipEl.style.display = "none"; return; }}
    if (tag === "input" || tag === "select" || tag === "textarea") return;
    if (e.key >= "1" && e.key <= "4") switchTab(TAB_ORDER[Number(e.key) - 1]);
    else if (e.key === "d") themeBtn.click();
    else if (e.key === "/") {{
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
    let tokenHtml = "n/a";
    if (run.tokens !== null) {{
      const inp = run.input_tokens || 0;
      const cac = Math.min(inp, run.cached_input_tokens || 0);
      const unc = Math.max(0, inp - cac);
      const out = run.output_tokens || 0;
      const sum = Math.max(1, unc + cac + out);
      tokenHtml = `<div>${{run.tokens.toLocaleString()}} (${{inp}} in / ${{cac}} cached / ${{out}} out)</div>` +
        `<div class="wtl-bar" style="margin-top:0.3rem;height:6px;">` +
        `<div style="width:${{(unc / sum * 100).toFixed(1)}}%;background:var(--accent);"></div>` +
        `<div style="width:${{(cac / sum * 100).toFixed(1)}}%;background:var(--green-bright);"></div>` +
        `<div style="width:${{(out / sum * 100).toFixed(1)}}%;background:var(--amber-bright);"></div></div>`;
    }}
    const rows = [
      ["Run ID", `<code>${{esc(run.run_id || "pending")}}</code>`],
      ["Status", pill(run.status, run.status === "passed" ? "green" : (run.status === "regressed" || run.status === "failed" ? "red" : "amber"))],
      ["Category", run.failure_category ? pill(run.failure_category, "amber") : "clean"],
      ["Subtests", sub],
      ["Regression", run.regression_status ? pill(run.regression_status, run.regression_status === "passed" ? "green" : "red") : "n/a"],
      ["Tamper", run.tamper_detected ? pill("YES", "red") : pill("clean", "green")],
      ["Patch", churn],
      ["Tokens", tokenHtml],
      ["Wall / Cmds", `${{fmt(run.wall_seconds, "s")}} · ${{fmt(run.command_count)}} cmds`],
      ["Trajectory", run.turns_count !== null ? `turns=${{run.turns_count}}, before_edit=${{run.commands_before_first_edit}}, verify_end=${{run.verify_after_last_edit}}` : "n/a"]
    ];
    const logsBlock = (STATE.mode === "live" && run.run_id)
      ? `<div style="margin-top:0.75rem;"><button class="btn" id="load-logs-btn">Load Run Logs</button><div id="drawer-logs" style="margin-top:0.5rem;"></div></div>`
      : "";
    document.getElementById("drawer-body").innerHTML = `<div class="kv">${{rows.map(([k, v]) => `<div class="kv-k">${{k}}</div><div>${{v}}</div>`).join("")}}</div>${{logsBlock}}`;
    if (STATE.mode === "live" && run.run_id) {{
      document.getElementById("load-logs-btn").onclick = async () => {{
        const logsEl = document.getElementById("drawer-logs");
        logsEl.textContent = "Loading...";
        const res = await fetch("/api/run-logs?" + new URLSearchParams({{ id: run.run_id }}).toString());
        const data = await res.json();
        if (!res.ok) {{ logsEl.innerHTML = pill(data.error || "Failed", "red"); return; }}
        const entries = Object.entries(data.logs || {{}}).filter(([, v]) => v !== null);
        logsEl.innerHTML = entries.length
          ? entries.map(([name, text]) => `<div style="margin-top:0.5rem;"><code>${{esc(name)}}</code><pre style="background:var(--surface-alt);padding:0.55rem;border-radius:6px;overflow:auto;max-height:180px;font-size:0.75rem;white-space:pre-wrap;">${{esc(text || "(empty)")}}</pre></div>`).join("")
          : `<p class="subtle">Log files removed.</p>`;
      }};
    }}
    backdrop.classList.add("open");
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

  function renderAll() {{
    const exp = STATE.experiment;
    const rep = STATE.report;
    document.getElementById("mode-label").textContent = STATE.mode === "live" ? "Live UI" : "Static Report";
    document.getElementById("hdr-exp").textContent = exp.experiment_id;
    document.getElementById("hdr-phase").textContent = exp.phase.toUpperCase();
    document.getElementById("hdr-phase").className = "pill " + (exp.phase === "final" ? "pill-green" : "pill-amber");
    document.getElementById("hdr-model").textContent = `${{exp.agent_name}}${{exp.model ? " · " + exp.model : ""}}`;

    const warnEl = document.getElementById("phase-warn");
    warnEl.textContent = rep && rep.phase_warning ? rep.phase_warning : "";
    warnEl.style.display = rep && rep.phase_warning ? "block" : "none";

    const expSel = document.getElementById("exp-select");
    if (STATE.mode === "live" && STATE.available_experiments.length > 1) {{
      expSel.style.display = "inline-block";
      expSel.innerHTML = STATE.available_experiments.map((e) =>
        `<option value="${{esc(e.experiment_id)}}"${{e.experiment_id === exp.experiment_id ? " selected" : ""}}>${{esc(e.experiment_id)}}</option>`
      ).join("");
    }} else {{
      expSel.style.display = "none";
    }}

    const condOpts = exp.conditions.map((c) => `<option value="${{esc(c)}}">${{esc(c)}}</option>`).join("");
    document.getElementById("cond-wrap").style.display = exp.conditions.length > 2 ? "inline-flex" : "none";
    document.getElementById("base-cond").innerHTML = condOpts;
    document.getElementById("treat-cond").innerHTML = condOpts;
    document.getElementById("base-cond").value = exp.baseline_condition;
    document.getElementById("treat-cond").value = exp.treatment_condition;
    document.getElementById("cmp-a").innerHTML = condOpts;
    document.getElementById("cmp-b").innerHTML = condOpts;
    document.getElementById("cmp-a").value = exp.baseline_condition;
    document.getElementById("cmp-b").value = exp.treatment_condition;
    document.getElementById("run-cond-filter").innerHTML = `<option value="">All conditions</option>` + condOpts;

    renderOverview();
    renderTasks();
    renderRuns();
    renderLab();
  }}

  function renderOverview() {{
    const rep = STATE.report;
    const banner = document.getElementById("verdict-banner");
    const kpi = document.getElementById("kpi-grid");
    const armBars = document.getElementById("arm-bars");
    const wtlPanel = document.getElementById("wtl-panel");
    const gList = document.getElementById("guardrail-list");
    const deepEl = document.getElementById("deep-stats-grid");
    const fTable = document.getElementById("family-table");

    const byCond = computeConditionSummary();
    document.getElementById("arms-sub").textContent = `${{STATE.runs.length}} planned runs`;
    armBars.innerHTML = Object.entries(byCond).map(([cond, d]) => {{
      const pct = d.total ? (d.passed / d.total * 100) : 0;
      const medTok = medianOf(d.tokens);
      const col = cond === STATE.experiment.treatment_condition ? "var(--green-bright)" : "var(--soft)";
      return `<div style="margin-bottom:0.55rem;">` +
        `<div style="display:flex;justify-content:space-between;font-size:0.84rem;margin-bottom:0.2rem;">` +
        `<span><code>${{esc(cond)}}</code> · <strong>${{pct.toFixed(1)}}%</strong> <span class="subtle">(${{d.passed}}/${{d.total}})</span></span>` +
        `<span class="subtle">${{medTok !== null ? Math.round(medTok) + " tok" : ""}}</span></div>` +
        `<div class="meter"><div class="meter-fill" style="width:${{pct.toFixed(1)}}%;background:${{col}};"></div></div></div>`;
    }}).join("");

    if (!rep) {{
      banner.className = "hero";
      banner.innerHTML = `<div><strong>Single-arm run</strong><div class="subtle">No comparison baseline selected.</div></div>`;
      kpi.innerHTML = ""; wtlPanel.innerHTML = ""; gList.innerHTML = ""; deepEl.innerHTML = ""; fTable.innerHTML = "";
      return;
    }}

    const vKind = rep.verdict === "PROMOTE" ? "green" : (rep.verdict === "REJECT" ? "red" : "amber");
    banner.className = "hero " + (rep.verdict === "PROMOTE" ? "hero-promote" : (rep.verdict === "REJECT" ? "hero-reject" : "hero-inconclusive"));
    const bSum = byCond[STATE.experiment.baseline_condition] || {{ passed: 0, total: 0 }};
    const tSum = byCond[STATE.experiment.treatment_condition] || {{ passed: 0, total: 0 }};
    const bRate = bSum.total ? bSum.passed / bSum.total : 0;
    const tRate = tSum.total ? tSum.passed / tSum.total : 0;
    const rad = 28, circ = 2 * Math.PI * rad;
    const ringCol = rep.verdict === "PROMOTE" ? "var(--green-bright)" : (rep.verdict === "REJECT" ? "var(--red-bright)" : "var(--amber-bright)");

    banner.innerHTML = `
      <div>
        <div style="display:flex;align-items:center;gap:0.6rem;flex-wrap:wrap;">
          ${{pill(rep.verdict, vKind)}}
          <strong>${{esc(STATE.experiment.treatment_condition)}} vs ${{esc(STATE.experiment.baseline_condition)}}</strong>
          <span class="subtle">${{rep.n_tasks}} tasks · ${{esc(rep.reasons.join(", "))}}</span>
        </div>
        <div style="font-size:1.3rem;font-weight:700;margin-top:0.45rem;">
          ${{rep.estimate_pp > 0 ? "+" : ""}}${{fmt(rep.estimate_pp, " pp")}}
          <span class="subtle" style="font-size:0.85rem;font-weight:400;">(95% CI ${{fmt(rep.ci_lo_pp)}} to ${{fmt(rep.ci_hi_pp)}} pp vs +${{fmt(rep.rule.min_effect_pp, " pp")}})</span>
        </div>
      </div>
      <svg width="72" height="72" viewBox="0 0 72 72" aria-label="Pass rate gauge">
        <circle cx="36" cy="36" r="${{rad}}" fill="none" stroke="var(--surface-alt)" stroke-width="6"/>
        <circle cx="36" cy="36" r="${{rad}}" fill="none" stroke="var(--soft)" stroke-width="3" opacity="0.4" stroke-dasharray="${{(bRate * circ).toFixed(1)}} ${{circ}}" transform="rotate(-90 36 36)"/>
        <circle cx="36" cy="36" r="${{rad}}" fill="none" stroke="${{ringCol}}" stroke-width="6" stroke-linecap="round" stroke-dasharray="${{(tRate * circ).toFixed(1)}} ${{circ}}" transform="rotate(-90 36 36)"/>
        <text x="36" y="34" text-anchor="middle" fill="var(--text)" font-size="12" font-weight="700">${{(tRate * 100).toFixed(0)}}%</text>
        <text x="36" y="46" text-anchor="middle" fill="var(--soft)" font-size="8.5">vs ${{(bRate * 100).toFixed(0)}}%</text>
      </svg>`;

    const stab = rep.stability || {{}};
    const eff = rep.efficiency || {{}};
    const tel = rep.telemetry;
    const wtl = rep.win_tie_loss;
    const wil = rep.wilcoxon_test;
    const perm = rep.permutation_test;
    const ed = rep.effect_distribution || {{}};

    const kpiData = [
      ["Task Effect", `${{rep.estimate_pp > 0 ? "+" : ""}}${{fmt(rep.estimate_pp, " pp")}}`, wtl ? `W/T/L ${{wtl.skill_wins}}/${{wtl.ties}}/${{wtl.baseline_wins}}` : "paired delta"],
      ["Consistency (pass^k)", stab.skill_pass_pow_k_pct !== undefined ? fmt(stab.skill_pass_pow_k_pct, "%") : "n/a", stab.baseline_pass_pow_k_pct !== undefined ? `base ${{fmt(stab.baseline_pass_pow_k_pct, "%")}} · ${{stab.skill_flaky_tasks || 0}} flaky` : "all-trial rate"],
      ["Tokens / Latency", fmt(tel.relative_token_change_pct, "%"), eff.tokens_per_pass_change_pct !== null && eff.tokens_per_pass_change_pct !== undefined ? `tok/solve ${{fmt(eff.tokens_per_pass_change_pct, "%")}} · wall ${{fmt(tel.relative_wall_change_pct, "%")}}` : `wall ${{fmt(tel.relative_wall_change_pct, "%")}}`],
      ["Subtest Credit", `${{rep.subtest_estimate_pp > 0 ? "+" : ""}}${{fmt(rep.subtest_estimate_pp, " pp")}}`, `headroom ${{fmt(rep.saturation.max_possible_gain_pp, " pp")}}`]
    ];
    kpi.innerHTML = kpiData.map(([l, v, s]) => `<div class="card"><div class="card-label">${{l}}</div><div class="card-value">${{esc(v)}}</div><div class="card-sub">${{esc(s)}}</div></div>`).join("");

    if (wtl) {{
      const tot = Math.max(1, wtl.skill_wins + wtl.ties + wtl.baseline_wins);
      wtlPanel.innerHTML = `
        <div class="wtl-bar">
          <div style="width:${{(wtl.skill_wins / tot * 100).toFixed(1)}}%;background:var(--green-bright);"></div>
          <div style="width:${{(wtl.ties / tot * 100).toFixed(1)}}%;background:#9ca3af;"></div>
          <div style="width:${{(wtl.baseline_wins / tot * 100).toFixed(1)}}%;background:var(--red-bright);"></div>
        </div>
        <div class="subtle" style="margin-top:0.35rem;">W/T/L: ${{wtl.skill_wins}} wins · ${{wtl.ties}} ties · ${{wtl.baseline_wins}} losses</div>`;
    }}

    const checks = [
      ["Health", rep.health.ok],
      ["Tokens", rep.guardrails.token_ok],
      ["Task Drop", rep.guardrails.task_drop_ok],
      ["Regression", rep.guardrails.regression_ok],
      ["Tamper", rep.guardrails.tamper_ok],
      ["Sample Size", rep.enough_data]
    ];
    gList.innerHTML = checks.map(([name, ok]) => pill(`${{name}}: ${{ok ? "OK" : "FAIL"}}`, ok ? "green" : "red")).join("");

    deepEl.innerHTML =
      `perm p=${{fmt(perm.two_sided_p)}} (${{esc(perm.method)}}) · wilcoxon p=${{wil ? fmt(wil.two_sided_p) : "n/a"}} · ` +
      `median Δ=${{fmt(ed.median_delta_pp, " pp")}} (IQR ${{fmt(ed.iqr_pp, " pp")}}, SD ${{fmt(ed.sd_pp, " pp")}}) · ` +
      `cache hit=${{tel.baseline && tel.skill ? fmt(tel.baseline.cache_hit_rate_pct, "%") + " / " + fmt(tel.skill.cache_hit_rate_pct, "%") : "n/a"}} · ` +
      `saturation=${{esc(rep.saturation.status)}}`;

    const fams = Object.entries(rep.family_breakdown || {{}});
    fTable.innerHTML = `<thead><tr><th>Family</th><th>Tasks</th><th>Baseline</th><th>Treatment</th><th>Delta</th></tr></thead><tbody>` +
      fams.map(([f, d]) => `<tr class="clickable" data-family="${{esc(f)}}"><td>${{esc(f)}}</td><td>${{d.n_tasks}}</td><td>${{fmt(d.baseline_rate_pct, "%")}}</td><td>${{fmt(d.skill_rate_pct, "%")}}</td><td>${{d.delta_pp >= 0 ? "+" : ""}}${{fmt(d.delta_pp, " pp")}}</td></tr>`).join("") + `</tbody>`;
    fTable.querySelectorAll("tr.clickable").forEach((tr) => {{
      tr.onclick = () => {{ document.getElementById("task-family-filter").value = tr.dataset.family; renderTasks(); switchTab("tasks"); }};
    }});
  }}

  function renderTasks() {{
    const rep = STATE.report;
    const fWrap = document.getElementById("forest-wrap");
    const hmWrap = document.getElementById("task-heatmap");
    const tTable = document.getElementById("tasks-table");
    const famSel = document.getElementById("task-family-filter");
    if (!rep || !rep.tasks.length) {{ fWrap.innerHTML = "<p class='subtle'>No paired tasks.</p>"; hmWrap.innerHTML = ""; tTable.innerHTML = ""; return; }}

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
      return sortMode === "delta_asc" ? a.delta_pp - b.delta_pp : b.delta_pp - a.delta_pp;
    }});

    const rowH = 26, topPad = 24, leftW = 190, plotW = 400, rightW = 90;
    const width = leftW + plotW + rightW, height = topPad + rows.length * rowH + 18, zeroX = leftW + plotW / 2;
    let svg = `<svg viewBox="0 0 ${{width}} ${{height}}" width="100%" style="max-width:${{width}}px;font-family:var(--mono);font-size:11px;">` +
      `<line x1="${{zeroX}}" y1="16" x2="${{zeroX}}" y2="${{height - 10}}" stroke="#6b7280" stroke-dasharray="4 3"/>` +
      `<text x="${{leftW}}" y="12" fill="#6b7280">-100</text><text x="${{zeroX - 4}}" y="12" fill="#6b7280">0</text><text x="${{leftW + plotW - 30}}" y="12" fill="#6b7280">+100</text>`;
    rows.forEach((t, i) => {{
      const y = topPad + i * rowH + rowH / 2;
      const w = Math.abs(t.delta_pp) / 100 * (plotW / 2);
      const x = t.delta_pp >= 0 ? zeroX : zeroX - w;
      const col = t.delta_pp > 0 ? "#16a34a" : (t.delta_pp < 0 ? "#dc2626" : "#9ca3af");
      const tip = `<strong>${{esc(t.task_id)}}</strong><br/>Base ${{(t.baseline_rate * 100).toFixed(0)}}% &rarr; Treat ${{(t.skill_rate * 100).toFixed(0)}}% (${{t.delta_pp >= 0 ? "+" : ""}}${{t.delta_pp.toFixed(1)}} pp)`;
      svg += `<g class="forest-row" data-task="${{esc(t.task_id)}}" data-tip="${{esc(tip)}}" style="cursor:pointer;">` +
        `<rect x="0" y="${{y - rowH / 2}}" width="${{width}}" height="${{rowH}}" fill="transparent"/>` +
        `<text x="2" y="${{y + 4}}" fill="currentColor">${{esc(t.task_id)}}</text>` +
        (w > 0 ? `<rect x="${{x.toFixed(1)}}" y="${{(y - 6).toFixed(1)}}" width="${{Math.max(w, 3).toFixed(1)}}" height="12" rx="3" fill="${{col}}"/>` : `<circle cx="${{zeroX}}" cy="${{y}}" r="3.5" fill="${{col}}"/>`) +
        `<text x="${{leftW + plotW + 10}}" y="${{y + 4}}" fill="currentColor">${{t.delta_pp >= 0 ? "+" : ""}}${{t.delta_pp.toFixed(1)}} pp</text></g>`;
    }});
    svg += `</svg>`;
    fWrap.innerHTML = svg;
    bindTooltips(fWrap);
    fWrap.querySelectorAll(".forest-row").forEach((g) => {{
      g.onclick = () => {{ document.getElementById("run-search").value = g.dataset.task; renderRuns(); switchTab("runs"); }};
    }});

    const conds = STATE.experiment.conditions;
    const stats = {{}};
    for (const r of STATE.runs) {{
      if (r.status === "pending") continue;
      const k = r.task_id + "::" + r.condition;
      if (!stats[k]) stats[k] = {{ p: 0, t: 0 }};
      stats[k].t += 1;
      if (r.status === "passed") stats[k].p += 1;
    }}
    const tpl = `minmax(150px, 1.3fr) repeat(${{conds.length}}, minmax(85px, 1fr))`;
    hmWrap.innerHTML = `<div class="hm-grid"><div class="hm-row" style="grid-template-columns:${{tpl}};"><div class="subtle">Task</div>` +
      conds.map((c) => `<div class="subtle" style="text-align:center;">${{esc(c)}}</div>`).join("") + `</div>` +
      rows.map((t) => `<div class="hm-row" style="grid-template-columns:${{tpl}};"><div><code>${{esc(t.task_id)}}</code></div>` +
        conds.map((c) => {{
          const s = stats[t.task_id + "::" + c] || {{ p: 0, t: 0 }};
          const r = s.t ? s.p / s.t : null;
          const bg = r === null ? "var(--surface-alt)" : (r >= 0.8 ? "var(--green-soft)" : (r >= 0.35 ? "var(--amber-soft)" : "var(--red-soft)"));
          const fg = r === null ? "var(--muted)" : (r >= 0.8 ? "var(--green)" : (r >= 0.35 ? "var(--amber)" : "var(--red)"));
          return `<div class="hm-cell" data-task="${{esc(t.task_id)}}" data-cond="${{esc(c)}}" style="background:${{bg}};color:${{fg}};">${{s.t ? Math.round(r * 100) + "% (" + s.p + "/" + s.t + ")" : "-"}}</div>`;
        }}).join("") + `</div>`
      ).join("") + `</div>`;
    hmWrap.querySelectorAll(".hm-cell").forEach((c) => {{
      c.onclick = () => {{ document.getElementById("run-search").value = c.dataset.task; document.getElementById("run-cond-filter").value = c.dataset.cond; renderRuns(); switchTab("runs"); }};
    }});

    tTable.innerHTML = `<thead><tr><th class="sortable" data-sort="name">Task</th><th class="sortable" data-sort="family">Family</th><th class="sortable" data-sort="base_desc">Baseline</th><th class="sortable" data-sort="skill_desc">Treatment</th><th class="sortable" data-sort="delta_desc">Delta</th><th>Subtest Δ</th></tr></thead><tbody>` +
      rows.map((t) => `<tr class="clickable" data-task="${{esc(t.task_id)}}"><td><code>${{esc(t.task_id)}}</code></td><td>${{esc(t.family)}}</td><td>${{(t.baseline_rate * 100).toFixed(0)}}%</td><td>${{(t.skill_rate * 100).toFixed(0)}}%</td><td>${{t.delta_pp >= 0 ? "+" : ""}}${{t.delta_pp.toFixed(1)}} pp</td><td>${{t.subtest_delta_pp !== null ? (t.subtest_delta_pp >= 0 ? "+" : "") + t.subtest_delta_pp.toFixed(1) + " pp" : "n/a"}}</td></tr>`).join("") + `</tbody>`;
    tTable.querySelectorAll("th.sortable").forEach((th) => th.onclick = () => {{ taskHeaderSort = (taskHeaderSort === th.dataset.sort && th.dataset.sort === "name") ? "name_desc" : th.dataset.sort; renderTasks(); }});
    tTable.querySelectorAll("tr.clickable").forEach((tr) => tr.onclick = () => {{ document.getElementById("run-search").value = tr.dataset.task; renderRuns(); switchTab("runs"); }});
  }}
  ["task-search", "task-family-filter", "task-sort"].forEach((id) => document.getElementById(id).oninput = () => {{ taskHeaderSort = null; renderTasks(); }});

  function getFilteredRuns() {{
    const q = document.getElementById("run-search").value.toLowerCase();
    const cond = document.getElementById("run-cond-filter").value;
    const status = document.getElementById("run-status-filter").value;
    const filtered = STATE.runs.filter((r) =>
      (!q || r.task_id.toLowerCase().includes(q) || (r.run_id || "").toLowerCase().includes(q) || (r.failure_category || "").toLowerCase().includes(q)) &&
      (!cond || r.condition === cond) && (!status || r.status === status)
    );
    const dir = runSort.dir === "asc" ? 1 : -1;
    filtered.sort((a, b) => {{
      const c = runSort.col;
      if (c === "task" || c === "condition" || c === "status") return String(a[c === "task" ? "task_id" : c]).localeCompare(String(b[c === "task" ? "task_id" : c])) * dir;
      return ((a[c] ?? -1) - (b[c] ?? -1)) * dir;
    }});
    return filtered;
  }}

  function renderRuns() {{
    const filtered = getFilteredRuns();
    document.getElementById("run-count-label").textContent = `${{filtered.length}} / ${{STATE.runs.length}}`;
    const arr = (c) => runSort.col === c ? (runSort.dir === "asc" ? " ▲" : " ▼") : "";
    const table = document.getElementById("runs-table");
    table.innerHTML = `<thead><tr><th class="sortable" data-col="pos">#${{arr("pos")}}</th><th class="sortable" data-col="task">Task${{arr("task")}}</th><th class="sortable" data-col="condition">Condition${{arr("condition")}}</th><th class="sortable" data-col="trial">Trial${{arr("trial")}}</th><th class="sortable" data-col="status">Status${{arr("status")}}</th><th>Subtests</th><th class="sortable" data-col="tokens">Tokens${{arr("tokens")}}</th><th class="sortable" data-col="wall_seconds">Wall${{arr("wall_seconds")}}</th></tr></thead><tbody>` +
      filtered.map((r) => {{
        const sk = r.status === "passed" ? "green" : (r.status === "regressed" || r.status === "failed" ? "red" : "amber");
        const sub = r.subtests_total !== null ? `${{r.subtests_passed}}/${{r.subtests_total}}` : "-";
        return `<tr class="clickable" data-pos="${{r.pos}}"><td>${{r.pos}}</td><td><code>${{esc(r.task_id)}}</code></td><td><code>${{esc(r.condition)}}</code></td><td>${{r.trial}}</td><td>${{pill(r.status, sk)}}</td><td>${{sub}}</td><td>${{r.tokens ?? "-"}}</td><td>${{r.wall_seconds !== null ? r.wall_seconds.toFixed(2) + "s" : "-"}}</td></tr>`;
      }}).join("") + `</tbody>`;
    table.querySelectorAll("th.sortable").forEach((th) => th.onclick = () => {{
      const col = th.dataset.col;
      runSort = {{ col, dir: (runSort.col === col && runSort.dir === "asc") ? "desc" : "asc" }};
      renderRuns();
    }});
    table.querySelectorAll("tr.clickable").forEach((tr) => {{
      const run = STATE.runs.find((x) => x.pos === Number(tr.dataset.pos));
      if (run) tr.onclick = () => openRunDrawer(run);
    }});
  }}
  ["run-search", "run-cond-filter", "run-status-filter"].forEach((id) => document.getElementById(id).oninput = renderRuns);
  document.getElementById("run-clear-btn").onclick = () => {{
    document.getElementById("run-search").value = "";
    document.getElementById("run-cond-filter").value = "";
    document.getElementById("run-status-filter").value = "";
    renderRuns();
  }};
  document.getElementById("run-export-btn").onclick = () => {{
    const filtered = getFilteredRuns();
    const cols = ["pos", "run_id", "task_id", "family", "condition", "trial", "status", "regression_status", "tamper_detected", "subtests_passed", "subtests_total", "tokens", "wall_seconds"];
    const cell = (v) => {{
      const s = v === null || v === undefined ? "" : String(v);
      return (s.includes(",") || s.includes('"') || s.includes(String.fromCharCode(10)) || s.includes(String.fromCharCode(13))) ? '"' + s.replace(/"/g, '""') + '"' : s;
    }};
    const lines = [cols.join(",")].concat(filtered.map((r) => cols.map((c) => cell(r[c])).join(",")));
    const url = URL.createObjectURL(new Blob([lines.join(String.fromCharCode(10)) + String.fromCharCode(10)], {{ type: "text/csv;charset=utf-8;" }}));
    const a = document.createElement("a"); a.href = url; a.download = `${{STATE.experiment.experiment_id}}-runs.csv`; a.click(); URL.revokeObjectURL(url);
    showToast(`Exported ${{filtered.length}} rows`);
  }};

  function renderLab() {{
    const a = document.getElementById("cmp-a").value, b = document.getElementById("cmp-b").value;
    if (a && b) offlineCompare(a, b);
    renderPowerCurve(Number(document.getElementById("pwr-effect").value), Number(document.getElementById("pwr-min").value), Number(document.getElementById("pwr-trials").value));

    const conds = Object.entries(STATE.trajectories.conditions || {{}});
    const tTable = document.getElementById("traj-table");
    const fBars = document.getElementById("failure-bars");
    const sWrap = document.getElementById("scatter-wrap");
    if (!conds.length) {{
      tTable.innerHTML = "<tbody><tr><td class='subtle'>No trajectory data.</td></tr></tbody>";
      fBars.innerHTML = ""; sWrap.innerHTML = "";
    }} else {{
      tTable.innerHTML = `<thead><tr><th>Condition</th><th>Runs</th><th>Median Turns</th><th>Before Edit</th><th>Verified End</th></tr></thead><tbody>` +
        conds.map(([c, d]) => `<tr><td><code>${{esc(c)}}</code></td><td>${{d.runs}}</td><td>${{fmt(d.median_turns)}}</td><td>${{fmt(d.median_commands_before_first_edit)}}</td><td>${{fmt(d.verified_after_last_edit_pct, "%")}}</td></tr>`).join("") + `</tbody>`;
      const cats = {{}};
      for (const [, d] of conds) for (const [k, v] of Object.entries(d.failure_categories || {{}})) cats[k] = (cats[k] || 0) + v;
      const entries = Object.entries(cats).sort((x, y) => y[1] - x[1]);
      fBars.innerHTML = entries.length
        ? entries.map(([cat, cnt]) => pill(`${{cat}}: ${{cnt}}`, "amber")).join(" ")
        : pill("0 failures", "green");
      const pts = STATE.runs.filter((r) => r.wall_seconds !== null && r.tokens !== null);
      if (!pts.length) {{ sWrap.innerHTML = ""; }}
      else {{
        const maxW = Math.max(0.1, ...pts.map((p) => p.wall_seconds)), maxT = Math.max(10, ...pts.map((p) => p.tokens));
        const sw = 440, sh = 175, padL = 44, padR = 12, padT = 10, padB = 22;
        const iw = sw - padL - padR, ih = sh - padT - padB;
        let sc = `<svg viewBox="0 0 ${{sw}} ${{sh}}" width="100%" style="max-width:${{sw}}px;font-family:var(--mono);font-size:10px;">` +
          `<line x1="${{padL}}" y1="${{padT}}" x2="${{padL}}" y2="${{padT + ih}}" stroke="#6b7280" opacity="0.4"/>` +
          `<line x1="${{padL}}" y1="${{padT + ih}}" x2="${{padL + iw}}" y2="${{padT + ih}}" stroke="#6b7280" opacity="0.4"/>` +
          `<text x="${{padL}}" y="${{sh - 5}}" fill="#6b7280">0s</text><text x="${{sw - 42}}" y="${{sh - 5}}" fill="#6b7280">${{maxW.toFixed(1)}}s</text><text x="4" y="${{padT + 8}}" fill="#6b7280">${{maxT}}</text>`;
        pts.forEach((p) => {{
          const cx = padL + (p.wall_seconds / maxW) * iw, cy = padT + ih - (p.tokens / maxT) * ih;
          const col = p.status === "passed" ? "#16a34a" : (p.status === "regressed" ? "#f59e0b" : "#dc2626");
          const tip = `<strong>${{esc(p.task_id)}}</strong> (${{esc(p.condition)}})<br/>${{esc(p.status)}} · ${{p.wall_seconds.toFixed(2)}}s · ${{p.tokens}} tok`;
          sc += `<circle class="sc-dot" data-pos="${{p.pos}}" data-tip="${{esc(tip)}}" cx="${{cx.toFixed(1)}}" cy="${{cy.toFixed(1)}}" r="4.5" fill="${{col}}" style="cursor:pointer;"/>`;
        }});
        sWrap.innerHTML = sc + `</svg>`;
        bindTooltips(sWrap);
        sWrap.querySelectorAll(".sc-dot").forEach((dot) => dot.onclick = () => {{
          const run = STATE.runs.find((x) => x.pos === Number(dot.dataset.pos));
          if (run) openRunDrawer(run);
        }});
      }}
    }}

    document.getElementById("verify-list").innerHTML = STATE.verification.lines.slice(1).map((line) => {{
      const ok = line.includes("[OK]");
      return pill(line.replace(/^\\s*\\[(OK|FAIL)\\]\\s*/, ""), ok ? "green" : "red");
    }}).join("");

    const exp = STATE.experiment, rep = STATE.report;
    const hashes = [
      ["Experiment", exp.experiment_id], ["Manifest", exp.manifest_sha256], ["Benchmark", exp.benchmark_hash],
      ["Skill", exp.skill_sha256 || "none"], ["Rule", rep ? rep.rule_sha256 : "n/a"], ["Analysis V2", rep ? rep.analysis_code_sha256 : "n/a"]
    ];
    document.getElementById("hash-table").innerHTML = `<table><tbody>` +
      hashes.map(([k, v]) => `<tr class="clickable hash-row" data-val="${{esc(v)}}"><th style="width:140px;">${{k}}</th><td><code>${{esc(v)}}</code></td></tr>`).join("") + `</tbody></table>`;
    document.querySelectorAll(".hash-row").forEach((tr) => tr.onclick = async () => {{ try {{ await navigator.clipboard.writeText(tr.dataset.val); showToast("Copied"); }} catch (_) {{}} }});

    const freezes = STATE.freezes || [];
    document.getElementById("freeze-table").innerHTML = freezes.length
      ? `<table><thead><tr><th>Freeze</th><th>Timestamp</th><th>Rule SHA</th></tr></thead><tbody>` + freezes.map((f) => `<tr><td><code>${{esc(f.freeze_id.slice(0, 12))}}</code></td><td>${{esc(f.timestamp)}}</td><td><code>${{esc((f.rule_sha256 || "none").slice(0, 12))}}</code></td></tr>`).join("") + `</tbody></table>`
      : `<p class="subtle">No freezes (pilot).</p>`;
  }}

  function offlineCompare(a, b) {{
    const byTask = {{}};
    for (const r of STATE.runs) {{
      if (r.condition !== a && r.condition !== b) continue;
      if (!byTask[r.task_id]) byTask[r.task_id] = {{ a: [], b: [] }};
      byTask[r.task_id][r.condition === a ? "a" : "b"].push(r);
    }}
    const deltas = [], tokA = [], tokB = [];
    let w = 0, t = 0, l = 0;
    for (const p of Object.values(byTask)) {{
      if (!p.a.length || !p.b.length) continue;
      const d = (p.b.filter((r) => r.status === "passed").length / p.b.length - p.a.filter((r) => r.status === "passed").length / p.a.length);
      deltas.push(d * 100);
      if (d > 1e-9) w += 1; else if (d < -1e-9) l += 1; else t += 1;
      p.a.forEach((r) => {{ if (r.tokens !== null) tokA.push(r.tokens); }});
      p.b.forEach((r) => {{ if (r.tokens !== null) tokB.push(r.tokens); }});
    }}
    const mean = (arr) => arr.length ? arr.reduce((x, y) => x + y, 0) / arr.length : null;
    const medA = medianOf(tokA), medB = medianOf(tokB);
    const relTok = (medA && medB !== null) ? ((medB - medA) / medA * 100) : null;
    document.getElementById("compare-output").innerHTML = `<div class="kpi-row">` +
      `<div class="card"><div class="card-label">Effect (${{esc(b)}} - ${{esc(a)}})</div><div class="card-value">${{fmt(mean(deltas), " pp")}}</div><div class="card-sub">W/T/L ${{w}}/${{t}}/${{l}} (${{deltas.length}} tasks)</div></div>` +
      `<div class="card"><div class="card-label">Token Delta</div><div class="card-value">${{fmt(relTok, "%")}}</div><div class="card-sub">Median change</div></div></div>`;
  }}

  function approxNormalCdf(z) {{
    const t = 1 / (1 + 0.2316419 * Math.abs(z)), d = 0.3989423 * Math.exp(-z * z / 2);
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
    const w = 480, h = 140, padL = 38, padR = 14, padT = 12, padB = 22;
    const iw = w - padL - padR, ih = h - padT - padB;
    const toX = (n) => padL + ((n - 5) / 45) * iw, toY = (p) => padT + ih - (p / 100) * ih;
    const pathD = pts.map((pt, i) => `${{i === 0 ? "M" : "L"}} ${{toX(pt.n).toFixed(1)}} ${{toY(pt.p).toFixed(1)}}`).join(" ");
    const y80 = toY(80).toFixed(1);
    document.getElementById("power-curve-wrap").innerHTML =
      `<svg viewBox="0 0 ${{w}} ${{h}}" width="100%" style="max-width:${{w}}px;font-family:var(--mono);font-size:10px;">` +
      `<line x1="${{padL}}" y1="${{y80}}" x2="${{w - padR}}" y2="${{y80}}" stroke="#f59e0b" stroke-dasharray="4 3"/>` +
      `<text x="${{padL + 4}}" y="${{Number(y80) - 4}}" fill="#f59e0b">80% power</text>` +
      `<line x1="${{padL}}" y1="${{padT + ih}}" x2="${{w - padR}}" y2="${{padT + ih}}" stroke="#6b7280" opacity="0.4"/>` +
      `<path d="${{pathD}}" fill="none" stroke="var(--accent)" stroke-width="2"/>` +
      pts.map((pt) => `<circle cx="${{toX(pt.n).toFixed(1)}}" cy="${{toY(pt.p).toFixed(1)}}" r="3" fill="var(--accent)"/><text x="${{(toX(pt.n) - 8).toFixed(1)}}" y="${{h - 5}}" fill="#6b7280">${{pt.n}}t</text>`).join("") + `</svg>`;
  }}

  async function refreshExperiment(expId, baseCond, treatCond) {{
    const res = await fetch("/api/experiment?" + new URLSearchParams({{ id: expId, baseline: baseCond, treatment: treatCond }}).toString());
    if (!res.ok) return;
    STATE = await res.json();
    renderAll();
  }}
  document.getElementById("exp-select").onchange = (e) => refreshExperiment(e.target.value, "baseline", "skill");
  const onCondChange = () => {{
    const b = document.getElementById("base-cond").value, t = document.getElementById("treat-cond").value;
    if (STATE.mode === "live") refreshExperiment(STATE.experiment.experiment_id, b, t);
    else offlineCompare(b, t);
  }};
  document.getElementById("base-cond").onchange = onCondChange;
  document.getElementById("treat-cond").onchange = onCondChange;

  document.getElementById("cmp-run-btn").onclick = async () => {{
    const a = document.getElementById("cmp-a").value, b = document.getElementById("cmp-b").value;
    if (STATE.mode !== "live") {{ offlineCompare(a, b); return; }}
    const res = await fetch("/api/compare?" + new URLSearchParams({{ exp: STATE.experiment.experiment_id, a, b }}).toString());
    const data = await res.json();
    if (!res.ok) {{ document.getElementById("compare-output").innerHTML = pill(data.error || "Error", "red"); return; }}
    document.getElementById("compare-output").innerHTML = `<div class="kpi-row">` +
      `<div class="card"><div class="card-label">Effect (${{esc(b)}} - ${{esc(a)}})</div><div class="card-value">${{fmt(data.estimate_pp, " pp")}}</div><div class="card-sub">95% CI ${{fmt(data.ci_lo_pp)}} to ${{fmt(data.ci_hi_pp)}} pp</div></div>` +
      `<div class="card"><div class="card-label">Token Delta</div><div class="card-value">${{fmt(data.relative_token_change_pct, "%")}}</div><div class="card-sub">Shared ${{data.shared_tasks}} tasks</div></div></div>`;
  }};

  document.getElementById("pwr-run-btn").onclick = async () => {{
    const eff = Number(document.getElementById("pwr-effect").value), minEff = Number(document.getElementById("pwr-min").value), tr = Number(document.getElementById("pwr-trials").value), nt = Number(document.getElementById("pwr-tasks").value);
    renderPowerCurve(eff, minEff, tr);
    if (STATE.mode !== "live") {{
      const se = Math.sqrt((2 * 0.25) / (Math.max(1, nt) * Math.max(1, tr))) * 100;
      const pwr = Math.max(0, Math.min(100, approxNormalCdf((eff - minEff - 1.96 * se) / Math.max(0.01, se)) * 100));
      document.getElementById("power-output").innerHTML = `<p class="subtle">Analytical preview: <strong>${{pwr.toFixed(1)}}% power</strong> across ${{nt * tr * 2}} runs.</p>`;
      return;
    }}
    const res = await fetch("/api/power?" + new URLSearchParams({{ exp: STATE.experiment.experiment_id, tasks: nt, trials: tr, effect_pp: eff, min_effect_pp: minEff }}).toString());
    const d = await res.json();
    if (!res.ok) {{ document.getElementById("power-output").innerHTML = pill(d.error || "Error", "red"); return; }}
    document.getElementById("power-output").innerHTML = `<p class="subtle">Simulated Monte Carlo PROMOTE power: <strong>${{fmt(d.power_promote_pct, "%")}}</strong> (${{d.total_runs}} runs).</p>`;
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
