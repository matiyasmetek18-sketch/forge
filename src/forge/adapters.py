from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Iterator

from forge.codex_adapter import (
    _secret_values,
    auth_source as codex_auth_source,
    codex_version,
    isolated_auth,
    parse_telemetry as parse_codex_telemetry,
    redact_and_detect,
    refresh_secrets,
)
from forge.task import InvalidConfigError


SUPPORTED_AGENTS = ("cmd", "codex", "claude", "gemini")
TELEMETRY_FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "output_tokens",
    "command_count",
    "file_change_count",
)


def parse_cmd_telemetry(telemetry_path: Path) -> tuple[str | None, dict[str, int | None]]:
    """Parse optional JSON telemetry emitted by a custom command adapter."""
    if not telemetry_path.exists():
        return None, {}
    empty = dict.fromkeys(TELEMETRY_FIELDS)
    try:
        payload = json.loads(telemetry_path.read_bytes())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return "unparseable", empty
    if not isinstance(payload, dict):
        return "unparseable", empty
    totals: dict[str, int | None] = {}
    for field in TELEMETRY_FIELDS:
        value = payload.get(field)
        if value is None:
            totals[field] = None
        elif type(value) is int and value >= 0:
            totals[field] = value
        else:
            return "unparseable", empty
    if all(value is None for value in totals.values()):
        return "missing", empty
    return "ok", totals


def resolve_auth_source(agent: str, explicit: Path | None) -> Path:
    if agent == "codex":
        return codex_auth_source(explicit)
    if explicit is not None:
        return explicit
    if agent == "claude":
        config_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        for name in (".credentials.json", "auth.json"):
            candidate = config_dir / name
            if candidate.exists():
                return candidate
        return config_dir / ".credentials.json"
    if agent == "gemini":
        gemini_dir = Path(os.environ.get("GEMINI_CLI_HOME") or Path.home() / ".gemini")
        for name in ("oauth_creds.json", "auth.json"):
            candidate = gemini_dir / name
            if candidate.exists():
                return candidate
        return gemini_dir / "oauth_creds.json"
    raise InvalidConfigError(f"unsupported agent auth source: {agent}")


@contextmanager
def isolated_agent_auth(agent: str, source: Path) -> Iterator[tuple[Path, dict[str, str], set[bytes]]]:
    """Create a 0700 isolated config directory containing a 0600 copy of auth credentials."""
    if agent == "codex":
        with isolated_auth(source) as (codex_home, secrets):
            yield codex_home, {"CODEX_HOME": str(codex_home)}, secrets
        return

    try:
        data = source.read_bytes()
    except OSError as exc:
        raise InvalidConfigError(f"Cannot read {agent} auth file") from exc
    secrets = _secret_values(data)
    with tempfile.TemporaryDirectory(prefix=f"forge-{agent}-home-") as name:
        home = Path(name)
        home.chmod(0o700)
        target = home / source.name
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as output:
            output.write(data)
        extra_env: dict[str, str] = {}
        if agent == "claude":
            extra_env["CLAUDE_CONFIG_DIR"] = str(home)
        elif agent == "gemini":
            extra_env["GEMINI_CLI_HOME"] = str(home)
        try:
            yield home, extra_env, secrets
        finally:
            try:
                secrets.update(_secret_values(target.read_bytes()))
            except (OSError, InvalidConfigError):
                pass


def agent_version_check(
    agent: str,
    binary: str,
    cwd: Path,
    env: dict[str, str],
    secrets: set[bytes],
) -> str | None:
    if agent == "codex":
        return codex_version(binary, cwd, env, secrets)
    try:
        result = subprocess.run([binary, "--version"], cwd=cwd, env=env, capture_output=True, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    version = result.stdout.strip()
    if result.returncode or not version:
        return None
    if not re.fullmatch(rb"[A-Za-z0-9._+/ -]{1,128}", version):
        return None
    if any(secret in version for secret in secrets):
        return None
    return version.decode("ascii")


def build_agent_command(
    agent: str,
    binary: str,
    model: str,
    reasoning_effort: str | None,
) -> list[str]:
    if agent == "codex":
        return [
            binary,
            "exec",
            "--json",
            "--sandbox",
            "workspace-write",
            "-m",
            model,
            "-c",
            f"model_reasoning_effort={reasoning_effort}",
            "-",
        ]
    if agent == "claude":
        cmd = [
            binary,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--model",
            model,
        ]
        if reasoning_effort:
            cmd.extend(["--effort", reasoning_effort])
        return cmd
    if agent == "gemini":
        return [
            binary,
            "-p",
            "",
            "--output-format",
            "stream-json",
            "-m",
            model,
        ]
    raise InvalidConfigError(f"unsupported agent: {agent}")


def parse_agent_telemetry(agent: str, stdout_path: Path) -> tuple[str, dict[str, int | None]]:
    if agent == "codex":
        return parse_codex_telemetry(stdout_path)
    if agent == "claude":
        return _parse_claude_telemetry(stdout_path)
    if agent == "gemini":
        return _parse_gemini_telemetry(stdout_path)
    raise InvalidConfigError(f"unsupported agent: {agent}")


def _parse_claude_telemetry(stdout_path: Path) -> tuple[str, dict[str, int | None]]:
    empty = dict.fromkeys(TELEMETRY_FIELDS)
    try:
        lines = stdout_path.read_bytes().splitlines()
    except OSError:
        return "missing", empty
    if not lines:
        return "missing", empty
    totals = {name: 0 for name in TELEMETRY_FIELDS}
    completed = False
    try:
        for line in lines:
            if not line.strip():
                continue
            event = json.loads(line)
            if not isinstance(event, dict):
                raise ValueError("invalid event")
            etype = event.get("type")
            if etype == "assistant":
                message = event.get("message")
                if isinstance(message, dict):
                    content = message.get("content")
                    if isinstance(content, list):
                        for block in content:
                            if not isinstance(block, dict) or block.get("type") != "tool_use":
                                continue
                            tool_name = str(block.get("name", "")).lower()
                            if tool_name in {"bash", "shell", "run_command"}:
                                totals["command_count"] += 1
                            elif tool_name in {"edit", "write", "multiedit", "notebookedit", "write_file", "edit_file"}:
                                totals["file_change_count"] += 1
            elif etype == "result":
                usage = event.get("usage")
                if not isinstance(usage, dict):
                    raise ValueError("invalid usage")
                input_tokens = usage.get("input_tokens")
                output_tokens = usage.get("output_tokens")
                cached = usage.get("cache_read_input_tokens", 0)
                if type(input_tokens) is not int or input_tokens < 0:
                    raise ValueError("invalid input_tokens")
                if type(output_tokens) is not int or output_tokens < 0:
                    raise ValueError("invalid output_tokens")
                if type(cached) is not int or cached < 0:
                    raise ValueError("invalid cache_read_input_tokens")
                totals["input_tokens"] += input_tokens
                totals["cached_input_tokens"] += cached
                totals["output_tokens"] += output_tokens
                completed = True
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        return "unparseable", empty
    return ("ok", totals) if completed else ("missing", empty)


def _parse_gemini_telemetry(stdout_path: Path) -> tuple[str, dict[str, int | None]]:
    empty = dict.fromkeys(TELEMETRY_FIELDS)
    try:
        lines = stdout_path.read_bytes().splitlines()
    except OSError:
        return "missing", empty
    if not lines:
        return "missing", empty
    totals = {name: 0 for name in TELEMETRY_FIELDS}
    completed = False
    try:
        for line in lines:
            if not line.strip():
                continue
            event = json.loads(line)
            if not isinstance(event, dict):
                raise ValueError("invalid event")
            etype = event.get("type")
            if etype == "tool_use":
                tool_name = str(event.get("tool_name") or event.get("name") or "").lower()
                if any(marker in tool_name for marker in ("shell", "command", "bash")):
                    totals["command_count"] += 1
                elif any(marker in tool_name for marker in ("write", "edit", "replace", "file")):
                    totals["file_change_count"] += 1
            elif etype == "result":
                stats = event.get("stats") or event.get("usage")
                if not isinstance(stats, dict):
                    raise ValueError("invalid stats")
                input_tokens = stats.get("input_tokens")
                output_tokens = stats.get("output_tokens")
                cached = stats.get("cached", stats.get("cached_input_tokens", 0))
                if type(input_tokens) is not int or input_tokens < 0:
                    raise ValueError("invalid input_tokens")
                if type(output_tokens) is not int or output_tokens < 0:
                    raise ValueError("invalid output_tokens")
                if type(cached) is not int or cached < 0:
                    raise ValueError("invalid cached tokens")
                totals["input_tokens"] += input_tokens
                totals["cached_input_tokens"] += cached
                totals["output_tokens"] += output_tokens
                completed = True
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        return "unparseable", empty
    return ("ok", totals) if completed else ("missing", empty)


def detect_credential_failure(agent: str, stderr_path: Path) -> bool:
    if agent == "cmd":
        return False
    try:
        stderr = stderr_path.read_bytes().lower()
    except OSError:
        return False
    markers = (
        b"authentication failed",
        b"not logged in",
        b"refresh token",
        b"invalid api key",
        b"unauthorized",
    )
    return any(marker in stderr for marker in markers)
