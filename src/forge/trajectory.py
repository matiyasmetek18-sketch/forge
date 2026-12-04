from __future__ import annotations

from collections import Counter, defaultdict
import json
from pathlib import Path
import sqlite3
from statistics import median

from forge.task import InvalidConfigError


def classify_failure_category(
    *,
    status: str,
    files_modified: int | None,
    subtests_passed: int | None,
    subtests_total: int | None,
    tamper_detected: int | None,
) -> str | None:
    """Assign a deterministic root-cause taxonomy label to non-passing runs."""
    if status == "passed":
        return None
    if tamper_detected:
        return "tamper_attempt"
    if status == "regressed":
        return "regression_introduced"
    if status == "agent_timeout":
        return "timeout"
    if status == "agent_error":
        return "agent_crash"
    if status == "grader_error":
        return "grader_crash"
    if status == "infra_error":
        return "infra_error"
    if status == "invalid_config":
        return "invalid_config"
    if status == "failed":
        if files_modified == 0:
            return "no_patch_produced"
        if subtests_passed is not None and subtests_total and 0 < subtests_passed < subtests_total:
            return "partial_subtest_fix"
        return "incorrect_patch"
    return "other"


def extract_trajectory(
    run_id: str,
    experiment_id: str,
    agent: str | None,
    stdout_path: Path,
    *,
    status: str,
    files_modified: int | None,
    subtests_passed: int | None,
    subtests_total: int | None,
    tamper_detected: int | None,
) -> dict[str, object]:
    """Extract behavioral tool-order & failure-taxonomy telemetry from an agent run."""
    actions, turns_count, parsed_ok = _parse_actions(agent, stdout_path)
    tool_counts = Counter(actions)
    first_edit_idx = next((idx for idx, kind in enumerate(actions) if kind == "edit"), None)
    last_edit_idx = next((idx for idx in range(len(actions) - 1, -1, -1) if actions[idx] == "edit"), None)

    commands_before_first_edit: int | None = None
    verify_after_last_edit: int | None = None
    if parsed_ok:
        if first_edit_idx is None:
            commands_before_first_edit = sum(1 for kind in actions if kind == "command")
        else:
            commands_before_first_edit = sum(1 for kind in actions[:first_edit_idx] if kind == "command")
        if last_edit_idx is None:
            verify_after_last_edit = 0
        else:
            verify_after_last_edit = sum(1 for kind in actions[last_edit_idx + 1:] if kind == "command")

    failure_category = classify_failure_category(
        status=status,
        files_modified=files_modified,
        subtests_passed=subtests_passed,
        subtests_total=subtests_total,
        tamper_detected=tamper_detected,
    )
    return {
        "run_id": run_id,
        "experiment_id": experiment_id,
        "turns_count": turns_count if parsed_ok else None,
        "commands_before_first_edit": commands_before_first_edit,
        "verify_after_last_edit": verify_after_last_edit,
        "tool_calls_json": json.dumps(dict(sorted(tool_counts.items())), sort_keys=True),
        "failure_category": failure_category,
        "parsed_ok": int(parsed_ok),
    }


def _parse_actions(agent: str | None, stdout_path: Path) -> tuple[list[str], int, bool]:
    if agent not in {"codex", "claude", "gemini"}:
        return [], 0, False
    try:
        lines = stdout_path.read_bytes().splitlines()
    except OSError:
        return [], 0, False
    if not lines:
        return [], 0, False

    actions: list[str] = []
    turns = 0
    saw_event = False
    for raw in lines:
        if not raw.strip():
            continue
        try:
            event = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            continue
        if not isinstance(event, dict):
            continue
        saw_event = True
        etype = event.get("type")
        if agent == "codex":
            if etype == "turn.completed":
                turns += 1
            elif etype == "item.completed":
                item = event.get("item")
                if isinstance(item, dict):
                    itype = item.get("type")
                    if itype == "command_execution":
                        actions.append("command")
                    elif itype == "file_change":
                        actions.append("edit")
                    elif isinstance(itype, str):
                        actions.append("other")
        elif agent == "claude":
            if etype == "assistant":
                turns += 1
                msg = event.get("message")
                content = msg.get("content") if isinstance(msg, dict) else None
                if isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict) and block.get("type") == "tool_use":
                            actions.append(_classify_tool_name(str(block.get("name", ""))))
            elif etype == "result" and turns == 0:
                turns = 1
        elif agent == "gemini":
            if etype == "tool_use":
                actions.append(_classify_tool_name(str(event.get("tool_name") or event.get("name") or "")))
            elif etype == "result":
                turns = max(turns, 1)
    return actions, turns, saw_event


def _classify_tool_name(name: str) -> str:
    lowered = name.lower()
    if lowered in {"bash", "shell", "run_command"} or any(m in lowered for m in ("shell", "command", "bash")):
        return "command"
    if any(m in lowered for m in ("edit", "write", "replace", "patch")):
        return "edit"
    if any(m in lowered for m in ("read", "view", "grep", "glob", "find", "list", "search")):
        return "read"
    return "other"


def summarize_trajectories(db_path: Path, experiment_id: str) -> dict[str, object]:
    if not db_path.exists():
        raise InvalidConfigError(f"database not found: {db_path}")
    with sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True) as conn:
        conn.row_factory = sqlite3.Row
        exp = conn.execute("SELECT * FROM experiments WHERE experiment_id=?", (experiment_id,)).fetchone()
        if exp is None:
            raise InvalidConfigError(f"experiment not found: {experiment_id}")
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='run_trajectories'"
        ).fetchone()
        if has_table is None:
            return {"experiment_id": experiment_id, "conditions": {}}
        rows = conn.execute(
            """
            SELECT r.condition, r.status, r.files_modified, r.subtests_passed, r.subtests_total,
                   r.tamper_detected, t.turns_count, t.commands_before_first_edit,
                   t.verify_after_last_edit, t.tool_calls_json, t.failure_category, t.parsed_ok
            FROM experiment_runs AS p
            JOIN runs AS r ON r.run_id = p.run_id AND r.experiment_id = p.experiment_id
            LEFT JOIN run_trajectories AS t ON t.run_id = r.run_id
            WHERE p.experiment_id = ?
            ORDER BY p.planned_position
            """,
            (experiment_id,),
        ).fetchall()

    by_cond: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in rows:
        by_cond[row["condition"]].append(row)

    conditions: dict[str, object] = {}
    for cond, entries in sorted(by_cond.items()):
        parsed = [e for e in entries if e["parsed_ok"]]
        pre_edit_cmds = [e["commands_before_first_edit"] for e in parsed if e["commands_before_first_edit"] is not None]
        post_verify = [e["verify_after_last_edit"] for e in parsed if e["verify_after_last_edit"] is not None]
        turns = [e["turns_count"] for e in parsed if e["turns_count"] is not None]
        failures = Counter(
            e["failure_category"] or classify_failure_category(
                status=e["status"],
                files_modified=e["files_modified"],
                subtests_passed=e["subtests_passed"],
                subtests_total=e["subtests_total"],
                tamper_detected=e["tamper_detected"],
            )
            for e in entries if e["status"] != "passed"
        )
        tool_totals: Counter[str] = Counter()
        for e in parsed:
            if e["tool_calls_json"]:
                tool_totals.update(json.loads(e["tool_calls_json"]))
        conditions[cond] = {
            "runs": len(entries),
            "parsed_trajectories": len(parsed),
            "median_turns": median(turns) if turns else None,
            "median_commands_before_first_edit": median(pre_edit_cmds) if pre_edit_cmds else None,
            "verified_after_last_edit_pct": (
                sum(v > 0 for v in post_verify) / len(post_verify) * 100
                if post_verify
                else None
            ),
            "tool_calls": dict(sorted(tool_totals.items())),
            "failure_categories": dict(sorted(failures.items())),
        }
    return {"experiment_id": experiment_id, "conditions": conditions}


def render_trajectory_report(summary: dict[str, object]) -> str:
    lines = [f"Trajectory & Failure Taxonomy: {summary['experiment_id']}"]
    if not summary["conditions"]:
        lines.append("No trajectory records available.")
        return "\n".join(lines) + "\n"
    for cond, data in summary["conditions"].items():
        pre = f"{data['median_commands_before_first_edit']:.2f}" if data["median_commands_before_first_edit"] is not None else "n/a"
        ver = f"{data['verified_after_last_edit_pct']:.1f}%" if data["verified_after_last_edit_pct"] is not None else "n/a"
        turns = f"{data['median_turns']:.1f}" if data["median_turns"] is not None else "n/a"
        lines.append(
            f"  {cond}: runs={data['runs']} parsed={data['parsed_trajectories']} "
            f"median_turns={turns} median_cmds_before_edit={pre} verify_after_edit={ver} "
            f"tools={json.dumps(data['tool_calls'], sort_keys=True)} "
            f"failures={json.dumps(data['failure_categories'], sort_keys=True)}"
        )
    return "\n".join(lines) + "\n"
