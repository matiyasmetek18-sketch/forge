"""Tidy CSV and JSONL dataset export for Forge benchmark runs."""

from __future__ import annotations

import csv
import json
import sqlite3
from pathlib import Path

from .audit import _ABS_PATH_RE, _connect_readonly
from .task import InvalidConfigError

SUPPORTED_EXPORT_FORMATS = frozenset({"csv", "jsonl"})

EXPORT_FIELDS = (
    "experiment_id",
    "run_id",
    "task_id",
    "task_version",
    "task_family",
    "condition",
    "trial",
    "seed",
    "agent_name",
    "model",
    "reasoning_effort",
    "status",
    "passed",
    "regression_status",
    "tamper_detected",
    "subtests_passed",
    "subtests_total",
    "subtest_pass_rate",
    "wall_seconds",
    "input_tokens",
    "cached_input_tokens",
    "output_tokens",
    "total_tokens",
    "command_count",
    "file_change_count",
    "files_modified",
    "lines_added",
    "lines_deleted",
    "patch_sha256",
    "failure_category",
    "commands_before_first_edit",
    "verify_after_last_edit",
    "telemetry_status",
    "start_time",
    "end_time",
    "agent_cmd",
)


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(row[1]) for row in rows}


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def _sanitize_text(value: str | None) -> str:
    if not value:
        return ""
    return _ABS_PATH_RE.sub("<PATH>", value)


def export_runs(
    db_path: Path,
    experiment_id: str,
    fmt: str,
    out_path: Path,
    *,
    sanitize: bool = False,
) -> dict[str, object]:
    """Export run-level rows for an experiment as tidy CSV or JSONL.

    Reads v8-v10 databases strictly read-only without mutating the SQLite file.
    """
    fmt_norm = fmt.strip().lower()
    if fmt_norm not in SUPPORTED_EXPORT_FORMATS:
        raise InvalidConfigError(
            f"Unsupported export format {fmt!r}; expected one of: {', '.join(sorted(SUPPORTED_EXPORT_FORMATS))}"
        )

    conn = _connect_readonly(db_path)
    try:
        if not _table_exists(conn, "runs"):
            raise InvalidConfigError(f"Database has no runs table: {db_path}")

        exp_row = None
        if _table_exists(conn, "experiments"):
            exp_row = conn.execute(
                "SELECT experiment_id FROM experiments WHERE experiment_id = ?",
                (experiment_id,),
            ).fetchone()

        run_cols = _table_columns(conn, "runs")
        has_traj = _table_exists(conn, "run_trajectories")
        traj_cols = _table_columns(conn, "run_trajectories") if has_traj else set()

        def rcol(name: str, fallback: str = "NULL") -> str:
            return f"r.{name}" if name in run_cols else f"{fallback} AS {name}"

        def jcol(name: str, fallback: str = "NULL") -> str:
            return f"t.{name}" if name in traj_cols else f"{fallback} AS {name}"

        join_clause = "LEFT JOIN run_trajectories t ON t.run_id = r.run_id" if has_traj else ""
        sql = f"""
            SELECT
                r.experiment_id,
                r.run_id,
                r.task_id,
                {rcol("task_version", "''")},
                {rcol("task_family", "''")},
                r.condition,
                r.trial,
                {rcol("seed", "0")},
                {rcol("agent_name", "''")},
                {rcol("model", "''")},
                {rcol("reasoning_effort", "''")},
                r.status,
                {rcol("regression_status", "''")},
                {rcol("tamper_detected")},
                {rcol("protected_paths_modified", "'[]'")},
                {rcol("subtests_passed")},
                {rcol("subtests_total")},
                {rcol("wall_seconds")},
                {rcol("input_tokens")},
                {rcol("cached_input_tokens")},
                {rcol("output_tokens")},
                {rcol("command_count")},
                {rcol("file_change_count")},
                {rcol("files_modified")},
                {rcol("lines_added")},
                {rcol("lines_deleted")},
                {rcol("patch_sha256", "''")},
                {jcol("failure_category", "''")},
                {jcol("commands_before_first_edit")},
                {jcol("verify_after_last_edit")},
                {rcol("telemetry_status", "''")},
                {rcol("start_time", "''")},
                {rcol("end_time", "''")},
                {rcol("agent_cmd", "''")}
            FROM runs r
            {join_clause}
            WHERE r.experiment_id = ?
            ORDER BY r.trial, r.task_id, r.condition, r.run_id
        """
        db_rows = conn.execute(sql, (experiment_id,)).fetchall()
        if not db_rows and exp_row is None:
            raise InvalidConfigError(f"Experiment not found in database: {experiment_id}")

        records: list[dict[str, object]] = []
        for row in db_rows:
            passed = row["status"] == "passed"
            sub_passed = row["subtests_passed"]
            sub_total = row["subtests_total"]
            if sub_total is not None and int(sub_total) > 0:
                pass_rate = round(int(sub_passed or 0) / int(sub_total), 6)
            else:
                pass_rate = 1.0 if passed else 0.0

            if row["tamper_detected"] is not None:
                tamper = bool(row["tamper_detected"])
            else:
                tamper = row["protected_paths_modified"] not in (None, "", "[]")

            inp = row["input_tokens"]
            out = row["output_tokens"]
            total_tok = (int(inp) + int(out)) if (inp is not None and out is not None) else None
            agent_cmd = _sanitize_text(row["agent_cmd"]) if sanitize else (row["agent_cmd"] or "")

            records.append(
                {
                    "experiment_id": row["experiment_id"],
                    "run_id": row["run_id"],
                    "task_id": row["task_id"],
                    "task_version": row["task_version"] or "",
                    "task_family": row["task_family"] or "",
                    "condition": row["condition"],
                    "trial": int(row["trial"]),
                    "seed": int(row["seed"] or 0),
                    "agent_name": row["agent_name"] or "",
                    "model": row["model"] or "",
                    "reasoning_effort": row["reasoning_effort"] or "",
                    "status": row["status"],
                    "passed": passed,
                    "regression_status": row["regression_status"] or "",
                    "tamper_detected": tamper,
                    "subtests_passed": sub_passed,
                    "subtests_total": sub_total,
                    "subtest_pass_rate": pass_rate,
                    "wall_seconds": float(row["wall_seconds"]) if row["wall_seconds"] is not None else None,
                    "input_tokens": inp,
                    "cached_input_tokens": row["cached_input_tokens"],
                    "output_tokens": out,
                    "total_tokens": total_tok,
                    "command_count": row["command_count"],
                    "file_change_count": row["file_change_count"],
                    "files_modified": row["files_modified"],
                    "lines_added": row["lines_added"],
                    "lines_deleted": row["lines_deleted"],
                    "patch_sha256": row["patch_sha256"] or "",
                    "failure_category": row["failure_category"] or "",
                    "commands_before_first_edit": row["commands_before_first_edit"],
                    "verify_after_last_edit": row["verify_after_last_edit"],
                    "telemetry_status": row["telemetry_status"] or "",
                    "start_time": row["start_time"] or "",
                    "end_time": row["end_time"] or "",
                    "agent_cmd": agent_cmd,
                }
            )
    finally:
        conn.close()

    out_path.parent.mkdir(parents=True, exist_ok=True)
    if fmt_norm == "csv":
        with out_path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(EXPORT_FIELDS))
            writer.writeheader()
            for rec in records:
                row_out = {
                    k: (int(v) if isinstance(v, bool) else ("" if v is None else v))
                    for k, v in rec.items()
                }
                writer.writerow(row_out)
    else:
        with out_path.open("w", encoding="utf-8") as fh:
            for rec in records:
                fh.write(json.dumps(rec, sort_keys=True) + "\n")

    return {
        "experiment_id": experiment_id,
        "format": fmt_norm,
        "rows": len(records),
        "output_path": str(out_path),
        "sanitized": sanitize,
    }
