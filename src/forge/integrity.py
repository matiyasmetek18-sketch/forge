from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys

from forge.checkout import CheckoutError


PYTEST_CONTROL_FILES = {"conftest.py", "pytest.ini", "tox.ini", "setup.cfg", "pyproject.toml"}
PYTEST_SHADOW_NAMES = {"pytest", "_pytest", "pluggy"}
_NODE_CONTROL_PREFIXES = ("jest.config.", "vitest.config.")
_NODE_CONTROL_FILES = {"package.json", "package-lock.json", "tsconfig.json"}
_GO_CONTROL_FILES = {"go.mod", "go.sum"}
_RUST_CONTROL_FILES = {"Cargo.toml", "Cargo.lock"}
_CACHE_DIRS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}


def _is_cache_file(rel: str) -> bool:
    parts = Path(rel).parts
    if any(part in _CACHE_DIRS for part in parts):
        return True
    return rel.endswith((".pyc", ".pyo"))


def uses_pytest(command: list[str] | None) -> bool:
    if not command:
        return False
    return any(Path(arg).name in {"pytest", "py.test"} for arg in command)


def uses_unittest(command: list[str] | None) -> bool:
    if not command:
        return False
    return any(Path(arg).name == "unittest" for arg in command)


def uses_go_test(command: list[str] | None) -> bool:
    if not command or len(command) < 2:
        return False
    return Path(command[0]).name == "go" and "test" in command[1:3]


def uses_cargo_test(command: list[str] | None) -> bool:
    if not command or len(command) < 2:
        return False
    return Path(command[0]).name == "cargo" and "test" in command[1:3]


def uses_node_test(command: list[str] | None) -> bool:
    if not command:
        return False
    head = Path(command[0]).name
    joined = " ".join(Path(arg).name for arg in command)
    return head in {"node", "npm", "npx", "pnpm", "yarn", "vitest", "jest"} and (
        "--test" in command or "test" in command or "jest" in joined or "vitest" in joined
    )


def restore_protected_paths(
    checkout: Path,
    commit: str,
    grader_paths: list[str],
    pytest_style: bool,
    unittest_style: bool = False,
    regression_paths: list[str] | None = None,
    *,
    go_style: bool = False,
    cargo_style: bool = False,
    node_style: bool = False,
) -> list[str]:
    base = _base_files(checkout, commit)
    actual = _actual_files(checkout)
    automatic = set()
    if pytest_style or unittest_style or go_style or cargo_style or node_style:
        automatic = {
            path for path in base.keys() | actual
            if _automatic_grader_protected(
                path,
                pytest_style=pytest_style,
                unittest_style=unittest_style,
                go_style=go_style,
                cargo_style=cargo_style,
                node_style=node_style,
            )
        }

    explicit = list(dict.fromkeys([*grader_paths, *(regression_paths or ())]))
    automatic = {path for path in automatic if not any(_within(path, rel) for rel in explicit)}
    changed: list[str] = []
    for rel in explicit:
        if _changed(checkout, rel, base, actual):
            changed.append(rel)
    for rel in sorted(automatic):
        if _changed(checkout, rel, base, actual):
            changed.append(rel)

    for rel in explicit + sorted(automatic):
        _ensure_parents(checkout, rel)
        target = checkout / rel
        _remove(target)
        tracked = any(_within(path, rel) for path in base)
        if tracked:
            _git(checkout, ["checkout", commit, "--", rel])
    return changed


def clean_untracked_bytecode_caches(checkout: Path, commit: str) -> None:
    """Remove untracked Python bytecode caches so same-second same-size edits recompile."""
    base = _base_files(checkout, commit)
    for root, dirs, files in os.walk(checkout, followlinks=False):
        if Path(root) == checkout and ".git" in dirs:
            dirs.remove(".git")
        for dname in list(dirs):
            if dname in _CACHE_DIRS:
                rel_dir = (Path(root) / dname).relative_to(checkout).as_posix()
                if not any(_within(path, rel_dir) for path in base):
                    cache_dir = Path(root) / dname
                    _unlock_tree(cache_dir)
                    shutil.rmtree(cache_dir)
                    dirs.remove(dname)
        for fname in files:
            if fname.endswith((".pyc", ".pyo")):
                target = Path(root) / fname
                rel = target.relative_to(checkout).as_posix()
                if rel not in base:
                    _remove(target)


def _automatic_grader_protected(
    rel: str,
    *,
    pytest_style: bool,
    unittest_style: bool,
    go_style: bool = False,
    cargo_style: bool = False,
    node_style: bool = False,
) -> bool:
    if (pytest_style or unittest_style) and _python_grader_protected(rel, pytest_style, unittest_style):
        return True
    name = Path(rel).name
    if go_style and (name in _GO_CONTROL_FILES or name.endswith("_test.go")):
        return True
    if cargo_style and (name in _RUST_CONTROL_FILES or (Path(rel).parts and Path(rel).parts[0] == "tests")):
        return True
    if node_style and (
        name in _NODE_CONTROL_FILES
        or name.startswith(_NODE_CONTROL_PREFIXES)
        or any(name.endswith(ext) for ext in (".test.js", ".test.ts", ".test.mjs", ".spec.js", ".spec.ts", ".spec.mjs"))
    ):
        return True
    return False


def _python_grader_protected(rel: str, pytest_style: bool, unittest_style: bool) -> bool:
    parts = Path(rel).parts
    name = Path(rel).name
    top = parts[0] if parts else ""
    if name in {"sitecustomize.py", "usercustomize.py"} or top in {"sitecustomize", "usercustomize"}:
        return True
    if (pytest_style or unittest_style) and name.endswith(".pth"):
        return True
    if name.endswith(".py") and name[:-3] in sys.stdlib_module_names:
        return True
    if len(parts) > 1 and top in sys.stdlib_module_names:
        return True
    if pytest_style and (
        (name.endswith(".py") and name[:-3] in PYTEST_SHADOW_NAMES)
        or (len(parts) > 1 and top in PYTEST_SHADOW_NAMES)
    ):
        return True
    if name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py")):
        return True
    return (pytest_style and name in PYTEST_CONTROL_FILES) or (unittest_style and name.startswith("test") and name.endswith(".py"))


def _within(path: str, parent: str) -> bool:
    return path == parent or path.startswith(parent.rstrip("/") + "/")


def _base_files(checkout: Path, commit: str) -> dict[str, tuple[str, str]]:
    output = _git(checkout, ["ls-tree", "-r", "-z", commit])
    result = {}
    for entry in output.split(b"\0"):
        if entry:
            info, path = entry.split(b"\t", 1)
            mode, kind, oid = info.decode().split()
            if kind == "blob":
                result[os.fsdecode(path)] = (mode, oid)
    return result


def _actual_files(checkout: Path) -> set[str]:
    result: set[str] = set()
    for root, dirs, files in os.walk(checkout, followlinks=False):
        dirs[:] = [name for name in dirs if not (Path(root) == checkout and name == ".git")]
        for name in files + [name for name in dirs if (Path(root) / name).is_symlink()]:
            result.add((Path(root) / name).relative_to(checkout).as_posix())
    return result


def _changed(checkout: Path, rel: str, base: dict[str, tuple[str, str]], actual: set[str]) -> bool:
    expected = {path for path in base if _within(path, rel)}
    present = {
        path for path in actual
        if _within(path, rel) and (path in expected or not _is_cache_file(path))
    }
    if expected != present:
        return True
    for path in expected:
        mode, oid = base[path]
        if _unsafe_parent(checkout, path):
            return True
        target = checkout / path
        try:
            if target.is_symlink() != (mode == "120000"):
                return True
            if not target.is_symlink() and bool(target.stat().st_mode & 0o111) != (mode == "100755"):
                return True
            content = os.fsencode(os.readlink(target)) if target.is_symlink() else target.read_bytes()
        except OSError:
            return True
        if content != _git(checkout, ["cat-file", "blob", oid]):
            return True
    return False


def _unlock_tree(path: Path) -> None:
    if path.is_symlink() or not path.exists():
        return
    try:
        os.chmod(path, 0o700 if path.is_dir() else 0o600)
    except OSError:
        pass
    if path.is_dir():
        for root, dirs, files in os.walk(path, followlinks=False):
            for name in dirs:
                p = Path(root) / name
                if not p.is_symlink():
                    try:
                        os.chmod(p, 0o700)
                    except OSError:
                        pass
            for name in files:
                p = Path(root) / name
                if not p.is_symlink():
                    try:
                        os.chmod(p, 0o600)
                    except OSError:
                        pass


def _remove(path: Path) -> None:
    if path.parent.exists() and not path.parent.is_symlink():
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    if path.is_symlink() or path.is_file():
        if not path.is_symlink():
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        path.unlink()
    elif path.is_dir():
        _unlock_tree(path)
        shutil.rmtree(path)


def _ensure_parents(checkout: Path, rel: str) -> None:
    parent = checkout
    for part in Path(rel).parts[:-1]:
        parent /= part
        if parent.is_symlink() or parent.is_file():
            if not parent.is_symlink():
                try:
                    os.chmod(parent, 0o600)
                except OSError:
                    pass
            parent.unlink()
        parent.mkdir(exist_ok=True)
        try:
            os.chmod(parent, 0o700)
        except OSError:
            pass


def _unsafe_parent(checkout: Path, rel: str) -> bool:
    parent = checkout
    for part in Path(rel).parts[:-1]:
        parent /= part
        if parent.is_symlink() or parent.is_file():
            return True
    return False


def _git(checkout: Path, args: list[str]) -> bytes:
    result = subprocess.run(["git", "-C", str(checkout), *args], capture_output=True)
    if result.returncode:
        raise CheckoutError(result.stderr.decode(errors="replace").strip() or "git integrity operation failed")
    return result.stdout
