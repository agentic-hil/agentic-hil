"""Shared helpers that must live outside any single test module."""

from __future__ import annotations

import inspect
import json
import math
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pytest

# Captured before any test monkeypatches HOME.
REAL_HOME = Path(os.path.expanduser("~"))
# The profile root on every platform. It used to divert to Local AppData on
# Windows because the trust check refused the per-user Temp ACL; it no longer
# does, and Local AppData was the wrong place anyway: a packaged host process
# has its writes there redirected into its own LocalCache, so the launcher never
# landed where the path said it did.
#
# The pid is in the name so two suites on one machine never share a launcher,
# and so a directory left by a run that never reached its finalizer can be
# judged by the next run rather than accumulating forever (see
# `sweep_stale_launchers`).
LAUNCHER_PREFIX = "agentic-hil-pytest-launcher-"
LAUNCHER_ROOT = REAL_HOME / f"{LAUNCHER_PREFIX}{os.getpid()}"

# The one file every run of the suite on this machine takes before a test
# reads the machine's process table for an agent CLI (#567). `xdist_group`
# keeps those tests on one worker of one run, and a second run, from another
# clone, another worktree or the same checkout, has a scheduler of its own.
# Named from the home read above, before any test has moved it, so every run
# arrives at the same file, beside the one `tools/run_lock.py` keeps for the
# Linux runner.
PROCESS_TABLE_LOCK = REAL_HOME / ".agentic-hil" / "pytest-process-table.lock"
# Windows locks a byte range, and no other handle may read a locked byte, so
# the lock sits well past the record that names its holder: a run that waited
# the lock out reads that record to say who holds it. POSIX `flock` takes the
# whole file and never looks at this.
_PROCESS_TABLE_LOCKED_BYTE = 1 << 20

# Windows, where `os.kill(pid, 0)` is not a liveness probe: CPython maps every
# signal other than the console events onto TerminateProcess, so asking that
# question there kills the run being asked about.
_WINDOWS_SYNCHRONIZE = 0x00100000
_WINDOWS_WAIT_OBJECT_0 = 0x00000000
_WINDOWS_ERROR_INVALID_PARAMETER = 87

# One factor for every wall-clock bound in the suite (#515). A bound says how
# long something may take; on a machine running four other suites it also has to
# say how much of the scheduler it will forgive, and that second number is the
# runner's to set, not the test author's.
TIME_SCALE_VARIABLE = "AGENTIC_HIL_TEST_TIME_SCALE"
# Below 1.0 the factor narrows every bound at once, which is the opposite of
# what a runner setting it wants, and the failures it causes name the code under
# test rather than the factor. Above the maximum every wall-clock assertion in
# the suite is true whatever the product does, so a green run stops meaning
# anything. Both ends are refused where the value can still be read.
TIME_SCALE_MINIMUM = 1.0
TIME_SCALE_MAXIMUM = 100.0


def scaled_time_bound(base: float) -> float:
    """Return ``base`` widened by the runner's one time scale factor.

    With `AGENTIC_HIL_TEST_TIME_SCALE` unset the number comes back untouched, so
    every test keeps the claim it already made and the default suite is the
    suite it was. Set, the factor multiplies the bound, which is how a contended
    host widens every bound the same way from one place.

    An exported but empty value reads as unset, because that is how a CI leg
    spells "not set" when it forwards a variable nobody set. Anything else that
    is not a finite number between `TIME_SCALE_MINIMUM` and `TIME_SCALE_MAXIMUM`
    raises, naming the variable and the value it was given: falling back to 1.0
    would hand a runner that meant to buy slack the narrow bounds back with no
    word about it, which is the silent rerun this exists to end.

    The environment is read on every call rather than at import, so a runner
    that exports the variable after this module is imported still gets it.
    """
    raw = os.environ.get(TIME_SCALE_VARIABLE)
    if raw is None or not raw.strip():
        return float(base)
    try:
        factor = float(raw.strip())
    except ValueError:
        factor = None
    if factor is None or not math.isfinite(factor) or not (TIME_SCALE_MINIMUM <= factor <= TIME_SCALE_MAXIMUM):
        raise ValueError(
            f"{TIME_SCALE_VARIABLE} must be a number between {TIME_SCALE_MINIMUM} and "
            f"{TIME_SCALE_MAXIMUM}, got {raw!r}"
        )
    return float(base) * factor


def publish_atomically(path: str, text: str) -> None:
    """Give ``path`` its whole value in one step, so no reader ever sees it empty.

    ``open(path, "w").write(value)`` puts the name on the disk first and the
    value in it afterwards, and a reader that polls for the name can land in
    between: a loaded `macos-latest` runner read a helper's pid file that existed
    with nothing in it and converted the empty string (issue #395). Writing under
    a temporary name in the same directory and renaming it over the target closes
    that window, because a rename either has happened or has not: the name is
    absent, or it carries the whole value.

    The imports are inside the body because this function's own source is what
    the suite's spawned helpers run. `PUBLISH_ATOMICALLY_SOURCE` is
    `inspect.getsource` of it, so a helper in a fresh interpreter publishes by
    the same rule the parent reads by, without importing anything from the suite
    and without a second copy of the rule to keep in step.
    """
    import os
    import time

    temporary = f"{path}.publishing"
    with open(temporary, "w", encoding="utf-8") as stream:
        stream.write(text)
    # Windows refuses a rename onto a name another process holds open, and a
    # reader polling for the value is exactly such a process. That can only bite
    # a second publication to the same name, since the first one has nothing to
    # replace, but a helper must not die of it either way.
    deadline = time.monotonic() + 5.0
    while True:
        try:
            os.replace(temporary, path)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


PUBLISH_ATOMICALLY_SOURCE = inspect.getsource(publish_atomically)


def published(path: Path) -> bool:
    """Whether ``path`` already carries a value published by the writer above.

    The question a poller has to ask instead of `exists()`. Under the rename a
    name that is there is complete, so the two answers agree; asking for the
    value keeps them agreeing if a helper is ever written back to a plain open.
    """
    try:
        return bool(path.read_text(encoding="utf-8").strip())
    except (FileNotFoundError, PermissionError):
        # Not there yet, or being renamed over on Windows. Both mean "not yet".
        return False


def read_when_published(path: Path, timeout_s: float = 5.0) -> str:
    """Wait for ``path`` to carry a value and return it, stripped.

    The default budget is the one #390's review settled for the same shape: a
    fresh interpreter under `pytest -n auto` can take seconds just to start, so a
    one second wait is not a helper that failed to publish, it is a runner under
    load. Five seconds is a generous multiple of an interpreter start and still
    fails the test rather than hanging it when a helper really never publishes.
    """
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            text = path.read_text(encoding="utf-8").strip()
        except (FileNotFoundError, PermissionError):
            text = ""
        if text:
            return text
        if time.monotonic() >= deadline:
            raise AssertionError(f"{path} carried no published value within {timeout_s}s")
        time.sleep(0.01)


@contextmanager
def hold_the_process_table(holder: str, *, wait_s: float, path: Path = PROCESS_TABLE_LOCK) -> Iterator[None]:
    """Hold the machine's process table for ``holder`` while the body runs (#567).

    Every run of the suite on the machine takes the same lock, so a test that
    plants a process shaped like an agent CLI and a test that asserts none is
    running never read the table at the same time, whichever runs they belong
    to. A run that finds it held waits. One that waits out ``wait_s``, widened
    by the runner's one time scale like every other bound in the suite, fails
    naming the PID and the test holding it, because a bare timeout sends the
    reader after the wrong run.

    The lock is the operating system's, taken on an open file, so it is let go
    when the holding process ends, however it ends: a run killed in the middle
    of a test never leaves the next one waiting for a process that is gone. The
    record naming the holder is only what a waiting run reports. The directory
    is made owner-only when this is the first thing on the machine to need it,
    as `tools/run_lock.py` makes it.
    """
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
    try:
        bound = scaled_time_bound(wait_s)
        deadline = time.monotonic() + bound
        while not _take_the_process_table(descriptor):
            if time.monotonic() >= deadline:
                raise AssertionError(
                    f"the machine's process table is held by {_process_table_holder(path)}, and was not let go "
                    f"within {bound:g}s ({wait_s:g}s widened by {TIME_SCALE_VARIABLE}); the lock is {path}"
                )
            time.sleep(0.1)
        try:
            record = json.dumps({"pid": os.getpid(), "holder": holder}).encode("utf-8")
            os.lseek(descriptor, 0, os.SEEK_SET)
            os.write(descriptor, record)
            os.ftruncate(descriptor, len(record))
            yield
        finally:
            _let_go_of_the_process_table(descriptor)
    finally:
        os.close(descriptor)


def _take_the_process_table(descriptor: int) -> bool:
    """Take the lock if it is free, and say whether it was, without waiting."""
    if os.name == "nt":
        import msvcrt

        os.lseek(descriptor, _PROCESS_TABLE_LOCKED_BYTE, os.SEEK_SET)
        try:
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        except PermissionError:
            # EACCES: another handle holds the byte. Anything else is not an
            # answer about the lock and stays an error.
            return False
        return True
    import fcntl

    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _let_go_of_the_process_table(descriptor: int) -> None:
    """Let go at once, rather than whenever the system gets round to it after the close."""
    if os.name == "nt":
        import msvcrt

        os.lseek(descriptor, _PROCESS_TABLE_LOCKED_BYTE, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    fcntl.flock(descriptor, fcntl.LOCK_UN)


def _process_table_holder(path: Path) -> str:
    """Who the record beside the lock names as its holder, for a run that waited it out."""
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        return f"PID {record['pid']} for {record['holder']}"
    except (OSError, ValueError, KeyError, TypeError) as error:
        return f"a process whose record in the lock could not be read ({error!r})"


def trusted_launcher(monkeypatch: pytest.MonkeyPatch | None = None) -> Path:
    """A launcher the product's trust rule accepts, created once per session.

    The rule rejects an executable that group or other may write, and a CI
    runner's Python lives under a tool cache that hands out exactly such modes,
    so `sys.executable` cannot stand in for an installed launcher: it is
    untrusted there and trusted here, which is why this only ever failed away
    from a developer machine. `tempfile.gettempdir()` is a forbidden root for an
    MCP command, so `tmp_path` cannot hold it either.

    Installation tests can make this launcher answer the version probe.
    """
    launcher = LAUNCHER_ROOT / "bin" / ("agentic-hil.exe" if os.name == "nt" else "agentic-hil")
    if not launcher.is_file():
        launcher.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        launcher.chmod(0o700)

    if monkeypatch is not None:
        from agentic_hil import __version__

        run = subprocess.run

        def run_with_launcher_version(command, *args, **kwargs):
            if command == [str(launcher), "--version"]:
                version = f"{__version__}\n"
                if kwargs.get("text") or kwargs.get("encoding") or kwargs.get("universal_newlines"):
                    return subprocess.CompletedProcess(command, 0, version, "")
                return subprocess.CompletedProcess(command, 0, version.encode(), b"")
            return run(command, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", run_with_launcher_version)

    return launcher


def remove_trusted_launcher() -> None:
    shutil.rmtree(LAUNCHER_ROOT, ignore_errors=True)


def sweep_stale_launchers() -> list[Path]:
    """Remove the launchers of runs that are no longer running, and say which.

    `remove_trusted_launcher` only runs when a session ends on its own terms. A
    run that is killed, crashes, or loses a worker never reaches it, and since
    the name carries the pid, every such run leaves a fresh directory in the
    real home: one bench had collected eighteen of them, one per interrupted run
    over a few weeks. So a session cleans up after its predecessors instead of
    trusting each of them to have cleaned up after itself.

    A directory is removed only when this machine can prove nobody owns it. A
    live pid, a pid this cannot get a readable answer about, a name that carries
    no pid at all, and a directory this process is not allowed to delete are all
    left exactly where they stand. That asymmetry is the whole design: the only
    damage a sweep can do is deleting the launcher a suite running beside this
    one is still using, and every uncertain answer therefore counts as alive.
    """
    removed: list[Path] = []
    for candidate in sorted(LAUNCHER_ROOT.parent.glob(f"{LAUNCHER_PREFIX}*")):
        # This session's own launcher needs no case of its own, which is the one
        # way this differs from the sandbox sweep beside it: that one judges by
        # age, and a long session's own root is exactly what looks old. Liveness
        # cannot make that mistake, because the pid in this run's own name is
        # this very process.
        pid = _launcher_pid(candidate.name)
        if pid is None or process_is_running(pid):
            continue
        try:
            shutil.rmtree(candidate)
        except OSError:
            # Another user's leftover, or one this platform will not let go of
            # while something still holds a file inside it. Not this run's to
            # judge and never a reason to fail a suite, so it stays where it is
            # and is not reported as removed.
            continue
        removed.append(candidate)
    return removed


def _launcher_pid(name: str) -> int | None:
    """The pid a launcher directory's name carries, or None if it carries none.

    Only the exact spelling `LAUNCHER_ROOT` writes counts, ascii digits naming a
    real pid and nothing else. A name that does not parse is not something this
    suite left behind, and a sweep has no business deleting a directory of
    somebody else's that merely shares the prefix. `isdigit` is asked after
    `isascii` because on its own it accepts spellings `int` then refuses,
    superscripts among them.
    """
    suffix = name[len(LAUNCHER_PREFIX) :]
    if not (suffix.isascii() and suffix.isdigit()):
        return None
    pid = int(suffix)
    return pid if pid > 0 else None


def process_is_running(pid: int) -> bool:
    """Whether `pid` is a live process on this machine, without disturbing it.

    The discipline `tools/run_lock.py` settled for exactly this question, spelled
    out again here rather than imported. `tools/` is repository tooling that
    never ships, `tests/conftest.py` imports this module at module scope, and a
    test tree that reaches into `tools/` from there fails to collect out of a
    source distribution; MANIFEST.in says so, and names the file that learned it
    the hard way. What the two must keep in step is the rule, not the code.

    Every uncertain answer is `True`, deliberately: this decides whether a
    directory may be deleted out from under whoever owns it, so "I cannot tell"
    means "leave it alone".
    """
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if os.name == "nt":
        return _windows_process_is_running(pid)
    try:
        # Signal 0 checks for the process without delivering anything. Zero and
        # negative pids are excluded above because they address process groups.
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        # PermissionError says it exists and belongs to somebody else; anything
        # else is an answer this cannot read, and both mean "do not touch it".
        return True
    return True


def _windows_process_is_running(pid: int) -> bool:
    """The same question on Windows, where `os.kill(pid, 0)` would answer it by
    terminating the process. `WaitForSingleObject` on the process handle asks
    without touching it: a live process is unsignalled, an exited one is
    signalled at once. Exit codes are not consulted, because a process that
    exited with 259 is indistinguishable from a running one through
    `GetExitCodeProcess`, and this is the one call site where that matters."""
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
        # Only "no such process" is a dead process. Access denied means it is
        # alive and owned by somebody else, which is still alive.
        return ctypes.get_last_error() != _WINDOWS_ERROR_INVALID_PARAMETER
    try:
        return wait_for_object(handle, 0) != _WINDOWS_WAIT_OBJECT_0
    finally:
        close_handle(handle)


# The process states procfs gives a process that has ended: a zombie, and one
# whose entry is being torn down at the moment it is read.
_ENDED_STATES = ("Z", "X")
_UNREADABLE_STATE = "unknown (its /proc stat could not be read)"


def wait_until_process_ended(
    pid: int,
    timeout_s: float,
    *,
    signal_probe: Callable[[int, int], object] | None = None,
    read_stat: Callable[[int], str] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Wait until `pid` runs nothing any more, or fail naming the state it was left in.

    Ended is the meaning #485 settled for the product's own teardown: a process
    the kernel no longer knows, or one that is a zombie. A zombie runs nothing
    and holds nothing, and `terminate_process_tree` returns as soon as every
    member of the group it ended is one. A descendant orphaned by a leader that
    exited first is not this process's to collect, though, so it stays a zombie
    until init or a subreaper waits for it, and `os.kill(pid, 0)` succeeds on it
    for that whole moment. Asking "does the pid exist" right after the teardown
    therefore asked how fast somebody else's reaper was. That is the working
    hypothesis for the one failure of #746, whose exception was never read, not
    an observed cause; the question was the wrong one either way. So the state
    is read out of `/proc/<pid>/stat`, split
    after the command name's last parenthesis as `agentic_hil.process` reads it,
    and a `Z` or `X` there counts as ended.

    A host without that file, macOS among them, cannot tell a zombie from a
    running process, so there an unreadable stat counts as still running and
    the wait lasts until the reaper has been past and the probe answers that the
    pid is gone. `timeout_s` is what that wait is allowed; a process still
    running at the end of it fails, naming the pid and the last state seen.

    This is not `process_is_running`, and must not become it: that one decides
    whether a directory may be deleted from under its owner, so every uncertain
    answer there is "running", a zombie included.

    The probes are parameters so the decision can be driven without a process.
    The default signal probe is `os.kill`, which is not a probe on Windows (see
    `_WINDOWS_SYNCHRONIZE` above), so a caller there has to pass its own.
    """
    if signal_probe is None:
        if os.name == "nt":
            raise RuntimeError("wait_until_process_ended needs a signal_probe on Windows, where os.kill terminates the process")
        signal_probe = os.kill
    if read_stat is None:
        read_stat = _read_proc_stat
    deadline = clock() + timeout_s
    while True:
        state = _process_state(pid, signal_probe, read_stat)
        if state is None or state in _ENDED_STATES:
            return
        if clock() >= deadline:
            raise AssertionError(f"pid {pid} was still running after {timeout_s:g}s, last seen in state {state}")
        sleep(0.02)


def _process_state(pid: int, signal_probe: Callable[[int, int], object], read_stat: Callable[[int], str]) -> str | None:
    """The state letter `pid` is in, None once the kernel no longer knows it."""
    try:
        signal_probe(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        # Somebody else's process under the same number: present, and judged by
        # its state like any other.
        pass
    try:
        return read_stat(pid).rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return _UNREADABLE_STATE


def _read_proc_stat(pid: int) -> str:
    with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as handle:
        return handle.read()


REDACTED_VALUE = "[redacted]"
# An `sn=` argument, as STM32CubeProgrammer takes it on its command line and
# echoes it in its error text. The lookbehind keeps `ssn=` and `port_sn=` out.
# The value is the run of non-space characters after it, so a value of any
# shape is read, not only hex.
CUBEPROGRAMMER_SN_ARGUMENT = re.compile(r"(?<![A-Za-z0-9_])sn=(\S*)", re.IGNORECASE)
# The banner line the CLI prints with the probe's serial, `ST-LINK SN  : <value>`,
# with whatever spacing it uses. Matched to the end of its line, so a value that
# contains spaces is read whole.
CUBEPROGRAMMER_SN_BANNER = re.compile(r"ST-?LINK[ \t]+SN[ \t]*:[ \t]*(.*)", re.IGNORECASE)


def unredacted_serials(recording: dict) -> list[str]:
    """Each probe serial a CubeProgrammer recording shows that is not `[redacted]`.

    Reads the recording's ``argv``, ``stdout`` and ``stderr``, the fields the
    probe's serial can reach. An ``sn=`` value other than exactly `[redacted]`
    is a finding, and so is an ``ST-LINK SN`` banner line whose value is not
    `[redacted]`. Each finding is labelled by its field, for example
    ``"argv[5]: sn=..."`` or ``"stdout: ST-LINK SN  : ..."``. Other placeholders,
    such as ``[staging]``, match neither pattern and are not findings.
    """
    argv = recording["argv"]
    stdout = recording["stdout"]
    stderr = recording["stderr"]
    assert isinstance(argv, list) and all(isinstance(item, str) for item in argv), argv
    assert isinstance(stdout, str), stdout
    assert isinstance(stderr, str), stderr
    fields = [(f"argv[{index}]", item) for index, item in enumerate(argv)]
    fields += [("stdout", stdout), ("stderr", stderr)]
    findings: list[str] = []
    for label, text in fields:
        for match in CUBEPROGRAMMER_SN_ARGUMENT.finditer(text):
            if match.group(1) != REDACTED_VALUE:
                findings.append(f"{label}: {match.group(0)}")
        for match in CUBEPROGRAMMER_SN_BANNER.finditer(text):
            if match.group(1).strip() != REDACTED_VALUE:
                findings.append(f"{label}: {match.group(0)}")
    return findings


# What the interpreter of a child runs before `-m agentic_hil`, when this text is
# written as sitecustomize.py on the child's PYTHONPATH. Two helpers do that:
# `bench_workspace` in tests/test_run_lifecycle.py, for the children a test using
# that workspace starts (the detached worker among them), and `doctor_command` in
# tests/test_picotool_backend.py, for the doctor child. It gives the child the
# machine device-lock root of the test process that started it, read from
# AGENTIC_HIL_TEST_MACHINE_DEVICE_LOCK_ROOT, so both resolve their locks in the
# same place (#1077). It prints nothing and imports nothing from tests/: the same
# PYTHONPATH reaches every child the test starts, the fake debugger processes
# among them.
WORKER_SITECUSTOMIZE = """\
import os

_root = os.environ.get("AGENTIC_HIL_TEST_MACHINE_DEVICE_LOCK_ROOT")
if _root is not None:
    import pathlib

    from agentic_hil import bench

    bench.MACHINE_DEVICE_LOCK_ROOT = pathlib.Path(_root)
"""
