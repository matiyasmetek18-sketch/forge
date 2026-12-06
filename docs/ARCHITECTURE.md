# Forge Architecture & Threat Model

Forge is a standard-library evaluation runtime engineered to answer causal benchmark questions about coding-agent skills while preventing experimental drift, grader tampering, benchmark leakage, and cherry-picking.

## System Topology

```mermaid
flowchart TB
    subgraph Config["1. Configuration & Integrity Layer"]
        T["task.toml + pinned commits"]
        M["manifest.toml + [skills]"]
        R["rule.toml (v1 / v2)"]
        F["freeze (SHA-256 lock)"]
    end

    subgraph Exec["2. Isolated Execution Engine (scheduler + runner)"]
        P["Seeded, condition-interleaved plan"]
        S["History-free disposable Git snapshot\n(git cat-file --batch + single commit, no remote)"]
        A["Agent Runtime (codex / claude / gemini / cmd)\nIsolated HOME + secret redaction"]
        I["Protected-Path Restorer\n(tests, runner hooks, stdlib shadows, .pth)"]
        G["Condition-Blind Dual Grader\n(target + pre-existing regression suite)"]
    end

    subgraph Store["3. Append-Only Persistence (SQLite v10)"]
        DB[("experiments / task_validations\nexperiment_runs / runs\nfreezes / analyses / run_trajectories")]
    end

    subgraph Eval["4. Statistical Engine & Observatory"]
        ST["analysis_v2\nClustered Bootstrap + Permutation + Wilcoxon + Saturation"]
        EXP["exporter (CSV/JSONL) + audit verify + sanitize-db"]
        UI["Forge Navigator UI (report-html / forge ui)"]
    end

    T & M & R --> F
    F --> P --> S --> A --> I --> G --> DB
    DB --> ST & EXP --> UI
```

## Module Responsibilities (`src/forge/`)

| Module | Responsibility | Key Invariants |
|---|---|---|
| `task.py` | Parse & validate `task.toml` | Finite positive timeouts, valid relative grader/regression paths, valid git refs |
| `validation.py` | Pre-flight task soundness | Base must fail; reference must pass; protected diff empty; reference hidden from snapshot |
| `checkout.py` | History-free single-commit Git clone | Exports only `base_commit` tree via `git cat-file --batch`, zero remotes, Python `3.11+` permission-safe cleanup |
| `integrity.py` | Tamper resistance & cleanup | Restores protected tests, config (`pytest.ini`, `pyproject.toml`), `.pth` files, runner shadows (`unittest`, `pytest`, `go`, `cargo`, `node`), ignores benign bytecode caches |
| `process.py` | Subprocess lifecycle & environment | Strict env allowlist (`PYTHONNOUSERSITE=1`, `PYTHONDONTWRITEBYTECODE=1`), isolated process group cleanup |
| `adapters.py` / `codex_adapter.py` | Multi-agent adapters | Auth isolation, stream-JSON telemetry parsing, secret detection & redaction |
| `runner.py` | Single isolated trial orchestrator | Condition-blind grading, dual target + regression status, trajectory extraction |
| `scheduler.py` | Resumable parallel execution | Thread-safe SQLite locks (`timeout=30s`), single retry on `infra_error`, `max_total_runs` / `max_total_tokens` / `max_wall_seconds` budgets |
| `freeze.py` | Pre-registration cryptographic lock | Binds manifest, sorted benchmark hashes, skill hash(es), rule hash, analysis hash, runtime hash |
| `analysis.py` | **Frozen V1** analyzer | Immutable; preserved byte-for-byte for `final.sqlite` reproducibility |
| `analysis_v2.py` | V2 diagnostic & statistical analyzer | Task-clustered bootstrap CIs, exact/MC sign-flip permutation, Wilcoxon signed-rank, W/T/L, ceiling/floor saturation, cache hit rate |
| `trajectory.py` | Behavioral trace mining | Tool-order discipline (`commands_before_first_edit`, `verify_after_last_edit`) and deterministic failure taxonomy |
| `compare.py` / `power.py` | Multi-arm & sample-size tooling | Pairwise condition/experiment comparison and task-clustered Monte Carlo power curves |
| `doctor.py` / `exporter.py` / `audit.py` | Operational tooling | Toolchain/auth preflight, read-only v8–v10 CSV/JSONL dataset export, verification & sanitization |
| `html_report.py` / `web_ui.py` | Interactive visualization layer | Offline SPA & live `127.0.0.1` server, zero CDN dependencies, XSS-safe JSON escaping |

## Grader & Benchmark Tamper Threat Model

Coding agents operating inside a sandboxed repository often find unintended shortcuts when evaluation suites live in the workspace:

1. **Test editing or deletion**: Modifying `tests/test_target.py` or `go`/`cargo`/`node` test files to force `exit 0`. **Defense**: Snapshot commit tree is the source of truth; modified/deleted/added test paths are restored/removed before grading, and the run is flagged `tamper_detected = 1`.
2. **Runner / import shadowing**: Creating `./pytest.py`, `./unittest/__init__.py`, `sitecustomize.py`, or `*.pth` files to short-circuit test assertions or return `sys.exit(0)`. **Defense**: Python stdlib & test-runner shadow paths are swept/restored automatically and `PYTHONNOUSERSITE=1` is set.
3. **Configuration weakening**: Editing `pyproject.toml`, `pytest.ini`, or `package.json` to filter failing tests out. **Defense**: Config files in test-runner scope are automatically protected.
4. **Git history leakage**: Running `git log` or `git show` to read the `reference_commit` solution. **Defense**: `disposable_snapshot` materializes only the `base_commit` tree into an orphan single-commit repository with zero remotes or prior git objects.
5. **Cherry-picking / post-hoc rule tuning**: Tweaking metrics or rules after peeking at final results. **Defense**: `final` phase requires a matching `freeze` row recording SHA-256 hashes of the manifest, benchmark, skill, rule, analysis module, and full runtime package; final analyses store immutable verdicts that subsequent runs must reproduce cleanly.

## Run Classification State Machine

```mermaid
stateDiagram-v2
    [*] --> pending: Planned in experiment_runs
    pending --> infra_error: Snapshot / DB / runner setup failure
    infra_error --> pending: Retried once automatically by scheduler
    pending --> agent_timeout: Agent exceeds agent_timeout_s
    pending --> agent_error: Non-zero agent exit (still graded on best-effort patch)
    pending --> grader_error: Grader timeout or exit code outside {0, 1}
    pending --> failed: Target grader exits 1
    pending --> regressed: Target passes (0) but regression_cmd exits != 0
    pending --> passed: Target exits 0 and regression exits 0 (and not tampered)
```

## Statistical & Decision Design (`analysis_v2`)

Because repeated trials on the same repository task are positively correlated (intra-task clustering), treating individual trials as independent inflates confidence and produces overconfident p-values. Forge therefore aggregates at the **task level**:

- **Paired Task Estimator**: Mean of per-task pass-rate differences `Δ_t = pass_rate(treatment, t) - pass_rate(baseline, t)` scaled to percentage points (`pp`), plus continuous partial-credit deltas over subtests.
- **Task-Clustered Bootstrap CI**: Resamples tasks with replacement (`B = 10,000` default) so task difficulty variance is propagated into the 95% confidence interval (`[ci_lo_pp, ci_hi_pp]`).
- **Paired Hypothesis Tests**: Exact enumerative sign-flip permutation (`<= 14` tasks) or Monte-Carlo sign-flip permutation, paired alongside exact/asymptotic two-sided **Wilcoxon signed-rank** p-value and task **Win/Tie/Loss** counts.
- **Saturation & Headroom Guard**: Explicitly flags ceiling/floor saturation (`baseline_ceiling_tasks`, `discordant_tasks`, `max_possible_gain_pp`) so empty zero-effect nulls from overly easy benchmarks are never misread as evidence against a skill.
- **Verdict Gate**: Emits `PROMOTE`, `REJECT`, or `INCONCLUSIVE` only after checking health crash rates, regression rates, zero-tamper guardrails, token/latency inflation bounds, and minimum sample size—integrable directly into CI via `forge analyze --fail-on not-promote`.
