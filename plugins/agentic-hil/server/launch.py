"""Start the Agentic HIL server that the Claude Code plugin bundles.

Claude Code runs this file with `python3 -I`, as the plugin's launch command in
`.mcp.json`, and passes the server's own arguments after it. The file uses only the
standard library, because it runs before any dependency is installed.

The first start creates a virtual environment in the plugin's data directory, or in a
fixed directory under the user's home when Claude Code names none, and installs the
dependencies in `server/requirements.txt`: exactly those wheels, each checked against
its SHA-256 hash, and none built from source. Later starts reuse that environment while
its interpreter is usable and rebuild it otherwise. Every start also removes the partial
environments left by earlier starts whose processes have ended and leaves those of processes
still running. The server itself always comes from this plugin folder, never from the
environment.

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
_WINDOWS_INTERPRETER_PROBE_TIMEOUT_S = 5.0
_WINDOWS_SYNCHRONIZE = 0x00100000
_WINDOWS_WAIT_OBJECT_0 = 0x00000000
_WINDOWS_ERROR_INVALID_PARAMETER = 87
# The largest pid that `os.kill` and a Windows DWORD both accept. A name that carries a larger
# number is not a pid this launcher wrote, so the sweep leaves it alone rather than fail on it.
_LARGEST_PID = 2**31 - 1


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


def interpreter_is_usable(environment: Path) -> bool:
    """Check that the interpreter is present and, on Windows, can start."""
    executable = interpreter(environment)
    if not executable.is_file():
        return False
    if os.name != "nt":
        return True

    from agentic_hil.childenv import child_environment
    from agentic_hil.process import CHILD_REAP_TIMEOUT_S, spawn_managed_process, terminate_process_tree

    # The redirector starts the base interpreter as a child. Contain both so they
    # have exited before recovery tries to replace the environment.
    try:
        probe = spawn_managed_process(
            [str(executable), "-I", "-c", "pass"],
            env=child_environment(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return False
    try:
        return probe.wait(timeout=_WINDOWS_INTERPRETER_PROBE_TIMEOUT_S) == 0
    except (OSError, subprocess.TimeoutExpired):
        return False
    finally:
        terminate_process_tree(probe, CHILD_REAP_TIMEOUT_S)


def install(environment: Path) -> int | None:
    """Create the environment and install the locked wheels into it; None when it is ready.

    Both steps build in a directory of their own name, which becomes the environment only
    after pip succeeds. A start that is interrupted, or one that loses a race with another
    start, never leaves an environment that a later start would reuse. A directory already
    at the environment's name without a usable interpreter is set aside under this start's
    own name and removed once the new environment is in its place. A partial directory that
    a start leaves behind when its process ends without reaching the cleanup below is removed
    by a later start; see `remove_ended_partials`.
    """
    from agentic_hil.childenv import PIP_ENV, child_environment

    partial = environment.with_name(f"{environment.name}.partial-{os.getpid()}")
    environment.parent.mkdir(parents=True, exist_ok=True)
    shutil.rmtree(partial, ignore_errors=True)
    try:
        subprocess.run(
            [sys.executable, "-I", "-m", "venv", str(partial)],
            env=child_environment(),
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
            env=child_environment(PIP_ENV),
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
        if not interpreter_is_usable(environment):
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
        if not interpreter_is_usable(environment):
            return fail("install", f"could not move the server environment into {environment}")
    return None


def remove_ended_partials(environment: Path) -> None:
    """Remove each `<environment>.partial-<pid>` beside `environment` whose process has ended.

    A start builds its environment in a partial directory named after its own pid, and only
    its own cleanup removes that directory. A start that its host stops, as Claude Code does
    to a first start that hits its connect timeout, never reaches that cleanup, and no later
    start clears another pid's name. So every start clears the names of pids that are no longer
    running. A directory whose pid is still running belongs to a start that is still installing,
    and it is left alone, as is any name whose suffix is not a pid.

    The sweep never fails the start. A parent directory that does not exist yet, as on a first
    start, or cannot be read, has nothing to remove, and a directory that cannot be removed stays.
    """
    prefix = f"{environment.name}.partial-"
    try:
        entries = list(environment.parent.iterdir())
    except OSError:
        return
    for entry in entries:
        if not entry.name.startswith(prefix):
            continue
        suffix = entry.name[len(prefix) :]
        # The length is checked before `int` reads it, because a very long run of digits is not a pid
        # this launcher wrote and `int` refuses to convert one.
        if not (suffix.isascii() and suffix.isdigit()) or len(suffix) > len(str(_LARGEST_PID)):
            continue
        pid = int(suffix)
        if pid <= 0 or pid > _LARGEST_PID or process_is_running(pid):
            continue
        shutil.rmtree(entry, ignore_errors=True)


def process_is_running(pid: int) -> bool:
    """Whether `pid` is a live process on this machine, without disturbing it.

    The rule `tools/run_lock.py` and `tests/support.py` settled, spelled out again here because
    this file runs before any dependency is installed and cannot import from `tools/` or `tests/`.
    What those copies must keep in step is the rule, not the code.

    Every uncertain answer is `True`, deliberately: this decides whether a directory may be
    removed out from under the start that owns it, so "I cannot tell" means "leave it alone".
    """
    if os.name == "nt":
        return _windows_process_is_running(pid)
    try:
        # Signal 0 checks for the process without delivering anything.
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        # PermissionError says the process exists and belongs to somebody else; anything else
        # is an answer this cannot read. Both mean "do not touch it".
        return True
    return True


def _windows_process_is_running(pid: int) -> bool:
    """The same question on Windows, where `os.kill(pid, 0)` would terminate the process.

    `WaitForSingleObject` on the process handle asks without touching it: a live process is
    unsignalled and an exited one is signalled at once. Exit codes are not consulted, because a
    process that exited with 259 looks the same as a running one through `GetExitCodeProcess`.
    """
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    open_process = kernel32.OpenProcess
    open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    open_process.restype = wintypes.HANDLE
    wait_for_object = kernel32.WaitForSingleObject
    wait_for_object.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    wait_for_object.restype = wintypes.DWORD
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL

    handle = open_process(_WINDOWS_SYNCHRONIZE, False, pid)
    if not handle:
        # Only "no such process" is a dead process. Access denied means it is alive and owned by
        # somebody else, which is still alive.
        return ctypes.get_last_error() != _WINDOWS_ERROR_INVALID_PARAMETER
    try:
        return wait_for_object(handle, 0) != _WINDOWS_WAIT_OBJECT_0
    finally:
        close_handle(handle)


def bootstrap(argv: list[str]) -> int:
    if sys.version_info[:2] < MINIMUM_PYTHON:
        return fail("python", f"Python {MINIMUM_PYTHON[0]}.{MINIMUM_PYTHON[1]} or later is required, not {sys.version.split()[0]}")
    from agentic_hil.childenv import PLUGIN_SERVER_ENV, child_environment

    try:
        digest = hashlib.sha256(LOCK.read_bytes()).hexdigest()
    except OSError as error:
        return fail("lock", f"server/requirements.txt cannot be read: {error}")
    environment = environment_directory(digest)
    remove_ended_partials(environment)
    if not interpreter_is_usable(environment):
        status = install(environment)
        if status is not None:
            return status
    # -I keeps the working directory, which is the user's project, off the import path;
    # -B keeps bytecode out of the plugin folder. The server is imported from this folder.
    command = [str(interpreter(environment)), "-I", "-B", str(THIS_FILE), SERVE, *argv]
    env = child_environment(PLUGIN_SERVER_ENV)
    if os.name == "nt":
        completed = subprocess.run(command, env=env)
        return completed.returncode
    # On POSIX the server replaces this process instead of running as its child. A signal sent
    # to the launcher then reaches the server, which may hold a device lease, and ends it.
    # Buffered text would be lost by the exec, so flush it first; nothing here writes to stdout.
    sys.stdout.flush()
    sys.stderr.flush()
    os.execve(command[0], command, env)


def serve(argv: list[str]) -> int:
    from agentic_hil.cli import entrypoint

    return entrypoint(argv)


def main(argv: list[str]) -> int:
    # Isolated Python omits the script directory. Load the bundled package from
    # the plugin's own files for both bootstrap settings and the server.
    sys.path.insert(0, str(SERVER_DIRECTORY))
    sys.dont_write_bytecode = True
    if argv[:1] == [SERVE]:
        return serve(argv[1:])
    return bootstrap(argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
