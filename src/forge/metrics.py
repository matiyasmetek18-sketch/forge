from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import subprocess

from forge.integrity import uses_cargo_test, uses_go_test, uses_node_test, uses_pytest, uses_unittest


_CACHE_PARTS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
_UNITTEST_RAN_RE = re.compile(r"^Ran\s+(\d+)\s+tests?\s+in\s+", re.MULTILINE)
_UNITTEST_STATUS_RE = re.compile(r"^(OK|FAILED)(?:\s*\(([^)]*)\))?\s*$", re.MULTILINE)
_PYTEST_SUMMARY_RE = re.compile(r"^=+\s*(.+?)\s+in\s+\d+(?:\.\d+)?s\s*=*$", re.MULTILINE)
_COUNT_TOKEN_RE = re.compile(r"(\d+)\s+(passed|failed|errors?|xfailed|xpassed)\b")
_GO_TEST_LINE_RE = re.compile(r"^---\s+(PASS|FAIL|SKIP):\s+\S+", re.MULTILINE)
_CARGO_TEST_RE = re.compile(r"test result:\s+\w+\.\s+(\d+)\s+passed;\s+(\d+)\s+failed;")
_NODE_TAP_RE = re.compile(r"^(?:ℹ|#)\s+(pass|fail)\s+(\d+)$", re.MULTILINE)
_JEST_TESTS_RE = re.compile(r"^Tests:\s+(.+)$", re.MULTILINE)


def parse_subtest_counts(
    stdout_path: Path, stderr_path: Path, grader_cmd: list[str] | None = None,
) -> tuple[int | None, int | None]:
    """Parse (passed, total) subtest counts from grader stdout/stderr."""
    text = _read_text(stdout_path) + "\n" + _read_text(stderr_path)
    if not text.strip():
        return None, None

    explicit = _parse_forge_grade_json(text)
    if explicit is not None:
        return explicit

    if uses_unittest(grader_cmd):
        parsed = _parse_unittest(text)
        if parsed is not None:
            return parsed

    if uses_pytest(grader_cmd):
        parsed = _parse_pytest(text)
        if parsed is not None:
            return parsed

    if uses_go_test(grader_cmd):
        parsed = _parse_go_test(text)
        if parsed is not None:
            return parsed

    if uses_cargo_test(grader_cmd):
        parsed = _parse_cargo_test(text)
        if parsed is not None:
            return parsed

    if uses_node_test(grader_cmd):
        parsed = _parse_node_test(text)
        if parsed is not None:
            return parsed

    return (
        _parse_unittest(text)
        or _parse_pytest(text)
        or _parse_cargo_test(text)
        or _parse_go_test(text)
        or _parse_node_test(text)
        or (None, None)
    )


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _parse_forge_grade_json(text: str) -> tuple[int, int] | None:
    prefix = "FORGE_GRADE_JSON:"
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if not stripped.startswith(prefix):
            continue
        try:
            payload = json.loads(stripped[len(prefix):].strip())
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        passed = payload.get("passed")
        total = payload.get("total")
        if type(passed) is int and type(total) is int and 0 <= passed <= total:
            return passed, total
    return None


def _parse_unittest(text: str) -> tuple[int, int] | None:
    ran_matches = list(_UNITTEST_RAN_RE.finditer(text))
    if not ran_matches:
        return None
    ran = int(ran_matches[-1].group(1))
    status_matches = list(_UNITTEST_STATUS_RE.finditer(text[ran_matches[-1].end():]))
    if not status_matches:
        return None
    details = status_matches[-1].group(2) or ""
    counts = dict(re.findall(r"(failures|errors|skipped|unexpected successes)=(\d+)", details))
    failures = int(counts.get("failures", 0))
    errors = int(counts.get("errors", 0))
    skipped = int(counts.get("skipped", 0))
    unexpected_successes = int(counts.get("unexpected successes", 0))
    effective_total = max(0, ran - skipped)
    passed = max(0, effective_total - failures - errors - unexpected_successes)
    return passed, effective_total


def _parse_pytest(text: str) -> tuple[int, int] | None:
    summary_matches = list(_PYTEST_SUMMARY_RE.finditer(text))
    if not summary_matches:
        return None
    summary = summary_matches[-1].group(1)
    counts: dict[str, int] = {}
    for number, label in _COUNT_TOKEN_RE.findall(summary):
        key = "error" if label in {"error", "errors"} else label
        counts[key] = counts.get(key, 0) + int(number)
    if not counts:
        return None
    passed = counts.get("passed", 0) + counts.get("xfailed", 0)
    total = passed + counts.get("failed", 0) + counts.get("error", 0) + counts.get("xpassed", 0)
    if total == 0:
        return None
    return passed, total


def _parse_go_test(text: str) -> tuple[int, int] | None:
    statuses = _GO_TEST_LINE_RE.findall(text)
    if not statuses:
        return None
    passed = sum(1 for st in statuses if st == "PASS")
    failed = sum(1 for st in statuses if st == "FAIL")
    total = passed + failed
    return (passed, total) if total > 0 else None


def _parse_cargo_test(text: str) -> tuple[int, int] | None:
    matches = _CARGO_TEST_RE.findall(text)
    if not matches:
        return None
    passed = sum(int(p) for p, _ in matches)
    failed = sum(int(f) for _, f in matches)
    total = passed + failed
    return (passed, total) if total > 0 else None


def _parse_node_test(text: str) -> tuple[int, int] | None:
    tap = dict(_NODE_TAP_RE.findall(text))
    if "pass" in tap or "fail" in tap:
        passed = int(tap.get("pass", 0))
        failed = int(tap.get("fail", 0))
        total = passed + failed
        return (passed, total) if total > 0 else None
    jest_matches = _JEST_TESTS_RE.findall(text)
    if jest_matches:
        line = jest_matches[-1]
        passed_m = re.search(r"(\d+)\s+passed", line)
        failed_m = re.search(r"(\d+)\s+failed", line)
        passed = int(passed_m.group(1)) if passed_m else 0
        failed = int(failed_m.group(1)) if failed_m else 0
        total = passed + failed
        return (passed, total) if total > 0 else None
    return None


def collect_patch_metrics(checkout: Path, snapshot_commit: str) -> dict[str, int | str | None]:
    """Measure post-restoration source diff churn and canonical patch hash."""
    numstat = subprocess.run(
        ["git", "-C", str(checkout), "diff", "--numstat", "-z", snapshot_commit],
        capture_output=True,
        check=False,
    )
    if numstat.returncode != 0:
        return {
            "files_modified": None,
            "lines_added": None,
            "lines_deleted": None,
            "patch_sha256": None,
        }

    tracked_files: set[str] = set()
    lines_added = 0
    lines_deleted = 0
    tokens = numstat.stdout.split(b"\0")
    index = 0
    while index < len(tokens):
        entry = tokens[index]
        index += 1
        if not entry:
            continue
        parts = entry.split(b"\t", 2)
        if len(parts) != 3:
            continue
        added_raw, deleted_raw, path_raw = parts
        rel = path_raw.decode("utf-8", errors="surrogateescape")
        if not rel and index + 1 < len(tokens):
            # Rename format with -z: empty path followed by old and new paths
            rel = tokens[index + 1].decode("utf-8", errors="surrogateescape")
            index += 2
        if _is_cache_artifact(rel):
            continue
        tracked_files.add(rel)
        if added_raw != b"-":
            lines_added += int(added_raw)
        if deleted_raw != b"-":
            lines_deleted += int(deleted_raw)

    untracked_proc = subprocess.run(
        ["git", "-C", str(checkout), "ls-files", "--others", "-z"],
        capture_output=True,
        check=False,
    )
    untracked_paths: list[str] = []
    if untracked_proc.returncode == 0:
        for item in untracked_proc.stdout.split(b"\0"):
            if not item:
                continue
            rel = item.decode("utf-8", errors="surrogateescape")
            if _is_cache_artifact(rel) or rel in tracked_files:
                continue
            untracked_paths.append(rel)

    untracked_paths.sort()
    hasher = hashlib.sha256()
    diff_proc = subprocess.run(
        ["git", "-C", str(checkout), "diff", "--no-ext-diff", "--no-textconv", "--binary", snapshot_commit],
        capture_output=True,
        check=False,
    )
    if diff_proc.returncode == 0:
        hasher.update(diff_proc.stdout)

    for rel in untracked_paths:
        target = checkout / rel
        if target.is_symlink():
            data = target.readlink().as_posix().encode("utf-8", errors="surrogateescape")
        elif target.is_file():
            try:
                data = target.read_bytes()
            except OSError:
                continue
            if b"\0" not in data:
                lines_added += len(data.splitlines())
        else:
            continue
        hasher.update(b"\0UNTRACKED\0" + rel.encode("utf-8", errors="surrogateescape") + b"\0" + data)

    return {
        "files_modified": len(tracked_files) + len(untracked_paths),
        "lines_added": lines_added,
        "lines_deleted": lines_deleted,
        "patch_sha256": hasher.hexdigest(),
    }


def _is_cache_artifact(rel: str) -> bool:
    parts = Path(rel).parts
    if any(part in _CACHE_PARTS for part in parts):
        return True
    name = parts[-1] if parts else ""
    return name.endswith((".pyc", ".pyo"))
