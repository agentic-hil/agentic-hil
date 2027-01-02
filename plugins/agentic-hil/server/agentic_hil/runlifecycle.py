"""What a test run is, once it outlives the command that started it.

A run used to be an invocation: it existed while a process sat in front of it
and was gone when that process returned. An endurance plan bounded by wall time
is hours of that, and the only way to end one early was to kill the process,
which is the dead-owner route: the bench is left to the recovery machinery
instead of to an orderly finish.

Three things make a run addressable instead. A **handle**, minted when the run
starts and printed at once, names it. A **record** under the coordination state
says what that handle is doing, written only by the process running it. A
**stop request** is a second file, written by anybody who can name the handle
and read by the run itself between steps.

Two files rather than one field, because they have two writers. A record with a
progress field and a stop field would be written by the run and by whoever wants
it to end, and two writers on one file is how a stop request gets erased by the
next progress update. Each file here has exactly one writer and any number of
readers.

Whether the process behind a handle is still there is not asked of its pid. A
pid is reused, and "is pid 4213 alive" answers a different question a moment
later. The run holds a lifetime lock for as long as it runs, the same kind the
bench mutex holds on a device, so the operating system answers instead: a lock
that can be taken is a lock whose holder is gone, and a worker killed hard is
therefore the same thing to this module as it is to the bench.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path
from types import TracebackType

from agentic_hil.bench import MAX_WAIT_S, _LifetimeLock, utc_now_iso, validated_wait
from agentic_hil.config import (
    ConfigError,
    atomic_write_text,
    derived_state_directory,
    display_path,
    safe_read_text,
)
from agentic_hil.knowledge import remediation_fields, run_remediation_fields
from agentic_hil.process import spawn_detached_process
from agentic_hil.redact import filesystem_error_detail
from agentic_hil.report import CANONICAL_REPORT_KEY, last_report_path, overall_success, plan_step_record
from agentic_hil.types import AgenticHILConfig, JsonObject

RUN_RECORD_VERSION = 1
# A handle is minted here and never taken from anywhere else, so this pattern is
# the whole of what a caller may name: a handle is turned into a file name, and
# a caller-supplied string that is not this shape is refused rather than
# sanitized into some neighbouring path.
RUN_HANDLE_PATTERN = re.compile(r"^run-[0-9a-f]{16}$")
# How long the start command waits for a detached worker to publish what it is
# doing. Not a wait for the report: the worker publishes as soon as it holds its
# devices, or as soon as it knows it cannot have them. Bounded, because a handle
# printed for a worker that never came up would be a handle that means nothing.
WORKER_PUBLISH_TIMEOUT_S = 30.0
WORKER_PUBLISH_POLL_S = 0.05
# The least time between two writes of a run's record. A plan whose steps are
# fast would otherwise write the record thousands of times a second to say what
# it is on. The step about to run is always published before it runs, so what
# this bounds is repetition, not freshness.
PROGRESS_WRITE_INTERVAL_S = 0.25
# The least time between two looks at the stop file. Asked between every step,
# so a plan of very short steps must not turn a stop check into the run's main
# expense. Far below the slice a waiting step is interrupted on, so it costs a
# stop nothing in responsiveness.
STOP_POLL_INTERVAL_S = 0.1
# How many ended runs the coordination state keeps. Every run leaves a record,
# including the synchronous ones, so without this the directory grows for the
# life of the bench. Removed oldest first, and a record whose run is still
# going is not a candidate at all: what decides that is the lock behind the
# record, not its state field, so a record left saying `running` by a worker
# that was killed hard counts as ended too. Only those records, and only their
# own files.
RUN_RECORDS_KEPT = 100
# How often a record write is retried while somebody is reading it. One process
# writes a record and any number poll it, and on Windows a rename over a file
# another process has open fails outright: without this, a status poll landing
# on the wrong millisecond would silently cost a run the one write that says it
# is running, and the start command would then time out on a run that was fine.
RECORD_WRITE_ATTEMPTS = 10
RECORD_WRITE_BACKOFF_S = 0.02
# The reader's half of the same contention, and it has more than one face. A
# read that lands in the instant the writer's os.replace swaps the record meets
# whichever one the platform shows. Windows answers a sharing violation. POSIX
# answers with the file rule instead: the rename drops the replaced inode's link
# count to zero while the reader still holds it open, which reads as "not a
# single-link regular file", and a reader that opens a moment earlier finds the
# name leading to a different inode by the time it checks, which reads as
# "changed while it was being opened". A writer that is not atomic adds two
# more, a name that is briefly absent and a file only half of which has landed.
# None of those is a state the record is in; each is a moment between two states,
# so the read waits it out a few times before it calls the state unreadable.
_RECORD_READ_ATTEMPTS = 6
_RECORD_READ_RETRY_DELAY_S = 0.05
# How long after a worker process exits the start command waits for its record
# before calling it a failure. Not zero, because the process it spawned is not
# always the process that runs the plan: an interpreter that re-executes itself
# exits as soon as its own child is up, and the record is what says which
# process is really running this handle.
WORKER_EXIT_GRACE_S = 2.0

# The states a record can be in. `starting` is the window between the start
# command writing the record and the worker holding its devices; the rest are
# what a reader acts on.
RUN_STARTING = "starting"
RUN_RUNNING = "running"
RUN_FINISHED = "finished"
RUN_STOPPED = "stopped"
# Not a state a record is ever written in: it is what a reader concludes from a
# record that says `running` while the lock behind it can be taken.
RUN_WORKER_GONE = "worker_gone"
TERMINAL_RUN_STATES = frozenset({RUN_FINISHED, RUN_STOPPED})


def runs_directory(config: AgenticHILConfig) -> Path:
    """Where run records live, beside the coordination state they belong to."""
    return derived_state_directory(config.state_root, "coordination", "runs")


def new_run_handle() -> str:
    return f"run-{secrets.token_hex(8)}"


def validated_run_handle(handle: str) -> str:
    if not isinstance(handle, str) or RUN_HANDLE_PATTERN.match(handle) is None:
        raise ConfigError(
            "invalid_argument",
            "A test run handle is the value the start command printed: `run-` followed by sixteen hexadecimal digits.",
            {"field": "run", "value": str(handle)[:64]},
        )
    return handle


def record_path(config: AgenticHILConfig, handle: str) -> Path:
    return runs_directory(config) / f"{validated_run_handle(handle)}.json"


def lock_path(config: AgenticHILConfig, handle: str) -> Path:
    return runs_directory(config) / f"{validated_run_handle(handle)}.lock"


def stop_path(config: AgenticHILConfig, handle: str) -> Path:
    return runs_directory(config) / f"{validated_run_handle(handle)}.stop"


def worker_log_path(config: AgenticHILConfig, handle: str) -> Path:
    """Where a detached worker's output goes, beside the record it will write.

    Named here rather than at each of the three places that want it: the spawn
    opens it, a refusal reads it, and the prune removes it. A name spelled out
    three times is a name two of those can drift away from."""
    return runs_directory(config) / f"{validated_run_handle(handle)}.log"


def read_run_record(config: AgenticHILConfig, handle: str) -> JsonObject | None:
    """One run's record, or None when this bench has never heard of it.

    A read can meet the writer publishing the next record, and a publication is
    a moment rather than a state: what a reader sees while one is under way says
    nothing about what the run is doing, only that it is being said again. So
    every face of that moment is waited out rather than reported, and they are
    not all the same face. Windows refuses a rename over a file somebody has
    open, POSIX lets it through and leaves the reader holding an inode the file
    rule no longer recognises, and a writer that unlinked before it renamed
    would show a name that is briefly absent or a file only half of which has
    landed. The patience is bounded and it is patience, not denial: what a
    record still torn on the last look ends in is the refusal it always ended
    in, still naming the reason that look gave, because the decisive cause is
    the whole of what a caller can act on.

    Two answers are not waited on, and for the same reason: they are states
    rather than moments. A file that was not there on the very first look is a
    handle this bench has never heard of, which is what ``run_not_found`` is for
    and what the start command polls on, so it is answered at once and only a
    file that was there and then was not counts as a transition. And a record
    that parses whole while naming a version this code cannot read is another
    version's file, which no amount of looking again will change."""
    path = record_path(config, handle)
    # Whether any look in this call found something under the name. It is what
    # separates "there is no such run" from "the writer is between two steps".
    seen = False
    for attempt in range(_RECORD_READ_ATTEMPTS):
        last_look = attempt == _RECORD_READ_ATTEMPTS - 1
        try:
            text = safe_read_text(path)
        except FileNotFoundError:
            if not seen or last_look:
                return None
            time.sleep(_RECORD_READ_RETRY_DELAY_S)
            continue
        except (ConfigError, OSError, UnicodeDecodeError) as error:
            # Every refusal safe_read_text can raise here is a statement about
            # the file as it is in this instant, and the instant is exactly what
            # the writer's replace changes.
            seen = True
            if last_look:
                raise ConfigError("run_state_invalid", "Test run state could not be read.", {"run": handle, "backend_error": str(error)}) from error
            time.sleep(_RECORD_READ_RETRY_DELAY_S)
            continue
        seen = True
        try:
            value = json.loads(text)
        except ValueError as error:
            if last_look:
                raise ConfigError("run_state_invalid", "Test run state is not valid JSON.", {"run": handle, "backend_error": str(error)}) from error
            time.sleep(_RECORD_READ_RETRY_DELAY_S)
            continue
        if not isinstance(value, dict) or value.get("version") != RUN_RECORD_VERSION:
            raise ConfigError("run_state_invalid", "Test run state is not a record this version can read.", {"run": handle})
        return value
    return None


def worker_is_gone(config: AgenticHILConfig, handle: str) -> bool:
    """Whether the process that was running this handle has ended.

    Asked of the operating system rather than of a pid: the run holds its lock
    for exactly as long as it runs, so a lock this can take is a run whose
    process is no longer there, however it went. Taken and given straight back,
    because the answer is the acquisition and nothing else."""
    lock = _LifetimeLock(lock_path(config, handle))
    try:
        lock.acquire()
    except (BlockingIOError, PermissionError, OSError):
        return False
    lock.release()
    return True


def stop_requested_at(config: AgenticHILConfig, handle: str) -> str | None:
    """When a stop was asked for, or None. The file's existence is the request;
    its content is only there to say who asked and when.

    This reader wants no retry of the record reader's kind, and for a reason
    worth stating rather than leaving to look like an omission. The record has
    many states and a reader that catches it mid-publication must not report the
    moment as one of them; this file has one, and the request is the file being
    there. So every way of failing to read it lands on the same answer the file's
    existence already gives, an in-flight replace included, and waiting would
    only make a stop slower to take effect."""
    try:
        text = safe_read_text(stop_path(config, handle))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError, ConfigError):
        # A stop request that cannot be read is still a stop request. Refusing
        # to honour it because its own note is unreadable would keep a bench
        # busy over a detail nothing acts on.
        return utc_now_iso()
    try:
        value = json.loads(text)
    except ValueError:
        return utc_now_iso()
    requested = value.get("requested_at") if isinstance(value, dict) else None
    return str(requested) if isinstance(requested, str) else utc_now_iso()


def write_run_record(config: AgenticHILConfig, handle: str, record: JsonObject) -> None:
    """Publish a run's record, retrying while a reader holds the old one.

    The write is atomic, and that is a property of one call rather than a habit
    of this one: :func:`~agentic_hil.config.atomic_write_text` writes a whole new
    file under a temporary name in the record's own directory and renames it over
    the record, so the name never leads to nothing and never leads to half a
    document, and the temporary is in the same directory precisely so the rename
    is a rename rather than a copy across filesystems. Nothing here unlinks the
    record first, which is what would open a window where a reader finds no file
    at all, and the reader's patience is sized for the moment a rename is rather
    than for a window a writer left open.

    What the write is not is uncontended. A rename over a file somebody has open
    is refused on Windows, and the readers here are status polls that arrive
    whenever they arrive, so the write asks again rather than treating another
    process's curiosity as a reason the run cannot say what it is doing.

    Between a plan's steps it does not wait for the disk either (#1230)."""
    path = record_path(config, handle)
    text = json.dumps(record, indent=2) + "\n"
    for attempt in range(RECORD_WRITE_ATTEMPTS):
        try:
            with plan_step_record():
                atomic_write_text(path, text)
            return
        except (OSError, ConfigError):
            if attempt == RECORD_WRITE_ATTEMPTS - 1:
                raise
            time.sleep(RECORD_WRITE_BACKOFF_S)


def _records_newest_first(directory: Path) -> list[Path]:
    """Every run record in a directory, newest first, tolerating one that goes.

    A listing is not a snapshot of a directory nothing else is using. Between the
    glob that names the candidates and the stat that dates one of them a run can
    finish and prune itself, or another process can clean up, and the name is
    simply not there any more. Dating them inside the sort key made that one
    absence fatal to the whole listing: the stat raised out of ``sorted``, the
    caller's guard caught it, and a bench with fifty runs answered as though it
    had none. One record that had gone hid every record that had not.

    So each candidate is dated on its own, and one that is gone is left out of a
    listing it is no longer a member of. Nothing else is left out. A stat refused
    for permission, or failing on I/O, is not a member disappearing: it says this
    bench cannot read its own coordination state, and it leaves here as the
    ``OSError`` it is, for each caller to answer in the terms it answers in."""
    dated: list[tuple[float, Path]] = []
    for path in directory.glob("run-*.json"):
        try:
            dated.append((path.stat().st_mtime, path))
        except FileNotFoundError:
            continue
    dated.sort(key=lambda item: item[0], reverse=True)
    return [path for _, path in dated]


def orphan_sweep_window_s() -> float:
    """How old a handle's files must be before a handle with no record is one.

    The window a detached start waits for its worker in, computed for the
    largest device wait the bench admits, and not a second number: the prune
    runs inside another run's registration and cannot know which wait the start
    that left these files behind was handed, so the only age it can be sure has
    outlasted every start is the widest window any of them can wait in. A
    threshold built from the startup window alone would delete the log of a
    start still legitimately holding for a busy bench, and that log is what its
    refusal quotes."""
    return worker_publish_window_s(MAX_WAIT_S)


def _orphan_files_by_handle(directory: Path) -> dict[str, list[Path]]:
    """The stop, lock and log files whose handle has no record, per handle.

    One listing for all of them, and grouped by handle rather than treated file
    by file, because the files of one attempt are one thing: the log is as old
    as the spawn and the stop is written at the end of the window, so dating
    each on its own would take the log of a handle whose stop was planted a
    moment ago."""
    try:
        entries = list(directory.iterdir())
    except OSError:
        # The same silence the record listing keeps, and for the same reason:
        # housekeeping owes the run it was called from a return, never a raise.
        return {}
    records = {entry.name[: -len(".json")] for entry in entries if entry.suffix == ".json"}
    orphans: dict[str, list[Path]] = {}
    for entry in entries:
        if entry.suffix not in (".stop", ".lock", ".log"):
            continue
        handle = entry.name[: -len(entry.suffix)]
        if RUN_HANDLE_PATTERN.match(handle) is None or handle in records:
            continue
        orphans.setdefault(handle, []).append(entry)
    return orphans


def _sweep_orphaned_run_files(config: AgenticHILConfig, directory: Path, *, this_attempt: str | None = None) -> None:
    """Remove the files of handles that never became runs.

    A start that gives up on a worker which published nothing plants a stop
    under its handle, and the log the spawn opened is already there; a worker
    that hung before it could take its registration writes no record, so the
    handle is not among the candidates the record prune globs and its files
    outlive every prune. On a bench whose workers are killed or hang that is one
    set of files per attempt for the life of the bench, invisible to a reader,
    which is what the cap of kept records exists to prevent.

    Three things hold them back. Age, because inside the window a start waits in
    the worker may yet publish and the files are its own. The lock, because
    a registration takes it before it writes its first record, so a handle whose
    lock is held is a worker alive between those two steps, and the stop among
    its files is what will end it at its first step boundary if it does reach
    the board. Only when age and lock both say the attempt is over does the set
    go, the lock with it: a probe leaves the lock file behind, so a sweep that
    removed the pair and not the lock would trade unbounded growth for slower
    unbounded growth.

    And ``this_attempt``, the handle of the attempt the prune was called from,
    which is never a candidate whatever its age says. The age is the only one of
    the three that decides in the caller's own favour, and it is the one that
    cannot be trusted here: it compares a wall clock reading with a modification
    time while the window the caller waited in was measured on the monotonic
    clock, so a forward adjustment of the wall clock during a start lands on
    this cutoff and on nothing the start did, and the attempt's own files are
    inside the cutoff the moment it is computed. What follows is a start
    deleting the stop it planted seconds earlier, which is the one thing that
    ends its worker if that worker does come alive, and the log its own refusal
    quotes. The handle is passed in rather than inferred, because only the
    caller knows which attempt is its own; every other handle in the directory
    is decided by age and lock as before, so an attempt whose start has moved on
    is still swept by the next prune that comes past."""
    cutoff = time.time() - orphan_sweep_window_s()
    for handle, paths in _orphan_files_by_handle(directory).items():
        if handle == this_attempt:
            continue
        try:
            newest = max(path.stat().st_mtime for path in paths)
        except OSError:
            continue
        if newest > cutoff or not worker_is_gone(config, handle):
            continue
        for candidate in {*paths, lock_path(config, handle)}:
            try:
                candidate.unlink()
            except OSError:
                continue


def prune_run_records(config: AgenticHILConfig, *, this_attempt: str | None = None) -> None:
    """Drop the oldest ended runs once there are more than a bench needs, and
    the leftovers of attempts that never became runs at all.

    A run still going is never a candidate, so this cannot take the record out
    from under a reader asking what a live run is doing. Whether it is going is
    asked of the lock rather than of the record's state field: a worker killed
    hard leaves a record that says `running` for ever, and a prune that read
    only the field kept every one of those, so a bench whose runners get
    rebooted grew past the cap without bound and paid one lock probe per such
    record on every listing. A record whose lock can be taken is a run that has
    ended however it ended, and past the cap it goes with its own files.

    The sweep that follows is not part of the cap and does not wait for it. A
    bench whose starts keep timing out writes no records at all, so its count
    never reaches the cap while its directory grows by a set of files per
    attempt, and that is the bench the growth was reported from.

    ``this_attempt`` names the handle of the attempt the caller has just made,
    for the one caller that has one, and holds it back from that sweep. The cap
    above never sees it: an attempt with a record is not what this parameter is
    for, and a run whose record exists is held back by its state and its lock
    the way every other record is."""
    directory = runs_directory(config)
    try:
        records = _records_newest_first(directory)
    except OSError:
        # Not a refusal, and this is the one listing that must not become one:
        # pruning is housekeeping, called from the middle of a run's
        # registration, so a coordination directory this process cannot list is
        # not a reason the run that asked for the prune fails. The listing a
        # reader acts on is `known_runs`, and that one does say so.
        return
    for path in records[RUN_RECORDS_KEPT:]:
        handle = path.stem
        try:
            record = read_run_record(config, handle)
        except ConfigError:
            record = None
        if record is not None and record.get("state") not in TERMINAL_RUN_STATES and not worker_is_gone(config, handle):
            continue
        # Built by name rather than through the path helpers: a `run-*.json`
        # file whose stem is not a valid handle is not this code's file, and it
        # is still swept out from under the cap rather than left to the refusal
        # a helper would raise over it.
        for candidate in (path, directory / f"{handle}.stop", directory / f"{handle}.lock", directory / f"{handle}.log"):
            try:
                candidate.unlink()
            except OSError:
                # A file another process still holds, or already gone. Either
                # way there is nothing to do about it here: pruning is
                # housekeeping and must never be the reason a run fails.
                continue
    _sweep_orphaned_run_files(config, directory, this_attempt=this_attempt)


def _prune_after_a_start_that_left_no_record(config: AgenticHILConfig, this_attempt: str) -> None:
    """Prune from the one route that produces files nothing else will clear.

    Every other prune on a bench is paid for by a registration, which happens
    when a worker comes alive and writes its first record. A start that gives up
    on a worker, or whose worker died before it could say anything, leaves a
    stop and a log under a handle that never registers, and on a bench where
    that is what keeps happening no registration ever comes: the sweep would
    never run on the one bench that needs it. So the route that leaves those
    files behind clears the ones the routes before it left.

    What this start itself left is not swept, and it is named rather than left
    to its age: the age is a wall clock reading against a modification time, and
    the window this start waited out was measured on the monotonic clock, so a
    wall clock moved forward while it waited would have it delete the stop it
    planted a moment ago and the log the answer below quotes. It is the attempts
    old enough that nothing is coming for them that go. Refusals are swallowed
    for the reason the prune swallows its own: this is housekeeping after a
    failure that has already been decided, and it may not change the answer the
    caller is about to be handed."""
    try:
        prune_run_records(config, this_attempt=this_attempt)
    except (ConfigError, OSError):
        return


def _runs_directory_unwritable(config: AgenticHILConfig, handle: str, summary: str, error: BaseException, **named: str) -> ConfigError:
    """The refusal for a runs directory this process cannot write into.

    Raised before any device is taken, and on both routes into a run: the
    detached start's log open and the registration's first record. The run is
    refused rather than run unwatched because the record is what a handle
    names: without it nobody can ask what the run is doing or ask it to stop by
    name, and a detached worker would run the whole plan behind a start command
    that reported it never came up. Nothing was locked or driven, so the retry
    is safe once the directory is."""
    return ConfigError(
        "run_state_unwritable",
        summary,
        {
            "run": handle,
            "runs_directory": display_path(config, str(runs_directory(config))),
            **named,
            **filesystem_error_detail(error),
            "retry_safe": True,
            "side_effect_committed": False,
            "side_effect_status": "not_started",
            "hardware_state": "unchanged",
        },
    )


class RunRegistration:
    """The run record, from the process that is running it.

    Holds the lifetime lock for the length of the run, publishes what step it is
    on, answers whether a stop has been asked for, and writes exactly one
    terminal record on the way out however the run ended."""

    def __init__(self, config: AgenticHILConfig, handle: str, *, detached: bool):
        self.config = config
        self.handle = handle
        self.detached = detached
        self.report_path = display_path(config, last_report_path(config))
        self._lock = _LifetimeLock(lock_path(config, handle))
        self._base: JsonObject = {}
        self._terminal = False
        self._last_write = 0.0
        # The newest progress the throttle has not written yet, kept so the step
        # a run is really on is never older than one throttle interval.
        self._pending: JsonObject | None = None
        self._stop_seen: str | None = None
        self._stop_checked = 0.0

    @classmethod
    def take(cls, config: AgenticHILConfig, handle: str, *, name: str, test_config_path: str, detached: bool) -> RunRegistration:
        """Register this process as the one running `handle`.

        The lock is taken before the record is written, so two processes handed
        the same handle cannot both claim to be running it."""
        registration = cls(config, handle, detached=detached)
        try:
            registration._lock.acquire()
        except (BlockingIOError, PermissionError, OSError) as error:
            raise ConfigError(
                "run_already_active",
                "Another process is already running this test run handle.",
                {"run": handle},
            ) from error
        registration._base = {
            "version": RUN_RECORD_VERSION,
            "run": handle,
            "name": name,
            "test_config_path": display_path(config, test_config_path),
            "report_path": registration.report_path,
            "detached": detached,
            "pid": os.getpid(),
            "started_at": utc_now_iso(),
        }
        # The first record is required where every later one is best effort.
        # A run that is going and loses its record is a run nobody can watch,
        # and the plan is what the bench is for; a run that cannot publish that
        # it exists has taken nothing yet and is refused instead, because the
        # handle its caller holds would otherwise name nothing: no status, no
        # stop by name, and for a detached worker a whole plan run behind a
        # start command told the worker never came up.
        try:
            registration._write(RUN_STARTING, {}, force=True, required=True)
        except (ConfigError, OSError, ValueError) as error:
            registration._lock.release()
            raise _runs_directory_unwritable(
                config,
                handle,
                "This run's record could not be written under the runs directory, so the run was refused before it took any device: a run with no record is one nobody can watch or stop by name.",
                error,
                record_path=display_path(config, str(record_path(config, handle))),
            ) from error
        prune_run_records(config)
        return registration

    def __enter__(self) -> RunRegistration:
        return self

    def __exit__(self, kind: type[BaseException] | None, error: BaseException | None, traceback: TracebackType | None) -> bool:
        if not self._terminal:
            # A run that left by an exception still has to leave a record
            # saying so: a handle stuck at `running` with no process behind it
            # would send a reader to the dead-owner route for a run that in
            # fact ended in this process and cleaned up after itself.
            self._write(
                RUN_FINISHED,
                {
                    "run_ok": False,
                    "error_type": "reactor_exception" if error is not None else "unknown",
                    "exception_type": None if error is None else type(error).__name__,
                    "finished_at": utc_now_iso(),
                },
                force=True,
            )
            self._terminal = True
        self._lock.release()
        return False

    def running(self) -> None:
        """The run holds its devices and its first step is next."""
        self._write(RUN_RUNNING, {}, force=True)

    def progress(self, progress: JsonObject) -> None:
        """Say which step the run is on, as often as the interval allows.

        Held back rather than dropped, which is the whole of the difference. The
        step this is about to name may be the one that then waits ten minutes,
        so a throttle that discarded it would leave the record naming the step
        before it for as long as that step lasts, which is exactly the moment
        somebody watching a long run is watching. What the throttle skips is
        kept and written by the next thing that gets the chance, and
        `stop_requested` is that thing: the run asks it between every step and
        once per slice of every wait."""
        self._pending = progress
        self._flush_pending()

    def _flush_pending(self) -> None:
        if self._pending is not None and self._write(RUN_RUNNING, {"progress": self._pending}):
            self._pending = None

    def finish(self, result: JsonObject) -> None:
        """The one terminal record, written from the run's own result.

        The run's own report travels into the record beside the shared path.
        `report_path` is the workspace mirror, which the next run overwrites;
        the per-run copy under the state root is the one that stays this
        run's, and a status asked after any later run has to be able to name
        it. It is taken from the result because the report writer is where it
        is decided, and left off a record whose result did not carry one (a
        report that could not be written) rather than invented."""
        self._pending = None
        stopped = bool(result.get("stopped"))
        fields: JsonObject = {
            "run_ok": overall_success(result),
            "error_type": result.get("error_type"),
            "failed_step": result.get("failed_step"),
            "stopped_after_step": result.get("stopped_after_step"),
            "report_path": result.get("report_path"),
            "finished_at": utc_now_iso(),
        }
        # The failed step's own type and, for a CAN incident, its scope and bus
        # travel too: a cleanup that failed after the step leaves the top-level
        # type `cleanup_failed`, and whoever reads the record still has to see
        # which bus failed under it.
        for field in ("remediation", "do_not", "step_error_type", "incident_scope", "bus", "bus_id"):
            if field in result:
                fields[field] = result[field]
        canonical = result.get(CANONICAL_REPORT_KEY)
        if isinstance(canonical, str) and canonical:
            fields[CANONICAL_REPORT_KEY] = canonical
        self._write(RUN_STOPPED if stopped else RUN_FINISHED, fields, force=True)
        self._terminal = True

    def stop_requested(self) -> bool:
        """Whether somebody has asked this run to stop.

        Cached once true, and asked of the filesystem at most every
        `STOP_POLL_INTERVAL_S`: this is called between every step, and a plan of
        very short steps must not spend its time asking.

        It is also where a progress write the throttle held back gets written.
        The two belong together because they are asked in the same places for
        the same reason: this is what the run does while it is otherwise busy."""
        self._flush_pending()
        if self._stop_seen is not None:
            return True
        now = time.monotonic()
        if now - self._stop_checked < STOP_POLL_INTERVAL_S:
            return False
        self._stop_checked = now
        self._stop_seen = stop_requested_at(self.config, self.handle)
        return self._stop_seen is not None

    def _write(self, state: str, fields: JsonObject, *, force: bool = False, required: bool = False) -> bool:
        """Publish the record, or say the throttle held this one back.

        ``required`` lets a failed write out as the error it was; `take` asks it
        of the first record, and nothing else does."""
        now = time.monotonic()
        if not force and now - self._last_write < PROGRESS_WRITE_INTERVAL_S:
            return False
        self._last_write = now
        record = {**self._base, **fields, "state": state, "updated_at": utc_now_iso()}
        if "report_path" in fields and fields["report_path"] is None:
            record.pop("report_path", None)
        try:
            write_run_record(self.config, self.handle, record)
        except (ConfigError, OSError, ValueError):
            if required:
                raise
            # A record that could not be written is a run nobody can watch, not
            # a run that should stop. The plan is what the bench is for. Reported
            # as written all the same: asking again forever would turn a
            # read-only state directory into the run's main occupation.
            return True
        return True


def worker_publish_window_s(wait_s: float) -> float:
    """How long the start command waits for a detached worker to publish.

    The worker stays in ``starting`` not only while it comes up but for as long
    as it is allowed to wait for a device another run holds: ``begin_run(wait_s=
    ...)`` sits inside that window. A deadline that counted only the startup
    would call a worker still legitimately waiting ``run_worker_unresponsive``
    and walk away from a live process that then acquires the devices and runs the
    whole plan behind a caller told the start had failed. So the base startup
    window is extended by the same bounded wait the worker was handed, clamped to
    the bench's own maximum; a nonsensical value falls back to the base window
    rather than raising, since the worker refuses it the same way and publishes a
    terminal record at once."""
    device_wait = float(wait_s) if isinstance(wait_s, (int, float)) and not isinstance(wait_s, bool) else 0.0
    return WORKER_PUBLISH_TIMEOUT_S + max(0.0, min(device_wait, MAX_WAIT_S))


def start_detached_run(config: AgenticHILConfig, test_config_path: str, *, wait_s: float, command_line: bool = False) -> JsonObject:
    """Start a run in its own process and answer as soon as it has published.

    The wait is for the worker to say what it is doing, not for it to finish:
    it publishes as soon as it holds its devices, or as soon as it knows it
    cannot have them. A handle printed before that would be a handle that might
    name nothing, and the caller's next move is to ask about it.

    Two things the answer is careful about. The window it waits in accounts for
    the device wait the worker was handed, so a legitimate wait for a held bench
    is not mistaken for a stuck worker. And a worker that reached a terminal
    state before it could be caught at ``running`` (a refusal published at once,
    or a plan short enough to finish inside the window) is reported with its own
    verdict, not as a successful launch: launch success is reserved for a running
    worker and for an already-finished run only when it passed.

    What the wait is for is a record that is not there yet. A record that is
    there and will not read is a different answer and gets one: the reader has
    already waited out every transient face of a publication before it raises, so
    the wait has nothing left to add, and the refusal names that record and its
    reason rather than spending the window to conclude something about the
    worker's liveness instead.

    The wait is validated here, before a worker is spawned. The worker refuses a
    bad wait too (it runs the same validator when it acquires its devices), but
    a non-finite wait handed to a detached process would strand it: a NaN deadline
    is one ``time.monotonic()`` never reaches, so a worker holding for a device
    polls forever, past the window this command waits in, and the caller is told
    the start failed while a live process keeps waiting. Refusing the value up
    front keeps an invalid wait out of a process nobody is watching, and the one
    validated finite value is what both the worker and the publication window are
    built from.

    `command_line` says who is reading: the answer names the commands and their
    `--run` flag for an operator at a shell, and the tools and their `run`
    argument for an MCP caller, who has the tools and may have no shell."""
    try:
        wait_s = validated_wait(wait_s)
    except ConfigError as error:
        return {"ok": False, "tool": "test_reactor_run", "side_effect_committed": False, "side_effect_status": "not_started", "hardware_state": "unchanged", "retry_safe": False, **error.to_dict()}
    handle = new_run_handle()
    report = display_path(config, last_report_path(config))
    worker = spawn_run_worker(config, handle, test_config_path, wait_s=wait_s)
    deadline = time.monotonic() + worker_publish_window_s(wait_s)
    exited_at: float | None = None
    while True:
        try:
            record = read_run_record(config, handle)
        except ConfigError as error:
            raise _unreadable_record_refusal(config, handle, error) from error
        if record is not None and record.get("state") != RUN_STARTING:
            break
        if worker.poll() is not None and exited_at is None:
            exited_at = time.monotonic()
        if record is None and exited_at is not None and time.monotonic() - exited_at > WORKER_EXIT_GRACE_S:
            output = worker_output(config, handle)
            _prune_after_a_start_that_left_no_record(config, handle)
            return {
                "ok": False,
                "tool": "test_reactor_run",
                "error_type": "run_worker_failed",
                "summary": "The detached run's worker process ended before it could say what it was doing.",
                "run": handle,
                "exit_code": worker.poll(),
                "worker_output": output,
                "retry_safe": True,
                "side_effect_committed": False,
                **remediation_fields("run_worker_failed"),
            }
        if time.monotonic() >= deadline:
            # The worker outlasted even the wait it was granted, so it is stuck
            # rather than patiently holding for a device. It is not abandoned: a
            # stop is planted under its handle first, so if it does come alive
            # and reach the board it ends at the first step boundary instead of
            # running the whole plan behind a caller told the start had failed.
            _plant_stop_after_unresponsive(config, handle)
            output = worker_output(config, handle)
            _prune_after_a_start_that_left_no_record(config, handle)
            return {
                "ok": False,
                "tool": "test_reactor_run",
                "error_type": "run_worker_unresponsive",
                "summary": "The detached run's worker process did not say what it was doing within the startup window; a cooperative stop was left under its handle in case it is still alive.",
                "run": handle,
                "worker_output": output,
                "retry_safe": False,
                "side_effect_committed": False,
                **remediation_fields("run_worker_unresponsive"),
            }
        time.sleep(WORKER_PUBLISH_POLL_S)
    state = str(record.get("state"))
    if state in TERMINAL_RUN_STATES:
        return _detached_terminal_result(handle, record, report)
    return {
        "ok": True,
        "tool": "test_reactor_run",
        "run": handle,
        "state": state,
        "detached": True,
        "name": record.get("name"),
        "test_config_path": record.get("test_config_path"),
        "report_path": record.get("report_path", report),
        "started_at": record.get("started_at"),
        "summary": (
            f"The run is detached under handle {handle}; ask `agentic-hil test-reactor-status --run {handle}` what it is doing "
            f"and `agentic-hil test-reactor-stop --run {handle}` to end it early."
            if command_line
            else f"The run is detached under handle {handle}; call `test_reactor_status` with `run` set to it to see what it is "
            "doing, and `test_reactor_stop` with the same `run` to end it early."
        ),
    }


def _detached_terminal_result(handle: str, record: JsonObject, _report: str) -> JsonObject:
    """The start command's answer for a run that already ended.

    The worker published a terminal record before it could be caught at
    ``running``, so there is nothing to launch. There is a verdict, and the
    caller gets it. ``ok`` is the run's own ``run_ok`` so a refused start (a held
    bench answers ``device_busy`` at once) exits non-zero, and the failure's
    ``error_type`` and failed-step fields travel with it instead of being dropped
    behind a handle to a run that is already over."""
    run_ok = record.get("run_ok") is True
    stopped = str(record.get("state")) == RUN_STOPPED
    verdict = "passed" if run_ok else f"did not pass ({record.get('error_type') or 'unknown'})"
    ended = "was stopped on request" if stopped else "ended"
    # A terminal answer uses only the path its record proves was written. The
    # supplied shared path is only for a worker that is still running.
    report_path = run_report_named(record)
    result: JsonObject = {
        "ok": run_ok,
        "tool": "test_reactor_run",
        "run": handle,
        "state": str(record.get("state")),
        "detached": True,
        "run_ok": run_ok,
        "name": record.get("name"),
        "test_config_path": record.get("test_config_path"),
        "started_at": record.get("started_at"),
        "finished_at": record.get("finished_at"),
        "summary": f"The detached run under handle {handle} {ended} before the start command returned and {verdict}; "
        + (f"its report is at {report_path}." if report_path else "no report was written."),
    }
    if report_path:
        result["report_path"] = report_path
    if record.get(CANONICAL_REPORT_KEY):
        result[CANONICAL_REPORT_KEY] = record[CANONICAL_REPORT_KEY]
    if not run_ok:
        result["error_type"] = record.get("error_type") or "unknown"
        for field in ("failed_step", "stopped_after_step"):
            if record.get(field) is not None:
                result[field] = record.get(field)
        result.update(ended_run_remediation(record))
    return result


def ended_run_remediation(record: JsonObject) -> JsonObject:
    """The advice for the error an ended run's record names, for every answer built from that record.

    A run record keeps advice selected from its failing step so every answer
    about that run stays consistent. Older records without stored advice still
    use the run's type lookup."""
    if record.get("run_ok") is True:
        return {}
    stored = {key: record[key] for key in ("remediation", "do_not") if key in record}
    if stored:
        return stored
    return run_remediation_fields(record.get("error_type"))


def _unreadable_record_refusal(config: AgenticHILConfig, handle: str, error: ConfigError) -> ConfigError:
    """The start command's refusal for a record that will not read.

    Since #312 the record reader absorbs every transient face of a publication
    itself, so a `ConfigError` out of it is not a moment caught badly: it is a
    record confirmed unreadable on six looks. Treating that as "not published
    yet" cost the whole wait window and ended in `run_worker_unresponsive`, which
    is a claim about a process, and nothing here has any evidence for it. The
    worker may be running the plan exactly as asked while its record is truncated
    by a full disk, mangled by something else on the machine, or written by a
    version this code cannot read. So the refusal is the read's own: it names the
    record that could not be read and carries the reason that decided it, in the
    details and on the exception chain, instead of substituting a diagnosis.

    No stop is planted under the handle either, and that is the same argument
    from the other side. The unresponsive path plants one because nothing at all
    was published and the worker's state is genuinely unknown; here the worker
    did publish, and ending its run on the strength of this reader's failure to
    parse what it published would be the liveness claim all over again, with a
    live plan cut short by it. The handle is in the refusal, so a caller who
    wants the run stopped can ask for it by name."""
    details: JsonObject = {
        **error.details,
        "run": handle,
        "record_path": display_path(config, str(record_path(config, handle))),
        "record_error": error.summary,
    }
    return ConfigError(
        "run_state_invalid",
        "The detached run published a record this bench cannot read, so the start command cannot say what the run is doing.",
        details,
    )


def _plant_stop_after_unresponsive(config: AgenticHILConfig, handle: str) -> None:
    """Best-effort cooperative stop for a worker that never published in time.

    Written directly rather than through ``request_run_stop`` so it lands even
    when no record has appeared yet, and guarded so a state directory that cannot
    be written does not turn a timeout into a raise. The run reads this between
    its steps and inside a wait, so a worker that later comes alive ends early."""
    try:
        atomic_write_text(
            stop_path(config, handle),
            json.dumps({"run": handle, "requested_at": utc_now_iso(), "requested_by_pid": os.getpid()}, indent=2) + "\n",
        )
    except (ConfigError, OSError, ValueError):
        return


def spawn_run_worker(config: AgenticHILConfig, handle: str, test_config_path: str, *, wait_s: float) -> subprocess.Popen:
    """Start the worker that runs the plan under this handle.

    :func:`~agentic_hil.process.spawn_detached_process` rather than
    ``spawn_managed_process``, and for the reason that name exists: a managed
    child joins a kill-on-close Job Object owned by the run that started it, and
    a detached test run whose whole point is to outlive the command that started
    it would be killed the moment that command returned. Its lifetime is bounded
    by its own rules instead: the plan's bounds, and the stop request.

    Its output goes to a file beside its record rather than to a pipe: nobody is
    left reading a detached run's stderr once the command that started it has
    returned, and a full pipe would block the run mid-plan. The report is what
    a caller reads; this is for the case where there is no report because the
    worker could not get far enough to write one.

    The log is opened before the worker exists, and a runs directory that
    refuses the open refuses the start: it used to leave here as the bare
    ``PermissionError`` it was, which the command printed as a traceback, and
    the same directory would have refused the worker's record next, which is
    the plan run behind a start command that reported the worker never came
    up. So it is the refusal the registration raises for its record, with the
    log named, and no worker is spawned."""
    log_path = worker_log_path(config, handle)
    try:
        # Closed by the `with` below; opened apart from it so the refusal is the open's alone and never the spawn's.
        handle_log = open(log_path, "ab")  # noqa: SIM115
    except OSError as error:
        raise _runs_directory_unwritable(
            config,
            handle,
            "The detached run's log could not be opened under the runs directory, so no worker was started and nothing was touched.",
            error,
            log_path=display_path(config, str(log_path)),
        ) from error
    with handle_log:
        return spawn_detached_process(
            [
                sys.executable,
                "-m",
                "agentic_hil",
                "test-reactor",
                "--test-config",
                test_config_path,
                "--wait-s",
                str(wait_s),
                "--run-handle",
                handle,
            ],
            stdin=subprocess.DEVNULL,
            stdout=handle_log,
            stderr=handle_log,
            cwd=str(config.work_dir),
        )


def worker_output(config: AgenticHILConfig, handle: str, limit: int = 4000) -> str:
    """The tail of what a worker printed.

    Only ever read for a worker that failed to say what it was doing: with no
    record and no report, its own output is the only account of what happened,
    and a start command that answered "it did not come up" without it would send
    an operator to a file they do not know exists."""
    try:
        text = worker_log_path(config, handle).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text[-limit:]


def run_status(config: AgenticHILConfig, handle: str | None = None, *, command_line: bool = False) -> JsonObject:
    """What a handle is doing, or what handles this bench knows.

    `command_line` picks the reader's words where the answer names a next move:
    commands and flags for an operator, tools and arguments for an MCP caller."""
    if handle is None:
        return known_runs(config, command_line=command_line)
    record = read_run_record(config, validated_run_handle(handle))
    if record is None:
        return {
            "ok": False,
            "tool": "test_reactor_status",
            "error_type": "run_not_found",
            "summary": "This bench has no record of a test run under that handle.",
            "run": handle,
            "retry_safe": False,
            "side_effect_committed": False,
            **remediation_fields("run_not_found"),
        }
    state = str(record.get("state"))
    requested_at = stop_requested_at(config, handle)
    if state not in TERMINAL_RUN_STATES and worker_is_gone(config, handle):
        # The gone answer and the record were read in two moments, and a worker
        # that finished between them published its terminal record BEFORE it
        # released the lock the probe just took. So a takeable lock does not
        # decide anything by itself: the record is re-read on the far side of
        # it, and a terminal record found there is the truth of a worker that
        # published and left. Only a still-running record behind a takeable
        # lock is a worker that died with no orderly end.
        record = read_run_record(config, handle) or record
        state = str(record.get("state"))
        if state not in TERMINAL_RUN_STATES:
            return {
                **public_run_fields(record),
                "ok": True,
                "tool": "test_reactor_status",
                "state": RUN_WORKER_GONE,
                "stop_requested_at": requested_at,
                "summary": "The process that was running this plan is gone, so this run has no orderly end and no report of its own.",
                "next_step": worker_gone_next_step(command_line=command_line),
            }
    return {
        **public_run_fields(record),
        "ok": True,
        "tool": "test_reactor_status",
        "state": state,
        "stop_requested_at": requested_at,
        "summary": run_status_summary(state, record, requested_at),
        **(ended_run_remediation(record) if state in TERMINAL_RUN_STATES else {}),
    }


def worker_gone_next_step(*, command_line: bool) -> str:
    """Where a run whose worker is gone sends its reader, in the reader's words.

    The lease read heals the dead owner's holds and names any incident the run
    left. Clearing a standing incident is the operator's signature on a board
    they have checked, so an MCP caller is told to ask for it, never to give it:
    `hardware_recover` takes the operator's own statement, and a caller with no
    one to ask has no statement to pass."""
    if command_line:
        return (
            "The bench is the dead-owner case the coordinator already handles: `agentic-hil lease-status` reads and heals it, "
            "and names a quarantine id for `agentic-hil recover --confirm-safe-state --quarantine-id <id>` if the run had reached the board."
        )
    return (
        "The bench is the dead-owner case the coordinator already handles: call `hardware_lease_status`, which reads and heals it "
        "and names a `quarantine_id` if the run had reached the board. Clearing an incident that stands is the operator's step "
        "after they have checked the board: ask them, and pass their answer to `hardware_recover` as `operator_statement`."
    )


def run_report_named(record: JsonObject) -> str | None:
    """The report a reader is sent to for a finished run: its own copy first.

    The per-run copy under the state root is the run's report; the shared
    workspace path beside it is a mirror the next run replaces, and after any
    later run a reader sent there finds another run's verdict. The mirror is
    named only for a record that carries no per-run path, which is a report
    that could not be written at all."""
    canonical = record.get(CANONICAL_REPORT_KEY)
    if isinstance(canonical, str) and canonical:
        return canonical
    mirror = record.get("report_path")
    return mirror if isinstance(mirror, str) and mirror else None


def run_status_summary(state: str, record: JsonObject, requested_at: str | None) -> str:
    if state in TERMINAL_RUN_STATES:
        verdict = "passed" if record.get("run_ok") else f"did not pass ({record.get('error_type') or 'unknown'})"
        ended = "was stopped on request" if state == RUN_STOPPED else "ended"
        report = run_report_named(record)
        location = f"its report is at {report}." if report else "no report was written."
        return f"This run {ended} and {verdict}; {location}"
    if state == RUN_STARTING:
        # A run that has not published `running` holds nothing yet: it is
        # taking its devices, or waiting for a holder to give one up. Saying it
        # is on its first step would send a reader away expecting a report the
        # device wait may never let the run write.
        pending = " A stop has been requested; the run ends before any step runs." if requested_at else ""
        return f"This run is starting: it is taking the devices its plan declares and has run no step.{pending}"
    progress = record.get("progress") or {}
    where = f"step {progress.get('step')} ({progress.get('action')})" if progress.get("step") else "its first step"
    iteration = f", iteration {progress['iteration']}" if progress.get("iteration") else ""
    pending = " A stop has been requested; it ends after the step it is in." if requested_at else ""
    return f"This run is on {where}{iteration}.{pending}"


def public_run_fields(record: JsonObject) -> JsonObject:
    """The record, less the fields that name this host rather than this run."""
    return {key: value for key, value in record.items() if key not in {"version", "pid"}}


def known_runs(config: AgenticHILConfig, *, command_line: bool = False) -> JsonObject:
    """Every run this bench still has a record of, newest first.

    A listing that could not be taken is refused rather than answered empty. The
    two are one document to whoever reads it and they are opposite facts: a bench
    with no runs and a bench whose runs this process is not allowed to see both
    said "0 test run(s)", and the second one sends somebody away from a run that
    was there the whole time. A record that vanished while the listing was being
    taken is not that case and is simply left out, which is what a listing of a
    directory other processes are still using owes its reader."""
    try:
        paths = _records_newest_first(runs_directory(config))
    except OSError as error:
        return {
            "ok": False,
            "tool": "test_reactor_status",
            "error_type": "run_state_invalid",
            "summary": "This bench's run records could not be listed, so which runs it knows about is unknown.",
            "backend_error": str(error),
            "retry_safe": True,
            "side_effect_committed": False,
            **remediation_fields("run_state_invalid"),
        }
    runs = []
    for path in paths:
        try:
            record = read_run_record(config, path.stem)
        except ConfigError:
            continue
        if record is None:
            continue
        state = str(record.get("state"))
        if state not in TERMINAL_RUN_STATES and worker_is_gone(config, path.stem):
            state = RUN_WORKER_GONE
        runs.append({"run": record.get("run"), "state": state, "name": record.get("name"), "started_at": record.get("started_at"), "updated_at": record.get("updated_at")})
    return {
        "ok": True,
        "tool": "test_reactor_status",
        "runs": runs,
        "active_runs": [item["run"] for item in runs if item["state"] not in TERMINAL_RUN_STATES and item["state"] != RUN_WORKER_GONE],
        "summary": f"This bench has records of {len(runs)} test run(s); "
        + ("name one with --run to see what it is doing." if command_line else "call `test_reactor_status` with one of them as `run` to see what it is doing."),
    }


def request_run_stop(config: AgenticHILConfig, handle: str, *, command_line: bool = False) -> JsonObject:
    """Ask a run to end after the step it is in.

    Cooperative and nothing else: this writes a file, and the run reads it
    between its steps, inside a waiting step and inside the wait for a device
    another run holds. Nothing here reaches the process, so a run cannot be
    left half way through a step by whoever asked it to stop."""
    validated_run_handle(handle)
    record = read_run_record(config, handle)
    if record is None:
        return {
            "ok": False,
            "tool": "test_reactor_stop",
            "error_type": "run_not_found",
            "summary": "This bench has no record of a test run under that handle.",
            "run": handle,
            "retry_safe": False,
            "side_effect_committed": False,
            **remediation_fields("run_not_found"),
        }
    state = str(record.get("state"))
    if state in TERMINAL_RUN_STATES:
        return {
            **public_run_fields(record),
            "ok": True,
            "tool": "test_reactor_stop",
            "state": state,
            "stop_requested": False,
            "summary": "This run had already ended, so nothing was asked of it.",
            **ended_run_remediation(record),
        }
    if worker_is_gone(config, handle):
        return {
            **public_run_fields(record),
            "ok": False,
            "tool": "test_reactor_stop",
            "error_type": "run_worker_gone",
            "state": RUN_WORKER_GONE,
            "summary": "The process that was running this plan is gone, so there is nobody left to honour a cooperative stop.",
            "next_step": worker_gone_next_step(command_line=command_line),
            "retry_safe": False,
            "side_effect_committed": False,
            **remediation_fields("run_worker_gone"),
        }
    requested_at = utc_now_iso()
    atomic_write_text(stop_path(config, handle), json.dumps({"run": handle, "requested_at": requested_at, "requested_by_pid": os.getpid()}, indent=2) + "\n")
    if state == RUN_STARTING:
        # Read inside the device wait as well as between steps, so a run that
        # holds nothing yet ends there: nothing to finish, nothing to close.
        summary = "A stop was requested; the run is still taking its devices, so it ends before any step runs, releases whatever it took and writes its report."
    else:
        summary = "A stop was requested; the run finishes the step it is in, closes its devices in the usual order and writes its report."
    return {
        **public_run_fields(record),
        "ok": True,
        "tool": "test_reactor_stop",
        "state": state,
        "stop_requested": True,
        "stop_requested_at": requested_at,
        "summary": summary,
    }
