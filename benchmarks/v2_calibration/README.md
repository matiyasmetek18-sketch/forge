# Forge V2 Multi-Module Calibration Benchmark

This package contains five multi-module Python package debugging tasks, one in
each of Forge's five bug families (`input-validation`, `state-mutation`,
`algorithm-logic`, `integration-boundary`, `error-edge`).

Unlike the V1 single-file benchmarks, every task in `v2_calibration`:

1. Spans 3 interconnected modules in a package (`cfgpkg`, `txstore`, `depsched`,
   `rpcwire`, `connpool`).
2. Separates protected target grading (`tests/test_target.py`) from a protected
   pre-existing regression suite (`tests/test_regression.py`).
3. Measures subtest partial credit, post-restoration diff churn, regression
   rates, tamper rates, and per-family performance under `rule_version = "v2"`.

Deterministic preparation and validation:

```sh
PYTHONPATH=src python3 benchmarks/v2_calibration/prepare.py --model gpt-5.6-sol
PYTHONPATH=src python3 benchmarks/v2_calibration/validate.py
PYTHONPATH=src python3 -m forge.cli run-experiment benchmarks/v2_calibration/generated/manifest.toml --plan-only
```
