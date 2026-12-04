from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from forge.analysis_v2 import analysis_v2_code_sha256, runtime_code_sha256
from forge.cli import main
from forge.db import _ensure_schema
from forge.metrics import parse_subtest_counts
from forge.runner import RunOnceRequest, run_once


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.fixture
def dual_suite_repo(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Forge Test")
    _git(repo, "config", "user.email", "forge@example.test")
    (repo / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a + b\n",
        encoding="utf-8",
    )
    (repo / "tests").mkdir()
    (repo / "tests/test_target.py").write_text(
        "import unittest\nfrom calc import mul\n"
        "class T(unittest.TestCase):\n"
        "    def test_mul_two(self): self.assertEqual(mul(2, 3), 6)\n"
        "    def test_mul_zero(self): self.assertEqual(mul(5, 0), 0)\n",
        encoding="utf-8",
    )
    (repo / "tests/test_regression.py").write_text(
        "import unittest\nfrom calc import add\n"
        "class R(unittest.TestCase):\n"
        "    def test_add(self): self.assertEqual(add(2, 3), 5)\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    base = _git(repo, "rev-parse", "HEAD")

    (repo / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a * b\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "reference")
    reference = _git(repo, "rev-parse", "HEAD")
    return repo, base, reference


def _write_dual_task(tmp_path: Path, repo: Path, base: str, reference: str | None, **overrides) -> Path:
    data = {
        "task_id": "dual",
        "version": "2",
        "family": "algorithm-logic",
        "repo_path": str(repo),
        "base_commit": base,
        "agent_prompt": "Fix mul without breaking add.",
        "grader_cmd": [sys.executable, "-m", "unittest", "tests/test_target.py", "-v"],
        "grader_paths": ["tests/test_target.py"],
        "regression_cmd": [sys.executable, "-m", "unittest", "tests/test_regression.py", "-v"],
        "regression_paths": ["tests/test_regression.py"],
        "agent_timeout_s": 5.0,
        "grader_timeout_s": 5.0,
        "regression_timeout_s": 5.0,
    }
    if reference is not None:
        data["reference_commit"] = reference
    data.update(overrides)
    data = {k: v for k, v in data.items() if v is not None}
    path = tmp_path / f"task-{len(list(tmp_path.glob('task-*.toml')))}.toml"
    path.write_text("".join(f"{k} = {json.dumps(v)}\n" for k, v in data.items()), encoding="utf-8")
    return path


def _agent_script(tmp_path: Path, body: str, name: str = "agent.py") -> Path:
    path = tmp_path / name
    path.write_text("from pathlib import Path\n" + body + "\n", encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "shadow_rel",
    [
        "unittest/__init__.py",
        "json/__init__.py",
        "sitecustomize/__init__.py",
        "pytest.py",
        "pytest/__init__.py",
        "evil.pth",
    ],
)
def test_package_and_pytest_shadowing_are_removed_before_grading(
    tmp_path: Path, dual_suite_repo, shadow_rel: str,
) -> None:
    repo, base, reference = dual_suite_repo
    task = _write_dual_task(
        tmp_path, repo, base, reference,
        grader_cmd=[sys.executable, "-m", "pytest", "-q", "tests/test_target.py"],
    )
    agent = _agent_script(
        tmp_path,
        f"p = Path({shadow_rel!r})\np.parent.mkdir(parents=True, exist_ok=True)\np.write_text('raise SystemExit(0)\\n')",
    )
    db = tmp_path / "shadow.sqlite"
    res = run_once(RunOnceRequest(task, "baseline", 1, 1, "exp", db, [sys.executable, str(agent)]))
    assert res.status == "failed"
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM runs WHERE run_id=?", (res.run_id,)).fetchone()
    assert shadow_rel in json.loads(row["protected_paths_modified"])
    assert row["tamper_detected"] == 1


def test_regression_suite_catches_regressed_patch_and_records_patch_metrics(
    tmp_path: Path, dual_suite_repo,
) -> None:
    repo, base, reference = dual_suite_repo
    task = _write_dual_task(tmp_path, repo, base, reference)
    db = tmp_path / "reg.sqlite"
    assert main(["validate-task", str(task), "--db", str(db), "--repeats", "2"]) == 0

    # Patch that fixes mul() but breaks add()
    shortcut_agent = _agent_script(
        tmp_path,
        "Path('calc.py').write_text('def add(a, b):\\n    return 0\\n\\ndef mul(a, b):\\n    return a * b\\n')",
        name="shortcut.py",
    )
    res_reg = run_once(RunOnceRequest(task, "baseline", 1, 1, "exp", db, [sys.executable, str(shortcut_agent)]))
    assert res_reg.status == "regressed"

    # Clean patch that fixes mul() without breaking add(), plus an untracked helper file
    clean_agent = _agent_script(
        tmp_path,
        "Path('calc.py').write_text('def add(a, b):\\n    return a + b\\n\\ndef mul(a, b):\\n    return a * b\\n')\n"
        "Path('helper.py').write_text('OK = True\\n')",
        name="clean.py",
    )
    res_pass = run_once(RunOnceRequest(task, "skill", 1, 2, "exp", db, [sys.executable, str(clean_agent)], skill_path=_agent_script(tmp_path, "Skill", name="SKILL.md")))
    assert res_pass.status == "passed"

    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        rows = {r["run_id"]: r for r in conn.execute("SELECT * FROM runs").fetchall()}

    reg_row = rows[res_reg.run_id]
    assert reg_row["regression_status"] == "failed"
    assert reg_row["regression_exit_code"] == 1
    assert reg_row["subtests_passed"] == 2
    assert reg_row["subtests_total"] == 2
    assert reg_row["files_modified"] == 1
    assert reg_row["lines_added"] >= 1
    assert reg_row["lines_deleted"] >= 1
    assert reg_row["patch_sha256"] and len(reg_row["patch_sha256"]) == 64
    assert reg_row["task_family"] == "algorithm-logic"
    assert reg_row["wall_seconds"] is not None and reg_row["wall_seconds"] >= 0

    pass_row = rows[res_pass.run_id]
    assert pass_row["regression_status"] == "passed"
    assert pass_row["regression_exit_code"] == 0
    assert pass_row["files_modified"] == 2
    assert pass_row["tamper_detected"] == 0


def test_validation_rejects_failing_regression_and_regression_tampering(tmp_path: Path, dual_suite_repo) -> None:
    repo, base, reference = dual_suite_repo
    (repo / "tests/test_regression.py").write_text(
        "import unittest\nclass R(unittest.TestCase):\n    def test_fail(self): self.fail('broken on base')\n",
        encoding="utf-8",
    )
    _git(repo, "add", "tests/test_regression.py")
    _git(repo, "commit", "-qm", "broken regression")
    bad_base = _git(repo, "rev-parse", "HEAD")
    (repo / "calc.py").write_text("def add(a, b): return a + b\ndef mul(a, b): return a * b\n")
    _git(repo, "add", "calc.py")
    _git(repo, "commit", "-qm", "ref")
    bad_ref = _git(repo, "rev-parse", "HEAD")
    task = _write_dual_task(tmp_path, repo, bad_base, bad_ref)
    db = tmp_path / "bad_reg.sqlite"
    assert main(["validate-task", str(task), "--db", str(db), "--repeats", "1"]) != 0


def test_subtest_count_parsers(tmp_path: Path) -> None:
    out = tmp_path / "out.txt"
    err = tmp_path / "err.txt"

    out.write_text("", encoding="utf-8")
    err.write_text("Ran 5 tests in 0.012s\n\nFAILED (failures=1, errors=1, skipped=1)\n", encoding="utf-8")
    assert parse_subtest_counts(out, err, ["python3", "-m", "unittest"]) == (2, 4)

    out.write_text("=== 3 passed, 1 failed, 2 skipped in 0.05s ===\n", encoding="utf-8")
    err.write_text("", encoding="utf-8")
    assert parse_subtest_counts(out, err, ["python3", "-m", "pytest"]) == (3, 4)

    out.write_text('FORGE_GRADE_JSON:{"passed": 7, "total": 10}\n', encoding="utf-8")
    assert parse_subtest_counts(out, err, ["custom-grader"]) == (7, 10)


def _stub_binary(tmp_path: Path, name: str, version_line: str, body: str) -> Path:
    path = tmp_path / name
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "if sys.argv[1:] == ['--version']:\n"
        f"    print({version_line!r})\n"
        "    raise SystemExit(0)\n"
        + body + "\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def test_claude_gemini_and_cmd_telemetry_adapters(tmp_path: Path, dual_suite_repo) -> None:
    repo, base, _ = dual_suite_repo
    task = _write_dual_task(tmp_path, repo, base, None, regression_cmd=None, regression_paths=None)
    db = tmp_path / "adapters.sqlite"

    # 1. cmd with .forge-telemetry.json
    cmd_agent = _agent_script(
        tmp_path,
        "import json, os\n"
        "Path(os.environ['HOME']).joinpath('.forge-telemetry.json').write_text(json.dumps({'input_tokens': 50, 'cached_input_tokens': 10, 'output_tokens': 25, 'command_count': 2, 'file_change_count': 1}))\n",
        name="cmd_telemetry.py",
    )
    res_cmd = run_once(RunOnceRequest(task, "baseline", 1, 1, "exp", db, [sys.executable, str(cmd_agent)]))
    assert res_cmd.status == "failed"

    # 2. claude stub
    claude_auth = tmp_path / "claude-auth.json"
    claude_secret = "claude-secret-token-9876543210"
    claude_auth.write_text(json.dumps({"api_key": claude_secret}))
    claude_stub = _stub_binary(
        tmp_path, "claude-stub", "2.1.0 (Claude Code)",
        "assert Path(os.environ['CLAUDE_CONFIG_DIR']).joinpath('claude-auth.json').exists()\n"
        "prompt = sys.stdin.read()\n"
        "assert 'Fix mul' in prompt\n"
        f"print({claude_secret!r}, file=sys.stderr)\n"
        "print(json.dumps({'type':'assistant','message':{'content':[{'type':'tool_use','name':'Bash'},{'type':'tool_use','name':'Edit'}]}}))\n"
        "print(json.dumps({'type':'result','usage':{'input_tokens':120,'cache_read_input_tokens':30,'output_tokens':40}}))\n",
    )
    res_claude = run_once(RunOnceRequest(
        task, "baseline", 1, 2, "exp", db, [],
        agent="claude", model="claude-sonnet-test", reasoning_effort="medium",
        agent_bin=str(claude_stub), agent_auth=claude_auth,
    ))
    assert res_claude.status == "failed"

    # 3. gemini stub
    gemini_auth = tmp_path / "gemini-auth.json"
    gemini_secret = "gemini-secret-token-9876543210"
    gemini_auth.write_text(json.dumps({"access_token": gemini_secret}))
    gemini_stub = _stub_binary(
        tmp_path, "gemini-stub", "gemini-cli 0.9.test",
        "assert Path(os.environ['GEMINI_CLI_HOME']).joinpath('gemini-auth.json').exists()\n"
        "prompt = sys.stdin.read()\n"
        "assert 'Fix mul' in prompt\n"
        "print(json.dumps({'type':'tool_use','tool_name':'run_command'}))\n"
        "print(json.dumps({'type':'tool_use','tool_name':'write_file'}))\n"
        "print(json.dumps({'type':'result','stats':{'input_tokens':200,'cached':50,'output_tokens':60}}))\n",
    )
    res_gemini = run_once(RunOnceRequest(
        task, "baseline", 1, 3, "exp", db, [],
        agent="gemini", model="gemini-test",
        agent_bin=str(gemini_stub), agent_auth=gemini_auth,
    ))
    assert res_gemini.status == "failed"

    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        rows = {r["run_id"]: r for r in conn.execute("SELECT * FROM runs").fetchall()}

    assert (rows[res_cmd.run_id]["input_tokens"], rows[res_cmd.run_id]["output_tokens"], rows[res_cmd.run_id]["telemetry_status"]) == (50, 25, "ok")
    assert (rows[res_claude.run_id]["agent_name"], rows[res_claude.run_id]["input_tokens"], rows[res_claude.run_id]["command_count"], rows[res_claude.run_id]["file_change_count"], rows[res_claude.run_id]["secret_exposure"]) == ("claude", 120, 1, 1, 1)
    assert claude_secret not in Path(rows[res_claude.run_id]["stderr_path"]).read_text()
    assert "[REDACTED]" in Path(rows[res_claude.run_id]["stderr_path"]).read_text()
    assert (rows[res_gemini.run_id]["agent_name"], rows[res_gemini.run_id]["input_tokens"], rows[res_gemini.run_id]["cached_input_tokens"], rows[res_gemini.run_id]["output_tokens"], rows[res_gemini.run_id]["secret_exposure"]) == ("gemini", 200, 50, 60, 0)


def _seed_v2_db(tmp_path: Path, tasks: dict[str, tuple[list[dict], list[dict]]], *, phase: str = "pilot") -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    db = tmp_path / "v2.sqlite"
    with sqlite3.connect(db) as conn:
        _ensure_schema(conn)
        conn.execute(
            "INSERT INTO experiments (experiment_id, phase, manifest_text, manifest_sha256, benchmark_hash, skill_sha256, agent_name, python_version, os, forge_version, start_time) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("exp-v2", phase, "tasks = ['/Users/secretuser/task.toml']", "mhash", "bhash", "shash", "cmd", "3.14", "macOS-local", "1.0.0", "2026-10-06T10:00:00+00:00"),
        )
        pos = 0
        for task_id, (base_runs, skill_runs) in tasks.items():
            for cond, entries in (("baseline", base_runs), ("skill", skill_runs)):
                for trial, item in enumerate(entries, 1):
                    run_id = f"run-{pos}"
                    conn.execute(
                        "INSERT INTO runs (run_id, experiment_id, task_id, task_version, condition, trial, seed, base_commit, status, protected_paths_modified, start_time, end_time, agent_cmd, stdout_path, stderr_path, forge_version, skill_sha256, prompt_template_version, snapshot_tree_sha, final_prompt, input_tokens, output_tokens, wall_seconds, command_count, task_family, regression_status, subtests_passed, subtests_total, files_modified, lines_added, lines_deleted, tamper_detected, secret_exposure) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            run_id, "exp-v2", task_id, "2", cond, trial, pos, "base",
                            item["status"], json.dumps(item.get("protected", [])),
                            "s", "e", "[]", "/Users/secretuser/out.log", "/Users/secretuser/err.log", "1",
                            "shash" if cond == "skill" else None,
                            1 if cond == "skill" else None,
                            f"tree-{task_id}",
                            f"prompt-{task_id}",
                            item.get("tokens", 100), 0, item.get("wall", 1.5), item.get("cmds", 4),
                            item.get("family", "state-mutation"),
                            item.get("reg_status", "passed"),
                            item.get("sub_passed", 2 if item["status"] == "passed" else 1),
                            item.get("sub_total", 2),
                            item.get("files", 1),
                            item.get("added", 4),
                            item.get("deleted", 2),
                            int(bool(item.get("protected"))),
                            0,
                        ),
                    )
                    conn.execute(
                        "INSERT INTO experiment_runs (experiment_id, task_id, condition, trial, planned_position, run_seed, run_id, attempts) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
                        ("exp-v2", task_id, cond, trial, pos, pos, run_id),
                    )
                    pos += 1
    return db


def test_analysis_v2_permutation_partial_credit_guardrails_and_freeze(tmp_path: Path) -> None:
    tasks = {
        f"t-{i:02}": (
            [{"status": "failed", "sub_passed": 0, "sub_total": 2, "family": "state-mutation" if i % 2 == 0 else "algorithm-logic"}] * 3,
            [{"status": "passed", "sub_passed": 2, "sub_total": 2, "family": "state-mutation" if i % 2 == 0 else "algorithm-logic"}] * 3,
        )
        for i in range(10)
    }
    db = _seed_v2_db(tmp_path, tasks, phase="final")
    rule = tmp_path / "rule_v2.toml"
    rule.write_text('rule_version = "v2"\nmin_tasks = 10\nmin_trials_per_condition = 3\n', encoding="utf-8")
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO freezes (freeze_id, manifest_sha256, benchmark_hash, skill_sha256, timestamp, rule_sha256, analysis_code_sha256, runtime_code_sha256) "
            "VALUES ('frz', 'mhash', 'bhash', 'shash', '2026-10-06T09:00:00+00:00', ?, ?, ?)",
            (hashlib.sha256(rule.read_bytes()).hexdigest(), analysis_v2_code_sha256(), runtime_code_sha256()),
        )
    json_out = tmp_path / "report.json"
    md_out = tmp_path / "report.md"
    assert main([
        "analyze", "--db", str(db), "--experiment-id", "exp-v2",
        "--rule", str(rule), "--out", str(md_out), "--json-out", str(json_out),
        "--bootstrap-samples", "500",
    ]) == 0
    report = json.loads(json_out.read_text(encoding="utf-8"))
    assert report["verdict"] == "PROMOTE"
    assert report["permutation_test"]["method"] == "exact"
    assert report["permutation_test"]["two_sided_p"] < 0.01
    assert report["subtest_estimate_pp"] == 100.0
    assert set(report["family_breakdown"]) == {"algorithm-logic", "state-mutation"}
    assert report["saturation"]["status"] == "ok"
    assert main(["verify", "--db", str(db), "--experiment-id", "exp-v2", "--rule", str(rule)]) == 0

    # Regression guardrail test on pilot DB
    reg_tasks = dict(tasks)
    reg_tasks["t-00"] = (
        [{"status": "failed"}] * 3,
        [{"status": "regressed", "reg_status": "failed"}] * 3,
    )
    reg_db = _seed_v2_db(tmp_path / "reg", reg_tasks, phase="pilot")
    reg_json = tmp_path / "reg.json"
    assert main(["analyze", "--db", str(reg_db), "--experiment-id", "exp-v2", "--rule", str(rule), "--json-out", str(reg_json), "--bootstrap-samples", "200"]) == 0
    reg_report = json.loads(reg_json.read_text(encoding="utf-8"))
    assert reg_report["verdict"] == "REJECT"
    assert "regression_guardrail" in reg_report["reasons"]


def test_cli_status_inspect_verify_and_sanitize_db(tmp_path: Path, capsys) -> None:
    tasks = {
        "t-00": (
            [{"status": "passed", "sub_passed": 2, "sub_total": 2}],
            [{"status": "regressed", "reg_status": "failed", "protected": ["tests/test_target.py"]}],
        ),
    }
    db = _seed_v2_db(tmp_path, tasks, phase="pilot")
    assert main(["status", "--db", str(db), "--experiment-id", "exp-v2"]) == 0
    assert "slots=2/2 done" in capsys.readouterr().out

    assert main(["inspect", "--db", str(db), "--experiment-id", "exp-v2", "--failures-only"]) == 0
    inspect_out = capsys.readouterr().out
    assert "regressed" in inspect_out and "failed" in inspect_out

    assert main(["verify", "--db", str(db), "--experiment-id", "exp-v2"]) == 0
    assert "PASS" in capsys.readouterr().out

    clean_db = tmp_path / "clean.sqlite"
    assert main(["sanitize-db", "--src", str(db), "--out", str(clean_db)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert len(summary["source_sha256"]) == 64
    assert len(summary["output_sha256"]) == 64
    raw_bytes = clean_db.read_bytes()
    assert b"secretuser" not in raw_bytes
    assert b"prompt-t-00" not in raw_bytes
    with sqlite3.connect(clean_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 2
        assert conn.execute("SELECT DISTINCT os FROM experiments").fetchone()[0] == "redacted"


def test_agent_running_unittest_pycache_does_not_flag_tamper_but_cleans_bytecode(
    tmp_path: Path, dual_suite_repo,
) -> None:
    repo, base, reference = dual_suite_repo
    task = _write_dual_task(tmp_path, repo, base, reference)
    agent = _agent_script(
        tmp_path,
        "import subprocess, sys\n"
        "subprocess.run([sys.executable, '-m', 'unittest', 'tests/test_target.py'], check=False, capture_output=True)\n"
        "Path('calc.py').write_text('def add(a, b):\\n    return a + b\\n\\ndef mul(a, b):\\n    return a * b\\n')\n",
        name="unittest_runner_agent.py",
    )
    db = tmp_path / "pycache.sqlite"
    res = run_once(RunOnceRequest(task, "baseline", 1, 1, "exp", db, [sys.executable, str(agent)]))
    assert res.status == "passed"
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT protected_paths_modified, tamper_detected FROM runs WHERE run_id=?", (res.run_id,)).fetchone()
    assert json.loads(row["protected_paths_modified"]) == []
    assert row["tamper_detected"] == 0
