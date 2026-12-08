# Changelog

All notable changes to **Forge** are documented in this file.

## [2.0.0] - 2026-12-05

### Added
- **CLI & Operational Readiness**:
  - `forge quickstart`: Built-in zero-API-key end-to-end 2-task/2-arm demonstration (`forge.quickstart`).
  - `forge doctor [--json]`: Toolchain, disk/temp, auth permissions, manifest preflight, and freeze readiness diagnostics (`forge.doctor`).
  - `forge export`: Read-only CSV & JSONL run-level dataset exporter with `--sanitize` path redaction (`forge.exporter`).
  - `forge lint-skill` & `forge lint-tasks` & `forge new-task`: Contamination/leakage linters and benchmark task scaffolding (`forge.scaffolding`).
  - `forge status --json` and `forge analyze --fail-on {never,reject,not-promote}` CI quality gate support.
  - Typed public Python SDK exports in `forge.__init__` plus PEP 561 `src/forge/py.typed` marker.
- **Statistical & Trajectory Engine (`analysis_v2`, `trajectory`, `compare`, `power`)**:
  - Dual-phase target + pre-existing regression grading (`regressed` classification).
  - Exact/Monte-Carlo sign-flip permutation tests, paired Wilcoxon signed-rank p-values, Win/Tie/Loss counts, `pass^k` repetition consistency & flakiness, task-effect dispersion (`IQR`/`SD`/`median`), token efficiency (`tokens_per_pass`), subtest partial-credit deltas, cache hit rate %, and ceiling/floor headroom diagnostics.
  - Behavioral tool-order metrics & deterministic failure taxonomy (`run_trajectories`, `SCHEMA_VERSION = 10`).
  - Multi-arm `[skills]` manifests, pairwise cross-arm/cross-experiment comparison (`forge compare` with improved/regressed task lists & Wilcoxon/W-T-L), and task-clustered Monte Carlo power simulator (`forge power`).
- **Multi-Language Grading & Budget Hardening**:
  - Extended tamper protection & subtest parsers to `go test`, `cargo test`, `node --test`, `jest`, and `vitest` (`forge.integrity`, `forge.metrics`).
  - Added `max_wall_seconds` cumulative wall-time budget alongside `max_total_runs` and `max_total_tokens`.
- **Forge Navigator UI (`html_report`, `web_ui`)**:
  - Streamlined 4-view offline SPA (`forge report-html`) and local `127.0.0.1` web workbench (`forge ui`): `Overview` (verdict hero, pass-rate gauge, `pass^k`, cost/efficiency, W/T/L, collapsible deep stats & family table), `Tasks` (Forest plot + Task × Condition matrix + sortable table), `Runs` (filterable table, offline CSV download, slide-over detail drawer with token breakdown), and `Lab & Audit` (collapsible Arm Compare & Power Curve, Trajectories & Latency Scatter, Verification & Freeze History), with keyboard shortcuts (`1`–`4`, `/`, `d`, `Esc`) and light/dark theme.
- **Benchmarks & CI**:
  - Multi-module Python debugging calibration suite in `benchmarks/v2_calibration/`.
  - Multi-version GitHub Actions CI across Python `3.11`–`3.14`, macOS smoke tests, and standalone wheel packaging/quickstart verification.

## [1.0.0] - Initial Baseline
- Deterministic seeded run plans, history-free disposable Git snapshots, Python stdlib/test-runner tamper protection, frozen pre-registered V1 analysis (`PROMOTE` / `REJECT` / `INCONCLUSIVE`), and `benchmarks/final` held-out benchmark (`systematic-debugging-final-v1`).
