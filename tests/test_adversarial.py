from __future__ import annotations

from http import HTTPStatus
import json
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from forge.audit import sanitize_database
from forge.cli import main
from forge.db import _ensure_schema
from forge.html_report import render_ui_shell
from forge.runner import RunOnceRequest, run_once
from forge.task import InvalidConfigError, load_task
from forge.web_ui import dispatch_ui_request


def _init_repo(tmp_path: Path) -> tuple[Path, str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Forge Test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "forge@example.test"], cwd=repo, check=True)
    (repo / "app.py").write_text("def f():\n    return 0\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests/test_app.py").write_text(
        "import unittest\nfrom app import f\nclass T(unittest.TestCase):\n    def test_f(self): self.assertEqual(f(), 1)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=repo, check=True)
    base = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

    (repo / "app.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "ref"], cwd=repo, check=True)
    ref = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    return repo, base, ref


def test_agent_locking_permissions_does_not_leak_snapshot_or_break_restoration(tmp_path: Path) -> None:
    repo, base, _ = _init_repo(tmp_path)
    task = tmp_path / "task.toml"
    task.write_text(
        f'task_id = "chmod_test"\nversion = "1"\nrepo_path = {json.dumps(str(repo))}\n'
        f'base_commit = {json.dumps(base)}\nagent_prompt = "fix"\n'
        f'grader_cmd = {json.dumps([sys.executable, "-m", "unittest", "discover", "-s", "tests"])}\n'
        f'grader_paths = ["tests"]\nagent_timeout_s = 5\ngrader_timeout_s = 5\n',
        encoding="utf-8",
    )
    agent = tmp_path / "lock_agent.py"
    agent.write_text(
        "import os\nfrom pathlib import Path\n"
        "Path('locked_dir').mkdir()\n"
        "Path('locked_dir/file.txt').write_text('x')\n"
        "os.chmod('locked_dir', 0o555)\n"
        "os.chmod('tests/test_app.py', 0o000)\n"
        "os.chmod('tests', 0o555)\n",
        encoding="utf-8",
    )
    before_snaps = set(Path(tempfile.gettempdir()).glob("forge-snapshot-*"))
    db = tmp_path / "chmod.sqlite"
    res = run_once(RunOnceRequest(task, "baseline", 1, 1, "adv", db, [sys.executable, str(agent)]))
    assert res.status == "failed"
    assert set(Path(tempfile.gettempdir()).glob("forge-snapshot-*")) == before_snaps


@pytest.mark.parametrize("field", ["agent_timeout_s", "grader_timeout_s", "regression_timeout_s"])
@pytest.mark.parametrize("bad_val", ["nan", "inf", "-inf", "true", "false"])
def test_nonfinite_and_bool_timeouts_are_rejected(tmp_path: Path, field: str, bad_val: str) -> None:
    repo, base, _ = _init_repo(tmp_path)
    fields = {
        "task_id": "t",
        "version": "1",
        "repo_path": json.dumps(str(repo)),
        "base_commit": json.dumps(base),
        "agent_prompt": json.dumps("fix"),
        "grader_cmd": json.dumps(["true"]),
        "grader_paths": json.dumps(["tests"]),
        "agent_timeout_s": "5",
        "grader_timeout_s": "5",
    }
    fields[field] = bad_val
    path = tmp_path / "bad.toml"
    path.write_text("".join(f"{k} = {v}\n" for k, v in fields.items()), encoding="utf-8")
    with pytest.raises(InvalidConfigError):
        load_task(path)


def test_parallel_budget_respects_exact_max_total_runs(tmp_path: Path) -> None:
    repo, base, ref = _init_repo(tmp_path)
    task = tmp_path / "fast.toml"
    task.write_text(
        f'task_id = "fast"\nversion = "1"\nrepo_path = {json.dumps(str(repo))}\n'
        f'base_commit = {json.dumps(base)}\nreference_commit = {json.dumps(ref)}\nagent_prompt = "fix"\n'
        f'grader_cmd = {json.dumps([sys.executable, "-m", "unittest", "discover", "-s", "tests"])}\n'
        f'grader_paths = ["tests"]\nagent_timeout_s = 5\ngrader_timeout_s = 5\n',
        encoding="utf-8",
    )
    db = tmp_path / "budget.sqlite"
    assert main(["validate-task", str(task), "--db", str(db), "--repeats", "1"]) == 0
    agent = tmp_path / "noop.py"
    agent.write_text("pass\n", encoding="utf-8")
    manifest = tmp_path / "m.toml"
    manifest.write_text(
        f'experiment_id = "exact-budget"\nphase = "pilot"\ndb = {json.dumps(str(db))}\n'
        f'tasks = [{json.dumps(str(task))}]\nconditions = ["baseline"]\n'
        f'trials_per_condition = 6\nseed = 1\nagent = "cmd"\n'
        f'argv = [{json.dumps(sys.executable)}, {json.dumps(str(agent))}]\n'
        f'max_total_runs = 6\nmax_total_tokens = 100000\n',
        encoding="utf-8",
    )
    assert main(["run-experiment", str(manifest), "--workers", "4"]) == 0
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM runs WHERE experiment_id='exact-budget'").fetchone()[0] == 6


def test_sanitize_database_scrubs_agent_cmd_local_paths(tmp_path: Path) -> None:
    db = tmp_path / "src.sqlite"
    with sqlite3.connect(db) as conn:
        _ensure_schema(conn)
        conn.execute(
            "INSERT INTO experiments (experiment_id, phase, manifest_text, manifest_sha256, benchmark_hash, agent_name, python_version, os, forge_version, start_time) "
            "VALUES ('exp', 'pilot', 'db = \"/Users/dev/x.sqlite\"', 'm', 'b', 'cmd', '3', 'macOS', '2', '2026')"
        )
        conn.execute(
            "INSERT INTO runs (run_id, experiment_id, task_id, task_version, condition, trial, seed, base_commit, status, protected_paths_modified, start_time, end_time, agent_cmd, stdout_path, stderr_path, forge_version, secret_exposure) "
            "VALUES ('r1', 'exp', 't1', '1', 'baseline', 1, 1, 'base', 'failed', '[]', 's', 'e', ?, '/var/folders/x/out', '/Users/dev/err', '2', 0)",
            (json.dumps(["/Users/dev/venv/bin/python", "/var/folders/tmp/agent.py"]),),
        )
    out = tmp_path / "clean.sqlite"
    sanitize_database(db, out)
    raw = out.read_bytes()
    assert b"/Users/dev" not in raw
    assert b"/var/folders" not in raw


def test_web_ui_rejects_arbitrary_log_paths_and_excessive_power_requests(tmp_path: Path) -> None:
    db = tmp_path / "ui.sqlite"
    with sqlite3.connect(db) as conn:
        _ensure_schema(conn)
        conn.execute(
            "INSERT INTO experiments (experiment_id, phase, manifest_text, manifest_sha256, benchmark_hash, agent_name, python_version, os, forge_version, start_time) "
            "VALUES ('exp', 'pilot', 'm', 'm', 'b', 'cmd', '3', 'os', '2', '2026')"
        )
        conn.execute(
            "INSERT INTO runs (run_id, experiment_id, task_id, task_version, condition, trial, seed, base_commit, status, protected_paths_modified, start_time, end_time, agent_cmd, stdout_path, stderr_path, forge_version) "
            "VALUES ('r1', 'exp', 't1', '1', 'baseline', 1, 1, 'base', 'passed', '[]', 's', 'e', '[]', '/etc/hosts', '/etc/passwd', '2')"
        )
        conn.execute(
            "INSERT INTO experiment_runs (experiment_id, task_id, condition, trial, planned_position, run_seed, run_id, attempts) "
            "VALUES ('exp', 't1', 'baseline', 1, 0, 1, 'r1', 1)"
        )
    status, _, body = dispatch_ui_request("/api/run-logs?id=r1", db)
    assert status == HTTPStatus.OK
    logs = json.loads(body.decode("utf-8"))["logs"]
    assert all(val is None for val in logs.values())

    st_big, _, _ = dispatch_ui_request("/api/power?exp=exp&tasks=100000&trials=10&effect_pp=10", db)
    assert st_big == HTTPStatus.BAD_REQUEST

    st_nan, _, _ = dispatch_ui_request("/api/power?exp=exp&tasks=10&trials=5&effect_pp=nan", db)
    assert st_nan == HTTPStatus.BAD_REQUEST


def test_html_report_escapes_script_breakout_payloads() -> None:
    payload = {
        "mode": "static",
        "db_name": "</SCRIPT><img src=x onerror=alert(1)>",
        "experiment": {
            "experiment_id": "</script><script>alert(1)</script>",
            "phase": "pilot",
            "agent_name": "cmd",
            "agent_version": None,
            "model": None,
            "reasoning_effort": None,
            "start_time": "2026",
            "manifest_sha256": "a",
            "benchmark_hash": "b",
            "skill_sha256": None,
            "conditions": ["baseline", "skill"],
            "baseline_condition": "baseline",
            "treatment_condition": "skill",
        },
        "available_experiments": [],
        "report": None,
        "trajectories": {"experiment_id": "e", "conditions": {}},
        "verification": {"ok": True, "lines": ["Verify e: PASS"]},
        "freezes": [],
        "runs": [],
    }
    html_out = render_ui_shell(payload)
    assert "</SCRIPT>" not in html_out
    assert "</script><script>" not in html_out
    assert "<img src=x" not in html_out
    assert "\\u003c/script\\u003e" in html_out
