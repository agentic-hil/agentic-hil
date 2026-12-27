from __future__ import annotations

import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from agentic_hil.artifacts import sha256_file
from agentic_hil.backends.common import (
    CONTACT_UNPROVEN,
    NOT_CONTACTED,
    contains_any,
    invocation,
    not_executable_refusal,
    spawn_command,
    which,
)
from agentic_hil.childenv import BACKEND_TOOLCHAIN_ENV, child_environment
from agentic_hil.config import (
    GDB_AUTODETECT_CANDIDATES,
    ConfigError,
    display_path,
    executable_is_disabled,
    safe_configured_directory,
)
from agentic_hil.elfsymbols import read_elf_byte_order, read_elf_symbol
from agentic_hil.gdbmi import (
    RESULT_RECORD_PATTERN,
    STOP_RECORD_PREFIX,
    GdbMiClient,
    GdbMiStopResult,
    mi_field,
    mi_string,
    parse_gdb_integer,
    unescape_mi_string,
    write_intel_hex_file,
)
from agentic_hil.knowledge import (
    ALLOW_ALL_SYMBOLS_PERMISSION,
    GDB_AUTODETECTED_MISSING_SCOPE,
    GDB_NOT_CONFIGURED_SCOPE,
    exclusive_permission_fields,
    exclusive_permission_summary,
    permission_denied_fields,
    permission_denied_summary,
    permission_key,
    remediation_fields,
)
from agentic_hil.process import spawn_managed_process, terminate_process_tree
from agentic_hil.report import (
    logs_directory,
    mark_audit_failure,
    mark_side_effect,
    timestamp_for_filename,
    utc_now_iso,
    write_audit_log,
    write_report,
)
from agentic_hil.types import AgenticHILConfig, JsonObject

DEBUG_MODES = ["attach", "reset_halt", "load"]
DEBUG_SYMBOL_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:::[A-Za-z_][A-Za-z0-9_]*)*$")
BREAKPOINT_FILE_PATTERN = re.compile(r"^[A-Za-z0-9_./\\:-]+$")
MEMORY_CONTENTS_PATTERN = re.compile(r"^(?:[0-9a-fA-F]{2})*$")
# The handlers a stop is read as a fault or a reset from (#576): the frame's
# function is the handler or is named after it, such as the C body many fault
# handlers hand the stacked frame to. Names are compared without case and
# underscores, so CMSIS's HardFault_Handler and libopencm3's hard_fault_handler
# read the same. The source path, and any other function that carries one of
# the words, say nothing about why the core stopped.
TARGET_EXCEPTION_HANDLERS = [
    ("hardfaulthandler", "hardfault"),
    ("memmanagehandler", "memmanage"),
    ("busfaulthandler", "busfault"),
    ("usagefaulthandler", "usagefault"),
    ("defaulthandler", "default_handler"),
]
RESET_HANDLER = "resethandler"
SIGNAL_EXCEPTION_NAMES = {"SIGABRT", "SIGBUS", "SIGFPE", "SIGILL", "SIGSEGV"}
ABNORMAL_STOP_REASONS = {"debugger_error", "exception", "fault", "timeout", "unexpected_breakpoint"}
TCP_POLL_INTERVAL_S = 0.05
TCP_CONNECT_TIMEOUT_S = 0.2
MEMORY_READ_CHUNK_BYTES = 1024
# The widths a run of bytes has one integer reading at, and the order it is read
# in where the image names none. See decode_symbol_value and image_byte_order
# for why both are stated rather than assumed.
INTEGER_VALUE_WIDTHS = frozenset({1, 2, 4, 8})
DEFAULT_SYMBOL_VALUE_BYTE_ORDER = "little"
MI_ASYNC_COMMAND = "-gdb-set mi-async on"
GDB_COMMAND_TIMEOUT_CAP_S = 10.0
CONTINUE_COMMAND_TIMEOUT_CAP_S = 5.0
STOP_SESSION_TIMEOUT_CAP_S = 5.0
CLOSE_SESSION_TIMEOUT_S = 1.0
INITIAL_STOP_POLL_TIMEOUT_S = 0.05
OUTPUT_TAIL_CHARS = 65536
# An attach over a board that resets itself can lose the race against the reset
# while GDB connects (#575): the debug server drops the connection it was just
# handed, and GDB answers `-target-select` with this. Until its connect holds,
# an attach has done nothing to the target that a new start does not redo: the
# debug server halted the core, and the dropped connection may have let it run
# again. So the start connects again with a new server and a new GDB, at most
# this many times in all, and names every connect it retried.
ATTACH_CONNECT_ATTEMPTS = 3
DROPPED_CONNECT_PREFIX = "Remote communication error.  Target disconnected"
@dataclass(frozen=True)
class _TeardownProof:
    """One thing a session teardown has to prove: the `error_type` a result that
    did not get it carries, the words that result names it by, and the words
    `close()` raises with."""

    error_type: str
    unconfirmed: str
    close_reason: str


# In the order a teardown takes them. The first proof missing names the error;
# every missing one is named in the summary. A retry that could not gather new
# evidence reports the proofs the original teardown got, unchanged (#637), so
# the phrasing has to make sense for any combination of them.
_TEARDOWN_PROOFS = (
    _TeardownProof("halt_not_confirmed", "the target's halt could not be reconfirmed", "the target was halted"),
    _TeardownProof(
        "breakpoints_not_removed",
        "this session's breakpoints could not be confirmed removed from the target",
        "this session's breakpoints were removed from the target",
    ),
    _TeardownProof(
        "detach_resume_not_confirmed",
        "the backend's auto-resume-on-detach override could not be confirmed installed",
        "the backend's auto-resume-on-detach override was installed",
    ),
)


# What a stop that left the target's state unconfirmed says comes next (#637).
# No retry of debug_stop_session can take a proof again over a connection that
# is gone; the recovery probe_target runs first reaps what is left and reads the
# target back, and a confirmed read ends the session.
UNSETTLED_STOP_NEXT_STEP = "Calling debug_stop_session again cannot settle this; probe_target settles it where the bench allows automatic recovery, and the operator's recovery does otherwise."


def _unconfirmed_teardown_proofs(confirmed: tuple[bool, ...]) -> list[_TeardownProof]:
    """The proofs a teardown did not get, in the order it took them."""
    return [proof for proof, proven in zip(_TEARDOWN_PROOFS, confirmed, strict=True) if not proven]


def _joined_clauses(clauses: list[str], conjunction: str) -> str:
    """The clauses as one sentence fragment, joined by `conjunction`."""
    if len(clauses) == 1:
        return clauses[0]
    if len(clauses) == 2:
        return f"{clauses[0]} {conjunction} {clauses[1]}"
    return f"{', '.join(clauses[:-1])}, {conjunction} {clauses[-1]}"


MONITOR_RESET_HALT_COMMAND = '-interpreter-exec console "monitor reset halt"'
# The phases a start is in before GDB has connected: the debug server may be
# running, but nothing has reached the target through GDB yet.
_BEFORE_GDB_CONNECT_PHASES = frozenset({"not_started", "server_spawned", "server_ready"})
# The console records GDB/MI carries a monitor command's own output in: `@` for
# the target's (what a remote server sends back), `~` for GDB's console.
_CONSOLE_RECORD_PREFIXES = ('@"', '~"')


@dataclass(frozen=True)
class GdbServerSteps:
    """The steps of a debug session that each backend's GDB server answers in its own words (#624).

    Everything else a session does is GDB's and the same on every server. These
    are not, and each was written against OpenOCD until a second server needed
    sessions:

    `ready_line` is the line the server prints once its GDB port listens, as a
    format with `{port}`. A start that has one waits for it for the port the
    start reserved and leaves the port to GDB; without one, a start finds the
    port ready by connecting to it (#586). `ready_line_ends_the_line` says
    whether the server ends the line there (OpenOCD) or carries on after the
    port (pyOCD names the core and its logger), in which case the port has to
    end where the number ends, so a start never takes a longer port's line for
    its own. `other_ready_lines` are the words other releases of the same server
    print there instead, in the same format. A start takes whichever arrives, so
    it neither has to ask the server for its release first nor waits out its
    whole budget on a release that worded the line anew.

    `reset_halt_command` is the GDB/MI command that resets the core into halt,
    and `reset_halt_confirmation` the words the server prints when it did. A
    server that answers `^done` whether or not the core halted (pyOCD) names
    them, and its reset is believed only on them; without them the `^done` is
    the server's statement that the reset halted.

    `detach_guard_command` is what keeps the core halted once GDB lets go. A
    server that resumes the core when its last GDB client leaves and has a
    command that stops it (OpenOCD's `gdb-detach` and `gdb-end` events) names
    that command, and it is sent before GDB detaches. A server without one
    (None) is ended before GDB detaches instead, so it never sees its client
    leave, and the guard is confirmed by the server having exited.

    `server_resets_at_start` says whether, in a reset mode, starting the server
    already reset the core (OpenOCD's `init; reset halt`). A server that does
    not leaves the reset to the GDB command, so a start that fails before GDB
    connects reached the target no more than an attach does. It also means the
    stop GDB reports for its connect comes before the reset, and is not the
    session's.

    `graceful_server_shutdown` says whether the server may be asked to stop
    (SIGTERM on POSIX) before it is killed. A server whose own shutdown resumes
    the core (ST-LINK_gdbserver) says False and is killed outright, because a
    kill is the only end the recordings show leaving a halted core halted.
    """

    ready_line: str | None
    ready_line_ends_the_line: bool = True
    other_ready_lines: tuple[str, ...] = ()
    reset_halt_command: str = MONITOR_RESET_HALT_COMMAND
    reset_halt_confirmation: str | None = None
    detach_guard_command: str | None = None
    server_resets_at_start: bool = True
    graceful_server_shutdown: bool = True

    def ready_lines_for(self, port: int) -> tuple[str, ...]:
        """Every wording of the ready line for `port`, or none where the port is
        found ready by connecting to it."""
        if self.ready_line is None:
            return ()
        return tuple(wording.format(port=port) for wording in (self.ready_line, *self.other_ready_lines))

    def is_ready_line(self, line: str, port: int) -> bool:
        text = line.rstrip("\r\n")
        expected = self.ready_lines_for(port)
        if self.ready_line_ends_the_line:
            return text.endswith(expected)
        return any(re.search(re.escape(wording) + r"(?!\d)", text) is not None for wording in expected)


@dataclass
class ServerCompanion:
    """The server a backend's GDB server reaches the probe through, for one session (#624).

    ST-LINK_gdbserver started with `-t` reaches the probe through stlink-server
    instead of holding the probe's USB itself. `process` is the one the session
    started, or None where it started none: one already running is shared and
    left to whoever started it, and a backend without one runs its server on
    the probe directly. `record` is what the session reports about it, as
    `probe_server` beside the session, and gains `ended` and `returncode` once
    the session has ended the process. That is only ever after the GDB server
    has exited, so the server is never cut off from the probe while it runs.

    `stop_leaves_probe_unconfirmed` is the backend's own statement that ending
    this session's GDB server can leave the in-circuit debugger or programmer
    refusing its next opener, which the record names in `stop_risk`
    (ST-LINK_gdbserver killed while it held the probe's USB itself, recorded).
    A start that failed and had to end such a server therefore cannot report
    the hardware as untouched: see `_startup_effect_fields`.

    `end`, where a backend gives one, is how the session is done with a server
    other sessions may share, called in place of ending `process`: the backend
    decides there whether the server ends and says so in `record`."""

    process: subprocess.Popen | None
    record: JsonObject
    ended: bool = False
    stop_leaves_probe_unconfirmed: bool = False
    end: Callable[[float], None] | None = None


def console_output(records: list[str]) -> list[str]:
    """The lines a GDB/MI command's console records printed, unescaped, in order."""
    lines: list[str] = []
    for record in records:
        if record.startswith(_CONSOLE_RECORD_PREFIXES) and record.endswith('"'):
            text = unescape_mi_string(record[2:-1])
            lines.extend(line.strip() for line in text.splitlines() if line.strip())
    return lines


class GdbDebugSession:
    def __init__(self, session_id: str, artifact: JsonObject, mode: str, gdb_port: int, server: subprocess.Popen[str], server_args: list[str], log_path: str):
        self.session_id = session_id
        self.artifact = artifact
        self.mode = mode
        self.gdb_port = gdb_port
        self.server = server
        self.server_args = server_args
        self.log_path = log_path
        self.started_at = utc_now_iso()
        self.status = "starting"
        self.stop_reason: JsonObject | None = None
        self.gdb_stop_records: deque[str] = deque(maxlen=16)
        self.breakpoints: list[JsonObject] = []
        self.next_breakpoint_id = 1
        self.gdb: GdbMiClient | None = None
        self.server_stdout = ""
        self.server_stderr = ""
        self.server_readers: list[threading.Thread] = []
        # The line the debug server prints once this session's GDB port listens,
        # in every wording its backend names and none where it names none, and
        # the event the output readers set as it arrives. See
        # `wait_for_ready_line`.
        self.server_ready_lines: tuple[str, ...] = ()
        self.server_ready = threading.Event()
        self.load_phase = "not_started"
        self.firmware_load_status = "not_started"
        # Set only when a teardown leaves the target's own state (not merely
        # process cleanup) unconfirmed: halt could not be reconfirmed, or the
        # backend's auto-resume-on-detach override could not be verified
        # installed. A retried teardown must not treat this the way it treats
        # a status left `cleanup_required` by a plain process-cleanup failure
        # (where the target state proof already succeeded) -- see
        # `stop_session` and `close`.
        self.hardware_state_unconfirmed = False
        # The proofs (halt, breakpoints removed, detach guard) the teardown that
        # set `hardware_state_unconfirmed` got. A retried teardown has no
        # connection to take them again on, so it reports these (#637). All
        # false until a teardown records its own.
        self.teardown_proofs: tuple[bool, bool, bool] = (False, False, False)
        # What a server without a detach command did as its guard: ended before
        # GDB detached, and whether it was gone. Logged with the session, so the
        # evidence for a guard confirmed this way is the server's own exit.
        self.detach_guard: JsonObject | None = None
        # What the teardown of a server that goes before GDB detaches did about
        # this session's breakpoints, while GDB could still reach the target.
        # Logged with the session: see `_remove_breakpoints_before_end`.
        self.breakpoint_removal: JsonObject | None = None
        # Whether this session itself ended a debug server that was still
        # running, rather than finding one that had exited on its own. Set when
        # the end finds it running (`_end_server_process`) and when the failure
        # that leads to one does (`_note_server_running_at_failure`), because
        # between those two moments the server can exit and make the end look
        # like its own. What such an end can leave behind is the backend's to
        # say (`ServerCompanion.stop_leaves_probe_unconfirmed`).
        self.server_ended_while_running = False
        # The server this session's GDB server reaches the probe through, where
        # its backend starts one (see ServerCompanion).
        self.companion: ServerCompanion | None = None


class _AuditRefusedResponse:
    """Failed-command view returned when the permanent audit latch refuses a new
    MI command (executed=False) or invalidates one whose evidence write failed
    right after execution (executed=True)."""

    def __init__(self, error: Exception, original: object | None = None):
        self.executed = original is not None and bool(getattr(original, "ok", False))
        self.line = str(getattr(original, "line", "")) if original is not None else ""
        self.records = list(getattr(original, "records", [])) if original is not None else []
        self.result_class = "error"
        self.timed_out = False
        self.error_message = f"Debug audit write failed; further hardware commands are blocked: {error}"
        self.ok = False
        self.audit_failure = True


class GdbDebugSessions:
    """Typed GDB/MI debug sessions against a debugger's own GDB server (OpenOCD, pyOCD).

    `server_steps` is what that server answers in its own words: the line it
    prints once its GDB port listens, its reset into halt and how it confirms
    one, and how the core is kept halted once GDB lets go. See `GdbServerSteps`.
    """

    def __init__(
        self,
        config: AgenticHILConfig,
        backend_name: str,
        resolve_server: Callable[[], JsonObject],
        build_server_args: Callable[[str, int, bool], list[str]],
        classify_server_output: Callable[[str], str],
        server_steps: GdbServerSteps,
        read_start_failure: Callable[[str, list[str]], JsonObject | None] | None = None,
        read_start_context: Callable[[JsonObject], JsonObject | None] | None = None,
        start_server_companion: Callable[[float], ServerCompanion | None] | None = None,
    ):
        self.config = config
        self.backend_name = backend_name
        self._resolve_server = resolve_server
        self._build_server_args = build_server_args
        self._classify_server_output = classify_server_output
        self._server_steps = server_steps
        # What a backend can read out of a dead server's output that classifying
        # its words alone cannot. The one case there is: the server's command line
        # carries the same probe-selection `-c` values the backend's tool path puts
        # on its own, and a release that does not register one refuses it inside the
        # interpreter, before `init`. The tool path reads that and names the
        # command; without this the start classified from words and answered
        # `debugger_error` / `unknown_debugger_error` for a server that provably
        # stopped at its first `-c`. Given the output and the server's argv, and
        # answering None where it has nothing to add.
        self._read_start_failure = read_start_failure
        # What a backend knows about a start whatever its server then did with
        # it: facts about the command line it was built with, known before it
        # ran. Given the finished classification and answering None where it has
        # nothing to add, so it rides out on the start that timed out as well,
        # which is the one surface the reading above cannot reach.
        self._read_start_context = read_start_context
        # What a backend starts before each GDB server, given the start's
        # timeout: the server that one reaches the probe through, or None. Called
        # ahead of `build_server_args`, so the arguments can say how the server
        # reaches the probe. See ServerCompanion.
        self._start_server_companion = start_server_companion
        self.session: GdbDebugSession | None = None
        # Permanent audit latch: once evidence persistence breaks, it stays
        # broken for this service instance; it is never consumed by reporting.
        self._audit_broken: Exception | None = None

    def start_session(self, artifact: JsonObject, mode: str = "attach", timeout_s: float | None = None) -> JsonObject:
        tool = "debug_start_session"
        if mode not in DEBUG_MODES:
            return self._report({"ok": False, "tool": tool, "backend": self.backend_name, "error_type": "invalid_argument", "summary": "Invalid debug session mode.", "allowed_values": DEBUG_MODES})
        if self.session is not None and self.session.status != "stopped":
            return self._report({"ok": False, "tool": tool, "backend": self.backend_name, "error_type": "session_already_active", "summary": "A debug session is already active. Stop it with debug_stop_session first.", "session": self._session_status(self.session)})
        permission = self._start_permission(tool, mode)
        if not permission["ok"]:
            return self._report(permission)
        if self._audit_broken is not None:
            return self._report({"ok": False, "tool": tool, "backend": self.backend_name, "error_type": "audit_broken", "summary": "Debug audit evidence is broken; resolve the recorded incident before starting new sessions.", "cleanup_required": True, "quarantined": True, "side_effect_committed": False, "side_effect_status": "not_started"})
        resolved_server = self._resolve_server()
        if not resolved_server.get("ok"):
            return self._report({"tool": tool, **resolved_server})
        resolved_gdb = self._resolve_gdb()
        if not resolved_gdb["ok"]:
            return self._report({"tool": tool, **resolved_gdb})

        timeout = self.config.debugger.timeout_s if timeout_s is None else min(self.config.debugger.timeout_s, max(0.1, timeout_s))
        started_at = utc_now_iso()
        start = time.perf_counter()
        retried_connects: list[JsonObject] = []
        dropped_session: GdbDebugSession | None = None
        while True:
            try:
                result = self._start_attempt(tool, artifact, mode, resolved_server, resolved_gdb, timeout, started_at, start)
            except BaseException:
                # Interrupted after a dropped connect, the start leaves the
                # target as unknown as that connect did.
                if dropped_session is not None and self.session is None:
                    self.session = dropped_session
                raise
            dropped = self._dropped_connect(mode, result)
            if dropped is None or len(retried_connects) + 1 >= ATTACH_CONNECT_ATTEMPTS:
                break
            retried_connects.append(dropped)
            # Its processes are gone, and the next start owns the target.
            dropped_session = self.session
            self.session = None
        if retried_connects:
            result["retried_connects"] = retried_connects
            if result.get("ok") is True:
                dropped_what = "the first connect" if len(retried_connects) == 1 else f"the first {len(retried_connects)} connects"
                result["summary"] = f"{result['summary']} The debug server dropped {dropped_what}, and the start connected again."
            elif result.get("side_effect_status") not in {"unknown", "partial"}:
                # This start never reached the target, but the dropped connect
                # did, and nothing since has settled what it left there.
                for field in ("side_effect_committed", "target_contacted"):
                    result.pop(field, None)
                result.update({"side_effect_status": "unknown", "retry_safe": False, "target_state": "unknown", "hardware_state": "unknown", "cleanup_required": True})
                result["summary"] = f"{result['summary']} An earlier connect of this start was dropped by the debug server, so the target state is unknown."
                if self.session is None:
                    self.session = dropped_session
        return self._report(result)

    def _start_attempt(self, tool: str, artifact: JsonObject, mode: str, resolved_server: JsonObject, resolved_gdb: JsonObject, timeout: float, started_at: str, start: float) -> JsonObject:
        companion = self._start_server_companion(timeout) if self._start_server_companion is not None else None
        try:
            reservation = reserve_tcp_port()
            gdb_port = reservation.port
            try:
                server_args = self._build_server_args(str(resolved_server["executable_path"]), gdb_port, mode != "attach")
                log_path = str(Path(logs_directory(self.config)) / f"gdb-debug-{timestamp_for_filename()}.json")
            except BaseException:
                reservation.release()
                raise
        except BaseException as error:
            self._end_companion_after_failed_start(companion, error)
            raise
        # The server binds this port by number, so the reservation has to go
        # first; releasing it here, immediately before the spawn, is the shortest
        # the handover window gets. See ReservedTcpPort for what the hold buys.
        reservation.release()
        try:
            server = spawn_managed_process(
                server_args,
                cwd=str(Path(str(resolved_server["executable_path"])).parent),
                env=child_environment(BACKEND_TOOLCHAIN_ENV),
                text=True,
                encoding="utf-8",
                errors="replace",
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except OSError as error:
            # The spawn itself raised: no server process ever existed, so
            # nothing was started that could have touched the target. Marked as
            # such so the failed call refuses instead of quarantining a board
            # it provably never reached.
            result = {"ok": False, "tool": tool, "backend": self.backend_name, "error_type": "debugger_not_found", "summary": "Debug server process could not be started.", "backend_error": str(error), "target_contacted": False, "side_effect_committed": False, "side_effect_status": "not_started", "retry_safe": True}
            try:
                self._end_companion_after_failed_start(companion, error, raise_cleanup_error=True)
            except Exception as cleanup_error:
                result.update({"cleanup_required": True, "cleanup_error": f"probe_server: {type(cleanup_error).__name__}: {cleanup_error}"})
            if companion is not None:
                result["probe_server"] = dict(companion.record)
            return result

        session = GdbDebugSession(f"debug-{timestamp_for_filename()}", artifact, mode, gdb_port, server, server_args, log_path)
        session.companion = companion
        session.load_phase = "server_spawned"
        session.server_ready_lines = self._server_steps.ready_lines_for(gdb_port)
        self.session = session
        try:
            self._start_output_readers(session)
        except BaseException as error:
            running = self._note_server_running_at_failure(session)
            cleanup_error = self._cleanup_session(session, STOP_SESSION_TIMEOUT_CAP_S)
            if cleanup_error is not None:
                session.status = "cleanup_required"
            else:
                self.session = None
            if isinstance(error, (KeyboardInterrupt, SystemExit)):
                if cleanup_error is not None:
                    error.args = (*error.args, f"Cleanup error: {cleanup_error}")
                raise
            result = {"ok": False, "tool": tool, "backend": self.backend_name, "error_type": "debug_session_setup_failed", "summary": "Debug server output readers could not be started.", "backend_error": str(error)}
            if cleanup_error is not None:
                result.update({"cleanup_required": True, "cleanup_error": cleanup_error, **self._probe_server_fields(session)})
            else:
                result.update({"cleanup_confirmed": True, **self._startup_effect_fields(session, server_exit=self._unread_server_exit(session, running))})
                if result.get("cleanup_required") is True:
                    session.status = "cleanup_required"
                    self.session = session
            return result

        if session.server_ready_lines:
            ready = wait_for_ready_line(session.server_ready, timeout, server)
        else:
            ready = wait_for_tcp_port(gdb_port, timeout, server)
        if not ready:
            # Read once, before the cleanup that ends a server still running:
            # afterwards an exit of its own and an end of ours look alike. Kept
            # on the session by the read itself, so an exit in the window
            # between it and the cleanup cannot take the answer with it.
            timed_out = self._note_server_running_at_failure(session)
            failure = self._start_failure(session, tool, started_at, start, timeout, timed_out=timed_out)
            cleanup_error = self._cleanup_session(session, STOP_SESSION_TIMEOUT_CAP_S)
            if cleanup_error is not None:
                failure["cleanup_error"] = cleanup_error
                failure["cleanup_required"] = True
                failure.update(self._probe_server_fields(session))
                session.status = "cleanup_required"
            else:
                # The classified failure goes back in as this start's evidence
                # about its server: where the server ended by itself, the
                # backend's reading of its last words is what says whether
                # anything was reached before it did.
                failure.update({"cleanup_confirmed": True, **self._startup_effect_fields(session, timed_out=timed_out, server_exit=failure)})
                if failure.get("cleanup_required") is True:
                    session.status = "cleanup_required"
                else:
                    self.session = None
            return failure
        session.load_phase = "server_ready"

        try:
            session.gdb = GdbMiClient(str(resolved_gdb["executable"]), str(Path(str(resolved_gdb["executable"])).parent))
        except BaseException as error:
            running = self._note_server_running_at_failure(session)
            cleanup_error = self._cleanup_session(session, STOP_SESSION_TIMEOUT_CAP_S)
            if cleanup_error is not None:
                session.status = "cleanup_required"
            else:
                self.session = None
            if isinstance(error, (KeyboardInterrupt, SystemExit)):
                if cleanup_error is not None:
                    error.args = (*error.args, f"Cleanup error: {cleanup_error}")
                raise
            result = {"ok": False, "tool": tool, "backend": self.backend_name, "error_type": "gdb_start_failed", "summary": "GDB/MI process could not be initialized.", "backend_error": str(error)}
            if cleanup_error is not None:
                result.update({"cleanup_required": True, "cleanup_error": cleanup_error, **self._probe_server_fields(session)})
            else:
                result.update({"cleanup_confirmed": True, **self._startup_effect_fields(session, server_exit=self._unread_server_exit(session, running))})
                if result.get("cleanup_required") is True:
                    session.status = "cleanup_required"
                    self.session = session
            return result
        initialized = self._initialize_gdb(session, timeout)
        if not initialized["ok"]:
            cleanup_error = self._cleanup_session(session, STOP_SESSION_TIMEOUT_CAP_S)
            result = {"tool": tool, "backend": self.backend_name, "started_at": started_at, **initialized, "log_path": display_path(self.config, log_path)}
            # The companion record again, now that the cleanup has been through
            # it: the failure was written while the companion was still running,
            # and what became of it is part of what this start left behind.
            result.update(self._probe_server_fields(session))
            if cleanup_error is not None:
                result["cleanup_error"] = cleanup_error
                result["cleanup_required"] = True
                session.status = "cleanup_required"
            else:
                result["cleanup_confirmed"] = True
                if result.get("side_effect_status") not in {"unknown", "partial"}:
                    result.update({"side_effect_committed": False, "side_effect_status": "not_started", "retry_safe": True})
                    self.session = None
                else:
                    result["cleanup_required"] = True
                    session.status = "cleanup_required"
            return result

        session.status = "halted"
        self._refresh_session_stop(session, INITIAL_STOP_POLL_TIMEOUT_S)
        self._write_session_log(session)
        result: JsonObject = {
            "ok": True,
            "tool": tool,
            "backend": self.backend_name,
            "started_at": started_at,
            "finished_at": utc_now_iso(),
            "elapsed_ms": int((time.perf_counter() - start) * 1000),
            "session": self._session_status(session),
            "artifact": public_artifact(artifact),
            "mode": mode,
            "gdb_port": gdb_port,
            "log_path": display_path(self.config, log_path),
            "summary": "Debug session started and target is halted.",
        }
        result.update(target_stop_fields(session.stop_reason))
        return result

    def stop_session(self, timeout_s: float | None = None) -> JsonObject:
        tool = "debug_stop_session"
        session = self.session
        if session is None or session.status == "stopped":
            return {"ok": True, "tool": tool, "backend": self.backend_name, "active": False, "status": "stopped", "safe_state_confirmed": True, "summary": "No debug session is active."}
        timeout = min(self.config.debugger.timeout_s, STOP_SESSION_TIMEOUT_CAP_S)
        if timeout_s is not None:
            timeout = min(timeout, max(0.1, timeout_s))
        # Fixed sequence, in this order, every time a session ends: confirm the
        # target is halted (reconfirming with an explicit interrupt if the last
        # known state does not already say so), take this session's breakpoints
        # off the target while GDB can still reach it, tell the backend not to
        # resume it on its own once this connection goes away, and only then
        # tear the connection down. See `_confirm_halted_before_end`,
        # `_remove_breakpoints_before_end` and `_pin_no_resume_on_detach` for
        # why each step exists, and why the breakpoints go before the guard: on
        # a server that is ended as its guard, the guard is also the moment the
        # removal can no longer be carried to the target.
        #
        # Skipped when the session already entered as cleanup_required *and*
        # that state was left by a plain process-cleanup failure, not by a
        # target-state incident (`session.hardware_state_unconfirmed`): a
        # cleanup-only failure already ran this same sequence over the
        # connection and got a real proof out of it before cleanup itself
        # failed, so a retry only needs to finish tidying up, not re-prove
        # what it already proved.
        #
        # A target-state incident is different: nothing about retrying this
        # call can manufacture new evidence about a connection that is
        # already, permanently gone, so the incident is preserved every time
        # this is called again, until an operator's recovery or a later machine
        # action that resets and rereads the target establishes the board state.
        # That is tracked at the lease level, not synthesized here from a retry
        # alone. The retry repeats the proofs the original teardown got (#637):
        # forcing them all false told a caller the halt was never confirmed when
        # it had been, and a proof a retry cannot take again is not unproven.
        already_unsettled = session.status == "cleanup_required"
        retry_without_new_evidence = already_unsettled and session.hardware_state_unconfirmed
        if retry_without_new_evidence:
            proofs = session.teardown_proofs
        elif already_unsettled:
            proofs = (True, True, True)
        else:
            # One statement each, in the order the sequence above describes: the
            # guard is also the end of the connection the removal travels over.
            halted = self._confirm_halted_before_end(session, timeout)
            removed = self._remove_breakpoints_before_end(session, timeout)
            pinned = self._pin_no_resume_on_detach(session, timeout)
            proofs = (halted, removed, pinned)
        halt_confirmed, breakpoints_removed, detach_pinned = proofs
        teardown_fields: JsonObject = {"halt_not_confirmed": not halt_confirmed, "breakpoints_removed_confirmed": breakpoints_removed, "detach_resume_guard_confirmed": detach_pinned}
        unconfirmed = _unconfirmed_teardown_proofs(proofs)
        cleanup_error = self._cleanup_session(session, timeout)
        if cleanup_error is not None:
            session.status = "cleanup_required"
            if unconfirmed:
                session.hardware_state_unconfirmed = True
                session.teardown_proofs = proofs
            return self._report({"ok": False, "tool": tool, "backend": self.backend_name, "active": True, "status": "cleanup_required", "hardware_state": "unknown", "cleanup_required": True, "safe_state_confirmed": False, **teardown_fields, "error_type": "cleanup_failed", "cleanup_error": cleanup_error, "session": self._session_status(session), "log_path": display_path(self.config, session.log_path), "summary": "Debug session cleanup failed; ownership is retained for retry."})
        if unconfirmed:
            session.status = "cleanup_required"
            session.hardware_state_unconfirmed = True
            session.teardown_proofs = proofs
            unconfirmed_what = _joined_clauses([proof.unconfirmed for proof in unconfirmed], "and")
            return self._report({
                "ok": False,
                "tool": tool,
                "backend": self.backend_name,
                "active": True,
                "status": "cleanup_required",
                "hardware_state": "unknown",
                "cleanup_required": True,
                "safe_state_confirmed": False,
                **teardown_fields,
                "error_type": unconfirmed[0].error_type,
                "session": self._session_status(session),
                "log_path": display_path(self.config, session.log_path),
                "summary": f"Debug session processes were cleaned up, but {unconfirmed_what} before the session ended. {UNSETTLED_STOP_NEXT_STEP}",
            })
        session.status = "stopped"
        session.hardware_state_unconfirmed = False
        self.session = None
        return self._report({"ok": True, "tool": tool, "backend": self.backend_name, "active": False, "status": "stopped", "safe_state_confirmed": True, **teardown_fields, "session": self._session_status(session), "log_path": display_path(self.config, session.log_path), "summary": "Debug session stopped with the target confirmed halted."})

    def get_session_status(self) -> JsonObject:
        session = self.session
        if session is not None and session.status not in {"stopped", "error", "cleanup_required"} and session.gdb is not None:
            self._refresh_session_stop(session)
        active = session is not None and session.status != "stopped"
        result: JsonObject = {"ok": True, "tool": "debug_get_session_status", "backend": self.backend_name, "active": active, "status": session.status if session else "stopped", "session": self._session_status(session) if session else None}
        if session is not None and session.status == "cleanup_required":
            result.update({"cleanup_required": True, "hardware_state": "unknown", "quarantined": True})
        result.update(target_stop_fields(session.stop_reason if session else None))
        return self._status_report(result)

    def set_breakpoint(self, location: JsonObject | str) -> JsonObject:
        tool = "debug_set_breakpoint"
        session_result = self._require_session(tool)
        if not session_result["ok"]:
            return self._report(session_result)
        session = session_result["session"]
        normalized = normalize_breakpoint_location(tool, location)
        if not normalized["ok"]:
            return self._report(normalized)
        normalized_location = normalized["location"]
        if "symbol" in normalized_location:
            authorized = self._validate_symbol(tool, str(normalized_location["symbol"]))
            if not authorized["ok"]:
                return self._report(authorized)
        elif not self.config.debug.allow_all_symbols:
            return self._report({
                "ok": False,
                "tool": tool,
                "backend": self.backend_name,
                "error_type": "permission_denied",
                "summary": permission_denied_summary("File and line breakpoints require debug.allow_all_symbols.", ALLOW_ALL_SYMBOLS_PERMISSION),
                **permission_denied_fields(ALLOW_ALL_SYMBOLS_PERMISSION),
            })
        response = self._gdb_command(session, f"-break-insert {mi_string(normalized['gdb_location'])}")
        backend_id = mi_field(response.line, "number")
        valid_backend_id = isinstance(backend_id, str) and backend_id.isdigit()
        if response.ok and valid_backend_id:
            breakpoint = {"id": session.next_breakpoint_id, "backend_id": backend_id, "location": normalized["location"], "gdb_location": normalized["gdb_location"]}
            session.next_breakpoint_id += 1
            session.breakpoints.append(breakpoint)
            self._write_session_log(session)
            if self._audit_broken is not None:
                return self._report({"ok": False, "tool": tool, "backend": self.backend_name, "error_type": "audit_broken", "summary": "Breakpoint was set but its audit evidence could not be persisted.", "cleanup_required": True, "quarantined": True, "side_effect_committed": True, "side_effect_status": "unknown", "breakpoint": breakpoint, "session": self._session_status(session), "log_path": display_path(self.config, session.log_path)})
            return self._report({"ok": True, "tool": tool, "backend": self.backend_name, "breakpoint": breakpoint, "session": self._session_status(session), "log_path": display_path(self.config, session.log_path), "summary": "Breakpoint set."})
        # Lost ACK, unparsable backend ID, or post-execution audit break: the
        # breakpoint may exist on the target, so it is tracked provisionally and
        # only backend reconciliation may later prove it gone.
        effect_unconfirmed = response.timed_out or bool(getattr(response, "executed", False)) or (response.ok and not valid_backend_id)
        if effect_unconfirmed:
            provisional = {"id": session.next_breakpoint_id, "backend_id": backend_id if valid_backend_id else None, "location": normalized["location"], "gdb_location": normalized["gdb_location"], "provisional": True}
            session.next_breakpoint_id += 1
            session.breakpoints.append(provisional)
            self._write_session_log(session)
            failure = {**self._gdb_failure(tool, session, response.error_message or "Breakpoint insert was not confirmed by the backend.", response.timed_out, response=response), "side_effect_status": "unknown", "cleanup_required": True, "provisional_breakpoint": provisional}
            return self._report(failure)
        return self._report(self._gdb_failure(tool, session, response.error_message, response.timed_out, response=response))

    def list_breakpoints(self) -> JsonObject:
        session = self.session
        active = session is not None and session.status != "stopped"
        result: JsonObject = {"ok": True, "tool": "debug_list_breakpoints", "backend": self.backend_name, "active": active, "status": session.status if session else "stopped", "breakpoints": list(session.breakpoints) if session else []}
        if session is not None and session.status == "cleanup_required":
            result.update({"cleanup_required": True, "quarantined": True, "hardware_state": "unknown"})
        return self._status_report(result)

    def clear_breakpoints(self) -> JsonObject:
        tool = "debug_clear_breakpoints"
        session_result = self._require_session(tool)
        if not session_result["ok"]:
            return self._report(session_result)
        session = session_result["session"]
        # Preserve the target's stop reason: a delete that never gets an answer
        # may make _gdb_command mark the debugger as failed, which must not turn
        # a confirmed target stop into a debugger_error stop. Clearing
        # breakpoints does not change target execution state.
        prior_stop_reason = session.stop_reason
        removal = self._remove_backend_breakpoints(session)
        if removal["stage"] == "list":
            return self._report({"ok": False, "tool": tool, "backend": self.backend_name, "error_type": "breakpoint_reconciliation_failed", "summary": "Backend breakpoint list could not be read; cleanup remains unconfirmed.", "cleanup_required": True, "side_effect_status": "unknown", "session": self._session_status(session), "log_path": display_path(self.config, session.log_path)})
        if removal["stage"] == "delete":
            response = removal["response"]
            return self._report({**self._gdb_failure(tool, session, response.error_message, response.timed_out, response=response), "side_effect_status": "unknown", "cleanup_required": True})
        if removal["stage"] == "confirm":
            return self._report({"ok": False, "tool": tool, "backend": self.backend_name, "error_type": "breakpoint_reconciliation_failed", "summary": "Backend still reports breakpoints after cleanup.", "remaining_backend_breakpoints": removal["remaining"], "cleanup_required": True, "side_effect_status": "unknown", "session": self._session_status(session), "log_path": display_path(self.config, session.log_path)})
        cleared = int(removal["cleared"])
        # The backend is authoritatively empty; only now is the local list safe
        # to drop, including provisional entries whose ACK was lost.
        session.breakpoints.clear()
        # Restore the pre-clear stop reason if a tolerated missing-breakpoint
        # delete poisoned it to a spurious debugger_error.
        if session.stop_reason is not None and str(session.stop_reason.get("stop_reason")) == "debugger_error":
            session.stop_reason = prior_stop_reason
        self._write_session_log(session)
        result: JsonObject = {"ok": True, "tool": tool, "backend": self.backend_name, "cleared": cleared, "backend_reconciled": True, "session": self._session_status(session), "log_path": display_path(self.config, session.log_path), "summary": "All breakpoints cleared and reconciled with the backend."}
        if self._audit_broken is not None:
            result.update({"ok": False, "error_type": "audit_broken", "cleanup_required": True, "quarantined": True})
        return self._report(result)

    def _remove_backend_breakpoints(self, session: GdbDebugSession, timeout_s: float | None = None, *, containment: bool = False) -> JsonObject:
        """Delete every breakpoint the backend reports, reconciled against its own list.

        `{"stage": "removed", "cleared": N}` once the backend reports none, and
        otherwise the stage that did not get there: `list` (its list could not
        be read), `delete` (a delete the backend refused, with its `response`)
        or `confirm` (breakpoints it still reports, as `remaining`).

        Reconciles from the backend's authoritative list FIRST and deletes only
        numbers GDB actually reports. Driving deletes from the local list would
        re-issue `-break-delete N` for an id GDB already removed after a lost
        ACK, and real GDB answers "No breakpoint number N", wedging every retry.
        """
        remaining = self._backend_breakpoint_numbers(session, timeout_s, containment=containment)
        if remaining is None:
            return {"stage": "list"}
        cleared = 0
        for number in remaining:
            response = self._gdb_command(session, f"-break-delete {number}", timeout_s, containment=containment)
            if not response.ok and not _is_missing_breakpoint_error(response):
                return {"stage": "delete", "response": response}
            cleared += 1
        confirm = self._backend_breakpoint_numbers(session, timeout_s, containment=containment)
        if confirm is None or confirm:
            return {"stage": "confirm", "remaining": confirm}
        return {"stage": "removed", "cleared": cleared}

    def _backend_breakpoint_numbers(self, session: GdbDebugSession, timeout_s: float | None = None, *, containment: bool = False) -> list[str] | None:
        response = self._gdb_command(session, "-break-list", timeout_s, containment=containment)
        if not response.ok:
            return None
        # Only top-level breakpoint numbers; multi-location rows use N.M ids that
        # the plain-integer capture deliberately skips.
        return re.findall(r'number="(\d+)"', response.line)

    def continue_execution(self, timeout_s: float | None = None) -> JsonObject:
        tool = "debug_continue"
        session_result = self._require_session(tool)
        if not session_result["ok"]:
            return self._report(session_result)
        session = session_result["session"]
        # The one permission that gates lifting the core off a halt. Every other
        # session tool reads or holds the target rather than resuming it, so none
        # of them are gated on this: opening a session (an SWD attach halts the
        # core) and inspecting one already needs no more than allow_probe already
        # requires, the same "reading may still perturb, but exclusivity answers
        # for that" rule AgenticHILConfig.read_free states for the rest of this
        # project. Checked before the "already stopped" fast path below on
        # purpose: whether the target happens to be sitting in a fault is not a
        # reason to skip asking whether this bench may resume it at all, and
        # `debug_get_stop_reason` already answers the same question this fast
        # path would without needing this grant.
        if not self.config.debugger.permissions.allow_debug_execution:
            return self._report(self._permission_denied(
                tool,
                "Resuming target execution requires allow_debug_execution in the authoritative config.",
                self._permission_key("allow_debug_execution"),
                remediation_scope="allow_debug_execution",
            ))
        self._refresh_session_stop(session)
        if session.stop_reason is not None and str(session.stop_reason.get("stop_reason")) in {"debugger_error", "exception", "fault"}:
            return self._report(self._stopped_result(tool, session, "Target is already stopped"))
        timeout = self.config.debugger.timeout_s if timeout_s is None else min(self.config.debugger.timeout_s, max(0.1, timeout_s))
        session.status = "running"
        response = self._gdb_command(session, "-exec-continue", min(timeout, CONTINUE_COMMAND_TIMEOUT_CAP_S))
        # A post-execution audit break (executed=True) means the target is now
        # running: fall through to the wait/interrupt containment below so it is
        # not abandoned free-running. The broken audit is still reported by
        # `_report`, and the lease quarantines on audit_ok=False.
        audit_refused_running = bool(getattr(response, "audit_failure", False) and getattr(response, "executed", False))
        if response.result_class not in {"running", "done"} and not audit_refused_running:
            session.status = "error"
            return self._report(self._gdb_failure(tool, session, response.error_message, response.timed_out, response=response))
        session.stop_reason = None
        self._write_session_log(session)
        assert session.gdb is not None
        stop = session.gdb.wait_for_stop(timeout)
        if stop.timed_out:
            interrupt = self._gdb_command(session, "-exec-interrupt --all", min(CONTINUE_COMMAND_TIMEOUT_CAP_S, self.config.debugger.timeout_s), containment=True)
            confirmed = session.gdb.wait_for_stop(min(CONTINUE_COMMAND_TIMEOUT_CAP_S, self.config.debugger.timeout_s)) if interrupt.ok else GdbMiStopResult(line="", reason="timeout", timed_out=True)
            halt_confirmed = not confirmed.timed_out and confirmed.reason != "debugger_error"
            if halt_confirmed:
                session.stop_reason = self._stop_reason_from_gdb(session, confirmed)
                session.status = "halted"
            else:
                session.status = "running"
                session.stop_reason = {"stop_reason": "timeout", "backend_stop_reason": "timeout", "halt_confirmed": False}
            self._write_session_log(session)
            result: JsonObject = {"ok": False, "tool": tool, "backend": self.backend_name, "error_type": "timeout", "summary": "Target did not stop before the timeout.", "stop_reason": "timeout", "stop": session.stop_reason, "session": self._session_status(session), "log_path": display_path(self.config, session.log_path), "halt_requested": True, "halt_command_acknowledged": interrupt.ok, "halt_confirmed": halt_confirmed, "target_state": "halted" if halt_confirmed else "unknown", "side_effect_committed": halt_confirmed, "side_effect_status": "committed" if halt_confirmed else "unknown"}
            result.update(target_stop_fields(session.stop_reason))
            return self._report(result)
        session.stop_reason = self._stop_reason_from_gdb(session, stop)
        stop_reason = str(session.stop_reason.get("stop_reason"))
        session.status = "error" if stop_reason == "debugger_error" else "halted"
        if stop_reason == "debugger_error":
            result: JsonObject = {
                "ok": False,
                "tool": tool,
                "backend": self.backend_name,
                "error_type": "debugger_error",
                "summary": "GDB failed while the target was running; the target state is unconfirmed.",
                "stop_reason": stop_reason,
                "stop": session.stop_reason,
                "session": self._session_status(session),
                "log_path": display_path(self.config, session.log_path),
                "target_state": "unknown",
                "side_effect_status": "unknown",
            }
            result.update(target_stop_fields(session.stop_reason))
            self._write_session_log(session)
            return self._report(result)
        result = self._stopped_result(tool, session, "Target stopped")
        self._write_session_log(session)
        return self._report(result)

    def halt(self, timeout_s: float | None = None) -> JsonObject:
        tool = "debug_halt"
        session_result = self._require_session(tool)
        if not session_result["ok"]:
            return self._report(session_result)
        session = session_result["session"]
        if self._refresh_session_stop(session) is not None:
            return self._report(self._stopped_result(tool, session, "Target was already stopped"))
        # Nothing new arrived, so the decision is the session's own record. A
        # stop the session already consumed (the breakpoint a debug_continue
        # waited for, a fault, a confirmed halt) is the stop the target is in,
        # and it is answered as it stands. A session that has recorded no stop
        # but says halted is one that has not run since it started: every mode
        # ends debug_start_session with the target halted. Neither gets an
        # interrupt: on a target that never resumed the interrupt is
        # acknowledged and no stop ever follows, and the wait for one timed out
        # and quarantined a board that was sitting where it was told to (#492).
        if session.status == "halted":
            if session.stop_reason is not None:
                return self._report(self._stopped_result(tool, session, "Target was already stopped"))
            session.stop_reason = {"stop_reason": "halted", "backend_stop_reason": "session_start"}
            self._write_session_log(session)
            result = self._stopped_result(tool, session, "Target was already stopped")
            result["summary"] += " The session started with the target halted and nothing has resumed it since."
            return self._report(result)
        timeout = min(self.config.debugger.timeout_s, GDB_COMMAND_TIMEOUT_CAP_S)
        if timeout_s is not None:
            timeout = min(timeout, max(0.1, timeout_s))
        response = self._gdb_command(session, "-exec-interrupt --all", timeout, containment=True)
        if not response.ok:
            failure = self._gdb_failure(tool, session, response.error_message, response.timed_out, response=response)
            if self._acknowledged_gdb_refusal(response):
                failure.update({"halt_requested": True, "halt_command_acknowledged": False, "halt_confirmed": False, "target_state": "unknown"})
            return self._report(failure)
        assert session.gdb is not None
        stop = session.gdb.wait_for_stop(timeout)
        session.stop_reason = self._stop_reason_from_gdb(session, stop)
        if stop.timed_out or stop.reason == "debugger_error":
            session.status = "running" if stop.timed_out else "error"
            self._write_session_log(session)
            result: JsonObject = {"ok": False, "tool": tool, "backend": self.backend_name, "error_type": "timeout" if stop.timed_out else "debugger_error", "summary": "Target halt was requested but not confirmed.", "stop_reason": session.stop_reason.get("stop_reason"), "stop": session.stop_reason, "session": self._session_status(session), "log_path": display_path(self.config, session.log_path), "halt_requested": True, "halt_command_acknowledged": True, "halt_confirmed": False, "target_state": "unknown", "side_effect_status": "unknown"}
            result.update(target_stop_fields(session.stop_reason))
            return self._report(result)
        session.status = "halted"
        self._write_session_log(session)
        return self._report(self._stopped_result(tool, session, "Target halted"))

    def get_stop_reason(self) -> JsonObject:
        tool = "debug_get_stop_reason"
        session_result = self._require_session(tool)
        if not session_result["ok"]:
            return self._report(session_result)
        session = session_result["session"]
        self._refresh_session_stop(session)
        if session.stop_reason is None:
            return self._status_report({"ok": False, "tool": tool, "backend": self.backend_name, "error_type": "stop_reason_not_available", "summary": "No stop reason has been recorded yet. Run debug_continue or debug_halt first."})
        result = {"ok": True, "tool": tool, "backend": self.backend_name, "stop_reason": session.stop_reason.get("stop_reason"), "stop": session.stop_reason, "session": self._session_status(session)}
        result.update(target_stop_fields(session.stop_reason))
        return self._status_report(result)

    def symbol_info(self, symbol: str) -> JsonObject:
        tool = "debug_symbol_info"
        session_result = self._require_session(tool)
        if not session_result["ok"]:
            return self._report(session_result)
        session = session_result["session"]
        resolved = self._resolve_symbol(tool, session, symbol)
        if not resolved["ok"]:
            return self._report(resolved)
        return self._report({**resolved, "tool": tool, "backend": self.backend_name, "session": self._session_status(session), "log_path": display_path(self.config, session.log_path), "summary": "Symbol resolved."})

    def symbol_value(self, symbol: str) -> JsonObject:
        """One allowed symbol's bytes, returned to the caller.

        The gap the other two symbol tools leave between them: `symbol_info`
        answers where a symbol is and how large it is, `dump_symbol_ihex`
        answers with a file on disk, and the bytes this backend already reads on
        the way to writing that file never reach anybody who wanted to compare
        them against an expected value (#174).

        The same read as the dump, ending differently. Same allowlist, same
        `debug.max_dump_size_bytes` cap on the resolved size, same
        `_read_memory_bytes` path; what changes is that nothing is written
        anywhere and the bytes come back as `hex` plus, at an integer width, the
        two readings of them, in the order the session's own image declares.
        """
        tool = "debug_symbol_value"
        session_result = self._require_session(tool)
        if not session_result["ok"]:
            return self._report(session_result)
        session = session_result["session"]
        resolved = self._resolve_symbol(tool, session, symbol)
        if not resolved["ok"]:
            return self._report(resolved)
        size_bytes = int(resolved["size_bytes"])
        if size_bytes > self.config.debug.max_dump_size_bytes:
            return self._report({"ok": False, "tool": tool, "backend": self.backend_name, "error_type": "permission_denied", "summary": "Symbol read exceeds debug.max_dump_size_bytes.", "symbol": symbol, "size_bytes": size_bytes, "max_dump_size_bytes": self.config.debug.max_dump_size_bytes})
        memory = self._read_memory_bytes(tool, session, int(resolved["address_value"]), size_bytes)
        if not memory["ok"]:
            return self._report(memory)
        self._write_session_log(session)
        return self._report({
            "ok": True,
            "tool": tool,
            "backend": self.backend_name,
            "symbol": symbol,
            "address": resolved["address"],
            "size_bytes": size_bytes,
            "resolved_from": resolved["resolved_from"],
            # The session's own artifact, which is the image GDB loaded and the
            # target is running, so its EI_DATA is the target's byte order.
            **decode_symbol_value(memory["data"], image_byte_order(str(session.artifact["resolved_path"]))),
            "session": self._session_status(session),
            "log_path": display_path(self.config, session.log_path),
            "summary": "Symbol value read from target memory.",
        })

    def dump_symbol_ihex(self, symbol: str, output: JsonObject) -> JsonObject:
        tool = "debug_dump_symbol_ihex"
        session_result = self._require_session(tool)
        if not session_result["ok"]:
            return self._report(session_result)
        session = session_result["session"]
        resolved = self._resolve_symbol(tool, session, symbol)
        if not resolved["ok"]:
            return self._report(resolved)
        size_bytes = int(resolved["size_bytes"])
        if size_bytes > self.config.debug.max_dump_size_bytes:
            return self._report({"ok": False, "tool": tool, "backend": self.backend_name, "error_type": "permission_denied", "summary": "Symbol dump exceeds debug.max_dump_size_bytes.", "symbol": symbol, "size_bytes": size_bytes, "max_dump_size_bytes": self.config.debug.max_dump_size_bytes})
        memory = self._read_memory_bytes(tool, session, int(resolved["address_value"]), size_bytes)
        if not memory["ok"]:
            return self._report(memory)
        try:
            safe_configured_directory(self.config, str(Path(str(output["resolved_path"])).parent), f"{tool}.output_path")
            write_intel_hex_file(Path(str(output["resolved_path"])), int(resolved["address_value"]), memory["data"], workspace=self.config.work_dir)
        except (ConfigError, OSError) as error:
            return self._report({"ok": False, "tool": tool, "backend": self.backend_name, "error_type": "output_write_failed", "summary": "Intel HEX output file could not be written.", "backend_error": str(error)})
        self._write_session_log(session)
        return self._report({"ok": True, "tool": tool, "backend": self.backend_name, "symbol": symbol, "address": resolved["address"], "size_bytes": size_bytes, "resolved_from": resolved["resolved_from"], "output": output, "session": self._session_status(session), "log_path": display_path(self.config, session.log_path), "summary": "Symbol memory written to an Intel HEX file."})

    def close(self) -> None:
        session = self.session
        if session is not None and session.status != "stopped":
            # See stop_session for why a session already entered as
            # cleanup_required skips straight to tidying up only when that
            # status came from a plain process-cleanup failure, and why a
            # target-state incident (hardware_state_unconfirmed) instead
            # keeps demanding proof this call cannot manufacture.
            already_unsettled = session.status == "cleanup_required"
            retry_without_new_evidence = already_unsettled and session.hardware_state_unconfirmed
            if retry_without_new_evidence:
                proofs = session.teardown_proofs
            elif already_unsettled:
                proofs = (True, True, True)
            else:
                halted = self._confirm_halted_before_end(session, CLOSE_SESSION_TIMEOUT_S)
                removed = self._remove_breakpoints_before_end(session, CLOSE_SESSION_TIMEOUT_S)
                pinned = self._pin_no_resume_on_detach(session, CLOSE_SESSION_TIMEOUT_S)
                proofs = (halted, removed, pinned)
            unconfirmed = _unconfirmed_teardown_proofs(proofs)
            cleanup_error = self._cleanup_session(session, CLOSE_SESSION_TIMEOUT_S)
            if cleanup_error is not None:
                session.status = "cleanup_required"
                if unconfirmed:
                    session.hardware_state_unconfirmed = True
                    session.teardown_proofs = proofs
                raise RuntimeError(f"Debug session cleanup failed: {cleanup_error}")
            if unconfirmed:
                session.status = "cleanup_required"
                session.hardware_state_unconfirmed = True
                session.teardown_proofs = proofs
                reason = _joined_clauses([proof.close_reason for proof in unconfirmed], "or")
                raise RuntimeError(f"Debug session closed without reconfirming {reason}.")
            session.status = "stopped"
            session.hardware_state_unconfirmed = False
        self.session = None

    def discard_after_recovery(self) -> None:
        """Retire whatever session is on file without asking it for teardown
        proof it cannot give.

        `stop_session` and `close()` both refuse to clear a session left
        `cleanup_required` with `hardware_state_unconfirmed` set, on purpose:
        nothing about calling either again can manufacture evidence about a
        connection that is already gone. But an independent recovery --
        `reset_target` verified into halt, or a machine/operator recovery that
        reaped this owner's leftover processes and re-read the probe -- speaks
        for the same hardware more directly than that stale session ever could,
        and it is only ever called once that evidence has already cleared the
        coordination-level incident this session's own failure raised. Holding
        onto the session past that point serves nothing: it only makes the next
        `debug_start_session` refuse with `session_already_active` over a
        session the coordinator itself now considers settled, and makes a
        later `close()` raise trying to reconfirm what recovery already did."""
        self.session = None

    def _start_permission(self, tool: str, mode: str) -> JsonObject:
        permissions = self.config.debugger.permissions
        if not self.config.probe_allowed():
            return self._permission_denied(tool, "Debug sessions require allow_probe in the authoritative config.", self._permission_key("allow_probe"))
        if mode != "attach" and not permissions.allow_reset:
            return self._permission_denied(tool, f"Debug session mode '{mode}' requires allow_reset in the authoritative config.", self._permission_key("allow_reset"))
        if permissions.allow_raw_debugger_commands:
            return self._exclusive_permission_denied(tool, "A debug session", "allow_raw_debugger_commands")
        if mode == "load":
            if not permissions.allow_flash:
                return self._permission_denied(tool, "Debug session mode 'load' requires allow_flash in the authoritative config.", self._permission_key("allow_flash"))
            if permissions.allow_mass_erase:
                return self._exclusive_permission_denied(tool, "Debug session mode 'load'", "allow_mass_erase")
        return {"ok": True}

    def _permission_denied(self, tool: str, summary: str, permission: str | None = None, *, remediation_scope: str | None = None) -> JsonObject:
        """A refusal one permission caused, carrying which one and what to do.

        `permission` is the dotted key the file uses and `agentic-hil grant`
        takes, built off the bound entry's own name; it is named in the summary
        as well as carried as a field, because an agent asked to report the
        permission it was denied reads the summary out (#443).

        `remediation_scope` still picks a more specific catalogue entry where
        one exists; the unscoped entry answers for the rest, which before this
        was no answer at all."""
        result = {"ok": False, "tool": tool, "backend": self.backend_name, "error_type": "permission_denied", "summary": summary}
        if permission:
            result["summary"] = permission_denied_summary(summary, permission)
            result.update(permission_denied_fields(permission))
        result.update(remediation_fields("permission_denied", remediation_scope, permission=permission))
        return result

    def _permission_key(self, key: str) -> str:
        return permission_key("debuggers", self.config.debugger_id, key)

    def _exclusive_permission_denied(self, tool: str, action: str, blocking: str) -> JsonObject:
        """The other direction: a permission that is granted and blocks this.

        Its own helper because the advice is the opposite one, and the two cases
        share an `error_type`, so the scoped entry has to travel on the result
        rather than be looked up off that error type later."""
        return {
            "ok": False,
            "tool": tool,
            "backend": self.backend_name,
            "error_type": "permission_denied",
            "summary": exclusive_permission_summary(action, blocking, self.config.debugger_id),
            **exclusive_permission_fields(blocking, self.config.debugger_id),
        }

    def _resolve_gdb(self) -> JsonObject:
        return resolve_gdb_executable(self.config, self.backend_name)

    def _initialize_gdb(self, session: GdbDebugSession, timeout: float) -> JsonObject:
        # Asynchronous MI is asked for before the target is connected, and it
        # is not optional. In synchronous mode GDB does not read the next MI
        # command while -exec-continue is in flight, so the interrupt the
        # timeout path sends to contain a running target is not processed
        # until the target stops on its own, which a firmware whose main loop
        # never returns never does: every timeout became a free-running board
        # and a quarantine (#495). A GDB that refuses the setting is refused
        # here, before anything on the target was touched, rather than found
        # out at the first timeout.
        commands = ["-gdb-set pagination off", "-gdb-set confirm off", MI_ASYNC_COMMAND, f"-file-exec-and-symbols {mi_string(str(session.artifact['resolved_path']))}"]
        for command in commands:
            response = self._gdb_command(session, command, min(timeout, GDB_COMMAND_TIMEOUT_CAP_S))
            if not response.ok:
                # The start gives up on its server here, which its cleanup then
                # ends: read once whether it still runs, so an exit of its own
                # that nobody read stays apart from our end of it.
                running = self._note_server_running_at_failure(session)
                server_exit = self._unread_server_exit(session, running)
                if command == MI_ASYNC_COMMAND and not response.timed_out and not getattr(response, "audit_failure", False):
                    refusal = {
                        **self._gdb_failure("debug_start_session", session, response.error_message, False, response=response),
                        "error_type": "gdb_async_unsupported",
                        "summary": f"GDB refused `{MI_ASYNC_COMMAND}`, and a debug session needs asynchronous MI to interrupt a running target; this GDB cannot run one.",
                        "backend_error": response.error_message,
                        "load_phase": session.load_phase,
                        "firmware_load_status": session.firmware_load_status,
                        "target_contacted": False,
                        "side_effect_committed": False,
                        "side_effect_status": "not_started",
                        "retry_safe": True,
                        # Which way this start reached the probe, on this answer
                        # as on every other one given after the companion was
                        # chosen: a refusal that names no session block is read
                        # for it here, whether or not ending the server also put
                        # the probe in doubt.
                        **self._probe_server_fields(session),
                    }
                    if not self._pre_gdb_contact_is_accounted_for(session, server_exit):
                        # GDB refused before it was pointed at the target, but
                        # this start still has a running server of its own to
                        # end, and on this backend that end can leave the
                        # in-circuit debugger or programmer refusing its next
                        # opener; or the server exited on its own and nothing
                        # read where. A refusal would be claiming that away.
                        refusal.pop("target_contacted", None)
                        refusal.pop("side_effect_committed", None)
                        refusal.update(self._unknown_after_server_end_fields(session))
                    return refusal
                return {**self._gdb_failure("debug_start_session", session, response.error_message or f"GDB startup command failed: {command}", response.timed_out, response=response), **self._startup_effect_fields(session, response.timed_out, server_exit=server_exit)}
        session.load_phase = "target_connect_started"
        target = self._gdb_command(session, f"-target-select extended-remote localhost:{session.gdb_port}", min(timeout, GDB_COMMAND_TIMEOUT_CAP_S))
        if not target.ok:
            return {**self._gdb_failure("debug_start_session", session, target.error_message, target.timed_out, response=target), **self._startup_effect_fields(session, target.timed_out)}
        session.load_phase = "target_connected"
        if session.mode != "attach":
            if not self._server_steps.server_resets_at_start:
                self._drain_connect_stop(session)
            session.load_phase = "pre_load_reset_started"
            reset = self._reset_into_halt(session, timeout)
            if reset is not None:
                return reset
            session.load_phase = "pre_load_reset_confirmed"
        if session.mode == "load":
            session.load_phase = "download_started"
            session.firmware_load_status = "partial_or_unknown"
            download = self._gdb_command(session, "-target-download", min(timeout, GDB_COMMAND_TIMEOUT_CAP_S))
            if not download.ok:
                return {**self._gdb_failure("debug_start_session", session, download.error_message, download.timed_out, response=download), **self._startup_effect_fields(session, download.timed_out)}
            session.load_phase = "download_confirmed"
            session.firmware_load_status = "committed"
            session.load_phase = "post_load_reset_started"
            reset = self._reset_into_halt(session, timeout)
            if reset is not None:
                return reset
            session.load_phase = "post_load_reset_confirmed"
        return {"ok": True, "load_phase": session.load_phase, "firmware_load_status": session.firmware_load_status}

    def _reset_into_halt(self, session: GdbDebugSession, timeout: float) -> JsonObject | None:
        """Reset the core into halt the way this server does it, and None once that is confirmed.

        The failure otherwise. A server that names its confirmation is believed
        only on it: its `^done` says the command ran, not that the core halted,
        so a reset without the words is a target in an unknown state, and the
        lines the server did print are the result's evidence."""
        steps = self._server_steps
        reset = self._gdb_command(session, steps.reset_halt_command, min(timeout, GDB_COMMAND_TIMEOUT_CAP_S))
        if not reset.ok:
            return {**self._gdb_failure("debug_start_session", session, reset.error_message, reset.timed_out, response=reset), **self._startup_effect_fields(session, reset.timed_out)}
        if steps.reset_halt_confirmation is None:
            return None
        printed = console_output(list(getattr(reset, "records", [])))
        if any(steps.reset_halt_confirmation in line for line in printed):
            return None
        quoted = ", ".join(f'"{line}"' for line in printed) if printed else "nothing"
        return {
            **self._gdb_failure("debug_start_session", session, None, False, response=reset),
            "error_type": "debugger_error",
            "backend_error_type": "reset_halt_not_confirmed",
            "summary": f'The reset into halt was not confirmed: the debug server printed {quoted}, and not "{steps.reset_halt_confirmation}".',
            "backend_error": "; ".join(printed),
            **self._startup_effect_fields(session, False),
        }

    def _drain_connect_stop(self, session: GdbDebugSession) -> None:
        """Keep the stop GDB reported for its connect out of a session that resets next.

        A server that halts the core when GDB connects has GDB report that stop,
        where the core happened to be. The reset that follows moves the core
        without a stop record of its own, so the connect's stop, taken later as
        the session's, would name a place the core no longer is. It is kept in
        the session's stop records, where the log shows it, and nowhere else."""
        assert session.gdb is not None
        stop = session.gdb.poll_stop()
        if stop is not None and stop.line.startswith(STOP_RECORD_PREFIX):
            session.gdb_stop_records.append(stop.line)

    def _dropped_connect(self, mode: str, result: JsonObject) -> JsonObject | None:
        """What a start attempt left to name, when it lost its connect to the debug server and may connect again (#575).

        Only an attach connects again, as nothing it did yet is left for the
        next start to undo. Only a connect GDB saw dropped, never one it waited
        out: a connect that never answered is not known to be over. And only
        once the attempt's processes are confirmed gone, so the next start is
        the only one talking to the target.
        """
        if (
            mode != "attach"
            or result.get("ok") is not False
            or result.get("load_phase") != "target_connect_started"
            or result.get("error_type") != "debugger_error"
            or result.get("cleanup_confirmed") is not True
            or "cleanup_error" in result
            or self._audit_broken is not None
            or not str(result.get("summary", "")).startswith(DROPPED_CONNECT_PREFIX)
        ):
            return None
        return {"backend_error": result["summary"], "log_path": result["log_path"]}

    def _startup_effect_fields(self, session: GdbDebugSession, timed_out: bool = False, *, server_exit: JsonObject | None = None) -> JsonObject:
        """What a failed start says it left behind.

        A start that never got through to the target can refuse instead of
        quarantining a board, but only on evidence: the phase says what GDB had
        reached, the backend says what ending this start's own server can leave
        on the in-circuit debugger or programmer
        (`_server_end_leaves_probe_unconfirmed`), and `server_exit`, the
        classified failure of a server that ended by itself, carries the
        backend's reading of the words it ended on
        (`_pre_gdb_contact_is_accounted_for`), or what is left of one where
        nobody read them (`_unread_server_exit`). Where any of them is unaccounted
        for, the start reports unknown state, refuses a retry of its own accord
        and keeps the session for cleanup."""
        # Every answer a start gives once its companion was chosen names it,
        # because what a failed start left behind is partly that choice: the risk
        # a direct-mode end carries is in that record, and a startup failure
        # carries no session block to read it off.
        fields: JsonObject = {"load_phase": session.load_phase, "firmware_load_status": session.firmware_load_status, **self._probe_server_fields(session)}
        # Before GDB connects, an attach has done nothing to the target, and
        # neither has a reset mode on a server whose reset is GDB's command.
        resets_before_connect = session.mode != "attach" and self._server_steps.server_resets_at_start
        if not resets_before_connect and session.load_phase in _BEFORE_GDB_CONNECT_PHASES and self._pre_gdb_contact_is_accounted_for(session, server_exit):
            return {**fields, "side_effect_committed": False, "side_effect_status": "not_started", "retry_safe": True}
        if session.load_phase in {"download_started", "download_confirmed", "post_load_reset_started", "post_load_reset_confirmed"}:
            status = "unknown" if timed_out else "partial"
            return {**fields, "side_effect_committed": True, "side_effect_status": status, "retry_safe": False, "target_state": "unknown", "hardware_state": "unknown", "cleanup_required": True, "command_timed_out": timed_out}
        return {**fields, **self._unknown_after_server_end_fields(session), "command_timed_out": timed_out}

    def _probe_server_fields(self, session: GdbDebugSession) -> JsonObject:
        """The companion record a start's own answer carries, where one was chosen."""
        return {} if session.companion is None else {"probe_server": dict(session.companion.record)}

    def _unknown_after_server_end_fields(self, session: GdbDebugSession) -> JsonObject:
        """What a failed start says about state it cannot account for: nothing is settled and nothing may be retried on its word."""
        return {**CONTACT_UNPROVEN, **self._probe_server_fields(session)}

    def _pre_gdb_contact_is_accounted_for(self, session: GdbDebugSession, server_exit: JsonObject | None) -> bool:
        """Whether a start that failed before GDB connected can say the hardware is as it was.

        Two things can leave it unable to. Ending this start's own GDB server,
        where the backend says that end leaves the in-circuit debugger or
        programmer unaccounted for (`_server_end_leaves_probe_unconfirmed`). And
        the exit of a server that ended by itself: a GDB server opens the probe,
        and on the STM32CubeProgrammer backend goes at the target, before it
        listens for GDB, so what it reached is in the words it ended on and
        nowhere else. The backend's reading of those words is the answer, and
        where that reading could place the exit before any contact it says so
        (NOT_CONTACTED); where it could not it says that instead
        (CONTACT_UNPROVEN), and this start may not improve on it merely because
        the reset of a reset mode is a GDB command it never got to send.

        A reading that proved no contact, a reading that answers something else
        than contact, and a start with no server exit to read, each leave the
        phase to answer as it did before typed sessions ran on a second
        server."""
        if self._server_end_leaves_probe_unconfirmed(session):
            return False
        return (server_exit or {}).get("side_effect_status") != CONTACT_UNPROVEN["side_effect_status"]

    def _note_server_running_at_failure(self, session: GdbDebugSession) -> bool:
        """Read whether this start's own GDB server is still running, at the moment the start is given up, and keep the reading.

        The cleanup that follows ends such a server, and once it has, an exit of
        the server's own and an end of ours look alike: a server that exits in
        the window between this reading and that end would otherwise leave the
        cleanup finding an exited process and nothing saying who ended it. What
        our end can leave on the in-circuit debugger or programmer is the
        backend's to say (`_server_end_leaves_probe_unconfirmed`), and that
        answer may not be lost to the moment the exit happened to fall in.

        Returns the reading, which a timeout is also told from a self-exit by,
        and a self-exit nobody read is told by (`_unread_server_exit`)."""
        running = session.server.poll() is None
        if running:
            session.server_ended_while_running = True
        return running

    def _unread_server_exit(self, session: GdbDebugSession, running: bool) -> JsonObject | None:
        """The evidence about its server's exit a start has that gave up on it without reading what the server said last.

        None where the server was still running when the start gave up on it,
        since what ending it leaves is `_server_end_leaves_probe_unconfirmed`'s
        to say, and None where the backend says ending this server leaves
        nothing unaccounted for, which leaves the phase to answer as before.

        Otherwise the server held the in-circuit debugger or programmer's USB
        itself and exited on its own, and no reading of its words places that
        exit before any contact: its output was never read to the end (the
        readers did not start), or it had already said its port listens, which
        it only does once it has the probe, and the backend's reading is of a
        server that ended before that. So nothing is settled (CONTACT_UNPROVEN),
        as for a server this start ended."""
        companion = session.companion
        if running or companion is None or not companion.stop_leaves_probe_unconfirmed:
            return None
        return dict(CONTACT_UNPROVEN)

    def _server_end_leaves_probe_unconfirmed(self, session: GdbDebugSession) -> bool:
        """Whether ending this session's own GDB server leaves the in-circuit debugger or programmer unaccounted for.

        True only where the backend says so for the companion this start chose
        (`ServerCompanion.stop_leaves_probe_unconfirmed`) and this session has
        to end, or already ended, a server that was still running: on the
        STM32CubeProgrammer backend without stlink-server, the GDB server holds
        the probe's USB itself, and the kill that ends it left the probe
        refusing its next opener in 8 of 99 recorded stops. A start that ran
        into that cannot report the hardware as untouched merely because its
        reset is a GDB command it never sent.

        A server that exited on its own is a different matter: nothing killed
        it, and what it said on the way out is what the backend's reading of its
        output answers for. Only an exit this session read before it gave up on
        the server counts as one (`_note_server_running_at_failure`); an exit
        after that falls in the window the kill was already on its way in."""
        companion = session.companion
        if companion is None or not companion.stop_leaves_probe_unconfirmed:
            return False
        return session.server_ended_while_running or session.server.poll() is None

    def _require_session(self, tool: str) -> JsonObject:
        session = self.session
        if session is None or session.status in {"stopped", "error", "cleanup_required"} or session.gdb is None or not session.gdb.is_running():
            if session is not None and session.status == "cleanup_required":
                return {"ok": False, "tool": tool, "backend": self.backend_name, "error_type": "resource_quarantined", "summary": "Debug session requires cleanup before further effects.", "cleanup_required": True, "quarantined": True, "hardware_state": "unknown"}
            if session is not None and session.status == "error":
                return {"ok": False, "tool": tool, "backend": self.backend_name, "error_type": "session_not_active", "summary": "Debug session is in error and cannot accept commands; stop it with debug_stop_session before starting another session.", **remediation_fields("session_not_active")}
            return {"ok": False, "tool": tool, "backend": self.backend_name, "error_type": "session_not_active", "summary": "No debug session is active. Start one with debug_start_session first.", **remediation_fields("session_not_active")}
        return {"ok": True, "session": session}

    def _gdb_command(self, session: GdbDebugSession, command: str, timeout_s: float | None = None, *, containment: bool = False):
        # Non-containment commands are refused before reaching the target once
        # the audit latch is set; containment (halt/interrupt) stays available
        # but never lifts the latch.
        if self._audit_broken is not None and not containment:
            return _AuditRefusedResponse(self._audit_broken)
        assert session.gdb is not None
        timeout = min(self.config.debugger.timeout_s, GDB_COMMAND_TIMEOUT_CAP_S) if timeout_s is None else timeout_s
        response = session.gdb.command(command, timeout)
        self._write_session_log(session)
        if not response.ok and not self._acknowledged_gdb_refusal(response) and not getattr(response, "audit_failure", False):
            session.stop_reason = {"stop_reason": "debugger_error", "backend_stop_reason": "timeout" if response.timed_out else "error", "backend_error": response.error_message}
            return response
        if self._audit_broken is not None and not containment:
            # The command executed but its evidence write failed: surface the
            # audit break synchronously so no multi-command path continues.
            return _AuditRefusedResponse(self._audit_broken, response)
        return response

    @staticmethod
    def _acknowledged_gdb_refusal(response: object) -> bool:
        """Whether GDB explicitly rejected a command without running it."""
        if getattr(response, "audit_failure", False) or bool(getattr(response, "executed", False)):
            return False
        line = getattr(response, "line", "")
        match = RESULT_RECORD_PATTERN.match(line) if isinstance(line, str) else None
        return (
            getattr(response, "result_class", None) == "error"
            and not bool(getattr(response, "timed_out", False))
            and match is not None
            and match.group(2) == "error"
        )

    def _gdb_failure(self, tool: str, session: GdbDebugSession, message: str | None, timed_out: bool, response: object | None = None) -> JsonObject:
        if response is not None and getattr(response, "audit_failure", False):
            executed = bool(getattr(response, "executed", False))
            return {
                "ok": False,
                "tool": tool,
                "backend": self.backend_name,
                "error_type": "audit_broken",
                "backend_error_type": "audit_write_failed",
                "summary": message or "Debug audit write failed; further hardware commands are blocked.",
                "cleanup_required": True,
                "quarantined": True,
                "side_effect_committed": executed,
                "side_effect_status": "unknown" if executed else "not_started",
                "retry_safe": False,
                "session": self._session_status(session),
                "log_path": display_path(self.config, session.log_path),
            }
        error_type = "timeout" if timed_out else "debugger_error"
        backend_error_type = "gdb_timeout" if timed_out else "gdb_error"
        failure = {"ok": False, "tool": tool, "backend": self.backend_name, "error_type": error_type, "backend_error_type": backend_error_type, "summary": message or "GDB/MI command failed.", "session": self._session_status(session), "log_path": display_path(self.config, session.log_path)}
        if response is not None and self._acknowledged_gdb_refusal(response):
            failure.update({"side_effect_committed": False, "side_effect_status": "not_started"})
        return failure

    def _refresh_session_stop(self, session: GdbDebugSession, wait_timeout_s: float = 0.0) -> JsonObject | None:
        assert session.gdb is not None
        stop = session.gdb.poll_stop()
        if stop is None and wait_timeout_s > 0:
            candidate = session.gdb.wait_for_stop(wait_timeout_s)
            stop = None if candidate.timed_out else candidate
        if stop is None:
            return None
        session.stop_reason = self._stop_reason_from_gdb(session, stop)
        stop_reason = str(session.stop_reason.get("stop_reason"))
        session.status = "error" if stop_reason == "debugger_error" else "halted"
        self._write_session_log(session)
        return session.stop_reason

    def _stopped_result(self, tool: str, session: GdbDebugSession, summary_prefix: str) -> JsonObject:
        stop = session.stop_reason or {"stop_reason": "unknown", "backend_stop_reason": "unknown"}
        stop_reason = str(stop.get("stop_reason"))
        ok = stop_reason not in ABNORMAL_STOP_REASONS
        result: JsonObject = {"ok": ok, "tool": tool, "backend": self.backend_name, "stop_reason": stop_reason, "stop": stop, "session": self._session_status(session), "log_path": display_path(self.config, session.log_path), "summary": f"{summary_prefix}: {stop_reason}."}
        result.update({"side_effect_committed": True, "side_effect_status": "committed", **target_stop_fields(stop)})
        if not ok:
            result["error_type"] = stop_error_type(stop_reason)
            result["suggested_actions"] = suggested_actions_for_stop(stop_reason)
        return result

    def _stop_reason_from_gdb(self, session: GdbDebugSession, stop: GdbMiStopResult) -> JsonObject:
        if stop.line.startswith(STOP_RECORD_PREFIX):
            session.gdb_stop_records.append(stop.line)
        if stop.timed_out:
            return {"stop_reason": "timeout", "backend_stop_reason": "timeout"}
        if stop.error_message:
            return {"stop_reason": "debugger_error", "backend_stop_reason": stop.reason, "backend_error": stop.error_message}
        handler = handler_name(mi_field(stop.line, "func"))
        backend_breakpoint_id = mi_field(stop.line, "bkptno")
        matching = next((item for item in session.breakpoints if item.get("backend_id") == backend_breakpoint_id), None) if backend_breakpoint_id is not None else None
        exception_type = exception_type_from_handler(handler)
        signal_name = mi_field(stop.line, "signal-name")
        signal_meaning = mi_field(stop.line, "signal-meaning")
        if stop.reason == "breakpoint-hit":
            stop_reason = "breakpoint_hit" if matching is not None else "unexpected_breakpoint"
        elif stop.reason in {"exited-normally", "exited"}:
            stop_reason = "target_exit"
        elif exception_type is not None:
            stop_reason = "exception"
        elif handler.startswith(RESET_HANDLER):
            stop_reason = "reset"
        elif stop.reason == "signal-received":
            if signal_name == "SIGTRAP":
                stop_reason = "unexpected_breakpoint"
            elif signal_name in SIGNAL_EXCEPTION_NAMES:
                stop_reason = "exception"
                exception_type = exception_type or signal_name.lower()
            elif signal_name == "SIGINT":
                stop_reason = "halted"
            else:
                stop_reason = "signal"
        elif stop.reason == "debugger-error":
            stop_reason = "debugger_error"
        else:
            stop_reason = "unknown"
        result: JsonObject = {"stop_reason": stop_reason, "backend_stop_reason": stop.reason}
        if exception_type is not None:
            result["exception_type"] = exception_type
            result["fault_type"] = exception_type
        if signal_name is not None or signal_meaning is not None:
            signal: JsonObject = {}
            if signal_name is not None:
                signal["name"] = signal_name
            if signal_meaning is not None:
                signal["meaning"] = signal_meaning
            result["signal"] = signal
        if backend_breakpoint_id is not None:
            result["backend_breakpoint_id"] = backend_breakpoint_id
            if matching is not None:
                result["breakpoint_expected"] = True
                result["breakpoint_id"] = matching["id"]
                result["breakpoint"] = matching
            else:
                result["breakpoint_expected"] = False
        elif stop_reason == "unexpected_breakpoint":
            result["breakpoint_expected"] = False
        frame: JsonObject = {}
        for source_field, target_field in [("func", "function"), ("addr", "address"), ("file", "file")]:
            value = mi_field(stop.line, source_field)
            if value is not None:
                frame[target_field] = value
        line_number = parse_gdb_integer(mi_field(stop.line, "line"))
        if line_number is not None:
            frame["line"] = line_number
        if frame:
            result["frame"] = frame
        return result

    def _resolve_symbol(self, tool: str, session: GdbDebugSession, symbol: str) -> JsonObject:
        """Address and size for one symbol: the debug information first, the ELF's
        symbol table when the debug information has nothing to say.

        The expression evaluator is asked first because it is the route that
        understands types, scopes and C++ names. It needs a typed symbol for
        both `&symbol` and `sizeof(symbol)`, and an object the assembler defined
        with `.global` / `.type` / `.size` and no DWARF has no type for either,
        the vector table being the standard example. That symbol is not
        under-specified, it is described somewhere else: `st_value` and
        `st_size` are in the symbol table of the very ELF this session loaded,
        so that is where the answer comes from when GDB declines (#187).

        The fallback narrows nothing. The allowlist is checked before either
        route runs, `debug.max_dump_size_bytes` is applied by the callers to
        whichever size came back, and a symbol neither route can describe is
        refused exactly as it was before, now naming what the symbol table said
        as well.
        """
        validated = self._validate_symbol(tool, symbol)
        if not validated["ok"]:
            return validated
        # An acknowledged `^error` says nothing about target execution, so the
        # existing stop record remains valid and the ELF symbol table may
        # provide the fallback answer (#493). A query with no GDB result is a
        # debugger failure and must keep its debugger_error stop instead.
        address_value, failed = self._evaluate_symbol_expression(session, f"(unsigned long)&{symbol}")
        size_value = None
        if failed is None:
            size_value, failed = self._evaluate_symbol_expression(session, f"sizeof({symbol})")
        if failed is None:
            return {"ok": True, "symbol": symbol, "address": hex(int(address_value)), "address_value": int(address_value), "size_bytes": int(size_value), "resolved_from": "debug_info"}
        if not self._acknowledged_gdb_refusal(failed):
            # A query that never got an answer says nothing about the symbol. The
            # symbol table would answer a question the caller never got to ask
            # and would hide a debugger that has stopped responding or an audit
            # trail that has broken, so neither is covered by this fallback.
            return self._symbol_expression_failure(tool, symbol, failed)
        table = read_elf_symbol(str(session.artifact["resolved_path"]), symbol)
        if not table["ok"]:
            return {**self._symbol_expression_failure(tool, symbol, failed), "symbol_table_lookup": table["reason"]}
        address = int(table["address"])
        return {"ok": True, "symbol": symbol, "address": hex(address), "address_value": address, "size_bytes": int(table["size_bytes"]), "resolved_from": "elf_symbol_table"}

    def _evaluate_symbol_expression(self, session: GdbDebugSession, expression: str) -> tuple[int | None, object | None]:
        """One expression evaluation, as a value or as the response that did not
        produce one. The response travels back rather than a message, because
        whether it timed out and whether the audit latch refused it decide
        whether the symbol table may be consulted at all."""
        response = self._gdb_command(session, f"-data-evaluate-expression {mi_string(expression)}")
        value = parse_gdb_integer(mi_field(response.line, "value")) if response.ok else None
        return value, None if value is not None else response

    def _symbol_expression_failure(self, tool: str, symbol: str, response: object) -> JsonObject:
        if getattr(response, "ok", False):
            return {"ok": False, "tool": tool, "backend": self.backend_name, "error_type": "symbol_resolution_failed", "summary": "GDB returned an unparsable symbol address or size.", "symbol": symbol, "side_effect_committed": False}
        return self._symbol_failure(tool, symbol, getattr(response, "error_message", None), bool(getattr(response, "timed_out", False)))

    def _validate_symbol(self, tool: str, symbol: str) -> JsonObject:
        if not isinstance(symbol, str) or DEBUG_SYMBOL_PATTERN.match(symbol) is None:
            return {"ok": False, "tool": tool, "backend": self.backend_name, "error_type": "invalid_argument", "summary": "symbol must be a valid C/C++ identifier."}
        allowed = self.config.debug.allowed_symbols
        if not self.config.debug.allow_all_symbols and symbol not in allowed:
            return {"ok": False, "tool": tool, "backend": self.backend_name, "error_type": "permission_denied", "summary": "Symbol is not allowed by debug.allowed_symbols.", "symbol": symbol}
        return {"ok": True}

    def _symbol_failure(self, tool: str, symbol: str, message: str | None, timed_out: bool) -> JsonObject:
        if timed_out:
            return {"ok": False, "tool": tool, "backend": self.backend_name, "error_type": "timeout", "summary": "Symbol resolution timed out.", "symbol": symbol}
        lower = (message or "").lower()
        if "no symbol" in lower or "not defined" in lower:
            error_type = "symbol_not_found"
        elif "ambiguous" in lower:
            error_type = "symbol_ambiguous"
        else:
            error_type = "symbol_resolution_failed"
        return {"ok": False, "tool": tool, "backend": self.backend_name, "error_type": error_type, "summary": message or "Symbol could not be resolved.", "symbol": symbol, "side_effect_committed": False}

    def _read_memory_bytes(self, tool: str, session: GdbDebugSession, address: int, size_bytes: int) -> JsonObject:
        """The bytes, or the failure that says why they did not come back.

        Every failure here is assembled by hand rather than read out of a
        classified run, so each one asks the catalogue for its own bucket where
        it is built (#521). Nothing is on screen today, because no entry names
        this backend's read; the merge is what lets one arrive the moment it is
        written, instead of reaching every result a classifier builds and none
        of these. It is done here and not in the two callers because this is
        where the result is built, and `debug_symbol_value` and
        `debug_dump_symbol_ihex` must not differ in what a failed read tells an
        operator.

        The bucket the merge asks for is the one the result actually carries: a
        GDB that never answered is a `timeout` and reaches the timeout's entry,
        because what to do about waiting is not what to do about memory the
        target refused.
        """
        data = bytearray()
        offset = 0
        while offset < size_bytes:
            chunk_size = min(MEMORY_READ_CHUNK_BYTES, size_bytes - offset)
            response = self._gdb_command(session, f"-data-read-memory-bytes {hex(address + offset)} {chunk_size}")
            if not response.ok:
                error_type = "timeout" if response.timed_out else "memory_read_failed"
                return {"ok": False, "tool": tool, "backend": self.backend_name, "error_type": error_type, "summary": response.error_message or "Target memory could not be read.", "address": hex(address + offset), **remediation_fields(error_type, self.backend_name)}
            contents = mi_field(response.line, "contents")
            if contents is None or MEMORY_CONTENTS_PATTERN.match(contents) is None:
                return {"ok": False, "tool": tool, "backend": self.backend_name, "error_type": "memory_read_failed", "summary": "GDB returned unparsable memory contents.", "address": hex(address + offset), **remediation_fields("memory_read_failed", self.backend_name)}
            data.extend(bytes.fromhex(contents))
            offset += chunk_size
        if len(data) != size_bytes:
            return {"ok": False, "tool": tool, "backend": self.backend_name, "error_type": "memory_read_failed", "summary": "GDB returned fewer memory bytes than requested.", "bytes_requested": size_bytes, "bytes_read": len(data), **remediation_fields("memory_read_failed", self.backend_name)}
        return {"ok": True, "data": bytes(data)}

    def _confirm_halted_before_end(self, session: GdbDebugSession, timeout_s: float) -> bool:
        """Whether the target is confirmed halted, reconfirming with an explicit
        interrupt if the session's last known state does not already say so.

        Called only on the way a session ends (`stop_session`, `close`), never
        on the way through: a debug server commonly resumes an attached target
        on its own once the last GDB connection detaches or exits, so what a
        session leaves running is decided the moment before that happens, not
        after. `debug_continue`'s own timeout path already earns this proof for
        a stop it was already waiting on; this is the same proof taken for a
        stop nobody asked for, because ending the session is not exempt from
        it.

        Vacuously ``True`` for a session that never reached a target:
        `start_session` can fail before `-target-select` ever runs, and this
        same teardown path tears a failed start down too. There is no remote
        connection for a detach to resume anything on, so there is nothing to
        confirm, and a proof demanded of a session that never touched the board
        would be a proof of nothing.
        """
        if session.load_phase in {"not_started", "server_spawned", "server_ready"}:
            return True
        if session.gdb is None or not session.gdb.is_running():
            return False
        self._refresh_session_stop(session)
        if session.status == "halted":
            return True
        response = self._gdb_command(session, "-exec-interrupt --all", timeout_s, containment=True)
        if not response.ok:
            return False
        assert session.gdb is not None
        stop = session.gdb.wait_for_stop(timeout_s)
        confirmed = not stop.timed_out and stop.reason != "debugger_error"
        if confirmed:
            session.stop_reason = self._stop_reason_from_gdb(session, stop)
            session.status = "halted"
        else:
            session.status = "running"
            session.stop_reason = {"stop_reason": "timeout", "backend_stop_reason": "timeout", "halt_confirmed": False}
        return confirmed

    def _remove_breakpoints_before_end(self, session: GdbDebugSession, timeout_s: float) -> bool:
        """Take this session's breakpoints off the target while GDB can still reach it, and report whether that was confirmed.

        GDB removes its own breakpoints from the target when it detaches, which
        is the proof on a server that is still there to carry the removal:
        OpenOCD's teardown sends no delete of its own and still sends none. A
        server that has to be ended before GDB detaches
        (`_end_server_before_detach`) leaves that detach nothing to remove them
        through, and what stays behind is a hardware comparator the next opener
        of the probe meets: the committed pyOCD recording shows a core stopping
        again on a breakpoint GDB had deleted, because the comparator goes only
        on a later resume. So on those servers the breakpoints are deleted and
        reconciled against the backend's own list here, before the server is
        ended, and a removal the backend does not confirm is reported as
        unconfirmed rather than tidied away as a clean stop.

        Nothing is sent for a session with no breakpoints of its own, so the
        ends recorded for a session that set none are byte for byte what they
        were. The deletes go as containment, the way the halt reconfirmation
        does: a teardown that may not reach the target is how breakpoints are
        left armed on it, and a broken audit latch is still reported by
        `_report` either way.

        Never allowed to overturn a halt already confirmed, for the reason
        `_pin_no_resume_on_detach` gives: a failed command marks a fresh
        ``debugger_error`` stop, and that is not evidence about where the core
        is, so the state this was called with is restored.
        """
        if self._server_steps.detach_guard_command is not None or not session.breakpoints:
            return True
        if session.gdb is None or not session.gdb.is_running():
            return False
        prior_stop_reason = session.stop_reason
        prior_status = session.status
        removal = self._remove_backend_breakpoints(session, timeout_s, containment=True)
        confirmed = removal["stage"] == "removed"
        session.breakpoint_removal = {"kind": "breakpoints_removed_before_server_end", "confirmed": confirmed, "stage": str(removal["stage"])}
        if confirmed:
            session.breakpoint_removal["cleared"] = int(removal["cleared"])
            session.breakpoints.clear()
        elif removal["stage"] == "confirm":
            session.breakpoint_removal["remaining_backend_breakpoints"] = removal["remaining"]
        if session.stop_reason is not prior_stop_reason and str((session.stop_reason or {}).get("stop_reason")) == "debugger_error":
            session.stop_reason = prior_stop_reason
            session.status = prior_status
        self._write_session_log(session)
        return confirmed

    def _pin_no_resume_on_detach(self, session: GdbDebugSession, timeout_s: float) -> bool:
        """Keep the debug server from resuming the target once this GDB
        connection goes away, and report whether that was confirmed.

        A server with a command for it (`GdbServerSteps.detach_guard_command`)
        is sent the command, and the rest of this describes that guard on
        OpenOCD. A server without one is ended before GDB detaches instead
        (`_end_server_before_detach`).

        OpenOCD's ``gdb-detach`` and ``gdb-end`` target events resume the core
        by default the moment the last GDB connection ends, which is exactly
        backwards for a session this project just finished proving halted with
        `_confirm_halted_before_end`. That proof covers the instant before the
        connection ends; this is what keeps the disconnect itself from moving
        the target a moment later, by overriding both events to do nothing
        before anything that could trigger either one runs.

        Fixed and sent every time a session ends, so a later change to this
        sequence has to edit this function to drop the override rather than
        having it fall out of a reordering somewhere else. Never allowed to
        overturn a halt already confirmed: `_gdb_command` marks a failed
        command as a fresh ``debugger_error`` stop, and a defensive command
        nobody asked for is not license to make a confirmed halt read as
        lost, so a failure here restores the state this method was called
        with instead of leaving that behind.

        This is no longer best effort from the caller's point of view: a
        session teardown that cannot verify this override is installed must
        not report the target's post-detach state as safe, because OpenOCD's
        default is to resume it. The caller decides what that means for the
        overall result; this method only reports whether the override itself
        was confirmed.
        """
        if session.load_phase in _BEFORE_GDB_CONNECT_PHASES:
            return True
        if session.gdb is None or not session.gdb.is_running():
            return False
        guard = self._server_steps.detach_guard_command
        if guard is None:
            return self._end_server_before_detach(session, timeout_s)
        prior_stop_reason = session.stop_reason
        prior_status = session.status
        response = self._gdb_command(session, guard, timeout_s, containment=True)
        if not response.ok:
            session.stop_reason = prior_stop_reason
            session.status = prior_status
            return False
        return True

    def _end_server_before_detach(self, session: GdbDebugSession, timeout_s: float) -> bool:
        """The guard on a server with no command that keeps the core halted.

        pyOCD resumes the core when its GDB client leaves (the recorded GDB that
        exited left it running), and has no command that stops it doing so. A
        server that is gone cannot resume anything, and the recordings show the
        core kept halted where it was when pyOCD's server was ended under it. So
        the server is ended while GDB is still connected, and the guard is
        confirmed by the server having exited: asking it to is not the proof,
        its exit is. What happened is logged with the session either way.

        Halted is what the core stays until another pyOCD opens the probe; what
        that one does to it at connect is pyOCD's, and recorded beside
        `PYOCD_GDB_SERVER_STEPS`.

        ST-LINK_gdbserver resumes the core on SIGTERM as well as when its client
        leaves, so it is killed rather than asked to stop
        (`GdbServerSteps.graceful_server_shutdown`), and the guard says so."""
        terminate_error: str | None = None
        try:
            self._end_server_process(session, timeout_s)
        except Exception as error:
            terminate_error = f"{type(error).__name__}: {error}"
        returncode = session.server.poll()
        kind = "server_terminated_before_gdb_detach" if self._server_steps.graceful_server_shutdown else "server_killed_before_gdb_detach"
        session.detach_guard = {"kind": kind, "server_exited": returncode is not None, "server_returncode": returncode}
        if terminate_error is not None:
            session.detach_guard["terminate_error"] = terminate_error
        self._write_session_log(session)
        return returncode is not None

    def _end_server_process(self, session: GdbDebugSession, timeout_s: float) -> None:
        """End the debug server's process tree, killing it outright when its
        backend's own shutdown would resume the core."""
        if session.server.poll() is None:
            # Recorded before the end rather than read off the process
            # afterwards, where an exit of its own and an end of ours look
            # alike. What this end can leave on the probe is the backend's to
            # say: see `_server_end_leaves_probe_unconfirmed`.
            session.server_ended_while_running = True
        if self._server_steps.graceful_server_shutdown:
            terminate_process_tree(session.server, timeout_s)
        else:
            terminate_process_tree(session.server, timeout_s, graceful=False)
        # The server the GDB server reached the probe through goes only once the
        # GDB server is gone, so it never cuts that one off from the probe.
        if session.companion is not None and session.server.poll() is not None:
            self._end_companion(session.companion, timeout_s)

    def _end_companion(self, companion: ServerCompanion | None, timeout_s: float) -> None:
        """End the probe server a session started, once; one it found running is left to its owner."""
        if companion is None or companion.ended:
            return
        if companion.end is not None:
            companion.end(timeout_s)
            companion.ended = True
            return
        if companion.process is None:
            return
        terminate_process_tree(companion.process, timeout_s)
        companion.ended = True
        companion.record["ended"] = True
        companion.record["returncode"] = companion.process.returncode

    def _end_companion_after_failed_start(self, companion: ServerCompanion | None, error: BaseException, *, raise_cleanup_error: bool = False) -> None:
        """End the probe server of a start that failed before its GDB server ran.

        A cleanup error while `error` is on its way out is added to that one's
        arguments rather than masking it, unless the caller reports it itself."""
        try:
            self._end_companion(companion, STOP_SESSION_TIMEOUT_CAP_S)
        except BaseException as cleanup_error:
            if raise_cleanup_error:
                raise
            error.args = (*error.args, f"probe_server cleanup: {type(cleanup_error).__name__}: {cleanup_error}")

    def _cleanup_session(self, session: GdbDebugSession, timeout_s: float) -> str | None:
        errors: list[tuple[str, BaseException]] = []
        interrupts: list[BaseException] = []

        def close_gdb() -> None:
            if session.gdb is None:
                return
            try:
                session.gdb.close(timeout_s)
            except BaseException as error:
                errors.append(("gdb", error))
                if isinstance(error, (KeyboardInterrupt, SystemExit)):
                    interrupts.append(error)

        def end_server() -> None:
            try:
                self._end_server_process(session, timeout_s)
                if session.server.poll() is None:
                    raise RuntimeError("Debug server remained active after kill.")
                readers = getattr(session, "server_readers", [])
                for reader in readers:
                    if reader.ident is not None:
                        reader.join(timeout=timeout_s)
                if any(reader.is_alive() for reader in readers):
                    raise RuntimeError("Debug server output readers remained active after process cleanup.")
            except BaseException as error:
                errors.append(("debug_server", error))
                if isinstance(error, (KeyboardInterrupt, SystemExit)):
                    interrupts.append(error)

        # A server with no command that keeps the core halted is ended before
        # GDB, on every way a session ends, so it never sees its client leave
        # and resume the core (see `_end_server_before_detach`).
        if self._server_steps.detach_guard_command is None:
            end_server()
            close_gdb()
        else:
            close_gdb()
            end_server()
        interrupt = interrupts[0] if interrupts else None
        self._write_session_log(session)
        if self._audit_broken is not None:
            errors.append(("audit", self._audit_broken))
        if interrupt is not None:
            interrupt.args = (*interrupt.args, "Cleanup errors: " + "; ".join(f"{name}: {type(error).__name__}: {error}" for name, error in errors))
            raise interrupt
        if errors:
            return "; ".join(f"{name}: {type(error).__name__}: {error}" for name, error in errors)
        return None

    def _start_failure(self, session: GdbDebugSession, tool: str, started_at: str, start: float, timeout: float, timed_out: bool) -> JsonObject:
        if not timed_out:
            # The server has exited, but the lines it printed last, the ones that
            # say why, can still be in a pipe on their way to a reader (#587). So
            # the readers get to the end of the output first, within what is left
            # of the start's budget, since a process the server started can hold
            # a pipe open; a reader still running then is classified from what it
            # has.
            deadline = start + timeout
            for reader in session.server_readers:
                if reader.ident is not None:
                    reader.join(timeout=max(0.0, deadline - time.perf_counter()))
        output = f"{session.server_stdout}{session.server_stderr}"
        if timed_out:
            error_type, backend_error_type = "timeout", "gdb_server_not_ready"
            if session.server_ready_lines:
                # Word for word, so a server that never prints it (an OpenOCD
                # too old to, one configured to log elsewhere or less, or a
                # pyOCD that worded it anew) is told from a slow one by the
                # result itself.
                awaited = _joined_clauses([f'"{wording}"' for wording in session.server_ready_lines], "or")
                summary = f"Debug server did not print {awaited} before the timeout."
            else:
                summary = "Debug server did not open its GDB port before the timeout."
        else:
            backend_error_type = self._classify_server_output(output)
            error_type = backend_error_type if backend_error_type != "unknown_debugger_error" else "debugger_error"
            summary = "Debug server exited before the GDB port became ready."
        result = {"ok": False, "tool": tool, "backend": self.backend_name, "started_at": started_at, "finished_at": utc_now_iso(), "elapsed_ms": int((time.perf_counter() - start) * 1000), "error_type": error_type, "backend_error_type": backend_error_type, "summary": summary, "log_path": display_path(self.config, session.log_path)}
        if not timed_out and self._read_start_failure is not None:
            # A backend's own reading of the same output, which can name where the
            # server stopped where classifying its words cannot. Merged over the
            # classification rather than beside it: the two answer the same
            # question and this one is the specific answer. A timeout is left
            # alone, because a server still running proves nothing about where it
            # got to.
            read = self._read_start_failure(output, list(session.server_args))
            if read:
                result.update(read)
        if self._read_start_context is not None:
            # What the backend knows about this start from before its server ran,
            # which a timeout has as much as a stop does: it is not a reading of
            # the output and so not the reclassification the guard above exists
            # against. Last, so it is handed the error this result carries,
            # including a reclassification the reading above just made, and can
            # offer the causes for that one.
            context = self._read_start_context(dict(result))
            if context:
                result.update(context)
        return result

    def _start_output_readers(self, session: GdbDebugSession) -> None:
        def read(stream, attribute: str) -> None:
            if stream is None:
                return
            for line in stream:
                # Recognised as it arrives rather than searched for in the tail
                # later, where the output after it could already have pushed it out.
                if self._server_steps.is_ready_line(line, session.gdb_port):
                    session.server_ready.set()
                setattr(session, attribute, (getattr(session, attribute) + line)[-OUTPUT_TAIL_CHARS:])

        session.server_readers = [
            threading.Thread(target=read, args=(session.server.stdout, "server_stdout"), daemon=True),
            threading.Thread(target=read, args=(session.server.stderr, "server_stderr"), daemon=True),
        ]
        for reader in session.server_readers:
            reader.start()

    def _session_status(self, session: GdbDebugSession) -> JsonObject:
        return {
            "session_id": session.session_id,
            "status": session.status,
            "mode": session.mode,
            "started_at": session.started_at,
            "artifact": public_artifact(session.artifact),
            "breakpoints": list(session.breakpoints),
            "stop_reason": session.stop_reason,
            "gdb_port": session.gdb_port,
            "load_phase": session.load_phase,
            "firmware_load_status": session.firmware_load_status,
            **({"probe_server": dict(session.companion.record)} if session.companion is not None else {}),
        }

    def _write_session_log(self, session: GdbDebugSession) -> None:
        import json

        payload = {
            "session_id": session.session_id,
            "mode": session.mode,
            "status": session.status,
            "stop_reason": session.stop_reason,
            "server_command": session.server_args,
            "server_stdout_tail": session.server_stdout,
            "server_stderr_tail": session.server_stderr,
            "gdb_commands": session.gdb.history() if session.gdb else [],
            "gdb_stop_records": list(session.gdb_stop_records),
            "breakpoints": list(session.breakpoints),
            "load_phase": session.load_phase,
            "firmware_load_status": session.firmware_load_status,
        }
        if session.breakpoint_removal is not None:
            payload["breakpoint_removal"] = session.breakpoint_removal
        if session.detach_guard is not None:
            payload["detach_guard"] = session.detach_guard
        if session.companion is not None:
            payload["probe_server"] = dict(session.companion.record)
        error = write_audit_log(self.config, session.log_path, json.dumps(payload, indent=2) + "\n")
        if error is not None:
            self._audit_broken = error

    def _report(self, result: JsonObject) -> JsonObject:
        result = mark_side_effect(result)
        if self._audit_broken is not None:
            # The latch is deliberately not cleared: every later result keeps
            # carrying the audit break until the incident is recovered.
            result = mark_audit_failure(result, self._audit_broken)
        return write_report(self.config, result)

    def _status_report(self, result: JsonObject) -> JsonObject:
        """Read-only status paths share the audit gate: with a broken latch they
        must fail closed and persist the evidence instead of returning ok."""
        if self._audit_broken is None:
            return result
        return self._report({**result, "ok": False, "error_type": "audit_broken", "cleanup_required": True, "quarantined": True})


def configured_gdb_missing(backend_name: str) -> JsonObject:
    """The refusal for a GDB this configuration names and this host has not got.

    Resolved before a debug server is spawned, so a missing GDB is a call that
    never started anything: refuse, do not quarantine. One builder because the
    offline symbol query raises the same refusal a second time, when the GDB
    that resolved will not start after all, and two copies of a refusal are two
    places for its advice to drift from the catalogue's.
    """
    return {
        "ok": False,
        "backend": backend_name,
        "error_type": "gdb_not_found",
        "summary": "Configured debug.gdb_executable could not be found.",
        "likely_causes": ["debug.gdb_executable points to a missing file", "GDB is not installed"],
        **remediation_fields("gdb_not_found"),
        "target_contacted": False,
        "side_effect_committed": False,
        "side_effect_status": "not_started",
        "retry_safe": True,
    }


def no_gdb_on_this_bench(backend_name: str) -> JsonObject:
    """The refusal for a bench that never named a GDB and had none to find.

    A different statement from the one above, and it took #359 to separate them:
    this one is about a configuration that is *right*, on a host that has no GDB
    installed, so nothing in the file is worth reading and no path is worth
    hunting for. What fixes it is a GDB on this host or the key set to one, and
    the catalogue entry behind the scope carries both.
    """
    return {
        "ok": False,
        "backend": backend_name,
        "error_type": "gdb_not_found",
        "summary": "No GDB executable could be found.",
        "likely_causes": ["debug.gdb_executable is not set in the authoritative project config", "no GDB was found on PATH when this server started"],
        **remediation_fields("gdb_not_found", GDB_NOT_CONFIGURED_SCOPE),
        "target_contacted": False,
        "side_effect_committed": False,
        "side_effect_status": "not_started",
        "retry_safe": True,
    }


def autodetected_gdb_missing(backend_name: str) -> JsonObject:
    """The refusal for a GDB nobody configured that startup found and has lost.

    The third state a missing GDB is in, and the one the two above cannot say
    without misdiagnosing it. Pinning writes the absolute path of an autodetected
    GDB into `debug.gdb_executable`, so a bench whose file named none still
    resolves one while that binary is on disk. When it goes, the field still
    holds the path pinning wrote, but `project_config_describe` reads the
    document and reports the key unset, so `configured_gdb_missing` would name a
    path the operator never wrote, and `no_gdb_on_this_bench` would claim nothing
    was ever found. This one says what is true: the key is unset, a GDB found at
    startup is gone, and the way out is the unconfigured bench's, install one or
    name it. The remediation for that is behind the scope.
    """
    return {
        "ok": False,
        "backend": backend_name,
        "error_type": "gdb_not_found",
        "summary": "The GDB autodetected when this server started could not be found.",
        "likely_causes": ["debug.gdb_executable is not set in the authoritative project config", "the GDB autodetected on PATH when this server started has since been moved or removed"],
        **remediation_fields("gdb_not_found", GDB_AUTODETECTED_MISSING_SCOPE),
        "target_contacted": False,
        "side_effect_committed": False,
        "side_effect_status": "not_started",
        "retry_safe": True,
    }


def gdb_missing_refusal(config: AgenticHILConfig, backend_name: str) -> JsonObject:
    """The refusal for a resolved-then-missing GDB, by where its path came from.

    One place decides between the two, so the resolver and the offline symbol
    read, which meet the same GDB gone at two different moments, cannot drift
    on which refusal it earns. A path the document named that no longer resolves
    is the operator's to fix, and keeps the configured refusal. A path pinning
    autodetected is nobody's, and `project_config_describe` reports the key it
    came from unset, so it earns the refusal that does not claim otherwise.
    """
    if config.debug.gdb_executable_autodetected:
        return autodetected_gdb_missing(backend_name)
    return configured_gdb_missing(backend_name)


def resolve_gdb_executable(config: AgenticHILConfig, backend_name: str) -> JsonObject:
    """Find the GDB this bench is meant to use, by one rule for every backend.

    Extracted from the debug backend unchanged so the stlink backend's offline
    symbol query resolves GDB exactly as a debug session does: a configured
    `debug.gdb_executable` wins and is never silently replaced by a different
    GDB, and only an unconfigured bench falls back to autodetection. Both
    refusals name `debug.gdb_executable`, because that is the one field an
    operator sets to fix either.

    A pinned placeholder is neither of those states, and reading it as a
    configured path was the bug (#359). Pinning writes it into
    `debug.gdb_executable` when the file named no GDB and startup autodetected
    none, so on `load_authoritative_config`, which is the load production takes,
    every bench without a GDB arrived here carrying a path and was told its
    *configured* GDB was missing, for a file that had configured nothing. It is
    answered as what it records instead.

    Recognised rather than followed: the search the placeholder stands for has
    already run, at the one moment its answer is checked. Pinning is what proves
    a resolved GDB is a single-link regular file outside the workspace, and a
    `which` call at session start would prove neither, so a placeholder falling
    through to autodetection would run whatever a changed PATH now offers,
    including out of the workspace. The bench that has none keeps none until it
    is started again.

    A pinned path that no longer resolves is a missing GDB, and which refusal it
    earns turns on where the path came from, `gdb_missing_refusal` reads the
    provenance pinning recorded. A path the document named is the operator's to
    fix; a path autodetection found is one `project_config_describe` reports as
    an unset key, so it is not called a missing *configured* GDB.
    """
    configured = config.debug.gdb_executable
    if configured and executable_is_disabled(configured):
        return no_gdb_on_this_bench(backend_name)
    if configured:
        has_path_separator = "/" in configured or "\\" in configured
        if Path(configured).is_absolute() or has_path_separator:
            from agentic_hil.config import resolve_work_path

            resolved = Path(resolve_work_path(config, configured))
            if resolved.is_file():
                return {"ok": True, "executable": str(resolved)}
        else:
            found = which(configured)
            if found is not None:
                return {"ok": True, "executable": found}
        return gdb_missing_refusal(config, backend_name)
    for candidate in GDB_AUTODETECT_CANDIDATES:
        found = which(candidate)
        if found is not None:
            return {"ok": True, "executable": found}
    return no_gdb_on_this_bench(backend_name)


# What the offline symbol query prints, and what is read back out of it. Named
# markers rather than GDB's own `$1 = ...` value history: a command that failed
# prints an error and no marker at all, so a missing answer can never be
# mistaken for a parsed one, and the reply survives GDB versions that number or
# decorate the echo differently.
GDB_SYMBOL_ADDRESS_MARKER = "AGENTIC_HIL_SYMBOL_ADDRESS="
GDB_SYMBOL_SIZE_MARKER = "AGENTIC_HIL_SYMBOL_SIZE="
GDB_SYMBOL_QUERY_TIMEOUT_S = 30.0
GDB_SYMBOL_MISSING_MARKERS = ["no symbol", "not defined"]


def gdb_symbol_query_args(gdb_executable: str, elf_path: str, symbol: str) -> list[str]:
    """A GDB that reads one symbol out of an ELF and attaches to nothing.

    `--batch` runs the two commands and exits; `-nx` keeps a developer's
    `.gdbinit` (which can define, alias or hook anything) out of a bench
    answer; `-q` drops the banner. No `target`, `attach` or `monitor` command
    appears, and none can: this is the whole command line, so the query cannot
    reach a probe even if one is connected.

    `printf` rather than `print` because it emits exactly the marker line and
    nothing on failure. The casts to `unsigned long` are what make the two
    values plain decimal integers regardless of the symbol's own type.
    """
    return [
        *invocation(gdb_executable),
        "--batch",
        "-nx",
        "-q",
        "-ex",
        f'printf "{GDB_SYMBOL_ADDRESS_MARKER}%lu\\n", (unsigned long)&{symbol}',
        "-ex",
        f'printf "{GDB_SYMBOL_SIZE_MARKER}%lu\\n", (unsigned long)sizeof({symbol})',
        elf_path,
    ]


def gdb_symbol_marker_value(output: str, marker: str) -> int | None:
    for line in output.splitlines():
        stripped = line.strip()
        if stripped.startswith(marker):
            digits = stripped[len(marker) :].strip()
            if digits.isdigit():
                return int(digits)
    return None


def validate_debug_symbol(config: AgenticHILConfig, backend_name: str, tool: str, symbol: str) -> JsonObject:
    """The session path's two refusals, word for word, for a backend without one.

    Shared rather than approximated per backend: `debug.allowed_symbols` is the
    operator's statement about what may leave this bench at all, and a caller
    that reads the refusal must not be able to tell which backend wrote it, or
    the allowlist would look like a property of the debugger instead of a
    property of the project.
    """
    if not isinstance(symbol, str) or DEBUG_SYMBOL_PATTERN.match(symbol) is None:
        return {"ok": False, "tool": tool, "backend": backend_name, "error_type": "invalid_argument", "summary": "symbol must be a valid C/C++ identifier."}
    if not config.debug.allow_all_symbols and symbol not in config.debug.allowed_symbols:
        return {"ok": False, "tool": tool, "backend": backend_name, "error_type": "permission_denied", "summary": "Symbol is not allowed by debug.allowed_symbols.", "symbol": symbol}
    return {"ok": True}


def resolve_symbol_offline(config: AgenticHILConfig, backend_name: str, tool: str, symbol: str, symbol_elf: JsonObject | None) -> JsonObject:
    """Address and size for one symbol, from an ELF and nothing else.

    A debug session resolves a symbol by asking the GDB that already has the
    image loaded and the target attached. There is no session on the ST-Link or
    pyOCD backends, so the same GDB is asked in batch mode against the ELF
    alone: no `target` command is issued, nothing is attached, and the probe is
    not opened until the read itself. That keeps the query harmless on a running
    board and means a bad symbol name costs a refusal rather than a hardware
    contact.

    Backend-independent by construction, which is why it lives here rather than
    on either backend: an ELF, a GDB and a digest are all it touches, and the
    two sessionless backends must answer a symbol question identically or the
    address a plan reads would depend on which probe it ran against (#344).

    The ELF is the one this service flashed, so the symbol table provably
    describes what is on the target, which is the guarantee a session gets from
    having loaded the image. Nothing else is accepted: resolving against some
    other build would answer with an address that is right about the file and
    wrong about the board.

    The image's byte order travels back with the address, for the caller that
    turns the bytes into a number. Read here rather than by that caller because
    here is where the trustworthy copy exists: the private staged file is
    deleted on the way out, and reading EI_DATA off the caller's path afterwards
    would be reading a file a rebuild is free to have replaced, which is the
    exact race the copy was made to close.
    """
    if symbol_elf is None:
        return {
            "ok": False,
            "tool": tool,
            "backend": backend_name,
            "error_type": "symbol_source_not_available",
            "summary": "No ELF with debug symbols has been flashed through this service, so no symbol table describes what is on the target. Flash the ELF with flash_firmware first.",
            "symbol": symbol,
            "likely_causes": ["no flash_firmware call has succeeded in this session", "the firmware that was flashed was a .hex or .bin, which carries no symbols", "the firmware on the target was flashed outside Agentic HIL"],
            **NOT_CONTACTED,
        }
    # The remembered path is the caller's own workspace file, which a rebuild is
    # free to overwrite at any moment, including in the window between hashing it
    # and handing the same path to a separately spawned GDB. A replacement landing
    # there makes GDB answer from bytes the digest never covered while the result
    # still carries the flashed image's digest, so an address that is right about
    # the new build and wrong about the board would travel out wearing the old
    # image's provenance. So the bytes are copied into a private file first; the
    # digest that gates the query and the bytes GDB reads are then the same
    # immutable file, and a later replacement of the caller's path cannot reach
    # it. A copy whose digest no longer matches the flashed image is refused,
    # exactly as a changed source on the original path was.
    elf_path = str(symbol_elf["resolved_path"])
    recorded_digest = symbol_elf.get("integrity_sha256") or symbol_elf.get("sha256")
    staging_dir: Path | None = None
    try:
        try:
            staging_dir = Path(tempfile.mkdtemp(prefix="agentic-hil-symbols-"))
            staged_elf = staging_dir / Path(elf_path).name
            shutil.copyfile(elf_path, staged_elf)
            staged_digest = sha256_file(staged_elf)
        except OSError as error:
            return {"ok": False, "tool": tool, "backend": backend_name, "error_type": "symbol_source_changed", "summary": "The ELF flashed through this service can no longer be read, so no symbol table is proven to describe what is on the target. Flash it again with flash_firmware.", "symbol": symbol, "backend_error": str(error), **NOT_CONTACTED}
        if not isinstance(recorded_digest, str) or staged_digest != recorded_digest:
            return {"ok": False, "tool": tool, "backend": backend_name, "error_type": "symbol_source_changed", "summary": "The ELF on disk no longer matches the image flashed through this service, so its symbol table is not proven to describe what is on the target. Flash the current build with flash_firmware first.", "symbol": symbol, "likely_causes": ["the ELF was rebuilt or replaced after it was flashed", "a different file now occupies the flashed artifact's path"], **NOT_CONTACTED}
        gdb = resolve_gdb_executable(config, backend_name)
        if not gdb["ok"]:
            return {**gdb, "tool": tool, "symbol": symbol}
        args = gdb_symbol_query_args(str(gdb["executable"]), str(staged_elf), symbol)
        completed = spawn_command(args, str(staging_dir), min(config.debugger.timeout_s, GDB_SYMBOL_QUERY_TIMEOUT_S))
        if completed.not_found:
            # The same refusal `resolve_gdb_executable` writes, from its builder
            # rather than from a copy: a GDB that resolved and then would not
            # start is the state that entry describes, and a second copy here
            # would be a second place for its advice to age. Chosen by the same
            # provenance too, so a GDB that vanished between resolve and spawn is
            # named the way it would have been a moment earlier, not as a
            # configured path when the document configured none.
            return {**gdb_missing_refusal(config, backend_name), "tool": tool, "symbol": symbol, **NOT_CONTACTED}
        if completed.not_executable:
            # A GDB that resolved and then would not start. Same boundary, same
            # classification, and the subject named for what it is: sending a
            # reader to `debuggers.<name>.executable` when the file that will not
            # run is `debug.gdb_executable` is the wrong file to repair.
            return {**not_executable_refusal(backend_name, str(gdb["executable"]), completed, subject="GDB executable"), "tool": tool, "symbol": symbol}
        if completed.timed_out:
            return {"ok": False, "tool": tool, "backend": backend_name, "error_type": "timeout", "summary": "Symbol resolution timed out.", "symbol": symbol, **NOT_CONTACTED}
        output = f"{completed.stdout}{completed.stderr}"
        address_value = gdb_symbol_marker_value(output, GDB_SYMBOL_ADDRESS_MARKER)
        size_value = gdb_symbol_marker_value(output, GDB_SYMBOL_SIZE_MARKER)
        source = {"path": symbol_elf.get("path"), "sha256": symbol_elf.get("sha256")}
        order = image_byte_order(staged_elf)
        if address_value is not None and size_value is not None:
            return {"ok": True, "symbol": symbol, "address": hex(address_value), "address_value": address_value, "size_bytes": size_value, "resolved_from": "debug_info", "symbol_source": source, "image_byte_order": order}
        # Both markers come from expressions that need a typed symbol, and an
        # assembly-defined object carries no type for them, while its address
        # and size sit in the symbol table of this same staged ELF, which is the
        # digest-verified copy of the image on the board (#187). Read from that
        # copy rather than from the caller's path, so the fallback answers out of
        # exactly the bytes the flashed digest covers, as the marker query does.
        table = read_elf_symbol(staged_elf, symbol)
        if table["ok"]:
            address = int(table["address"])
            return {"ok": True, "symbol": symbol, "address": hex(address), "address_value": address, "size_bytes": int(table["size_bytes"]), "resolved_from": "elf_symbol_table", "symbol_source": source, "image_byte_order": order}
        lower = output.lower()
        error_type = "symbol_not_found" if contains_any(lower, GDB_SYMBOL_MISSING_MARKERS) else "symbol_resolution_failed"
        summary = "Symbol was not found in the flashed ELF." if error_type == "symbol_not_found" else "GDB returned no usable symbol address or size for the flashed ELF."
        return {"ok": False, "tool": tool, "backend": backend_name, "error_type": error_type, "summary": summary, "symbol": symbol, "symbol_table_lookup": table["reason"], **NOT_CONTACTED}
    finally:
        if staging_dir is not None:
            shutil.rmtree(staging_dir, ignore_errors=True)


def offline_symbol_info(config: AgenticHILConfig, backend_name: str, symbol: str, symbol_elf: JsonObject | None) -> JsonObject:
    """Where an allowed symbol lives and how large it is, from the ELF alone.

    The one typed-debug read that never opens a probe: an address and a size are
    properties of the image, and the image is on disk. It refused on the
    sessionless backends only because it was filed with the session family
    (#342 for ST-Link, #344 for pyOCD), which made a bench ask the hardware for
    a fact the hardware was never going to be asked for.

    The same offline resolution the memory reads run before they connect, and
    nothing after it. A caller sees the session path's fields and summary, plus
    the `symbol_source` that says which flashed image answered: the provenance a
    session gets for free by having loaded the image, and that a sessionless
    backend has to state.

    One body for both backends, because the answer must not depend on which
    probe is plugged in. Because no probe is opened, `allow_probe` does not gate
    it and no lease is taken: the coordination layer leases the reads that reach
    the board (`sessionless_debug_tools`), and this is not one of them. What does
    gate it is `debug.allowed_symbols`, which is a statement about what may leave
    this bench at all and applies to an address as much as to bytes.
    """
    tool = "debug_symbol_info"
    validated = validate_debug_symbol(config, backend_name, tool, symbol)
    if not validated["ok"]:
        return validated
    resolved = resolve_symbol_offline(config, backend_name, tool, symbol, symbol_elf)
    if not resolved["ok"]:
        return resolved
    return {
        "ok": True,
        "tool": tool,
        "backend": backend_name,
        "symbol": symbol,
        "address": resolved["address"],
        "size_bytes": int(resolved["size_bytes"]),
        "resolved_from": resolved["resolved_from"],
        "symbol_source": resolved["symbol_source"],
        "summary": "Symbol resolved.",
        # Nothing was driven, so this says so in the same words every other
        # refusal-before-contact on these backends uses. A resolution that never
        # opened a probe must not read as a hardware interaction to whatever
        # downstream is deciding what may be retried.
        **NOT_CONTACTED,
    }


def _is_missing_breakpoint_error(response: object) -> bool:
    """A `-break-delete N` that fails because GDB already removed N (e.g. after a
    lost ACK) is proof of deletion, not a cleanup failure."""
    if getattr(response, "audit_failure", False) or getattr(response, "timed_out", False):
        return False
    message = (getattr(response, "error_message", "") or "").lower()
    return "no breakpoint number" in message


def image_byte_order(elf_path: str | Path) -> JsonObject:
    """Which byte order an image's integers are read in, and where that came from.

    The image is asked, because it is the only party to a memory read that knows.
    GDB's `-data-read-memory-bytes` and STM32CubeProgrammer's `-r` both answer in
    memory order and the target has no way to say how to read it, while the ELF
    behind the session states it in EI_DATA the way every ELF must. So a
    big-endian build decodes big-endian with nothing configured anywhere, and the
    field says which order was used rather than leaving a caller to assume the one
    a Cortex-M has (#249).

    `byte_order_from` is here because the fallback must be visible. A file that
    declares neither LSB nor MSB is not an ELF this project can read at all (the
    symbol-table parser refuses exactly that file), so nothing that has a
    firmware image in front of it reaches the default; what does is a stub or a
    truncated file, and a reader is then told the order was assumed rather than
    read off the image.
    """
    declared = read_elf_byte_order(elf_path)
    if declared is None:
        return {"byte_order": DEFAULT_SYMBOL_VALUE_BYTE_ORDER, "byte_order_from": "default"}
    return {"byte_order": declared, "byte_order_from": "elf_header"}


def decode_symbol_value(data: bytes, order: JsonObject) -> JsonObject:
    """The bytes a symbol holds, as hex and, where the width allows it, as a number.

    `hex` is always there and is the answer: the bytes in memory order, which is
    what a caller comparing against a firmware structure needs and the only
    reading that is right for every symbol, on every target, whatever the image
    declares. The two integer readings are an interpretation on top of it, and
    they are offered only for the four widths that have one: a 3-byte or
    408-byte object is not a number, and inventing a reading for it would be
    inventing the answer rather than returning it.

    `order` is `image_byte_order`'s statement about the image the bytes were
    read out of, and it travels into the result unchanged: the order is half of
    what a number means, so a result that carries one carries where it came
    from too.
    """
    byte_order = str(order["byte_order"])
    result: JsonObject = {"hex": data.hex(), **order}
    if len(data) in INTEGER_VALUE_WIDTHS:
        result["value_unsigned"] = int.from_bytes(data, byte_order, signed=False)
        result["value_signed"] = int.from_bytes(data, byte_order, signed=True)
    else:
        result["value_not_decoded"] = "size_bytes is not 1, 2, 4 or 8, so the bytes carry no single integer reading."
    return result


def public_artifact(artifact: JsonObject) -> JsonObject:
    return {"source": artifact.get("source"), "path": artifact.get("path"), "sha256": artifact.get("sha256")}


def handler_name(function: str | None) -> str:
    """A stop frame's function as TARGET_EXCEPTION_HANDLERS compares it: lower case, no underscores."""
    return (function or "").lower().replace("_", "")


def exception_type_from_handler(handler: str) -> str | None:
    for name, exception_type in TARGET_EXCEPTION_HANDLERS:
        if handler.startswith(name):
            return exception_type
    return None


def stop_error_type(stop_reason: str) -> str:
    if stop_reason in {"exception", "fault"}:
        return "target_exception"
    return stop_reason


def suggested_actions_for_stop(stop_reason: str) -> list[str]:
    if stop_reason == "unexpected_breakpoint":
        return [
            "Target is halted; do not continue blindly.",
            "Inspect the returned frame and stop reason first.",
            "If this was a stale breakpoint, run debug_clear_breakpoints and set only the expected breakpoints again.",
            "If this was a firmware BKPT/assert, collect logs or memory evidence, then reset or restart the debug session.",
        ]
    if stop_reason in {"exception", "fault"}:
        return [
            "Target is halted in an exception/fault context; do not continue blindly.",
            "Inspect the returned frame, exception_type, signal, and available firmware logs.",
            "Collect required memory or symbol evidence before resetting the target.",
            "After diagnosis, reset or restart the debug session before rerunning the test.",
        ]
    if stop_reason == "debugger_error":
        return ["Check log_path and classify_last_error before retrying the debug action."]
    return []


def target_stop_fields(stop: JsonObject | None) -> JsonObject:
    if stop is None:
        return {}
    stop_reason = str(stop.get("stop_reason"))
    fields: JsonObject = {"target_ok": stop_reason not in ABNORMAL_STOP_REASONS, "target_stop_reason": stop_reason, "stop": stop}
    if stop_reason in ABNORMAL_STOP_REASONS:
        fields["target_error_type"] = stop_error_type(stop_reason)
        fields["suggested_actions"] = suggested_actions_for_stop(stop_reason)
    return fields


def normalize_breakpoint_location(tool: str, location: JsonObject | str) -> JsonObject:
    if isinstance(location, str):
        return normalize_symbol_location(tool, location)
    if isinstance(location, dict):
        symbol = location.get("symbol", location.get("function"))
        if symbol is not None:
            return normalize_symbol_location(tool, symbol)
        file_name = location.get("file")
        line_number = location.get("line")
        if isinstance(file_name, str) and BREAKPOINT_FILE_PATTERN.match(file_name) and ".." not in file_name and isinstance(line_number, int) and not isinstance(line_number, bool) and line_number > 0:
            return {"ok": True, "location": {"file": file_name, "line": line_number}, "gdb_location": f"{file_name}:{line_number}"}
    return {"ok": False, "tool": tool, "error_type": "invalid_argument", "summary": "location must be a symbol name or {file, line} with a safe file path and a positive line."}


def normalize_symbol_location(tool: str, symbol: object) -> JsonObject:
    if isinstance(symbol, str) and DEBUG_SYMBOL_PATTERN.match(symbol) is not None:
        return {"ok": True, "location": {"symbol": symbol}, "gdb_location": symbol}
    return {"ok": False, "tool": tool, "error_type": "invalid_argument", "summary": "Breakpoint symbol must be a valid C/C++ identifier."}


class ReservedTcpPort:
    """A loopback port this process holds until the debug server is spawned.

    The reservation used to be a bind to port 0 followed immediately by a close,
    which names a port and then stops defending it. Everything after that close
    is a window in which the kernel may hand the same number to anyone else who
    asks for an ephemeral port, and it does: eight processes taking 24000 such
    reservations on one Windows machine wrapped the dynamic range and were given
    7590 ports that another of them had also been given. Two debug servers then
    get told to bind one port, and both ways that lands are bad -- the loser
    fails to bind and the session reports a server that would not come up, or the
    two share the address and the debugger talks to whichever the kernel hands
    the connection to.

    So the socket stays bound for as long as the caller has not spawned anything,
    and :meth:`release` runs in the same breath as the spawn. A held address is
    refused to every other process on the platforms this ships on, measured
    across processes here: a plain bind gets ``WSAEADDRINUSE``, a
    ``SO_REUSEADDR`` bind -- how this project's own fake OpenOCD binds -- gets
    ``WSAEACCES``. ``SO_EXCLUSIVEADDRUSE`` and ``listen`` keep that true in the
    two cases a bare bind does not cover: Windows shares an address whose holder
    also set ``SO_REUSEADDR``, and Linux lets two ``SO_REUSEADDR`` sockets share
    a port while neither of them is listening.

    What this cannot do is hand the port over atomically: an out-of-process
    server binds by number, so a window remains between the release and its bind.
    Closing that one needs the server to choose the port and say which one it
    chose, which is a change to what this project tells OpenOCD to do rather than
    a change to how it asks the kernel for a number.
    """

    def __init__(self) -> None:
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
            if exclusive is not None:
                self._socket.setsockopt(socket.SOL_SOCKET, exclusive, 1)
            self._socket.bind(("127.0.0.1", 0))
            self._socket.listen(1)
            self.port = int(self._socket.getsockname()[1])
        except BaseException:
            self._socket.close()
            raise

    def release(self) -> None:
        """Stop defending the port. Idempotent: the caller releases on the way to
        a spawn and the context manager releases again on the way out."""
        self._socket.close()

    def __enter__(self) -> ReservedTcpPort:
        return self

    def __exit__(self, *_exception: object) -> None:
        self.release()


def reserve_tcp_port() -> ReservedTcpPort:
    return ReservedTcpPort()


def wait_for_ready_line(ready: threading.Event, timeout_s: float, server: subprocess.Popen[str]) -> bool:
    """Whether the server printed its ready line before it exited or the
    deadline passed; the output readers set `ready` as the line arrives.

    Nothing connects to the port to find out. A debug server can take any
    connection to its GDB port for GDB's, and OpenOCD does: it runs its
    per-connection setup against the target for it, and logs one that closes
    without GDB's acknowledgement as rejected (#586). A server that has exited
    is not ready whatever it printed before, as for `wait_for_tcp_port`, so its
    start fails classified from its output.
    """
    deadline = time.monotonic() + max(0.1, timeout_s)
    while True:
        if server.poll() is not None:
            return False
        if ready.is_set():
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        ready.wait(min(TCP_POLL_INTERVAL_S, remaining))


def wait_for_tcp_port(port: int, timeout_s: float, server: subprocess.Popen[str]) -> bool:
    """Whether something is listening on `port` before the server gives up or the
    deadline passes.

    Deliberately stated that narrowly. A successful connect establishes that the
    port answers, not that it is *this* server answering: identifying the process
    behind a listening socket needs an OS-specific query this does not make, so a
    server that lost the port race and a stranger that won it read the same here
    for as long as our own process has not exited yet. The narrow window that can
    happen in is what :class:`ReservedTcpPort` exists to keep narrow.
    """
    deadline = time.monotonic() + max(0.1, timeout_s)
    while time.monotonic() < deadline:
        if server.poll() is not None:
            return False
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as candidate:
            candidate.settimeout(TCP_CONNECT_TIMEOUT_S)
            if candidate.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(TCP_POLL_INTERVAL_S)
    return False
