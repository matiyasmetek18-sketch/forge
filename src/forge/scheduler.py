from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path
import json
import random
import sqlite3
import threading

from forge.adapters import detect_credential_failure, resolve_auth_source
from forge.codex_adapter import auth_source
from forge.db import _ensure_schema
from forge.experiment import Manifest, load_manifest, register_experiment
from forge.freeze import require_freeze
from forge.runner import RunOnceRequest, run_once
from forge.task import InvalidConfigError, load_task


class CredentialError(Exception):
    """Managed agent authentication needs user attention."""


def preflight(manifest: Manifest) -> None:
    needed: list[str] = []
    with sqlite3.connect(manifest.db_path, timeout=30.0) as conn:
        _ensure_schema(conn)
        for path, fingerprint in zip(manifest.tasks, manifest.task_hashes):
            task = load_task(path)
            valid = conn.execute(
                "SELECT 1 FROM task_validations WHERE task_id=? AND task_hash=? AND overall_ok=1 LIMIT 1",
                (task.task_id, fingerprint),
            ).fetchone()
            if valid is None:
                needed.append(task.task_id)
    if needed:
        raise InvalidConfigError("tasks need validating: " + ", ".join(needed))


def planned_runs(manifest: Manifest) -> list[tuple[str, str, int, int, int]]:
    rng = random.Random(manifest.seed)
    tasks = [load_task(path).task_id for path in manifest.tasks]
    by_condition: dict[str, list[tuple[str, str, int]]] = {}
    for condition in manifest.conditions:
        entries = [(task_id, condition, trial) for task_id in tasks for trial in range(1, manifest.trials_per_condition + 1)]
        rng.shuffle(entries)
        by_condition[condition] = entries
    order = list(manifest.conditions)
    rng.shuffle(order)
    plan: list[tuple[str, str, int, int, int]] = []
    while any(by_condition.values()):
        for condition in order:
            if by_condition[condition]:
                task_id, _, trial = by_condition[condition].pop()
                plan.append((task_id, condition, trial, len(plan), rng.getrandbits(63)))
    return plan


def persist_plan(manifest: Manifest) -> None:
    expected = planned_runs(manifest)
    try:
        with sqlite3.connect(manifest.db_path, timeout=30.0) as conn:
            conn.execute("BEGIN IMMEDIATE")
            _ensure_schema(conn)
            existing = conn.execute(
                "SELECT task_id, condition, trial, planned_position, run_seed FROM experiment_runs WHERE experiment_id=? ORDER BY planned_position",
                (manifest.experiment_id,),
            ).fetchall()
            if existing:
                if existing != expected:
                    raise InvalidConfigError("stored plan differs from manifest and seed")
                return
            conn.executemany(
                "INSERT INTO experiment_runs (experiment_id, task_id, condition, trial, planned_position, run_seed) VALUES (?, ?, ?, ?, ?, ?)",
                [(manifest.experiment_id, *entry) for entry in expected],
            )
    except sqlite3.Error as exc:
        raise RuntimeError(f"DB failure: {exc}") from exc


def _rows(manifest: Manifest) -> list[sqlite3.Row]:
    with sqlite3.connect(manifest.db_path, timeout=30.0) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM experiment_runs WHERE experiment_id=? ORDER BY planned_position",
            (manifest.experiment_id,),
        ).fetchall()
    return rows


def _reconcile(manifest: Manifest) -> None:
    with sqlite3.connect(manifest.db_path, timeout=30.0) as conn:
        conn.execute("BEGIN IMMEDIATE")
        for row in _rows(manifest):
            attempts = conn.execute(
                "SELECT run_id FROM runs WHERE experiment_id=? AND task_id=? AND condition=? AND trial=? AND seed=? ORDER BY start_time, run_id",
                (manifest.experiment_id, row["task_id"], row["condition"], row["trial"], row["run_seed"]),
            ).fetchall()
            if len(attempts) > row["attempts"]:
                conn.execute(
                    "UPDATE experiment_runs SET attempts=?, run_id=? WHERE experiment_id=? AND task_id=? AND condition=? AND trial=?",
                    (len(attempts), attempts[-1][0], manifest.experiment_id, row["task_id"], row["condition"], row["trial"]),
                )


def _last_status(manifest: Manifest, row: sqlite3.Row) -> str | None:
    if row["run_id"] is None:
        return None
    with sqlite3.connect(manifest.db_path, timeout=30.0) as conn:
        result = conn.execute("SELECT status FROM runs WHERE run_id=?", (row["run_id"],)).fetchone()
    return result[0] if result else None


def _spent(manifest: Manifest) -> tuple[int, int, float]:
    with sqlite3.connect(manifest.db_path, timeout=30.0) as conn:
        count, tokens, wall = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0)), 0), COALESCE(SUM(COALESCE(wall_seconds, 0.0)), 0.0) FROM runs WHERE experiment_id=?",
            (manifest.experiment_id,),
        ).fetchone()
    return count, tokens, float(wall or 0.0)


def _link(manifest: Manifest, row: sqlite3.Row, run_id: str) -> None:
    with sqlite3.connect(manifest.db_path, timeout=30.0) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE experiment_runs SET run_id=?, attempts=attempts+1 WHERE experiment_id=? AND task_id=? AND condition=? AND trial=?",
            (run_id, manifest.experiment_id, row["task_id"], row["condition"], row["trial"]),
        )


def _credential_failed(manifest: Manifest, run_id: str) -> bool:
    if manifest.agent == "cmd":
        return False
    with sqlite3.connect(manifest.db_path, timeout=30.0) as conn:
        record = conn.execute("SELECT status, stderr_path FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if record is None or record[0] != "agent_error":
        return False
    return detect_credential_failure(manifest.agent, Path(record[1]))


def _require_unchanged_inputs(manifest: Manifest) -> None:
    current = load_manifest(manifest.path)
    if (current.sha256, current.benchmark_hash, current.skill_sha256, current.agent_version) != (
        manifest.sha256, manifest.benchmark_hash, manifest.skill_sha256, manifest.agent_version,
    ):
        raise InvalidConfigError("experiment inputs changed after planning")


def _check_auth(manifest: Manifest) -> None:
    if manifest.agent in {"codex", "claude", "gemini"}:
        auth_path = (
            auth_source(manifest.codex_auth)
            if manifest.agent == "codex"
            else resolve_auth_source(manifest.agent, manifest.agent_auth)
        )
        try:
            auth = json.loads(auth_path.read_bytes())
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            raise CredentialError(f"{manifest.agent} auth file is unavailable or invalid") from exc
        if not isinstance(auth, dict) or not auth:
            raise CredentialError(f"{manifest.agent} auth file is unavailable or invalid")


def _build_request(manifest: Manifest, by_task: dict[str, Path], row: sqlite3.Row) -> RunOnceRequest:
    skill_path, skill_id = manifest.skill_for(row["condition"])
    return RunOnceRequest(
        task_path=by_task[row["task_id"]],
        condition=row["condition"],
        trial=row["trial"],
        seed=row["run_seed"],
        experiment_id=manifest.experiment_id,
        db_path=manifest.db_path,
        agent_cmd=list(manifest.argv),
        skill_path=skill_path,
        skill_id=skill_id,
        agent=manifest.agent if manifest.agent != "cmd" else None,
        model=manifest.model,
        reasoning_effort=manifest.reasoning_effort,
        codex_bin=manifest.codex_bin,
        codex_auth=manifest.codex_auth,
        agent_bin=manifest.agent_bin,
        agent_auth=manifest.agent_auth,
    )


def run_experiment(
    manifest: Manifest,
    *,
    limit: int | None = None,
    plan_only: bool = False,
    workers: int = 1,
) -> None:
    if limit is not None and limit < 1:
        raise InvalidConfigError("--limit must be greater than zero")
    if workers < 1:
        raise InvalidConfigError("--workers must be greater than zero")
    require_freeze(manifest)
    preflight(manifest)
    _require_unchanged_inputs(manifest)
    register_experiment(manifest)
    persist_plan(manifest)
    _reconcile(manifest)
    rows = _rows(manifest)
    if plan_only:
        for row in rows:
            print(f"{row['planned_position']:>3} {row['task_id']} {row['condition']} trial={row['trial']} seed={row['run_seed']}")
        return

    by_task = {load_task(path).task_id: path for path in manifest.tasks}
    if workers == 1:
        _run_sequential(manifest, by_task, rows, limit=limit)
    else:
        _run_parallel(manifest, by_task, rows, limit=limit, workers=workers)
    _print_summary(manifest)


def _run_sequential(
    manifest: Manifest,
    by_task: dict[str, Path],
    rows: list[sqlite3.Row],
    *,
    limit: int | None,
) -> None:
    executed = 0
    stop_reason = None
    for original in rows:
        while True:
            row = next(item for item in _rows(manifest) if item["planned_position"] == original["planned_position"])
            prior = _last_status(manifest, row)
            if prior is not None and (prior != "infra_error" or row["attempts"] >= 2):
                break
            if limit is not None and executed >= limit:
                stop_reason = "limit reached"
                break
            count, tokens, wall_spent = _spent(manifest)
            if count >= manifest.max_total_runs:
                stop_reason = "max_total_runs reached"
                break
            if tokens >= manifest.max_total_tokens:
                stop_reason = "max_total_tokens reached"
                break
            if manifest.max_wall_seconds is not None and wall_spent >= manifest.max_wall_seconds:
                stop_reason = "max_wall_seconds reached"
                break
            _require_unchanged_inputs(manifest)
            _check_auth(manifest)
            result = run_once(_build_request(manifest, by_task, row))
            _link(manifest, row, result.run_id)
            executed += 1
            print(f"{row['planned_position'] + 1}/{len(rows)} {row['task_id']} {row['condition']} trial={row['trial']} {result.status}")
            if _credential_failed(manifest, result.run_id):
                raise CredentialError(f"{manifest.agent} authentication failed")
            if result.status != "infra_error":
                break
        if stop_reason:
            break
    if stop_reason:
        print(f"stopped: {stop_reason}; resume with run-experiment {manifest.path}")


def _run_parallel(
    manifest: Manifest,
    by_task: dict[str, Path],
    rows: list[sqlite3.Row],
    *,
    limit: int | None,
    workers: int,
) -> None:
    lock = threading.Lock()
    initial_count, _, _ = _spent(manifest)
    dispatched = 0
    stop_reason: str | None = None
    queue: list[sqlite3.Row] = []
    for row in rows:
        prior = _last_status(manifest, row)
        if prior is None or (prior == "infra_error" and row["attempts"] < 2):
            queue.append(row)

    in_flight: dict[Future, sqlite3.Row] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        while queue or in_flight:
            while queue and len(in_flight) < workers:
                if limit is not None and dispatched >= limit:
                    stop_reason = "limit reached"
                    queue.clear()
                    break
                _, tokens, wall_spent = _spent(manifest)
                if initial_count + dispatched >= manifest.max_total_runs:
                    stop_reason = "max_total_runs reached"
                    queue.clear()
                    break
                if tokens >= manifest.max_total_tokens:
                    stop_reason = "max_total_tokens reached"
                    queue.clear()
                    break
                if manifest.max_wall_seconds is not None and wall_spent >= manifest.max_wall_seconds:
                    stop_reason = "max_wall_seconds reached"
                    queue.clear()
                    break
                _require_unchanged_inputs(manifest)
                _check_auth(manifest)
                row = queue.pop(0)
                fut = pool.submit(run_once, _build_request(manifest, by_task, row))
                in_flight[fut] = row
                dispatched += 1

            if not in_flight:
                break
            done, _ = wait(in_flight, return_when=FIRST_COMPLETED)
            for fut in done:
                row = in_flight.pop(fut)
                result = fut.result()
                with lock:
                    _link(manifest, row, result.run_id)
                print(f"{row['planned_position'] + 1}/{len(rows)} {row['task_id']} {row['condition']} trial={row['trial']} {result.status}")
                if _credential_failed(manifest, result.run_id):
                    queue.clear()
                    raise CredentialError(f"{manifest.agent} authentication failed")
                if result.status == "infra_error":
                    refreshed = next(item for item in _rows(manifest) if item["planned_position"] == row["planned_position"])
                    if refreshed["attempts"] < 2:
                        queue.insert(0, refreshed)

    if stop_reason:
        print(f"stopped: {stop_reason}; resume with run-experiment {manifest.path}")


def _print_summary(manifest: Manifest) -> None:
    print("condition runs passed failed errors input_tokens output_tokens")
    with sqlite3.connect(manifest.db_path, timeout=30.0) as conn:
        for condition in manifest.conditions:
            row = conn.execute(
                """
                SELECT COUNT(*), SUM(CASE WHEN status='passed' THEN 1 ELSE 0 END),
                       SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END),
                       SUM(CASE WHEN status NOT IN ('passed','failed') THEN 1 ELSE 0 END),
                       COALESCE(SUM(input_tokens),0), COALESCE(SUM(output_tokens),0)
                FROM runs WHERE experiment_id=? AND condition=?
                """,
                (manifest.experiment_id, condition),
            ).fetchone()
            print(condition, *(value or 0 for value in row))
