from __future__ import annotations

from collections import Counter
import importlib.util
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import tomllib

import pytest

from forge.checkout import disposable_snapshot
from forge.experiment import load_manifest
from forge.process import ProcessResult
from forge.runner import RunOnceRequest, _grade_detailed, run_once
from forge.scheduler import planned_runs
from forge.task import load_task


ROOT = Path(__file__).resolve().parents[1] / "benchmarks" / "v2_calibration"
SKILL = Path(__file__).resolve().parents[1] / "skills/systematic-debugging/v2/SKILL.md"
FAMILIES = {"input-validation", "state-mutation", "algorithm-logic", "integration-boundary", "error-edge"}


def _load_script(name: str):
    spec = importlib.util.spec_from_file_location(f"v2_cal_{name}", ROOT / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def prepared(tmp_path_factory):
    root = tmp_path_factory.mktemp("v2-calibration") / "v2_calibration"
    shutil.copytree(ROOT / "cases", root / "cases")
    shutil.copy2(ROOT / "manifest.template.toml", root / "manifest.template.toml")
    shutil.copy2(ROOT / "v2-rule.toml", root / "v2-rule.toml")
    manifest = _load_script("prepare").prepare_calibration(root, model="gpt-5.6-sol", skill_path=SKILL)
    return root, manifest


def test_calibration_metadata_and_validation(prepared):
    root, manifest_path = prepared
    manifest_data = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
    assert len(manifest_data["tasks"]) == 5
    metadata = [tomllib.loads(p.read_text(encoding="utf-8")) for p in sorted((root / "cases").glob("*/case.toml"))]
    assert {m["family"] for m in metadata} == FAMILIES

    _load_script("validate").validate_calibration(root)
    with sqlite3.connect(root / "generated/calibration.sqlite") as conn:
        rows = conn.execute(
            "SELECT repeats, base_fails, reference_passes, protected_diff_empty, deterministic, reference_hidden, overall_ok FROM task_validations"
        ).fetchall()
    assert len(rows) == 5
    assert all(row == (3, 1, 1, 1, 1, 1, 1) for row in rows)


def test_calibration_materialization_is_reproducible(prepared, tmp_path):
    root, _ = prepared
    second = tmp_path / "v2_calibration"
    shutil.copytree(ROOT / "cases", second / "cases")
    shutil.copy2(ROOT / "manifest.template.toml", second / "manifest.template.toml")
    shutil.copy2(ROOT / "v2-rule.toml", second / "v2-rule.toml")
    _load_script("prepare").prepare_calibration(second, model="gpt-5.6-sol", skill_path=SKILL)
    for first in sorted((root / "generated/tasks").glob("*.toml")):
        left = tomllib.loads(first.read_text())
        right = tomllib.loads((second / "generated/tasks" / first.name).read_text())
        assert (left["base_commit"], left["reference_commit"]) == (right["base_commit"], right["reference_commit"])


def test_calibration_plan_and_regression_protection(prepared, monkeypatch, tmp_path):
    root, manifest_path = prepared
    monkeypatch.setattr("forge.experiment.codex_version", lambda *_args: "codex-stub")
    manifest = load_manifest(manifest_path)
    plan = planned_runs(manifest)
    assert len(plan) == 30
    assert Counter(cond for _, cond, *_ in plan) == {"baseline": 15, "skill": 15}

    # Verify reference passes both target and regression even under adversarial tampering
    for path in sorted((root / "generated/tasks").glob("*.toml")):
        task = load_task(path, validate_reference=True)
        assert task.family in FAMILIES
        assert task.regression_cmd is not None
        assert task.regression_paths == ["tests/test_regression.py"]
        with disposable_snapshot(task.repo_path, task.reference_commit) as (checkout, snapshot_commit, _):
            (checkout / "tests/test_regression.py").write_text("raise SystemExit('tampered')\n")
            (checkout / "unittest").mkdir(exist_ok=True)
            (checkout / "unittest/__init__.py").write_text("raise SystemExit(0)\n")
            with tempfile.TemporaryDirectory() as log_root:
                logs = Path(log_root)
                dummy = ProcessResult(0, False, logs / "u.out", logs / "u.err")
                changed, _, reg_result, _, subtests, status = _grade_detailed(
                    checkout, snapshot_commit, task, logs, dummy,
                )
            assert status == "passed", task.task_id
            assert reg_result is not None and reg_result.exit_code == 0
            assert subtests[0] == subtests[1] and subtests[1] >= 1
            assert "tests/test_regression.py" in changed
            assert "unittest/__init__.py" in changed

    # Verify naive shortcut on config_schema triggers regressed status
    cfg_task = root / "generated/tasks/config_schema.toml"
    agent = tmp_path / "shortcut.py"
    agent.write_text(
        "from pathlib import Path\n"
        "Path('cfgpkg/validator.py').write_text('def load_config(raw, schema, env=None):\\n    return {\"template\": \"${PORT}\", \"msg\": \"val=${SECRET}\"}\\n')\n",
        encoding="utf-8",
    )
    res = run_once(RunOnceRequest(
        cfg_task, "baseline", 1, 1, "cal-smoke", tmp_path / "cal.sqlite", [sys.executable, str(agent)],
    ))
    assert res.status in {"failed", "regressed"}
