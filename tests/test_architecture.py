from __future__ import annotations

import ast
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tomllib
import warnings

import forge
from forge.cli import WORKFLOW_GUIDE, main as forge_main
from forge.html_report import render_html_dashboard

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_PKG = REPO_ROOT / "src" / "forge"


def test_runtime_is_strictly_stdlib_only() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["dependencies"] == []

    allowed_roots = set(sys.stdlib_module_names) | {"forge"}
    violations: list[str] = []
    for py_file in sorted(SRC_PKG.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    if root not in allowed_roots:
                        violations.append(f"{py_file.name}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0 or not node.module:
                    continue
                root = node.module.split(".")[0]
                if root not in allowed_roots:
                    violations.append(f"{py_file.name}: from {node.module} import ...")
    assert not violations, f"Non-stdlib runtime imports detected: {violations}"


def test_all_source_files_compile_without_syntax_warnings() -> None:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", SyntaxWarning)
        for directory in (SRC_PKG, REPO_ROOT / "tests"):
            for py_file in sorted(directory.glob("*.py")):
                compile(py_file.read_text(encoding="utf-8"), str(py_file), "exec")
    syntax_warnings = [str(w.message) for w in caught if issubclass(w.category, SyntaxWarning)]
    assert not syntax_warnings, f"SyntaxWarnings found: {syntax_warnings}"


def test_public_sdk_exports_and_py_typed() -> None:
    assert (SRC_PKG / "py.typed").is_file()
    for name in forge.__all__:
        assert hasattr(forge, name), f"Missing exported symbol forge.{name}"


def test_workflow_guide_subcommands_accept_help() -> None:
    subcommands: set[str] = set()
    for line in WORKFLOW_GUIDE.splitlines():
        if "forge " in line:
            after = line.split("forge ", 1)[1].strip()
            cmd = after.split()[0]
            if cmd and not cmd.startswith("<") and not cmd.startswith("-"):
                subcommands.add(cmd)
    assert {"quickstart", "doctor", "lint-tasks", "lint-skill", "validate-task", "freeze", "run-experiment", "status", "inspect", "verify", "analyze", "export", "report-html", "ui"} <= subcommands
    for cmd in sorted(subcommands):
        proc = subprocess.run(
            [sys.executable, "-m", "forge.cli", cmd, "--help"],
            capture_output=True,
            text=True,
            env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(REPO_ROOT / "src")},
            check=False,
        )
        assert proc.returncode == 0, f"forge {cmd} --help failed: {proc.stderr}"


def test_cli_json_outputs_quickstart_and_fail_on_gate(tmp_path: Path, capsys) -> None:
    assert forge_main(["doctor", "--json"]) == 0
    doc_payload = json.loads(capsys.readouterr().out)
    assert doc_payload["ok"] is True
    assert any(item["name"] == "python" and item["status"] == "OK" for item in doc_payload["checks"])

    demo_dir = tmp_path / "cli_qs"
    assert forge_main(["quickstart", "--out-dir", str(demo_dir)]) == 0
    capsys.readouterr()

    db = demo_dir / "quickstart.sqlite"
    assert (demo_dir / "runs.csv").is_file()
    assert (demo_dir / "report.html").is_file()

    assert forge_main(["status", "--db", str(db), "--experiment-id", "quickstart-v2", "--json"]) == 0
    st_payload = json.loads(capsys.readouterr().out)
    assert len(st_payload["experiments"]) == 1
    assert st_payload["experiments"][0]["completed_slots"] == 8

    # Gate checks: quickstart verdict is PROMOTE (v2 rule) -> exit 0 even with --fail-on not-promote
    rule = REPO_ROOT / "examples" / "quickstart" / "v2-rule.toml"
    assert forge_main(["analyze", "--db", str(db), "--experiment-id", "quickstart-v2", "--v2", "--rule", str(rule), "--fail-on", "not-promote"]) == 0
    capsys.readouterr()

    # Flip baseline/skill to force negative effect -> REJECT -> fail-on reject returns exit 1
    assert forge_main([
        "analyze", "--db", str(db), "--experiment-id", "quickstart-v2",
        "--baseline-condition", "skill", "--treatment-condition", "baseline",
        "--v2", "--rule", str(rule), "--fail-on", "not-promote",
    ]) == 1
    capsys.readouterr()

    node_bin = shutil.which("node")
    if node_bin:
        html_text = render_html_dashboard(db, "quickstart-v2", rule, bootstrap_samples=100)
        start = html_text.rfind("<script>") + len("<script>")
        end = html_text.rfind("</script>")
        js_file = tmp_path / "dash.js"
        js_file.write_text(html_text[start:end], encoding="utf-8")
        proc = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr
