"""Self-contained zero-API-key end-to-end Forge quickstart entrypoint."""

from __future__ import annotations

from pathlib import Path
import sys


def _ensure_forge_on_path() -> None:
    try:
        import forge  # noqa: F401
    except ImportError:
        repo_root = Path(__file__).resolve().parents[2]
        sys.path.insert(0, str(repo_root / "src"))


_ensure_forge_on_path()

from forge.quickstart import main, run_demo  # noqa: E402

__all__ = ["main", "run_demo"]

if __name__ == "__main__":
    raise SystemExit(main())
