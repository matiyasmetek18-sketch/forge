from __future__ import annotations

from http import HTTPStatus
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

from forge.cli import main
from forge.db import _ensure_schema
from forge.web_ui import dispatch_ui_request


def _seed_ui_db(tmp_path: Path, *, v8_legacy: bool = False) -> Path:
    db = tmp_path / ("v8_ui.sqlite" if v8_legacy else "ui.sqlite")
    with sqlite3.connect(db) as conn:
        _ensure_schema(conn)
        conn.execute(
            "INSERT INTO experiments (experiment_id, phase, manifest_text, manifest_sha256, benchmark_hash, skill_sha256, agent_name, model, python_version, os, forge_version, start_time) "
            "VALUES ('ui-exp', 'pilot', 'manifest', 'mhash', 'bhash', 'shash', 'cmd', 'gpt-test', '3.14', 'test', '2.0.0', '2026-12-03T10:00:00+00:00')"
        )
        pos = 0
        for tid, fam in (("task_alpha", "state-mutation"), ("task_beta", "algorithm-logic")):
            for cond in ("baseline", "v1", "v2"):
                for trial in (1, 2):
                    rid = f"run-{pos}"
                    status = "passed" if cond == "v2" else ("regressed" if cond == "v1" and tid == "task_alpha" else "failed")
                    conn.execute(
                        "INSERT INTO runs (run_id, experiment_id, task_id, task_version, condition, trial, seed, base_commit, status, protected_paths_modified, start_time, end_time, agent_cmd, stdout_path, stderr_path, forge_version, skill_sha256, prompt_template_version, snapshot_tree_sha, input_tokens, output_tokens, wall_seconds, command_count, task_family, regression_status, subtests_passed, subtests_total, files_modified, lines_added, lines_deleted, tamper_detected, secret_exposure) "
                        "VALUES (?, 'ui-exp', ?, '2', ?, ?, ?, 'base', ?, '[]', 's', 'e', '[]', 'out', 'err', '2.0.0', ?, ?, ?, 100, 20, 1.2, 4, ?, ?, ?, 2, 1, 3, 1, 0, 0)",
                        (
                            rid,
                            tid,
                            cond,
                            trial,
                            pos,
                            status,
                            None if cond == "baseline" else "shash",
                            None if cond == "baseline" else 1,
                            f"tree-{tid}",
                            fam,
                            "failed" if status == "regressed" else "passed",
                            2 if status == "passed" else 1,
                        ),
                    )
                    conn.execute(
                        "INSERT INTO experiment_runs (experiment_id, task_id, condition, trial, planned_position, run_seed, run_id, attempts) "
                        "VALUES ('ui-exp', ?, ?, ?, ?, ?, ?, 1)",
                        (tid, cond, trial, pos, pos, rid),
                    )
                    pos += 1
        if v8_legacy:
            conn.execute("DROP TABLE run_trajectories")
            conn.execute("PRAGMA user_version = 8")
    return db


def test_cli_help_shows_workflow_navigation() -> None:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    proc = subprocess.run(
        [sys.executable, "-m", "forge.cli", "--help"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "Typical evaluation workflow:" in proc.stdout
    assert "forge ui" in proc.stdout
    assert "forge report-html" in proc.stdout

    ver = subprocess.run(
        [sys.executable, "-m", "forge.cli", "--version"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "forge 2.0.0" in ver.stdout


def test_html_dashboard_renders_all_nav_views_and_handles_v8_readonly(tmp_path: Path) -> None:
    db = _seed_ui_db(tmp_path, v8_legacy=True)
    before = db.read_bytes()
    out = tmp_path / "ui.html"
    assert main([
        "report-html", "--db", str(db), "--experiment-id", "ui-exp",
        "--treatment-condition", "v2", "--out", str(out), "--bootstrap-samples", "100",
    ]) == 0
    assert db.read_bytes() == before

    html_text = out.read_text(encoding="utf-8")
    for label in (
        "1. Overview",
        "2. Tasks &amp; Forest Plot",
        "3. Runs Explorer",
        "4. Trajectories &amp; Failures",
        "5. Compare &amp; Power",
        "6. Provenance &amp; Audit",
        "run-drawer-backdrop",
        "arm-bars",
        "wtl-panel",
        "task-heatmap",
        "scatter-wrap",
        "power-curve-wrap",
        "run-export-btn",
        "freeze-table",
        "svg-tooltip",
        "drawer-copy-btn",
        "task_alpha",
        "task_beta",
    ):
        assert label in html_text


def test_web_ui_routes_and_live_navigation(tmp_path: Path) -> None:
    db = _seed_ui_db(tmp_path)

    status, ctype, body = dispatch_ui_request("/", db, default_experiment_id="ui-exp", bootstrap_samples=100)
    assert status == HTTPStatus.OK and "text/html" in ctype
    html_body = body.decode("utf-8")
    assert "Forge Navigator" in html_body
    assert '"mode":"live"' in html_body

    status, ctype, body = dispatch_ui_request("/api/experiments", db, bootstrap_samples=100)
    assert status == HTTPStatus.OK and "application/json" in ctype
    exps = json.loads(body.decode("utf-8"))
    assert len(exps["experiments"]) == 1
    assert exps["experiments"][0]["experiment_id"] == "ui-exp"
    assert exps["experiments"][0]["planned_runs"] == 12

    status, _, body = dispatch_ui_request(
        "/api/experiment?id=ui-exp&baseline=baseline&treatment=v2",
        db,
        bootstrap_samples=100,
    )
    assert status == HTTPStatus.OK
    exp_data = json.loads(body.decode("utf-8"))
    assert exp_data["report"]["estimate_pp"] == 100.0
    assert exp_data["report"]["health"]["ok"] is True

    status, _, body = dispatch_ui_request("/api/compare?exp=ui-exp&a=v1&b=v2", db, bootstrap_samples=100)
    assert status == HTTPStatus.OK
    cmp_data = json.loads(body.decode("utf-8"))
    assert cmp_data["estimate_pp"] == 100.0

    status, _, body = dispatch_ui_request(
        "/api/power?exp=ui-exp&tasks=10&trials=4&effect_pp=30",
        db,
        bootstrap_samples=100,
    )
    assert status == HTTPStatus.OK
    pwr_data = json.loads(body.decode("utf-8"))
    assert pwr_data["tasks"] == 10 and pwr_data["power_promote_pct"] > 50.0

    status, _, _ = dispatch_ui_request("/api/missing", db)
    assert status == HTTPStatus.NOT_FOUND

    status, _, body = dispatch_ui_request("/api/run-logs?id=run-0", db)
    assert status == HTTPStatus.OK
    logs_data = json.loads(body.decode("utf-8"))
    assert logs_data["run_id"] == "run-0" and "agent.stdout" in logs_data["logs"]

    status, _, _ = dispatch_ui_request("/api/experiment?id=does-not-exist", db)
    assert status == HTTPStatus.BAD_REQUEST
