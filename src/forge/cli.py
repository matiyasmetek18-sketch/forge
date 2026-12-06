from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from forge import __version__
from forge.analysis import AnalysisMismatchError, analyze_experiment, render_report
from forge.analysis_v2 import analyze_experiment_v2, render_report_v2
from forge.audit import (
    experiment_status,
    experiment_status_data,
    inspect_runs,
    sanitize_database,
    verify_experiment,
)
from forge.compare import compare_arms, render_comparison
from forge.doctor import doctor_report_data, run_doctor
from forge.experiment import load_manifest
from forge.exporter import export_runs
from forge.freeze import _rule_version, record_freeze
from forge.html_report import render_html_dashboard
from forge.power import render_power_report, simulate_power
from forge.quickstart import main as run_quickstart_cli
from forge.runner import RunOnceRequest, run_once
from forge.scaffolding import lint_skills, lint_tasks, scaffold_task
from forge.scheduler import CredentialError, run_experiment
from forge.task import InvalidConfigError
from forge.trajectory import render_trajectory_report, summarize_trajectories
from forge.validation import validate_task
from forge.web_ui import serve_ui


WORKFLOW_GUIDE = """Typical evaluation workflow:
  0. Zero-key demo:    forge quickstart [--out-dir <dir>]
  1. Author & check:   forge doctor [--manifest <manifest.toml>] [--db <db.sqlite>] [--json]
                       forge new-task <dir> --task-id <id> --family <family>
                       forge lint-tasks <tasks...>
                       forge lint-skill <skill.md> [--tasks <tasks...>]
                       forge validate-task <task.toml> --db <db.sqlite>
  2. Plan & freeze:    forge run-experiment <manifest.toml> --plan-only
                       forge freeze <manifest.toml> --db <db.sqlite> --rule <rule.toml>
  3. Execute:          forge run-experiment <manifest.toml> [--workers 4]
  4. Inspect & verify: forge status --db <db.sqlite> [--json]
                       forge inspect --db <db.sqlite> --experiment-id <id> [--failures-only]
                       forge trajectories --db <db.sqlite> --experiment-id <id>
                       forge verify --db <db.sqlite> --experiment-id <id> [--rule <rule.toml>]
  5. Analyze & browse: forge analyze --db <db.sqlite> --experiment-id <id> [--v2] [--rule <rule.toml>] [--fail-on reject|not-promote]
                       forge export --db <db.sqlite> --experiment-id <id> --format csv --out runs.csv
                       forge report-html --db <db.sqlite> --experiment-id <id> --out report.html
                       forge ui --db <db.sqlite>
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="forge",
        description="Controlled, evidence-driven evaluation system for coding-agent procedural skills.",
        epilog=WORKFLOW_GUIDE,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    run_parser = subparsers.add_parser("run-once", help="Run a single isolated task trial")
    run_parser.add_argument("task")
    run_parser.add_argument("--condition", required=True)
    run_parser.add_argument("--trial", type=int, required=True)
    run_parser.add_argument("--seed", type=int, required=True)
    run_parser.add_argument("--experiment-id", required=True)
    run_parser.add_argument("--db", required=True)
    run_parser.add_argument("--skill")
    run_parser.add_argument("--skill-id")
    agent_group = run_parser.add_mutually_exclusive_group(required=True)
    agent_group.add_argument("--agent-cmd", nargs="+")
    agent_group.add_argument("--agent", choices=["codex", "claude", "gemini"])
    run_parser.add_argument("--model")
    run_parser.add_argument("--reasoning-effort")
    run_parser.add_argument("--codex-bin", default="codex")
    run_parser.add_argument("--codex-auth")
    run_parser.add_argument("--agent-bin")
    run_parser.add_argument("--agent-auth")

    validate_parser = subparsers.add_parser("validate-task", help="Validate base failure, reference pass, and hiding")
    validate_parser.add_argument("task")
    validate_parser.add_argument("--db", required=True)
    validate_parser.add_argument("--repeats", type=int, default=3)

    experiment_parser = subparsers.add_parser("run-experiment", help="Plan, run, or resume an experiment manifest")
    experiment_parser.add_argument("manifest")
    experiment_parser.add_argument("--plan-only", action="store_true")
    experiment_parser.add_argument("--limit", type=int)
    experiment_parser.add_argument("--workers", type=int, default=1)

    freeze_parser = subparsers.add_parser("freeze", help="Freeze manifest, benchmark, skill, rule, and code hashes")
    freeze_parser.add_argument("manifest")
    freeze_parser.add_argument("--db", required=True)
    freeze_parser.add_argument("--rule")

    analyze_parser = subparsers.add_parser("analyze", help="Compute task-clustered effect, CIs, guardrails, and verdict")
    analyze_parser.add_argument("--db", required=True)
    analyze_parser.add_argument("--experiment-id", required=True)
    analyze_parser.add_argument("--rule")
    analyze_parser.add_argument("--out")
    analyze_parser.add_argument("--json-out")
    analyze_parser.add_argument("--v2", action="store_true")
    analyze_parser.add_argument("--baseline-condition", default="baseline")
    analyze_parser.add_argument("--treatment-condition", default="skill")
    analyze_parser.add_argument("--bootstrap-samples", type=int, default=10000)
    analyze_parser.add_argument("--analysis-seed", type=int, default=12345)
    analyze_parser.add_argument(
        "--fail-on",
        choices=["never", "reject", "not-promote"],
        default="never",
        help="Return exit code 1 when verdict fails a CI quality gate",
    )

    status_parser = subparsers.add_parser("status", help="Show experiment progress, spend, and status counts")
    status_parser.add_argument("--db", required=True)
    status_parser.add_argument("--experiment-id")
    status_parser.add_argument("--json", action="store_true")

    inspect_parser = subparsers.add_parser("inspect", help="Inspect per-run outcomes, subtests, regressions, and churn")
    inspect_parser.add_argument("--db", required=True)
    inspect_parser.add_argument("--experiment-id", required=True)
    inspect_parser.add_argument("--task")
    inspect_parser.add_argument("--failures-only", action="store_true")

    verify_parser = subparsers.add_parser("verify", help="Verify DB integrity, isolation parity, freeze, and analysis")
    verify_parser.add_argument("--db", required=True)
    verify_parser.add_argument("--experiment-id", required=True)
    verify_parser.add_argument("--rule")

    sanitize_parser = subparsers.add_parser("sanitize-db", help="Export a publication-safe SQLite derivative without local paths")
    sanitize_parser.add_argument("--src", required=True)
    sanitize_parser.add_argument("--out", required=True)
    sanitize_parser.add_argument("--overwrite", action="store_true")

    traj_parser = subparsers.add_parser("trajectories", help="Summarize tool-order discipline and failure categories")
    traj_parser.add_argument("--db", required=True)
    traj_parser.add_argument("--experiment-id", required=True)
    traj_parser.add_argument("--json-out")

    compare_parser = subparsers.add_parser("compare", help="Compare any two arms or experiments pairwise")
    compare_parser.add_argument("--db-a", required=True)
    compare_parser.add_argument("--exp-a", required=True)
    compare_parser.add_argument("--cond-a", required=True)
    compare_parser.add_argument("--db-b")
    compare_parser.add_argument("--exp-b")
    compare_parser.add_argument("--cond-b", required=True)
    compare_parser.add_argument("--out")
    compare_parser.add_argument("--json-out")
    compare_parser.add_argument("--bootstrap-samples", type=int, default=5000)
    compare_parser.add_argument("--seed", type=int, default=12345)

    power_parser = subparsers.add_parser("power", help="Simulate statistical power, saturation risk, and token cost")
    power_parser.add_argument("--tasks", type=int, required=True)
    power_parser.add_argument("--trials", type=int, required=True)
    power_parser.add_argument("--effect-pp", type=float, required=True)
    power_parser.add_argument("--min-effect-pp", type=float, default=3.0)
    power_parser.add_argument("--baseline-rate", type=float, default=0.5)
    power_parser.add_argument("--task-spread", type=float, default=0.2)
    power_parser.add_argument("--simulations", type=int, default=300)
    power_parser.add_argument("--bootstrap-samples", type=int, default=300)
    power_parser.add_argument("--seed", type=int, default=12345)
    power_parser.add_argument("--db")
    power_parser.add_argument("--experiment-id")
    power_parser.add_argument("--tokens-per-run", type=float)
    power_parser.add_argument("--json-out")

    html_parser = subparsers.add_parser("report-html", help="Export a navigable self-contained HTML dashboard")
    html_parser.add_argument("--db", required=True)
    html_parser.add_argument("--experiment-id", required=True)
    html_parser.add_argument("--out", required=True)
    html_parser.add_argument("--rule")
    html_parser.add_argument("--baseline-condition", default="baseline")
    html_parser.add_argument("--treatment-condition", default="skill")
    html_parser.add_argument("--bootstrap-samples", type=int, default=2000)
    html_parser.add_argument("--analysis-seed", type=int, default=12345)

    ui_parser = subparsers.add_parser("ui", help="Launch the local interactive Forge Navigator web UI")
    ui_parser.add_argument("--db", required=True)
    ui_parser.add_argument("--experiment-id")
    ui_parser.add_argument("--rule")
    ui_parser.add_argument("--host", default="127.0.0.1")
    ui_parser.add_argument("--port", type=int, default=8765)
    ui_parser.add_argument("--no-open", action="store_true")

    lint_parser = subparsers.add_parser("lint-tasks", help="Check tasks for unprotected tests and prompt leakage")
    lint_parser.add_argument("tasks", nargs="+")

    scaffold_parser = subparsers.add_parser("new-task", help="Scaffold a new multi-module debugging task case")
    scaffold_parser.add_argument("dir")
    scaffold_parser.add_argument("--task-id", required=True)
    scaffold_parser.add_argument("--family", required=True)
    scaffold_parser.add_argument("--phase", default="pilot")

    doctor_parser = subparsers.add_parser("doctor", help="Check Python, Git, SQLite, auth, and optional manifest/DB readiness")
    doctor_parser.add_argument("--manifest")
    doctor_parser.add_argument("--db")
    doctor_parser.add_argument("--json", action="store_true")

    quickstart_parser = subparsers.add_parser("quickstart", help="Run a self-contained zero-API-key end-to-end demo")
    quickstart_parser.add_argument("--out-dir", help="Keep generated DB, CSV, and HTML dashboard in this directory")

    export_parser = subparsers.add_parser("export", help="Export tidy run-level dataset as CSV or JSONL")
    export_parser.add_argument("--db", required=True)
    export_parser.add_argument("--experiment-id", required=True)
    export_parser.add_argument("--format", choices=["csv", "jsonl"], default="csv")
    export_parser.add_argument("--out", required=True)
    export_parser.add_argument("--sanitize", action="store_true")

    lint_skill_parser = subparsers.add_parser("lint-skill", help="Check skill files for encoding, token budget, and task leakage")
    lint_skill_parser.add_argument("skills", nargs="+")
    lint_skill_parser.add_argument("--tasks", nargs="+")
    lint_skill_parser.add_argument("--max-tokens-warn", type=int, default=1200)

    args = parser.parse_args(argv)
    if args.command == "analyze":
        try:
            rule_path = Path(args.rule) if args.rule is not None else None
            custom_arms = args.baseline_condition != "baseline" or args.treatment_condition != "skill"
            use_v2 = args.v2 or custom_arms or (_rule_version(rule_path) == "v2")
            if use_v2:
                report = analyze_experiment_v2(
                    Path(args.db), args.experiment_id, rule_path,
                    args.bootstrap_samples, args.analysis_seed,
                    baseline_condition=args.baseline_condition,
                    treatment_condition=args.treatment_condition,
                )
                markdown_text = render_report_v2(report, markdown=True)
                plain_text = render_report_v2(report)
            else:
                report = analyze_experiment(
                    Path(args.db), args.experiment_id, rule_path,
                    args.bootstrap_samples, args.analysis_seed,
                )
                markdown_text = render_report(report, markdown=True)
                plain_text = render_report(report)
            if args.out is not None:
                Path(args.out).write_text(markdown_text, encoding="utf-8")
            if args.json_out is not None:
                Path(args.json_out).write_text(
                    json.dumps(report, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
            print(plain_text, end="")
            verdict = str(report.get("verdict", ""))
            if args.fail_on == "reject" and verdict == "REJECT":
                return 1
            if args.fail_on == "not-promote" and verdict != "PROMOTE":
                return 1
            return 0
        except (InvalidConfigError, AnalysisMismatchError) as exc:
            print(f"analysis_error: {exc}")
            return 2
    if args.command == "status":
        try:
            if args.json:
                data = experiment_status_data(Path(args.db), args.experiment_id)
                print(json.dumps({"experiments": data}, indent=2, sort_keys=True))
            else:
                print(experiment_status(Path(args.db), args.experiment_id), end="")
            return 0
        except InvalidConfigError as exc:
            print(f"status_error: {exc}")
            return 2
    if args.command == "inspect":
        try:
            print(
                inspect_runs(
                    Path(args.db), args.experiment_id,
                    task_id=args.task, failures_only=args.failures_only,
                ),
                end="",
            )
            return 0
        except InvalidConfigError as exc:
            print(f"inspect_error: {exc}")
            return 2
    if args.command == "verify":
        try:
            ok, output = verify_experiment(
                Path(args.db), args.experiment_id,
                Path(args.rule) if args.rule is not None else None,
            )
            print(output, end="")
            return 0 if ok else 1
        except InvalidConfigError as exc:
            print(f"verify_error: {exc}")
            return 2
    if args.command == "sanitize-db":
        try:
            summary = sanitize_database(Path(args.src), Path(args.out), overwrite=args.overwrite)
            print(json.dumps(summary, sort_keys=True))
            return 0
        except InvalidConfigError as exc:
            print(f"sanitize_error: {exc}")
            return 2
    if args.command == "trajectories":
        try:
            summary = summarize_trajectories(Path(args.db), args.experiment_id)
            if args.json_out is not None:
                Path(args.json_out).write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            print(render_trajectory_report(summary), end="")
            return 0
        except InvalidConfigError as exc:
            print(f"trajectories_error: {exc}")
            return 2
    if args.command == "compare":
        try:
            db_a = Path(args.db_a)
            db_b = Path(args.db_b) if args.db_b is not None else db_a
            exp_b = args.exp_b if args.exp_b is not None else args.exp_a
            report = compare_arms(
                db_a, args.exp_a, args.cond_a, db_b, exp_b, args.cond_b,
                bootstrap_samples=args.bootstrap_samples, seed=args.seed,
            )
            if args.out is not None:
                Path(args.out).write_text(render_comparison(report, markdown=True), encoding="utf-8")
            if args.json_out is not None:
                Path(args.json_out).write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            print(render_comparison(report), end="")
            return 0
        except InvalidConfigError as exc:
            print(f"compare_error: {exc}")
            return 2
    if args.command == "power":
        try:
            result = simulate_power(
                tasks=args.tasks,
                trials=args.trials,
                effect_pp=args.effect_pp,
                min_effect_pp=args.min_effect_pp,
                baseline_rate=args.baseline_rate,
                task_spread=args.task_spread,
                simulations=args.simulations,
                bootstrap_samples=args.bootstrap_samples,
                seed=args.seed,
                db_path=Path(args.db) if args.db is not None else None,
                experiment_id=args.experiment_id,
                tokens_per_run=args.tokens_per_run,
            )
            if args.json_out is not None:
                Path(args.json_out).write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            print(render_power_report(result), end="")
            return 0
        except InvalidConfigError as exc:
            print(f"power_error: {exc}")
            return 2
    if args.command == "report-html":
        try:
            html_text = render_html_dashboard(
                Path(args.db),
                args.experiment_id,
                Path(args.rule) if args.rule is not None else None,
                bootstrap_samples=args.bootstrap_samples,
                analysis_seed=args.analysis_seed,
                baseline_condition=args.baseline_condition,
                treatment_condition=args.treatment_condition,
            )
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(html_text, encoding="utf-8")
            print(f"wrote {out_path}")
            return 0
        except InvalidConfigError as exc:
            print(f"report_html_error: {exc}")
            return 2
    if args.command == "ui":
        try:
            serve_ui(
                Path(args.db),
                experiment_id=args.experiment_id,
                rule_path=Path(args.rule) if args.rule is not None else None,
                host=args.host,
                port=args.port,
                open_browser=not args.no_open,
            )
            return 0
        except InvalidConfigError as exc:
            print(f"ui_error: {exc}")
            return 2
    if args.command == "lint-tasks":
        ok, output = lint_tasks([Path(p) for p in args.tasks])
        print(output, end="")
        return 0 if ok else 1
    if args.command == "new-task":
        try:
            created = scaffold_task(Path(args.dir), task_id=args.task_id, family=args.family, phase=args.phase)
            print(f"created {created}")
            return 0
        except InvalidConfigError as exc:
            print(f"new_task_error: {exc}")
            return 2
    if args.command == "doctor":
        try:
            m_path = Path(args.manifest) if args.manifest is not None else None
            d_path = Path(args.db) if args.db is not None else None
            if args.json:
                report = doctor_report_data(manifest_path=m_path, db_path=d_path)
                print(json.dumps(report, indent=2, sort_keys=True))
                return 0 if report["ok"] else 1
            ok, output = run_doctor(manifest_path=m_path, db_path=d_path)
            print(output, end="")
            return 0 if ok else 1
        except InvalidConfigError as exc:
            print(f"doctor_error: {exc}")
            return 2
    if args.command == "quickstart":
        qs_argv = ["--out-dir", args.out_dir] if args.out_dir is not None else []
        return run_quickstart_cli(qs_argv)
    if args.command == "export":
        try:
            summary = export_runs(
                Path(args.db),
                args.experiment_id,
                args.format,
                Path(args.out),
                sanitize=args.sanitize,
            )
            print(json.dumps(summary, sort_keys=True))
            return 0
        except InvalidConfigError as exc:
            print(f"export_error: {exc}")
            return 2
    if args.command == "lint-skill":
        try:
            ok, output = lint_skills(
                [Path(p) for p in args.skills],
                task_paths=[Path(p) for p in args.tasks] if args.tasks else None,
                max_tokens_warn=args.max_tokens_warn,
            )
            print(output, end="")
            return 0 if ok else 1
        except InvalidConfigError as exc:
            print(f"lint_skill_error: {exc}")
            return 2
    if args.command == "validate-task":
        ok, message = validate_task(Path(args.task), Path(args.db), args.repeats)
        print(f"{message} {args.task}")
        return 0 if ok else 1
    if args.command == "run-experiment":
        try:
            manifest = load_manifest(Path(args.manifest))
            run_experiment(manifest, limit=args.limit, plan_only=args.plan_only, workers=args.workers)
        except InvalidConfigError as exc:
            print(f"invalid_config: {exc}")
            return 2
        except CredentialError as exc:
            print(f"credential_error: {exc}")
            return 1
        return 0
    if args.command == "freeze":
        try:
            manifest = load_manifest(Path(args.manifest))
            record_freeze(manifest, Path(args.db), Path(args.rule) if args.rule is not None else None)
        except InvalidConfigError as exc:
            print(f"invalid_config: {exc}")
            return 2
        print(f"frozen {manifest.experiment_id}")
        return 0
    if args.command == "run-once":
        result = run_once(
            RunOnceRequest(
                task_path=Path(args.task),
                condition=args.condition,
                trial=args.trial,
                seed=args.seed,
                experiment_id=args.experiment_id,
                db_path=Path(args.db),
                agent_cmd=args.agent_cmd or [],
                skill_path=Path(args.skill) if args.skill is not None else None,
                skill_id=args.skill_id,
                agent=args.agent,
                model=args.model,
                reasoning_effort=args.reasoning_effort,
                codex_bin=args.codex_bin,
                codex_auth=Path(args.codex_auth) if args.codex_auth is not None else None,
                agent_bin=args.agent_bin,
                agent_auth=Path(args.agent_auth) if args.agent_auth is not None else None,
            )
        )
        print(f"{result.run_id} {result.status}")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
