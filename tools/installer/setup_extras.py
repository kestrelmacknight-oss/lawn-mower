"""Run by the Lawn Mower installer, with the bundled Python, after it downloads the optional parts.

  setup_extras.py gpu   <gpu dir>   <key> <wheel>...   unpack the NVIDIA wheels into <gpu dir>
  setup_extras.py model <model dir> <key> <file>...    move the downloaded model files into <model dir>

The installer has already checked every file's SHA-256. <key> is written to installed.txt in the
target folder, so a later install or update can skip downloads it already has.
Writes a log to install-extras.log in the app folder.
"""
from __future__ import annotations

import shutil
import sys
import traceback
import zipfile
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
LOG = APP / "install-extras.log"


def log(msg: str) -> None:
    with LOG.open("a", encoding="utf-8") as f:
        f.write(msg + "\n")


def fresh(target: Path) -> None:
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)


def install_gpu(target: Path, key: str, wheels: list[Path]) -> None:
    fresh(target)
    for w in wheels:
        with zipfile.ZipFile(w) as z:
            z.extractall(target)  # these wheels are only DLLs and package markers: nothing to run
        log(f"unpacked {w.name}")
    (target / "installed.txt").write_text(key, encoding="utf-8")


def install_model(target: Path, key: str, files: list[Path]) -> None:
    fresh(target)
    for f in files:
        name = f.name.removeprefix("model-")  # the installer prefixes downloads to keep them apart
        shutil.move(str(f), str(target / name))
        log(f"added {name}")
    (target / "installed.txt").write_text(key, encoding="utf-8")


def main() -> int:
    kind, target, key, *files = sys.argv[1:]
    paths = [Path(p) for p in files]
    log(f"--- {kind} -> {target}")
    try:
        (install_gpu if kind == "gpu" else install_model)(Path(target), key, paths)
        log("done")
        return 0
    except Exception:
        log(traceback.format_exc())
        return 1


if __name__ == "__main__":
    sys.exit(main())
