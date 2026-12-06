from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import tempfile
from typing import Iterator


class CheckoutError(Exception):
    """Disposable snapshot setup failed."""


@contextmanager
def disposable_snapshot(repo_path: Path, base_commit: str) -> Iterator[tuple[Path, str, str]]:
    root = Path(tempfile.mkdtemp(prefix="forge-snapshot-"))
    checkout = root / "checkout"
    checkout.mkdir()
    env = _git_environment(root)
    try:
        raw_entries = _git(repo_path, ["ls-tree", "-r", "-z", base_commit], env)
        entries: list[tuple[str, str, str]] = []
        for entry in raw_entries.split(b"\0"):
            if not entry:
                continue
            info, name = entry.split(b"\t", 1)
            mode, kind, oid = info.decode("ascii").split()
            if kind != "blob" or mode not in {"100644", "100755", "120000"}:
                raise CheckoutError(f"unsupported Git tree entry: {os.fsdecode(name)}")
            rel = os.fsdecode(name)
            entries.append((mode, oid, rel))

        _git(checkout, ["init", "-q", "--initial-branch=main"], env)
        if entries:
            blobs = _batch_cat_blobs(repo_path, [oid for _, oid, _ in entries], env)
            for (mode, _, rel), content in zip(entries, blobs):
                target = _safe_target(checkout, rel)
                if mode == "120000":
                    target.symlink_to(os.fsdecode(content))
                else:
                    target.write_bytes(content)
                    target.chmod(0o755 if mode == "100755" else 0o644)
            _git(checkout, ["add", "-f", "-A"], env)

        tree = _git(checkout, ["write-tree"], env).decode("ascii").strip()
        base_tree = _git(repo_path, ["rev-parse", f"{base_commit}^{{tree}}"], env).decode("ascii").strip()
        if tree != base_tree:
            raise CheckoutError("exported snapshot tree differs from base_commit")
        snapshot_commit = _git(checkout, ["commit-tree", tree, "-m", "Forge task snapshot"], env).decode("ascii").strip()
        _git(checkout, ["update-ref", "refs/heads/main", snapshot_commit], env)
        yield checkout, snapshot_commit, tree
    except subprocess.CalledProcessError as exc:
        raise CheckoutError(exc.stderr.decode(errors="replace").strip() or "Git snapshot setup failed") from exc
    finally:
        _force_rmtree(root)


def _force_rmtree(root: Path) -> None:
    def on_error(func, path: str, _exc_info) -> None:
        target = Path(path)
        try:
            if target.parent.exists():
                os.chmod(target.parent, 0o700)
            if not target.is_symlink():
                os.chmod(target, 0o700 if target.is_dir() else 0o600)
        except OSError:
            pass
        func(path)

    if root.exists():
        if sys.version_info >= (3, 12):
            shutil.rmtree(root, onexc=on_error)
        else:
            shutil.rmtree(root, onerror=on_error)


def _batch_cat_blobs(repo_path: Path, oids: list[str], env: dict[str, str]) -> list[bytes]:
    payload = ("\n".join(oids) + "\n").encode("ascii")
    raw = _git(repo_path, ["cat-file", "--batch"], env, data=payload)
    blobs: list[bytes] = []
    pos = 0
    for expected_oid in oids:
        newline = raw.find(b"\n", pos)
        if newline == -1:
            raise CheckoutError(f"truncated git cat-file header for {expected_oid}")
        header = raw[pos:newline].decode("ascii", errors="replace").split()
        pos = newline + 1
        if len(header) != 3 or header[1] != "blob":
            raise CheckoutError(f"unexpected git cat-file object for {expected_oid}: {' '.join(header)}")
        size = int(header[2])
        end = pos + size
        if end > len(raw):
            raise CheckoutError(f"truncated git cat-file body for {expected_oid}")
        blobs.append(raw[pos:end])
        pos = end + 1  # skip trailing newline
    return blobs


def _safe_target(checkout: Path, rel: str) -> Path:
    path = PurePosixPath(rel)
    if path.is_absolute() or not path.parts or any(part in {".", "..", ".git"} for part in path.parts):
        raise CheckoutError(f"unsafe Git tree path: {rel}")
    parent = checkout
    for part in path.parts[:-1]:
        parent /= part
        if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
            raise CheckoutError(f"unsafe Git tree path: {rel}")
        parent.mkdir(exist_ok=True)
    target = parent / path.parts[-1]
    if target.exists() or target.is_symlink():
        raise CheckoutError(f"duplicate Git tree path: {rel}")
    return target


def _git_environment(root: Path) -> dict[str, str]:
    git_home = root / "git-home"
    git_home.mkdir()
    return {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(git_home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "Forge Snapshot",
        "GIT_AUTHOR_EMAIL": "forge@localhost",
        "GIT_COMMITTER_NAME": "Forge Snapshot",
        "GIT_COMMITTER_EMAIL": "forge@localhost",
    }


def _git(cwd: Path, args: list[str], env: dict[str, str], data: bytes | None = None) -> bytes:
    result = subprocess.run(["git", "-C", str(cwd), *args], input=data, capture_output=True, env=env, check=True)
    return result.stdout
