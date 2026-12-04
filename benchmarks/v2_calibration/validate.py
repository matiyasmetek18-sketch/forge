from __future__ import annotations

from pathlib import Path
import tomllib

from forge.validation import validate_task


def validate_calibration(root: Path) -> None:
    root = root.resolve()
    manifest = tomllib.loads((root / "generated" / "manifest.toml").read_text(encoding="utf-8"))
    failures = []
    for name in manifest["tasks"]:
        task = Path(name)
        ok, message = validate_task(task, Path(manifest["db"]), repeats=3)
        print(f"{task.stem}: {message}")
        if not ok:
            failures.append(task.stem)
    if failures:
        raise RuntimeError("calibration validation failed: " + ", ".join(failures))


if __name__ == "__main__":
    validate_calibration(Path(__file__).resolve().parent)
