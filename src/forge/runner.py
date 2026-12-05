from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import json
from pathlib import Path
import tempfile
import time
import uuid

from forge import __version__
from forge.adapters import (
    agent_version_check,
    build_agent_command,
    isolated_agent_auth,
    parse_agent_telemetry,
    parse_cmd_telemetry,
    resolve_auth_source,
)
from forge.checkout import CheckoutError, disposable_snapshot
from forge.codex_adapter import (
    auth_source,
    codex_version,
    isolated_auth,
    parse_telemetry,
    redact_and_detect,
    refresh_secrets,
)
from forge.db import RunRecord, insert_run, insert_trajectory
from forge.integrity import (
    clean_untracked_bytecode_caches,
    restore_protected_paths,
    uses_cargo_test,
    uses_go_test,
    uses_node_test,
    uses_pytest,
    uses_unittest,
)
from forge.metrics import collect_patch_metrics, parse_subtest_counts
from forge.process import ProcessResult, allowed_environment, run_command
from forge.task import InvalidConfigError, TaskDefinition, load_task
from forge.trajectory import extract_trajectory


VALID_CONDITIONS = {"baseline", "skill"}
PROMPT_TEMPLATE_VERSION = 1
SKILL_PROMPT_TEMPLATE = "Skill instructions:\n{skill_text}\n\nTask:\n{task_prompt}"


@dataclass(frozen=True)
class RunOnceRequest:
    task_path: Path
    condition: str
    trial: int
    seed: int
    experiment_id: str
    db_path: Path
    agent_cmd: list[str]
    skill_path: Path | None = None
    skill_id: str | None = None
    agent: str | None = None
    model: str | None = None
    reasoning_effort: str | None = None
    codex_bin: str = "codex"
    codex_auth: Path | None = None
    agent_bin: str | None = None
    agent_auth: Path | None = None


@dataclass(frozen=True)
class RunOnceResult:
    run_id: str
    status: str


def run_once(request: RunOnceRequest) -> RunOnceResult:
    if not request.condition or not request.condition.strip():
        raise InvalidConfigError("condition must be a nonempty string")
    if request.condition not in VALID_CONDITIONS and request.skill_path is None:
        raise InvalidConfigError(f"condition must be one of: {', '.join(sorted(VALID_CONDITIONS))} or specify --skill")
    run_id = str(uuid.uuid4())
    start_time = _now()
    logs = Path(tempfile.mkdtemp(prefix=f"forge-run-{run_id}-logs-"))
    stdout_path = logs / "agent.stdout"
    stderr_path = logs / "agent.stderr"

    task: TaskDefinition | None = None
    status = "infra_error"
    agent_result: ProcessResult | None = None
    grader_result: ProcessResult | None = None
    regression_result: ProcessResult | None = None
    changed_paths: list[str] = []
    patch_metrics: dict[str, int | str | None] = {}
    subtests_passed: int | None = None
    subtests_total: int | None = None
    final_prompt: str | None = None
    skill_id: str | None = None
    skill_sha256: str | None = None
    prompt_template_version: int | None = None
    snapshot_tree_sha: str | None = None
    agent_version: str | None = None
    actual_command = request.agent_cmd
    telemetry_status: str | None = None
    telemetry: dict[str, int | None] = {}
    wall_seconds: float | None = None
    secret_exposure: int | None = None

    try:
        _validate_agent(request)
        task = load_task(request.task_path)
        final_prompt, skill_id, skill_sha256, prompt_template_version = _prepare_prompt(request, task)
        with disposable_snapshot(task.repo_path, task.base_commit) as (checkout, snapshot_commit, snapshot_tree_sha):
            if request.agent == "codex":
                with isolated_auth(auth_source(request.codex_auth)) as (codex_home, secrets):
                    secret_exposure = 0
                    agent_env = allowed_environment(logs / "agent-home", {"CODEX_HOME": str(codex_home)})
                    binary = request.agent_bin or request.codex_bin
                    actual_command = build_agent_command("codex", binary, request.model or "", request.reasoning_effort)
                    try:
                        agent_version = codex_version(binary, checkout, agent_env, secrets)
                        start = time.monotonic()
                        try:
                            agent_result = run_command(actual_command, checkout, task.agent_timeout_s, stdout_path, stderr_path, agent_env, final_prompt.encode("utf-8"))
                        finally:
                            wall_seconds = time.monotonic() - start
                        telemetry_status, telemetry = parse_telemetry(stdout_path)
                        changed_paths, grader_result, regression_result, patch_metrics, (subtests_passed, subtests_total), status = _grade_detailed(
                            checkout, snapshot_commit, task, logs, agent_result,
                        )
                    finally:
                        refresh_secrets(codex_home, secrets)
                        secret_exposure = redact_and_detect(
                            [stdout_path, stderr_path, logs / "grader.stdout", logs / "grader.stderr", logs / "regression.stdout", logs / "regression.stderr"],
                            checkout, secrets,
                        )
            elif request.agent in {"claude", "gemini"}:
                auth_path = resolve_auth_source(request.agent, request.agent_auth)
                with isolated_agent_auth(request.agent, auth_path) as (_agent_home, extra_env, secrets):
                    secret_exposure = 0
                    agent_env = allowed_environment(logs / "agent-home", extra_env)
                    binary = request.agent_bin or request.agent
                    actual_command = build_agent_command(request.agent, binary, request.model or "", request.reasoning_effort)
                    try:
                        agent_version = agent_version_check(request.agent, binary, checkout, agent_env, secrets)
                        start = time.monotonic()
                        try:
                            agent_result = run_command(actual_command, checkout, task.agent_timeout_s, stdout_path, stderr_path, agent_env, final_prompt.encode("utf-8"))
                        finally:
                            wall_seconds = time.monotonic() - start
                        telemetry_status, telemetry = parse_agent_telemetry(request.agent, stdout_path)
                        changed_paths, grader_result, regression_result, patch_metrics, (subtests_passed, subtests_total), status = _grade_detailed(
                            checkout, snapshot_commit, task, logs, agent_result,
                        )
                    finally:
                        secret_exposure = redact_and_detect(
                            [stdout_path, stderr_path, logs / "grader.stdout", logs / "grader.stderr", logs / "regression.stdout", logs / "regression.stderr"],
                            checkout, secrets,
                        )
            else:
                agent_home = logs / "agent-home"
                telemetry_path = agent_home / ".forge-telemetry.json"
                agent_env = allowed_environment(agent_home, {"FORGE_AGENT_PROMPT": final_prompt})
                start = time.monotonic()
                try:
                    agent_result = run_command(request.agent_cmd, checkout, task.agent_timeout_s, stdout_path, stderr_path, agent_env)
                finally:
                    wall_seconds = time.monotonic() - start
                telemetry_status, telemetry = parse_cmd_telemetry(telemetry_path)
                changed_paths, grader_result, regression_result, patch_metrics, (subtests_passed, subtests_total), status = _grade_detailed(
                    checkout, snapshot_commit, task, logs, agent_result,
                )
    except InvalidConfigError:
        status = "invalid_config"
    except CheckoutError:
        status = "infra_error"
    except Exception:
        status = "infra_error"

    record = _record(
        run_id=run_id,
        request=request,
        task=task,
        status=status,
        agent_result=agent_result,
        grader_result=grader_result,
        regression_result=regression_result,
        changed_paths=changed_paths,
        patch_metrics=patch_metrics,
        subtests_passed=subtests_passed,
        subtests_total=subtests_total,
        start_time=start_time,
        end_time=_now(),
        stdout_path=stdout_path,
        stderr_path=stderr_path,
        final_prompt=final_prompt,
        skill_id=skill_id,
        skill_sha256=skill_sha256,
        prompt_template_version=prompt_template_version,
        snapshot_tree_sha=snapshot_tree_sha,
        actual_command=actual_command,
        agent_version=agent_version,
        telemetry_status=telemetry_status,
        telemetry=telemetry,
        wall_seconds=wall_seconds,
        secret_exposure=secret_exposure,
    )
    insert_run(request.db_path, record)
    trajectory = extract_trajectory(
        run_id=run_id,
        experiment_id=request.experiment_id,
        agent=request.agent,
        stdout_path=stdout_path,
        status=status,
        files_modified=record.files_modified,
        subtests_passed=record.subtests_passed,
        subtests_total=record.subtests_total,
        tamper_detected=record.tamper_detected,
    )
    insert_trajectory(request.db_path, trajectory)
    return RunOnceResult(run_id, status)


def _validate_agent(request: RunOnceRequest) -> None:
    if request.agent == "codex":
        if request.agent_cmd or not request.model or not request.model.strip() or not request.reasoning_effort or not request.reasoning_effort.strip():
            raise InvalidConfigError("codex requires --model and --reasoning-effort, without --agent-cmd")
        binary = request.agent_bin if request.agent_bin is not None else request.codex_bin
        if not binary.strip():
            raise InvalidConfigError("codex binary must not be empty")
    elif request.agent in {"claude", "gemini"}:
        if request.agent_cmd or not request.model or not request.model.strip():
            raise InvalidConfigError(f"{request.agent} requires --model, without --agent-cmd")
        binary = request.agent_bin if request.agent_bin is not None else request.agent
        if not binary.strip():
            raise InvalidConfigError(f"{request.agent} binary must not be empty")
    elif request.agent is None:
        if not request.agent_cmd:
            raise InvalidConfigError("agent_cmd must not be empty")
        if request.model is not None or request.reasoning_effort is not None or request.codex_auth is not None or request.agent_auth is not None:
            raise InvalidConfigError("managed agent options require --agent")
    else:
        raise InvalidConfigError("unsupported agent")


def _grade_detailed(
    checkout: Path,
    snapshot_commit: str,
    task: TaskDefinition,
    logs: Path,
    agent_result: ProcessResult,
) -> tuple[list[str], ProcessResult, ProcessResult | None, dict[str, int | str | None], tuple[int | None, int | None], str]:
    pytest_style = uses_pytest(task.grader_cmd) or uses_pytest(task.regression_cmd)
    unittest_style = uses_unittest(task.grader_cmd) or uses_unittest(task.regression_cmd)
    go_style = uses_go_test(task.grader_cmd) or uses_go_test(task.regression_cmd)
    cargo_style = uses_cargo_test(task.grader_cmd) or uses_cargo_test(task.regression_cmd)
    node_style = uses_node_test(task.grader_cmd) or uses_node_test(task.regression_cmd)
    changed_paths = restore_protected_paths(
        checkout,
        snapshot_commit,
        task.grader_paths,
        pytest_style,
        unittest_style,
        regression_paths=task.regression_paths,
        go_style=go_style,
        cargo_style=cargo_style,
        node_style=node_style,
    )
    clean_untracked_bytecode_caches(checkout, snapshot_commit)
    patch_metrics = collect_patch_metrics(checkout, snapshot_commit)
    grader_env = allowed_environment(logs / "grader-home", {"PYTHONDONTWRITEBYTECODE": "1"})
    grader_result = run_command(
        task.grader_cmd,
        checkout,
        task.grader_timeout_s,
        logs / "grader.stdout",
        logs / "grader.stderr",
        grader_env,
    )
    subtest_counts = parse_subtest_counts(logs / "grader.stdout", logs / "grader.stderr", task.grader_cmd)
    regression_result: ProcessResult | None = None
    if task.regression_cmd is not None:
        reg_timeout = task.regression_timeout_s if task.regression_timeout_s is not None else task.grader_timeout_s
        regression_result = run_command(
            task.regression_cmd,
            checkout,
            reg_timeout,
            logs / "regression.stdout",
            logs / "regression.stderr",
            grader_env,
        )
    status = _classify(agent_result, grader_result, regression_result)
    return changed_paths, grader_result, regression_result, patch_metrics, subtest_counts, status


def _grade(
    checkout: Path, snapshot_commit: str, task: TaskDefinition, logs: Path, agent_result: ProcessResult,
) -> tuple[list[str], ProcessResult, str]:
    changed_paths, grader_result, _, _, _, status = _grade_detailed(
        checkout, snapshot_commit, task, logs, agent_result,
    )
    return changed_paths, grader_result, status


def _classify(
    agent: ProcessResult, grader: ProcessResult, regression: ProcessResult | None = None,
) -> str:
    if grader.timed_out or (grader.exit_code not in (0, 1)):
        return "grader_error"
    if regression is not None and (regression.timed_out or regression.exit_code not in (0, 1)):
        return "grader_error"
    if agent.timed_out:
        return "agent_timeout"
    if agent.exit_code != 0:
        return "agent_error"
    if grader.exit_code == 0:
        if regression is not None and regression.exit_code != 0:
            return "regressed"
        return "passed"
    return "failed"


def _prepare_prompt(request: RunOnceRequest, task: TaskDefinition) -> tuple[str, str | None, str | None, int | None]:
    if request.condition == "baseline":
        if request.skill_path is not None or request.skill_id is not None:
            raise InvalidConfigError("--skill and --skill-id are only valid with condition=skill")
        return task.agent_prompt, None, None, None

    if request.skill_path is None:
        raise InvalidConfigError("--skill is required with condition=skill")
    skill_path = request.skill_path
    try:
        skill_bytes = skill_path.read_bytes()
        skill_text = skill_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise InvalidConfigError(f"cannot read UTF-8 skill file: {skill_path}") from exc

    skill_id = request.skill_id if request.skill_id is not None else (
        skill_path.resolve().parent.name if skill_path.name == "SKILL.md" else skill_path.stem
    )
    if not skill_id.strip():
        raise InvalidConfigError("skill_id must not be empty or whitespace")

    final_prompt = SKILL_PROMPT_TEMPLATE.format(skill_text=skill_text, task_prompt=task.agent_prompt)
    return final_prompt, skill_id, hashlib.sha256(skill_bytes).hexdigest(), PROMPT_TEMPLATE_VERSION


def _regression_status(regression_result: ProcessResult | None) -> str | None:
    if regression_result is None:
        return None
    if regression_result.timed_out or regression_result.exit_code not in (0, 1):
        return "error"
    return "passed" if regression_result.exit_code == 0 else "failed"


def _record(
    run_id: str,
    request: RunOnceRequest,
    task: TaskDefinition | None,
    status: str,
    agent_result: ProcessResult | None,
    grader_result: ProcessResult | None,
    regression_result: ProcessResult | None,
    changed_paths: list[str],
    patch_metrics: dict[str, int | str | None],
    subtests_passed: int | None,
    subtests_total: int | None,
    start_time: str,
    end_time: str,
    stdout_path: Path,
    stderr_path: Path,
    final_prompt: str | None,
    skill_id: str | None,
    skill_sha256: str | None,
    prompt_template_version: int | None,
    snapshot_tree_sha: str | None,
    actual_command: list[str],
    agent_version: str | None,
    telemetry_status: str | None,
    telemetry: dict[str, int | None],
    wall_seconds: float | None,
    secret_exposure: int | None,
) -> RunRecord:
    return RunRecord(
        run_id=run_id,
        experiment_id=request.experiment_id,
        task_id=task.task_id if task else "unknown",
        task_version=task.version if task else "unknown",
        condition=request.condition,
        trial=request.trial,
        seed=request.seed,
        base_commit=task.base_commit if task else "unknown",
        status=status,
        agent_exit_code=agent_result.exit_code if agent_result else None,
        grader_exit_code=grader_result.exit_code if grader_result else None,
        protected_paths_modified=json.dumps(changed_paths),
        start_time=start_time,
        end_time=end_time,
        agent_cmd=json.dumps(actual_command),
        stdout_path=str(stdout_path),
        stderr_path=str(stderr_path),
        forge_version=__version__,
        skill_id=skill_id,
        skill_sha256=skill_sha256,
        final_prompt_sha256=hashlib.sha256(final_prompt.encode("utf-8")).hexdigest() if final_prompt is not None else None,
        prompt_template_version=prompt_template_version,
        snapshot_tree_sha=snapshot_tree_sha,
        final_prompt=final_prompt,
        agent_name=request.agent or "command",
        agent_version=agent_version,
        model=request.model if request.agent in {"codex", "claude", "gemini"} else None,
        reasoning_effort=request.reasoning_effort if request.agent in {"codex", "claude", "gemini"} else None,
        input_tokens=telemetry.get("input_tokens"),
        cached_input_tokens=telemetry.get("cached_input_tokens"),
        output_tokens=telemetry.get("output_tokens"),
        command_count=telemetry.get("command_count"),
        file_change_count=telemetry.get("file_change_count"),
        wall_seconds=wall_seconds,
        telemetry_status=telemetry_status,
        secret_exposure=secret_exposure,
        task_family=task.family if task else None,
        regression_status=_regression_status(regression_result),
        regression_exit_code=regression_result.exit_code if regression_result else None,
        subtests_passed=subtests_passed,
        subtests_total=subtests_total,
        files_modified=patch_metrics.get("files_modified") if isinstance(patch_metrics.get("files_modified"), int) else None,
        lines_added=patch_metrics.get("lines_added") if isinstance(patch_metrics.get("lines_added"), int) else None,
        lines_deleted=patch_metrics.get("lines_deleted") if isinstance(patch_metrics.get("lines_deleted"), int) else None,
        patch_sha256=patch_metrics.get("patch_sha256") if isinstance(patch_metrics.get("patch_sha256"), str) else None,
        tamper_detected=int(bool(changed_paths)) if task is not None else None,
    )


def _now() -> str:
    return datetime.now(UTC).isoformat()
