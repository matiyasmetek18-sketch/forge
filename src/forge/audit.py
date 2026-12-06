from __future__ import annotations

from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import shutil
import sqlite3

from forge.analysis import AnalysisMismatchError, analyze_experiment
from forge.analysis_v2 import analyze_experiment_v2, load_rule_v2
from forge.freeze import _rule_version
from forge.task import InvalidConfigError


_ABS_PATH_RE = re.compile(r"(/(?:Users|home|var|tmp|private|opt)/[^\s\"']+|[A-Za-z]:\\\\[^\s\"']+)")


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    if not db_path.exists():
        raise InvalidConfigError(f"database not found: {db_path}")
    conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _file_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(65536):
            hasher.update(chunk)
    return hasher.hexdigest()


def _runs_columns(conn: sqlite3.Connection) -> set[str]:
    return {row[1] for row in conn.execute("PRAGMA table_info(runs)")}


def experiment_status_data(db_path: Path, experiment_id: str | None = None) -> list[dict[str, object]]:
    with _connect_readonly(db_path) as conn:
        run_cols = _runs_columns(conn)
        tamper_col = "r.tamper_detected" if "tamper_detected" in run_cols else "NULL AS tamper_detected"
        if experiment_id is not None:
            experiments = conn.execute("SELECT * FROM experiments WHERE experiment_id=?", (experiment_id,)).fetchall()
            if not experiments:
                raise InvalidConfigError(f"experiment not found: {experiment_id}")
        else:
            experiments = conn.execute("SELECT * FROM experiments ORDER BY start_time").fetchall()
            if not experiments:
                return []

        results: list[dict[str, object]] = []
        for exp in experiments:
            eid = exp["experiment_id"]
            planned = conn.execute(
                f"""
                SELECT p.condition, p.run_id, p.attempts, r.status, r.input_tokens, r.output_tokens,
                       r.protected_paths_modified, {tamper_col}
                FROM experiment_runs AS p
                LEFT JOIN runs AS r ON r.run_id = p.run_id AND r.experiment_id = p.experiment_id
                WHERE p.experiment_id=?
                """,
                (eid,),
            ).fetchall()
            completed = sum(1 for r in planned if r["run_id"] is not None and (r["status"] != "infra_error" or r["attempts"] >= 2))
            pending = len(planned) - completed
            statuses = dict(sorted(Counter(r["status"] for r in planned if r["run_id"] is not None).items()))
            tokens = sum((r["input_tokens"] or 0) + (r["output_tokens"] or 0) for r in planned if r["run_id"] is not None)
            tampers = sum(
                1 for r in planned
                if r["run_id"] is not None and (
                    r["tamper_detected"]
                    or (r["protected_paths_modified"] not in (None, "", "[]"))
                )
            )
            freezes = conn.execute(
                "SELECT COUNT(*) FROM freezes WHERE manifest_sha256=? AND benchmark_hash=? AND skill_sha256 IS ?",
                (exp["manifest_sha256"], exp["benchmark_hash"], exp["skill_sha256"]),
            ).fetchone()[0]
            results.append({
                "experiment_id": eid,
                "phase": exp["phase"],
                "agent": exp["agent_name"],
                "model": exp["model"],
                "completed_slots": completed,
                "planned_slots": len(planned),
                "pending_slots": pending,
                "freezes": freezes,
                "tokens": tokens,
                "tampers": tampers,
                "statuses": statuses,
            })
        return results


def experiment_status(db_path: Path, experiment_id: str | None = None) -> str:
    rows = experiment_status_data(db_path, experiment_id)
    if not rows:
        return "No experiments recorded.\n"
    lines = [
        f"{r['experiment_id']} ({r['phase']}, agent={r['agent']} model={r['model'] or 'n/a'}): "
        f"slots={r['completed_slots']}/{r['planned_slots']} done ({r['pending_slots']} pending), "
        f"freezes={r['freezes']}, tokens={r['tokens']}, tampers={r['tampers']}, "
        f"statuses={json.dumps(r['statuses'], sort_keys=True)}"
        for r in rows
    ]
    return "\n".join(lines) + "\n"


def inspect_runs(
    db_path: Path,
    experiment_id: str,
    *,
    task_id: str | None = None,
    failures_only: bool = False,
) -> str:
    with _connect_readonly(db_path) as conn:
        exp = conn.execute("SELECT * FROM experiments WHERE experiment_id=?", (experiment_id,)).fetchone()
        if exp is None:
            raise InvalidConfigError(f"experiment not found: {experiment_id}")
        run_cols = _runs_columns(conn)
        opt = lambda name: f"r.{name}" if name in run_cols else f"NULL AS {name}"
        query = f"""
            SELECT p.planned_position, p.task_id, p.condition, p.trial, p.attempts,
                   r.run_id, r.status, r.input_tokens, r.output_tokens, r.wall_seconds,
                   {opt("subtests_passed")}, {opt("subtests_total")},
                   {opt("regression_status")}, {opt("tamper_detected")},
                   {opt("files_modified")}, {opt("lines_added")}, {opt("lines_deleted")}
            FROM experiment_runs AS p
            LEFT JOIN runs AS r ON r.run_id = p.run_id AND r.experiment_id = p.experiment_id
            WHERE p.experiment_id = ?
        """
        params: list[object] = [experiment_id]
        if task_id is not None:
            query += " AND p.task_id = ?"
            params.append(task_id)
        if failures_only:
            query += " AND (r.status IS NULL OR r.status != 'passed')"
        query += " ORDER BY p.planned_position"
        rows = conn.execute(query, params).fetchall()

    if not rows:
        return "No matching slots.\n"

    lines = ["pos task_id condition trial status subtests regression tamper files churn tokens wall_s"]
    for row in rows:
        subtests = (
            f"{row['subtests_passed']}/{row['subtests_total']}"
            if row["subtests_total"] is not None
            else "-"
        )
        churn = (
            f"+{row['lines_added']}/-{row['lines_deleted']}"
            if row["lines_added"] is not None and row["lines_deleted"] is not None
            else "-"
        )
        tokens = (
            str((row["input_tokens"] or 0) + (row["output_tokens"] or 0))
            if row["input_tokens"] is not None and row["output_tokens"] is not None
            else "-"
        )
        wall = f"{row['wall_seconds']:.2f}" if row["wall_seconds"] is not None else "-"
        lines.append(
            f"{row['planned_position']} {row['task_id']} {row['condition']} {row['trial']} "
            f"{row['status'] or 'pending'} {subtests} {row['regression_status'] or '-'} "
            f"{row['tamper_detected'] if row['tamper_detected'] is not None else '-'} "
            f"{row['files_modified'] if row['files_modified'] is not None else '-'} {churn} {tokens} {wall}"
        )
    return "\n".join(lines) + "\n"


def verify_experiment(
    db_path: Path,
    experiment_id: str,
    rule_path: Path | None = None,
) -> tuple[bool, str]:
    checks: list[tuple[str, bool, str]] = []
    with _connect_readonly(db_path) as conn:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        checks.append(("sqlite_integrity", integrity == "ok", f"PRAGMA integrity_check={integrity}"))

        exp = conn.execute("SELECT * FROM experiments WHERE experiment_id=?", (experiment_id,)).fetchone()
        if exp is None:
            raise InvalidConfigError(f"experiment not found: {experiment_id}")

        planned = conn.execute(
            """
            SELECT p.task_id, p.condition, p.trial, p.run_id, p.attempts,
                   r.status, r.snapshot_tree_sha, r.skill_sha256, r.prompt_template_version,
                   r.secret_exposure
            FROM experiment_runs AS p
            LEFT JOIN runs AS r ON r.run_id = p.run_id AND r.experiment_id = p.experiment_id
            WHERE p.experiment_id = ?
            ORDER BY p.planned_position
            """,
            (experiment_id,),
        ).fetchall()
        checks.append(("planned_slots_exist", bool(planned), f"planned={len(planned)}"))

        pending = sum(
            1 for r in planned
            if r["run_id"] is None or (r["status"] == "infra_error" and r["attempts"] < 2)
        )
        checks.append(("plan_complete", pending == 0, f"pending={pending}"))

        snaps_by_task: dict[str, set[str]] = {}
        skill_mismatch = 0
        secret_leaks = 0
        for r in planned:
            if r["run_id"] is None:
                continue
            if r["snapshot_tree_sha"]:
                snaps_by_task.setdefault(r["task_id"], set()).add(r["snapshot_tree_sha"])
            if r["condition"] == "baseline" and (r["skill_sha256"] is not None or r["prompt_template_version"] is not None):
                skill_mismatch += 1
            if r["condition"] == "skill" and r["skill_sha256"] != exp["skill_sha256"]:
                skill_mismatch += 1
            if r["secret_exposure"] not in (None, 0):
                secret_leaks += 1

        snapshot_drift = [tid for tid, trees in snaps_by_task.items() if len(trees) != 1]
        checks.append(("snapshot_parity", not snapshot_drift, f"drifted_tasks={len(snapshot_drift)}"))
        checks.append(("condition_isolation", skill_mismatch == 0, f"mismatches={skill_mismatch}"))
        checks.append(("secret_exposure_zero", secret_leaks == 0, f"leaks={secret_leaks}"))

        freezes = conn.execute(
            "SELECT * FROM freezes WHERE manifest_sha256=? AND benchmark_hash=? AND skill_sha256 IS ?",
            (exp["manifest_sha256"], exp["benchmark_hash"], exp["skill_sha256"]),
        ).fetchall()
        pre_run_freeze = any(f["timestamp"] <= exp["start_time"] for f in freezes)
        if exp["phase"] == "final":
            checks.append(("pre_run_freeze", pre_run_freeze, f"matching_freezes={len(freezes)}"))

        stored = conn.execute(
            "SELECT * FROM analyses WHERE experiment_id=? AND phase='final' LIMIT 1",
            (experiment_id,),
        ).fetchone()

    if stored is not None:
        if rule_path is None:
            checks.append(("final_analysis_recomputed", False, "--rule is required to verify stored final analysis"))
        else:
            try:
                version = _rule_version(rule_path)
                if version == "v2":
                    analyze_experiment_v2(
                        db_path, experiment_id, rule_path,
                        stored["bootstrap_samples"], stored["analysis_seed"],
                    )
                else:
                    analyze_experiment(
                        db_path, experiment_id, rule_path,
                        stored["bootstrap_samples"], stored["analysis_seed"],
                    )
                checks.append(("final_analysis_recomputed", True, f"verdict={stored['verdict']}"))
            except (InvalidConfigError, AnalysisMismatchError) as exc:
                checks.append(("final_analysis_recomputed", False, str(exc)))

    ok = all(passed for _, passed, _ in checks)
    lines = [f"Verify {experiment_id}: {'PASS' if ok else 'FAIL'}"]
    for name, passed, detail in checks:
        lines.append(f"  [{'OK' if passed else 'FAIL'}] {name}: {detail}")
    return ok, "\n".join(lines) + "\n"


def sanitize_database(src_path: Path, out_path: Path, *, overwrite: bool = False) -> dict[str, object]:
    """Create a publication-safe derivative SQLite database without local paths or raw prompts."""
    src_path = src_path.resolve()
    out_path = out_path.resolve()
    if src_path == out_path:
        raise InvalidConfigError("--out must be distinct from --src")
    if not src_path.exists():
        raise InvalidConfigError(f"source database not found: {src_path}")
    if out_path.exists() and not overwrite:
        raise InvalidConfigError(f"output database already exists: {out_path}")

    with _connect_readonly(src_path) as conn:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise InvalidConfigError(f"source database failed integrity_check: {integrity}")
        leaks = conn.execute("SELECT COUNT(*) FROM runs WHERE secret_exposure IS NOT NULL AND secret_exposure != 0").fetchone()[0]
        if leaks:
            raise InvalidConfigError(f"refusing to sanitize database with {leaks} secret_exposure rows")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_path, out_path)
    with sqlite3.connect(out_path) as conn:
        conn.row_factory = sqlite3.Row
        for row in conn.execute("SELECT experiment_id, manifest_text FROM experiments").fetchall():
            scrubbed = _ABS_PATH_RE.sub("<REDACTED_PATH>", row["manifest_text"])
            conn.execute(
                "UPDATE experiments SET manifest_text=?, os='redacted' WHERE experiment_id=?",
                (scrubbed, row["experiment_id"]),
            )
        for row in conn.execute("SELECT run_id, agent_cmd FROM runs").fetchall():
            try:
                cmd_items = json.loads(row["agent_cmd"])
            except (TypeError, ValueError):
                cmd_items = None
            if isinstance(cmd_items, list):
                scrubbed_cmd = json.dumps([_ABS_PATH_RE.sub("<REDACTED_PATH>", str(item)) for item in cmd_items])
            else:
                scrubbed_cmd = _ABS_PATH_RE.sub("<REDACTED_PATH>", str(row["agent_cmd"] or "[]"))
            conn.execute(
                "UPDATE runs SET stdout_path='<REDACTED_PATH>', stderr_path='<REDACTED_PATH>', final_prompt=NULL, agent_cmd=? WHERE run_id=?",
                (scrubbed_cmd, row["run_id"]),
            )
        conn.commit()
    with sqlite3.connect(out_path) as conn:
        conn.execute("VACUUM")
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(f"sanitized database failed integrity check: {integrity}")

    return {
        "source": str(src_path),
        "source_sha256": _file_sha256(src_path),
        "output": str(out_path),
        "output_sha256": _file_sha256(out_path),
    }
