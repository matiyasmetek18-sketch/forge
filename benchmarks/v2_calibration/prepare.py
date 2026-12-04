from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import tomllib


FAMILIES = {
    "input-validation",
    "state-mutation",
    "algorithm-logic",
    "integration-boundary",
    "error-edge",
}


def _git(repo: Path, *args: str) -> str:
    env = os.environ.copy()
    env.update({
        "GIT_AUTHOR_NAME": "Forge Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@forge.invalid",
        "GIT_COMMITTER_NAME": "Forge Fixture",
        "GIT_COMMITTER_EMAIL": "fixture@forge.invalid",
        "GIT_AUTHOR_DATE": "2026-03-01T00:00:00+00:00",
        "GIT_COMMITTER_DATE": "2026-03-01T00:00:00+00:00",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    })
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args],
        check=True, capture_output=True, text=True, env=env,
    )
    return result.stdout.strip()


def _materialize(source: Path, repos: Path, tasks: Path) -> tuple[Path, str]:
    case = tomllib.loads((source / "case.toml").read_text(encoding="utf-8"))
    task_id = case["task_id"]
    repo = repos / task_id
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    for item in sorted((source / "base").rglob("*")):
        if item.is_file():
            target = repo / item.relative_to(source / "base")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)
    shutil.copytree(source / "tests", repo / "tests")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "Buggy base")
    base = _git(repo, "rev-parse", "HEAD")
    for item in sorted((source / "reference").rglob("*")):
        if item.is_file():
            target = repo / item.relative_to(source / "reference")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "Reference repair")
    reference = _git(repo, "rev-parse", "HEAD")
    task_path = tasks / f"{task_id}.toml"
    task_path.parent.mkdir(parents=True, exist_ok=True)
    task_path.write_text(
        "".join(f"{key} = {json.dumps(value)}\n" for key, value in {
            "task_id": task_id,
            "version": "v2-calibration",
            "family": case["family"],
            "repo_path": str(repo),
            "base_commit": base,
            "reference_commit": reference,
            "agent_prompt": case["agent_prompt"],
            "grader_cmd": ["python3", "-m", "unittest", "tests/test_target.py", "-v"],
            "grader_paths": ["tests/test_target.py"],
            "regression_cmd": ["python3", "-m", "unittest", "tests/test_regression.py", "-v"],
            "regression_paths": ["tests/test_regression.py"],
            "agent_timeout_s": 300,
            "grader_timeout_s": 30,
            "regression_timeout_s": 30,
        }.items()),
        encoding="utf-8",
    )
    return task_path, case["family"]


def prepare_calibration(root: Path, *, model: str, skill_path: Path) -> Path:
    root = root.resolve()
    skill_path = skill_path.resolve()
    if not model.strip():
        raise ValueError("a pinned model is required")
    skill_path.read_bytes().decode("utf-8")
    cases = sorted((root / "cases").glob("*/case.toml"))
    if len(cases) != 5:
        raise ValueError("v2_calibration requires 5 multi-module cases")
    generated = root / "generated"
    if generated.exists():
        raise FileExistsError(f"v2_calibration already materialized: {generated}")
    task_paths = []
    seen_families = set()
    for case_path in cases:
        metadata = tomllib.loads(case_path.read_text(encoding="utf-8"))
        if metadata["family"] not in FAMILIES or metadata["requires_network"] is not False:
            raise ValueError(f"{metadata['task_id']}: invalid calibration metadata")
        seen_families.add(metadata["family"])
        task_path, _ = _materialize(case_path.parent, generated / "repos", generated / "tasks")
        task_paths.append(task_path)
    if seen_families != FAMILIES:
        raise ValueError("v2_calibration requires one task per family")
    manifest = generated / "manifest.toml"
    manifest.write_text(
        (root / "manifest.template.toml").read_text(encoding="utf-8") + "\n"
        + "".join(f"{key} = {json.dumps(value)}\n" for key, value in {
            "db": str(generated / "calibration.sqlite"),
            "tasks": [str(path) for path in task_paths],
            "skill": str(skill_path),
            "skill_id": "systematic-debugging-v2",
            "model": model,
        }.items()),
        encoding="utf-8",
    )
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Materialize the Forge V2 multi-module calibration benchmark")
    parser.add_argument("--model", required=True)
    parser.add_argument(
        "--skill",
        default=str(Path(__file__).resolve().parents[2] / "skills/systematic-debugging/v2/SKILL.md"),
    )
    args = parser.parse_args()
    print(prepare_calibration(Path(__file__).resolve().parent, model=args.model, skill_path=Path(args.skill)))
