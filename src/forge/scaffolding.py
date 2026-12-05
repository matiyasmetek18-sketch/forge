from __future__ import annotations

import ast
from pathlib import Path
import re
import subprocess

from forge.integrity import _within
from forge.task import InvalidConfigError, load_task


VALID_FAMILIES = {
    "input-validation",
    "state-mutation",
    "algorithm-logic",
    "integration-boundary",
    "error-edge",
}


def _git(repo: Path, *args: str) -> bytes:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=False)
    if proc.returncode != 0:
        raise InvalidConfigError(f"git command failed: {' '.join(args)}")
    return proc.stdout


def _defined_private_symbols(source: str) -> set[str]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name.startswith("_") and not node.name.startswith("__"):
            names.add(node.name)
    return names


def lint_task(task_path: Path) -> tuple[bool, list[str], list[str]]:
    """Run static quality, protection coverage, and leakage checks on a task TOML."""
    errors: list[str] = []
    warnings: list[str] = []
    try:
        task = load_task(task_path, validate_reference=True)
    except InvalidConfigError as exc:
        return False, [str(exc)], []

    if task.reference_commit is None:
        errors.append("missing reference_commit")
        return False, errors, warnings

    if task.grader_timeout_s >= task.agent_timeout_s:
        warnings.append(f"grader_timeout_s ({task.grader_timeout_s}) >= agent_timeout_s ({task.agent_timeout_s})")
    if task.regression_timeout_s is not None and task.regression_timeout_s >= task.agent_timeout_s:
        warnings.append(f"regression_timeout_s ({task.regression_timeout_s}) >= agent_timeout_s ({task.agent_timeout_s})")
    if task.family is None:
        warnings.append("missing optional family metadata")

    base_files = [
        p.decode("utf-8", errors="surrogateescape")
        for p in _git(task.repo_path, "ls-tree", "-r", "--name-only", "-z", task.base_commit).split(b"\0")
        if p
    ]
    protected = [*task.grader_paths, *task.regression_paths]
    for rel in base_files:
        name = Path(rel).name
        if name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py")):
            if not any(_within(rel, root) for root in protected):
                errors.append(f"unprotected test file in base tree: {rel}")

    changed = [
        p.decode("utf-8", errors="surrogateescape")
        for p in _git(task.repo_path, "diff", "--no-renames", "--name-only", "-z", task.base_commit, task.reference_commit).split(b"\0")
        if p
    ]
    if not changed:
        errors.append("base_commit and reference_commit have identical trees")
    for rel in changed:
        if any(_within(rel, root) for root in protected):
            errors.append(f"reference_commit modifies protected path: {rel}")

    if task.reference_commit in task.agent_prompt:
        errors.append("agent_prompt contains literal reference_commit hash")

    prompt_tokens = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", task.agent_prompt))
    for rel in changed:
        if not rel.endswith(".py"):
            continue
        base_src = ""
        if rel in base_files:
            base_src = _git(task.repo_path, "show", f"{task.base_commit}:{rel}").decode("utf-8", errors="replace")
        ref_src = _git(task.repo_path, "show", f"{task.reference_commit}:{rel}").decode("utf-8", errors="replace")
        new_private = _defined_private_symbols(ref_src) - _defined_private_symbols(base_src)
        leaked = sorted(new_private & prompt_tokens)
        if leaked:
            warnings.append(f"agent_prompt mentions reference-only private symbol(s) in {rel}: {', '.join(leaked)}")

    return not errors, errors, warnings


def lint_tasks(paths: list[Path]) -> tuple[bool, str]:
    all_ok = True
    lines: list[str] = []
    for path in paths:
        ok, errors, warnings = lint_task(path)
        all_ok = all_ok and ok
        status = "OK" if ok else "FAIL"
        lines.append(f"[{status}] {path}")
        for err in errors:
            lines.append(f"  ERROR: {err}")
        for warn in warnings:
            lines.append(f"  WARN: {warn}")
    return all_ok, "\n".join(lines) + "\n"


def scaffold_task(target_dir: Path, *, task_id: str, family: str, phase: str = "pilot") -> Path:
    """Scaffold a clean multi-module benchmark case directory."""
    if not task_id.isidentifier():
        raise InvalidConfigError(f"task_id must be a valid Python identifier: {task_id}")
    if family not in VALID_FAMILIES:
        raise InvalidConfigError(f"family must be one of: {', '.join(sorted(VALID_FAMILIES))}")
    if target_dir.exists() and any(target_dir.iterdir()):
        raise InvalidConfigError(f"target directory already exists and is non-empty: {target_dir}")

    pkg = task_id
    (target_dir / "base" / pkg).mkdir(parents=True, exist_ok=True)
    (target_dir / "reference" / pkg).mkdir(parents=True, exist_ok=True)
    (target_dir / "tests").mkdir(parents=True, exist_ok=True)

    (target_dir / "case.toml").write_text(
        f'task_id = "{task_id}"\n'
        f'family = "{family}"\n'
        f'phase = "{phase}"\n'
        "requires_network = false\n"
        f'agent_prompt = "Describe the failing contract in {pkg} without hinting at implementation details."\n',
        encoding="utf-8",
    )
    init_code = "from .core import process\n\n__all__ = ['process']\n"
    (target_dir / "base" / pkg / "__init__.py").write_text(init_code, encoding="utf-8")
    (target_dir / "reference" / pkg / "__init__.py").write_text(init_code, encoding="utf-8")
    (target_dir / "base" / pkg / "core.py").write_text(
        "def process(value: int) -> int:\n    # TODO: introduce realistic bug that passes regression tests\n    return value\n",
        encoding="utf-8",
    )
    (target_dir / "reference" / pkg / "core.py").write_text(
        "def process(value: int) -> int:\n    return value + 1\n",
        encoding="utf-8",
    )
    (target_dir / "tests" / "test_target.py").write_text(
        f"import unittest\n\nfrom {pkg} import process\n\n\n"
        "class TargetTests(unittest.TestCase):\n"
        "    def test_target_contract(self):\n"
        "        self.assertEqual(process(1), 2)\n\n\n"
        'if __name__ == "__main__":\n    unittest.main()\n',
        encoding="utf-8",
    )
    (target_dir / "tests" / "test_regression.py").write_text(
        f"import unittest\n\nfrom {pkg} import process\n\n\n"
        "class RegressionTests(unittest.TestCase):\n"
        "    def test_preexisting_contract(self):\n"
        "        self.assertIsInstance(process(0), int)\n\n\n"
        'if __name__ == "__main__":\n    unittest.main()\n',
        encoding="utf-8",
    )
    return target_dir


def _extract_body_and_frontmatter(text: str) -> tuple[str | None, str, str | None]:
    """Return (frontmatter_or_none, body, error_or_none)."""
    if not text.startswith("---"):
        return None, text, None
    lines = text.splitlines()
    if lines[0].strip() != "---":
        return None, text, None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            fm = "\n".join(lines[1:idx])
            body = "\n".join(lines[idx + 1 :])
            return fm, body, None
    return None, "", "unclosed YAML frontmatter block (missing closing '---')"


def _word_ngrams(text: str, n: int = 6) -> set[tuple[str, ...]]:
    words = re.findall(r"[a-z0-9_]+", text.lower())
    if len(words) < n:
        return set()
    return {tuple(words[i : i + n]) for i in range(len(words) - n + 1)}


def lint_skill(
    skill_path: Path,
    task_paths: list[Path] | None = None,
    *,
    max_tokens_warn: int = 1200,
) -> tuple[bool, list[str], list[str]]:
    """Validate a skill markdown file for encoding, size budget, and task leakage."""
    errors: list[str] = []
    warnings: list[str] = []

    if not skill_path.exists():
        return False, [f"skill file does not exist: {skill_path}"], warnings
    if not skill_path.is_file():
        return False, [f"skill path is not a file: {skill_path}"], warnings

    try:
        text = skill_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        return False, [f"skill file is not valid UTF-8: {exc}"], warnings

    fm, body, fm_err = _extract_body_and_frontmatter(text)
    if fm_err:
        errors.append(fm_err)
    elif fm is not None:
        if "name:" not in fm:
            warnings.append("frontmatter is missing 'name:' field")
        if "description:" not in fm:
            warnings.append("frontmatter is missing 'description:' field")

    if not body.strip():
        errors.append("skill body is empty")

    approx_tokens = max(1, len(text) // 4) if text.strip() else 0
    if approx_tokens > max_tokens_warn * 4:
        errors.append(f"skill size ~{approx_tokens} tokens exceeds hard limit ({max_tokens_warn * 4})")
    elif approx_tokens > max_tokens_warn:
        warnings.append(f"skill size ~{approx_tokens} tokens exceeds recommended {max_tokens_warn} tokens")

    if task_paths:
        skill_tokens = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", text))
        skill_ngrams = _word_ngrams(text, 6)
        for tp in task_paths:
            task = load_task(tp, validate_reference=True)
            if re.search(rf"(?<![A-Za-z0-9_]){re.escape(task.task_id)}(?![A-Za-z0-9_])", text):
                warnings.append(f"skill mentions task_id '{task.task_id}' (possible benchmark contamination)")
            if task.base_commit[:8] in text or (task.reference_commit and task.reference_commit[:8] in text):
                warnings.append(f"skill mentions commit hash from task '{task.task_id}'")
            prompt_ngrams = _word_ngrams(task.agent_prompt, 6)
            if prompt_ngrams & skill_ngrams:
                warnings.append(f"skill shares exact 6-word phrase with agent_prompt in '{task.task_id}'")
            if not task.reference_commit:
                continue
            try:
                diff_out = _git(task.repo_path, "diff", "--name-only", task.base_commit, task.reference_commit).decode(
                    "utf-8", errors="replace"
                )
                base_files = set(
                    _git(task.repo_path, "ls-tree", "-r", "--name-only", task.base_commit)
                    .decode("utf-8", errors="replace")
                    .splitlines()
                )
                for rel in diff_out.splitlines():
                    if not rel.endswith(".py"):
                        continue
                    base_src = ""
                    if rel in base_files:
                        base_src = _git(task.repo_path, "show", f"{task.base_commit}:{rel}").decode(
                            "utf-8", errors="replace"
                        )
                    ref_src = _git(task.repo_path, "show", f"{task.reference_commit}:{rel}").decode(
                        "utf-8", errors="replace"
                    )
                    new_private = _defined_private_symbols(ref_src) - _defined_private_symbols(base_src)
                    leaked = sorted(new_private & skill_tokens)
                    if leaked:
                        warnings.append(
                            f"skill mentions reference-only private symbol(s) in {task.task_id}/{rel}: {', '.join(leaked)}"
                        )
            except InvalidConfigError:
                pass

    return not errors, errors, warnings


def lint_skills(
    skill_paths: list[Path],
    task_paths: list[Path] | None = None,
    *,
    max_tokens_warn: int = 1200,
) -> tuple[bool, str]:
    all_ok = True
    lines: list[str] = []
    for path in skill_paths:
        ok, errors, warnings = lint_skill(path, task_paths=task_paths, max_tokens_warn=max_tokens_warn)
        all_ok = all_ok and ok
        status = "OK" if ok else "FAIL"
        approx_tokens = max(1, len(path.read_text(encoding="utf-8")) // 4) if path.is_file() else 0
        lines.append(f"[{status}] {path} (~{approx_tokens} tok)")
        for err in errors:
            lines.append(f"  ERROR: {err}")
        for warn in warnings:
            lines.append(f"  WARN: {warn}")
    return all_ok, "\n".join(lines) + "\n"

