"""Start the Agentic HIL server that the Claude Code plugin bundles.

Claude Code runs this file with `python3 -I`, as the plugin's launch command in
`.mcp.json`, and passes the server's own arguments after it. The file uses only the
standard library, because it runs before any dependency is installed.

The first start creates a virtual environment in the plugin's data directory, or in a
fixed directory under the user's home when Claude Code names none, and installs the
dependencies in `server/requirements.txt`: exactly those wheels, each checked against
its SHA-256 hash, and none built from source. Later starts reuse that environment. The
server itself always comes from this plugin folder, never from the environment.

Standard output carries only the server's MCP messages. Progress goes to standard
error, and a failed step ends with one JSON line on standard error that names the step.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

MINIMUM_PYTHON = (3, 10)
THIS_FILE = Path(__file__).resolve()
SERVER_DIRECTORY = THIS_FILE.parent
LOCK = SERVER_DIRECTORY / "requirements.txt"
SERVE = "--serve-bundled-server"


def fail(step: str, summary: str) -> int:
    print(json.dumps({"ok": False, "step": step, "summary": summary}), file=sys.stderr)
    return 1


def environment_directory(digest: str) -> Path:
    """Where the dependencies live: keyed by the lock's SHA-256 and the Python version, never by a path."""
    data = os.environ.get("CLAUDE_PLUGIN_DATA")
    base = Path(data) if data else Path.home() / ".cache" / "agentic-hil" / "plugin"
    return base / f"server-{digest[:16]}-py{sys.version_info[0]}{sys.version_info[1]}"


def interpreter(environment: Path) -> Path:
    if os.name == "nt":
        return environment / "Scripts" / "python.exe"
    return environment / "bin" / "python"


def install(environment: Path) -> int | None:
    """Create the environment and install the locked wheels into it; None when it is ready.

    Both steps build in a directory of their own name, which becomes the environment only
    after pip succeeds. A start that is interrupted, or one that loses a race with another
    start, never leaves an environment that a later start would reuse. A directory already
    at the environment's name without a usable interpreter is set aside under this start's
    own name and removed once the new environment is in its place.
    """
    partial = environment.with_name(f"{environment.name}.partial-{os.getpid()}")
    environment.parent.mkdir(parents=True, exist_ok=True)
    shutil.rmtree(partial, ignore_errors=True)
    try:
        subprocess.run(
            [sys.executable, "-I", "-m", "venv", str(partial)],
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=sys.stderr,
        )
    except (OSError, subprocess.CalledProcessError) as error:
        shutil.rmtree(partial, ignore_errors=True)
        return fail("venv", f"could not create the server environment ({error}); on Debian and Ubuntu install python3-venv")
    try:
        subprocess.run(
            [
                str(interpreter(partial)),
                "-I",
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "--no-deps",
                "--require-hashes",
                "--only-binary",
                ":all:",
                "-r",
                str(LOCK),
            ],
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=sys.stderr,
        )
    except (OSError, subprocess.CalledProcessError) as error:
        shutil.rmtree(partial, ignore_errors=True)
        return fail("install", f"pip could not install the locked dependencies from server/requirements.txt ({error})")
    try:
        os.rename(partial, environment)
    except OSError:
        if not interpreter(environment).is_file():
            # The directory standing at the environment's name is unusable, so the rename
            # failed on it. Set it aside under this start's own name, then retry the rename.
            stale = environment.with_name(f"{environment.name}.stale-{os.getpid()}")
            shutil.rmtree(stale, ignore_errors=True)
            with contextlib.suppress(OSError):
                os.rename(environment, stale)
            with contextlib.suppress(OSError):
                os.rename(partial, environment)
            shutil.rmtree(stale, ignore_errors=True)
        shutil.rmtree(partial, ignore_errors=True)
        if not interpreter(environment).is_file():
            return fail("install", f"could not move the server environment into {environment}")
    return None


def bootstrap(argv: list[str]) -> int:
    if sys.version_info[:2] < MINIMUM_PYTHON:
        return fail("python", f"Python {MINIMUM_PYTHON[0]}.{MINIMUM_PYTHON[1]} or later is required, not {sys.version.split()[0]}")
    try:
        digest = hashlib.sha256(LOCK.read_bytes()).hexdigest()
    except OSError as error:
        return fail("lock", f"server/requirements.txt cannot be read: {error}")
    environment = environment_directory(digest)
    if not interpreter(environment).is_file():
        status = install(environment)
        if status is not None:
            return status
    # -I keeps the working directory, which is the user's project, off the import path;
    # -B keeps bytecode out of the plugin folder. The server is imported from this folder.
    command = [str(interpreter(environment)), "-I", "-B", str(THIS_FILE), SERVE, *argv]
    if os.name == "nt":
        completed = subprocess.run(command)
        return completed.returncode
    # On POSIX the server replaces this process instead of running as its child. A signal sent
    # to the launcher then reaches the server, which may hold a device lease, and ends it.
    # Buffered text would be lost by the exec, so flush it first; nothing here writes to stdout.
    sys.stdout.flush()
    sys.stderr.flush()
    os.execv(command[0], command)


def serve(argv: list[str]) -> int:
    sys.path.insert(0, str(SERVER_DIRECTORY))
    from agentic_hil.cli import entrypoint

    return entrypoint(argv)


def main(argv: list[str]) -> int:
    if argv[:1] == [SERVE]:
        return serve(argv[1:])
    return bootstrap(argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
