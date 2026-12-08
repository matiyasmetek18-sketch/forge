from __future__ import annotations

import csv
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

import forge
from forge.analysis_v2 import analyze_experiment_v2, render_report_v2
from forge.cli import main as forge_main
from forge.db import RunRecord, insert_experiment, insert_run, insert_validation
from forge.doctor import run_doctor
from forge.experiment import load_manifest
from forge.exporter import export_runs
from forge.html_report import render_html_dashboard
from forge.integrity import (
    restore_protected_paths,
    uses_cargo_test,
    uses_go_test,
    uses_node_test,
)
from forge.metrics import parse_subtest_counts
from forge.runner import RunOnceRequest, run_once
from forge.scaffolding import lint_skill


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Forge Test",
        "GIT_AUTHOR_EMAIL": "test@forge.local",
        "GIT_COMMITTER_NAME": "Forge Test",
        "GIT_COMMITTER_EMAIL": "test@forge.local",
    }
    res = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env, check=True)
    return res.stdout.strip()


def test_py_typed_marker_exists() -> None:
    assert Path(forge.__file__).with_name("py.typed").is_file()


def test_multilang_subtest_parsers(tmp_path: Path) -> None:
    empty_err = tmp_path / "empty.err"
    empty_err.write_text("", encoding="utf-8")

    go_out = tmp_path / "go.out"
    go_out.write_text(
        "=== RUN   TestAlpha\n"
        "--- PASS: TestAlpha (0.00s)\n"
        "=== RUN   TestBeta\n"
        "--- FAIL: TestBeta (0.01s)\n"
        "=== RUN   TestSkipped\n"
        "--- SKIP: TestSkipped (0.00s)\n"
        "FAIL\n",
        encoding="utf-8",
    )
    assert parse_subtest_counts(go_out, empty_err, ["go", "test", "-v", "./..."]) == (1, 2)

    cargo_out = tmp_path / "cargo.out"
    cargo_out.write_text(
        "running 3 tests\n"
        "test tests::one ... ok\n"
        "test tests::two ... FAILED\n"
        "test tests::three ... ignored\n"
        "test result: FAILED. 1 passed; 1 failed; 1 ignored; 0 measured; 0 filtered out\n",
        encoding="utf-8",
    )
    assert parse_subtest_counts(cargo_out, empty_err, ["cargo", "test"]) == (1, 2)

    node_tap = tmp_path / "node.out"
    node_tap.write_text("TAP version 13\nok 1 - parses\nnot ok 2 - empty\n1..2\n# pass 1\n# fail 1\n", encoding="utf-8")
    assert parse_subtest_counts(node_tap, empty_err, ["node", "--test"]) == (1, 2)

    jest_out = tmp_path / "jest.out"
    jest_out.write_text("Tests:       1 failed, 3 passed, 4 total\n", encoding="utf-8")
    assert parse_subtest_counts(jest_out, empty_err, ["npx", "jest"]) == (3, 4)


def test_multilang_grader_protection_flags_and_restore(tmp_path: Path) -> None:
    assert uses_go_test(["go", "test", "./..."])
    assert uses_cargo_test(["cargo", "test", "--all-targets"])
    assert uses_node_test(["node", "--test", "test/app.test.mjs"])
    assert uses_node_test(["npx", "vitest", "run"])

    repo = tmp_path / "poly_repo"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "src" / "lib.go").write_text("package main\n", encoding="utf-8")
    (repo / "src" / "app_test.go").write_text("package main\n// original go test\n", encoding="utf-8")
    (repo / "tests" / "unit.rs").write_text("// original rust test\n", encoding="utf-8")
    (repo / "src" / "app.test.js").write_text("// original js test\n", encoding="utf-8")

    subprocess.run(["git", "init", str(repo)], capture_output=True, check=True)
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    snap = _git(repo, "rev-parse", "HEAD")

    # Simulate an agent tampering with multi-language test files
    (repo / "src" / "app_test.go").write_text("tampered\n", encoding="utf-8")
    (repo / "tests" / "unit.rs").write_text("tampered\n", encoding="utf-8")
    (repo / "src" / "app.test.js").write_text("tampered\n", encoding="utf-8")
    (repo / "tests" / "new_extra.test.ts").write_text("tampered\n", encoding="utf-8")

    tampered = restore_protected_paths(
        repo,
        snap,
        ["src/app_test.go", "tests/unit.rs", "src/app.test.js", "tests/new_extra.test.ts"],
        [],
        go_style=True,
        cargo_style=True,
        node_style=True,
    )
    assert tampered
    assert "original go test" in (repo / "src" / "app_test.go").read_text(encoding="utf-8")
    assert "original rust test" in (repo / "tests" / "unit.rs").read_text(encoding="utf-8")
    assert "original js test" in (repo / "src" / "app.test.js").read_text(encoding="utf-8")
    assert not (repo / "tests" / "new_extra.test.ts").exists()


def test_max_wall_seconds_validation_and_stop(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "pkg" / "mod.py").write_text("def val():\n    return 0\n", encoding="utf-8")
    (repo / "tests" / "test_mod.py").write_text(
        "import unittest\nfrom pkg.mod import val\n\nclass T(unittest.TestCase):\n    def test_v(self):\n        self.assertEqual(val(), 1)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", str(repo)], capture_output=True, check=True)
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "pkg" / "mod.py").write_text("def val():\n    return 1\n", encoding="utf-8")
    _git(repo, "add", "pkg/mod.py")
    _git(repo, "commit", "-m", "ref")
    ref = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", base)

    task_toml = tmp_path / "task.toml"
    task_toml.write_text(
        f'task_id = "wall_task"\nversion = "1"\nrepo_path = "{repo}"\n'
        f'base_commit = "{base}"\nreference_commit = "{ref}"\n'
        'agent_prompt = "Fix val()"\n'
        'grader_cmd = ["python3", "-m", "unittest", "tests/test_mod.py"]\n'
        'grader_paths = ["tests/test_mod.py"]\nagent_timeout_s = 5\ngrader_timeout_s = 5\n',
        encoding="utf-8",
    )
    skill_md = tmp_path / "skill.md"
    skill_md.write_text("# Skill\nCheck return values.\n", encoding="utf-8")
    db_path = tmp_path / "exp.sqlite"
    assert forge_main(["validate-task", str(task_toml), "--db", str(db_path), "--repeats", "1"]) == 0

    bad_manifest = tmp_path / "bad.toml"
    bad_manifest.write_text(
        f'experiment_id = "bad"\nphase = "pilot"\ndb = "{db_path}"\ntasks = ["{task_toml}"]\n'
        f'conditions = ["baseline", "skill"]\nskill = "{skill_md}"\ntrials_per_condition = 2\n'
        f'seed = 1\nagent = "cmd"\nargv = ["{sys.executable}", "-c", "pass"]\n'
        "max_total_runs = 10\nmax_total_tokens = 1000\nmax_wall_seconds = true\n",
        encoding="utf-8",
    )
    with pytest.raises(Exception):
        load_manifest(bad_manifest)

    agent_script = tmp_path / "slow_agent.py"
    agent_script.write_text("import time\ntime.sleep(0.15)\n", encoding="utf-8")
    manifest = tmp_path / "exp.toml"
    manifest.write_text(
        f'experiment_id = "wall_budget"\nphase = "pilot"\ndb = "{db_path}"\ntasks = ["{task_toml}"]\n'
        f'conditions = ["baseline", "skill"]\nskill = "{skill_md}"\ntrials_per_condition = 4\n'
        f'seed = 1\nagent = "cmd"\nargv = ["{sys.executable}", "{agent_script}"]\n'
        "max_total_runs = 20\nmax_total_tokens = 100000\nmax_wall_seconds = 0.05\n",
        encoding="utf-8",
    )
    assert forge_main(["run-experiment", str(manifest), "--workers", "1"]) == 0
    with sqlite3.connect(db_path) as conn:
        count = conn.execute("SELECT COUNT(*) FROM runs WHERE experiment_id = 'wall_budget'").fetchone()[0]
    assert 1 <= count < 8


def test_analysis_v2_wilcoxon_wtl_and_cache_telemetry(tmp_path: Path) -> None:
    db_path = tmp_path / "stats.sqlite"
    insert_experiment(
        db_path,
        {
            "experiment_id": "exp-stats",
            "phase": "pilot",
            "manifest_text": "experiment_id = 'exp-stats'",
            "manifest_sha256": "m1",
            "benchmark_hash": "b1",
            "skill_sha256": "s1",
            "agent_name": "cmd",
            "python_version": "3.11",
            "os": "darwin",
            "forge_version": forge.__version__,
            "start_time": "2026-01-01T00:00:00Z",
        },
    )
    for idx in range(5):
        tid = f"t{idx}"
        insert_validation(
            db_path,
            {
                "validation_id": f"v-{idx}",
                "task_id": tid,
                "task_version": "1",
                "task_hash": f"h-{idx}",
                "base_commit": "abc",
                "reference_commit": "def",
                "base_tree_sha": "bt",
                "reference_tree_sha": "rt",
                "grader_cmd": '["pytest"]',
                "repeats": 1,
                "base_fails": 1,
                "reference_passes": 1,
                "protected_diff_empty": 1,
                "deterministic": 1,
                "reference_hidden": 1,
                "overall_ok": 1,
                "details": "{}",
                "timestamp": "2026-01-01T00:00:00Z",
                "forge_version": forge.__version__,
            },
        )
        # 4 tasks skill wins (1 vs 0), 1 task ties (1 vs 1)
        b_pass = 1 if idx == 4 else 0
        s_pass = 1
        for rep in (1, 2):
            b_run_id = f"r-b-{idx}-{rep}"
            s_run_id = f"r-s-{idx}-{rep}"
            insert_run(
                db_path,
                RunRecord(
                    run_id=b_run_id,
                    experiment_id="exp-stats",
                    task_id=tid,
                    task_version="1",
                    condition="baseline",
                    trial=rep,
                    seed=rep,
                    base_commit="abc",
                    status="passed" if b_pass else "failed",
                    agent_exit_code=0,
                    grader_exit_code=0 if b_pass else 1,
                    protected_paths_modified="[]",
                    start_time="2026-01-01T00:00:00Z",
                    end_time="2026-01-01T00:00:02Z",
                    agent_cmd='["/Users/alice/secret/agent.py"]',
                    stdout_path="",
                    stderr_path="",
                    forge_version=forge.__version__,
                    agent_name="cmd",
                    model="m",
                    input_tokens=1000,
                    cached_input_tokens=200,
                    output_tokens=300,
                    wall_seconds=2.0,
                    telemetry_status="ok",
                    secret_exposure=0,
                    task_family="error-edge",
                    regression_status="passed",
                    regression_exit_code=0,
                    subtests_passed=2 if b_pass else 0,
                    subtests_total=2,
                    files_modified=1,
                    lines_added=1,
                    lines_deleted=0,
                    tamper_detected=0,
                ),
            )
            insert_run(
                db_path,
                RunRecord(
                    run_id=s_run_id,
                    experiment_id="exp-stats",
                    task_id=tid,
                    task_version="1",
                    condition="skill",
                    trial=rep,
                    seed=rep + 10,
                    base_commit="abc",
                    status="passed" if s_pass else "failed",
                    agent_exit_code=0,
                    grader_exit_code=0,
                    protected_paths_modified="[]",
                    start_time="2026-01-01T00:00:00Z",
                    end_time="2026-01-01T00:00:01Z",
                    agent_cmd='["/Users/alice/secret/agent.py"]',
                    stdout_path="",
                    stderr_path="",
                    forge_version=forge.__version__,
                    skill_id="sk",
                    skill_sha256="s1",
                    agent_name="cmd",
                    model="m",
                    input_tokens=1000,
                    cached_input_tokens=600,
                    output_tokens=150,
                    wall_seconds=1.5,
                    telemetry_status="ok",
                    secret_exposure=0,
                    task_family="error-edge",
                    regression_status="passed",
                    regression_exit_code=0,
                    subtests_passed=2,
                    subtests_total=2,
                    files_modified=1,
                    lines_added=1,
                    lines_deleted=0,
                    tamper_detected=0,
                ),
            )
            with sqlite3.connect(db_path) as conn:
                pos_b = idx * 4 + (rep - 1) * 2
                pos_s = pos_b + 1
                conn.execute(
                    "INSERT INTO experiment_runs (experiment_id, task_id, condition, trial, planned_position, run_seed, run_id, attempts) VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
                    ("exp-stats", tid, "baseline", rep, pos_b, rep, b_run_id),
                )
                conn.execute(
                    "INSERT INTO experiment_runs (experiment_id, task_id, condition, trial, planned_position, run_seed, run_id, attempts) VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
                    ("exp-stats", tid, "skill", rep, pos_s, rep + 10, s_run_id),
                )

    report = analyze_experiment_v2(db_path, "exp-stats", None, bootstrap_samples=400, analysis_seed=7)
    assert report["win_tie_loss"] == {"skill_wins": 4, "ties": 1, "baseline_wins": 0}
    assert report["wilcoxon_test"]["n_nonzero"] == 4
    assert report["wilcoxon_test"]["two_sided_p"] == pytest.approx(0.125)
    assert report["telemetry"]["baseline"]["cache_hit_rate_pct"] == pytest.approx(20.0)
    assert report["telemetry"]["skill"]["cache_hit_rate_pct"] == pytest.approx(60.0)
    assert report["telemetry"]["baseline"]["median_output_tokens"] == pytest.approx(300.0)
    assert report["telemetry"]["skill"]["median_output_tokens"] == pytest.approx(150.0)
    assert report["stability"]["baseline_pass_pow_k_pct"] == pytest.approx(20.0)
    assert report["stability"]["skill_pass_pow_k_pct"] == pytest.approx(100.0)
    assert report["stability"]["baseline_flaky_tasks"] == 0
    assert report["effect_distribution"]["median_delta_pp"] == pytest.approx(100.0)
    assert report["effect_distribution"]["iqr_pp"] == pytest.approx(0.0)
    assert report["efficiency"]["baseline_tokens_per_pass"] == pytest.approx(6500.0)
    assert report["efficiency"]["skill_tokens_per_pass"] == pytest.approx(1150.0)

    text_report = render_report_v2(report)
    assert "wilcoxon p=" in text_report
    assert "W/T/L=4/1/0" in text_report
    assert "Consistency (pass^k):" in text_report

    html = render_html_dashboard(db_path, "exp-stats", bootstrap_samples=200)
    assert "wilcoxon" in html.lower()
    assert "W/T/L" in html
    assert "pass^k" in html.lower()

    from forge.compare import compare_arms, render_comparison

    cmp_rep = compare_arms(db_path, "exp-stats", "baseline", db_path, "exp-stats", "skill", bootstrap_samples=200, seed=7)
    assert cmp_rep["win_tie_loss"] == {"b_wins": 4, "ties": 1, "a_wins": 0}
    assert cmp_rep["improved_tasks"] == ["t0", "t1", "t2", "t3"]
    assert cmp_rep["regressed_tasks"] == []
    assert cmp_rep["wilcoxon_test"]["two_sided_p"] == pytest.approx(0.125)
    assert "B/T/A=4/1/0" in render_comparison(cmp_rep)

    csv_sanitized = tmp_path / "sanitized.csv"
    export_runs(db_path, "exp-stats", "csv", csv_sanitized, sanitize=True)
    csv_text = csv_sanitized.read_text(encoding="utf-8")
    assert "/Users/alice" not in csv_text
    assert "<PATH>" in csv_text


def test_doctor_export_and_lint_skill(tmp_path: Path) -> None:
    ok, doc_text = run_doctor()
    assert ok
    assert "[OK  ] python:" in doc_text
    assert "[OK  ] git:" in doc_text

    missing_db = tmp_path / "does_not_exist.sqlite"
    ok_bad, bad_text = run_doctor(db_path=missing_db)
    assert not ok_bad
    assert "[FAIL] database:" in bad_text

    # Read-only export against frozen v8 reference database
    final_db = Path(__file__).resolve().parents[1] / "benchmarks" / "final" / "generated" / "final.sqlite"
    if final_db.is_file():
        before_sha = hashlib.sha256(final_db.read_bytes()).hexdigest()
        with sqlite3.connect(f"file:{final_db}?mode=ro", uri=True) as conn:
            exp_id = conn.execute("SELECT experiment_id FROM experiments LIMIT 1").fetchone()[0]
        csv_out = tmp_path / "final.csv"
        jsonl_out = tmp_path / "final.jsonl"
        res_csv = export_runs(final_db, exp_id, "csv", csv_out, sanitize=True)
        res_jsonl = export_runs(final_db, exp_id, "jsonl", jsonl_out, sanitize=True)
        assert res_csv["rows"] > 0
        assert res_jsonl["rows"] == res_csv["rows"]
        with csv_out.open(encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        assert len(rows) == res_csv["rows"]
        assert "subtest_pass_rate" in rows[0]
        first_json = json.loads(jsonl_out.read_text(encoding="utf-8").splitlines()[0])
        assert first_json["experiment_id"] == exp_id
        after_sha = hashlib.sha256(final_db.read_bytes()).hexdigest()
        assert before_sha == after_sha

    good_skill = tmp_path / "good_skill.md"
    good_skill.write_text(
        "---\nname: good-skill\ndescription: Clean procedural skill.\n---\n\n# Steps\n1. Inspect failing tests.\n",
        encoding="utf-8",
    )
    ok_sk, errs, warns = lint_skill(good_skill)
    assert ok_sk and not errs and not warns

    bad_skill = tmp_path / "bad_skill.md"
    bad_skill.write_text("---\nname: unclosed\n", encoding="utf-8")
    ok_bad_sk, errs_bad, _ = lint_skill(bad_skill)
    assert not ok_bad_sk
    assert any("unclosed" in e for e in errs_bad)

    assert forge_main(["lint-skill", str(good_skill)]) == 0
    assert forge_main(["lint-skill", str(bad_skill)]) == 1


def test_quickstart_demo_end_to_end(tmp_path: Path) -> None:
    qs_dir = Path(__file__).resolve().parents[1] / "examples" / "quickstart"
    sys.path.insert(0, str(qs_dir))
    try:
        from run_quickstart import run_demo
    finally:
        sys.path.pop(0)

    out_dir = tmp_path / "qs"
    artifacts = run_demo(out_dir)
    assert artifacts["db"].is_file()
    assert artifacts["csv"].is_file()
    assert artifacts["html"].is_file()

    with artifacts["csv"].open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 8
    baseline_passes = sum(int(r["passed"]) for r in rows if r["condition"] == "baseline")
    skill_passes = sum(int(r["passed"]) for r in rows if r["condition"] == "skill")
    assert skill_passes > baseline_passes

    html_text = artifacts["html"].read_text(encoding="utf-8")
    assert "quickstart-v2" in html_text
    assert "W/T/L" in html_text
