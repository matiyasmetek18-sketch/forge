"""Zero-API-key end-to-end Forge demonstration runner."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile

DEFAULT_DEMO_SKILL = """---
name: demo-contract-repair
description: Procedural debugging checklist for repairing broken edge-case contracts without altering protected tests.
---

# Contract Repair Procedure

FORGE_QUICKSTART_SKILL_ACTIVE

1. Reproduce the failing target test first using Python `unittest` before modifying any module.
2. Read the exact contract boundaries (`min/max` clamping, inclusive vs exclusive range limits, empty-input checks).
3. Fix only the source module under `pkg/`, never edit protected test files.
4. Re-run both the target test and the regression suite after the patch.
"""

DEFAULT_V2_RULE = """rule_version = "v2"
min_effect_pp = 5.0
max_token_increase_pct = 50.0
max_task_drop_pp = 40.0
max_crash_rate_pct = 5.0
max_regression_rate_pct = 5.0
max_tamper_rate_pct = 0.0
min_tasks = 2
min_trials_per_condition = 2
"""


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Forge Quickstart",
        "GIT_AUTHOR_EMAIL": "quickstart@forge.local",
        "GIT_COMMITTER_NAME": "Forge Quickstart",
        "GIT_COMMITTER_EMAIL": "quickstart@forge.local",
    }
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    return res.stdout.strip()


def _init_repo(repo: Path, base_code: str, ref_code: str, target_test: str, regression_test: str) -> tuple[str, str]:
    (repo / "pkg").mkdir(parents=True, exist_ok=True)
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "pkg" / "impl.py").write_text(base_code, encoding="utf-8")
    (repo / "tests" / "test_target.py").write_text(target_test, encoding="utf-8")
    (repo / "tests" / "test_regression.py").write_text(regression_test, encoding="utf-8")

    subprocess.run(["git", "init", str(repo)], capture_output=True, check=True)
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    base_commit = _git(repo, "rev-parse", "HEAD")

    (repo / "pkg" / "impl.py").write_text(ref_code, encoding="utf-8")
    _git(repo, "add", "pkg/impl.py")
    _git(repo, "commit", "-m", "reference")
    ref_commit = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", base_commit)
    return base_commit, ref_commit


def _write_fake_agent(agent_path: Path) -> None:
    agent_path.write_text(
        """from __future__ import annotations

import json
import os
from pathlib import Path


def main() -> int:
    prompt = os.environ.get("FORGE_AGENT_PROMPT", "")
    home_dir = Path(os.environ.get("HOME", str(Path.home())))
    telemetry_path = home_dir / ".forge-telemetry.json"
    has_skill = "FORGE_QUICKSTART_SKILL_ACTIVE" in prompt
    impl = Path("pkg/impl.py")
    src = impl.read_text(encoding="utf-8")

    if "clamp_discount" in src:
        if has_skill:
            impl.write_text(
                "def clamp_discount(amount: int, pct: int) -> int:\\n"
                "    bounded = max(0, min(100, pct))\\n"
                "    return max(0, amount - (amount * bounded) // 100)\\n",
                encoding="utf-8",
            )
        else:
            impl.write_text(
                "def clamp_discount(amount: int, pct: int) -> int:\\n"
                "    bounded = min(100, pct)\\n"
                "    return amount - (amount * bounded) // 100\\n",
                encoding="utf-8",
            )
    elif "parse_window" in src:
        if has_skill:
            impl.write_text(
                "def parse_window(spec: str) -> tuple[int, int]:\\n"
                "    if ':' not in spec:\\n"
                "        raise ValueError('expected start:end')\\n"
                "    left, right = spec.split(':', 1)\\n"
                "    start, end = int(left), int(right)\\n"
                "    if end < start:\\n"
                "        raise ValueError('inverted window')\\n"
                "    return start, end\\n",
                encoding="utf-8",
            )
        else:
            impl.write_text(
                "def parse_window(spec: str) -> tuple[int, int]:\\n"
                "    left, right = spec.split(':', 1)\\n"
                "    return int(left), int(right)\\n",
                encoding="utf-8",
            )

    payload = (
        {"input_tokens": 920, "cached_input_tokens": 460, "output_tokens": 180, "command_count": 2, "file_change_count": 1}
        if has_skill
        else {"input_tokens": 900, "cached_input_tokens": 180, "output_tokens": 220, "command_count": 3, "file_change_count": 1}
    )
    telemetry_path.write_text(json.dumps(payload), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
""",
        encoding="utf-8",
    )


def _resolve_quickstart_assets(work_dir: Path) -> tuple[Path, Path]:
    repo_examples = Path(__file__).resolve().parents[2] / "examples" / "quickstart"
    skill_src = repo_examples / "skills" / "demo_skill.md"
    rule_src = repo_examples / "v2-rule.toml"
    if skill_src.is_file() and rule_src.is_file():
        return skill_src, rule_src
    skill_file = work_dir / "demo_skill.md"
    skill_file.write_text(DEFAULT_DEMO_SKILL, encoding="utf-8")
    rule_file = work_dir / "v2-rule.toml"
    rule_file.write_text(DEFAULT_V2_RULE, encoding="utf-8")
    return skill_file, rule_file


def run_demo(work_dir: Path) -> dict[str, Path]:
    """Run an end-to-end 2-task, 2-arm Forge demo inside work_dir."""
    from forge.cli import main as forge_main

    work_dir.mkdir(parents=True, exist_ok=True)
    skill_file, rule_file = _resolve_quickstart_assets(work_dir)
    db_path = work_dir / "quickstart.sqlite"
    agent_path = work_dir / "fake_agent.py"
    _write_fake_agent(agent_path)

    repo1 = work_dir / "repo_discount"
    b1, r1 = _init_repo(
        repo1,
        base_code="def clamp_discount(amount: int, pct: int) -> int:\n    return amount - (amount * pct) // 100\n",
        ref_code=(
            "def clamp_discount(amount: int, pct: int) -> int:\n"
            "    bounded = max(0, min(100, pct))\n"
            "    return max(0, amount - (amount * bounded) // 100)\n"
        ),
        target_test=(
            "import unittest\nfrom pkg.impl import clamp_discount\n\n"
            "class DiscountTests(unittest.TestCase):\n"
            "    def test_negative_pct_clamped(self):\n"
            "        self.assertEqual(clamp_discount(100, -10), 100)\n"
            "    def test_excessive_pct_clamped(self):\n"
            "        self.assertEqual(clamp_discount(100, 150), 0)\n"
        ),
        regression_test=(
            "import unittest\nfrom pkg.impl import clamp_discount\n\n"
            "class RegressionTests(unittest.TestCase):\n"
            "    def test_normal_discount(self):\n"
            "        self.assertEqual(clamp_discount(100, 20), 80)\n"
        ),
    )

    repo2 = work_dir / "repo_window"
    b2, r2 = _init_repo(
        repo2,
        base_code="def parse_window(spec: str) -> tuple[int, int]:\n    left, right = spec.split(':')\n    return int(left), int(right)\n",
        ref_code=(
            "def parse_window(spec: str) -> tuple[int, int]:\n"
            "    if ':' not in spec:\n"
            "        raise ValueError('expected start:end')\n"
            "    left, right = spec.split(':', 1)\n"
            "    start, end = int(left), int(right)\n"
            "    if end < start:\n"
            "        raise ValueError('inverted window')\n"
            "    return start, end\n"
        ),
        target_test=(
            "import unittest\nfrom pkg.impl import parse_window\n\n"
            "class WindowTests(unittest.TestCase):\n"
            "    def test_missing_colon(self):\n"
            "        with self.assertRaises(ValueError):\n"
            "            parse_window('invalid')\n"
            "    def test_inverted_bounds(self):\n"
            "        with self.assertRaises(ValueError):\n"
            "            parse_window('10:2')\n"
        ),
        regression_test=(
            "import unittest\nfrom pkg.impl import parse_window\n\n"
            "class RegressionTests(unittest.TestCase):\n"
            "    def test_valid_window(self):\n"
            "        self.assertEqual(parse_window('2:10'), (2, 10))\n"
        ),
    )

    task1 = work_dir / "task_discount.toml"
    task1.write_text(
        f'task_id = "quickstart_discount"\n'
        'version = "1"\n'
        'family = "input-validation"\n'
        f'repo_path = "{repo1.as_posix()}"\n'
        f'base_commit = "{b1}"\n'
        f'reference_commit = "{r1}"\n'
        'agent_prompt = "Ensure pkg/impl.py clamps invalid discount percentages between 0 and 100."\n'
        'grader_cmd = ["python3", "-m", "unittest", "-v", "tests/test_target.py"]\n'
        'grader_paths = ["tests/test_target.py"]\n'
        'regression_cmd = ["python3", "-m", "unittest", "-v", "tests/test_regression.py"]\n'
        'regression_paths = ["tests/test_regression.py"]\n'
        "agent_timeout_s = 10\n"
        "grader_timeout_s = 10\n",
        encoding="utf-8",
    )

    task2 = work_dir / "task_window.toml"
    task2.write_text(
        f'task_id = "quickstart_window"\n'
        'version = "1"\n'
        'family = "error-edge"\n'
        f'repo_path = "{repo2.as_posix()}"\n'
        f'base_commit = "{b2}"\n'
        f'reference_commit = "{r2}"\n'
        'agent_prompt = "Validate window bounds and delimiter handling in pkg/impl.py."\n'
        'grader_cmd = ["python3", "-m", "unittest", "-v", "tests/test_target.py"]\n'
        'grader_paths = ["tests/test_target.py"]\n'
        'regression_cmd = ["python3", "-m", "unittest", "-v", "tests/test_regression.py"]\n'
        'regression_paths = ["tests/test_regression.py"]\n'
        "agent_timeout_s = 10\n"
        "grader_timeout_s = 10\n",
        encoding="utf-8",
    )

    manifest = work_dir / "experiment.toml"
    manifest.write_text(
        'experiment_id = "quickstart-v2"\n'
        'phase = "final"\n'
        f'db = "{db_path.as_posix()}"\n'
        f'tasks = ["{task1.as_posix()}", "{task2.as_posix()}"]\n'
        'conditions = ["baseline", "skill"]\n'
        f'skill = "{skill_file.as_posix()}"\n'
        'skill_id = "demo-contract-repair"\n'
        "trials_per_condition = 2\n"
        "seed = 2026\n"
        'agent = "cmd"\n'
        f'argv = ["{Path(sys.executable).as_posix()}", "{agent_path.as_posix()}"]\n'
        "max_total_runs = 20\n"
        "max_total_tokens = 100000\n"
        "max_wall_seconds = 120.0\n",
        encoding="utf-8",
    )

    csv_out = work_dir / "runs.csv"
    html_out = work_dir / "report.html"

    steps = [
        ["doctor"],
        ["lint-tasks", str(task1), str(task2)],
        ["lint-skill", str(skill_file), "--tasks", str(task1), str(task2)],
        ["validate-task", str(task1), "--db", str(db_path), "--repeats", "1"],
        ["validate-task", str(task2), "--db", str(db_path), "--repeats", "1"],
        ["freeze", str(manifest), "--db", str(db_path), "--rule", str(rule_file)],
        ["doctor", "--manifest", str(manifest), "--db", str(db_path)],
        ["run-experiment", str(manifest), "--workers", "2"],
        ["verify", "--db", str(db_path), "--experiment-id", "quickstart-v2", "--rule", str(rule_file)],
        ["analyze", "--db", str(db_path), "--experiment-id", "quickstart-v2", "--v2", "--rule", str(rule_file)],
        ["export", "--db", str(db_path), "--experiment-id", "quickstart-v2", "--format", "csv", "--out", str(csv_out), "--sanitize"],
        ["report-html", "--db", str(db_path), "--experiment-id", "quickstart-v2", "--rule", str(rule_file), "--out", str(html_out)],
    ]
    for argv in steps:
        rc = forge_main(argv)
        if rc != 0:
            raise RuntimeError(f"quickstart step failed (rc={rc}): forge {' '.join(argv)}")

    return {"db": db_path, "csv": csv_out, "html": html_out, "manifest": manifest}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run zero-API-key Forge quickstart demo.")
    parser.add_argument("--out-dir", help="Directory to keep generated quickstart database, CSV, and HTML report.")
    args = parser.parse_args(argv)
    if args.out_dir:
        artifacts = run_demo(Path(args.out_dir).resolve())
        print(f"Quickstart complete. CSV: {artifacts['csv']} | HTML: {artifacts['html']}")
        return 0
    with tempfile.TemporaryDirectory(prefix="forge-quickstart-") as tmp:
        artifacts = run_demo(Path(tmp))
        print(f"Quickstart verified in ephemeral workspace ({len(list(artifacts.keys()))} artifacts generated).")
    return 0
