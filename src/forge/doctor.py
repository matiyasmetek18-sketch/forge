"""Environment, toolchain, and manifest readiness diagnostics for Forge."""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .adapters import SUPPORTED_AGENTS, resolve_auth_source
from .experiment import load_manifest
from .freeze import require_freeze
from .scheduler import preflight
from .task import InvalidConfigError

MANAGED_AGENTS = tuple(agent for agent in SUPPORTED_AGENTS if agent != "cmd")


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: str  # "OK" | "WARN" | "FAIL"
    detail: str


def _check_python() -> CheckResult:
    ver = sys.version.split()[0]
    ok = sys.version_info >= (3, 11)
    return CheckResult("python", "OK" if ok else "FAIL", f"{ver} (requires >=3.11)")


def _check_git() -> CheckResult:
    git_bin = shutil.which("git")
    if not git_bin:
        return CheckResult("git", "FAIL", "git executable not found on PATH")
    res = subprocess.run([git_bin, "--version"], capture_output=True, text=True, check=False)
    if res.returncode != 0:
        return CheckResult("git", "FAIL", f"git --version exited {res.returncode}")
    return CheckResult("git", "OK", res.stdout.strip() or git_bin)


def _check_sqlite() -> CheckResult:
    return CheckResult("sqlite3", "OK", f"SQLite {sqlite3.sqlite_version}")


def _check_temp_and_disk() -> CheckResult:
    tmp_root = Path(tempfile.gettempdir())
    try:
        with tempfile.NamedTemporaryFile(dir=tmp_root, prefix="forge-doctor-", delete=True) as fh:
            fh.write(b"ok")
            fh.flush()
    except OSError as exc:
        return CheckResult("temp_dir", "FAIL", f"{tmp_root} not writable: {exc}")

    free_mb = shutil.disk_usage(tmp_root).free / (1024 * 1024)
    if free_mb < 500:
        return CheckResult("temp_dir", "WARN", f"{tmp_root} writable, but low free space ({free_mb:.0f} MiB)")
    return CheckResult("temp_dir", "OK", f"{tmp_root} writable ({free_mb / 1024:.1f} GiB free)")


def _check_agents(required_agent: str | None = None) -> list[CheckResult]:
    results: list[CheckResult] = []
    for agent in MANAGED_AGENTS:
        cli_path = shutil.which(agent)
        if not cli_path:
            detail = "CLI not found on PATH"
            if agent == required_agent:
                detail += " (required by manifest unless using agent=cmd)"
            results.append(CheckResult(f"agent:{agent}", "WARN", detail))
            continue

        auth_detail = cli_path
        auth_status = "OK"
        try:
            auth_path = resolve_auth_source(agent, None)
            try:
                is_file = auth_path.is_file()
                st_mode = auth_path.stat().st_mode if is_file else 0
            except OSError as exc:
                auth_status = "WARN"
                auth_detail = f"{cli_path}; auth {auth_path} unreadable ({exc.__class__.__name__})"
            else:
                mode = st_mode & 0o077
                if is_file and mode != 0:
                    auth_status = "WARN"
                    auth_detail = f"{cli_path}; auth {auth_path} has permissive mode {oct(st_mode & 0o777)}"
                else:
                    auth_detail = f"{cli_path}; auth ready ({auth_path})"
        except InvalidConfigError as exc:
            auth_status = "WARN"
            auth_detail = f"{cli_path}; {exc}"
        results.append(CheckResult(f"agent:{agent}", auth_status, auth_detail))
    return results


def _check_manifest(manifest_path: Path) -> tuple[list[CheckResult], str | None]:
    results: list[CheckResult] = []
    try:
        manifest = load_manifest(manifest_path)
    except Exception as exc:
        return [CheckResult("manifest", "FAIL", f"{manifest_path}: {exc}")], None

    results.append(
        CheckResult(
            "manifest",
            "OK",
            f"{manifest.experiment_id} ({len(manifest.tasks)} task(s), agent={manifest.agent})",
        )
    )
    if not manifest.db_path.exists():
        results.append(
            CheckResult(
                "preflight",
                "WARN",
                f"database not found yet: {manifest.db_path} (run validate-task first)",
            )
        )
        return results, manifest.agent

    try:
        preflight(manifest)
        results.append(CheckResult("preflight", "OK", f"{len(manifest.tasks)} task(s) validated in DB"))
    except Exception as exc:
        results.append(CheckResult("preflight", "FAIL", str(exc)))

    if manifest.phase == "final":
        try:
            require_freeze(manifest)
            results.append(CheckResult("freeze", "OK", f"final freeze verified in {manifest.db_path}"))
        except Exception as exc:
            results.append(CheckResult("freeze", "WARN", str(exc)))
    return results, manifest.agent


def _check_database(db_path: Path) -> CheckResult:
    if not db_path.exists():
        return CheckResult("database", "FAIL", f"database does not exist: {db_path}")
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = conn.execute("PRAGMA quick_check").fetchone()
            ver = conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return CheckResult("database", "FAIL", f"{db_path}: {exc}")

    if not row or row[0] != "ok":
        return CheckResult("database", "FAIL", f"{db_path} failed quick_check: {row}")
    return CheckResult("database", "OK", f"{db_path} healthy (schema user_version={ver})")


def doctor_report_data(
    *,
    manifest_path: Path | None = None,
    db_path: Path | None = None,
) -> dict[str, object]:
    """Return structured Forge environment diagnostics."""
    checks: list[CheckResult] = [
        _check_python(),
        _check_git(),
        _check_sqlite(),
        _check_temp_and_disk(),
    ]

    required_agent: str | None = None
    if manifest_path is not None:
        m_checks, required_agent = _check_manifest(manifest_path)
        checks.extend(m_checks)
    if db_path is not None:
        checks.append(_check_database(db_path))

    checks.extend(_check_agents(required_agent=required_agent))
    ok = all(item.status != "FAIL" for item in checks)
    return {
        "ok": ok,
        "checks": [{"name": item.name, "status": item.status, "detail": item.detail} for item in checks],
    }


def run_doctor(
    *,
    manifest_path: Path | None = None,
    db_path: Path | None = None,
) -> tuple[bool, str]:
    """Run Forge environment diagnostics and optionally check a manifest or database."""
    report = doctor_report_data(manifest_path=manifest_path, db_path=db_path)
    ok = bool(report["ok"])
    lines = ["Forge Doctor", "------------"]
    for item in report["checks"]:  # type: ignore[union-attr]
        lines.append(f"[{item['status']:4s}] {item['name']}: {item['detail']}")
    return ok, "\n".join(lines) + "\n"
