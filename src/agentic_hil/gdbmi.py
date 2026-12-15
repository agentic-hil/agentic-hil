from __future__ import annotations

import re
import subprocess
import threading
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from agentic_hil.childenv import BACKEND_TOOLCHAIN_ENV, child_environment
from agentic_hil.config import atomic_write_text, safe_read_text
from agentic_hil.process import spawn_managed_process, terminate_process_tree
from agentic_hil.types import JsonObject

GDB_MI_ARGS = ["--nx", "--quiet", "--interpreter=mi2", "--init-eval-command=set auto-load off"]
RESULT_RECORD_PATTERN = re.compile(r"^(\d+)\^(done|running|connected|error|exit)(?:,.*)?$")
MI_FIELD_ESCAPE_PATTERN = re.compile(r"\\(.)")
STOP_RECORD_PREFIX = "*stopped,"
INTEL_HEX_BYTES_PER_RECORD = 16
INTEL_HEX_EOF_RECORD = ":00000001FF"
# The record types a dump can contain. The two base records are the only way an
# Intel HEX file addresses anything above 64 KiB, so a reader that ignored them
# would read a Cortex-M dump as if it began at zero; the start-address records
# name an entry point and carry no memory at all, so they are skipped. Anything
# else is refused rather than skipped, because a record type this does not
# understand may be carrying the very bytes that were asked for.
INTEL_HEX_DATA_RECORD = 0x00
INTEL_HEX_EOF_RECORD_TYPE = 0x01
INTEL_HEX_SEGMENT_BASE_RECORD = 0x02
INTEL_HEX_LINEAR_BASE_RECORD = 0x04
INTEL_HEX_START_ADDRESS_RECORDS = frozenset({0x03, 0x05})
INTEL_HEX_RECORD_PATTERN = re.compile(r"^:(?:[0-9a-fA-F]{2})+$")
GDB_EXIT_COMMAND_TIMEOUT_S = 2.0
# How long the reader thread waits for the process to be reaped once its output
# pipe is at end of file, before it says what GDB exited with. The pipe closing
# is not the exit: on every platform there is a window in which the child has
# closed its handles and the operating system has not yet published a status,
# and a report written inside that window says the debugger exited "with code
# None", which tells a log reader nothing at all. The wait is bounded because
# the reader must never be the thing that hangs; a status still unavailable
# after it is reported as the None it is.
GDB_EXIT_STATUS_WAIT_S = 5.0


@dataclass(frozen=True)
class GdbMiCommandResult:
    result_class: str
    line: str
    records: list[str] = field(default_factory=list)
    timed_out: bool = False
    error_message: str | None = None

    @property
    def ok(self) -> bool:
        return self.result_class in {"done", "running", "connected"}


@dataclass(frozen=True)
class GdbMiStopResult:
    line: str
    reason: str
    timed_out: bool = False
    error_message: str | None = None


class GdbMiClient:
    """Serialized GDB/MI transport: one in-flight command, token-matched replies, buffered async stops."""

    def __init__(self, executable: str, work_dir: str):
        from agentic_hil.backends.common import invocation

        self.child = spawn_managed_process(
            [*invocation(executable), *GDB_MI_ARGS],
            cwd=work_dir,
            env=child_environment(BACKEND_TOOLCHAIN_ENV),
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.lock = threading.Lock()
        self.next_token = 0
        self.pending: JsonObject | None = None
        self.pending_stop: JsonObject | None = None
        self.last_stop_line: str | None = None
        self.command_history: list[JsonObject] = []
        self.exited = threading.Event()
        # Set once, by the reader thread that saw the output pipe close, and read
        # by everything that has to say what GDB exited with.
        self.exit_status: int | None = None
        self.reader_threads = [
            threading.Thread(target=self._stdout_reader, daemon=True),
            threading.Thread(target=self._stderr_reader, daemon=True),
        ]
        try:
            for reader in self.reader_threads:
                reader.start()
        except BaseException as primary_error:
            try:
                terminate_process_tree(self.child, 5.0)
                for reader in self.reader_threads:
                    if reader.ident is not None:
                        reader.join(timeout=5.0)
                if any(reader.is_alive() for reader in self.reader_threads):
                    raise RuntimeError("GDB reader threads remained active after process cleanup.")
            except BaseException as cleanup_error:
                raise RuntimeError(f"GDB reader setup failed and process cleanup remains unconfirmed: {cleanup_error}") from primary_error
            raise

    def command(self, mi_command: str, timeout_s: float) -> GdbMiCommandResult:
        if "\n" in mi_command or "\r" in mi_command:
            return self._command_error(mi_command, "GDB/MI command must be a single line.")
        # `refusal` is decided under the lock and answered outside it. Both of
        # these refusals used to be written from inside the `with`, and
        # `_command_error` records the refusal in the history, which takes the
        # same lock: this lock is not reentrant, so a command sent to a GDB that
        # had exited never returned at all. The caller waiting on it was the
        # session teardown, so the failure was a hang rather than a wrong answer
        # (#506).
        refusal: str | None = None
        pending: JsonObject | None = None
        with self.lock:
            if self.pending is not None:
                refusal = "Another GDB/MI command is still pending."
            elif self.exited.is_set() or self.child.stdin is None or self.child.stdin.closed:
                refusal = "GDB process is not running."
            else:
                self.next_token += 1
                token = self.next_token
                pending = {"token": token, "records": [], "event": threading.Event(), "result": None}
                self.pending = pending
        if refusal is not None or pending is None:
            return self._command_error(mi_command, refusal or "GDB process is not running.")
        try:
            self.child.stdin.write(f"{token}{mi_command}\n")
            self.child.stdin.flush()
        except (OSError, ValueError):
            with self.lock:
                if self.pending is pending:
                    self.pending = None
            return self._command_error(mi_command, "GDB process closed its input.")
        if not pending["event"].wait(timeout=max(0.0, timeout_s)):
            timed_out_result: GdbMiCommandResult | None = None
            with self.lock:
                if self.pending is pending:
                    self.pending = None
                    timed_out_result = GdbMiCommandResult(result_class="timeout", line="", records=list(pending["records"]), timed_out=True, error_message="GDB/MI command timed out.")
            if timed_out_result is not None:
                self._record_history(mi_command, timed_out_result)
                return timed_out_result
        result = pending["result"]
        if result is None:
            return self._command_error(mi_command, "GDB/MI command produced no result.")
        self._record_history(mi_command, result)
        return result

    def wait_for_stop(self, timeout_s: float) -> GdbMiStopResult:
        with self.lock:
            if self.last_stop_line is not None:
                line = self.last_stop_line
                self.last_stop_line = None
                return stop_result_from_line(line)
            if self.pending_stop is not None:
                return GdbMiStopResult(line="", reason="debugger_error", error_message="Another stop wait is already pending.")
            if self.exited.is_set():
                # The status GDB left with, not a bare "not running". Whether
                # the pipe closed a moment before this wait began or a moment
                # after is a fact about this run's scheduling; what the caller
                # has to be told either way is that the stop it is waiting for
                # will never come because the debugger died, and with what. A
                # reader who sees only "not running" cannot tell a debugger that
                # crashed from one that was never started (#506).
                return GdbMiStopResult(line="", reason="debugger_error", error_message=self._exit_sentence())
            pending_stop: JsonObject = {"event": threading.Event(), "result": None}
            self.pending_stop = pending_stop
        if not pending_stop["event"].wait(timeout=max(0.0, timeout_s)):
            with self.lock:
                if self.pending_stop is pending_stop:
                    self.pending_stop = None
                    return GdbMiStopResult(line="", reason="timeout", timed_out=True)
        result = pending_stop["result"]
        if result is None:
            return GdbMiStopResult(line="", reason="timeout", timed_out=True)
        return result

    def poll_stop(self) -> GdbMiStopResult | None:
        with self.lock:
            if self.pending_stop is not None or self.last_stop_line is None:
                return None
            line = self.last_stop_line
            self.last_stop_line = None
        return stop_result_from_line(line)

    def is_running(self) -> bool:
        return not self.exited.is_set() and self.child.poll() is None

    def close(self, timeout_s: float) -> None:
        if self.is_running():
            self.command("-gdb-exit", min(GDB_EXIT_COMMAND_TIMEOUT_S, max(0.1, timeout_s)))
        with suppress(subprocess.TimeoutExpired):
            self.child.wait(timeout=max(0.1, timeout_s))
        terminate_process_tree(self.child, timeout_s)
        if self.child.poll() is None:
            raise RuntimeError("GDB process remained active after kill.")
        readers = getattr(self, "reader_threads", [])
        for reader in readers:
            if reader.ident is not None:
                reader.join(timeout=timeout_s)
        if any(reader.is_alive() for reader in readers):
            raise RuntimeError("GDB reader threads remained active after process cleanup.")

    def history(self) -> list[JsonObject]:
        with self.lock:
            return [dict(entry) for entry in self.command_history]

    def _command_error(self, mi_command: str, message: str) -> GdbMiCommandResult:
        result = GdbMiCommandResult(result_class="error", line="", error_message=message)
        self._record_history(mi_command, result)
        return result

    def _record_history(self, mi_command: str, result: GdbMiCommandResult) -> None:
        entry: JsonObject = {"command": mi_command, "result_class": result.result_class, "timed_out": result.timed_out}
        if result.error_message:
            entry["error"] = result.error_message
        with self.lock:
            self.command_history.append(entry)

    def _stdout_reader(self) -> None:
        stream = self.child.stdout
        if stream is not None:
            for raw_line in stream:
                self._handle_line(raw_line.rstrip("\r\n"))
        self._handle_exit()

    def _stderr_reader(self) -> None:
        stream = self.child.stderr
        if stream is None:
            return
        for raw_line in stream:
            with self.lock:
                if self.pending is not None:
                    self.pending["records"].append(f"stderr:{raw_line.rstrip()}")

    def _handle_line(self, line: str) -> None:
        with self.lock:
            if self.pending is not None:
                self.pending["records"].append(line)
            if line.startswith(STOP_RECORD_PREFIX):
                if self.pending_stop is not None:
                    self.pending_stop["result"] = stop_result_from_line(line)
                    self.pending_stop["event"].set()
                    self.pending_stop = None
                else:
                    self.last_stop_line = line
                return
            match = RESULT_RECORD_PATTERN.match(line)
            if match is None or self.pending is None or int(match.group(1)) != self.pending["token"]:
                return
            result_class = match.group(2)
            self.pending["result"] = GdbMiCommandResult(
                result_class=result_class,
                line=line,
                records=list(self.pending["records"]),
                error_message=mi_field(line, "msg") if result_class == "error" else None,
            )
            self.pending["event"].set()
            self.pending = None

    def _handle_exit(self) -> None:
        # Reaped before the lock is taken, never under it: the wait is bounded
        # but it is still a wait, and every other user of this transport would
        # queue behind it.
        with suppress(subprocess.TimeoutExpired):
            self.child.wait(timeout=GDB_EXIT_STATUS_WAIT_S)
        with self.lock:
            self.exited.set()
            self.exit_status = self.child.poll()
            sentence = self._exit_sentence()
            if self.pending is not None:
                self.pending["result"] = GdbMiCommandResult(result_class="error", line="", records=list(self.pending["records"]), error_message=sentence)
                self.pending["event"].set()
                self.pending = None
            if self.pending_stop is not None:
                self.pending_stop["result"] = GdbMiStopResult(line="", reason="debugger_error", error_message=sentence)
                self.pending_stop["event"].set()
                self.pending_stop = None

    def _exit_sentence(self) -> str:
        """One sentence for a GDB that is gone, wherever the transport says it."""
        return f"GDB process exited with code {self.exit_status}."


def stop_result_from_line(line: str) -> GdbMiStopResult:
    return GdbMiStopResult(line=line, reason=mi_field(line, "reason") or "unknown")


def mi_string(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r")
    return f'"{escaped}"'


def mi_field(line: str, name: str) -> str | None:
    match = re.search(rf'(?:^|[,{{}}]){re.escape(name)}="((?:\\.|[^"\\])*)"', line)
    if match is None:
        return None
    return unescape_mi_string(match.group(1))


def unescape_mi_string(value: str) -> str:
    replacements = {"n": "\n", "r": "\r", "t": "\t", "\\": "\\", '"': '"'}
    return MI_FIELD_ESCAPE_PATTERN.sub(lambda match: replacements.get(match.group(1), match.group(1)), value)


def parse_gdb_integer(value: str | None) -> int | None:
    if value is None:
        return None
    text = value.strip()
    try:
        return int(text, 16) if text.lower().startswith("0x") else int(text, 10)
    except ValueError:
        return None


def write_intel_hex_file(file_path: Path, start_address: int, data: bytes, *, workspace: str | Path) -> None:
    """Write a symbol dump as Intel HEX inside ``workspace``.

    ``workspace`` is required rather than defaulted: this is the one write
    primitive an agent aims at a path of its own choosing, and a caller that
    forgets the argument would silently drop the only containment check the
    write itself performs."""
    lines: list[str] = []
    upper_address: int | None = None
    for offset in range(0, len(data), INTEL_HEX_BYTES_PER_RECORD):
        absolute = start_address + offset
        chunk_upper = (absolute >> 16) & 0xFFFF
        if chunk_upper != upper_address:
            lines.append(intel_hex_record(0, 0x04, bytes([(chunk_upper >> 8) & 0xFF, chunk_upper & 0xFF])))
            upper_address = chunk_upper
        lines.append(intel_hex_record(absolute & 0xFFFF, 0x00, data[offset : offset + INTEL_HEX_BYTES_PER_RECORD]))
    lines.append(INTEL_HEX_EOF_RECORD)
    atomic_write_text(file_path, "\n".join(lines) + "\n", encoding="ascii", workspace=workspace)


def intel_hex_record(address16: int, record_type: int, payload: bytes) -> str:
    record = bytes([len(payload), (address16 >> 8) & 0xFF, address16 & 0xFF, record_type, *payload])
    checksum = (-sum(record)) & 0xFF
    return f":{record.hex().upper()}{checksum:02X}"


def read_intel_hex_file(
    file_path: Path, start_address: int, size_bytes: int, *, workspace: str | None = None,
) -> bytes | None:
    """The bytes an Intel HEX file records for exactly ``[start_address, +size_bytes)``.

    The inverse of ``write_intel_hex_file``, for the backend that has no other
    way to read memory: STM32CubeProgrammer's `-r` uploads into a file and that
    is the whole of its read, so answering a caller with bytes means parsing the
    dump back (#249). Every record carries its own address, so the window is
    taken by address rather than by position, and bytes outside it are ignored:
    a CLI that rounds a read up to a word boundary has still read what was asked
    for.

    ``None`` for anything that is not exactly that window: a malformed record, a
    failed checksum, a record type that could be carrying bytes and is not
    understood, one address written twice with different values, or a hole.
    Never a partial answer, because half of a status word is a different number
    rather than a smaller one, and the caller reports a read that failed.
    """
    if size_bytes <= 0 or start_address < 0:
        return None
    try:
        text = (
            file_path.read_text(encoding="ascii") if workspace is None
            else safe_read_text(file_path, encoding="ascii", workspace=workspace)
        )
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    window = bytearray(size_bytes)
    covered = bytearray(size_bytes)
    base = 0
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parsed = parse_intel_hex_record(line)
        if parsed is None:
            return None
        record_type, offset, payload = parsed
        if record_type == INTEL_HEX_EOF_RECORD_TYPE:
            break
        if record_type in {INTEL_HEX_LINEAR_BASE_RECORD, INTEL_HEX_SEGMENT_BASE_RECORD}:
            if len(payload) != 2:
                return None
            shift = 16 if record_type == INTEL_HEX_LINEAR_BASE_RECORD else 4
            base = int.from_bytes(payload, "big") << shift
        elif record_type == INTEL_HEX_DATA_RECORD:
            for index, value in enumerate(payload):
                position = base + offset + index - start_address
                if not 0 <= position < size_bytes:
                    continue
                if covered[position] and window[position] != value:
                    return None
                window[position] = value
                covered[position] = 1
        elif record_type not in INTEL_HEX_START_ADDRESS_RECORDS:
            return None
    if not all(covered):
        return None
    return bytes(window)


def parse_intel_hex_record(line: str) -> tuple[int, int, bytes] | None:
    """One ``:llaaaatt<data>cc`` record as (type, 16-bit offset, payload), or None.

    The same shape checks the artifact validator makes of an uploaded `.hex`,
    kept here rather than borrowed because this reader needs the fields as well
    as the verdict: the byte count against the record's real length, and the
    checksum, since a record that fails either says nothing about memory."""
    if INTEL_HEX_RECORD_PATTERN.match(line) is None:
        return None
    record = bytes.fromhex(line[1:])
    if len(record) < 5 or len(record) != record[0] + 5 or sum(record) & 0xFF:
        return None
    return record[3], int.from_bytes(record[1:3], "big"), record[4:-1]
