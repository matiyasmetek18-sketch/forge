# Forge V2 Changes

This document records everything added and modified to deepen Forge from its
frozen `v1.0.0` baseline into `2.0.0`, while preserving full backward
compatibility with V1 frozen artifacts, promotion rules (`rule_version = "v1"`),
and recorded databases such as `benchmarks/final/generated/final.sqlite`.

## Summary Of Capabilities Added

1. **Dual-phase regression grading**: Tasks can specify `regression_cmd` and
   `regression_paths` in addition to target `grader_cmd` and `grader_paths`.
   Patches that fix target tests while breaking pre-existing regression tests
   are classified as `regressed`.
2. **Subtest partial credit & patch quality telemetry**: Grader stdout/stderr
   are parsed for subtest pass/total counts (`unittest`, `pytest`, and
   `FORGE_GRADE_JSON:`), and post-restoration source diffs record
   `files_modified`, `lines_added`, `lines_deleted`, `patch_sha256`, and
   `tamper_detected`.
3. **Hardened grader, environment, & cache integrity**: Protected-path
   restoration guards against package-directory shadowing (`unittest/`,
   `json/`, `sitecustomize/`, `pytest/`, `_pytest/`, `pluggy/`) and `.pth` files,
   ignores benign `__pycache__`/`.pyc` creation when flagging tampering, clears
   untracked bytecode caches before grading, and sets `PYTHONNOUSERSITE=1`
   (and `PYTHONDONTWRITEBYTECODE=1` for graders).
4. **Batch Git snapshot optimization**: `disposable_snapshot` reads blobs via a
   single `git cat-file --batch` call and indexes files via a single
   `git add -f -A` call while preserving tree-SHA verification and path safety.
5. **Multi-agent adapter support**: Added `claude` and `gemini` adapters with
   isolated credential directories, version checks, stream-JSON telemetry
   parsing, and secret redaction, plus wall-time measurement and optional
   `$HOME/.forge-telemetry.json` ingestion for `cmd` runners.
6. **Multi-arm randomized experiments & parallel workers**: Manifests may define
   a `[skills]` table (`conditions = ["baseline", "v1", "v2"]`), execute
   concurrently via `forge run-experiment --workers N` with thread-safe SQLite
   locking (`timeout=30.0`) and budget limits, and compare any two arms or
   experiments via `forge compare`.
7. **V2 statistical & diagnostic analysis engine**: Added `rule_version = "v2"`
   with regression and tamper guardrails, exact/Monte-Carlo sign-flip
   permutation p-values, subtest partial-credit deltas and bootstrap CIs,
   wall-time / command / patch-churn bootstrap CIs, ceiling/floor saturation
   diagnostics, per-family breakdowns, `--baseline-condition` /
   `--treatment-condition` selection, and `--json-out` export.
8. **Trajectory & failure-mode mining**: Added `run_trajectories` (`SCHEMA_VERSION = 10`)
   and `forge trajectories` to record reasoning turns, `commands_before_first_edit`,
   `verify_after_last_edit`, tool counts, and deterministic `failure_category`
   labels (`no_patch_produced`, `partial_subtest_fix`, `incorrect_patch`,
   `regression_introduced`, `tamper_attempt`, `timeout`, `agent_crash`,
   `grader_crash`).
9. **Interactive Web UI, HTML Dashboard, Power Simulator, & Task Linter**:
   Added `forge ui` (`src/forge/web_ui.py` local `127.0.0.1` server + JSON APIs
   with experiment switcher, live arm comparison, and interactive power
   calculator), upgraded `forge report-html` (`src/forge/html_report.py`) into
   a 6-view navigable SPA (`Overview` with SVG pass-rate radial gauge, 95%
   interval whisker vs rule threshold, arm comparison bars, W/T/L dominance bar,
   and guardrail utilization meters; `Tasks & Forest Plot` with interactive SVG
   hover tooltips, clickable Task × Condition heatmap matrix, and sortable
   table; `Runs Explorer` with sortable columns, offline filtered CSV export,
   and slide-over Run Detail Drawer with token-composition bar; `Trajectories &
   Failures` with clickable failure chart and Latency-vs-Tokens SVG scatter plot;
   `Compare & Power` with offline & live arm comparisons and SVG power curve;
   `Provenance & Audit` with click-to-copy SHA badges and freeze history, plus
   keyboard shortcuts `1`–`6`, `/`, `d`, `Esc`, print stylesheet, and light/dark
   theme toggle), added `forge power`, `forge lint-tasks`, `forge new-task`, and
   grouped `forge --help` workflow guidance.
10. **Operational audit, preflight, export, & skill linting**: Added
    `forge doctor` (`src/forge/doctor.py`), `forge export`
    (`src/forge/exporter.py` supporting tidy CSV and JSONL export with
    `--sanitize` path redaction and read-only v8–v10 DB compatibility),
    `forge lint-skill` (`src/forge/scaffolding.py` encoding, token-budget, and
    task-leakage linter), `forge status`, `forge inspect`, `forge verify`, and
    `forge sanitize-db`.
11. **Multi-language grading protections & wall budgets**: Extended automatic
    protected-path restoration and subtest parsing (`src/forge/integrity.py`,
    `src/forge/metrics.py`, `src/forge/runner.py`, `src/forge/validation.py`)
    to `go test`, `cargo test`, `node --test`, `jest`, and `vitest`; added
    cumulative `max_wall_seconds` budget enforcement (`src/forge/experiment.py`,
    `src/forge/scheduler.py`); added Wilcoxon signed-rank p-values,
    `win_tie_loss`, `median_output_tokens`, and `cache_hit_rate_pct` to
    `analysis_v2.py` and `html_report.py`; and added PEP 561 `src/forge/py.typed`.
12. **Multi-module calibration & zero-key quickstart**: Added
    `benchmarks/v2_calibration/` (five 3-module Python package debugging tasks
    across all five bug families with separated target and regression suites)
    and `examples/quickstart/` (a runnable end-to-end 2-arm demo requiring no
    external API keys).

## New Files

### Runtime (`src/forge/`)

- `src/forge/adapters.py`: Multi-agent adapter abstraction supporting `cmd`
  (`parse_cmd_telemetry`), `codex`, `claude`, and `gemini`
  (`resolve_auth_source`, `isolated_agent_auth`, `agent_version_check`,
  `build_agent_command`, `parse_agent_telemetry`, `detect_credential_failure`).
- `src/forge/metrics.py`: `parse_subtest_counts` (`unittest`, `pytest`, and
  `FORGE_GRADE_JSON:` parsers) and `collect_patch_metrics` (`files_modified`,
  `lines_added`, `lines_deleted`, canonical `patch_sha256`).
- `src/forge/trajectory.py`: Behavioral trajectory extraction (`extract_trajectory`),
  failure taxonomy (`classify_failure_category`), and experiment summaries
  (`summarize_trajectories`, `render_trajectory_report`).
- `src/forge/analysis_v2.py`: V2 statistical & diagnostic analysis engine
  (`RuleV2`, `load_rule_v2`, `analysis_v2_code_sha256`, `runtime_code_sha256`,
  `analyze_experiment_v2`, `render_report_v2`). Kept `src/forge/analysis.py`
  untouched for V1 hash compatibility.
- `src/forge/compare.py`: Cross-arm and cross-experiment paired task-clustered
  comparison (`compare_arms`, `render_comparison`).
- `src/forge/power.py`: Task-clustered bootstrap power & token projection
  simulator (`simulate_power`, `render_power_report`).
- `src/forge/html_report.py`: Read-only payload builder (`build_dashboard_payload`,
  `list_experiments_summary`) and self-contained 6-view navigable UI shell
  (`render_ui_shell`, `render_html_dashboard`) with SVG forest plot, run
  filtering, slide-over detail drawer, and light/dark theme support.
- `src/forge/web_ui.py`: Local `127.0.0.1` HTTP server (`serve_ui`,
  `create_ui_server`, `dispatch_ui_request`) powering live experiment switching,
  pairwise comparison, run-log inspection (`/api/run-logs`), and interactive
  power simulation (`forge ui`).
- `.github/workflows/ci.yml`: GitHub Actions CI matrix running `pytest` across
  Python `3.11`–`3.14`.
- `docs/RELEASE_NOTES_v2.0.0.md`: V2 release summary.
- `src/forge/scaffolding.py`: Static leakage/protection task linter
  (`lint_task`, `lint_tasks`) and multi-module task scaffolder (`scaffold_task`).
- `src/forge/audit.py`: Read-only operational/reproducibility tools
  (`experiment_status`, `inspect_runs`, `verify_experiment`) and publication
  derivative scrubber (`sanitize_database`), tolerant of older schema versions.

### Multi-Module Benchmark (`benchmarks/v2_calibration/`)

- `benchmarks/v2_calibration/README.md`, `manifest.template.toml`, `v2-rule.toml`,
  `prepare.py`, and `validate.py`.
- `benchmarks/v2_calibration/cases/`:
  - `config_schema/` (`input-validation`, package `cfgpkg`: `tokenizer.py`,
    `resolver.py`, `validator.py`)
  - `tx_store/` (`state-mutation`, package `txstore`: `storage.py`, `wal.py`,
    `tx_manager.py`)
  - `dep_scheduler/` (`algorithm-logic`, package `depsched`: `graph.py`,
    `priority.py`, `scheduler.py`)
  - `chunked_rpc/` (`integration-boundary`, package `rpcwire`: `framing.py`,
    `codec.py`, `client.py`)
  - `pool_lease/` (`error-edge`, package `connpool`: `conn.py`, `health.py`,
    `pool.py`)
  - Each case includes `case.toml`, `base/`, `reference/`,
    `tests/test_target.py`, and `tests/test_regression.py`.

### Tests (`tests/`)

- `tests/test_v2_features.py`: 13 tests for integrity hardening, regression
  grading, subtest parsers, adapters, `analysis_v2`, audit CLI, and bytecode
  cache cleanup.
- `tests/test_v2_calibration.py`: 3 tests for `benchmarks/v2_calibration`
  validation, reproducibility, and regression/tamper protections.
- `tests/test_v2_deep.py`: 3 tests covering multi-arm `[skills]` manifests,
  parallel `--workers` execution, `compare`, `trajectories`, `power`,
  `report-html`, `lint-tasks`, and `new-task`.
- `tests/test_ui.py`: 3 tests verifying `forge --help` workflow navigation,
  6-view offline `report-html` rendering on v8 read-only DBs, and
  `web_ui.dispatch_ui_request` live routes (`/`, `/api/experiments`,
  `/api/experiment`, `/api/compare`, `/api/power`, `/api/run-logs`, 404/400).
- `tests/test_adversarial.py`: 20 adversarial regression tests covering
  agent `chmod 0555`/`0000` snapshot cleanup and restoration, `nan`/`inf`/bool
  timeout rejection, parallel `max_total_runs` accounting, `agent_cmd` path
  sanitization, `/api/run-logs` path restriction, `/api/power` bounds, and
  `<script>` HTML5 breakout escaping.

## Modified Files

- `pyproject.toml` & `src/forge/__init__.py`: Updated version to `2.0.0`.
- `.gitignore` & `README.md`: Added `benchmarks/v2_calibration/generated/` and
  documented V2 capabilities.
- `src/forge/checkout.py`: Switched `disposable_snapshot` to batched
  `git cat-file --batch` + `git add -f -A` while retaining tree verification.
- `src/forge/process.py`: Added constant `PYTHONNOUSERSITE=1` in
  `allowed_environment`.
- `src/forge/db.py`: Bumped `SCHEMA_VERSION` to `10`; added V9 `runs` columns,
  `freezes.runtime_code_sha256`, `run_trajectories`, `insert_trajectory`, and
  SQLite `timeout=30.0`.
- `src/forge/task.py`: Added optional `family`, `regression_cmd`,
  `regression_paths`, and `regression_timeout_s` fields.
- `src/forge/integrity.py`: Extended `restore_protected_paths`, hardened
  `_python_grader_protected`, ignored cache files in `_changed`, and added
  `clean_untracked_bytecode_caches`.
- `src/forge/runner.py`: Added multi-arm condition handling, `claude`/`gemini`/
  `cmd` telemetry, `_grade_detailed`, `regressed` classification,
  `PYTHONDONTWRITEBYTECODE=1` for grading, and `insert_trajectory`.
- `src/forge/validation.py`: Validated `regression_cmd` and `regression_paths`
  across `base` and `reference`.
- `src/forge/experiment.py`: Added `[skills]` multi-arm manifest support plus
  `claude`, `gemini`, `agent_bin`, and `agent_auth`.
- `src/forge/scheduler.py`: Added bounded concurrent execution (`workers`),
  multi-arm skill dispatch, and thread-safe SQLite linking/budget checks.
- `src/forge/freeze.py`: Bound `runtime_code_sha256` and dispatched `v1`/`v2`
  analysis hashes.
- `src/forge/cli.py`: Added `status`, `inspect`, `verify`, `sanitize-db`,
  `trajectories`, `compare`, `power`, `report-html`, `lint-tasks`, and
  `new-task`, plus `--workers`, `--v2`, `--json-out`, `--baseline-condition`,
  and `--treatment-condition`.
- `tests/test_db_migration.py` & `tests/test_run_once.py`: Updated schema
  version assertions to `10` and added `test_v9_database_migrates_to_v10_without_losing_rows`.
