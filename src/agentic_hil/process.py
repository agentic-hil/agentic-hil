from __future__ import annotations

import ctypes
import os
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import cache
from typing import Any

from agentic_hil.childenv import child_environment

CHILD_REAP_TIMEOUT_S = 5.0
_PROCESS_RECORDS: dict[int, ManagedProcessRecord] = {}
_PROCESS_RECORDS_LOCK = threading.RLock()
_PROCESS_OWNER: ContextVar[str | None] = ContextVar("agentic_hil_process_owner", default=None)
# Marks a child as one this module spawned suspended and therefore owes a
# resume. Nothing outside this module can hand it out, which is what keeps the
# registration half from being called on its own.
_SPAWN_TOKEN = object()


@dataclass(frozen=True)
class ProcessImage:
    """One running process, by the executable file it was started from.

    ``created_ns`` is the process creation time in 100-nanosecond ticks, or 0
    where the platform did not report one. It exists so a parent link can be
    checked: a pid is reused once its process exits, and a "parent" younger
    than its child is a different process that inherited the number.

    ``launch_arguments`` are the first two arguments the process was started
    with, and ``virtual_env`` is the ``VIRTUAL_ENV`` its environment carries.
    Both exist because ``image`` alone cannot say which installation a process
    on a POSIX host belongs to: a virtual environment's ``bin/python`` is a
    symlink to the system interpreter, so ``/proc/<pid>/exe`` resolves outside
    the environment for every process that environment starts. Only the first
    two arguments are kept, because those are the two an interpreter can be
    named by, and a whole command line is somebody's private argument list this
    has no reason to hold. Both are empty on a host that does not publish them.
    """

    pid: int
    parent_pid: int
    image: str
    created_ns: int = 0
    launch_arguments: tuple[str, ...] = ()
    virtual_env: str = ""


@dataclass
class ManagedProcessRecord:
    child: subprocess.Popen
    owner_marker: str | None = None
    state: str = "starting"
    cleanup_errors: list[str] = field(default_factory=list)


def spawn_managed_process(args: Any, **kwargs: Any) -> subprocess.Popen:
    """Start a contained child and hand it back running.

    Spawning, containment and resumption are one call because they were once
    three, and two of them were optional-looking. On Windows the child is born
    suspended so that no instruction of it executes before it is inside a
    kill-on-close Job Object, which is the only way a descendant that outlives
    its parent still dies with this run. A caller that took the creation flags
    and skipped the containment got a child frozen forever: alive, silent, no
    output to read and no exit code to classify. That is not a mistake a
    docstring prevents, so the two halves are private below and this function
    is the only thing that calls them, in the only order that works.

    Process-group and detachment flags are the contract, not a parameter: pass
    them and this refuses rather than letting a caller re-open the hole from
    the outside. For a child that must outlive this run's containment, use
    :func:`spawn_detached_process`, which says so in its name.
    """
    _reject_creation_kwargs("spawn_managed_process", kwargs)
    child = subprocess.Popen(args, **kwargs, **_process_group_kwargs())
    child._agentic_hil_spawn_token = _SPAWN_TOKEN
    with _PROCESS_RECORDS_LOCK:
        _PROCESS_RECORDS[id(child)] = ManagedProcessRecord(child, owner_marker=_PROCESS_OWNER.get())
    try:
        return _register_process_group(child)
    except BaseException as primary_error:
        if os.name == "nt":
            raise
        try:
            terminate_process_tree(child, CHILD_REAP_TIMEOUT_S)
        except BaseException as cleanup_error:
            primary_error.args = (*primary_error.args, f"Process registration cleanup error: {cleanup_error}")
        raise


def spawn_detached_process(args: Any, **kwargs: Any) -> subprocess.Popen:
    """Start a child that must outlive the run that started it.

    The opposite trade from :func:`spawn_managed_process`, and the difference is
    the whole reason this exists as its own name rather than as a flag. This
    child gets process-group isolation *without* the containment: its own group,
    so a Ctrl-C in the starting run's console does not take it out, and on
    Windows no console of its own, since nobody is at a terminal for it. It is
    not born suspended, it joins no Job Object, and it is not in this run's
    managed records, so no cleanup sweep reaps it when the run that happened to
    start it ends.

    That is what a shared broker needs: one that died with the handle of
    whichever run attached first would not be a shared bus, because the second
    participant would lose the medium when the first one's run ended. A child
    spawned here is bounded by its own rules instead, and owning those rules is
    the caller's job: nothing in this module will end it.
    """
    _reject_creation_kwargs("spawn_detached_process", kwargs)
    return subprocess.Popen(args, **kwargs, **_detached_process_kwargs())


def _reject_creation_kwargs(function_name: str, kwargs: dict[str, Any]) -> None:
    """Refuse the creation flags that are this module's to decide.

    A caller passing these is trying to hold half the contract again, whether or
    not they know it: on Windows a hand-built ``creationflags`` either drops the
    suspended start that makes containment safe, or keeps it and leaves the
    child frozen. Both are the bug this surface exists to remove, so they raise
    here instead of merging into something plausible.
    """
    named = [key for key in ("creationflags", "start_new_session") if key in kwargs]
    if named:
        raise TypeError(
            f"{function_name}() sets {' and '.join(named)} itself; passing it would break the spawn contract. "
            "Use spawn_managed_process() for a child contained by this run, or spawn_detached_process() for one that outlives it."
        )


def current_process_owner() -> str | None:
    return _PROCESS_OWNER.get()


@contextmanager
def managed_process_owner(owner_marker: str):
    reset_token = _PROCESS_OWNER.set(owner_marker)
    try:
        yield
    finally:
        _PROCESS_OWNER.reset(reset_token)


def _process_group_kwargs() -> dict[str, object]:
    """Creation flags for a contained child: own group, and born suspended on Windows.

    Private, and callable in practice only by :func:`spawn_managed_process`,
    because ``CREATE_SUSPENDED`` (0x4) is an obligation rather than an option:
    whoever spawns with it owes the child a resume, and the resume lives in
    :func:`_register_process_group`.
    """
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | 0x00000004}
    return {"start_new_session": True}


def _detached_process_kwargs() -> dict[str, object]:
    """Creation flags for a child that outlives its spawner: own group, hidden console, not suspended.

    ``CREATE_NO_WINDOW`` rather than ``DETACHED_PROCESS``, and the difference is
    the grandchildren: a detached child has no console at all, so Windows
    allocates every console-subsystem child it spawns a fresh visible window,
    which turned a detached test run into a stream of consoles popping over the
    operator's desktop. A hidden console is inherited by those children instead,
    and nothing appears."""
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
    return {"start_new_session": True}


def _register_process_group(child: subprocess.Popen) -> subprocess.Popen:
    """Contain a child spawned by this module, and on Windows resume it.

    Refuses any child it was not handed by :func:`spawn_managed_process`. The
    token is not paperwork: this function's Windows path assumes the child is
    suspended and unblocks it, so calling it on a child spawned elsewhere either
    resumes a thread that was already running or leaves a frozen one frozen with
    the caller believing it was handled.
    """
    if getattr(child, "_agentic_hil_spawn_token", None) is not _SPAWN_TOKEN:
        raise RuntimeError(
            "Process group registration is not a standalone step: it resumes a child that spawn_managed_process() "
            "started suspended. Call spawn_managed_process() instead, or spawn_detached_process() for a child that "
            "must outlive this run."
        )
    with _PROCESS_RECORDS_LOCK:
        record = _PROCESS_RECORDS.setdefault(id(child), ManagedProcessRecord(child, owner_marker=_PROCESS_OWNER.get()))
    if os.name == "nt":
        job_handle: int | None = None
        try:
            job_handle = _create_windows_kill_job(child)
            if not isinstance(job_handle, int):
                raise OSError("Windows Job Object setup returned no containment handle.")
            child._agentic_hil_job_handle = job_handle
            _resume_windows_process(child)
        except BaseException as primary_error:
            cleanup_errors = _abort_windows_registration(child, job_handle)
            if cleanup_errors:
                record.state = "cleanup_pending"
                record.cleanup_errors.extend(cleanup_errors)
                details = "; ".join(cleanup_errors)
                raise RuntimeError(f"Windows process registration failed and cleanup remains unconfirmed: {details}") from primary_error
            _forget_process(child)
            raise
    else:
        try:
            child_pgid = os.getpgid(child.pid)
        except ProcessLookupError:
            child_pgid = child.pid
        child._agentic_hil_pgid = child_pgid
    record.state = "running"
    return child


def terminate_process_tree(child: subprocess.Popen, timeout_s: float, *, graceful: bool = True) -> None:
    """End the child and everything it started, and confirm they are gone.

    ``graceful`` first asks the tree to stop (SIGTERM on POSIX) and kills only
    what ignores the request. ``graceful=False`` kills straight away, for a
    process whose own shutdown does something the caller must not let happen:
    ST-LINK_gdbserver resumes the core on SIGTERM, and only an immediate kill
    leaves a halted core halted. Windows always ends the tree without a
    request, so the flag changes nothing there.
    """
    try:
        _terminate_process_tree(child, timeout_s, graceful=graceful)
    except BaseException as error:
        with _PROCESS_RECORDS_LOCK:
            record = _PROCESS_RECORDS.setdefault(id(child), ManagedProcessRecord(child, owner_marker=_PROCESS_OWNER.get()))
            record.state = "cleanup_pending"
            record.cleanup_errors.append(f"{type(error).__name__}: {error}")
        raise


def _terminate_process_tree(child: subprocess.Popen, timeout_s: float, *, graceful: bool = True) -> None:
    if os.name == "nt":
        if getattr(child, "_agentic_hil_tree_reaped", False) is True:
            _forget_process(child)
            return
        job_handle = getattr(child, "_agentic_hil_job_handle", None)
        if isinstance(job_handle, int):
            _terminate_windows_job(job_handle)
            if not _wait_for_windows_job(job_handle, timeout_s):
                raise RuntimeError("Windows Job Object retained active processes after termination.")
            _close_windows_handle(job_handle)
            child._agentic_hil_job_handle = None
            child.wait(timeout=max(0.1, timeout_s))
            child._agentic_hil_tree_reaped = True
            _forget_process(child)
            return
        if child.poll() is not None:
            raise RuntimeError("Windows process tree was not registered before its leader exited.")
        command = ["taskkill", "/PID", str(child.pid), "/T", "/F"]
        subprocess.run(command, env=child_environment(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        try:
            child.wait(timeout=max(0.1, timeout_s))
        except subprocess.TimeoutExpired:
            subprocess.run(command, env=child_environment(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            child.wait(timeout=max(0.1, timeout_s))
        if child.poll() is None:
            raise RuntimeError("Windows process tree remained active after taskkill.")
        child._agentic_hil_tree_reaped = True
        _forget_process(child)
        return

    child_pgid = _child_process_group(child)
    if child_pgid is None or child_pgid == os.getpgrp():
        _terminate_single_child(child, timeout_s, graceful=graceful)
        _forget_process(child)
        return

    # SIGTERM for a clean stop, then SIGKILL for whatever ignored it, and after
    # each the membership question: has the group actually emptied.
    #
    # A signal that could not be delivered is not by itself the failure, and
    # letting that error out before asking anything else is what made a torn-down
    # helper look like a survivor. Darwin answers EPERM, not ESRCH, for a group
    # the kernel still knows but whose remaining members are all zombies: its
    # group iterator skips zombies, and a pass that signalled nobody is reported
    # as a permission failure under POSIX conformance rather than as an empty
    # group. Every teardown here walks through that state by design, because the
    # leader is a zombie from the moment it dies until the wait below collects it
    # and a descendant the SIGTERM killed is one until init collects it. So the
    # delivery error routinely describes a tree that is already gone, and the
    # session close above it turned that into a helper that "remains registered
    # for cleanup retry": an operator sent looking for a process that is not
    # there, and a bus held for it.
    #
    # The question that decides the answer is the membership one, so it is asked
    # first either way and the delivery error is reported only when the group also
    # refuses to read empty. That swallows nothing: a group holding a live member
    # this run may not signal refuses the liveness probe the same way for the
    # whole wait, and still raises below, naming the pid and the signal.
    for sig in (signal.SIGTERM, signal.SIGKILL) if graceful else (signal.SIGKILL,):
        delivered = _signal_process_group(child_pgid, sig)
        if _wait_for_process_group(child, child_pgid, timeout_s):
            _forget_process(child)
            return
        if not delivered:
            raise RuntimeError(
                f"Could not signal process group {child_pgid} with {signal.Signals(sig).name} while killing pid {child.pid}, "
                f"and the group still had a member after a {max(0.1, timeout_s):g}s wait."
            )
    _terminate_single_child(child, timeout_s, graceful=graceful)
    if _process_group_exists(child_pgid):
        raise RuntimeError("Process group remained active after SIGKILL.")
    _forget_process(child)


def _signal_process_group(pgid: int, sig: int) -> bool:
    """Signal every process in the group, and say whether anything was reached.

    True when the signal was delivered or the group was already gone: both mean
    there is nothing this call failed to reach. False when it could not be
    delivered (``PermissionError`` or another ``OSError``), which says only that
    nothing in the group was signalled, not that something is still in it. On
    Darwin it is also the answer for a group whose remaining members are all
    zombies, so the caller settles it by asking whether the group still has a
    member rather than by assuming one is there: see :func:`_terminate_process_tree`.
    """
    try:
        os.killpg(pgid, sig)
        return True
    except ProcessLookupError:
        return True
    except OSError:
        return False


def _child_process_group(child: subprocess.Popen) -> int | None:
    stored = getattr(child, "_agentic_hil_pgid", None)
    if isinstance(stored, int):
        return stored
    if child.poll() is not None:
        return child.pid
    try:
        return os.getpgid(child.pid)
    except ProcessLookupError:
        return None


def _terminate_single_child(child: subprocess.Popen, timeout_s: float, *, graceful: bool = True) -> None:
    if child.poll() is None:
        with suppress(ProcessLookupError):
            if graceful:
                child.terminate()
            else:
                child.kill()
    try:
        child.wait(timeout=max(0.1, timeout_s))
    except subprocess.TimeoutExpired:
        with suppress(ProcessLookupError):
            child.kill()
        child.wait(timeout=max(0.1, timeout_s))


def _wait_for_process_group(child: subprocess.Popen, pgid: int, timeout_s: float) -> bool:
    deadline = time.monotonic() + max(0.1, timeout_s)
    while True:
        with suppress(subprocess.TimeoutExpired):
            child.wait(timeout=0)
        if child.poll() is not None and not _process_group_exists(pgid):
            return True
        if time.monotonic() >= deadline:
            return child.poll() is not None and not _process_group_exists(pgid)
        time.sleep(0.02)


def _process_group_exists(pgid: int) -> bool:
    """Whether the process group still has a member.

    ``killpg(pgid, 0)`` sends no signal; it asks the membership question. Only
    ``ProcessLookupError``, the empty group, is the absence a teardown may build
    on. ``PermissionError`` means a member is there that this run may not signal,
    which is the opposite of gone, and that is why the same EPERM reads as
    "reached nobody" in :func:`_signal_process_group` and as "still there" here:
    one is being asked whether the signal landed, this one whether anything is
    left. A group that answers this way for a whole wait is the genuine
    cannot-signal case and is reported as one.
    """
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # The kernel said the group has a member. It counts a zombie as one, and a
    # zombie is what every descendant the signal killed becomes until its parent
    # waits for it. Where the process table can be read, the members are read
    # off it and a group with nothing but zombies left in it is emptied.
    running = _running_process_group_members(pgid)
    return True if running is None else bool(running)


def _running_process_group_members(pgid: int) -> list[int] | None:
    """The pids in group `pgid` that still run, or None where no table can say.

    ``killpg(pgid, 0)`` asks whether the group has a member and the kernel
    counts a zombie as one. Under an init that reaps orphans the distinction
    never shows: a descendant whose parent died in the same signal is handed to
    init and collected within a scheduler tick. Under a parent that adopts
    orphans and never waits for them, which is any process running as PID 1 of
    a container, ``agentic-hil mcp-stdio`` as an entrypoint included, the
    zombie keeps its group for the life of that parent, ``killpg`` keeps
    answering that somebody is there, and a teardown that had already ended
    everything reported the tree as still active after both of its deadlines
    (#485). A zombie runs nothing and holds nothing: not the probe, not the
    port, not the bus. So on a host that publishes ``/proc`` the members are
    read out of it, ``stat``'s state and process group fields, split after the
    command name's closing parenthesis for the reason ``_proc_parent_pid``
    gives, and only a member that is not a zombie counts.

    A zombie this process adopted is collected here as well, because nobody
    else will: it is the orphan of a tree this module ended, and a server that
    is PID 1 would otherwise carry one per hung debugger until it exits. The
    group leader is left alone whatever its state; it is ``Popen``'s child and
    ``Popen`` collects it, and a ``waitpid`` from here would take the exit
    status the log is about to record.

    None where there is no readable table, which is a POSIX host without
    ``/proc``; there the kernel's answer stands as it always did.
    """
    if not os.path.isdir(_PROC) or not _proc_lists_this_process():
        return None
    own_pid = os.getpid()
    running: list[int] = []
    for name in os.listdir(_PROC):
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            with open(f"{_PROC}/{pid}/stat", encoding="utf-8", errors="replace") as handle:
                fields = handle.read().rsplit(")", 1)[1].split()
            state, parent_pid, group = fields[0], int(fields[1]), int(fields[2])
        except (OSError, IndexError, ValueError):
            continue
        if group != pgid:
            continue
        if state in ("Z", "X"):
            if parent_pid == own_pid and pid != pgid:
                with suppress(ChildProcessError, OSError):
                    os.waitpid(pid, os.WNOHANG)
            continue
        running.append(pid)
    return running


def _create_windows_kill_job(child: subprocess.Popen) -> int:
    import ctypes
    from ctypes import wintypes

    class IoCounters(ctypes.Structure):
        _fields_ = [(name, ctypes.c_ulonglong) for name in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
        )]

    class BasicLimitInformation(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class ExtendedLimitInformation(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BasicLimitInformation),
            ("IoInfo", IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_job = kernel32.CreateJobObjectW
    create_job.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    create_job.restype = wintypes.HANDLE
    set_information = kernel32.SetInformationJobObject
    set_information.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    set_information.restype = wintypes.BOOL
    assign_process = kernel32.AssignProcessToJobObject
    assign_process.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    assign_process.restype = wintypes.BOOL
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL
    job = create_job(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    information = ExtendedLimitInformation()
    information.BasicLimitInformation.LimitFlags = 0x00002000
    configured = set_information(job, 9, ctypes.byref(information), ctypes.sizeof(information))
    if not configured:
        error = ctypes.WinError(ctypes.get_last_error())
        close_handle(job)
        raise error
    if not assign_process(job, wintypes.HANDLE(child._handle)):
        error = ctypes.WinError(ctypes.get_last_error())
        close_handle(job)
        raise error
    return int(job)


def _resume_windows_process(child: subprocess.Popen) -> None:
    import ctypes
    from ctypes import wintypes

    class ThreadEntry32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ThreadID", wintypes.DWORD),
            ("th32OwnerProcessID", wintypes.DWORD),
            ("tpBasePri", wintypes.LONG),
            ("tpDeltaPri", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_snapshot = kernel32.CreateToolhelp32Snapshot
    create_snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    create_snapshot.restype = wintypes.HANDLE
    thread_first = kernel32.Thread32First
    thread_first.argtypes = [wintypes.HANDLE, ctypes.POINTER(ThreadEntry32)]
    thread_first.restype = wintypes.BOOL
    thread_next = kernel32.Thread32Next
    thread_next.argtypes = [wintypes.HANDLE, ctypes.POINTER(ThreadEntry32)]
    thread_next.restype = wintypes.BOOL
    open_thread = kernel32.OpenThread
    open_thread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    open_thread.restype = wintypes.HANDLE
    resume_thread = kernel32.ResumeThread
    resume_thread.argtypes = [wintypes.HANDLE]
    resume_thread.restype = wintypes.DWORD
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL

    snapshot = create_snapshot(0x00000004, 0)
    if snapshot == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    thread_handle = None
    try:
        entry = ThreadEntry32()
        entry.dwSize = ctypes.sizeof(entry)
        found = thread_first(snapshot, ctypes.byref(entry))
        while found:
            if entry.th32OwnerProcessID == child.pid:
                thread_handle = open_thread(0x0002, False, entry.th32ThreadID)
                break
            found = thread_next(snapshot, ctypes.byref(entry))
        if not thread_handle:
            raise ctypes.WinError(ctypes.get_last_error() or 1168)
        if resume_thread(thread_handle) == 0xFFFFFFFF:
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        if thread_handle:
            close_handle(thread_handle)
        close_handle(snapshot)


def _abort_windows_registration(child: subprocess.Popen, job_handle: int | None) -> list[str]:
    errors: list[str] = []
    if job_handle is not None:
        child._agentic_hil_job_handle = job_handle
        try:
            _terminate_windows_job(job_handle)
        except OSError as error:
            errors.append(f"TerminateJobObject: {type(error).__name__}: {error}")
        try:
            if not _wait_for_windows_job(job_handle, CHILD_REAP_TIMEOUT_S):
                errors.append("WaitForJob: active processes remained")
        except OSError as error:
            errors.append(f"QueryInformationJobObject: {type(error).__name__}: {error}")
    else:
        try:
            child.kill()
        except OSError as error:
            errors.append(f"kill: {type(error).__name__}: {error}")
    try:
        child.wait(timeout=CHILD_REAP_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as error:
        errors.append(f"wait: {type(error).__name__}: {error}")
    if job_handle is not None and not errors:
        try:
            _close_windows_handle(job_handle)
        except OSError as error:
            errors.append(f"CloseHandle: {type(error).__name__}: {error}")
        else:
            child._agentic_hil_job_handle = None
    return errors


def managed_processes() -> list[ManagedProcessRecord]:
    with _PROCESS_RECORDS_LOCK:
        return list(_PROCESS_RECORDS.values())


def cleanup_registered_processes(timeout_s: float = CHILD_REAP_TIMEOUT_S, *, owner_marker: str | None = None) -> list[str]:
    errors: list[str] = []
    interrupt: KeyboardInterrupt | SystemExit | None = None
    records = managed_processes()
    candidates = [item for item in records if item.owner_marker == owner_marker] if owner_marker is not None else [item for item in records if item.state == "cleanup_pending"]
    for record in candidates:
        try:
            terminate_process_tree(record.child, timeout_s)
        except BaseException as error:
            record.state = "cleanup_pending"
            detail = f"pid {record.child.pid}: {type(error).__name__}: {error}"
            record.cleanup_errors.append(detail)
            errors.append(detail)
            if interrupt is None and isinstance(error, (KeyboardInterrupt, SystemExit)):
                interrupt = error
    if interrupt is not None:
        # Every candidate was still attempted above; only now, after the full
        # best-effort sweep, is the interrupt propagated instead of masked.
        raise interrupt
    return errors


def _forget_process(child: subprocess.Popen) -> None:
    with _PROCESS_RECORDS_LOCK:
        _PROCESS_RECORDS.pop(id(child), None)


def _terminate_windows_job(handle: int) -> None:
    import ctypes
    from ctypes import wintypes

    terminate_job = ctypes.WinDLL("kernel32", use_last_error=True).TerminateJobObject
    terminate_job.argtypes = [wintypes.HANDLE, wintypes.UINT]
    terminate_job.restype = wintypes.BOOL
    if not terminate_job(wintypes.HANDLE(handle), 1):
        raise ctypes.WinError(ctypes.get_last_error())


def _wait_for_windows_job(handle: int, timeout_s: float) -> bool:
    deadline = time.monotonic() + max(0.1, timeout_s)
    while True:
        if _windows_job_active_processes(handle) == 0:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)


def _windows_job_active_processes(handle: int) -> int:
    import ctypes
    from ctypes import wintypes

    class BasicAccountingInformation(ctypes.Structure):
        _fields_ = [
            ("TotalUserTime", ctypes.c_longlong),
            ("TotalKernelTime", ctypes.c_longlong),
            ("ThisPeriodTotalUserTime", ctypes.c_longlong),
            ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
            ("TotalPageFaultCount", wintypes.DWORD),
            ("TotalProcesses", wintypes.DWORD),
            ("ActiveProcesses", wintypes.DWORD),
            ("TotalTerminatedProcesses", wintypes.DWORD),
        ]

    query_job = ctypes.WinDLL("kernel32", use_last_error=True).QueryInformationJobObject
    query_job.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    query_job.restype = wintypes.BOOL
    information = BasicAccountingInformation()
    returned = wintypes.DWORD()
    if not query_job(wintypes.HANDLE(handle), 1, ctypes.byref(information), ctypes.sizeof(information), ctypes.byref(returned)):
        raise ctypes.WinError(ctypes.get_last_error())
    return int(information.ActiveProcesses)


def _close_windows_handle(handle: int) -> None:
    import ctypes
    from ctypes import wintypes

    close_handle = ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL
    if not close_handle(wintypes.HANDLE(handle)):
        raise ctypes.WinError(ctypes.get_last_error())


def snapshot_process_images() -> tuple[ProcessImage, ...] | None:
    """Every running process this user can query, with its executable image.

    ``None`` means "this platform has no answer here", and it is not the same
    as an empty tuple: the caller distinguishes "nothing is running out of that
    installation" from "this host cannot say".

    Two different callers ask, and the second is why this is no longer a
    Windows-only answer. One asks in order to find out whether replacing an
    installed file would fail, which is a Windows question: only there is a file
    mapped as a running image undeletable, and elsewhere the old file is
    unlinked while the process that runs it keeps its own copy alive. The other
    asks in order to *name* the processes that keep that old copy, and that is a
    question on every platform, because a server running out of an installation
    goes on answering with the release it imported wherever it runs. Linux
    answers it out of ``/proc``; a POSIX host without ``/proc`` still answers
    ``None``, and there a result simply carries no list.

    Processes that cannot be opened are left out rather than guessed at. They
    belong to another user or are protected by the system, so they cannot be
    running out of this user's local installation.
    """
    if os.name == "nt":
        try:
            return _windows_process_images()
        except OSError:
            # A snapshot that could not be taken must not read as "nothing holds
            # this". The caller distinguishes None from an empty tuple.
            return None
    if not os.path.isdir(_PROC):
        return None
    try:
        if not _proc_lists_this_process():
            return None
        return _proc_process_images()
    except OSError:
        return None


def process_creation_time(pid: int) -> str | None:
    """A stable creation timestamp for a live process, where the OS supplies one."""
    if sys.platform == "darwin":
        return _darwin_process_creation_time(pid)
    if os.name == "nt":
        details = _windows_process_details(ctypes.WinDLL("kernel32", use_last_error=True), pid)  # type: ignore[attr-defined]
        return str(details[1]) if details is not None and details[1] else None
    started = _proc_started_epoch_seconds(pid, _boot_time_epoch_seconds())
    return str(started) if started is not None else None


_PROC_PIDTBSDINFO = 3
_SZOMB = 5
_LIBPROC_LOAD_LOCK = threading.Lock()


class _ProcBsdInfo(ctypes.Structure):
    """Darwin's struct proc_bsdinfo from sys/proc_info.h."""

    _fields_ = [
        ("pbi_flags", ctypes.c_uint32),
        ("pbi_status", ctypes.c_uint32),
        ("pbi_xstatus", ctypes.c_uint32),
        ("pbi_pid", ctypes.c_uint32),
        ("pbi_ppid", ctypes.c_uint32),
        ("pbi_uid", ctypes.c_uint32),
        ("pbi_gid", ctypes.c_uint32),
        ("pbi_ruid", ctypes.c_uint32),
        ("pbi_rgid", ctypes.c_uint32),
        ("pbi_svuid", ctypes.c_uint32),
        ("pbi_svgid", ctypes.c_uint32),
        ("rfu_1", ctypes.c_uint32),
        ("pbi_comm", ctypes.c_char * 16),
        ("pbi_name", ctypes.c_char * 32),
        ("pbi_nfiles", ctypes.c_uint32),
        ("pbi_pgid", ctypes.c_uint32),
        ("pbi_pjobc", ctypes.c_uint32),
        ("e_tdev", ctypes.c_uint32),
        ("e_tpgid", ctypes.c_uint32),
        ("pbi_nice", ctypes.c_int32),
        ("pbi_start_tvsec", ctypes.c_uint64),
        ("pbi_start_tvusec", ctypes.c_uint64),
    ]


@cache
def _load_libproc() -> ctypes.CDLL | None:
    try:
        from ctypes.util import find_library

        libproc = ctypes.CDLL(find_library("proc") or "/usr/lib/libproc.dylib")
        libproc.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
        libproc.proc_pidinfo.restype = ctypes.c_int
    except (OSError, AttributeError, ImportError):
        return None
    return libproc


def _darwin_process_creation_time(pid: int) -> str | None:
    try:
        if not 0 < pid <= 0x7FFFFFFF:
            return None
        # Serialize the first lookup since cache permits concurrent misses.
        with _LIBPROC_LOAD_LOCK:
            libproc = _load_libproc()
        if libproc is None:
            return None
        info = _ProcBsdInfo()
        size = ctypes.sizeof(info)
        if libproc.proc_pidinfo(pid, _PROC_PIDTBSDINFO, 0, ctypes.byref(info), size) != size:
            return None
    except Exception:
        return None
    if info.pbi_status == _SZOMB:
        return None
    return f"{info.pbi_start_tvsec}.{info.pbi_start_tvusec:06d}"


def _proc_lists_this_process() -> bool:
    """Whether the table lists its own reader, which a mounted procfs cannot fail to.

    A ``/proc`` with nothing mounted on it, which a chroot and a minimal
    container image carry, is a directory that lists no process at all.
    ``os.listdir`` on it does not raise, so it passed the directory check and
    the ``OSError`` guard alike and answered the empty tuple: the claim that the
    table was read and held nothing of ours, which the upgrade turned into
    ``restart_required: false`` on a machine nothing had looked at (#475). No
    real procfs is ever empty, since the reading process is in it, so the entry
    for this very process is what tells a table that was read from a directory
    that merely exists. Its absence is answered the way no directory at all is.
    """
    return os.path.isdir(f"{_PROC}/{os.getpid()}")


# Where a Linux host publishes its process table. Named once, because the three
# readers below all reach into it and a test that points them somewhere else
# points them all at the same place.
_PROC = "/proc"
# 1601-01-01 to 1970-01-01 in seconds. ``ProcessImage.created_ns`` is Windows
# FILETIME ticks because that is the unit the platform that has this problem
# hands out, so the POSIX reader converts into it rather than each caller
# learning two units.
_FILETIME_EPOCH_OFFSET_S = 11644473600
_FILETIME_TICKS_PER_SECOND = 10_000_000


def filetime_epoch_seconds(created_ns: int) -> float | None:
    """``created_ns`` as ordinary Unix seconds, or None when it is not a start time.

    Zero is what both readers write when the platform did not answer with a
    creation time, and anything at or below the Unix epoch is the same kind of
    value: no process running right now started before 1970, so a tick count
    that converts to a moment before it came from somewhere other than a clock.
    Both answer None rather than a date, because a field an operator reads as a
    fact about their machine has to have come from their machine. The floor is
    not a nicety: on Windows such a value raises out of ``fromtimestamp`` and is
    dropped by accident, and on Linux the same value converts happily and gets
    printed, which is a difference between two hosts in what a result claims.
    """
    if created_ns <= _FILETIME_EPOCH_OFFSET_S * _FILETIME_TICKS_PER_SECOND:
        return None
    return created_ns / _FILETIME_TICKS_PER_SECOND - _FILETIME_EPOCH_OFFSET_S


def _proc_process_images() -> tuple[ProcessImage, ...]:
    """The process table as Linux publishes it, for the processes this user owns.

    ``/proc/<pid>/exe`` is the executable, and reading it is also the permission
    check: a process belonging to another user answers ``PermissionError``, which
    is the same "cannot be opened, so it is not ours" the Windows reader applies.
    The start time comes out of ``/proc/<pid>/stat`` and ``/proc/stat``, never
    out of the process directory's own timestamps: procfs stamps those inode
    times when the entry is first looked up, so a server up for hours reported
    itself as having started at the moment ``agentic-hil upgrade`` stat'ed it,
    inside the very sentence that tells the operator whether that server predates
    the last upgrade. Measured: a ``sleep 120`` started 6.26 seconds earlier
    answered "created 0.0 s ago".
    """
    boot_time = _boot_time_epoch_seconds()
    images: list[ProcessImage] = []
    for name in os.listdir(_PROC):
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            image = os.readlink(f"{_PROC}/{pid}/exe")
        except OSError:
            continue
        started = _proc_started_epoch_seconds(pid, boot_time)
        images.append(
            ProcessImage(
                pid=pid,
                parent_pid=_proc_parent_pid(pid),
                image=image,
                # Zero where the real start could not be read, which
                # ``filetime_epoch_seconds`` drops rather than rendering: a
                # start time an operator reads as a fact about their machine has
                # to have come from their machine.
                created_ns=int((started + _FILETIME_EPOCH_OFFSET_S) * _FILETIME_TICKS_PER_SECOND) if started is not None else 0,
                launch_arguments=_proc_launch_arguments(pid),
                virtual_env=_proc_virtual_env(pid),
            )
        )
    return tuple(images)


# How much of ``cmdline`` and ``environ`` is read. Both are NUL-separated lists
# and only their beginning is wanted, so this bounds the work per process
# without changing what can be found: an argument list longer than this has its
# first two arguments well inside it, and an environment block longer than this
# is one where ``VIRTUAL_ENV`` may fall outside and simply is not found, which
# is the same answer as a host that does not publish it.
_PROC_READ_LIMIT = 65536


def _proc_launch_arguments(pid: int) -> tuple[str, ...]:
    """The first two arguments this process was started with, or none of them.

    ``/proc/<pid>/cmdline`` is NUL-separated, and the same ``OSError`` tolerance
    the ``exe`` read gets applies: a process this user may not look into is a
    process with nothing to say here, not a failure.
    """
    try:
        with open(f"{_PROC}/{pid}/cmdline", "rb") as handle:
            raw = handle.read(_PROC_READ_LIMIT)
    except OSError:
        return ()
    return tuple(part.decode("utf-8", "replace") for part in raw.split(b"\0") if part)[:2]


def _proc_virtual_env(pid: int) -> str:
    """The ``VIRTUAL_ENV`` this process carries, or empty where it carries none.

    The environment block is NUL-separated like ``cmdline`` and is readable only
    for this user's own processes, which is exactly the set a local
    installation's servers are in; anything else answers ``PermissionError`` and
    is left alone.
    """
    try:
        with open(f"{_PROC}/{pid}/environ", "rb") as handle:
            raw = handle.read(_PROC_READ_LIMIT)
    except OSError:
        return ""
    for item in raw.split(b"\0"):
        if item.startswith(b"VIRTUAL_ENV="):
            return item[len(b"VIRTUAL_ENV=") :].decode("utf-8", "replace")
    return ""


def _boot_time_epoch_seconds() -> float | None:
    """When this host booted, in Unix seconds, or None where that cannot be read.

    ``/proc/stat``'s ``btime`` line, read once per snapshot rather than once per
    process: every ``starttime`` below is an offset from it, so a table of two
    hundred processes reads one file instead of two hundred.
    """
    try:
        with open(f"{_PROC}/stat", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if line.startswith("btime "):
                    return float(line.split(None, 1)[1].strip())
    except (OSError, ValueError, IndexError):
        return None
    return None


def _proc_started_epoch_seconds(pid: int, boot_time: float | None) -> float | None:
    """When one process started, in Unix seconds, or None where that is unreadable.

    Field 22 of ``/proc/<pid>/stat`` is ``starttime``, the clock ticks since boot
    at which the process began, so boot time plus that is the moment it started
    and it does not move for the life of the process.

    Split on the last ``)`` rather than on whitespace, because field 2 is the
    command name in parentheses and a program is free to have spaces and
    parentheses in its own: a reader that splits the whole line gets the wrong
    field for exactly the processes whose names are worth reading carefully,
    which is the same rule ``_proc_parent_pid`` follows. After that split the
    remaining fields begin at field 3, so ``starttime`` is index 19.
    """
    if boot_time is None:
        return None
    try:
        with open(f"{_PROC}/{pid}/stat", encoding="utf-8", errors="replace") as handle:
            fields = handle.read().rsplit(")", 1)[1].split()
        if fields[0] in {"Z", "X"}:
            return None
        ticks = float(fields[19])
        clock_ticks_per_second = os.sysconf("SC_CLK_TCK")
    except (AttributeError, IndexError, OSError, ValueError):
        return None
    if clock_ticks_per_second <= 0:
        return None
    return boot_time + ticks / clock_ticks_per_second


def _proc_parent_pid(pid: int) -> int:
    """The parent this process claims, or 0 where it could not be read.

    Out of ``status`` rather than ``stat``: the fourth field of ``stat`` is the
    parent, but the second is a command name that may itself contain spaces and
    parentheses, and a reader that splits on whitespace gets the wrong field for
    exactly the processes whose names are worth reading carefully.
    """
    try:
        with open(f"{_PROC}/{pid}/status", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if line.startswith("PPid:"):
                    return int(line.split(":", 1)[1].strip() or 0)
    except (OSError, ValueError):
        return 0
    return 0


def process_working_directory(pid: int) -> str | None:
    """Where one process is running, or None where that cannot be read.

    Asked only about the few processes a caller has already decided are its own,
    never about the whole table: it is one syscall per process on Linux and it is
    unanswerable on Windows without opening the process and walking its address
    space, which is not something a report about an upgrade should be doing.

    It is what makes a list of pids usable. Two Agentic HIL servers on one
    machine are told apart by the project each of them was started for, and the
    working directory is that project's directory for every host that starts an
    MCP server the documented way.
    """
    if os.name == "nt":
        return None
    try:
        return os.readlink(f"{_PROC}/{pid}/cwd")
    except OSError:
        return None


def _windows_process_images() -> tuple[ProcessImage, ...]:
    import ctypes
    from ctypes import wintypes

    class ProcessEntry32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_snapshot = kernel32.CreateToolhelp32Snapshot
    create_snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    create_snapshot.restype = wintypes.HANDLE
    process_first = kernel32.Process32FirstW
    process_first.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry32W)]
    process_first.restype = wintypes.BOOL
    process_next = kernel32.Process32NextW
    process_next.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry32W)]
    process_next.restype = wintypes.BOOL
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL

    snapshot = create_snapshot(0x00000002, 0)
    if snapshot == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    images: list[ProcessImage] = []
    try:
        entry = ProcessEntry32W()
        entry.dwSize = ctypes.sizeof(entry)
        found = process_first(snapshot, ctypes.byref(entry))
        while found:
            pid = int(entry.th32ProcessID)
            details = _windows_process_details(kernel32, pid)
            if details is not None:
                image, created_ns = details
                images.append(ProcessImage(pid=pid, parent_pid=int(entry.th32ParentProcessID), image=image, created_ns=created_ns))
            found = process_next(snapshot, ctypes.byref(entry))
    finally:
        close_handle(snapshot)
    return tuple(images)


def _windows_process_details(kernel32: Any, pid: int) -> tuple[str, int] | None:
    """The full image path and creation time of one process, or None."""
    import ctypes
    from ctypes import wintypes

    class FileTime(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    open_process = kernel32.OpenProcess
    open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    open_process.restype = wintypes.HANDLE
    query_image_name = kernel32.QueryFullProcessImageNameW
    query_image_name.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    query_image_name.restype = wintypes.BOOL
    get_process_times = kernel32.GetProcessTimes
    get_process_times.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(FileTime)] * 4
    get_process_times.restype = wintypes.BOOL
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL

    # PROCESS_QUERY_LIMITED_INFORMATION: enough for the image path and the
    # times, and granted for this user's own processes without any privilege.
    handle = open_process(0x1000, False, pid)
    if not handle:
        return None
    try:
        size = wintypes.DWORD(32768)
        buffer = ctypes.create_unicode_buffer(size.value)
        if not query_image_name(handle, 0, buffer, ctypes.byref(size)):
            return None
        created = FileTime()
        exited = FileTime()
        kernel = FileTime()
        user = FileTime()
        created_ns = 0
        if get_process_times(handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel), ctypes.byref(user)) and not (
            exited.dwHighDateTime or exited.dwLowDateTime
        ):
            created_ns = (int(created.dwHighDateTime) << 32) | int(created.dwLowDateTime)
        return buffer.value, created_ns
    finally:
        close_handle(handle)
