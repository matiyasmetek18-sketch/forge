# Forge Zero-Key Quickstart

Run an end-to-end 2-task, 2-arm Forge experiment locally in ~3 seconds with **zero external API keys** required.

## What It Demonstrates

1. `forge doctor` environment diagnostics
2. `forge lint-tasks` & `forge lint-skill` hygiene checks
3. `forge validate-task` base-failure & reference-pass validation
4. `forge freeze` manifest + benchmark + skill + rule hash lock
5. `forge run-experiment --workers 2` parallel execution with `agent = "cmd"` + `FORGE_TELEMETRY_FILE`
6. `forge verify` isolation, freeze, and schema verification
7. `forge analyze --v2` (clustered bootstrap, permutation test, Wilcoxon signed-rank, W/T/L, cache telemetry)
8. `forge export` (tidy CSV dataset)
9. `forge report-html` (self-contained interactive HTML report)

## Run

```bash
python3 examples/quickstart/run_quickstart.py
```

Or save outputs to a directory you can inspect afterwards:

```bash
python3 examples/quickstart/run_quickstart.py --out-dir /tmp/forge-quickstart
```
