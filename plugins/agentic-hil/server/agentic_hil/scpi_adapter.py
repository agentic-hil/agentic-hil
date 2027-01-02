"""SCPI adapters: signal sources driven through a local program over stdio.

An adapter is declared under ``adapters`` in the authoritative configuration.
It names a program on this machine that speaks SCPI, one command per line on
stdin and one answer per query on stdout, and the instrument behind it. This
module holds all three parts of that:

- The parse of one entry, with the rules the schema cannot state.
- ``ScpiProcess``, the running program: one line out, one line in, every wait
  and every length bounded, and stderr kept apart from the answers.
- ``AdapterService``, the layer behind the ten ``adapter_*`` tools. What a call
  may ask for is decided before the program is contacted. The program is started
  on first use and serves every call until its session ends, and a session ends
  with the output switched off and asked about.

A tool call never reaches the command line and never carries SCPI of its own:
each tool sends the one command it is named for.
"""

from __future__ import annotations

import queue
import re
import secrets
import subprocess
import threading
from collections.abc import Collection, Mapping
from contextlib import suppress
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from decimal import Decimal
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any

from agentic_hil.childenv import PYTHON_INSTALL_ENV, child_environment
from agentic_hil.config import ConfigError
from agentic_hil.contracts import invalid_argument, validate_tool_arguments
from agentic_hil.devices import DeviceError, adapter_device
from agentic_hil.knowledge import (
    permission_denied_fields,
    permission_denied_summary,
    permission_key,
    remediation_fields,
)
from agentic_hil.power_supply import ADAPTER_SERIAL_MIN_LENGTH, NOT_STARTED, adapter_serial, register_idn_serial
from agentic_hil.process import (
    CHILD_REAP_TIMEOUT_S,
    cleanup_registered_processes,
    managed_process_owner,
    spawn_managed_process,
    terminate_process_tree,
)
from agentic_hil.types import (
    READ_FREE_CONFIG_VERSION,
    AdapterConfig,
    AdapterIdentity,
    AdapterLimit,
    AdapterPermissions,
    AgenticHILConfig,
    JsonObject,
    fold_hardware_id,
)

if TYPE_CHECKING:
    from agentic_hil.coordination import HardwareCoordinator, HardwareLease

ADAPTER_TOOLS = (
    "adapter_status",
    "adapter_measure",
    "adapter_select_range",
    "adapter_output",
    "adapter_set_value",
    "adapter_ramp",
    "adapter_inject_fault",
    "adapter_clear_fault",
    "adapter_intermittent",
    "adapter_self_test",
)
# The tools that only read. Declaring the adapter allows them; every other one needs `allow_drive`.
ADAPTER_READ_TOOLS = frozenset({"adapter_status", "adapter_measure"})

# The longest answer that is still one, and what is kept of stderr per call, in bytes.
LINE_LIMIT = 4096
STDERR_LIMIT = 4096
# Answers nobody has asked for yet are kept up to this many, so a program that
# never stops writing cannot fill this process.
REPLY_BACKLOG = 64
# How often the error queue is read after one command before it counts as one that never empties.
ERROR_QUEUE_LIMIT = 32
# Text on stderr arrives through a thread of its own. What was written before the
# last answer is given this long to come through; later text belongs to the next call.
STDERR_GRACE_S = 0.05
EXIT_CODE_WAIT_S = 1.0
READER_JOIN_S = 2.0

DEFAULT_START_TIMEOUT_S = 10.0
DEFAULT_REPLY_TIMEOUT_S = 5.0
DEFAULT_SHUTDOWN_TIMEOUT_S = 5.0
DEFAULT_SELF_TEST_TIMEOUT_S = 30.0

UNCONFIRMED_REASON = "adapter_output_unconfirmed"
AUDIT_REASON = "adapter_report_audit_broken"

# The SCPI header and the unit of each quantity an adapter can be given limits for.
_QUANTITIES = {"voltage": ("VOLT", "V"), "current": ("CURR", "A")}
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,31}")
_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")
_INTEGER = re.compile(r"[+-]?\d{1,10}")
_ERROR_ENTRY = re.compile(r"([+-]?\d{1,10})\s*,\s*(.*)")
# An entry where the answer to another query could stand as well, so its form is
# held to the letter: a code and one quoted text, a quote inside it doubled.
_QUOTED_ENTRY = re.compile(r'([+-]?\d{1,10})\s*,\s*"(?:[^"]|"")*"')
# SCPI writes "not a number" as 9.91E37 and the infinities as 9.9E37 and -9.9E37.
# An instrument that computes in single precision prints them slightly off, and
# nothing of that size is a voltage or a current.
_SCPI_NAN = 9.91e37
_SCPI_INFINITY = 9.9e37
_SCPI_TOLERANCE = 1e-5


# ---------------------------------------------------------------------------
# Reading one entry.


def reject_legacy_adapters(raw: Mapping[str, Any], config_path: str, config_version: int) -> None:
    """A version 1 file may not declare an adapter.

    Declaring one allows reading it, and version 1 gates every read behind a
    grant of its own."""
    if "adapters" not in raw or config_version >= READ_FREE_CONFIG_VERSION:
        return
    raise ConfigError(
        "config_invalid",
        "An adapters section is read only from version 2 on, and this file is read under version 1. Move the file to "
        "a later version first, then declare the adapter.",
        {"field": "adapters", "path": config_path, "config_version": config_version},
    )


def adapter_config(name: str, raw: Mapping[str, Any], config_path: str) -> AdapterConfig:
    """One `adapters` entry, read from a document the schema has accepted. No refusal repeats a serial."""
    prefix = f"adapters.{name}"

    def refused(key: str, rule: str) -> ConfigError:
        return ConfigError("config_invalid", f"`{prefix}.{key}` {rule}", {"field": f"{prefix}.{key}", "path": config_path})

    executable = str(raw["executable"])
    if not Path(executable).is_absolute():
        raise refused("executable", "has to be an absolute path. The program is never looked up on PATH or relative to a directory.")
    identity = raw["identity"]
    names = {key: str(identity[key]).strip() for key in ("manufacturer", "model")}
    for key, text in names.items():
        if not text:
            raise refused(f"identity.{key}", "may not be blank. It is compared with the instrument's own answer.")
    serial_number = adapter_serial(identity["serial_number"])
    if serial_number is None:
        raise refused("identity.serial_number", f"needs at least {ADAPTER_SERIAL_MIN_LENGTH} characters, so that it names one unit.")
    limits: dict[str, AdapterLimit] = {}
    for quantity, bounds in raw["limits"].items():
        lowest, highest = Decimal(str(bounds["min"])), Decimal(str(bounds["max"]))
        if not (lowest.is_finite() and highest.is_finite() and lowest < highest):
            raise refused(f"limits.{quantity}", "needs two finite numbers, `min` below `max`.")
        limits[quantity] = AdapterLimit(min=lowest, max=highest)
    listed: dict[str, tuple[str, ...]] = {}
    for key in ("ranges", "faults"):
        listed[key] = tuple(raw.get(key) or ())
        for index, item in enumerate(listed[key]):
            if _NAME.fullmatch(item) is None:
                raise refused(f"{key}[{index}]", "has to be one SCPI name: letters, digits and _ . + - only, at most 32 characters.")
    permissions = raw.get("permissions") or {}
    return AdapterConfig(
        executable=executable,
        resource_id=str(raw["resource_id"]),
        identity=AdapterIdentity(serial_number=serial_number, **names),
        limits=limits,
        args=tuple(raw.get("args") or ()),
        ranges=listed["ranges"],
        faults=listed["faults"],
        permissions=AdapterPermissions(allow_drive=bool(permissions.get("allow_drive", False))),
        start_timeout_s=float(raw.get("start_timeout_s", DEFAULT_START_TIMEOUT_S)),
        reply_timeout_s=float(raw.get("reply_timeout_s", DEFAULT_REPLY_TIMEOUT_S)),
        shutdown_timeout_s=float(raw.get("shutdown_timeout_s", DEFAULT_SHUTDOWN_TIMEOUT_S)),
        self_test_timeout_s=float(raw.get("self_test_timeout_s", DEFAULT_SELF_TEST_TIMEOUT_S)),
    )


def validate_adapter_resources(adapters: Mapping[str, AdapterConfig], others: Mapping[str, Mapping[str, Any]], config_path: str) -> None:
    """Each adapter has a lock name and an instrument of its own, and no lock name gives away a serial.

    `others` holds the sections whose entries carry a `resource_id` too. Runs
    before every generic check that could repeat a `resource_id`, and repeats
    none itself."""
    taken = [(f"{section}.{name}", entry.resource_id) for section, entries in others.items() for name, entry in entries.items() if entry.resource_id]
    taken += [(f"adapters.{name}", entry.resource_id) for name, entry in adapters.items()]
    for name, adapter in adapters.items():
        field = f"adapters.{name}.resource_id"
        for owner, entry in adapters.items():
            if entry.identity.serial_number.casefold() in adapter.resource_id.casefold():
                raise ConfigError(
                    "config_invalid",
                    f"`{field}` contains the serial number held in `adapters.{owner}.identity.serial_number`. A "
                    "resource_id is printed wherever locks are, so it has to be a name that gives no serial away.",
                    {"field": field, "path": config_path, "secret_field": f"adapters.{owner}.identity.serial_number"},
                )
        for other, resource_id in taken:
            if other != f"adapters.{name}" and fold_hardware_id(resource_id) == fold_hardware_id(adapter.resource_id):
                raise ConfigError(
                    "config_invalid",
                    f"`{field}` is also the resource_id of `{other}`, in this or another case. An adapter has a lock "
                    "of its own, shared with no other entry.",
                    {"field": field, "path": config_path, "other_entry": other},
                )
    # Two entries for one unit would be two locks and two sets of limits on it.
    named: dict[tuple[str, ...], str] = {}
    for name, adapter in adapters.items():
        identity = adapter.identity
        unit = tuple(text.casefold() for text in (identity.manufacturer, identity.model, identity.serial_number))
        owner = named.setdefault(unit, name)
        if owner != name:
            raise ConfigError(
                "config_invalid",
                f"`adapters.{name}.identity` names the same instrument as `adapters.{owner}.identity`. One instrument "
                "has one entry, so that one lock and one set of limits hold for it.",
                {"field": f"adapters.{name}.identity", "path": config_path, "other_entry": f"adapters.{owner}"},
            )


# ---------------------------------------------------------------------------
# The program.


class AdapterFault(Exception):
    """One way a call on the program went wrong, with what the result says about it."""

    def __init__(self, error_type: str, summary: str, fields: JsonObject | None = None) -> None:
        super().__init__(summary)
        self.error_type = error_type
        self.summary = summary
        self.fields: JsonObject = fields or {}


class ScpiProcess:
    """One running adapter program: a line out, a line in, and its stderr.

    stdout and stderr are each read by a thread of their own, so neither can
    fill up and stop the program, on any host. `in_step` says whether the next
    answer can still be matched to the next query. It is lost for good with the
    first answer that is late, too long, malformed or missing."""

    def __init__(self, entry: AdapterConfig) -> None:
        from agentic_hil.backends.common import invocation

        self.in_step = True
        self._replies: queue.Queue[bytes | None] = queue.Queue()
        self._stderr = bytearray()
        self._stderr_truncated = False
        self._stderr_lock = threading.Lock()
        self.child = spawn_managed_process(
            [*invocation(entry.executable), *entry.args],
            cwd=str(Path(entry.executable).parent),
            env=child_environment(PYTHON_INSTALL_ENV),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self._reply_reader = threading.Thread(target=self._read_replies, args=(self.child.stdout,), name="scpi-adapter-stdout", daemon=True)
        self._stderr_reader = threading.Thread(target=self._read_stderr, args=(self.child.stderr,), name="scpi-adapter-stderr", daemon=True)
        self._reply_reader.start()
        self._stderr_reader.start()

    def _read_replies(self, stream: IO[bytes]) -> None:
        try:
            # Room for the longest answer, its line end and one byte that shows it was longer.
            while raw := stream.readline(LINE_LIMIT + 2):
                whole = raw.endswith(b"\n") or len(raw) > LINE_LIMIT
                if whole and self._replies.qsize() < REPLY_BACKLOG:
                    self._replies.put(raw)
        except (OSError, ValueError):
            pass
        finally:
            self._replies.put(None)
            stream.close()

    def _read_stderr(self, stream: Any) -> None:
        try:
            while chunk := stream.read1(65536):
                with self._stderr_lock:
                    room = STDERR_LIMIT - len(self._stderr)
                    self._stderr += chunk[:room]
                    self._stderr_truncated = self._stderr_truncated or len(chunk) > room
        except (OSError, ValueError):
            pass
        finally:
            stream.close()

    def take_stderr(self) -> tuple[str, bool]:
        """What came on stderr since the last time, and whether it was cut. Never read as an answer."""
        self._stderr_reader.join(STDERR_GRACE_S)
        with self._stderr_lock:
            text, truncated = bytes(self._stderr).decode("utf-8", "replace").strip(), self._stderr_truncated
            self._stderr.clear()
            self._stderr_truncated = False
        return text, truncated

    def send(self, command: str, *following: str) -> None:
        """Write one command, unless a line is waiting already: nobody asked for that one, so the answers are out of step."""
        if not self._replies.empty():
            waiting = self._replies.queue[0]
            if waiting is None:
                raise self._exited(command)
            raise self.malformed(command, "wrote a line nothing had asked for before the next command", waiting.decode("ascii", "backslashreplace"))
        self.write(command, *following)

    def write(self, command: str, *following: str) -> None:
        """Write one command, and what belongs right behind it, whatever is waiting on stdout."""
        stdin = self.child.stdin
        assert stdin is not None
        try:
            stdin.write("".join(f"{line}\n" for line in (command, *following)).encode("ascii"))
            stdin.flush()
        except (OSError, ValueError):
            raise self._exited(command) from None

    def query(self, command: str, timeout_s: float) -> str:
        """Write one query and read the one line that answers it."""
        self.send(command)
        return self._line(command, timeout_s)

    def ask(self, command: str, timeout_s: float, queue_timeout_s: float) -> tuple[str | None, str]:
        """Write one query with `SYST:ERR?` right behind it: its answer, or None where it was refused, and the queue entry.

        IEEE 488.2 answers a refused query with nothing but an entry on the error
        queue. With the queue asked at once, the next line is the answer or that
        entry, and no refusal has to be told from a hang by waiting. No answer of
        this protocol has the form of an entry: an identity has four fields, and
        the others are single numbers."""
        self.send(command, "SYST:ERR?")
        line = self._line(command, timeout_s)
        entry = _QUOTED_ENTRY.fullmatch(line)
        if entry is None:
            return line, self._line("SYST:ERR?", queue_timeout_s)
        if int(entry[1]) == 0:
            # The answer may still be on its way, so nothing after this could be matched.
            raise self.malformed(command, "neither answered a query nor reported an error for it", line)
        return None, line

    def unread(self) -> str | None:
        """The first line nobody has read, or None. Asked once the program is gone."""
        waiting = [raw for raw in list(self._replies.queue) if raw is not None]
        return waiting[0].decode("ascii", "backslashreplace") if waiting else None

    def _line(self, command: str, timeout_s: float) -> str:
        try:
            raw = self._replies.get(timeout=timeout_s)
        except queue.Empty:
            self.in_step = False
            raise AdapterFault("adapter_timeout", f"The adapter program did not answer `{command}` within {timeout_s:g} s.", {"command": command, "timeout_s": timeout_s}) from None
        if raw is None:
            self._replies.put(None)
            raise self._exited(command)
        line = raw.removesuffix(b"\n").removesuffix(b"\r")
        if len(line) > LINE_LIMIT:
            self.in_step = False
            raise AdapterFault("adapter_reply_oversized", f"The adapter program answered `{command}` with a line longer than {LINE_LIMIT} bytes.", {"command": command, "limit_bytes": LINE_LIMIT})
        try:
            return line.decode("ascii").strip()
        except UnicodeDecodeError:
            raise self.malformed(command, "answered with text that is not ASCII", line.decode("ascii", "backslashreplace")) from None

    def malformed(self, command: str, what: str, line: str) -> AdapterFault:
        self.in_step = False
        return AdapterFault("adapter_reply_malformed", f"The adapter program {what}. Command: `{command}`. Line: '{line.strip()[:200]}'", {"command": command})

    def _exited(self, command: str) -> AdapterFault:
        self.in_step = False
        with suppress(subprocess.TimeoutExpired):
            self.child.wait(timeout=EXIT_CODE_WAIT_S)
        code = self.child.returncode
        how = "closed its stdout" if code is None else f"exited with code {code}"
        return AdapterFault("adapter_process_exited", f"The adapter program {how} before `{command}` was done.", {"command": command, "exit_code": code})

    def finish(self, timeout_s: float) -> tuple[int | None, bool]:
        """Close stdin, give the program `timeout_s` to end, then kill what is left. Its exit code, and whether it was killed."""
        assert self.child.stdin is not None
        with suppress(OSError, ValueError):
            self.child.stdin.close()
        killed = False
        try:
            self.child.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            killed = True
        # Also after a clean exit: whatever the program started ends with it.
        terminate_process_tree(self.child, CHILD_REAP_TIMEOUT_S)
        self._reply_reader.join(READER_JOIN_S)
        self._stderr_reader.join(READER_JOIN_S)
        return self.child.poll(), killed


# ---------------------------------------------------------------------------
# The ten tools.


@dataclass
class AdapterSession:
    """One program that serves the calls on one adapter until something ends it."""

    adapter_id: str
    entry: AdapterConfig
    lease: HardwareLease
    process: ScpiProcess
    # The instrument answered with the configured identity. Nothing else is sent before that.
    identified: bool = False
    # A later check met another unit. Nothing at all is sent to it any more.
    replaced: bool = False
    # What `OUTP?` last answered. None until it has, and after an exchange that proves neither state.
    output_on: bool | None = None
    # This session switched the output on, and it has not read off since.
    switched_on: bool = False
    # A value was set or ramped within the limits since the session began and since the last range.
    value_set: bool = False


@dataclass(frozen=True)
class _Call:
    """One tool call that passed every check that needs no contact."""

    tool: str
    adapter_id: str
    entry: AdapterConfig
    # The one line this call is about. `adapter_status` has none of its own.
    command: str = ""
    # What was asked for, as the result repeats it, and the summary of a success.
    asked: JsonObject = dataclass_field(default_factory=dict)
    done: str = ""
    output: bool | None = None
    release: bool = False
    # A ramp may be answered at its end, so its length is added to the wait.
    duration_s: float = 0.0


@dataclass
class _Exchange:
    """What one call, or one ending, met at the program."""

    faults: list[AdapterFault] = dataclass_field(default_factory=list)
    instrument_errors: list[JsonObject] = dataclass_field(default_factory=list)
    stderr: str = ""
    stderr_truncated: bool = False
    driven: bool = False
    read: JsonObject = dataclass_field(default_factory=dict)
    ending: JsonObject = dataclass_field(default_factory=dict)

    def met(self, kind: str) -> bool:
        return any(fault.error_type == kind for fault in self.faults)


# Which failure a result is named after when a call met several. The others are attached.
_PRECEDENCE = (
    "adapter_start_failed",
    "adapter_process_exited",
    "adapter_timeout",
    "adapter_reply_oversized",
    "adapter_reply_malformed",
    "adapter_identity_mismatch",
    "adapter_output_unconfirmed",
    "adapter_output_on",
    "adapter_no_measurement",
    "adapter_instrument_error",
    "adapter_self_test_failed",
    "adapter_stderr_output",
)


# What an answer that is no measurement stands for, by the `reason` of the result.
_NO_VALUE = {"not_a_number": "a value it could not determine", "overflow": "a value above its range", "negative_overflow": "a value below its range"}


def _plain(value: Decimal) -> str:
    """The number as written in the call, in plain decimals: an instrument need not read an exponent."""
    return format(value, "f")


class AdapterService:
    """The adapter tools, and the sessions they keep.

    A session holds its adapter's lease from before the program is started until
    after the program is gone. It ends on a release, at the end of the run that
    declared the adapter, with this server, and on every failure after which the
    answers can no longer be trusted."""

    def __init__(self, config: AgenticHILConfig, coordinator: HardwareCoordinator) -> None:
        self.config = config
        self.coordinator = coordinator
        self.sessions: dict[str, AdapterSession] = {}
        # Leases held because a session ended without its output confirmed off.
        # They stay with the run the session ended in, and refuse the adapter until it ends.
        self._unconfirmed: dict[str, HardwareLease] = {}
        # The programs carry an owner of their own. A debugger recovery reaps what
        # is left over under this server's marker, and a running program is no
        # leftover: killing it would take the chance to switch its output off.
        self._process_owner = f"scpi-adapter:{secrets.token_hex(16)}"

    def reconfigure(self, config: AgenticHILConfig) -> None:
        # A reload is refused while a lease is open, and every session holds one.
        self.config = config

    def session_leases(self) -> list[HardwareLease]:
        return [session.lease for session in self.sessions.values()]

    def call(self, tool: str, args: JsonObject) -> JsonObject:
        from agentic_hil.report import write_report

        planned = self._plan(tool, args)
        if not isinstance(planned, _Call):
            return write_report(self.config, {**planned, **NOT_STARTED})
        held = self._held(planned)
        if held is not None:
            return write_report(self.config, held)
        session = self.sessions.get(planned.adapter_id)
        if planned.output and (session is None or not session.value_set):
            return write_report(self.config, adapter_value_not_set_refusal(tool, planned.adapter_id))
        if not planned.release:
            return self._contact(planned)
        if session is not None:
            return self._finish(session)
        return write_report(
            self.config,
            {
                "ok": True,
                "tool": tool,
                "adapter_id": planned.adapter_id,
                "was_active": False,
                "output_off_confirmed": None,
                "summary": f"Adapter '{planned.adapter_id}' had no session to end, and nothing was sent.",
                **NOT_STARTED,
            },
        )

    def refusal_before_contact(self, tool: str, args: JsonObject) -> JsonObject | None:
        """The refusal this call would get without any contact, or None. A plan asks it of every step before the first."""
        planned = self._plan(tool, args)
        return None if isinstance(planned, _Call) else {**planned, **NOT_STARTED}

    def end_run(self, declared: Collection[str]) -> list[JsonObject]:
        """End the sessions on the devices a run declared, before the run gives them back. Never raises."""
        endings: list[JsonObject] = []
        for session in list(self.sessions.values()):
            if not set(declared).intersection(session.lease.resources):
                continue
            try:
                endings.append(self._finish(session))
            except Exception as error:
                endings.append(
                    {
                        "ok": False,
                        "tool": "adapter_output",
                        "adapter_id": session.adapter_id,
                        "error_type": "adapter_output_unconfirmed",
                        "summary": f"Ending the session of adapter '{session.adapter_id}' failed, so its output counts as not confirmed off: {error}",
                        "cleanup_required": True,
                        **remediation_fields("adapter_output_unconfirmed"),
                    }
                )
        return endings

    def close(self) -> None:
        """End every session. An output that is not confirmed off stays with its lease; only a program that cannot be ended raises."""
        errors: list[Exception] = []
        for session in list(self.sessions.values()):
            try:
                self._finish(session)
            except Exception as error:
                errors.append(error)
        errors += [RuntimeError(error) for error in cleanup_registered_processes(owner_marker=self._process_owner)]
        if errors:
            raise RuntimeError("SCPI adapter cleanup failed: " + "; ".join(str(error) for error in errors)) from errors[0]

    # -- before contact -----------------------------------------------------

    def _plan(self, tool: str, args: JsonObject) -> _Call | JsonObject:
        """Every check that needs no contact, in order: the call to make, or the refusal."""
        invalid = validate_tool_arguments(tool, args)
        if invalid is not None:
            return invalid
        adapter_id = str(args.get("adapter_id", ""))
        try:
            entry = adapter_device(self.config, adapter_id).adapter
        except DeviceError as error:
            return {"tool": tool, **error.result}
        if args.get("release") is True:
            if args.get("on") is not False:
                return invalid_argument(tool, "release", "const", "`release` switches the output off and ends the session, so it goes with `on: false` only.")
            return _Call(tool, adapter_id, entry, release=True)
        if tool not in ADAPTER_READ_TOOLS and not entry.permissions.allow_drive:
            return adapter_drive_denied_refusal(tool, adapter_id)
        where = f"adapter '{adapter_id}'"
        if tool == "adapter_status":
            return _Call(tool, adapter_id, entry, done=f"Read {where}: its identity is the configured one, and nothing was changed.")
        if tool == "adapter_self_test":
            return _Call(tool, adapter_id, entry, command="*TST?", done=f"The self-test of {where} passed.")
        if tool == "adapter_output":
            on = args["on"]
            state = "ON" if on else "OFF"
            return _Call(tool, adapter_id, entry, command=f"OUTP {state}", output=on, done=f"Switched the output of {where} {state.lower()}, and it reads back {state.lower()}.")
        if tool == "adapter_select_range":
            name = args["range"]
            if name not in entry.ranges:
                return adapter_unsupported_refusal(tool, adapter_id, name, "range", entry.ranges)
            return _Call(tool, adapter_id, entry, command=f"SOUR:RANG {name}", asked={"range": name}, done=f"Selected range {name} on {where}.")
        if tool in ("adapter_inject_fault", "adapter_clear_fault", "adapter_intermittent"):
            return self._plan_fault(tool, adapter_id, entry, args)
        return self._plan_quantity(tool, adapter_id, entry, args)

    def _plan_fault(self, tool: str, adapter_id: str, entry: AdapterConfig, args: JsonObject) -> _Call | JsonObject:
        where = f"adapter '{adapter_id}'"
        if not entry.faults:
            return adapter_unsupported_refusal(tool, adapter_id, "faults", "fault", entry.faults)
        if tool == "adapter_clear_fault":
            return _Call(tool, adapter_id, entry, command="SOUR:FAULT:CLE", done=f"Cleared the fault on {where}.")
        if tool == "adapter_inject_fault":
            name = args["fault"]
            if name not in entry.faults:
                return adapter_unsupported_refusal(tool, adapter_id, name, "fault", entry.faults)
            return _Call(tool, adapter_id, entry, command=f"SOUR:FAULT {name}", asked={"fault": name}, done=f"Injected fault {name} on {where}.")
        period_ms, seed = int(args["period_ms"]), int(args["seed"])
        duty = _plain(Decimal(str(args["duty"])))
        return _Call(
            tool, adapter_id, entry, command=f"SOUR:FAULT:INT {period_ms},{duty},{seed}",
            asked={"period_ms": period_ms, "duty": duty, "seed": seed},
            done=f"Started an intermittent fault on {where}: period {period_ms} ms, duty {duty}, seed {seed}.",
        )

    def _plan_quantity(self, tool: str, adapter_id: str, entry: AdapterConfig, args: JsonObject) -> _Call | JsonObject:
        where = f"adapter '{adapter_id}'"
        quantity = args["quantity"]
        limit = entry.limits.get(quantity)
        if limit is None:
            return adapter_unsupported_refusal(tool, adapter_id, quantity, "quantity", tuple(entry.limits))
        header, unit = _QUANTITIES[quantity]
        if tool == "adapter_measure":
            return _Call(tool, adapter_id, entry, command=f"MEAS:{header}?", asked={"quantity": quantity, "unit": unit}, done=f"Measured the {quantity} at {where}.")
        # Both ends of a ramp are held to the limits. Everything between them lies inside then.
        asked = {name: Decimal(str(args[name])) for name in ("value", "start", "target") if name in args}
        for value in asked.values():
            if not limit.min <= value <= limit.max:
                return adapter_limit_exceeded_refusal(tool, adapter_id, quantity, value, limit.min if value < limit.min else limit.max)
        if tool == "adapter_set_value":
            value = asked["value"]
            return _Call(
                tool, adapter_id, entry, command=f"SOUR:{header} {_plain(value)}",
                asked={"quantity": quantity, "unit": unit, "requested_value": str(value)}, done=f"Set the {quantity} of {where} to {value} {unit}.",
            )
        start, target, duration_ms = asked["start"], asked["target"], int(args["duration_ms"])
        return _Call(
            tool, adapter_id, entry, command=f"SOUR:RAMP {header},{_plain(start)},{_plain(target)},{duration_ms}",
            asked={"quantity": quantity, "unit": unit, "start": str(start), "target": str(target), "duration_ms": duration_ms},
            done=f"Started a {quantity} ramp on {where} from {start} {unit} to {target} {unit} in {duration_ms} ms.",
            duration_s=duration_ms / 1000,
        )

    def _held(self, call: _Call) -> JsonObject | None:
        """The refusal of an adapter whose last session ended without its output confirmed off, while that incident lasts."""
        lease = self._unconfirmed.get(call.adapter_id)
        if lease is None:
            return None
        if not (lease.valid and lease.status()["quarantined"]):
            del self._unconfirmed[call.adapter_id]
            return None
        return {
            "ok": False,
            "tool": call.tool,
            "adapter_id": call.adapter_id,
            "error_type": "resource_quarantined",
            "summary": f"Adapter '{call.adapter_id}' is held: its last session ended without its output confirmed off. Nothing was sent.",
            "was_active": False,
            "output_off_confirmed": False,
            "resources": list(lease.resources),
            "cleanup_required": True,
            "quarantined": True,
            "cleanup_reasons": lease.cleanup_reasons(),
            "quarantine_id": lease.quarantine_id,
            "retry_safe": False,
            **remediation_fields("resource_quarantined"),
            **NOT_STARTED,
        }

    # -- contact --------------------------------------------------------------

    def _contact(self, call: _Call) -> JsonObject:
        from agentic_hil.coordination import CoordinationError
        from agentic_hil.report import write_report

        session = self.sessions.get(call.adapter_id)
        if session is not None:
            lease = session.lease
        else:
            try:
                lease = self.coordinator.acquire(adapter_device(self.config, call.adapter_id))
            except CoordinationError as error:
                return write_report(self.config, {"tool": call.tool, "adapter_id": call.adapter_id, **error.result, **NOT_STARTED})
        exchange = _Exchange()
        try:
            try:
                if session is None:
                    session = self._start(call, lease)
                    # Alone on the line: another unit gets no second command, not even a harmless one.
                    self._match_identity(session, session.process.query("*IDN?", call.entry.start_timeout_s))
                    session.identified = True
                    self._empty_queue(session, exchange)
                # An entry that was waiting at the start belongs to no command of
                # this server. The call reports it and leaves its own command
                # unsent, unless that command switches the output off.
                if not exchange.instrument_errors or call.output is False:
                    self._converse(session, call, exchange)
            except AdapterFault as fault:
                # A fault that is raised is one the session does not outlive.
                exchange.faults.append(fault)
                if session is not None:
                    self._end(session, exchange)
            else:
                exchange.stderr, exchange.stderr_truncated = session.process.take_stderr()
        except BaseException:
            self._abandon(call.adapter_id, lease)
            raise
        result = self._describe(call.tool, call.adapter_id, exchange, call.asked, call.done)
        if exchange.driven and call.tool in ("adapter_select_range", "adapter_set_value", "adapter_ramp"):
            session.value_set = result["ok"] and call.tool != "adapter_select_range"
        return self._commit(lease, call.adapter_id, result)

    def _start(self, call: _Call, lease: HardwareLease) -> AdapterSession:
        try:
            with managed_process_owner(self._process_owner):
                process = ScpiProcess(call.entry)
        except (OSError, RuntimeError, ValueError) as error:
            raise AdapterFault("adapter_start_failed", f"The program of adapter '{call.adapter_id}' could not be started: {error}") from error
        session = AdapterSession(call.adapter_id, call.entry, lease, process)
        self.sessions[call.adapter_id] = session
        return session

    def _converse(self, session: AdapterSession, call: _Call, exchange: _Exchange) -> None:
        """Send what the call is about and read everything that answers it."""
        process, timeout_s = session.process, call.entry.reply_timeout_s
        if call.tool == "adapter_status":
            identity = self._ask(session, exchange, "*IDN?")
            exchange.read["instrument"] = None if identity is None else self._match_identity(session, identity)
            exchange.read["output_on"] = self._read_output(session, exchange)
            return
        if call.tool == "adapter_measure":
            self._measure(session, call, exchange)
            return
        if call.tool == "adapter_self_test":
            self._self_test(session, call, exchange)
            return
        if call.output is not False and not self._may_drive(session, exchange):
            return
        exchange.driven = True
        # Until `OUTP?` says otherwise, an output told to switch may be in either state.
        if call.output is not None:
            session.output_on = None
            session.switched_on = session.switched_on or call.output
        process.send(call.command)
        self._empty_queue(session, exchange, timeout_s + call.duration_s)
        if call.output is None:
            return
        state = exchange.read["output_on"] = self._read_output(session, exchange)
        if state is call.output:
            return
        if call.output:
            # Without a state there is an entry of the error queue, and the call fails with that.
            if state is False:
                exchange.faults.append(AdapterFault("adapter_output_unconfirmed", f"The output of adapter '{call.adapter_id}' was told to switch on and reads back off."))
            return
        # An output that is not known to have gone off is not left behind an open session.
        read_back = "reads back on" if state else "its state could not be read back"
        raise AdapterFault("adapter_output_unconfirmed", f"The output of adapter '{call.adapter_id}' was told to switch off and {read_back}.")

    def _may_drive(self, session: AdapterSession, exchange: _Exchange) -> bool:
        """Whether a call may change the signal: not while the output is on without this session having switched it on.

        An earlier session may have ended without its output confirmed off, in
        this server or in another process. The instrument is the one place that
        knows, so it is asked before the first change, and a state that could
        not be read fails the call with the entry the instrument gave for it."""
        if session.output_on is None or (session.output_on and not session.switched_on):
            self._read_output(session, exchange)
        if session.output_on is None:
            return False
        if session.output_on and not session.switched_on:
            exchange.faults.append(
                AdapterFault(
                    "adapter_output_on",
                    f"The output of adapter '{session.adapter_id}' is on, and this session did not switch it on. Nothing was changed. Switch it off first.",
                    dict(NOT_STARTED),
                )
            )
            return False
        return True

    def _measure(self, session: AdapterSession, call: _Call, exchange: _Exchange) -> None:
        answer = self._ask(session, exchange, call.command)
        if answer is None:
            return
        # As a float also where the exponent is beyond one: the result is infinite then, and no measurement either.
        value = float(answer) if _NUMBER.fullmatch(answer) else float("nan")
        if value != value and answer.upper() != "NAN":
            raise session.process.malformed(call.command, "answered with something that is not a number", answer)
        if abs(value) < _SCPI_INFINITY * (1 - _SCPI_TOLERANCE):
            exchange.read["value"] = value
            return
        overflow = value == value and abs(value - _SCPI_NAN) > _SCPI_NAN * _SCPI_TOLERANCE
        reason = "not_a_number" if not overflow else "overflow" if value > 0 else "negative_overflow"
        exchange.faults.append(
            AdapterFault("adapter_no_measurement", f"Adapter '{call.adapter_id}' has no measurement: it answered `{call.command}` with {answer[:64]}, which stands for {_NO_VALUE[reason]}.", {"reason": reason})
        )

    def _self_test(self, session: AdapterSession, call: _Call, exchange: _Exchange) -> None:
        # Read each time: a self-test may drive the terminal, and somebody may have switched at the instrument.
        state = self._read_output(session, exchange)
        if state is None:
            return
        if state:
            exchange.faults.append(
                AdapterFault("adapter_output_on", f"The output of adapter '{call.adapter_id}' is on, so its self-test was not started. Switch it off first.", dict(NOT_STARTED))
            )
            return
        exchange.driven = True
        # What a self-test does to the output is the instrument's own affair, so the state is read again before the next change.
        session.output_on = None
        answer = self._ask(session, exchange, call.command, call.entry.self_test_timeout_s)
        if answer is None:
            return
        if _INTEGER.fullmatch(answer) is None:
            raise session.process.malformed(call.command, "answered with something that is not an integer", answer)
        code = exchange.read["self_test_code"] = int(answer)
        if code != 0:
            exchange.faults.append(AdapterFault("adapter_self_test_failed", f"The self-test of adapter '{call.adapter_id}' failed with code {code}."))

    def _ask(self, session: AdapterSession, exchange: _Exchange, command: str, timeout_s: float | None = None) -> str | None:
        """Ask one query and empty the error queue behind it. None when the instrument refused the query."""
        reply_timeout_s = session.entry.reply_timeout_s
        answer, entry = session.process.ask(command, reply_timeout_s if timeout_s is None else timeout_s, reply_timeout_s)
        known = len(exchange.instrument_errors)
        self._empty_queue(session, exchange, entry=entry)
        if answer is None:
            reason = exchange.instrument_errors[known]
            exchange.faults.append(
                AdapterFault(
                    "adapter_instrument_error",
                    f"The instrument behind adapter '{session.adapter_id}' refused `{command}` with error {reason['code']}: {reason['text']}",
                    {"refused_query": command},
                )
            )
        return answer

    def _match_identity(self, session: AdapterSession, answer: str) -> JsonObject:
        """What the answer to `*IDN?` names. Raises unless it is the configured unit."""
        process = session.process
        fields = [part.strip() for part in answer.split(",")]
        if len(fields) != 4:
            # The line is not repeated: a serial in it may be one nobody has registered.
            raise process.malformed("*IDN?", f"answered with {len(fields)} comma-separated field(s), and an identity has four", "not shown, it may hold a serial number")
        manufacturer, model, serial, firmware = fields
        expected = session.entry.identity
        if (manufacturer, model, serial) == (expected.manufacturer, expected.model, expected.serial_number):
            return {"manufacturer": manufacturer, "model": model, "firmware": firmware}
        # Registered before anything repeats it, so it is masked like the configured one.
        reported = adapter_serial(serial)
        register_idn_serial(reported)
        session.replaced = True
        different = [name for name, matches in (
            ("manufacturer", manufacturer == expected.manufacturer),
            ("model", model == expected.model),
            ("serial number", serial == expected.serial_number),
        ) if not matches]  # fmt: skip
        raise AdapterFault(
            "adapter_identity_mismatch",
            f"The instrument behind adapter '{session.adapter_id}' is not the configured one: its {' and '.join(different)} differ. Nothing was set or switched on it.",
            {"differs": different, "reported_identity": {"manufacturer": manufacturer, "model": model, "serial_number": reported, "firmware": firmware}},
        )

    def _empty_queue(self, session: AdapterSession, exchange: _Exchange, first_timeout_s: float | None = None, *, entry: str | None = None) -> None:
        """Read the error queue until it answers 0, and keep every entry before that. `entry` is a first one already read."""
        process, timeout_s = session.process, session.entry.reply_timeout_s
        for position in range(ERROR_QUEUE_LIMIT):
            first = position == 0
            answer = entry if first and entry is not None else process.query("SYST:ERR?", first_timeout_s if first and first_timeout_s is not None else timeout_s)
            parts = _ERROR_ENTRY.fullmatch(answer)
            if parts is None:
                raise process.malformed("SYST:ERR?", 'answered with something that is not `<code>,"<text>"`', answer)
            code, text = int(parts[1]), parts[2].strip()
            if code == 0:
                return
            if len(text) >= 2 and text[0] == text[-1] == '"':
                text = text[1:-1].replace('""', '"')
            exchange.instrument_errors.append({"code": code, "text": text})
        raise AdapterFault(
            "adapter_instrument_error",
            f"The error queue of adapter '{session.adapter_id}' still had entries after {ERROR_QUEUE_LIMIT} reads, so it was given up.",
        )

    def _read_output(self, session: AdapterSession, exchange: _Exchange) -> bool | None:
        """The output state by the instrument's own answer, or None where the exchange proves neither.

        An answer with an entry behind it proves nothing: a line left over from
        before in front of a refused query looks exactly like that."""
        known = len(exchange.instrument_errors)
        session.output_on = None
        answer = self._ask(session, exchange, "OUTP?")
        if answer is not None and answer not in ("0", "1"):
            raise session.process.malformed("OUTP?", "answered with neither 0 nor 1", answer)
        if answer is not None and len(exchange.instrument_errors) == known:
            session.output_on = answer == "1"
            session.switched_on = session.switched_on and session.output_on
        return session.output_on

    # -- ending ---------------------------------------------------------------

    def _finish(self, session: AdapterSession) -> JsonObject:
        """End a session for its own sake: a release, the end of a run, the end of this server."""
        exchange = _Exchange()
        self._end(session, exchange)
        confirmed = exchange.ending["output_off_confirmed"]
        state = "its output is confirmed off" if confirmed else "this configuration may not drive it, so its output was not touched"
        # A kill after the output was confirmed off takes nothing back, so it is told and does not fail the ending.
        killed = f" The program did not exit within {session.entry.shutdown_timeout_s:g} s of its stdin closing and was killed." if exchange.ending["killed"] else ""
        done = f"Ended the session of adapter '{session.adapter_id}': {state}.{killed}"
        result = self._describe("adapter_output", session.adapter_id, exchange, {"was_active": True}, done, ending=True)
        return self._commit(session.lease, session.adapter_id, result)

    def _end(self, session: AdapterSession, exchange: _Exchange) -> None:
        """Switch the output off, ask whether it is, and let the program go. The lease is quarantined when it is not known to be off."""
        self.sessions.pop(session.adapter_id, None)
        off = self._switch_off(session, exchange)
        try:
            exit_code, killed = session.process.finish(session.entry.shutdown_timeout_s)
        except BaseException as error:
            session.lease.quarantine("process_reap_unconfirmed", error)
            self._unconfirmed[session.adapter_id] = session.lease
            raise
        unread = session.process.unread()
        if off and unread is not None:
            # One line too many, so an answer before it may have belonged to another question.
            off = False
            exchange.faults.append(session.process.malformed("OUTP?", "wrote a line nothing had asked for by the end of the session", unread))
        exchange.stderr, exchange.stderr_truncated = session.process.take_stderr()
        exchange.ending = {"output_off_confirmed": off, "exit_code": exit_code, "killed": killed}
        if off is not False:
            return
        unconfirmed = f"The output of adapter '{session.adapter_id}' could not be confirmed off. Check the instrument itself."
        if not exchange.met(UNCONFIRMED_REASON):
            exchange.faults.append(AdapterFault("adapter_output_unconfirmed", unconfirmed))
        session.lease.quarantine(UNCONFIRMED_REASON, unconfirmed)
        self._unconfirmed[session.adapter_id] = session.lease

    def _switch_off(self, session: AdapterSession, exchange: _Exchange) -> bool | None:
        """Whether the output is off now, by the instrument's own answer. None where this session could not have driven it."""
        if not session.identified or not session.entry.permissions.allow_drive:
            return None
        if session.replaced:
            return False
        process, in_step = session.process, session.process.in_step
        state: bool | None = None
        try:
            # Sent in any case, whatever the program has written meanwhile.
            process.write("OUTP OFF")
            # Once no answer can be matched to a question any more, none is asked.
            if in_step:
                self._empty_queue(session, exchange)
                state = self._read_output(session, exchange)
        except AdapterFault as fault:
            if not exchange.met(fault.error_type):
                exchange.faults.append(fault)
        return state is False

    def _abandon(self, adapter_id: str, lease: HardwareLease) -> None:
        """End what an unexpected exception interrupted, so no program is left with its output on."""
        session = self.sessions.get(adapter_id)
        if session is not None:
            session.process.in_step = False
            with suppress(Exception):
                self._end(session, _Exchange())
        if not lease.status()["quarantined"]:
            lease.release()

    # -- the result -----------------------------------------------------------

    def _describe(self, tool: str, adapter_id: str, exchange: _Exchange, asked: JsonObject, done: str, *, ending: bool = False) -> JsonObject:
        """What the call answers: a success, or the first failure with every other one beside it."""
        faults = list(exchange.faults)
        if exchange.instrument_errors and not exchange.met("adapter_instrument_error"):
            first = exchange.instrument_errors[0]
            faults.append(AdapterFault("adapter_instrument_error", f"The instrument behind adapter '{adapter_id}' reported error {first['code']}: {first['text']}"))
        if exchange.stderr:
            faults.append(AdapterFault("adapter_stderr_output", f"The program of adapter '{adapter_id}' wrote to stderr: {exchange.stderr.splitlines()[0][:200]}"))
        # An ending is about the output, so an output that is not known to be off is named first.
        faults.sort(key=lambda fault: -1 if ending and fault.error_type == UNCONFIRMED_REASON else _PRECEDENCE.index(fault.error_type))
        result: JsonObject = {"ok": not faults, "tool": tool, "adapter_id": adapter_id, **asked, **exchange.read, **exchange.ending, "summary": done}
        if exchange.driven:
            result.update({"side_effect_committed": True, "side_effect_status": "unknown" if faults else "committed"})
        if exchange.instrument_errors:
            result["instrument_errors"] = exchange.instrument_errors
        if exchange.stderr:
            result.update({"stderr": exchange.stderr, "stderr_truncated": exchange.stderr_truncated})
        if not faults:
            return result
        # A reading beside a failure is not a measurement.
        result.pop("value", None)
        for fault in reversed(faults):
            result.update({key: value for key, value in fault.fields.items() if key not in exchange.ending})
        fault = faults[0]
        result.update({"error_type": fault.error_type, "summary": fault.summary, "retry_safe": False, **remediation_fields(fault.error_type)})
        if len(faults) > 1:
            result["further_errors"] = [{"error_type": fault.error_type, "summary": fault.summary} for fault in faults[1:]]
        return result

    def _commit(self, lease: HardwareLease, adapter_id: str, result: JsonObject) -> JsonObject:
        """Report the call, and give the lease back unless a session or an incident still holds it."""
        from agentic_hil.report import recommit_report_with_status, report_write_failed, write_report

        prepared = {**result, **lease.status()}
        written = write_report(self.config, prepared)
        if report_write_failed(prepared, written):
            return self._audit_broken(lease, adapter_id, written)
        if adapter_id in self.sessions or lease.status()["quarantined"]:
            return written
        if not lease.release():
            return write_report(
                self.config,
                {
                    **written,
                    **lease.status(),
                    "ok": False,
                    "error_type": "resource_quarantined",
                    "cleanup_required": True,
                    "summary": f"The lease of adapter '{adapter_id}' could not be given back.",
                    **remediation_fields("resource_quarantined"),
                },
            )
        return recommit_report_with_status(self.config, written, lease.status())

    def _audit_broken(self, lease: HardwareLease, adapter_id: str, written: JsonObject) -> JsonObject:
        """A call nobody can prove happened. The session ends at once, and the incident stands until it is signed for."""
        from agentic_hil.report import write_report

        lease.quarantine(AUDIT_REASON, audit_broken=True)
        session = self.sessions.get(adapter_id)
        if session is not None:
            exchange = _Exchange()
            self._end(session, exchange)
            written = {**written, **exchange.ending}
        final = write_report(self.config, {**written, **lease.status()})
        self.coordinator.hand_over_to_incident(lease)
        return final


# ---------------------------------------------------------------------------
# The refusals before contact.


def adapter_drive_denied_refusal(tool: str, adapter_id: str) -> JsonObject:
    """A call that changes the signal on an adapter whose grant is closed."""
    key = permission_key("adapters", adapter_id, "allow_drive")
    result: JsonObject = {
        "ok": False,
        "tool": tool,
        "error_type": "permission_denied",
        "summary": permission_denied_summary(f"Driving adapter '{adapter_id}' is not granted by the authoritative configuration.", key),
        "adapter_id": adapter_id,
        "retry_safe": False,
    }
    result.update(permission_denied_fields(key))
    result.update(remediation_fields("permission_denied", permission=key))
    return result


def adapter_unsupported_refusal(tool: str, adapter_id: str, capability: str, kind: str, listed: tuple[str, ...]) -> JsonObject:
    """A range, fault or quantity the adapter's entry does not list."""
    offered = ", ".join(listed) if listed else "none"
    return {
        "ok": False,
        "tool": tool,
        "error_type": "not_supported",
        "status": "unsupported",
        "capability": capability,
        "summary": f"`adapters.{adapter_id}` does not list what `{tool}` was asked for ({capability}), so nothing was sent. Listed for {kind}: {offered}.",
        "adapter_id": adapter_id,
        "supported": list(listed),
        "retry_safe": False,
        **remediation_fields("not_supported", "adapter"),
    }


def adapter_value_not_set_refusal(tool: str, adapter_id: str) -> JsonObject:
    """An output that would connect a value this session has not held to the limits."""
    return {
        "ok": False,
        "tool": tool,
        "error_type": "adapter_value_not_set",
        "summary": (
            f"The output of adapter '{adapter_id}' was not switched on: no value has been set in this session since it "
            "began or since the last range was selected, so the instrument may hold one outside the limits. Nothing was sent."
        ),
        "adapter_id": adapter_id,
        "retry_safe": False,
        **remediation_fields("adapter_value_not_set"),
        **NOT_STARTED,
    }


# What an ending says about the incident and about the next step. At the end of a
# run both belong to the run's result, which is corrected when the incident ends.
_ENDING_ADVICE = ("cleanup_required", "quarantined", "cleanup_reasons", "quarantine_id", "retry_safe", "remediation", "do_not")


def run_endings_result(endings: list[JsonObject]) -> JsonObject:
    """What the endings of a run's adapters add to the result of the run's end: nothing of their own when there were none."""
    from agentic_hil.report import overall_success

    if not endings:
        return {}
    result: JsonObject = {}
    failures = [ending for ending in endings if not overall_success(ending)]
    if failures:
        # An output that may still be on is named before any other failure.
        ending = next((ending for ending in failures if ending.get("error_type") == UNCONFIRMED_REASON), failures[0])
        # An ending that went well and could not be reported carries no type of its own.
        failed = {"error_type": "audit_failed_after_action", **remediation_fields("audit_failed_after_action"), **ending}
        result = {key: failed[key] for key in (*_ENDING_ADVICE, "audit_ok", "audit_error") if key in failed}
        result.update({"ok": False, "error_type": failed["error_type"], "summary": f"The run has ended, but ending adapter '{failed['adapter_id']}' failed: {failed['summary']}"})
    result["adapter_endings"] = [{key: value for key, value in ending.items() if key not in _ENDING_ADVICE} for ending in endings]
    return result


def adapter_limit_exceeded_refusal(tool: str, adapter_id: str, quantity: str, requested: Decimal, limit: Decimal) -> JsonObject:
    """A value outside the owner's range for its quantity."""
    unit = _QUANTITIES[quantity][1]
    side = "below the lowest" if requested < limit else "above the highest"
    return {
        "ok": False,
        "tool": tool,
        "error_type": "adapter_limit_exceeded",
        "summary": f"The requested {quantity} of {requested} {unit} is {side} value allowed on adapter '{adapter_id}', {limit} {unit}. Nothing was sent.",
        "adapter_id": adapter_id,
        "quantity": quantity,
        "requested_value": str(requested),
        "limit": str(limit),
        "unit": unit,
        "retry_safe": False,
        **remediation_fields("adapter_limit_exceeded"),
    }


__all__ = [
    "ADAPTER_READ_TOOLS",
    "ADAPTER_TOOLS",
    "AdapterFault",
    "AdapterService",
    "AdapterSession",
    "ScpiProcess",
    "adapter_config",
    "reject_legacy_adapters",
    "run_endings_result",
    "validate_adapter_resources",
]
