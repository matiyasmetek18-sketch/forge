# Contributing to Forge

Thank you for contributing to Forge!

## Core Engineering Invariants

Please preserve these project-wide invariants in every PR:

1. **Zero Third-Party Runtime Dependencies**: Code under `src/forge/` must use the Python (`>= 3.11`) standard library only (`pyproject.toml` `dependencies = []`). Enforced automatically by `tests/test_architecture.py`.
2. **Frozen V1 Analysis Immutability**: `src/forge/analysis.py` is hash-frozen against [`benchmarks/final/FREEZE_INPUTS.json`](benchmarks/final/FREEZE_INPUTS.json) and must **not** be altered. Place statistical and diagnostic additions in `src/forge/analysis_v2.py`.
3. **Schema Compatibility Across v8–v10**: Read-only audit, export, and dashboard utilities (`audit.py`, `exporter.py`, `html_report.py`, `web_ui.py`) must inspect table columns via `PRAGMA table_info(...)` and work read-only on legacy v8 SQLite files without mutating them.
4. **Python 3.11–3.14 & macOS + Linux Compatibility**: All runtime code and tests must pass across Python 3.11–3.14 without `SyntaxWarning`s or host CLI dependencies (`codex` / `claude` / `gemini` are optional in unit tests and stubbed appropriately).
5. **Dashboard XSS & JS Safety**: Never inject unescaped `<script>` strings into HTML; run `node --check` on rendered JS when changing `src/forge/html_report.py`.

## Development Setup

```sh
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -e ".[dev]"
```

Run checks:

```sh
make test          # full pytest suite
make test-fast     # architecture, UI, adversarial, & expansion tests
make quickstart    # zero-API-key end-to-end demo verification
make doctor        # toolchain & environment preflight
```

## Pull Request Checklist

- [ ] Added/updated tests in `tests/` covering happy paths and adversarial failure modes.
- [ ] Verified `pytest -q` passes locally (including `tests/test_architecture.py`).
- [ ] Updated `README.md`, `CHANGELOG.md`, or `docs/` if CLI options or behavior changed.
- [ ] Confirmed zero untracked credentials, auth files, or generated SQLite artifacts are staged.
