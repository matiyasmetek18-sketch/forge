from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from forge.cli import main
from forge.experiment import load_manifest


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.fixture
def sample_tasks(tmp_path: Path):
    created = []
    for idx in range(3):
        repo = tmp_path / f"repo-{idx}"
        repo.mkdir()
        _git(repo, "init", "-q")
        _git(repo, "config", "user.name", "Forge Test")
        _git(repo, "config", "user.email", "forge@example.test")
        (repo / "mod.py").write_text("def val():\n    return 0\n", encoding="utf-8")
        (repo / "tests").mkdir()
        (repo / "tests/test_target.py").write_text(
            "import unittest\nfrom mod import val\n"
            "class T(unittest.TestCase):\n"
            "    def test_one(self): self.assertEqual(val(), 1)\n"
            "    def test_two(self): self.assertTrue(val() > 0)\n",
            encoding="utf-8",
        )
        (repo / "tests/test_regression.py").write_text(
            "import unittest\nfrom mod import val\n"
            "class R(unittest.TestCase):\n"
            "    def test_int(self): self.assertIsInstance(val(), int)\n",
            encoding="utf-8",
        )
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", "base")
        base = _git(repo, "rev-parse", "HEAD")

        (repo / "mod.py").write_text("def _secret_helper():\n    return 1\n\ndef val():\n    return _secret_helper()\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", "ref")
        ref = _git(repo, "rev-parse", "HEAD")

        tfile = tmp_path / f"task-{idx}.toml"
        tfile.write_text(
            "".join(
                f"{k} = {json.dumps(v)}\n"
                for k, v in {
                    "task_id": f"t_{idx}",
                    "version": "2",
                    "family": "algorithm-logic",
                    "repo_path": str(repo),
                    "base_commit": base,
                    "reference_commit": ref,
                    "agent_prompt": f"Repair val in task {idx}.",
                    "grader_cmd": [sys.executable, "-m", "unittest", "tests/test_target.py", "-v"],
                    "grader_paths": ["tests/test_target.py"],
                    "regression_cmd": [sys.executable, "-m", "unittest", "tests/test_regression.py", "-v"],
                    "regression_paths": ["tests/test_regression.py"],
                    "agent_timeout_s": 5.0,
                    "grader_timeout_s": 5.0,
                    "regression_timeout_s": 5.0,
                }.items()
            ),
            encoding="utf-8",
        )
        created.append((tfile, repo, base, ref))
    return created


def test_multi_arm_parallel_execution_compare_and_html_dashboard(
    tmp_path: Path, sample_tasks, capsys,
) -> None:
    db = tmp_path / "multi.sqlite"
    task_paths = []
    for tfile, *_ in sample_tasks:
        assert main(["validate-task", str(tfile), "--db", str(db), "--repeats", "1"]) == 0
        task_paths.append(str(tfile))

    s1 = tmp_path / "v1.md"
    s1.write_text("SKILL_V1_MARKER\n", encoding="utf-8")
    s2 = tmp_path / "v2.md"
    s2.write_text("SKILL_V2_MARKER\n", encoding="utf-8")

    # Agent writes no patch on baseline, partial/failing patch on v1, passing patch on v2
    agent = tmp_path / "multi_agent.py"
    agent.write_text(
        "import os\nfrom pathlib import Path\n"
        "prompt = os.environ['FORGE_AGENT_PROMPT']\n"
        "if 'SKILL_V2_MARKER' in prompt:\n"
        "    Path('mod.py').write_text('def val():\\n    return 1\\n')\n"
        "elif 'SKILL_V1_MARKER' in prompt:\n"
        "    Path('mod.py').write_text('def val():\\n    return 2\\n')\n",
        encoding="utf-8",
    )

    manifest = tmp_path / "manifest.toml"
    manifest.write_text(
        "".join(
            f"{k} = {json.dumps(v)}\n"
            for k, v in {
                "experiment_id": "multi-arm-1",
                "phase": "pilot",
                "db": str(db),
                "tasks": task_paths,
                "conditions": ["baseline", "v1", "v2"],
                "trials_per_condition": 2,
                "seed": 42,
                "agent": "cmd",
                "argv": [sys.executable, str(agent)],
                "max_total_runs": 20,
                "max_total_tokens": 100000,
            }.items()
        )
        + f'\n[skills]\nv1 = {json.dumps(str(s1))}\nv2 = {json.dumps(str(s2))}\n',
        encoding="utf-8",
    )

    # First run with --limit 6 and --workers 3, then finish remaining 12 slots with --workers 4
    assert main(["run-experiment", str(manifest), "--limit", "6", "--workers", "3"]) == 0
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 6
    assert main(["run-experiment", str(manifest), "--workers", "4"]) == 0
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 18

    # Analyze v2 vs baseline and compare v2 vs v1
    json_out = tmp_path / "v2_vs_base.json"
    assert main([
        "analyze", "--db", str(db), "--experiment-id", "multi-arm-1",
        "--baseline-condition", "baseline", "--treatment-condition", "v2",
        "--bootstrap-samples", "200", "--json-out", str(json_out),
    ]) == 0
    rep = json.loads(json_out.read_text(encoding="utf-8"))
    assert rep["estimate_pp"] == 100.0
    assert rep["subtest_estimate_pp"] == 100.0
    assert rep["health"]["ok"] is True
    assert rep["health"]["skill"]["planned_runs"] == 6

    cmp_json = tmp_path / "compare.json"
    cmp_md = tmp_path / "compare.md"
    assert main([
        "compare", "--db-a", str(db), "--exp-a", "multi-arm-1", "--cond-a", "v1",
        "--cond-b", "v2", "--bootstrap-samples", "200", "--out", str(cmp_md), "--json-out", str(cmp_json),
    ]) == 0
    cmp_data = json.loads(cmp_json.read_text(encoding="utf-8"))
    assert cmp_data["estimate_pp"] == 100.0
    assert cmp_data["subtest_estimate_pp"] == 50.0  # v1 passed 1/2 subtests, v2 passed 2/2
    assert "| Task | Arm A | Arm B |" in cmp_md.read_text(encoding="utf-8")

    # Failure taxonomy & trajectories summary
    traj_json = tmp_path / "traj.json"
    assert main(["trajectories", "--db", str(db), "--experiment-id", "multi-arm-1", "--json-out", str(traj_json)]) == 0
    traj = json.loads(traj_json.read_text(encoding="utf-8"))
    assert traj["conditions"]["baseline"]["failure_categories"] == {"no_patch_produced": 6}
    assert traj["conditions"]["v1"]["failure_categories"] == {"partial_subtest_fix": 6}
    assert traj["conditions"]["v2"]["failure_categories"] == {}

    # Power simulation calibrated from pilot DB
    power_json = tmp_path / "power.json"
    assert main([
        "power", "--tasks", "10", "--trials", "4", "--effect-pp", "30",
        "--db", str(db), "--experiment-id", "multi-arm-1",
        "--simulations", "50", "--bootstrap-samples", "80", "--json-out", str(power_json),
    ]) == 0
    pdata = json.loads(power_json.read_text(encoding="utf-8"))
    assert pdata["power_promote_pct"] > 50.0

    # HTML dashboard on multi-arm DB (explicit treatment arm)
    html_out = tmp_path / "dashboard.html"
    assert main([
        "report-html", "--db", str(db), "--experiment-id", "multi-arm-1",
        "--treatment-condition", "v2", "--out", str(html_out), "--bootstrap-samples", "100",
    ]) == 0
    html_text = html_out.read_text(encoding="utf-8")
    assert "Forge Navigator" in html_text and "forest-wrap" in html_text and "no_patch_produced" in html_text


def test_codex_trajectory_behavioral_metrics_recorded(tmp_path: Path, sample_tasks) -> None:
    tfile, *_ = sample_tasks[0]
    db = tmp_path / "traj_codex.sqlite"
    auth = tmp_path / "auth.json"
    auth.write_text('{"token":"sentinel-auth-value-1234567890"}', encoding="utf-8")
    stub = tmp_path / "codex-stub"
    stub.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "if sys.argv[1:] == ['--version']:\n"
        "    print('codex-cli 0.test'); raise SystemExit(0)\n"
        "sys.stdin.read()\n"
        "print(json.dumps({'type':'item.completed','item':{'type':'command_execution'}}))\n"
        "print(json.dumps({'type':'item.completed','item':{'type':'command_execution'}}))\n"
        "print(json.dumps({'type':'item.completed','item':{'type':'file_change'}}))\n"
        "print(json.dumps({'type':'item.completed','item':{'type':'command_execution'}}))\n"
        "print(json.dumps({'type':'turn.completed','usage':{'input_tokens':10,'cached_input_tokens':0,'output_tokens':5}}))\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    assert main(["validate-task", str(tfile), "--db", str(db), "--repeats", "1"]) == 0
    manifest = tmp_path / "codex_manifest.toml"
    manifest.write_text(
        "".join(
            f"{k} = {json.dumps(v)}\n"
            for k, v in {
                "experiment_id": "codex-traj",
                "phase": "pilot",
                "db": str(db),
                "tasks": [str(tfile)],
                "conditions": ["baseline"],
                "trials_per_condition": 1,
                "seed": 11,
                "agent": "codex",
                "model": "gpt-test",
                "reasoning_effort": "low",
                "codex_bin": str(stub),
                "codex_auth": str(auth),
                "max_total_runs": 2,
                "max_total_tokens": 1000,
            }.items()
        ),
        encoding="utf-8",
    )
    assert main(["run-experiment", str(manifest)]) == 0
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        trow = conn.execute("SELECT * FROM run_trajectories").fetchone()
    assert trow["turns_count"] == 1
    assert trow["commands_before_first_edit"] == 2
    assert trow["verify_after_last_edit"] == 1
    assert trow["parsed_ok"] == 1
    assert trow["failure_category"] == "no_patch_produced"


def test_task_scaffolding_and_linter(tmp_path: Path, sample_tasks, capsys) -> None:
    case_dir = tmp_path / "new_case"
    assert main(["new-task", str(case_dir), "--task-id", "my_pkg", "--family", "state-mutation"]) == 0
    assert (case_dir / "case.toml").exists()
    assert (case_dir / "base/my_pkg/core.py").exists()
    assert (case_dir / "reference/my_pkg/core.py").exists()
    assert (case_dir / "tests/test_target.py").exists()
    assert (case_dir / "tests/test_regression.py").exists()

    # Clean task passes linter (with warning about reference-only _secret_helper if mentioned)
    tfile, repo, base, ref = sample_tasks[0]
    assert main(["lint-tasks", str(tfile)]) == 0
    assert "[OK]" in capsys.readouterr().out

    # Leaking reference hash + unprotected test file fails linter
    bad_task = tmp_path / "bad_task.toml"
    bad_task.write_text(
        "".join(
            f"{k} = {json.dumps(v)}\n"
            for k, v in {
                "task_id": "bad_lint",
                "version": "2",
                "repo_path": str(repo),
                "base_commit": base,
                "reference_commit": ref,
                "agent_prompt": f"See {ref} and _secret_helper.",
                "grader_cmd": [sys.executable, "-m", "unittest"],
                "grader_paths": ["tests/test_target.py"],  # omits tests/test_regression.py!
                "agent_timeout_s": 5.0,
                "grader_timeout_s": 5.0,
            }.items()
        ),
        encoding="utf-8",
    )
    assert main(["lint-tasks", str(bad_task)]) != 0
    lint_out = capsys.readouterr().out
    assert "unprotected test file" in lint_out
    assert "literal reference_commit hash" in lint_out
    assert "_secret_helper" in lint_out
