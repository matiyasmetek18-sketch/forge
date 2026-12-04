# Forge v2.0.0

Forge V2 deepens the `v1.0.0` controlled evaluation runtime into a full
multi-arm, multi-agent, regression-aware evaluation and diagnostics workbench
while preserving bit-for-bit compatibility with frozen V1 evidence (`rule_version = "v1"`).

## Highlights

- **Dual-phase regression grading**: Tasks can define `regression_cmd` and
  `regression_paths` validated to pass on both `base_commit` and
  `reference_commit`. Fixes that pass target checks while breaking pre-existing
  tests are recorded as `regressed`.
- **Subtest partial credit & patch quality**: Automatic `unittest`, `pytest`,
  and `FORGE_GRADE_JSON:` subtest count parsing (`subtests_passed`,
  `subtests_total`) plus post-restoration diff metrics (`files_modified`,
  `lines_added`, `lines_deleted`, `patch_sha256`, `tamper_detected`).
- **Hardened grader & cache isolation**: Package-directory shadowing protection
  (`unittest/`, `pytest/`, `sitecustomize/`, `.pth` hooks), untracked bytecode
  cache cleanup before grading, `PYTHONNOUSERSITE=1`, and batched
  `git cat-file --batch` + `git add -f -A` snapshots.
- **Multi-agent & multi-arm experiments**: Added `claude` and `gemini`
  adapters, `$HOME/.forge-telemetry.json` ingestion for `cmd` agents,
  multi-arm `[skills]` manifests, and bounded parallel execution (`--workers N`).
- **V2 analysis, trajectory mining, comparison, & power**: Added `rule_version = "v2"`
  (regression & tamper guardrails, sign-flip permutation p-values, partial-credit
  and patch-churn CIs, ceiling/floor saturation diagnostics, family breakdowns),
  `forge trajectories`, `forge compare`, and `forge power`.
- **Interactive UI & operational audit tools**: Added `forge ui` (`Forge Navigator`
  local web app), 6-view offline `forge report-html` dashboards, `forge status`,
  `forge inspect`, `forge verify`, `forge sanitize-db`, `forge lint-tasks`, and
  `forge new-task`.
- **Multi-module calibration benchmark**: Added `benchmarks/v2_calibration/`
  with five 3-module Python package debugging tasks across all five bug families.

See [V2_CHANGES.md](V2_CHANGES.md) for the complete file-by-file changelog.
