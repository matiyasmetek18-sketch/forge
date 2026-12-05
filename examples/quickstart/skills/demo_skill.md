---
name: demo-contract-repair
description: Procedural debugging checklist for repairing broken edge-case contracts without altering protected tests.
---

# Contract Repair Procedure

FORGE_QUICKSTART_SKILL_ACTIVE

1. Reproduce the failing target test first using Python `unittest` before modifying any module.
2. Read the exact contract boundaries (`min/max` clamping, inclusive vs exclusive range limits, empty-input checks).
3. Fix only the source module under `src/`, never edit protected test files.
4. Re-run both the target test and the regression suite after the patch.
