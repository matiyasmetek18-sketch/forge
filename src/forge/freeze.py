from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
import sqlite3
import tomllib
import uuid

from forge.analysis import analysis_code_sha256, load_rule
from forge.analysis_v2 import analysis_v2_code_sha256, load_rule_v2, runtime_code_sha256
from forge.db import _ensure_schema
from forge.experiment import Manifest
from forge.task import InvalidConfigError


def _rule_version(rule_path: Path | None) -> str:
    if rule_path is None:
        return "v1"
    try:
        data = tomllib.loads(rule_path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise InvalidConfigError("cannot read valid UTF-8 rule TOML") from exc
    version = data.get("rule_version", "v1")
    if version not in {"v1", "v2"}:
        raise InvalidConfigError("unsupported rule_version")
    return str(version)


def record_freeze(manifest: Manifest, db_path: Path, rule_path: Path | None = None) -> None:
    if db_path.resolve() != manifest.db_path:
        raise InvalidConfigError("freeze --db must match the manifest db path")
    if manifest.phase == "final" and rule_path is None:
        raise InvalidConfigError("final freeze requires --rule")
    rule_sha256 = None
    code_sha256 = None
    runtime_sha256 = runtime_code_sha256()
    if rule_path is not None:
        version = _rule_version(rule_path)
        if version == "v2":
            rule_sha256 = load_rule_v2(rule_path).sha256
            code_sha256 = analysis_v2_code_sha256()
        else:
            rule_sha256 = load_rule(rule_path).sha256
            code_sha256 = analysis_code_sha256()
    try:
        with sqlite3.connect(db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            _ensure_schema(conn)
            conn.execute(
                "INSERT INTO freezes (freeze_id, manifest_sha256, benchmark_hash, skill_sha256, timestamp, rule_sha256, analysis_code_sha256, runtime_code_sha256) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(uuid.uuid4()),
                    manifest.sha256,
                    manifest.benchmark_hash,
                    manifest.skill_sha256,
                    datetime.now(UTC).isoformat(),
                    rule_sha256,
                    code_sha256,
                    runtime_sha256,
                ),
            )
    except sqlite3.Error as exc:
        raise RuntimeError(f"DB failure: {exc}") from exc


def require_freeze(manifest: Manifest) -> None:
    if manifest.phase != "final":
        return
    v1_code = analysis_code_sha256()
    v2_code = analysis_v2_code_sha256()
    runtime_sha = runtime_code_sha256()
    with sqlite3.connect(manifest.db_path) as conn:
        _ensure_schema(conn)
        match = conn.execute(
            """
            SELECT 1 FROM freezes
            WHERE manifest_sha256=?
              AND benchmark_hash=?
              AND skill_sha256 IS ?
              AND rule_sha256 IS NOT NULL
              AND analysis_code_sha256 IN (?, ?)
              AND (runtime_code_sha256 IS NULL OR runtime_code_sha256 = ?)
            LIMIT 1
            """,
            (manifest.sha256, manifest.benchmark_hash, manifest.skill_sha256, v1_code, v2_code, runtime_sha),
        ).fetchone()
    if match is None:
        raise InvalidConfigError("final phase requires a matching freeze")
