"""Write the copy of the Agentic HIL server that the Claude Code plugin runs.

The plugin's first start runs the package bundled in its own folder, so a reviewer can
read the exact code a user executes, and installs the dependencies named in the copy of
the lock file. Both copies are written here from their sources, byte for byte:

- plugins/agentic-hil/server/agentic_hil/ takes the Python modules, and the JSON schemas
  and templates, of src/agentic_hil.
- plugins/agentic-hil/server/requirements.txt takes requirements/runtime.txt.

Run it from anywhere after a change to src/agentic_hil or requirements/runtime.txt:

    python tools/sync_plugin_server.py

The bundled package is rebuilt from scratch on each run, so a file that left the source
does not stay in the plugin. tests/test_plugin_route.py fails until the copy matches.
"""

from __future__ import annotations

import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE_PACKAGE = ROOT / "src" / "agentic_hil"
SOURCE_LOCK = ROOT / "requirements" / "runtime.txt"
BUNDLE = ROOT / "plugins" / "agentic-hil" / "server"
BUNDLED_PACKAGE = BUNDLE / "agentic_hil"
BUNDLED_LOCK = BUNDLE / "requirements.txt"
JSON_DIRECTORIES = frozenset({"schemas", "templates"})


def shipped(relative: Path) -> bool:
    """Whether the server loads a file under the package: Python modules, and the JSON schemas and templates."""
    if relative.suffix == ".py":
        return True
    return relative.suffix == ".json" and relative.parts[0] in JSON_DIRECTORIES


def shipped_files() -> dict[Path, Path]:
    """Each shipped source file, keyed by its path under the package."""
    found: dict[Path, Path] = {}
    for path in sorted(SOURCE_PACKAGE.rglob("*")):
        relative = path.relative_to(SOURCE_PACKAGE)
        if path.is_file() and "__pycache__" not in relative.parts and shipped(relative):
            found[relative] = path
    if not found:
        raise SystemExit(f"no server files found under {SOURCE_PACKAGE.relative_to(ROOT).as_posix()}")
    return found


def write_copy() -> int:
    """Rebuild the bundled package and its lock copy; return the number of package files written."""
    files = shipped_files()
    if BUNDLED_PACKAGE.exists():
        shutil.rmtree(BUNDLED_PACKAGE)
    for relative, source in files.items():
        target = BUNDLED_PACKAGE / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    BUNDLE.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(SOURCE_LOCK, BUNDLED_LOCK)
    return len(files)


def main() -> int:
    count = write_copy()
    print(
        f"wrote {count} files to {BUNDLED_PACKAGE.relative_to(ROOT).as_posix()} "
        f"and {BUNDLED_LOCK.relative_to(ROOT).as_posix()}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
