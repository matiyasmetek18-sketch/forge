from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import math
from pathlib import Path
import subprocess
import tomllib
from typing import Any


class InvalidConfigError(Exception):
    """Task configuration is invalid."""


@dataclass(frozen=True)
class TaskDefinition:
    task_id: str
    version: str
    repo_path: Path
    base_commit: str
    agent_prompt: str
    grader_cmd: list[str]
    grader_paths: list[str]
    agent_timeout_s: float
    grader_timeout_s: float
    reference_commit: str | None = None
    family: str | None = None
    regression_cmd: list[str] | None = None
    regression_paths: list[str] = field(default_factory=list)
    regression_timeout_s: float | None = None


def load_task(path: str | Path, *, validate_reference: bool = False) -> TaskDefinition:
    task_path = Path(path)
    try:
        data = tomllib.loads(task_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise InvalidConfigError(f"task file not found: {task_path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise InvalidConfigError(f"invalid TOML in {task_path}: {exc}") from exc

    required = {
        "task_id": str,
        "version": str,
        "repo_path": str,
        "base_commit": str,
        "agent_prompt": str,
        "grader_cmd": list,
        "grader_paths": list,
        "agent_timeout_s": (int, float),
        "grader_timeout_s": (int, float),
    }
    for key, expected_type in required.items():
        if key not in data:
            raise InvalidConfigError(f"missing required field: {key}")
        if not isinstance(data[key], expected_type):
            raise InvalidConfigError(f"field {key} has invalid type")

    grader_cmd = _string_list(data["grader_cmd"], "grader_cmd")
    grader_paths = _string_list(data["grader_paths"], "grader_paths")
    _validate_relative_paths(grader_paths)

    repo_path = Path(data["repo_path"]).expanduser().resolve()
    if not repo_path.exists():
        raise InvalidConfigError(f"repo_path does not exist: {repo_path}")
    if not (repo_path / ".git").exists():
        raise InvalidConfigError(f"repo_path is not a git repository: {repo_path}")

    if isinstance(data["agent_timeout_s"], bool) or isinstance(data["grader_timeout_s"], bool):
        raise InvalidConfigError("timeouts must be numbers, not booleans")
    agent_timeout_s = float(data["agent_timeout_s"])
    grader_timeout_s = float(data["grader_timeout_s"])
    if not math.isfinite(agent_timeout_s) or agent_timeout_s <= 0:
        raise InvalidConfigError("agent_timeout_s must be finite and greater than zero")
    if not math.isfinite(grader_timeout_s) or grader_timeout_s <= 0:
        raise InvalidConfigError("grader_timeout_s must be finite and greater than zero")

    base_commit = data["base_commit"]
    _validate_commit(repo_path, base_commit, "base_commit")
    reference_commit = data.get("reference_commit") if validate_reference else None
    if validate_reference and reference_commit is not None:
        if not isinstance(reference_commit, str) or not reference_commit:
            raise InvalidConfigError("reference_commit must be a nonempty string")
        _validate_commit(repo_path, reference_commit, "reference_commit")

    family = data.get("family")
    if family is not None:
        if not isinstance(family, str) or not family.strip():
            raise InvalidConfigError("family must be a nonempty string")

    regression_cmd = None
    if "regression_cmd" in data:
        if not isinstance(data["regression_cmd"], list):
            raise InvalidConfigError("field regression_cmd has invalid type")
        regression_cmd = _string_list(data["regression_cmd"], "regression_cmd")

    regression_paths: list[str] = []
    if "regression_paths" in data:
        if not isinstance(data["regression_paths"], list):
            raise InvalidConfigError("field regression_paths has invalid type")
        regression_paths = _string_list(data["regression_paths"], "regression_paths")
        _validate_relative_paths(regression_paths)

    regression_timeout_s = None
    if "regression_timeout_s" in data:
        raw_reg_timeout = data["regression_timeout_s"]
        if not isinstance(raw_reg_timeout, (int, float)) or isinstance(raw_reg_timeout, bool):
            raise InvalidConfigError("field regression_timeout_s has invalid type")
        regression_timeout_s = float(raw_reg_timeout)
        if not math.isfinite(regression_timeout_s) or regression_timeout_s <= 0:
            raise InvalidConfigError("regression_timeout_s must be finite and greater than zero")

    return TaskDefinition(
        task_id=data["task_id"],
        version=data["version"],
        repo_path=repo_path,
        base_commit=base_commit,
        agent_prompt=data["agent_prompt"],
        grader_cmd=grader_cmd,
        grader_paths=grader_paths,
        agent_timeout_s=agent_timeout_s,
        grader_timeout_s=grader_timeout_s,
        reference_commit=reference_commit,
        family=family,
        regression_cmd=regression_cmd,
        regression_paths=regression_paths,
        regression_timeout_s=regression_timeout_s,
    )


def _string_list(value: Any, field: str) -> list[str]:
    if not all(isinstance(item, str) for item in value):
        raise InvalidConfigError(f"field {field} must be a list of strings")
    if not value:
        raise InvalidConfigError(f"field {field} must not be empty")
    return list(value)


def _validate_relative_paths(paths: list[str]) -> None:
    for item in paths:
        path = Path(item)
        if path.is_absolute() or ".." in path.parts:
            raise InvalidConfigError(f"grader path must be repo-relative: {item}")


def _validate_commit(repo_path: Path, commit: str, field: str) -> None:
    result = subprocess.run(
        ["git", "-C", str(repo_path), "cat-file", "-e", f"{commit}^{{commit}}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise InvalidConfigError(f"{field} is not a valid commit: {commit}")


def task_hash(path: Path, task: TaskDefinition, base_tree: str, reference_tree: str) -> str:
    payload = (
        path.read_bytes() + b"\0" + base_tree.encode("ascii") + b"\0"
        + reference_tree.encode("ascii") + b"\0"
        + json.dumps(task.grader_cmd, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    )
    if (
        task.regression_cmd is not None
        or task.regression_paths
        or task.regression_timeout_s is not None
        or task.family is not None
    ):
        extra = {
            "family": task.family,
            "regression_cmd": task.regression_cmd,
            "regression_paths": task.regression_paths,
            "regression_timeout_s": task.regression_timeout_s,
        }
        payload += b"\0" + json.dumps(extra, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()
