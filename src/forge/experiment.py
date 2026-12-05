from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import json
import math
import platform
from pathlib import Path
import tempfile
import tomllib

from forge import __version__
from forge.adapters import SUPPORTED_AGENTS, agent_version_check
from forge.codex_adapter import codex_version
from forge.db import insert_experiment
from forge.process import allowed_environment
from forge.task import InvalidConfigError, load_task
from forge.validation import task_identity


@dataclass(frozen=True)
class Manifest:
    path: Path
    text: str
    sha256: str
    experiment_id: str
    phase: str
    db_path: Path
    tasks: tuple[Path, ...]
    task_hashes: tuple[str, ...]
    benchmark_hash: str
    conditions: tuple[str, ...]
    skill_path: Path | None
    skill_id: str | None
    skill_sha256: str | None
    trials_per_condition: int
    seed: int
    agent: str
    argv: tuple[str, ...]
    model: str | None
    reasoning_effort: str | None
    codex_bin: str
    codex_auth: Path | None
    max_total_runs: int
    max_total_tokens: int
    agent_version: str | None
    agent_bin: str | None = None
    agent_auth: Path | None = None
    condition_skills: tuple[tuple[str, Path, str], ...] = ()
    max_wall_seconds: float | None = None

    def skill_for(self, condition: str) -> tuple[Path | None, str | None]:
        if condition == "baseline":
            return None, None
        for cond, path, _ in self.condition_skills:
            if cond == condition:
                sid = self.skill_id if len(self.condition_skills) == 1 and self.skill_id is not None else cond
                return path, sid
        if condition == "skill" and self.skill_path is not None:
            return self.skill_path, self.skill_id
        return None, None


def load_manifest(path: Path) -> Manifest:
    path = path.resolve()
    try:
        raw = path.read_bytes()
        text = raw.decode("utf-8")
        data = tomllib.loads(text)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise InvalidConfigError("cannot read valid UTF-8 manifest TOML") from exc
    allowed = {
        "experiment_id", "phase", "db", "tasks", "conditions", "skill", "skill_id", "skills",
        "trials_per_condition", "seed", "agent", "argv", "model", "reasoning_effort",
        "codex_bin", "codex_auth", "agent_bin", "agent_auth", "max_total_runs", "max_total_tokens",
        "max_wall_seconds",
    }
    unknown = set(data) - allowed
    if unknown:
        raise InvalidConfigError(f"unknown manifest fields: {', '.join(sorted(unknown))}")

    def string(name: str, required: bool = True) -> str | None:
        value = data.get(name)
        if value is None and not required:
            return None
        if not isinstance(value, str) or not value.strip():
            raise InvalidConfigError(f"{name} must be a nonempty string")
        return value

    def integer(name: str, positive: bool = False) -> int:
        value = data.get(name)
        if type(value) is not int or (positive and value <= 0):
            raise InvalidConfigError(f"{name} must be {'positive' if positive else 'an integer'}")
        return value

    def strings(name: str) -> tuple[str, ...]:
        value = data.get(name)
        if not isinstance(value, list) or not value or not all(isinstance(item, str) and item for item in value):
            raise InvalidConfigError(f"{name} must be a nonempty list of strings")
        return tuple(value)

    experiment_id = string("experiment_id")
    phase = string("phase")
    if phase not in {"pilot", "final"}:
        raise InvalidConfigError("phase must be pilot or final")
    db_path = _resolve(path, string("db"))
    tasks = tuple(_resolve(path, item) for item in strings("tasks"))
    conditions = strings("conditions")
    raw_skills = data.get("skills")
    skill_name = string("skill", required=False)
    skill_id = string("skill_id", required=False)
    condition_skills: list[tuple[str, Path, str]] = []
    if raw_skills is not None:
        if skill_name is not None or skill_id is not None:
            raise InvalidConfigError("skills table cannot be combined with scalar skill or skill_id")
        if not isinstance(raw_skills, dict) or not raw_skills:
            raise InvalidConfigError("skills must be a nonempty table mapping condition -> path")
        if len(set(conditions)) != len(conditions):
            raise InvalidConfigError("conditions must be distinct")
        if "baseline" in raw_skills:
            raise InvalidConfigError("baseline condition cannot have a skill entry")
        non_baseline = [c for c in conditions if c != "baseline"]
        if set(non_baseline) != set(raw_skills):
            raise InvalidConfigError("skills keys must match non-baseline conditions")
        for cond in non_baseline:
            val = raw_skills[cond]
            if not isinstance(val, str) or not val.strip():
                raise InvalidConfigError(f"skills.{cond} must be a nonempty string")
            spath = _resolve(path, val)
            try:
                sbytes = spath.read_bytes()
                sbytes.decode("utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise InvalidConfigError(f"cannot read UTF-8 skill file for {cond}") from exc
            condition_skills.append((cond, spath, hashlib.sha256(sbytes).hexdigest()))
        skill_path = None
        skill_sha = hashlib.sha256(
            json.dumps([[c, sha] for c, _, sha in sorted(condition_skills)], separators=(",", ":")).encode()
        ).hexdigest()
    else:
        if len(set(conditions)) != len(conditions) or not set(conditions) <= {"baseline", "skill"}:
            raise InvalidConfigError("conditions must be distinct baseline and/or skill")
        skill_path = _resolve(path, skill_name) if skill_name else None
        if ("skill" in conditions) != (skill_path is not None):
            raise InvalidConfigError("skill path is required exactly when skill condition is present")
        if skill_id is not None and skill_path is None:
            raise InvalidConfigError("skill_id requires skill")
        skill_sha = None
        if skill_path is not None:
            try:
                skill_bytes = skill_path.read_bytes()
                skill_bytes.decode("utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise InvalidConfigError("cannot read UTF-8 skill file") from exc
            skill_sha = hashlib.sha256(skill_bytes).hexdigest()
            condition_skills.append(("skill", skill_path, skill_sha))
    trials = integer("trials_per_condition", positive=True)
    seed = integer("seed")
    max_runs = integer("max_total_runs", positive=True)
    max_tokens = integer("max_total_tokens", positive=True)
    raw_wall = data.get("max_wall_seconds")
    max_wall_seconds: float | None = None
    if raw_wall is not None:
        if isinstance(raw_wall, bool) or not isinstance(raw_wall, (int, float)) or not math.isfinite(float(raw_wall)) or float(raw_wall) <= 0:
            raise InvalidConfigError("max_wall_seconds must be a finite positive number")
        max_wall_seconds = float(raw_wall)
    agent = string("agent")
    if agent not in SUPPORTED_AGENTS:
        raise InvalidConfigError(f"agent must be one of: {', '.join(SUPPORTED_AGENTS)}")

    argv = strings("argv") if agent == "cmd" else ()
    model = string("model") if agent in {"codex", "claude", "gemini"} else None
    effort = (
        string("reasoning_effort", required=(agent == "codex"))
        if agent in {"codex", "claude", "gemini"}
        else None
    )
    codex_bin = string("codex_bin", required=False) or "codex"
    auth_name = string("codex_auth", required=False)
    codex_auth = _resolve(path, auth_name) if auth_name else None
    agent_bin = string("agent_bin", required=False)
    agent_auth_name = string("agent_auth", required=False)
    agent_auth = _resolve(path, agent_auth_name) if agent_auth_name else None
    if agent == "cmd" and any(
        name in data for name in ("model", "reasoning_effort", "codex_bin", "codex_auth", "agent_bin", "agent_auth")
    ):
        raise InvalidConfigError("managed agent options require agent!=cmd")
    if agent != "cmd" and "argv" in data:
        raise InvalidConfigError("argv requires agent=cmd")
    if agent != "codex" and any(name in data for name in ("codex_bin", "codex_auth")):
        raise InvalidConfigError("codex_bin and codex_auth require agent=codex")

    hashes: list[str] = []
    task_ids: set[str] = set()
    for task_path in tasks:
        task = load_task(task_path, validate_reference=True)
        if task.task_id in task_ids:
            raise InvalidConfigError(f"duplicate task_id: {task.task_id}")
        task_ids.add(task.task_id)
        hashes.append(task_identity(task_path, task)[4])
    benchmark_hash = hashlib.sha256(json.dumps(sorted(hashes), separators=(",", ":")).encode()).hexdigest()
    agent_version = None
    if agent == "codex":
        binary = agent_bin or codex_bin
        with tempfile.TemporaryDirectory(prefix="forge-version-home-") as home:
            agent_version = codex_version(binary, path.parent, allowed_environment(Path(home)), set())
        if agent_version is None:
            raise InvalidConfigError("cannot determine Codex version")
    elif agent in {"claude", "gemini"}:
        binary = agent_bin or agent
        with tempfile.TemporaryDirectory(prefix="forge-version-home-") as home:
            agent_version = agent_version_check(agent, binary, path.parent, allowed_environment(Path(home)), set())
        if agent_version is None:
            raise InvalidConfigError(f"cannot determine {agent} version")
    return Manifest(
        path, text, hashlib.sha256(raw).hexdigest(), experiment_id, phase, db_path,
        tasks, tuple(hashes), benchmark_hash, conditions, skill_path, skill_id,
        skill_sha, trials, seed, agent, argv, model, effort, codex_bin, codex_auth,
        max_runs, max_tokens, agent_version, agent_bin=agent_bin, agent_auth=agent_auth,
        condition_skills=tuple(condition_skills),
        max_wall_seconds=max_wall_seconds,
    )


def register_experiment(manifest: Manifest) -> None:
    values = {
        "experiment_id": manifest.experiment_id, "phase": manifest.phase,
        "manifest_text": manifest.text, "manifest_sha256": manifest.sha256,
        "benchmark_hash": manifest.benchmark_hash, "skill_sha256": manifest.skill_sha256,
        "agent_name": manifest.agent, "agent_version": manifest.agent_version,
        "model": manifest.model, "reasoning_effort": manifest.reasoning_effort,
        "python_version": platform.python_version(), "os": platform.platform(),
        "forge_version": __version__, "start_time": datetime.now(UTC).isoformat(),
    }
    try:
        insert_experiment(manifest.db_path, values)
    except ValueError as exc:
        raise InvalidConfigError(str(exc)) from exc


def _resolve(manifest_path: Path, name: str) -> Path:
    candidate = Path(name).expanduser()
    return (candidate if candidate.is_absolute() else manifest_path.parent / candidate).resolve()
