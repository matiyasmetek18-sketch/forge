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
    --bg: #f8fafc;
    --surface: #ffffff;
    --surface-alt: #f1f5f9;
    --border: #e2e8f0;
    --text: #0f172a;
    --muted: #475569;
    --soft: #64748b;
    --accent: #2563eb;
    --accent-soft: #dbeafe;
    --green: #15803d;
    --green-soft: #dcfce7;
    --red: #b91c1c;
    --red-soft: #fee2e2;
    --amber: #b45309;
    --amber-soft: #fef3c7;
    --sidebar-w: 256px;
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  }}
  [data-theme="dark"] {{
    --bg: #0b1120;
    --surface: #111827;
    --surface-alt: #1e293b;
    --border: #293548;
    --text: #f1f5f9;
    --muted: #cbd5e1;
    --soft: #94a3b8;
    --accent: #60a5fa;
    --accent-soft: #1e3a8a;
    --green: #4ade80;
    --green-soft: #14532d;
    --red: #f87171;
    --red-soft: #7f1d1d;
    --amber: #fbbf24;
    --amber-soft: #78350f;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; font-family: var(--sans); background: var(--bg); color: var(--text); display: flex; min-height: 100vh; }}
  .sidebar {{ width: var(--sidebar-w); background: var(--surface); border-right: 1px solid var(--border); padding: 1.1rem 0.9rem; display: flex; flex-direction: column; gap: 1rem; position: sticky; top: 0; height: 100vh; overflow-y: auto; flex-shrink: 0; }}
  .brand {{ display: flex; align-items: center; justify-content: space-between; gap: 0.5rem; padding: 0 0.25rem; }}
  .brand-title {{ font-size: 1.15rem; font-weight: 800; letter-spacing: -0.02em; }}
  .brand-sub {{ font-size: 0.72rem; color: var(--soft); text-transform: uppercase; letter-spacing: 0.06em; }}
  .nav-group {{ display: flex; flex-direction: column; gap: 0.25rem; }}
  .nav-label {{ font-size: 0.7rem; font-weight: 700; color: var(--soft); text-transform: uppercase; letter-spacing: 0.06em; padding: 0.35rem 0.5rem 0.15rem; }}
  .nav-btn {{ display: flex; align-items: center; justify-content: space-between; width: 100%; border: 0; background: transparent; color: var(--muted); padding: 0.52rem 0.65rem; border-radius: 8px; cursor: pointer; font-size: 0.88rem; font-weight: 500; text-align: left; transition: background 0.15s; }}
  .nav-btn:hover {{ background: var(--surface-alt); color: var(--text); }}
  .nav-btn.active {{ background: var(--accent-soft); color: var(--accent); font-weight: 700; }}
  .pill {{ display: inline-flex; align-items: center; padding: 0.12rem 0.5rem; border-radius: 999px; font-size: 0.72rem; font-weight: 700; }}
  .pill-green {{ background: var(--green-soft); color: var(--green); }}
  .pill-red {{ background: var(--red-soft); color: var(--red); }}
  .pill-amber {{ background: var(--amber-soft); color: var(--amber); }}
  .pill-neutral {{ background: var(--surface-alt); color: var(--muted); }}
  .main {{ flex: 1; min-width: 0; display: flex; flex-direction: column; }}
  .topbar {{ background: var(--surface); border-bottom: 1px solid var(--border); padding: 0.75rem 1.4rem; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 0.75rem; position: sticky; top: 0; z-index: 10; }}
  .crumbs {{ display: flex; align-items: center; gap: 0.5rem; flex-wrap: wrap; font-size: 0.9rem; }}
  .controls {{ display: flex; align-items: center; gap: 0.5rem; flex-wrap: wrap; }}
  select, input[type="text"], input[type="number"] {{ background: var(--bg); color: var(--text); border: 1px solid var(--border); border-radius: 7px; padding: 0.38rem 0.6rem; font-size: 0.85rem; }}
  .btn {{ background: var(--surface-alt); color: var(--text); border: 1px solid var(--border); border-radius: 7px; padding: 0.38rem 0.72rem; font-size: 0.83rem; font-weight: 600; cursor: pointer; }}
  .btn:hover {{ border-color: var(--accent); color: var(--accent); }}
  .btn-primary {{ background: var(--accent); color: #fff; border-color: var(--accent); }}
  .btn-primary:hover {{ opacity: 0.92; color: #fff; }}
  .content {{ padding: 1.35rem 1.5rem 3rem; max-width: 1180px; width: 100%; margin: 0 auto; }}
  .section {{ display: none; }}
  .section.active {{ display: block; }}
  .banner {{ border-radius: 12px; padding: 1rem 1.2rem; border: 1px solid var(--border); background: var(--surface); margin-bottom: 1.2rem; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 1rem; }}
  .warn-bar {{ background: var(--amber-soft); color: var(--amber); border: 1px solid var(--amber); border-radius: 9px; padding: 0.65rem 1rem; font-weight: 600; font-size: 0.88rem; margin-bottom: 1rem; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(215px, 1fr)); gap: 0.9rem; margin-bottom: 1.25rem; }}
  .card {{ background: var(--surface); border: 1px solid var(--border); border-radius: 11px; padding: 0.95rem 1.05rem; }}
  .card-label {{ font-size: 0.74rem; font-weight: 700; color: var(--soft); text-transform: uppercase; letter-spacing: 0.05em; }}
  .card-value {{ font-size: 1.45rem; font-weight: 800; margin-top: 0.3rem; }}
  .card-sub {{ font-size: 0.82rem; color: var(--muted); margin-top: 0.3rem; line-height: 1.35; }}
  .panel {{ background: var(--surface); border: 1px solid var(--border); border-radius: 11px; padding: 1rem 1.15rem; margin-bottom: 1.2rem; overflow-x: auto; }}
  .panel h3 {{ margin: 0 0 0.75rem; font-size: 1rem; }}
  .toolbar {{ display: flex; flex-wrap: wrap; align-items: center; gap: 0.6rem; margin-bottom: 0.85rem; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 0.86rem; }}
  th, td {{ padding: 0.55rem 0.65rem; border-bottom: 1px solid var(--border); text-align: left; vertical-align: middle; }}
  th {{ font-size: 0.76rem; text-transform: uppercase; letter-spacing: 0.04em; color: var(--soft); background: var(--surface-alt); cursor: pointer; user-select: none; }}
  tr.clickable:hover {{ background: var(--surface-alt); cursor: pointer; }}
  code {{ font-family: var(--mono); background: var(--surface-alt); padding: 0.1rem 0.32rem; border-radius: 4px; font-size: 0.82em; }}
  .check-list {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 0.6rem; }}
  .check-item {{ display: flex; align-items: center; justify-content: space-between; padding: 0.55rem 0.75rem; border: 1px solid var(--border); border-radius: 8px; background: var(--bg); font-size: 0.84rem; }}
  .drawer-backdrop {{ position: fixed; inset: 0; background: rgba(15, 23, 42, 0.45); display: none; justify-content: flex-end; z-index: 40; }}
  .drawer-backdrop.open {{ display: flex; }}
  .drawer {{ width: min(520px, 95vw); background: var(--surface); height: 100%; overflow-y: auto; padding: 1.25rem; border-left: 1px solid var(--border); display: flex; flex-direction: column; gap: 0.9rem; }}
  .kv {{ display: grid; grid-template-columns: 155px 1fr; gap: 0.45rem 0.75rem; font-size: 0.85rem; }}
  .kv-k {{ color: var(--soft); font-weight: 600; }}
  @media (max-width: 860px) {{
    body {{ flex-direction: column; }}
    .sidebar {{ width: 100%; height: auto; position: static; flex-direction: row; flex-wrap: wrap; border-right: 0; border-bottom: 1px solid var(--border); }}
    .nav-group {{ flex-direction: row; flex-wrap: wrap; }}
  }}
</style>
</head>
<body>
<aside class="sidebar">
  <div class="brand">
    <div>
      <div class="brand-title">Forge Navigator</div>
      <div class="brand-sub" id="mode-label">Evaluation Workbench</div>
    </div>
    <button class="btn" id="theme-btn" title="Toggle theme">Theme</button>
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
  <div class="card" style="margin-top:auto;padding:0.75rem;">
    <div class="card-label">Quick Guide</div>
    <div class="card-sub" style="margin-top:0.35rem;">
      Follow tabs 1&ndash;6 top-to-bottom. Click any bar in the Forest Plot to inspect that task's runs, or click any run row to open its trajectory &amp; patch drawer.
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
      <div class="panel">
        <h3>Guardrails &amp; Experiment Health</h3>
        <div class="check-list" id="guardrail-list"></div>
      </div>
      <div class="panel">
        <h3>Family Breakdown</h3>
        <table id="family-table"></table>
      </div>
    </section>

    <section id="tab-tasks" class="section">
      <div class="panel">
        <h3>Per-Task Pass-Rate Effect Forest Plot (Click a bar to filter Runs)</h3>
        <div id="forest-wrap"></div>
      </div>
      <div class="panel">
        <div class="toolbar">
          <input type="text" id="task-search" placeholder="Search task_id..."/>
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
          <input type="text" id="run-search" placeholder="Filter by task or run_id..."/>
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
          <span id="run-count-label" style="font-size:0.82rem;color:var(--soft);margin-left:auto;"></span>
        </div>
        <table id="runs-table"></table>
      </div>
    </section>

    <section id="tab-trajectories" class="section">
      <div class="panel">
        <h3>Behavioral Trajectory Discipline by Condition</h3>
        <table id="traj-table"></table>
      </div>
      <div class="panel">
        <h3>Failure Taxonomy Breakdown</h3>
        <div id="failure-bars"></div>
      </div>
    </section>

    <section id="tab-compare" class="section">
      <div class="panel">
        <h3>Pairwise Arm Comparison</h3>
        <div class="toolbar" id="compare-controls">
          <label style="font-size:0.84rem;">Arm A <select id="cmp-a"></select></label>
          <label style="font-size:0.84rem;">Arm B <select id="cmp-b"></select></label>
          <button class="btn btn-primary" id="cmp-run-btn">Compare Arms</button>
        </div>
        <div id="compare-output"></div>
      </div>
      <div class="panel">
        <h3>Power &amp; Sample-Size Simulator</h3>
        <div class="toolbar" id="power-controls">
          <label style="font-size:0.82rem;">Tasks <input type="number" id="pwr-tasks" value="15" min="1" max="200" style="width:72px;"/></label>
          <label style="font-size:0.82rem;">Trials/cond <input type="number" id="pwr-trials" value="5" min="1" max="50" style="width:68px;"/></label>
          <label style="font-size:0.82rem;">Assumed Effect (pp) <input type="number" id="pwr-effect" value="15" min="0" max="100" step="1" style="width:72px;"/></label>
          <label style="font-size:0.82rem;">Min Effect (pp) <input type="number" id="pwr-min" value="3" min="0" max="100" step="0.5" style="width:72px;"/></label>
          <button class="btn btn-primary" id="pwr-run-btn">Simulate Power</button>
        </div>
        <div id="power-output"></div>
      </div>
    </section>

    <section id="tab-provenance" class="section">
      <div class="panel">
        <h3>Reproducibility &amp; Audit Checks</h3>
        <div class="check-list" id="verify-list"></div>
      </div>
      <div class="panel">
        <h3>Cryptographic Hashes &amp; Freeze Records</h3>
        <div id="hash-table"></div>
      </div>
    </section>
  </main>
</div>

<div class="drawer-backdrop" id="run-drawer-backdrop">
  <div class="drawer" role="dialog" aria-label="Run details">
    <div style="display:flex;justify-content:space-between;align-items:center;">
      <h3 style="margin:0;" id="drawer-title">Run Details</h3>
      <button class="btn" id="drawer-close-btn">Close</button>
    </div>
    <div id="drawer-body"></div>
  </div>
</div>

<script id="forge-data" type="application/json">{safe_json}</script>
<script>
(function() {{
  let STATE = JSON.parse(document.getElementById("forge-data").textContent);
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}}[c]));
  const fmt = (v, suffix = "") => v === null || v === undefined ? "n/a" : (typeof v === "number" && !Number.isInteger(v) ? v.toFixed(2) : String(v)) + suffix;
  const pill = (text, kind = "neutral") => `<span class="pill pill-${{kind}}">${{esc(text)}}</span>`;

  // Theme toggle
  const savedTheme = localStorage.getItem("forge-theme") || "light";
  document.documentElement.setAttribute("data-theme", savedTheme);
  document.getElementById("theme-btn").onclick = () => {{
    const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    localStorage.setItem("forge-theme", next);
  }};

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
    document.querySelectorAll(".nav-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
    document.querySelectorAll(".section").forEach((s) => s.classList.toggle("active", s.id === "tab-" + tab));
    document.getElementById("hdr-view").textContent = TAB_TITLES[tab] || tab;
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
      document.getElementById("copy-json-btn").textContent = "Copied!";
      setTimeout(() => document.getElementById("copy-json-btn").textContent = "Copy JSON", 1200);
    }} catch (_) {{}}
  }};

  // Drawer
  const backdrop = document.getElementById("run-drawer-backdrop");
  document.getElementById("drawer-close-btn").onclick = () => backdrop.classList.remove("open");
  backdrop.onclick = (e) => {{ if (e.target === backdrop) backdrop.classList.remove("open"); }};

  function openRunDrawer(run) {{
    document.getElementById("drawer-title").textContent = `${{run.task_id}} (${{run.condition}} #${{run.trial}})`;
    const sub = run.subtests_total !== null ? `${{run.subtests_passed}}/${{run.subtests_total}}` : "n/a";
    const churn = run.lines_added !== null ? `+${{run.lines_added}} / -${{run.lines_deleted}} (${{run.files_modified}} files)` : "n/a";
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
      ["Tokens (In/Cached/Out)", run.tokens !== null ? `${{run.tokens}} (${{run.input_tokens}} / ${{run.cached_input_tokens ?? 0}} / ${{run.output_tokens}})` : "n/a"],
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

    // Experiment selector in live mode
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

    // Condition selectors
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

    // Nav pills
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
    renderStaticCompareAndPowerHint();
  }}

  function renderOverview() {{
    const rep = STATE.report;
    const banner = document.getElementById("verdict-banner");
    const kpi = document.getElementById("kpi-grid");
    const gList = document.getElementById("guardrail-list");
    const fTable = document.getElementById("family-table");
    if (!rep) {{
      banner.innerHTML = `<div><strong>Single-arm experiment</strong> &mdash; select two distinct conditions to compute comparative statistics.</div>`;
      kpi.innerHTML = ""; gList.innerHTML = ""; fTable.innerHTML = "";
      return;
    }}
    const vKind = rep.verdict === "PROMOTE" ? "green" : (rep.verdict === "REJECT" ? "red" : "amber");
    banner.innerHTML = `
      <div>
        <div style="display:flex;align-items:center;gap:0.65rem;flex-wrap:wrap;">
          ${{pill(rep.verdict, vKind)}}
          <strong>${{esc(STATE.experiment.treatment_condition)}} vs ${{esc(STATE.experiment.baseline_condition)}}</strong>
          <span style="color:var(--soft);font-size:0.88rem;">${{rep.n_tasks}} tasks &bull; ${{rep.pending_runs}} pending</span>
        </div>
        <div style="margin-top:0.45rem;font-size:0.88rem;color:var(--muted);">Reasons: <code>${{esc(rep.reasons.join("; "))}}</code></div>
      </div>
      <div style="font-size:0.82rem;color:var(--soft);">${{esc(rep.regression_rate_limitation)}}</div>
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
        <div class="card-value">${{fmt(rep.estimate_pp, " pp")}}</div>
        <div class="card-sub">95% CI ${{fmt(rep.ci_lo_pp)}} to ${{fmt(rep.ci_hi_pp)}} pp<br/>perm p=${{fmt(perm.two_sided_p)}} (${{esc(perm.method)}})${{wilStr}}</div>
      </div>
      <div class="card">
        <div class="card-label">Subtest Partial Credit</div>
        <div class="card-value">${{fmt(rep.subtest_estimate_pp, " pp")}}</div>
        <div class="card-sub">95% CI ${{fmt(rep.subtest_ci_lo_pp)}} to ${{fmt(rep.subtest_ci_hi_pp)}} pp${{wtlStr}}</div>
      </div>
      <div class="card">
        <div class="card-label">Token &amp; Latency Change</div>
        <div class="card-value">${{fmt(tel.relative_token_change_pct, "%")}}</div>
        <div class="card-sub">Token CI ${{fmt(tel.relative_token_ci_lo_pct)}} to ${{fmt(tel.relative_token_ci_hi_pct)}}%<br/>Wall Δ ${{fmt(tel.relative_wall_change_pct, "%")}} &bull; Churn Δ ${{fmt(tel.relative_patch_churn_change_pct, "%")}}${{cacheStr}}</div>
      </div>
      <div class="card">
        <div class="card-label">Calibration &amp; Headroom</div>
        <div class="card-value">${{esc(sat.status)}}</div>
        <div class="card-sub">Ceiling ${{sat.baseline_ceiling_tasks}}/${{rep.n_tasks}} &bull; Discordant ${{sat.discordant_tasks}}<br/>Headroom ${{fmt(sat.max_possible_gain_pp, " pp")}}</div>
      </div>
    `;
    const checks = [
      ["Experiment Health", rep.health.ok, `B crash ${{fmt(rep.health.baseline.crash_rate_pct, "%")}} / S crash ${{fmt(rep.health.skill.crash_rate_pct, "%")}}`],
      ["Token Guardrail", rep.guardrails.token_ok, `max +${{rep.rule.max_token_increase_pct}}%`],
      ["Task Drop Guardrail", rep.guardrails.task_drop_ok, `max -${{rep.rule.max_task_drop_pp}} pp`],
      ["Regression Guardrail", rep.guardrails.regression_ok, `skill reg ${{fmt(rep.health.skill.regression_rate_pct, "%")}}`],
      ["Tamper Guardrail", rep.guardrails.tamper_ok, `skill tamper ${{fmt(rep.health.skill.tamper_rate_pct, "%")}}`],
      ["Sample Size", rep.enough_data, `${{rep.n_tasks}}/${{rep.rule.min_tasks}} tasks`]
    ];
    gList.innerHTML = checks.map(([name, ok, detail]) => `
      <div class="check-item">
        <div><strong>${{name}}</strong><div style="font-size:0.76rem;color:var(--soft);">${{esc(detail)}}</div></div>
        ${{pill(ok ? "OK" : "FAIL", ok ? "green" : "red")}}
      </div>
    `).join("");

    const fams = Object.entries(rep.family_breakdown || {{}});
    fTable.innerHTML = `<thead><tr><th>Family</th><th>Tasks</th><th>Baseline</th><th>Treatment</th><th>Mean Delta</th></tr></thead><tbody>` +
      fams.map(([f, d]) => `<tr><td>${{esc(f)}}</td><td>${{d.n_tasks}}</td><td>${{fmt(d.baseline_rate_pct, "%")}}</td><td>${{fmt(d.skill_rate_pct, "%")}}</td><td>${{d.delta_pp >= 0 ? "+" : ""}}${{fmt(d.delta_pp, " pp")}}</td></tr>`).join("") +
      `</tbody>`;
  }}

  function renderTasks() {{
    const rep = STATE.report;
    const fWrap = document.getElementById("forest-wrap");
    const tTable = document.getElementById("tasks-table");
    const famSel = document.getElementById("task-family-filter");
    if (!rep || !rep.tasks.length) {{
      fWrap.innerHTML = "<p>No paired task results available.</p>";
      tTable.innerHTML = "";
      return;
    }}
    const fams = [...new Set(rep.tasks.map((t) => t.family))].sort();
    const curFam = famSel.value;
    famSel.innerHTML = `<option value="">All families</option>` + fams.map((f) => `<option value="${{esc(f)}}">${{esc(f)}}</option>`).join("");
    famSel.value = curFam;

    const q = document.getElementById("task-search").value.toLowerCase();
    const sortMode = document.getElementById("task-sort").value;
    let rows = rep.tasks.filter((t) => (!curFam || t.family === curFam) && (!q || t.task_id.toLowerCase().includes(q)));
    rows.sort((a, b) => sortMode === "name" ? a.task_id.localeCompare(b.task_id) : (sortMode === "delta_asc" ? a.delta_pp - b.delta_pp : b.delta_pp - a.delta_pp));

    // Forest plot SVG
    const rowH = 26, topPad = 26, leftW = 180, plotW = 420, rightW = 95;
    const width = leftW + plotW + rightW, height = topPad + rows.length * rowH + 22, zeroX = leftW + plotW / 2;
    let svg = `<svg viewBox="0 0 ${{width}} ${{height}}" width="100%" style="max-width:${{width}}px;font-family:var(--mono);font-size:11.5px;">` +
      `<line x1="${{zeroX}}" y1="18" x2="${{zeroX}}" y2="${{height - 14}}" stroke="#64748b" stroke-dasharray="4 3"/>` +
      `<text x="${{leftW}}" y="14" fill="#64748b">-100 pp</text><text x="${{zeroX - 6}}" y="14" fill="#64748b">0</text><text x="${{leftW + plotW - 44}}" y="14" fill="#64748b">+100 pp</text>`;
    rows.forEach((t, i) => {{
      const y = topPad + i * rowH + rowH / 2;
      const w = Math.abs(t.delta_pp) / 100 * (plotW / 2);
      const x = t.delta_pp >= 0 ? zeroX : zeroX - w;
      const col = t.delta_pp > 0 ? "#16a34a" : (t.delta_pp < 0 ? "#dc2626" : "#94a3b8");
      svg += `<g class="forest-row" data-task="${{esc(t.task_id)}}" style="cursor:pointer;">` +
        `<text x="4" y="${{y + 4}}" fill="currentColor">${{esc(t.task_id)}}</text>` +
        (w > 0 ? `<rect x="${{x.toFixed(1)}}" y="${{(y - 7).toFixed(1)}}" width="${{Math.max(w, 2).toFixed(1)}}" height="14" rx="3" fill="${{col}}" opacity="0.88"/>`
               : `<circle cx="${{zeroX}}" cy="${{y}}" r="3.5" fill="${{col}}"/>`) +
        `<text x="${{leftW + plotW + 10}}" y="${{y + 4}}" fill="currentColor">${{t.delta_pp >= 0 ? "+" : ""}}${{t.delta_pp.toFixed(1)}} pp</text></g>`;
    }});
    svg += `</svg>`;
    fWrap.innerHTML = svg;
    fWrap.querySelectorAll(".forest-row").forEach((g) => {{
      g.onclick = () => {{
        document.getElementById("run-search").value = g.dataset.task;
        renderRuns();
        switchTab("runs");
      }};
    }});

    tTable.innerHTML = `<thead><tr><th>Task</th><th>Family</th><th>Baseline</th><th>Treatment</th><th>Delta</th><th>Subtest Δ</th><th>Valid (B/T)</th></tr></thead><tbody>` +
      rows.map((t) => `<tr class="clickable" data-task="${{esc(t.task_id)}}"><td><code>${{esc(t.task_id)}}</code></td><td>${{esc(t.family)}}</td><td>${{(t.baseline_rate * 100).toFixed(1)}}%</td><td>${{(t.skill_rate * 100).toFixed(1)}}%</td><td>${{t.delta_pp >= 0 ? "+" : ""}}${{t.delta_pp.toFixed(1)}} pp</td><td>${{t.subtest_delta_pp !== null ? (t.subtest_delta_pp >= 0 ? "+" : "") + t.subtest_delta_pp.toFixed(1) + " pp" : "n/a"}}</td><td>${{t.baseline_valid}}/${{t.skill_valid}}</td></tr>`).join("") +
      `</tbody>`;
    tTable.querySelectorAll("tr.clickable").forEach((tr) => {{
      tr.onclick = () => {{
        document.getElementById("run-search").value = tr.dataset.task;
        renderRuns();
        switchTab("runs");
      }};
    }});
  }}
  ["task-search", "task-family-filter", "task-sort"].forEach((id) => document.getElementById(id).oninput = renderTasks);

  function renderRuns() {{
    const q = document.getElementById("run-search").value.toLowerCase();
    const cond = document.getElementById("run-cond-filter").value;
    const status = document.getElementById("run-status-filter").value;
    const tamperOnly = document.getElementById("run-tamper-only").checked;
    const filtered = STATE.runs.filter((r) =>
      (!q || r.task_id.toLowerCase().includes(q) || (r.run_id || "").toLowerCase().includes(q)) &&
      (!cond || r.condition === cond) &&
      (!status || r.status === status) &&
      (!tamperOnly || r.tamper_detected)
    );
    document.getElementById("run-count-label").textContent = `${{filtered.length}} / ${{STATE.runs.length}} runs`;
    const table = document.getElementById("runs-table");
    table.innerHTML = `<thead><tr><th>Pos</th><th>Task</th><th>Condition</th><th>Trial</th><th>Status</th><th>Subtests</th><th>Reg</th><th>Tamper</th><th>Churn</th><th>Tokens</th><th>Wall</th></tr></thead><tbody>` +
      filtered.map((r) => {{
        const sk = r.status === "passed" ? "green" : (r.status === "regressed" || r.status === "failed" ? "red" : "amber");
        const sub = r.subtests_total !== null ? `${{r.subtests_passed}}/${{r.subtests_total}}` : "-";
        const churn = r.lines_added !== null ? `+${{r.lines_added}}/-${{r.lines_deleted}}` : "-";
        return `<tr class="clickable" data-pos="${{r.pos}}"><td>${{r.pos}}</td><td><code>${{esc(r.task_id)}}</code></td><td><code>${{esc(r.condition)}}</code></td><td>${{r.trial}}</td><td>${{pill(r.status, sk)}}</td><td>${{sub}}</td><td>${{r.regression_status ? pill(r.regression_status, r.regression_status === "passed" ? "green" : "red") : "-"}}</td><td>${{r.tamper_detected ? pill("TAMPER", "red") : "0"}}</td><td>${{churn}}</td><td>${{r.tokens ?? "-"}}</td><td>${{r.wall_seconds !== null ? r.wall_seconds.toFixed(2) + "s" : "-"}}</td></tr>`;
      }}).join("") + `</tbody>`;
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

  function renderTrajectories() {{
    const conds = Object.entries(STATE.trajectories.conditions || {{}});
    const tTable = document.getElementById("traj-table");
    const fBars = document.getElementById("failure-bars");
    if (!conds.length) {{
      tTable.innerHTML = "<tbody><tr><td>No trajectory records.</td></tr></tbody>";
      fBars.innerHTML = "";
      return;
    }}
    tTable.innerHTML = `<thead><tr><th>Condition</th><th>Runs</th><th>Parsed</th><th>Median Turns</th><th>Cmds Before First Edit</th><th>Verified After Edit</th><th>Tool Mix</th></tr></thead><tbody>` +
      conds.map(([c, d]) => `<tr><td><code>${{esc(c)}}</code></td><td>${{d.runs}}</td><td>${{d.parsed_trajectories}}</td><td>${{fmt(d.median_turns)}}</td><td>${{fmt(d.median_commands_before_first_edit)}}</td><td>${{fmt(d.verified_after_last_edit_pct, "%")}}</td><td><code>${{esc(JSON.stringify(d.tool_calls))}}</code></td></tr>`).join("") +
      `</tbody>`;
    fBars.innerHTML = conds.map(([c, d]) => {{
      const entries = Object.entries(d.failure_categories || {{}});
      if (!entries.length) return `<p><code>${{esc(c)}}</code>: ${{pill("0 failures", "green")}}</p>`;
      return `<div style="margin-bottom:0.75rem;"><strong><code>${{esc(c)}}</code></strong>: ` +
        entries.map(([k, v]) => `${{pill(k + ": " + v, "amber")}} `).join("") + `</div>`;
    }}).join("");
  }}

  function renderProvenance() {{
    const vList = document.getElementById("verify-list");
    vList.innerHTML = STATE.verification.lines.slice(1).map((line) => {{
      const ok = line.includes("[OK]");
      return `<div class="check-item"><span>${{esc(line.replace(/^\\s*\\[(OK|FAIL)\\]\\s*/, ""))}}</span>${{pill(ok ? "OK" : "FAIL", ok ? "green" : "red")}}</div>`;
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
      hashes.map(([k, v]) => `<tr><th style="width:210px;">${{k}}</th><td><code>${{esc(v)}}</code></td></tr>`).join("") +
      `</tbody></table>`;
  }}

  function renderStaticCompareAndPowerHint() {{
    if (STATE.mode !== "live") {{
      document.getElementById("compare-output").innerHTML = `<p style="color:var(--muted);font-size:0.88rem;">Run <code>forge ui --db ${{esc(STATE.db_name)}}</code> for live cross-arm comparisons and interactive Monte Carlo power simulations, or use the top Base/Treat condition selectors above.</p>`;
      document.getElementById("power-output").innerHTML = `<p style="color:var(--muted);font-size:0.88rem;">Run <code>forge power --db ${{esc(STATE.db_name)}} --experiment-id ${{esc(STATE.experiment.experiment_id)}} --tasks 15 --trials 5 --effect-pp 15</code> or launch <code>forge ui</code> to simulate interactively.</p>`;
    }}
  }}

  // Live mode API wiring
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
      // Client-side recompute quick notice if static
      document.getElementById("hdr-view").textContent = `${{b}} vs ${{t}} (static view: use forge ui for live recomputation)`;
    }}
  }};
  document.getElementById("base-cond").onchange = onCondChange;
  document.getElementById("treat-cond").onchange = onCondChange;

  document.getElementById("cmp-run-btn").onclick = async () => {{
    const a = document.getElementById("cmp-a").value;
    const b = document.getElementById("cmp-b").value;
    if (STATE.mode !== "live") return;
    const qs = new URLSearchParams({{ exp: STATE.experiment.experiment_id, a, b }});
    const res = await fetch("/api/compare?" + qs.toString());
    const data = await res.json();
    if (!res.ok) {{
      document.getElementById("compare-output").innerHTML = pill(data.error || "Comparison error", "red");
      return;
    }}
    document.getElementById("compare-output").innerHTML = `
      <div class="grid">
        <div class="card"><div class="card-label">Effect (${{esc(b)}} - ${{esc(a)}})</div><div class="card-value">${{fmt(data.estimate_pp, " pp")}}</div><div class="card-sub">95% CI ${{fmt(data.ci_lo_pp)}} to ${{fmt(data.ci_hi_pp)}} pp &bull; p=${{fmt(data.permutation_test.two_sided_p)}}</div></div>
        <div class="card"><div class="card-label">Subtest Delta</div><div class="card-value">${{fmt(data.subtest_estimate_pp, " pp")}}</div><div class="card-sub">95% CI ${{fmt(data.subtest_ci_lo_pp)}} to ${{fmt(data.subtest_ci_hi_pp)}} pp</div></div>
        <div class="card"><div class="card-label">Token / Wall Delta</div><div class="card-value">${{fmt(data.relative_token_change_pct, "%")}}</div><div class="card-sub">Wall Δ ${{fmt(data.relative_wall_change_pct, "%")}} &bull; Shared ${{data.shared_tasks}} tasks</div></div>
      </div>`;
  }};

  document.getElementById("pwr-run-btn").onclick = async () => {{
    if (STATE.mode !== "live") return;
    const qs = new URLSearchParams({{
      exp: STATE.experiment.experiment_id,
      tasks: document.getElementById("pwr-tasks").value,
      trials: document.getElementById("pwr-trials").value,
      effect_pp: document.getElementById("pwr-effect").value,
      min_effect_pp: document.getElementById("pwr-min").value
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
