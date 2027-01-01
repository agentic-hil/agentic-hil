from __future__ import annotations

import errno
import hashlib
import json
import os
import secrets
import threading
import time
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import replace
from pathlib import Path

from agentic_hil.bench import (
    BenchMutex,
    DeviceBusyError,
    DeviceWaitStoppedError,
    _LifetimeLock,
    is_physical_resource,
    physical_resources,
    resource_digest,
    utc_now_iso,
)
from agentic_hil.config import (
    ConfigError,
    atomic_write_bytes,
    atomic_write_text,
    bind_debugger,
    derived_state_directory,
    safe_append_text,
    safe_read_bytes,
    safe_read_text,
    secure_remove_file,
)
from agentic_hil.devices import (
    CanDevice,
    DebuggerDevice,
    Device,
    DeviceError,
    DeviceSet,
    UartDevice,
    config_devices,
    declared_keys,
    lock_keys,
)
from agentic_hil.knowledge import attach_quarantine_guidance, recovery_operator_command, remediation_fields
from agentic_hil.power_supply import supply_secrets
from agentic_hil.process import process_creation_time
from agentic_hil.redact import filesystem_error_detail, redact_sensitive, redact_values
from agentic_hil.report import (
    CALL_SCOPED_LEASE_TOOLS,
    CONFIG_IN_FORCE_KEY,
    CONTACT_MARKER_KEY,
    probe_rs_report_resources,
    read_report_state,
    with_job_fields,
)
from agentic_hil.types import AgenticHILConfig, BenchOwnership, JsonObject

LEASE_VERSION = 2
DEBUGGER_DISCOVERY_RESOURCE = "debugger-discovery:all"
# Absolute paths under the environment-derived state_root / config location are
# kept in the on-disk record for incident matching, but never emitted to an
# operator or MCP sink.
_RECORD_OUTPUT_HIDDEN_KEYS = ("config_path", "workspace", "owner_workspace", "owners")
LEASE_RELEASE_RETRY_REASON = "lease_release_unconfirmed"
# A one-shot that only ever reads (probe discovery, probe_target) and whose
# result *names* its abort point before the target: the board is where the last
# effectful call left it, so whatever is unconfirmed is host-side and a read-only
# re-read settles it. flash_firmware and reset_target keep the undifferentiated
# debugger_result_unconfirmed: either may have left the target running, and
# nothing on the host can tell that from the outside.
DEBUGGER_READONLY_RESULT_REASON = "debugger_readonly_result_unconfirmed"
# The same two tools when the result does *not* name its abort point: the read
# may have reached the target, and a read on this bench is not passive: an SWD
# attach halts the core, and a backend killed at its deadline never ran the
# `shutdown` in its own command string. A re-read attests that the probe answers
# and the target is detected; it says nothing about whether the core is halted,
# so it cannot settle this. Only driving the target into a defined state can,
# which is why this sits in the reset set and not in the retryable one.
DEBUGGER_READONLY_TARGET_STATE_REASON = "debugger_readonly_target_state_unconfirmed"
RETRYABLE_CLEANUP_REASONS = frozenset(
    {
        "com_buffer_clear_unconfirmed",
        "debug_backend_cleanup_exception",
        "debug_breakpoint_cleanup_unconfirmed",
        "debug_session_cleanup_unconfirmed",
        "debug_session_result_unconfirmed",
        "debug_target_state_unconfirmed",
        DEBUGGER_READONLY_RESULT_REASON,
        LEASE_RELEASE_RETRY_REASON,
    }
)
# What a verified reset-into-halt settles beyond the set above is enumerated in
# `RECOVERY_ACTION_REASONS`, which every caller that has driven the target into a
# defined state reaches for. Reaching for it is a physical act, so it is gated on
# the bench's recovery.auto_recover policy and on the probe's allow_reset grant.
# The enumeration is deliberate: a reset and a target probe speak only for the
# target, so the UART and CAN cleanup reasons (a handle that may still be open,
# an adapter that may still be on the bus) are not among its members and keep
# needing their own teardown or the operator's route.
# What `status` names when it gives a dead owner's devices back instead of
# quarantining them. A release reason, not a quarantine reason:
# it appears in a status result and in the recovery ledger, and by construction
# never in `cleanup_reasons`, because the incident it would have keyed was never
# opened. It is in the agent-clearable class below all the same: the class is
# the statement "no hardware was contacted under this reason", and an incident
# that somehow carries it is one nothing touched.
DEAD_OWNER_NO_CONTACT_REASON = "released_dead_owner_no_contact"
# Reason classes whose members are provably free of hardware contact, and which
# therefore need no attestation from anybody: not an operator's, and not a
# predicate run against the board. This is the boundary the `hardware_recover`
# tool may clear on its own.
#
# Deliberately narrower than `recoverable_reasons`, and the difference is what
# each kind of recovery actually *does*. Machine recovery is allowed the wider
# set because it earns it: it reaps this owner's leftover processes, re-reads the
# probe through `probe_target`, and under `reset_halt` drives the target into a
# defined state first: every reason in that set is settled by performing
# something. This tool performs nothing. It rewrites lease records and appends a
# ledger line, which is the entire settlement for a reason that names no hardware
# at all, and would be a blind assertion for one that names an unconfirmed board.
# Handing the wider set to a call that runs no predicate would quietly turn "the
# machine can check this" into "nobody needs to check this", and those reasons
# lose nothing by staying out: the automatic path still attempts them, with its
# predicate, on the next hardware call.
NO_CONTACT_RECOVERABLE_REASONS = frozenset({DEAD_OWNER_NO_CONTACT_REASON, LEASE_RELEASE_RETRY_REASON})


# The target-state reasons a reset driven into halt, then a probe re-read,
# settles on top of the retryable and no-contact sets. Each names an unconfirmed
# *target* state (a flash or reset whose landing is unknown, a session start
# that may have halted or partially loaded the core, a debugger call that raised
# before it could reap its child, a shutdown that could not report its own end),
# and driving the MCU into a defined halted state and reading it back is exactly
# the evidence they lack. A dead owner's adopted incident settles the same way
# when what it left unconfirmed is what the reset erased.
#
# Positive and explicit on purpose. The set this replaced admitted every reason
# whose name merely lacked ``audit_broken``, which quietly swept in the UART and
# CAN cleanup reasons (a serial handle that may still be open holding modem
# lines, a CAN adapter that may still be initialised on the bus) that no reset
# or target probe can speak for. Those resources verify their own handle, reader
# thread and adapter teardown, or stay on the operator's route; a reason a
# performed recovery cannot actually settle is not admitted here by default, it
# is added deliberately or it keeps needing a person. A newly named reason left
# out therefore fails closed (one more operator recovery) rather than being
# auto-cleared without the evidence its name asks for.
RECOVERY_ACTION_TARGET_REASONS: frozenset[str] = frozenset(
    {
        "owner_process_exited_without_release",
        "debugger_result_unconfirmed",
        "debugger_call_exception",
        "debug_session_start_unconfirmed",
        "debug_shutdown_reporting_failed",
        DEBUGGER_READONLY_TARGET_STATE_REASON,
    }
)
# Every reason a recovery action that actually ran may settle: the retryable
# cleanup reasons a read-only re-read already answers, the no-contact classes
# that need no predicate at all, and the target-state reasons above that only a
# reset into halt establishes. Kept a superset of ``RETRYABLE_CLEANUP_REASONS``
# so ``_attempt_machine_recovery`` can still read ``reason not in`` it to decide
# whether a reset is even needed. The ``audit_broken`` families are excluded by
# construction (none is a member), and ``retryable_incident`` refuses a broken
# audit before this is ever consulted, so that exclusion is the second of two
# locks on the same door.
RECOVERY_ACTION_REASONS: frozenset[str] = (
    RETRYABLE_CLEANUP_REASONS | NO_CONTACT_RECOVERABLE_REASONS | RECOVERY_ACTION_TARGET_REASONS
)


def probe_resets_target(config: AgenticHILConfig) -> bool:
    """Esptool reaches an ESP32 by resetting it into the ROM bootloader."""
    return config.debugger is not None and config.debugger.type == "esptool"


def recovery_withheld_reason(config: AgenticHILConfig, *, reset_halt: bool) -> str | None:
    """Why the bound debugger cannot perform the requested recovery action."""
    policy = config.recovery.auto_recover
    if policy == "off":
        return "auto_recover_policy_off"
    if not config.probe_allowed():
        return "probe_not_permitted"
    debugger = config.debugger
    if debugger is None:
        return "probe_not_configured"
    if reset_halt:
        if policy != "reset_halt":
            return "auto_recover_policy_readonly"
        if debugger.type == "probe-rs":
            return "reset_halt_unsupported"
        if not debugger.permissions.allow_reset:
            return "allow_reset_missing"
    elif probe_resets_target(config):
        return "probe_resets_target"
    return None


# What a performed recovery action records as its route in the ledger, beside
# the operator's `cli:recover` and the agent's `mcp:hardware_recover`.
RECOVERY_ACTION_VIA = "recovery_action"
# Who a recovery ledger line records as having cleared the incident. Spelled
# exactly as `agentic_hil.configwrite`'s provenance actors rather than imported
# from it (coordination sits below the configuration writer), and a test
# compares the two so the two spellings cannot drift apart. `server` is neither:
# it is the coordination layer's own adoption decision, which no person and no
# agent asked for.
RECOVERY_ACTOR_HUMAN = "human"
RECOVERY_ACTOR_AGENT = "agent"
RECOVERY_ACTOR_SERVER = "server"
# What established the safe state, beside who acted. An operator signature and a
# reason class are different kinds of evidence and a ledger that spelled them the
# same way could not be audited afterwards.
ATTESTATION_OPERATOR = "operator_confirmation"
ATTESTATION_NO_CONTACT_CLASS = "no_contact_reason_class"
# The safe state was established by performing the act the reason named as
# unconfirmed, and a predicate then read it back. Distinct from the operator's
# signature because it attests a narrower thing: that this host drove the target
# into a defined state and saw it, not that anybody looked at the bench.
ATTESTATION_RECOVERY_ACTION = "recovery_action_verified"
# An operator's statement, relayed by the agent that asked them for it in chat.
# Deliberately not spelled the same as `ATTESTATION_OPERATOR`: the operator did
# not sign this line themselves, and the ledger has to keep the difference
# between a person at a command line and a person quoted by a program.
ATTESTATION_OPERATOR_VIA_AGENT = "operator_statement_via_agent"
# Nothing attested anything, and nothing needed to. The incident named a proof
# that comes back on its own at the next contact: a target the next reset and
# probe speak for, a serial handle or a CAN adapter the next open speaks for,
# so it stopped standing when the call that raised it ended. Kept as its own
# attestation rather than folded into one of the four above precisely because it
# is not evidence about a bench: it is the record that a gate was not owed, and
# an audit reading this ledger has to be able to tell that from a state somebody
# or something confirmed.
ATTESTATION_NO_STANDING_STATE = "no_standing_state"
# What names the one family that still stands. Matched as a substring because
# the reason strings spell it per subsystem (`com_audit_broken`,
# `can_report_audit_broken`, `debug_audit_broken`, ...) and the durable record a
# later process adopts carries the string and not the flag that raised it.
AUDIT_BROKEN_MARKER = "audit_broken"
# The fields a lease or quarantine record is matched on. A supply serial is masked
# everywhere else in a record before it is written, but never in these: a path or
# an id that holds a serial by chance is still the one a later process looks its
# own project up by, and a masked copy of it would match nothing.
RECORD_MATCH_KEYS = frozenset({"workspace", "owner_workspace", "config_path", "project_resource", "resources", "owner_marker", "config_sha256", "quarantine_id", "lease_id"})


def _public_record(record: JsonObject | None) -> JsonObject | None:
    if not isinstance(record, dict):
        return record
    # A record another process wrote may still carry a supply serial in clear, so
    # what this one reports from it is masked against every serial it knows.
    redacted = redact_values(redact_sensitive(record), supply_secrets(None))
    assert isinstance(redacted, dict)
    return {key: value for key, value in redacted.items() if key not in _RECORD_OUTPUT_HIDDEN_KEYS}


# What a held device is reported with. `error_class` and `errno` are carried
# because `BenchMutex` answers a lock it could not even open the same way as one
# somebody holds (fail-closed, which is right), and without them an unwritable
# lock directory would read as "another run has the bench" forever.
DEVICE_HOLD_FIELDS = ("resource", "holder", "held_since", "heartbeat_at", "holder_heartbeat_stale", "error_class", "errno")


def _hold_detail(result: JsonObject) -> JsonObject:
    return {field: result[field] for field in DEVICE_HOLD_FIELDS if result.get(field) is not None}


def record_audit_broken(record: JsonObject | None) -> bool:
    """Whether a durable incident record names a damaged evidence chain.

    The one question that decides whether an adopted incident still gates the
    bench. Asked of the record because the flag that raised it lives in the
    memory of a process that is gone: what survives is ``audit_ok: false`` on a
    lease entry and the reason strings beside it, and either answers."""
    if not isinstance(record, dict):
        return False
    leases = record.get("leases")
    if any(isinstance(item, dict) and item.get("audit_ok") is False for item in (leases if isinstance(leases, list) else [])):
        return True
    if record.get("audit_ok") is False:
        return True
    return any(AUDIT_BROKEN_MARKER in reason for reason in _record_cleanup_reasons(record))


# The record states that hold a resource against every other workspace. A
# record in any of them refuses the next acquire from a project that does not
# own it; `released` and an absent state do not, which is what separates a
# workspace that finished from one that stopped.
STANDING_INCIDENT_STATES = frozenset({"cleanup_required", "quarantined", "recovery_pending"})
# The scope under which the error catalogue answers for a refusal raised by
# somebody else's incident. The advice is the opposite of the local one: this
# workspace's `recover` cannot clear it and will say so, so a single unscoped
# entry would send half its readers to a command that answers nothing.
FOREIGN_PROJECT_SCOPE = "foreign_project"
# What a record says the project that wrote it was allowed to settle by itself.
# Written at record time rather than derived at read time, because the deriving
# needs a policy and a probe grant that live in the *owning* workspace's
# configuration, and a reader that substituted its own would answer #534's one
# question out of the wrong file. A record without it is one written by a
# version whose recoverable set is not this one's, and the honest answer there
# is no answer at all.
RECORD_RECOVERABLE_REASONS_KEY = "recoverable_reasons"


def _record_cleanup_reasons(record: JsonObject | None) -> list[str]:
    """Every distinct cleanup reason an incident record carries.

    An adopted incident keeps one top-level ``reason``; a quarantine this owner
    raised keeps one per lease. Both have to reach the operator, because the
    reason is the only field that separates a retryable toolchain fault from an
    unconfirmed physical effect that needs a bench inspection.

    The third shape is the per-resource marker, and it was silently answering
    "no reasons at all". A project record carries its leases under ``leases``,
    where each entry is a ``HardwareLease.status()`` with its ``cleanup_reasons``
    in it; a marker written for one resource by ``_persist_lease`` carries that
    same lease's ``errors`` and ``cleanup_events`` instead, one reason inside
    each entry. Nothing read the marker for its reasons while every incident was
    the reading project's own, because the project record was always there to
    read; the moment another workspace's marker is the only record in hand, an
    empty list is an incident that refuses a bench and declines to say what for.
    """
    if not isinstance(record, dict):
        return []
    reasons: list[str] = []

    def add(reason: object) -> None:
        if isinstance(reason, str) and reason and reason not in reasons:
            reasons.append(reason)

    add(record.get("reason"))
    leases = record.get("leases")
    for lease in leases if isinstance(leases, list) else []:
        if not isinstance(lease, dict):
            continue
        lease_reasons = lease.get("cleanup_reasons")
        for reason in lease_reasons if isinstance(lease_reasons, list) else []:
            add(reason)
    for field in ("errors", "cleanup_events"):
        entries = record.get(field)
        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, dict):
                add(entry.get("reason"))
    return reasons


def record_auto_recoverable(record: JsonObject | None) -> bool | None:
    """Whether the workspace that raised this incident would settle it itself.

    The #534 question, answered off the record and under the foreign project's
    own policy and grants: ``recoverable_reasons`` is what that project's
    configuration permitted at the moment it wrote the record, so comparing the
    incident's reasons against it asks what that bench would do and not what
    this one would. Deriving it from the asking project's configuration would be
    a claim read off the wrong file, and the two need not agree.

    ``None``, never ``False``, where the record names no permitted set: that is
    a record written by a version whose recoverable set is not this one's, and a
    stale claim is worse than no claim. Absent says nobody knows; false says a
    person has to walk to the bench."""
    if not isinstance(record, dict):
        return None
    permitted = record.get(RECORD_RECOVERABLE_REASONS_KEY)
    if not isinstance(permitted, list) or not all(isinstance(item, str) for item in permitted):
        return None
    reasons = _record_cleanup_reasons(record)
    return bool(reasons) and all(reason in permitted for reason in reasons)


def foreign_incident_entry(resource: str, record: JsonObject) -> JsonObject:
    """One standing incident of another workspace, as an operator may read it.

    Everything here is already in the record and none of it names a path: the
    project identity is a digest, and ``_public_record`` strips the workspace and
    the configuration path long before an operator terminal sees a record. The
    honest change carries the digest and nothing more."""
    entry: JsonObject = {
        "resource": resource,
        "state": record.get("state"),
        "quarantine_id": record.get("quarantine_id"),
        "cleanup_reasons": _record_cleanup_reasons(record),
        "project_resource": record.get("project_resource"),
    }
    claim = record_auto_recoverable(record)
    if claim is not None:
        entry["auto_recoverable"] = claim
    return entry


def foreign_incident_next_step(entry: JsonObject) -> str:
    """What the refused caller does next, which is not something it does here.

    The three cases are the whole of #534. An incident the owning workspace's
    policy settles by itself needs somebody to run that workspace and nothing
    else; one that needs a signature needs a person at the bench and the exact
    command; and one whose record cannot say which of the two it is has to say
    so rather than guess. All three end the same way, because a second workspace
    may not settle a neighbour's incident and `recover` here says so."""
    owner = entry.get("project_resource")
    named = f", {owner}," if isinstance(owner, str) and owner else " "
    quarantine_id = entry.get("quarantine_id")
    where = f"This incident belongs to another project on this machine{named} and clears only in the workspace that raised it."
    claim = entry.get("auto_recoverable")
    if claim is True:
        act = (
            "That workspace's own recovery policy permits every reason it names, so any hardware call made there "
            "stands it down on the evidence it reads back and this bench is free again. Nobody has to sign for it."
        )
    elif claim is False:
        act = (
            "It is waiting for an operator's signature at the bench: in that workspace, check what "
            f"`quarantine_guidance` describes and run `{recovery_operator_command(str(quarantine_id) if quarantine_id else None)}`."
        )
    else:
        act = (
            "Whether a hardware call there would settle it or an operator has to sign for it is unknown here: the "
            "record was written by a version that did not name what its policy permitted, and reporting this build's "
            "answer would be reading the claim off the wrong configuration. `agentic-hil lease-status` in that "
            "workspace answers it."
        )
    return f"{where} {act} Nothing in this workspace clears it: `agentic-hil recover` here answers `nothing_to_recover`, by design."


def foreign_incident_sentence(entries: list[JsonObject]) -> str:
    """The sentence that replaces the claim that nothing is standing.

    Two clauses because there are two ways a resource can be held by something
    this project cannot see: a neighbour's incident, and a record this build
    could not read at all. The second is reported rather than dropped: a walk
    that swallowed a corrupt record would answer that the bench is free on
    exactly the state that stops it."""
    parts: list[str] = []
    named = [entry for entry in entries if entry.get("project_resource")]
    unreadable = [entry for entry in entries if entry.get("state") == "unreadable"]
    if named:
        resources = ", ".join(sorted({str(entry.get("resource")) for entry in named}))
        owners = ", ".join(sorted({str(entry.get("project_resource")) for entry in named}))
        parts.append(
            f"Another project on this machine holds an unresolved incident on {resources}: every hardware call from "
            f"here against those resources is refused until the workspace that raised it ({owners}) resolves it."
        )
    if unreadable:
        resources = ", ".join(sorted({str(entry.get("resource")) for entry in unreadable}))
        parts.append(f"The coordination record for {resources} could not be read, so whether it holds this bench is unknown.")
    return " ".join(parts)


def _record_directory_if_present(config: AgenticHILConfig) -> Path | None:
    """The coordination record directory, without creating it.

    A read-only report may not bring the state tree into existence: nothing can
    be standing where nothing was ever written, and `doctor` runs on benches
    whose state root is exactly what is being questioned. Present, it is
    reopened through the same symlink-refusing walk every other caller uses."""
    plain = Path(config.state_root) / "coordination" / "records"
    if not plain.is_dir():
        return None
    return derived_state_directory(config.state_root, "coordination", "records")


def observed_coordination_holds(config: AgenticHILConfig, resources: set[str], project_key: str) -> set[str]:
    """Observe coordination holders without taking locks or settling incidents."""
    starts: dict[int, str | None] = {}

    def owner_is_live(record: JsonObject) -> bool:
        pid = record.get("owner_pid")
        created = record.get("owner_created")
        if type(pid) is not int or pid <= 0 or not isinstance(created, str) or not created:
            return False
        if pid not in starts:
            starts[pid] = process_creation_time(pid)
        return starts[pid] == created

    held: set[str] = set()
    path = Path(config.state_root) / "coordination" / "locks" / f"{resource_digest(project_key)}.holder.json"
    project_holder = _read_project_holder(path)
    if project_holder is not None and owner_is_live(project_holder) and _read_project_holder(path) == project_holder:
        held.add(project_key)

    try:
        directory = _record_directory_if_present(config)
    except (ConfigError, OSError):
        return held
    if directory is None:
        return held

    def read_record(resource: str) -> JsonObject:
        try:
            return _read_record_at(directory / f"{resource_digest(resource)}.json", resource) or {}
        except CoordinationError:
            return {}

    for resource in resources - {project_key}:
        record = read_record(resource)
        if (
            record.get("state") == "active"
            and isinstance(record.get("lease_id"), str)
            and resource in record.get("resources", [])
            and owner_is_live(record)
        ):
            held.add(resource)
    if DEBUGGER_DISCOVERY_RESOURCE in resources and DEBUGGER_DISCOVERY_RESOURCE not in held:
        # A shared claim is recorded in its owner's leases. It cannot replace
        # the in-progress record of another shared claim on the same key.
        project = read_record(project_key)
        if any(owner.get("shared_discovery") is True and owner_is_live(owner) for owner in project.get("owners", {}).values()):
            held.add(DEBUGGER_DISCOVERY_RESOURCE)
    return held


def _read_project_holder(path: Path) -> JsonObject | None:
    try:
        record = json.loads(safe_read_text(path))
    except (ConfigError, OSError, ValueError):
        return None
    if isinstance(record, dict) and isinstance(record.get("token"), str) and record["token"]:
        return record
    return None


class _ProjectLock(_LifetimeLock):
    """Record the short project update independently of job and lease state."""

    def __init__(self, path: Path):
        super().__init__(path)
        self.holder_path = path.with_suffix(".holder.json")
        self.token: str | None = None

    def publish_holder(self, owner_created: str | None) -> None:
        self.token = secrets.token_hex(16)
        record = {"token": self.token, "owner_pid": os.getpid(), "owner_created": owner_created}
        atomic_write_text(self.holder_path, json.dumps(record) + "\n")

    def release(self) -> None:
        try:
            if self.locked and self.token is not None:
                record = _read_project_holder(self.holder_path)
                if record is not None and record["token"] == self.token:
                    try:
                        secure_remove_file(self.holder_path)
                    except (ConfigError, OSError):
                        with suppress(ConfigError, OSError):
                            atomic_write_text(self.holder_path, "{}\n")
        finally:
            self.token = None
            super().release()


def standing_foreign_incidents(config: AgenticHILConfig, project_key: str) -> list[JsonObject]:
    """Every unresolved incident of another workspace on the resources this one declares.

    Defined over exactly the resources `device_holds` already walks, plus the
    debugger discovery pseudo-resource, which is not a device and is where the
    reported incident sat. That is the completion of a behaviour that was
    already half there: `status` answers machine-wide for a live hold through
    `device_holds` and per project for everything else, and the half it did not
    answer is the half that refuses the call.

    No lock of any kind is taken. Records are written atomically, so a read is
    either the old document or the new one, and a report that took the
    coordination locks would contend with the very session whose incident it is
    describing. It is what lets `doctor`, which builds no coordinator, reach the
    same facts.

    Matched on the project digest alone rather than on the fuller
    `_record_matches_project`: the digest is derived from the same two paths,
    and this walk has only the asking configuration to compare with."""
    directory = _record_directory_if_present(config)
    if directory is None:
        return []
    entries: list[JsonObject] = []
    for resource in (DEBUGGER_DISCOVERY_RESOURCE, *config_devices(config).lock_keys):
        path = directory / f"{resource_digest(resource)}.json"
        try:
            record = _read_record_at(path, resource)
        except CoordinationError as error:
            entries.append({"resource": resource, "state": "unreadable", **{key: value for key, value in error.result.items() if key in {"error_type", "summary"}}})
            continue
        if record is None or record.get("state") not in STANDING_INCIDENT_STATES:
            continue
        if record.get("project_resource") == project_key:
            continue
        entries.append(foreign_incident_entry(resource, record))
    return entries


class CoordinationError(RuntimeError):
    def __init__(self, result: JsonObject):
        super().__init__(str(result.get("summary", "Hardware resource coordination failed.")))
        self.result = result


class HardwareLease:
    def __init__(
        self, coordinator: HardwareCoordinator, lease_id: str, resources: list[str],
        locks: list[_LifetimeLock], bench_resources: list[str] | None = None, *, shared_discovery: bool = False,
    ):
        self.coordinator = coordinator
        self.lease_id = lease_id
        self.resources = resources
        self.locks = locks
        self.shared_discovery = shared_discovery
        # Devices whose machine-wide hold this lease took itself, and must give
        # back. Inside a declared run the hold belongs to the run, so this is
        # empty and the run outlives every call it contains.
        self.bench_resources = list(bench_resources or [])
        self.state = "active"
        self.safe_state_confirmed = False
        self.processes_reaped = False
        self.audit_ok = True
        self.errors: list[JsonObject] = []
        # Cleanup reasons recorded without an incident behind them, kept apart
        # from `errors` on purpose: `errors` is what an incident consists of and
        # what the recovery machinery reads, and mixing a recorded event into it
        # would turn a bench with one unconfirmed handle into an incident naming
        # two reasons, which nothing may settle automatically. These survive the
        # release that clears `errors`, because what a call could not confirm is
        # still what its result has to say.
        self.cleanup_events: list[JsonObject] = []
        self.quarantine_id: str | None = None
        self.valid = True

    @property
    def record_resources(self) -> list[str]:
        return [resource for resource in self.resources if not (self.shared_discovery and resource == DEBUGGER_DISCOVERY_RESOURCE)]

    def release(self, *, safe_state_confirmed: bool = True, processes_reaped: bool = True, audit_ok: bool = True) -> bool:
        return self.coordinator.release_lease(
            self,
            safe_state_confirmed=safe_state_confirmed,
            processes_reaped=processes_reaped,
            audit_ok=audit_ok,
        )

    def quarantine(self, reason: str, error: object | None = None, *, audit_broken: bool = False) -> None:
        self.coordinator.quarantine_lease(self, reason, error, audit_broken=audit_broken)

    def record_cleanup_event(self, reason: str, error: object | None = None) -> None:
        """Record what went wrong on the way out, without holding the bench for it.

        The evidence half of ``quarantine`` and nothing else: the same detail is
        recorded, the same reason travels into ``cleanup_reasons`` and from there
        into every result and record this lease writes, and the catalogue keys
        its remediation off it exactly as before. What does not
        happen is the incident: no ``cleanup_required`` state, no quarantine id and
        no gate, because the proof this reason is missing comes back by itself
        at the next open."""
        self.coordinator.record_cleanup_event(self, reason, error)

    def resolve_retryable_cleanup(self, reason: str) -> bool:
        return self.coordinator.resolve_retryable_cleanup(self, reason)

    def cleanup_reasons(self) -> list[str]:
        """Distinct reasons this lease is holding cleanup state, in the order they occurred.

        The incident and nothing else. `reported_cleanup_reasons` is what a
        result and a record carry, and the difference is a recorded event that
        opened no incident."""
        reasons: list[str] = []
        for error in self.errors:
            reason = error.get("reason")
            if isinstance(reason, str) and reason and reason not in reasons:
                reasons.append(reason)
        return reasons

    def reported_cleanup_reasons(self) -> list[str]:
        """Every reason this lease has to name, incident or recorded event."""
        reasons = self.cleanup_reasons()
        for event in self.cleanup_events:
            reason = event.get("reason")
            if isinstance(reason, str) and reason and reason not in reasons:
                reasons.append(reason)
        return reasons

    def status(self) -> JsonObject:
        return {
            "lease_id": self.lease_id,
            "resources": list(self.resources),
            "lease_state": self.state,
            "safe_state_confirmed": self.safe_state_confirmed,
            "processes_reaped": self.processes_reaped,
            "audit_ok": self.audit_ok,
            "cleanup_required": self.state in {"cleanup_required", "quarantined"},
            "quarantined": self.state in {"cleanup_required", "quarantined"},
            # The reason decides whether a caller may retry or an operator has to
            # inspect the bench, so it travels with the lease into the project
            # record and every tool result instead of only into the marker file.
            # Recorded events travel with it too: an open whose teardown could
            # not be confirmed holds nothing, and is still exactly what the next
            # caller needs to read.
            "cleanup_reasons": self.reported_cleanup_reasons(),
            "quarantine_id": self.quarantine_id,
        }


class DetachedHardwareLease:
    """In-memory lease used only by isolated low-level session tests."""

    def __init__(self) -> None:
        self.state = "active"

    def release(self, **_: object) -> bool:
        self.state = "released"
        return True

    def quarantine(self, reason: str, error: object | None = None, *, audit_broken: bool = False) -> None:
        self.state = "cleanup_required"

    def record_cleanup_event(self, reason: str, error: object | None = None) -> None:
        return None

    def resolve_retryable_cleanup(self, reason: str) -> bool:
        return False

    def status(self) -> JsonObject:
        return {
            "lease_state": self.state,
            "cleanup_required": self.state == "cleanup_required",
            "quarantined": self.state == "cleanup_required",
        }


class RecoveryHold:
    """The locks and the bench hold a recovery action keeps on the probe it drives.

    Not a lease: nothing is written for it and no incident can be raised on it,
    because it ends before the recovery that took it returns. What it shares with
    a lease is the exclusivity, since the reset into halt and the re-read are the
    same acts on the same board as the calls that lease it. Given back with
    ``release`` or at the end of a ``with`` block, and before the incident the
    recovery settled is resolved: resolving takes the incident's own locks, and
    the probe can be among them."""

    def __init__(self, coordinator: HardwareCoordinator, locks: list[_LifetimeLock], bench_resources: list[str]):
        self.coordinator = coordinator
        self.locks = locks
        self.bench_resources = bench_resources

    def release(self) -> None:
        self.coordinator.release_recovery_hold(self)

    def __enter__(self) -> RecoveryHold:
        return self

    def __exit__(self, *_: object) -> None:
        self.release()


class HardwareCoordinator:
    def __init__(self, config: AgenticHILConfig, frontend: str = "python"):
        self.config = config
        self.frontend = frontend
        self.owner_marker = secrets.token_hex(32)
        self.owner_started_at = utc_now_iso()
        self.owner_created = process_creation_time(os.getpid())
        self.config_sha256 = lease_config_sha256(config)
        self._state_directories: dict[tuple[str, ...], Path] = {}
        self.ownership = config.bench_ownership or BenchOwnership(
            project_resource(config), str(Path(config.work_dir).resolve()), str(Path(config.config_path).resolve()),
        )
        self.project_key = self.ownership.project_resource
        self.concurrent_bench = config.bench_ownership is not None or config.server is not None
        # For a shared bench this is the owner's lifetime lock. The common
        # project lock is held separately for durable record transitions.
        self.project_lock: _LifetimeLock | None = None
        self._updating_project = False
        # Exclusivity is machine-wide and keyed on the physical device, so it
        # cannot live beside the per-configuration state under state_root; see
        # agentic_hil.bench for where it lives and why.
        self.bench = BenchMutex(frontend=frontend)
        # None while no run is open. A run declares its devices up front, which
        # is what lets the mutex know what to lock and what makes a touch of an
        # undeclared device a refusal rather than a silent widening.
        self.declared_resources: frozenset[str] | None = None
        # The Device objects behind those keys, when the caller declared devices
        # rather than bare resource names. Only for reporting: the lock is on the
        # key, and two entries naming one unit share it.
        self.declared_devices: DeviceSet = DeviceSet()
        # Every name the run took: its declaration, plus the name a device read
        # from the host when the run began (see `UartDevice.lock_keys`). Kept
        # rather than asked again at the end, since the host's answer can change
        # meanwhile, and a run gives back exactly what it took.
        self.run_holds: list[str] = []
        self.run_label: str | None = None
        self.run_started_at: str | None = None
        self.leases: dict[str, HardwareLease] = {}
        self.blocked = False
        # Whether the open incident is one that *stands*. `blocked` says an
        # incident is open and drives the recovery machinery exactly as it always
        # has; this says whether a gate is owed for it, and only a damaged
        # evidence chain owes one. A reset can put a target back and an open can
        # prove a handle, but nothing writes a report that was never written.
        self.audit_incident = False
        # What an inherited incident is held for, kept in memory because the
        # record it came from is about to be rewritten by the lease that took the
        # devices. It travels back into every cleanup-state record this owner
        # writes, so the reason an adopted incident names survives a lease being
        # taken and given back, which is exactly the window a run's teardown
        # reads it in.
        self.adopted_reason: str | None = None
        self.quarantine_id: str | None = None
        self.incident_resources: set[str] = set()
        # Leases of sessions whose handle is closed and whose ledger broke,
        # handed into the standing incident by `hand_over_to_incident`. They
        # hold no lock, and are kept only so the project record goes on naming
        # them, and their broken audit, until the operator signs.
        self.incident_leases: dict[str, HardwareLease] = {}
        self._state = "open"
        self._guard = threading.RLock()

    def reconfigure(self, config: AgenticHILConfig) -> None:
        """Bind this coordinator to a re-read description of the same bench.

        ``project_config_reload_description`` is the only caller, and it is
        refused while anything is held or any incident is open, so this runs
        with no lease, no run and no quarantine, which is what makes replacing
        the config safe rather than a change under a live lock.

        ``config_sha256`` moves with it. It is what a lease record carries and
        what ``recover`` compares to decide whether the operator has to confirm a
        configuration delta before clearing an incident, and that question is
        "was the file the same then as it is now", so it has to name the file
        this coordinator is now describing, exactly as it would after a restart.
        It is recomputed from the digest the reload already took rather than by
        reading the file again: a second read can straddle an edit, and a record
        stamped with a document nobody parsed would answer that question wrong in
        both directions. ``__init__`` derives it the same way, through the same
        ``lease_config_sha256``, so a reload cannot change the answer on its own.

        ``project_key`` is not recomputed because it cannot move: it is derived
        from ``config_path`` and ``work_dir``, and a reload that changed either is
        refused before it gets here.
        """
        with self._guard:
            self.config = config
            self.config_sha256 = lease_config_sha256(config)

    def _state_directory(self, *parts: str) -> Path:
        """Create coordination state only once hardware coordination is used.

        Answering ``initialize`` or ``tools/list`` must not require a writable
        state root, so the directory chain is built on first use.
        """
        directory = self._state_directories.get(parts)
        if directory is None:
            directory = derived_state_directory(self.config.state_root, *parts)
            self._state_directories[parts] = directory
        return directory

    @property
    def root(self) -> Path:
        return self._state_directory("coordination")

    @property
    def lock_directory(self) -> Path:
        return self._state_directory("coordination", "locks")

    @property
    def record_directory(self) -> Path:
        return self._state_directory("coordination", "records")

    @property
    def run_active(self) -> bool:
        return self.declared_resources is not None

    @property
    def incident_stands(self) -> bool:
        """Whether this bench owes a gate right now.

        Every refusal that used to read ``blocked`` reads this instead, and the
        difference between the two is the whole of the rule: an incident is open
        (``blocked``) so the recovery action still runs and the teardown still
        settles it, but it only *stands* while the evidence chain itself is
        damaged. Everything else names a proof that comes back at the next
        contact: the target's, at the next reset and probe; a serial handle's or
        a CAN adapter's, at the next open, which the operating system refuses by
        itself if the handle is really stuck, so holding the bench for it would
        be asking a person to confirm what the next call establishes anyway."""
        return self.blocked and self.audit_incident

    def begin_run(self, resources: Sequence[Device | str] | DeviceSet, *, label: str | None = None, wait_s: float = 0.0, stop_requested: Callable[[], bool] | None = None) -> JsonObject:
        """Lock every declared device for the whole run.

        The lease taken per hardware call is not exclusivity: it is released the
        moment the call ends, so a second session slipping in between two steps
        of a run met no lock at all. The run holds its devices from here until
        end_run, and every call inside it borrows that hold.

        Accepts Device objects or already-derived resource names, one form or the
        other. Devices are the intended form: they carry the hardware identity and
        collapse two config entries naming one unit onto one lock before anything
        is taken. A declaration mixing the two is refused; see below for why.

        ``stop_requested`` lets the wait for a held device be ended by a
        cooperative stop; a wait ended that way is raised as the stopped result
        it is, so the run that asked can write it as its report."""
        with self._guard:
            self._require_open()
            if self.run_active:
                raise CoordinationError({"ok": False, "error_type": "run_already_active", "summary": "A device run is already open on this owner; close it before declaring another.", "declared_devices": sorted(self.declared_resources or ()), "run_label": self.run_label, "run_started_at": self.run_started_at, "retry_safe": False, "side_effect_committed": False, **remediation_fields("run_already_active")})
            if self.incident_stands:
                # A new run is the stimulus class, so it waits. The recovery
                # class does not need a run to reach the board, which is what
                # makes refusing here safe: the way out of the incident is still
                # open, and results gathered across an unresolved one would be
                # results nobody could stand behind afterwards.
                raise CoordinationError(self._quarantined_result(sorted(self.incident_resources), "This bench has an unresolved incident; recover it before declaring a run."))
            given = resources.devices if isinstance(resources, DeviceSet) else tuple(resources)
            objects = [item for item in given if isinstance(item, Device)]
            names = [item for item in given if isinstance(item, str)]
            if objects and names:
                # One form or the other, because only one of them is ever locked.
                # The acquisition below picks its branch on whether any device is
                # present, so a single Device sends the whole declaration down the
                # device branch and the hand-written names are never taken, while
                # `declared` covers both and reports them as held. A declared board
                # that is reported as held and never locked is the one outcome
                # worse than refusing the run, and it is invisible from here: a
                # foreign BenchMutex takes the named board while this run counts it
                # as its own. No caller needs the mixed form: resolve the names to
                # devices, or declare the whole run as names.
                raise CoordinationError(
                    {
                        "ok": False,
                        "error_type": "invalid_argument",
                        "summary": "A run declares devices or already-derived resource names, not both: only the device half of a mixed declaration would be locked, and the named half would be reported as held without ever being taken.",
                        "device_lock_keys": sorted(set(lock_keys(objects))),
                        "declared_resource_names": sorted(set(names)),
                        "retry_safe": False,
                        "side_effect_committed": False,
                    }
                )
            device_set = resources if isinstance(resources, DeviceSet) else DeviceSet.of(objects)
            declared = physical_resources(declared_keys(given))
            # Before the empty check, so a device that resolved to an unlockable
            # key is named as such instead of read as "you declared nothing".
            try:
                device_set.require_lockable()
            except DeviceError as error:
                raise CoordinationError(error.result) from error
            if not declared:
                raise CoordinationError({"ok": False, "error_type": "invalid_argument", "summary": "A run must declare at least one physical device; the declaration is what the mutex locks and what every later call is checked against.", "retry_safe": False, "side_effect_committed": False})
            try:
                # One call for the whole set: the sorted order and the unwind of a
                # partial acquisition both live in BenchMutex.acquire, so a run
                # that fails on its third device has already given back its first
                # two by the time this raises. A declaration made of devices goes
                # through DeviceSet, which additionally refuses a key the mutex
                # would not lock: silently not locking a declared board is the
                # one outcome worse than refusing the run. The branch is total
                # because the mixed form was refused above: a declaration is
                # either all devices, in which case the set is every one of them,
                # or all names, in which case there is no set to take. Either way
                # `held` is the list the mutex was handed, which is what end_run
                # gives back.
                if device_set:
                    held = device_set.acquire(self.bench, wait_s=wait_s, stop_requested=stop_requested)
                else:
                    self.bench.acquire(declared, wait_s=wait_s, stop_requested=stop_requested)
                    held = declared
            except (DeviceBusyError, DeviceWaitStoppedError) as error:
                raise CoordinationError({**error.result, "declared_devices": declared}) from error
            except DeviceError as error:
                raise CoordinationError({**error.result, "declared_devices": declared}) from error
            except ConfigError as error:
                raise CoordinationError({"ok": False, "error_type": error.error_type, "summary": error.summary, **error.details}) from error
            self.declared_resources = frozenset(declared)
            self.declared_devices = device_set
            self.run_holds = held
            self.run_label = label
            self.run_started_at = utc_now_iso()
            self.bench.owner = replace(self.bench.owner, label=label)
            self.bench.heartbeat()
            reclaimed = [detail for detail in (self.bench.reclaimed(resource) for resource in held) if detail is not None]
            result: JsonObject = {
                "ok": True,
                "tool": "bench_run_start",
                "declared_devices": declared,
                "run_label": label,
                "run_started_at": self.run_started_at,
                "owner": self.bench.owner.as_json(),
                "summary": f"{len(declared)} device(s) are held for this run and released when it ends.",
            }
            if device_set:
                result["devices"] = device_set.as_json()
                warnings = device_set.warnings()
                if warnings:
                    result["warnings"] = warnings
            if reclaimed:
                result["reclaimed"] = reclaimed
            return result

    def end_run(self) -> JsonObject:
        with self._guard:
            declared = sorted(self.declared_resources or ())
            held = self.run_holds
            was_active = self.run_active
            self.declared_resources = None
            self.declared_devices = DeviceSet()
            self.run_holds = []
            self.run_label = None
            self.run_started_at = None
            self.bench.owner = replace(self.bench.owner, label=None)
            if held:
                self.bench.release(held)
            result: JsonObject = {"ok": True, "tool": "bench_run_stop", "released_devices": declared, "run_was_active": was_active}
            return {**result, **self.leases_still_open(len(declared))}

    def leases_still_open(self, released: int, sessions: frozenset[str] = frozenset()) -> JsonObject:
        """What is still held once a run has given its devices back, and the summary that says it.

        A lease still open keeps its own hold on its device, so ending a run
        does not pull a board out from under it. Say so rather than letting the
        caller infer a release that did not happen. `released` is how many
        devices the run gave back. `sessions` names the leases a live session
        holds, the only ones that stopping a session frees, so the advice to
        stop sessions goes with those alone. This coordinator cannot tell a
        session's lease from any other; the service holding the sessions can,
        and asks again once its own teardown has run, because that teardown
        can end an incident and give back the lease it held."""
        with self._guard:
            open_leases = sorted(self.leases)
            if not open_leases:
                return {"summary": f"{released} device(s) were released."}
            held = f"The run ended, but {len(open_leases)} lease(s) are still open and keep their devices held"
            by_sessions = len([lease_id for lease_id in open_leases if lease_id in sessions])
            if by_sessions == len(open_leases):
                summary = f"{held}; stop those sessions to free them."
            elif by_sessions:
                summary = f"{held}; {by_sessions} of them belong to live sessions, and stopping those sessions frees their devices."
            else:
                summary = f"{held}."
            return {"open_leases": open_leases, "still_held_devices": sorted(self.bench.held_resources()), "summary": summary}

    def run_status(self) -> JsonObject:
        """What this owner is holding for a run right now.

        An agent that lost track of its own run reads this instead of guessing:
        a run holds its devices until it is closed or the owning process ends,
        and nothing times it out: dropping a board that may be mid-operation is
        the silent failure the mutex exists to prevent."""
        with self._guard:
            declared = sorted(self.declared_resources or ())
            result: JsonObject = {
                "ok": True,
                "tool": "bench_run_status",
                "run_active": self.run_active,
                "declared_devices": declared,
                "run_label": self.run_label,
                "run_started_at": self.run_started_at,
                "owner": self.bench.owner.as_json(),
                "held_devices": sorted(self.bench.held_resources()),
                "summary": (
                    f"A run holds {len(declared)} device(s); they stay held until bench_run_stop or until this process ends."
                    if self.run_active
                    else "No run is open; each hardware call takes and releases its own device."
                ),
            }
            if self.declared_devices:
                result["devices"] = self.declared_devices.as_json()
            return result

    def _undeclared(self, resources: list[str]) -> list[str]:
        """Physical devices this run may not touch.

        A run that reaches past its own declaration is refused rather than
        widened: the declaration is the honest record of what a test touches,
        and the mutex could not have locked what it was never told about."""
        declared = self.declared_resources
        if declared is None:
            return []
        return [resource for resource in resources if is_physical_resource(resource) and resource not in declared]

    def acquire(self, *resources: Device | str, for_recovery: bool = False, exclusive_discovery: bool = False) -> HardwareLease:
        """Take a lease on the named devices for the length of one call.

        Backends hand devices, not derived names: the lock reference belongs in
        one place, and a backend that spelled its own key could disagree with
        the run that declared it.

        ``for_recovery`` is how a call that is the *remedy* for the open incident
        gets a lease at all. Refusing it here was what made an incident a
        padlock: the reset that settles the incident could not take the probe,
        because the incident held it. Exclusivity is untouched (the lease is
        still a lease, so nothing else reaches the board while it runs), and the
        caller carries the authorization, which is the tool class (see
        `tools.recovery_class_tools`) and not a flag anything can set for itself
        on the way past."""
        normalized = sorted(set(resource for resource in lock_keys(resources) if resource))
        if not normalized:
            raise ValueError("At least one physical resource is required.")
        # A run's declaration is checked against the names each device declares
        # and each name folded as it came, not against every name taken below:
        # one of those is read from the host, and a link's node can appear after
        # the run began (see `UartDevice.lock_keys`). The lease still takes them
        # all.
        claimed = sorted({key for key in declared_keys(resources) if key})
        shared_discovery = not exclusive_discovery and self._shares_discovery(normalized)
        with self._guard, self._project_update(normalized):
            self._require_open()
            self.settle_external_recovery()
            undeclared = self._undeclared(claimed)
            if undeclared:
                raise CoordinationError(
                    {
                        "ok": False,
                        "error_type": "undeclared_device",
                        "summary": (
                            "This run did not declare the device it is reaching for, so the access is refused; add it to the "
                            "test description, or to `devices` on `bench_run_start` for a run opened that way, and rerun."
                        ),
                        "undeclared_devices": undeclared,
                        "declared_devices": sorted(self.declared_resources or ()),
                        "run_label": self.run_label,
                        "retry_safe": False,
                        "side_effect_committed": False,
                        **remediation_fields("undeclared_device"),
                    }
                )
            if self.incident_stands and not for_recovery:
                raise CoordinationError(self._quarantined_result(normalized, "Current owner has unresolved cleanup or audit state."))
            if self.concurrent_bench:
                self._settle_bench_owners()
                incident = self._standing_record()
                if incident is not None and not (for_recovery and incident.get("quarantine_id") == self.quarantine_id):
                    raise CoordinationError(self._standing_refusal(incident, normalized))
            acquired_project = False
            if self.project_lock is None:
                owner_key = self._owner_key(self.owner_marker) if self.concurrent_bench else self.project_key
                self.project_lock = self._acquire_lock(owner_key, normalized)
                acquired_project = True
                try:
                    stale = self._read_record(self.project_key)
                except BaseException:
                    self.project_lock.release()
                    self.project_lock = None
                    raise
                if stale is not None and stale.get("state") == "active":
                    # An owner that exited between calls without reaching a board
                    # is released here, on the same evidence and with the same
                    # ledger line the settling status read writes. The read-only
                    # status tool leaves that record to this acquire (#670).
                    finding = self._dead_owner_made_no_contact(stale)
                    released = self._release_dead_owner(finding) if finding is not None else None
                    if released is not None:
                        stale = released
                if stale is not None and stale.get("state") not in {None, "released"}:
                    stale_resources = [item for item in stale.get("resources", []) if isinstance(item, str)] or normalized
                    self._adopt_incident(stale, stale_resources, "owner_process_exited_without_release")
                    if self.incident_stands:
                        stale = {**stale, "version": LEASE_VERSION, "state": "quarantined", "quarantined_at": utc_now_iso(), "reason": "owner_process_exited_without_release", "quarantine_id": self.quarantine_id}
                        self._write_record(self.project_key, stale)
                        self._mark_incident_resources(stale_resources, "owner_process_exited_without_release", expected_project=self.project_key)
                        self.project_lock.release()
                        self.project_lock = None
                        raise CoordinationError(self._quarantined_result(normalized, "Previous owner exited without confirmed cleanup.", ["owner_process_exited_without_release"]))
                    # The previous owner left an incident that does not stand, so
                    # the lease goes through and the marker is not rewritten to
                    # `quarantined`: this lease is about to write its own `active`
                    # record over it. The incident is still adopted in memory, and
                    # that is what makes the recovery action run at this call's
                    # teardown exactly as it does for an incident raised here.
            locks: list[_LifetimeLock] = []
            bench_taken: list[str] = []
            lease: HardwareLease | None = None
            try:
                for resource in normalized:
                    try:
                        lock = self._lock_resource(resource, normalized, shared_discovery)
                    except CoordinationError as error:
                        # #501: a second session on a resource THIS owner already
                        # holds reaches here, because the project lock is already
                        # this owner's and the per-resource lock is the first
                        # collision. That lock cannot name a holder, so the refusal
                        # blamed "another Agentic HIL process" with none named, and
                        # the field that would say the holder is this very owner was
                        # absent on exactly the path where it is true. The device
                        # mutex does know the holder: where this owner's own bench
                        # already holds the resource, answer the way the mutex would,
                        # with the holder and holder_is_this_process. The condition
                        # is this bench's own hold, not merely the same OS process:
                        # two projects sharing one physical resource in one process
                        # must still meet the anonymous resource_busy, and a genuine
                        # cross-process collision (this bench holds nothing) is left
                        # exactly as it was. The cross-process no-run case meets the
                        # project lock first and never reaches this branch.
                        if self.bench.holds(resource):
                            raise CoordinationError({**self.bench.busy_result(resource), "resources": normalized}) from error
                        raise
                    locks.append(lock)
                    stale = self._read_record(resource)
                    if stale is not None and stale.get("state") not in {None, "released"}:
                        if not self._record_matches_project(stale):
                            raise CoordinationError(self._foreign_incident_refusal(resource, stale))
                        stale_resources = [item for item in stale.get("resources", []) if isinstance(item, str)] or [resource]
                        if self.concurrent_bench and stale.get("owner_workspace"):
                            # Each dead owner's other devices retain their own
                            # markers until a caller reaches for them.
                            stale_resources = sorted(set(stale_resources).intersection(normalized))
                        self._adopt_incident(stale, stale_resources, "owner_process_exited_without_release")
                        if self.incident_stands:
                            self._persist_project("cleanup_required", stale_resources)
                            for held in reversed(locks):
                                held.release()
                            locks.clear()
                            self._mark_incident_resources(stale_resources, "owner_process_exited_without_release", expected_project=self.project_key)
                            raise CoordinationError(self._quarantined_result(normalized, "Physical resource requires explicit safe-state recovery.", ["owner_process_exited_without_release"]))
                # The project's own lock only keeps this configuration honest. A
                # device is shared with every other configuration on the machine,
                # so exclusivity is taken here too: inside a run this borrows the
                # hold the run already has, outside one it lasts for the call.
                try:
                    self.bench.acquire(normalized)
                except DeviceBusyError as error:
                    raise CoordinationError({**error.result, "resources": normalized}) from error
                # Every physical device this lease asked for is counted, held or
                # borrowed, so the release below is the exact mirror of the
                # acquire and a run's own hold survives the calls inside it.
                bench_taken = physical_resources(normalized)
                self.bench.heartbeat()
                lease = HardwareLease(self, secrets.token_hex(16), normalized, locks, bench_resources=bench_taken, shared_discovery=shared_discovery)
                self.leases[lease.lease_id] = lease
                self._persist_lease(lease)
                self._persist_project("active")
                return lease
            except BaseException:
                if lease is not None:
                    self.leases.pop(lease.lease_id, None)
                if bench_taken:
                    self.bench.release(bench_taken)
                for lock in reversed(locks):
                    lock.release()
                if acquired_project and not self.leases and self.project_lock is not None:
                    state = "cleanup_required" if self.blocked else "released"
                    self._persist_project(state, sorted(self.incident_resources) if self.blocked else normalized)
                    self.project_lock.release()
                    self.project_lock = None
                raise

    def hold_for_recovery(self, resources: Sequence[str]) -> RecoveryHold:
        """Hold the probe a recovery action is about to drive, or refuse.

        The end of a call and the teardown of a run drive the probe after the
        call's own lease is gone, and after a refused call, with no lease ever
        granted. They drove it all the same, with no lock and no bench hold, so a
        probe another workspace held through a run, a call or an incident was
        reset and halted underneath it, and the reset was recorded here as the
        recovery of an incident of this project's own.

        So a recovery takes what a call driving the probe takes, and is refused
        the same way: by the per-resource locks, by another project's unresolved
        incident on any of them, and by the bench hold. What makes a call a call
        is left out. No project lock and no record, because the hold ends before
        the recovery returns and leaves nothing to find. No run declaration,
        because the teardown runs once the run has ended. A resource a lease of
        this owner holds is this owner's already, so its lock is not taken a
        second time, and its bench hold is counted once more, the way a call
        inside a run counts the run's."""
        normalized = sorted({resource for resource in resources if resource})
        shared_discovery = self._shares_discovery(normalized)
        with self._guard:
            self._require_open()
            held = {resource for lease in self.leases.values() for resource in lease.resources}
            locks: list[_LifetimeLock] = []
            try:
                for resource in normalized:
                    if resource in held:
                        continue
                    locks.append(self._lock_resource(resource, normalized, shared_discovery))
                    record = self._read_record(resource)
                    if record is not None and record.get("state") not in {None, "released"} and not self._record_matches_project(record):
                        raise CoordinationError(self._foreign_incident_refusal(resource, record))
                try:
                    self.bench.acquire(normalized)
                except DeviceBusyError as error:
                    raise CoordinationError({**error.result, "resources": normalized}) from error
            except BaseException:
                for lock in reversed(locks):
                    lock.release()
                raise
            return RecoveryHold(self, locks, physical_resources(normalized))

    def release_recovery_hold(self, hold: RecoveryHold) -> None:
        with self._guard:
            self.bench.release(hold.bench_resources)
            hold.bench_resources = []
            while hold.locks:
                hold.locks.pop().release()

    def release_lease(
        self,
        lease: HardwareLease,
        *,
        safe_state_confirmed: bool,
        processes_reaped: bool,
        audit_ok: bool,
    ) -> bool:
        with self._guard, self._project_update(lease.resources):
            if not self._valid_lease(lease):
                lease.valid = False
                lease.state = "stale"
                return False
            if lease.state != "active" and not self._release_retryable(lease):
                return False
            lease.safe_state_confirmed = safe_state_confirmed
            lease.processes_reaped = processes_reaped
            lease.audit_ok = lease.audit_ok and audit_ok
            if not safe_state_confirmed or not processes_reaped or not lease.audit_ok:
                reason = "safe_state_unconfirmed" if not safe_state_confirmed else "process_reap_unconfirmed" if not processes_reaped else "audit_broken"
                self._quarantine_registered_lease(lease, reason, audit_broken=not lease.audit_ok)
                return False
            # The lease stays registered, valid, and blocking until every durable
            # commit and every lock release is confirmed; any fault below turns it
            # into a retryable local incident instead of a silent fail-open.
            lease.state = "releasing"
            remaining = {lease_id: item for lease_id, item in self.leases.items() if lease_id != lease.lease_id}
            # Resources of THIS lease leave the incident on a clean release; an
            # adopted lease-less incident (residual) must keep the project blocked
            # so a successful unrelated release cannot erase it.
            residual_incident = self.incident_resources - set(lease.record_resources)
            try:
                self._persist_lease(lease, state="released")
                blocked_after = any(item.state in {"cleanup_required", "quarantined"} for item in remaining.values()) or bool(residual_incident)
                if blocked_after:
                    incident_after = sorted(residual_incident | {resource for item in remaining.values() for resource in item.record_resources})
                    self._persist_project("cleanup_required", incident_after, leases=remaining)
                    # Re-normalize sibling quarantined markers down to the shrunken
                    # incident set; otherwise a marker still listing the released
                    # resource fails recover()'s marker ⊆ incident check forever
                    # after an unclean owner death.
                    for item in remaining.values():
                        if item.state in {"cleanup_required", "quarantined"}:
                            self._persist_lease(item, incident_override=incident_after)
                elif remaining:
                    self._persist_project("active", leases=remaining)
                else:
                    self._persist_project("released", list(lease.resources), leases=remaining)
                while lease.locks:
                    lease.locks[-1].release()
                    lease.locks.pop()
                if not remaining and not residual_incident and self.project_lock is not None:
                    self.project_lock.release()
                    self.project_lock = None
            except BaseException as error:
                lease.locks = [lock for lock in lease.locks if lock.descriptor >= 0]
                try:
                    self._quarantine_registered_lease(lease, LEASE_RELEASE_RETRY_REASON, error)
                except BaseException as persist_error:
                    lease.errors.append({"reason": LEASE_RELEASE_RETRY_REASON, "time": utc_now_iso(), "error_type": type(persist_error).__name__, "summary": str(persist_error), "quarantine_id": lease.quarantine_id})
                if isinstance(error, (KeyboardInterrupt, SystemExit)):
                    # Fail-closed AND honor the interrupt: the lease is quarantined
                    # and retryable, but the interrupt still propagates.
                    raise
                return False
            lease.state = "released"
            lease.errors.clear()
            lease.quarantine_id = None
            self.leases.pop(lease.lease_id, None)
            lease.valid = False
            # Only now, with every state lock confirmed released, does the device
            # leave this owner's machine-wide hold. Inside a declared run the
            # count stays above zero and the run keeps the board.
            self.bench.release(lease.bench_resources)
            lease.bench_resources = []
            self.incident_resources.difference_update(lease.resources)
            self.blocked = any(item.state in {"cleanup_required", "quarantined"} for item in self.leases.values()) or bool(self.incident_resources)
            if not self.blocked:
                self.audit_incident = False
                self.adopted_reason = None
                self.quarantine_id = None
                self.incident_resources.clear()
            return True

    def _release_retryable(self, lease: HardwareLease) -> bool:
        return (
            lease.state == "cleanup_required"
            and lease.audit_ok
            and bool(lease.errors)
            and all(error.get("reason") == LEASE_RELEASE_RETRY_REASON for error in lease.errors)
        )

    def quarantine_lease(self, lease: HardwareLease, reason: str, error: object | None = None, *, audit_broken: bool = False) -> None:
        with self._guard, self._project_update(lease.resources):
            if not self._valid_lease(lease):
                lease.valid = False
                lease.state = "stale"
                return
            self._quarantine_registered_lease(lease, reason, error, audit_broken=audit_broken)

    def record_cleanup_event(self, lease: HardwareLease, reason: str, error: object | None = None) -> None:
        """Write the evidence half of a quarantine and open no incident.

        Same detail, same reason, same place: the entry is the one
        ``_quarantine_registered_lease`` appends, minus the ``quarantine_id`` of
        an incident that is not being opened, and it travels into
        ``cleanup_reasons`` and from there into the failed result and the durable
        lease record exactly as it did while this raised a gate.

        The caller that reaches for this rather than ``quarantine`` is stating
        that the missing proof is one the next call re-establishes on its own:
        the peripheral cleanup reasons, where a handle that is really stuck makes
        the next open fail through the operating system, and a handle that is not
        makes it succeed. Neither answer needs a person, and neither needs the
        bench held until one arrives."""
        with self._guard:
            if not self._valid_lease(lease):
                lease.valid = False
                lease.state = "stale"
                return
            details: JsonObject = {"reason": reason, "time": utc_now_iso()}
            if error is not None:
                details.update({"error_type": type(error).__name__, "summary": str(error)})
            if any(item.get("reason") == reason and item.get("summary") == details.get("summary") for item in lease.cleanup_events):
                return
            lease.cleanup_events.append(details)
            self._persist_lease(lease)

    def hand_over_to_incident(self, lease: HardwareLease) -> bool:
        """Give the locks of a closed session back into the standing incident.

        For a session whose handle is closed and whose lease is held by an
        incident that stands (a broken audit). Nothing this process can do
        ends that incident, and ``recover`` refuses while a live owner holds a
        lock, so a lease kept here would leave the operator nothing to sign
        until the server stops. The lease leaves this owner's population, its
        resource locks, its machine-wide hold and, with no other lease left,
        the project lock are given back, and the markers keep saying
        ``cleanup_required`` under the same quarantine id: the resources stay
        quarantined on disk, and this owner refuses them in memory, until the
        operator's ``recover`` signs. ``settle_external_recovery`` is how this
        owner then learns the signature happened.

        False, and nothing changed, for a lease this does not apply to: no
        standing incident, a lease that is not in cleanup state, or one that is
        not this owner's."""
        with self._guard, self._project_update():
            if not isinstance(lease, HardwareLease) or not self.incident_stands or lease.state not in {"cleanup_required", "quarantined"} or not self._valid_lease(lease):
                return False
            remaining = {lease_id: item for lease_id, item in self.leases.items() if lease_id != lease.lease_id}
            self.incident_leases[lease.lease_id] = lease
            try:
                self._persist_lease(lease)
                self._persist_project("cleanup_required", leases=remaining)
            except (CoordinationError, ConfigError, OSError, ValueError):
                self.incident_leases.pop(lease.lease_id, None)
                return False
            self.leases = remaining
            lease.valid = False
            while lease.locks:
                lease.locks[-1].release()
                lease.locks.pop()
            self.bench.release(lease.bench_resources)
            lease.bench_resources = []
            if not self.leases and self.project_lock is not None:
                self.project_lock.release()
                self.project_lock = None
            return True

    def settle_external_recovery(self) -> bool:
        """Learn that an operator's ``recover`` in another process signed this owner's incident.

        Only for an incident this owner holds no lock for, which is what lets
        another process sign it at all: the project record then says
        ``released`` under the quarantine id this owner was holding, and the
        incident ends here too. Anything else leaves the incident as it is."""
        with self._guard:
            if self._state != "open" or not self.blocked or self.leases or self.project_lock is not None or not self.quarantine_id:
                return False
            try:
                record = self._read_record(self.project_key)
            except CoordinationError:
                return False
            if record is None or record.get("state") != "released" or record.get("recovered_quarantine_id") != self.quarantine_id:
                return False
            self.blocked = False
            self.audit_incident = False
            self.adopted_reason = None
            self.quarantine_id = None
            self.incident_resources.clear()
            self.incident_leases.clear()
            return True

    def held_lease_next_step(self, stop_tool: str) -> str:
        """What ends the incident a closed session's lease is held under."""
        if self.run_active:
            return f"Call bench_run_stop: the run's teardown ends the incident, and {stop_tool} then gives the resource back."
        return f"End the session that holds the incident open (debug_stop_session for a debug session), then call {stop_tool} again."

    def stand_down(self) -> JsonObject | None:
        """End an incident that owes no gate, and leave the ledger saying so.

        ``None`` when there is nothing to do: no incident, or one that stands.
        Otherwise the incident stops existing, in memory and on disk, and the
        recovery ledger carries a line naming every reason it was held for, who
        ended it, and that nothing attested anything, because nothing had to.

        Evidence first, exactly as ``recover`` and ``_release_dead_owner`` do it:
        the line is appended before a marker moves, so an incident whose ending
        could not be durably recorded does not end. That ordering is what keeps
        ``removing the gate`` from also removing the record: every line the gate
        era wrote is still written, and this adds one more saying where the
        incident went.

        It runs after the recovery action has had its turn, never instead of it.
        A confirmed recovery has already resolved the incident by the time this
        is asked, with its own ``recovery_action_verified`` line; what reaches
        here is the case where the recovery did not run, or ran and did not
        confirm, and the answer to that is the next call's own evidence rather
        than a hold nobody can lift without walking to the bench."""
        with self._guard:
            if self._state != "open" or not self.blocked or self.audit_incident:
                return None
            return self._stand_down()

    def _stand_down(self) -> JsonObject | None:
        with self._project_update():
            reasons = sorted({reason for lease in self.leases.values() for reason in lease.cleanup_reasons()})
            if not reasons:
                try:
                    reasons = sorted(set(_record_cleanup_reasons(self._read_record(self.project_key))))
                except CoordinationError:
                    reasons = []
            if not reasons and self.adopted_reason:
                # An inherited incident whose reason never reached disk. A call
                # that releases its lease inside itself persists the project
                # record as `cleanup_required`, the state `_persist_project`
                # writes the adopted reason onto, and the lookup above then
                # finds it there. A session start keeps its lease, so its record
                # goes out `active` and the reason exists nowhere but here.
                # Ending an incident without naming it leaves the ledger line
                # unauditable and tells the caller that something it never saw
                # is over, so the memory the adoption kept is the last resort.
                # `adopted_reason` is only ever set by adopting a previous
                # owner's record, so this invents nothing for an incident this
                # process raised itself, and the record is left alone: the state
                # of a running session is not the place to carry a name.
                reasons = [self.adopted_reason]
            quarantine_id = self.quarantine_id
            resources = sorted(self.incident_resources)
            if not self._append_stand_down(reasons, quarantine_id, resources):
                return None
            held = {resource for lease in self.leases.values() for resource in lease.resources}
            locks: list[_LifetimeLock] = []
            try:
                released = self._base_record("released", resources)
                released.update(
                    {
                        "recovered_at": utc_now_iso(),
                        # False, and deliberately: nothing here looked at a board.
                        # The incident ended because it named a proof the next
                        # contact re-establishes, which is a statement about what
                        # was owed and not about what the hardware is doing.
                        "safe_state_confirmed": False,
                        "released_reason": "incident_stood_down",
                        "stood_down_reasons": reasons,
                    }
                )
                for resource in sorted(set(resources) - held):
                    # A resource no lease of this owner is holding is taken the
                    # way `_release_dead_owner` takes it, because it is the same
                    # marker and the same rewrite. The held ones are already this
                    # owner's and are re-persisted below through their lease.
                    locks.append(self._acquire_lock(resource, resources))
                    self._write_record(resource, released)
                for lease in self.leases.values():
                    if lease.state in {"cleanup_required", "quarantined"}:
                        lease.state = "active"
                        lease.errors.clear()
                        lease.quarantine_id = None
                if self.leases:
                    for lease in self.leases.values():
                        self._persist_lease(lease)
                    self._persist_project("active")
                elif self.concurrent_bench:
                    self._replace_bench_owner(self.owner_marker, released)
                else:
                    self._write_record(self.project_key, released)
            except (CoordinationError, ConfigError, OSError, ValueError):
                # The markers could not be rewritten, so the incident is still
                # exactly where it was and the next call asks again. Failing this
                # way round costs one duplicate ledger line and never a state
                # that memory and disk disagree about.
                return None
            finally:
                for lock in reversed(locks):
                    lock.release()
            self.blocked = False
            self.adopted_reason = None
            self.quarantine_id = None
            self.incident_resources.clear()
            if not self.leases and self.project_lock is not None:
                self.project_lock.release()
                self.project_lock = None
            return {"stood_down": True, "reasons": reasons, "quarantine_id": quarantine_id, "resources": resources}

    def _append_stand_down(self, reasons: list[str], quarantine_id: str | None, resources: list[str]) -> bool:
        """Record an incident that stopped standing, or refuse to end it."""
        event = {
            "event": "recovery",
            "recovery": "incident_stood_down",
            "reasons": reasons,
            "actor": RECOVERY_ACTOR_SERVER,
            "via": f"coordination:{self.frontend}",
            "attestation": ATTESTATION_NO_STANDING_STATE,
            "quarantine_id": quarantine_id,
            "resources": resources,
            "workspace": self.config.workspace_root,
            "config_path": self.config.config_path,
            "recorded_config_sha256": self.config_sha256,
            "current_config_sha256": self.config_sha256,
            "resumed": False,
            "time": utc_now_iso(),
        }
        try:
            safe_append_text(self.root / "recovery.jsonl", json.dumps(redact_values(with_job_fields(event), supply_secrets(self.config))) + "\n")
        except OSError:
            return False
        return True

    def resolve_retryable_cleanup(self, lease: HardwareLease, reason: str, *, allowed: frozenset[str] | None = None) -> bool:
        with self._guard, self._project_update(lease.resources):
            if not self._valid_lease(lease):
                lease.valid = False
                lease.state = "stale"
                return False
            # Callers that only re-read hardware stay on the default set; the
            # wider one is reachable only through a caller that has driven the
            # target into a defined state first.
            if reason not in (RETRYABLE_CLEANUP_REASONS if allowed is None else allowed):
                return False
            if lease.state != "cleanup_required" or not lease.audit_ok or any(error.get("reason") != reason for error in lease.errors):
                return False
            lease.state = "active"
            lease.errors.clear()
            lease.quarantine_id = None
            self.blocked = any(item.state in {"cleanup_required", "quarantined"} for item in self.leases.values())
            if not self.blocked:
                self.audit_incident = False
                self.adopted_reason = None
                self.quarantine_id = None
                self.incident_resources.clear()
            self._persist_lease(lease)
            self._persist_project("cleanup_required" if self.blocked else "active")
            return True

    def recoverable_reasons(
        self, config: AgenticHILConfig | None = None, *, resources: Collection[str] | None = None,
    ) -> frozenset[str]:
        """The reasons the recovery action can settle under the selected debugger's config.

        A re-read confirms a target answers. Only a verified halt reset can
        also settle reasons that require putting the target in a defined state.
        Execution supplies its bound config. Reporting on a shared coordinator
        resolves the entry from the record's resources or the local incident.
        """
        bound = self.config if config is None else config
        if config is None and bound.debugger is None:
            matches = self._debuggers_for_resources(self.incident_resources if resources is None else resources)
            # A discovery lock or an ambiguous device identity cannot establish
            # which debugger's permissions and recovery capabilities apply.
            if len(matches) != 1:
                return frozenset()
            bound = bind_debugger(bound, next(iter(matches)))
        allowed: frozenset[str] = frozenset()
        if recovery_withheld_reason(bound, reset_halt=False) is None:
            allowed = RETRYABLE_CLEANUP_REASONS
        if recovery_withheld_reason(bound, reset_halt=True) is None:
            allowed |= RECOVERY_ACTION_REASONS - RETRYABLE_CLEANUP_REASONS
        return allowed

    def _debuggers_for_resources(self, resources: Collection[str]) -> set[str]:
        keys = set(resources)
        return {
            name
            for name, debugger in self.config.debuggers.items()
            if not keys.isdisjoint(DebuggerDevice(config_id=name, debugger=debugger).lock_keys)
        }

    def _recovery_matches_incident(self, config: AgenticHILConfig) -> bool:
        """Check which physical debugger the recovery can attest on a shared bench."""
        if len(self.config.debuggers) <= 1:
            return True
        if config.debugger is None or config.debugger_id not in self.config.debuggers:
            return False
        # Use the actual selection for adoption, which may have leased a
        # discovered serial in addition to the selected entry's configured keys.
        driven = debugger_effect_resources(config, include_discovery=False)
        return (
            not self.incident_resources.isdisjoint(driven)
            and self._debuggers_for_resources(self.incident_resources) <= {config.debugger_id}
        )

    def agent_recoverable_reasons(self) -> frozenset[str]:
        """The reasons an agent may clear over MCP without anybody at the bench.

        The no-contact classes, and only those. `NO_CONTACT_RECOVERABLE_REASONS`
        carries the argument for why this is narrower than what machine recovery
        may settle; the short version is that machine recovery runs a predicate
        and this runs none.

        Everything outside it stays with the operator, and that boundary is not
        about trust: `--confirm-safe-state` attests that a physical board is
        still and holds the firmware somebody expects, and that is a claim about
        the world, which no process on this host can make. A flag an agent sets
        for itself would not be a confirmation of it, which is why the tool that
        reads this set has no such flag to set. It is a method rather than a
        constant so a bench policy could narrow it further without the tool
        learning about policies."""
        return NO_CONTACT_RECOVERABLE_REASONS

    def retryable_incident(
        self, allowed: frozenset[str] | None = None, *, recovery_config: AgenticHILConfig | None = None,
    ) -> str | None:
        """The single reason this owner's whole incident consists of, if recoverable.

        Two shapes answer here, and what separates them is whether a lease of
        this owner raised the incident or this owner inherited one. A live
        owner's own incident is read off its quarantined leases. An incident with
        no lease behind it, adopted from a process that died holding this project
        so the lease objects went with it, is read off the durable record
        instead, because that record is all that is left of it.

        Refusing the second shape outright is the narrowing this undoes. The
        argument had been that an inherited incident leaves state no check this
        process can run will settle, which is true of a re-read and false of a
        reset: a target this host drove into halt and read back is in the state
        this host attested, whatever the previous owner failed to confirm. What
        stays refused is what no predicate answers: a mix of reasons, an incident
        naming no reason at all, a broken audit, a record written under a
        different configuration, or a sibling lease still active. When supplied,
        the recovery binding must identify the debugger whose state is unconfirmed."""
        with self._guard:
            if self._state != "open" or not self.blocked:
                return None
            if any(lease.state == "active" for lease in self.leases.values()):
                return None
            if recovery_config is not None and not self._recovery_matches_incident(recovery_config):
                return None
            reasons = self._incident_reasons()
            if reasons is None or len(reasons) != 1:
                return None
            reason = reasons.pop()
            return reason if reason in (RETRYABLE_CLEANUP_REASONS if allowed is None else allowed) else None

    def _incident_reasons(self) -> set[str] | None:
        """Every reason this owner's whole incident is held for, or None to refuse.

        ``None`` is "nothing here may be settled without an operator", never "no
        reasons": an empty set travels on to the caller and is refused one line
        later for naming nothing, which is the one thing an automatic clearance
        must not read as harmless."""
        quarantined = [lease for lease in self.leases.values() if lease.state == "cleanup_required"]
        if not quarantined:
            # A lease that exists and is neither active nor quarantined is a
            # transition in flight, and only a bench with no lease at all can
            # have its incident read off the record.
            return self._adopted_incident_reasons() if not self.leases else None
        if self.project_lock is None or any(not lease.audit_ok for lease in quarantined):
            return None
        held = {resource for lease in quarantined for resource in lease.resources}
        if not self.incident_resources <= held:
            return None
        return {reason for lease in quarantined for reason in lease.cleanup_reasons()}

    def _adopted_incident_reasons(self) -> set[str] | None:
        """What the durable record says a lease-less incident is held for.

        The record has to answer for this exact incident before it counts: the
        quarantine id this owner adopted, this project, and the same
        configuration bytes the incident was recorded under. Those are the three
        questions ``recover`` asks before it moves a marker, asked here so a
        recovery action can never clear an incident ``recover`` would refuse. A
        lease entry with a broken audit refuses too, which is the second of the
        two locks the ``audit_broken`` exclusion leans on."""
        if not isinstance(self.quarantine_id, str) or not self.quarantine_id:
            return None
        try:
            record = self._incident_record(self.quarantine_id)
        except CoordinationError:
            # An unreadable record answers nothing, which is not the same as
            # answering "settled".
            return None
        if not isinstance(record, dict) or record.get("state") not in {"cleanup_required", "quarantined", "recovery_pending"}:
            return None
        if record.get("quarantine_id") != self.quarantine_id or not self._record_matches_config(record):
            return None
        leases = record.get("leases")
        if any(isinstance(item, dict) and item.get("audit_ok") is False for item in (leases if isinstance(leases, list) else [])):
            return None
        recorded = {item for item in record.get("resources", []) if isinstance(item, str)}
        if not recorded or not self.incident_resources <= recorded:
            return None
        return set(_record_cleanup_reasons(record))

    def resolve_retryable_incident(
        self,
        reason: str,
        *,
        allowed: frozenset[str] | None = None,
        via: str = "auto_recovery",
        attestation: str = ATTESTATION_NO_CONTACT_CLASS,
        recovery_config: AgenticHILConfig | None = None,
        quarantine_id: str | None = None,
    ) -> bool:
        """Clear a recoverable incident once the caller has verified safe state.

        The caller owns the verification and, with it, the decision of how wide
        ``allowed`` may be; this only performs the state transition, and only for
        the exact incident ``retryable_incident`` still reports. Hardware callers
        provide the binding and quarantine id used for verification.

        Evidence first, exactly as ``recover`` and ``_release_dead_owner`` do it:
        the ledger line is appended before any lease moves, so an incident whose
        clearing could not be durably recorded is not cleared at all. That
        ordering is the reason this can be handed the wide
        ``RECOVERY_ACTION_REASONS`` set without the ledger going quiet about what
        happened: every incident that stops blocking the bench leaves a line
        naming who cleared it and on what evidence."""
        with self._guard:
            permitted = RETRYABLE_CLEANUP_REASONS if allowed is None else allowed
            if quarantine_id is not None and self.quarantine_id != quarantine_id:
                return False
            if reason not in permitted or self.retryable_incident(permitted, recovery_config=recovery_config) != reason:
                return False
            if not self.leases:
                return self._resolve_adopted_incident(reason, via=via, attestation=attestation)
            if not self._append_recovery_resolution(reason, via=via, attestation=attestation):
                return False
            for lease in [item for item in self.leases.values() if item.state == "cleanup_required"]:
                if not self.resolve_retryable_cleanup(lease, reason, allowed=permitted):
                    return False
            return not self.blocked

    def _resolve_adopted_incident(self, reason: str, *, via: str, attestation: str) -> bool:
        """Clear an incident with no lease of this owner behind it.

        There is nothing in memory to move: the leases that raised it belonged to
        a process that is gone, and what remains of the incident is the project
        marker and the resource markers beside it. Rewriting those is exactly the
        transition ``recover`` performs, so this performs no other one: the same
        marker-consistency checks, the same evidence-first ordering, the same
        ledger. Only the line's actor, route and attestation say that a recovery
        action established the safe state where an operator's signature would
        otherwise stand."""
        quarantine_id = self.quarantine_id
        if not isinstance(quarantine_id, str) or not quarantine_id or self.leases:
            return False
        if self.project_lock is not None:
            # Held with no lease open, which ``recover`` reads as a live owner
            # still on the bench. It is this owner, clearing its own incident, so
            # the lock goes back and the one implementation of the transition
            # takes it for the length of the rewrite.
            self.project_lock.release()
            self.project_lock = None
        cleared = self.recover(
            safe_state_confirmed=True,
            quarantine_id=quarantine_id,
            actor=RECOVERY_ACTOR_SERVER,
            via=via,
            attestation=attestation,
            reason=reason,
        )
        return cleared.get("ok") is True

    def _append_recovery_resolution(self, reason: str, *, via: str, attestation: str) -> bool:
        """Record an incident clearing that no operator signed, or refuse it.

        Returns False when the line could not be written, which the caller reads
        as "the incident stays": the ledger is the only place a bench owner can
        later find out that a quarantine ended without anybody being asked."""
        event = {
            "event": "recovery",
            "recovery": "incident_resolved",
            "reason": reason,
            "actor": RECOVERY_ACTOR_SERVER,
            "via": via,
            "attestation": attestation,
            "quarantine_id": self.quarantine_id,
            "resources": sorted(self.incident_resources),
            "workspace": self.config.workspace_root,
            "config_path": self.config.config_path,
            "recorded_config_sha256": self.config_sha256,
            "current_config_sha256": self.config_sha256,
            "resumed": False,
            "time": utc_now_iso(),
        }
        try:
            safe_append_text(self.root / "recovery.jsonl", json.dumps(redact_values(with_job_fields(event), supply_secrets(self.config))) + "\n")
        except OSError:
            return False
        return True

    def poison(self, reason: str, error: object | None = None, *, audit_broken: bool = False, resources: list[str] | None = None) -> None:
        with self._guard, self._project_update(resources):
            self._require_open()
            if self.leases:
                # Every still-registered lease is quarantined, no matter which
                # provisional state ("releasing", "released"-in-memory, ...) an
                # interrupted transition left behind.
                for lease in list(self.leases.values()):
                    self._quarantine_registered_lease(lease, reason, error, audit_broken=audit_broken)
                return
            if self.quarantine_id is None:
                self.quarantine_id = secrets.token_hex(16)
            self.blocked = True
            self.audit_incident = self.audit_incident or audit_broken
            self.incident_resources.update(resources or [])
            if self.concurrent_bench:
                self.adopted_reason = reason
            if self.project_lock is None:
                owner_key = self._owner_key(self.owner_marker) if self.concurrent_bench else self.project_key
                self.project_lock = self._acquire_lock(owner_key, resources or [self.project_key])
            self._persist_project("cleanup_required", sorted(self.incident_resources))

    def status(self, *, settle_dead_owner: bool = True) -> JsonObject:
        """This project's lease and incident state, and the device holds.

        ``settle_dead_owner`` False makes this a pure read: an `active` record
        whose owner has exited is reported as it is found, with what the next
        acquire will do about it, and nothing is released, adopted or written.
        That is the answer `hardware_lease_status` gives, because it is annotated
        read-only and a host runs such a call without asking (#670). The
        transition itself is made by `acquire`, which meets the same record.
        """
        with self._guard:
            self.settle_external_recovery()
            owner_active = self.project_lock is not None
            snapshot_atomic = True
            released_dead_owner: JsonObject | None = None
            pending_dead_owner: JsonObject | None = None
            unsettled_dead_owner = False
            if self.concurrent_bench:
                try:
                    with self._project_update():
                        if settle_dead_owner:
                            released_dead_owner = self._settle_bench_owners()
                        project = self._read_record(self.project_key)
                        owners = self._bench_owners(project)
                        live_owners = {marker for marker in owners if self._owner_is_live(marker)}
                        owner_active = owner_active or bool(live_owners)
                        record = self._standing_record(project) or project
                        if record is None or record.get("state") == "released":
                            record = owners.get(self.owner_marker) or next(iter(owners.values()), record)
                        if record and record.get("state") == "active" and record.get("owner_marker") not in live_owners:
                            if settle_dead_owner and record is project:
                                record, released_dead_owner = self._settle_legacy_project_owner(record)
                            else:
                                pending_dead_owner = self._dead_owner_made_no_contact(record)
                                unsettled_dead_owner = pending_dead_owner is None
                except CoordinationError as error:
                    if error.result.get("error_type") != "resource_busy":
                        raise
                    owner_active = True
                    snapshot_atomic = False
                    record = self._read_record(self.project_key)
            elif owner_active:
                record = self._read_record(self.project_key)
            else:
                probe = self._project_probe_lock()
                try:
                    probe.acquire()
                except (BlockingIOError, OSError):
                    # A live owner holds the lock; the record can change under us,
                    # so the snapshot is advisory and must never trigger mutation.
                    owner_active = True
                    snapshot_atomic = False
                    record = self._read_record(self.project_key)
                else:
                    try:
                        # Only a record read while holding the probe lock may drive
                        # the exited-owner quarantine transition.
                        record = self._read_record(self.project_key)
                        if record is not None and record.get("state") == "active" and not settle_dead_owner:
                            # Read only: say what the next acquire will find,
                            # and leave the record for it to settle.
                            pending_dead_owner = self._dead_owner_made_no_contact(record)
                            unsettled_dead_owner = pending_dead_owner is None
                        elif record is not None and record.get("state") == "active":
                            record, released_dead_owner = self._settle_legacy_project_owner(record)
                    finally:
                        probe.release()
            blocked_state = bool(record and record.get("state") in {"cleanup_required", "quarantined", "recovery_pending"})
            blocked = self.blocked or blocked_state or unsettled_dead_owner
            reasons = _record_cleanup_reasons(record)
            if unsettled_dead_owner:
                # The reason the settling read would have written, reported
                # without writing it: the owner exited holding the bench, and
                # nothing it left says it never reached a board.
                reasons = sorted({*reasons, "owner_process_exited_without_release"})
            # Asked after the project block, never inside it: the probe lock above
            # is released by then, so no device is taken while a project lock is.
            holds = self.device_holds()
            result: JsonObject = {
                "ok": True,
                "tool": "hardware_lease_status",
                "project_resource": self.project_key,
                # Unchanged in meaning: a live owner holds the project lock, which
                # is a lease's and nothing else's. A caller asking whether a
                # session is open still reads this and still gets that answer.
                "owner_active": owner_active,
                # The wider question, and the one an operator asking "is the bench
                # free" is actually asking. A declared run takes the
                # device locks and leaves the project lock alone, so deriving a
                # free bench from `owner_active` called a run's held bench free.
                "bench_held": bool(owner_active or holds),
                "held_devices": sorted({str(item["resource"]) for item in holds if isinstance(item.get("resource"), str)}),
                "device_holds": holds,
                # The other half of the same question, and the half that refuses
                # the call. `device_holds` above answers machine-wide for a live
                # hold; this answers machine-wide for an unresolved record left
                # on the same devices by a session that has ended, which is what
                # `blocked` and the fields below it cannot see because they are
                # derived from this project's own record. `blocked` deliberately
                # keeps its meaning, because callers read it as "this project is
                # blocked"; the neighbour's incident gets its own section.
                "standing_incidents": standing_foreign_incidents(self.config, self.project_key),
                "snapshot_atomic": snapshot_atomic,
                "blocked": blocked,
                # Whether the blocked bench above owes a gate, which since the
                # quarantine narrowed is a different question from whether an
                # incident is open. Only a damaged evidence chain answers yes,
                # and it is the one route `recover` still has work to do on.
                "incident_stands": self.incident_stands or ((blocked_state or unsettled_dead_owner) and record_audit_broken(record)),
                # Lifted out of the record so an operator can decide between
                # retrying and walking to the bench without opening state files.
                "cleanup_reasons": reasons,
                "auto_recoverable": (
                    blocked and bool(reasons)
                    and self.recoverable_reasons(resources=(record or {}).get("resources")).issuperset(reasons)
                ),
                "auto_recover_policy": self.config.recovery.auto_recover,
                "quarantine_id": (
                    (record or {}).get("quarantine_id")
                    if self.concurrent_bench and blocked_state and record_audit_broken(record)
                    else self.quarantine_id or (record or {}).get("quarantine_id")
                ),
                "lifecycle_state": self._state,
                # Strip secret-named fields AND the absolute env-derived paths
                # (config_path, workspace) before the record reaches an operator
                # terminal or MCP client.
                "record": _public_record(record),
                "leases": [lease.status() for lease in self.leases.values()],
            }
            if released_dead_owner is not None:
                # Named, not silent. A bench that was quarantined yesterday and is
                # free today has to say which of the two answers this is and on
                # what evidence, or the difference is invisible to the operator
                # who would otherwise have signed for it.
                result["released_dead_owner"] = released_dead_owner
            if pending_dead_owner is not None:
                # The read-only counterpart: the owner exited without reaching a
                # board, and the next acquire releases it on this evidence.
                result["dead_owner_no_contact"] = pending_dead_owner
            if blocked:
                # The signature `recover --confirm-safe-state` asks for is only
                # as good as what the signer was told: name what was attempted,
                # what is confirmed, what remains unknown, and what to check on
                # the physical board, per reason. Attached at reporting time so
                # the record itself carries reasons, never versioned prose.
                result = attach_quarantine_guidance({**result, "cleanup_required": True})
            return _with_status_sentences(result)

    def _settle_legacy_project_owner(self, record: JsonObject) -> tuple[JsonObject, JsonObject | None]:
        finding = self._dead_owner_made_no_contact(record)
        released = self._release_dead_owner(finding) if finding is not None else None
        if released is not None:
            return released, finding
        resources = list(record.get("resources", []))
        reason = "owner_process_exited_without_release"
        # A status read opens the incident but leaves hardware verification
        # and stand-down to the next call.
        self._adopt_incident(record, resources, reason)
        incident = {
            **record, "version": LEASE_VERSION, "state": "quarantined", "quarantined_at": utc_now_iso(),
            "reason": reason, "quarantine_id": self.quarantine_id,
        }
        self._write_record(self.project_key, incident)
        self._mark_incident_resources(resources, reason, expected_project=self.project_key)
        return incident, None

    def _dead_owner_made_no_contact(self, record: JsonObject) -> JsonObject | None:
        """What the dead owner's own last record proves about its hardware, or ``None``.

        The reclassification of 0.8.0 (a quarantine needs the *possibility* of
        an effect) was applied to call failures and never to the owner's
        death, so a session that provably never reached a board was held all
        the same. The bench-mutex layer has behaved the other way round since
        it existed, and by construction rather than by policy: the machine-
        wide device lock is an OS lock, the operating system drops it when the
        process ends, and `bench.py` hands the device to the next run with
        `reclaimed` and no incident. This is the project layer catching up to
        its own sibling, and the asymmetry was the defect.

        Returns the finding when the evidence positively says *no contact*, and
        ``None`` for everything else, including every case where the evidence is
        merely absent. That direction is the whole design. A missing report, a
        report that names another lease, a second lease nothing can answer for, a
        configuration that has moved since: each of those is a bench nobody can
        vouch for, and an unknown rounded down to safe is exactly the failure
        quarantine exists to prevent.

        The evidence is the dead session's own last committed report, under the
        trusted ``state_root`` beside these records, and it has to answer three
        questions before it counts:

        *Is it this lease's report?* ``lease_id`` matches the one open lease in
        the record, and so do the resources. A report from a lease that has been
        released describes a call that ended.

        *Was that call the last thing that happened?* Only for a tool whose lease
        does not outlive its own call (``CALL_SCOPED_LEASE_TOOLS``). For those, a
        lease still open on disk after a no-contact report means the owner died
        between committing the report and releasing the lease, and nothing runs
        in that window. Under a session lease the same report would be truthful
        about its own call and silent about the open that preceded it, which is
        the case this refuses to answer.

        *Did it reach the hardware?* ``side_effect_committed: false`` and
        ``side_effect_status: not_started`` (the backend's own claim, the same
        pair `_readonly_failure_is_settled` requires, never this layer's inference)
        plus an intact audit trail, plus a ``config_in_force`` naming the exact
        configuration bytes the lease record was stamped with. A
        report written under a different document is not evidence about this one.

        And, since the session backends record one, an absent contact marker.
        This is not a restatement of the pair above it: the pair is a claim about
        the *call* that wrote the report, and the marker is a claim about the
        *session*, so where a session start opened its port and then failed
        afterwards the two disagree, and the report that says `not_started` while
        the marker says the line was driven is exactly the case this must not read
        as innocence. The two session starts in `CALL_SCOPED_LEASE_TOOLS` can both
        produce such a report today: a reader that would not start and a receive
        buffer that would not clear each close the port again and report their own
        failure truthfully as never begun. The marker is what tells that apart
        from an open that never happened at all.

        Absence is read as "no contact" rather than "no answer" only because
        nothing in this repository can now open a session without setting it. A
        report that predates the marker is a report from an older version, and
        `config_in_force` and the version stamp are the fields that speak to that.
        """
        if record.get("reason") or record.get("quarantine_id"):
            return None
        if not self._record_matches_config(record):
            return None
        leases = record.get("leases")
        if not isinstance(leases, list) or len(leases) != 1 or not isinstance(leases[0], dict):
            return None
        lease = leases[0]
        lease_id = lease.get("lease_id")
        if not isinstance(lease_id, str) or not lease_id:
            return None
        if lease.get("lease_state") != "active" or lease.get("audit_ok") is not True or lease.get("cleanup_reasons") or lease.get("quarantine_id"):
            return None
        resources = sorted({item for item in lease.get("resources", []) if isinstance(item, str)})
        if not resources or resources != sorted({item for item in record.get("resources", []) if isinstance(item, str)}):
            return None
        try:
            workspace = record.get("owner_workspace", record.get("workspace"))
            config = replace(self.config, work_dir=workspace, workspace_root=workspace) if isinstance(workspace, str) else self.config
            state = read_report_state(config)
        except (ConfigError, OSError, ValueError):
            # An unreadable report state answers nothing, which is not the same
            # as answering "no contact".
            return None
        report = (state or {}).get("last_report")
        if not isinstance(report, dict):
            return None
        if report.get("lease_id") != lease_id or report.get("lease_state") != "active":
            return None
        if report.get("tool") not in CALL_SCOPED_LEASE_TOOLS:
            return None
        if report.get("side_effect_committed") is not False or report.get("side_effect_status") != "not_started":
            return None
        if report.get(CONTACT_MARKER_KEY) is not None:
            return None
        if report.get("audit_ok") is False:
            return None
        expected_resources = probe_rs_report_resources(resources) if report.get("backend") == "probe-rs" else resources
        if sorted({item for item in report.get("resources", []) if isinstance(item, str)}) != sorted(expected_resources):
            return None
        in_force = report.get(CONFIG_IN_FORCE_KEY)
        if not isinstance(in_force, dict):
            return None
        # `config_in_force` publishes the algorithm-prefixed spelling and a lease
        # record the bare hex; both name the same parsed bytes, so the comparison
        # is on the digest and not on the string.
        _, _, digest = str(in_force.get("digest") or "").rpartition(":")
        if not digest or digest != record.get("config_sha256"):
            return None
        return {
            "reason": DEAD_OWNER_NO_CONTACT_REASON,
            "lease_id": lease_id,
            "resources": resources,
            "summary": "The exited owner's last call ended before it reached the hardware, so its devices were released instead of quarantined.",
            "evidence": {
                "last_report_tool": report.get("tool"),
                "side_effect_committed": False,
                "side_effect_status": "not_started",
                # Named even though it is an absence, because a reader auditing
                # this release has to be able to see which questions were asked.
                CONTACT_MARKER_KEY: None,
                "config_in_force_digest": in_force.get("digest"),
            },
        }

    def _release_dead_owner(self, finding: JsonObject, *, owner: JsonObject | None = None) -> JsonObject | None:
        """Hand the dead owner's devices back, or ``None`` and let it quarantine.

        Every failure here is a non-answer rather than a partial release: the
        caller falls back to the quarantine it would have written anyway, which
        is the state a half-finished release must never be able to skip.

        Evidence first, exactly as ``recover`` does it. The ledger line is
        appended before any marker moves, so a release that is not durably
        recorded does not happen at all.
        """
        resources = [item for item in finding.get("resources", []) if isinstance(item, str)]
        if not resources:
            return None
        tracked = [
            resource for resource in resources
            if resource != DEBUGGER_DISCOVERY_RESOURCE or not (owner or {}).get("shared_discovery")
        ]
        locks: list[_LifetimeLock] = []
        try:
            for resource in tracked:
                locks.append(self._acquire_lock(resource, resources))
                marker = self._read_record(resource)
                if marker is None or marker.get("state") in {None, "released"}:
                    continue
                # A marker that is not this lease's active hold is a state this
                # finding did not examine and cannot speak for.
                if (
                    marker.get("state") != "active" or marker.get("lease_id") != finding.get("lease_id")
                    or not self._record_matches_config(marker)
                    or (owner is not None and marker.get("owner_marker") != owner.get("owner_marker"))
                ):
                    return None
            audit_event = {
                "event": "recovery",
                "recovery": "dead_owner_no_contact",
                "reason": DEAD_OWNER_NO_CONTACT_REASON,
                "actor": RECOVERY_ACTOR_SERVER,
                "via": f"coordination:{self.frontend}",
                "attestation": ATTESTATION_NO_CONTACT_CLASS,
                "resources": resources,
                "lease_id": finding.get("lease_id"),
                "evidence": finding.get("evidence"),
                "workspace": (owner or {}).get("owner_workspace", self.config.workspace_root),
                "config_path": self.config.config_path,
                "recorded_config_sha256": self.config_sha256,
                "current_config_sha256": self.config_sha256,
                "resumed": False,
                "time": utc_now_iso(),
            }
            safe_append_text(self.root / "recovery.jsonl", json.dumps(redact_values(with_job_fields(audit_event), supply_secrets(self.config))) + "\n")
            released = self._base_record("released", resources)
            released.update(
                {
                    "recovered_at": utc_now_iso(),
                    # True because no effect was possible, not because anybody
                    # inspected a board; `released_reason` in the same record is
                    # what says which of those it was, and the ledger line above
                    # carries the attestation in full.
                    "safe_state_confirmed": True,
                    "released_reason": DEAD_OWNER_NO_CONTACT_REASON,
                }
            )
            for resource in tracked:
                self._write_record(resource, released)
            if owner is None:
                self._write_record(self.project_key, released)
            else:
                self._replace_bench_owner(str(owner["owner_marker"]), released)
            return released
        except (CoordinationError, ConfigError, OSError, ValueError):
            return None
        finally:
            for lock in reversed(locks):
                lock.release()

    def _project_probe_lock(self) -> _LifetimeLock:
        return _LifetimeLock(self.lock_directory / f"{resource_digest(self.project_key)}.lock")

    @contextmanager
    def _project_update(self, requested: list[str] | None = None) -> Iterator[None]:
        if not self.concurrent_bench or self._updating_project:
            yield
            return
        lock = self._acquire_lock(self.project_key, requested or [self.project_key], wait_s=5.0)
        self._updating_project = True
        try:
            yield
        finally:
            self._updating_project = False
            lock.release()

    def _owner_key(self, marker: str) -> str:
        return f"{self.project_key}:owner:{marker}"

    def _owner_is_live(self, marker: str) -> bool:
        probe = _LifetimeLock(self.lock_directory / f"{resource_digest(self._owner_key(marker))}.lock")
        try:
            probe.acquire()
        except OSError:
            return True
        probe.release()
        return False

    def _bench_owners(self, project: JsonObject | None = None) -> dict[str, JsonObject]:
        if project is None:
            project = self._read_record(self.project_key)
        return dict((project or {}).get("owners", {}))

    def _replace_bench_owner(self, marker: str, record: JsonObject) -> None:
        """Update one owner and retain a single bench incident for status and recovery."""
        project = self._read_record(self.project_key) or self._base_record("released", [])
        owners = self._bench_owners(project)
        if record.get("state") == "released":
            owners.pop(marker, None)
        else:
            owners[marker] = record
        if project.get("owner_marker") == marker or project.get("state") == "released":
            if record.get("state") == "released":
                project = record
            elif record.get("state") not in STANDING_INCIDENT_STATES or not record_audit_broken(record):
                project = self._base_record("released", [])
            if project.get("state") == "released":
                project = next(
                    (owner for owner in owners.values() if owner.get("state") in STANDING_INCIDENT_STATES and record_audit_broken(owner)),
                    project,
                )
            elif record_audit_broken(record):
                project = record
        self._write_record(self.project_key, {**project, "owners": owners})

    def _settle_bench_owners(self) -> JsonObject | None:
        released = None
        for marker, owner in self._bench_owners().items():
            state = owner.get("state")
            if state not in {"active", "quarantined", "cleanup_required"} or self._owner_is_live(marker):
                continue
            if state == "active":
                finding = self._dead_owner_made_no_contact(owner)
                if finding is not None and self._release_dead_owner(finding, owner=owner) is not None:
                    released = finding
                    continue
                self._quarantine_exited_bench_owner(marker, owner)
            # An acquisition may have adopted the old incident one device
            # at a time. Forget it once none of its resource markers remain.
            elif not record_audit_broken(owner) and all(
                not self._marker_belongs_to(marker, self._read_record(resource))
                for resource in owner["resources"]
            ):
                self._replace_bench_owner(marker, self._base_record("released", []))
        return released

    @staticmethod
    def _marker_belongs_to(owner_marker: str, marker: JsonObject | None) -> bool:
        return marker is not None and marker.get("state") not in {None, "released"} and marker.get("owner_marker") == owner_marker

    def _quarantine_exited_bench_owner(self, owner_marker: str, owner: JsonObject) -> None:
        resources = sorted(set(owner["resources"]))
        if owner.get("shared_discovery") and DEBUGGER_DISCOVERY_RESOURCE in resources:
            resources.remove(DEBUGGER_DISCOVERY_RESOURCE)
        locks: list[_LifetimeLock] = []
        try:
            for resource in resources:
                try:
                    locks.append(self._acquire_lock(resource, resources))
                except CoordinationError:
                    # An unrelated lock can delay settlement of this record;
                    # the next acquisition still has to check its own devices.
                    return
            unresolved = {
                resource: marker for resource in resources
                if (marker := self._read_record(resource)) is None or self._marker_belongs_to(owner_marker, marker)
            }
            if not unresolved:
                self._replace_bench_owner(owner_marker, self._base_record("released", []))
                return
            incident = {
                **owner, "state": "quarantined", "resources": list(unresolved),
                "reason": "owner_process_exited_without_release", "quarantined_at": utc_now_iso(),
                "quarantine_id": owner.get("quarantine_id") or secrets.token_hex(16),
            }
            for resource, marker in unresolved.items():
                self._write_record(resource, {**(marker or {}), **incident})
            self._replace_bench_owner(owner_marker, incident)
        finally:
            for lock in reversed(locks):
                lock.release()

    def _standing_record(self, project: JsonObject | None = None) -> JsonObject | None:
        if project is None:
            project = self._read_record(self.project_key)
        if project and project.get("state") in STANDING_INCIDENT_STATES and record_audit_broken(project):
            return project
        return next(
            (owner for owner in self._bench_owners(project).values() if owner.get("state") in STANDING_INCIDENT_STATES and record_audit_broken(owner)),
            None,
        ) if project else None

    def _incident_record(self, quarantine_id: str) -> JsonObject | None:
        project = self._read_record(self.project_key)
        if not self.concurrent_bench:
            return project
        standing = self._standing_record(project)
        if standing is not None:
            return standing
        return next(
            (owner for owner in self._bench_owners(project).values() if owner.get("quarantine_id") == quarantine_id),
            project,
        )

    def _standing_refusal(self, record: JsonObject, resources: list[str]) -> JsonObject:
        return {
            **self._quarantined_result(resources, "This bench has an unresolved incident.", _record_cleanup_reasons(record)),
            "quarantine_id": record.get("quarantine_id"),
        }

    def standing_incident_refusal(self) -> JsonObject | None:
        """Read the bench gate without probing or acquiring any device."""
        record = self._standing_record()
        return self._standing_refusal(record, list(record.get("resources", []))) if record else None

    def device_holds(self) -> list[JsonObject]:
        """Every configured device that is held right now, this owner's included.

        The project lock answers for a lease and nothing else. `begin_run` takes
        the machine-wide device locks and leaves the project lock alone, so
        between two calls of a declared run there is no project lock to find and
        the bench still has every declared board. This is the second question,
        and `status` needs both of them to say whether the bench is free.

        Asked of the locks, never of the holder records beside them. The OS lock
        is what makes a hold true; a record is only what the last owner wrote,
        and an owner that died leaves it saying `held` forever. A check that
        believed the record would report a held bench for good after one crash:
        a new dead end inside the answer that exists to remove one.

        A device this owner already holds is read from its own mutex instead of
        probed: that answer is exact and costs nothing, and re-taking a lock we
        are holding would only exercise the bookkeeping. The rest are taken and
        given back one at a time, through a mutex of their own so this owner's
        holds are never disturbed: holding a set to find out whether one of them
        is free is how a question turns into a collision.
        """
        keys = config_devices(self.config).lock_keys
        if not keys:
            # Before touching `self.bench.root`, which creates the machine-wide
            # lock directory: a configuration with no devices must be able to
            # answer this without writing anything.
            return []
        probe = BenchMutex(frontend=self.frontend, root=self.bench.root)
        holds: list[JsonObject] = []
        for key in keys:
            if self.bench.holds(key):
                holds.append({**_hold_detail(self.bench.busy_result(key)), "resource": key, "holder_is_this_owner": True})
                continue
            try:
                probe.acquire([key], wait_s=0.0)
            except DeviceBusyError as error:
                holds.append(_hold_detail(error.result))
            else:
                probe.release([key])
        return holds

    def recover(
        self,
        *,
        safe_state_confirmed: bool,
        quarantine_id: str | None = None,
        accept_config_change: bool = False,
        actor: str = RECOVERY_ACTOR_HUMAN,
        via: str = "cli:recover",
        attestation: str = ATTESTATION_OPERATOR,
        operator_statement: str | None = None,
        reason: str | None = None,
    ) -> JsonObject:
        """Clear a quarantine and give its resources back.

        ``actor``/``via``/``attestation`` travel into the ledger line and say who
        cleared it and on what evidence. They default to the operator at the CLI
        because that was this method's only caller and remains its only caller
        that can attest a physical state; the MCP tool passes the agent and the
        reason class it was allowed to clear by, and the authorization for that
        happens in the caller (`agent_recoverable_reasons`), never here. This
        performs the transition, and the transition is the same one either way,
        which is the point of there being one implementation of it.

        ``operator_statement`` carries what a person said about the bench when
        the agent is the one relaying it. It lands in the ledger verbatim and
        only when there is one: the key is absent otherwise rather than null,
        because a line reading ``"operator_statement": null`` invites being read
        as an operator who said nothing, and what actually happened is that
        nobody was quoted at all.

        ``reason`` names the single cleanup reason the incident consisted of, for
        the caller that knows it: a recovery action clearing an incident no lease
        of this owner is left holding. It makes the line the one
        ``_append_recovery_resolution`` writes for the lease-backed half of the
        same rule, so an audit reads one shape for one kind of event whichever
        half of the bench state the incident happened to live in.
        """
        if not safe_state_confirmed:
            return {"ok": False, "tool": "hardware_recover", "error_type": "operator_confirmation_required", "summary": "Recovery requires explicit operator confirmation of physical safe state.", **remediation_fields("operator_confirmation_required")}
        if not quarantine_id:
            return {"ok": False, "tool": "hardware_recover", "error_type": "quarantine_id_required", "summary": "Recovery requires the current quarantine_id from lease-status.", **remediation_fields("quarantine_id_required")}
        with self._guard:
            self._require_open()
            if self.project_lock is not None or self.leases:
                return {"ok": False, "tool": "hardware_recover", "error_type": "resource_busy", "summary": "Live owner still holds project resources.", **remediation_fields("resource_busy")}
            try:
                project_lock = (
                    self._acquire_lock(self.project_key, [self.project_key], wait_s=5.0)
                    if self.concurrent_bench else self._acquire_lock(self.project_key, [self.project_key])
                )
            except CoordinationError as error:
                return error.result
            locks: list[_LifetimeLock] = []
            try:
                record = self._incident_record(quarantine_id) or {}
                state = record.get("state")
                if state not in {"cleanup_required", "quarantined", "recovery_pending"}:
                    return {"ok": False, "tool": "hardware_recover", "error_type": "resource_not_quarantined", "summary": "Project has no quarantined incident to recover.", **remediation_fields("resource_not_quarantined")}
                if record.get("quarantine_id") != quarantine_id or not self._record_matches_project(record):
                    return {"ok": False, "tool": "hardware_recover", "error_type": "quarantine_changed", "summary": "Quarantine incident changed; inspect lease-status and confirm the current incident.", **remediation_fields("quarantine_changed")}
                owner_marker = record.get("owner_marker")
                if not self.concurrent_bench or not isinstance(owner_marker, str) or owner_marker not in self._bench_owners():
                    owner_marker = None
                if owner_marker is not None and self._owner_is_live(owner_marker):
                    return {"ok": False, "tool": "hardware_recover", "error_type": "resource_busy", "summary": "Live owner still holds incident resources.", **remediation_fields("resource_busy")}
                if not self._record_config_acceptable(record, accept_config_change):
                    return {
                        "ok": False,
                        "tool": "hardware_recover",
                        "error_type": "config_changed",
                        "summary": "Authoritative config changed since the incident was recorded; verify the config delta, then rerun recovery with the explicit operator override.",
                        "recorded_config_sha256": record.get("config_sha256"),
                        "current_config_sha256": self.config_sha256,
                        "override": "accept_config_change (CLI: --accept-config-change)",
                        "quarantine_id": quarantine_id,
                        **remediation_fields("config_changed"),
                    }
                resources = [item for item in record.get("resources", []) if isinstance(item, str)]
                if len(resources) != len(set(resources)):
                    return {"ok": False, "tool": "hardware_recover", "error_type": "coordination_state_invalid", "summary": "Quarantine resource markers are inconsistent.", **remediation_fields("coordination_state_invalid")}
                resuming = state == "recovery_pending"
                for resource in sorted(set(resources)):
                    # Answered like the project lock above: a lock or a marker
                    # this recovery cannot take or read is the refusal it is,
                    # with nothing cleared, never an exception out of the tool.
                    try:
                        locks.append(self._acquire_lock(resource, resources))
                        marker = self._read_record(resource)
                    except CoordinationError as error:
                        return {"tool": "hardware_recover", **error.result}
                    marker_state = (marker or {}).get("state")
                    if marker is not None and marker_state == "released" and marker.get("recovered_quarantine_id") == quarantine_id:
                        # Already committed by an interrupted run of the same
                        # recovery; resuming past it is idempotent.
                        continue
                    if marker is not None and marker_state == "active" and self._record_matches_project(marker) and self._record_config_acceptable(marker, accept_config_change):
                        # An active marker under a dead owner (recover holds the
                        # project lock, so no live owner) is an orphaned resource of
                        # this incident. Operator-confirmed recovery releases it too;
                        # its marker legitimately lacks the incident quarantine_id.
                        continue
                    marker_resources = [item for item in (marker or {}).get("resources", []) if isinstance(item, str)]
                    if (
                        marker is None
                        or marker_state not in {"cleanup_required", "quarantined"}
                        or marker.get("quarantine_id") != quarantine_id
                        or not self._record_matches_project(marker)
                        or not self._record_config_acceptable(marker, accept_config_change)
                        or resource not in marker_resources
                        or not set(marker_resources) <= set(resources)
                    ):
                        return {"ok": False, "tool": "hardware_recover", "error_type": "quarantine_changed", "summary": "Quarantine resource markers changed; recovery remains blocked.", "resource": resource, **remediation_fields("quarantine_changed")}
                audit_event = {
                    "event": "recovery",
                    **({"recovery": "incident_resolved", "reason": reason} if reason else {}),
                    "actor": actor,
                    "via": via,
                    "attestation": attestation,
                    "quarantine_id": quarantine_id,
                    "resources": resources,
                    "workspace": self.config.workspace_root,
                    "config_path": self.config.config_path,
                    "recorded_config_sha256": record.get("config_sha256"),
                    "current_config_sha256": self.config_sha256,
                    "config_change_accepted": bool(accept_config_change and record.get("config_sha256") != self.config_sha256),
                    "resumed": resuming,
                    "time": utc_now_iso(),
                }
                if operator_statement:
                    audit_event["operator_statement"] = operator_statement
                try:
                    safe_append_text(self.root / "recovery.jsonl", json.dumps(redact_values(with_job_fields(audit_event), supply_secrets(self.config))) + "\n")
                except BaseException as error:
                    return {"ok": False, "tool": "hardware_recover", "error_type": "recovery_audit_failed", "summary": "Recovery audit could not be persisted; quarantine remains active.", "backend_error": str(error), "audit_ok": False, "cleanup_required": True, "quarantined": True, "quarantine_id": quarantine_id, **remediation_fields("recovery_audit_failed")}
                released = self._base_record("released", resources)
                released.update({"recovered_at": utc_now_iso(), "safe_state_confirmed": True, "recovered_quarantine_id": quarantine_id})
                try:
                    if not resuming:
                        pending = {**record, "version": LEASE_VERSION, "state": "recovery_pending", "resources": resources, "quarantine_id": quarantine_id, "recovery_started_at": utc_now_iso()}
                        self._write_record(self.project_key, pending)
                    for resource in resources:
                        self._write_record(resource, released)
                    if owner_marker is not None:
                        self._replace_bench_owner(owner_marker, released)
                    else:
                        self._write_record(self.project_key, released)
                except BaseException as error:
                    if isinstance(error, (KeyboardInterrupt, SystemExit)):
                        raise
                    return {"ok": False, "tool": "hardware_recover", "error_type": "recovery_persist_failed", "summary": "Recovery could not persist all released markers; rerun recovery with the same quarantine_id to resume it.", "backend_error": str(error), "retry_safe": True, "cleanup_required": True, "quarantined": True, "quarantine_id": quarantine_id, **remediation_fields("recovery_persist_failed")}
                self.blocked = False
                self.audit_incident = False
                self.adopted_reason = None
                self.quarantine_id = None
                self.incident_resources.clear()
                self.incident_leases.clear()
                return {
                    "ok": True,
                    "tool": "hardware_recover",
                    "resources": resources,
                    "safe_state_confirmed": True,
                    "recovered_quarantine_id": quarantine_id,
                    "resumed": resuming,
                    "config_change_accepted": audit_event["config_change_accepted"],
                    # The same two fields the ledger line carries, so a caller can
                    # tell an operator's signature from a reason class without
                    # opening the ledger.
                    "actor": actor,
                    "attestation": attestation,
                    **({"operator_statement": operator_statement} if operator_statement else {}),
                    **({"resolved_reason": reason} if reason else {}),
                    "summary": (
                        "Quarantined hardware resources were released after operator-confirmed recovery."
                        if attestation == ATTESTATION_OPERATOR
                        else "Quarantined hardware resources were released on the operator's statement, recorded verbatim in the recovery ledger."
                        if attestation == ATTESTATION_OPERATOR_VIA_AGENT
                        else "Quarantined hardware resources were released after a recovery action drove the target into a state it then read back."
                        if attestation == ATTESTATION_RECOVERY_ACTION
                        else "Quarantined hardware resources were released: every reason it was held for names a call that never reached the hardware."
                    ),
                }
            finally:
                for lock in reversed(locks):
                    lock.release()
                project_lock.release()

    def retire_records(
        self,
        *,
        safe_state_confirmed: bool,
        quarantine_id: str | None = None,
        actor: str = RECOVERY_ACTOR_HUMAN,
        via: str = "cli:recover",
        attestation: str = ATTESTATION_OPERATOR,
    ) -> JsonObject:
        """Set aside this project's records that no recovery can clear (#669).

        `recover` stops on a record it cannot trust (corrupted, from another
        version, of the wrong shape) and on a marker that disagrees with the
        incident, and so does every other command, so an operator was left with
        a refusal and no step to take. This is that step, behind the same
        signature `recover` asks for: the operator has checked the board.

        Only this project's records are touched: the project record, every
        record of this project that can still be read, and the records of this
        configuration's devices that cannot be read at all. Another project's
        readable incident is left where it is; it resolves in its own workspace.
        A record the operating system refused to read is answered with that
        refusal, because a permission or a full disk is fixed where it is.

        Nothing is deleted. Each record's bytes are kept under `retired/` beside
        the live records, and the ledger line, written before anything moves,
        names each one with its digest. Then a `released` record takes its place.
        """
        if not safe_state_confirmed:
            return {"ok": False, "tool": "hardware_recover", "error_type": "operator_confirmation_required", "summary": "Retiring coordination records requires explicit operator confirmation of physical safe state.", **remediation_fields("operator_confirmation_required")}
        with self._guard:
            self._require_open()
            if self.project_lock is not None or self.leases:
                return {"ok": False, "tool": "hardware_recover", "error_type": "resource_busy", "summary": "Live owner still holds project resources.", **remediation_fields("resource_busy")}
            try:
                project_lock = self._acquire_lock(self.project_key, [self.project_key])
            except CoordinationError as error:
                return {"tool": "hardware_recover", **error.result}
            locks: list[_LifetimeLock] = []
            try:
                names = {DEBUGGER_DISCOVERY_RESOURCE, *config_devices(self.config).lock_keys}
                # The resources a readable record of this project names, wherever
                # it is: a damaged project record no longer says which they were,
                # and the markers of its incident each carry the whole list.
                for path in sorted(self.record_directory.glob("*.json")):
                    try:
                        found = _read_record_at(path, path.stem)
                    except CoordinationError:
                        continue
                    if found is not None and found.get("project_resource") == self.project_key:
                        names.update(item for item in found.get("resources", []) if isinstance(item, str))
                names.discard(self.project_key)
                retire: list[tuple[str, str]] = []
                left_alone: list[JsonObject] = []
                project_record: JsonObject | None = None
                for resource in [self.project_key, *sorted(names)]:
                    try:
                        if resource != self.project_key:
                            locks.append(self._acquire_lock(resource, [resource]))
                        record = self._read_record(resource)
                    except CoordinationError as error:
                        # Only a record whose content cannot be trusted is retired.
                        # One the operating system refused to read is answered with
                        # that refusal: it is fixed where it is.
                        if error.result.get("error_type") != "coordination_state_invalid" or not (error.__cause__ is None or isinstance(error.__cause__, ValueError)):
                            return {"tool": "hardware_recover", **error.result}
                        retire.append((resource, "unreadable"))
                        continue
                    if resource == self.project_key and record and "owners" in record:
                        owners = self._bench_owners(record)
                        if any(self._owner_is_live(marker) for marker in owners):
                            return {"ok": False, "tool": "hardware_recover", "error_type": "resource_busy", "summary": "Live owner still holds project resources.", **remediation_fields("resource_busy")}
                        if owners and record.get("state") == "released":
                            retire.append((resource, "owner_records"))
                            continue
                    if record is None or record.get("state") in {None, "released"}:
                        continue
                    if record.get("project_resource") != self.project_key:
                        left_alone.append({"resource": resource, "project_resource": record.get("project_resource"), "state": record.get("state")})
                        continue
                    if resource == self.project_key:
                        project_record = record
                    retire.append((resource, str(record.get("state"))))
                # A project record that can still be read names its incident, and
                # the signature is for that incident, the way `recover` asks it.
                if project_record is not None and project_record.get("state") in {"cleanup_required", "quarantined", "recovery_pending"}:
                    if not quarantine_id:
                        return {"ok": False, "tool": "hardware_recover", "error_type": "quarantine_id_required", "summary": "This project's record names an incident; retiring its records signs for that quarantine_id.", **remediation_fields("quarantine_id_required")}
                    if project_record.get("quarantine_id") != quarantine_id:
                        return {"ok": False, "tool": "hardware_recover", "error_type": "quarantine_changed", "summary": "Quarantine incident changed; inspect lease-status and confirm the current incident.", **remediation_fields("quarantine_changed")}
                if not retire:
                    return {
                        "ok": True,
                        "tool": "hardware_recover",
                        "nothing_to_recover": True,
                        "retired": [],
                        "left_alone": left_alone,
                        "summary": "No record of this project needed retiring; nothing changed.",
                    }
                stamp = utc_now_iso().replace(":", "").replace(".", "")
                entries: list[JsonObject] = []
                contents: dict[str, bytes] = {}
                for resource, found_as in retire:
                    path = self._record_path(resource)
                    data = safe_read_bytes(path)
                    contents[resource] = data
                    entries.append({"resource": resource, "found": found_as, "sha256": hashlib.sha256(data).hexdigest(), "retired_as": f"retired/{path.stem}.{stamp}.json"})
                audit_event = {
                    "event": "recovery",
                    "recovery": "records_retired",
                    "actor": actor,
                    "via": via,
                    "attestation": attestation,
                    **({"quarantine_id": quarantine_id} if quarantine_id else {}),
                    "retired": entries,
                    "left_alone": left_alone,
                    "workspace": self.config.workspace_root,
                    "config_path": self.config.config_path,
                    "current_config_sha256": self.config_sha256,
                    "time": utc_now_iso(),
                }
                # Evidence first, as in `recover`: a retirement the ledger does
                # not hold does not happen.
                try:
                    safe_append_text(self.root / "recovery.jsonl", json.dumps(redact_values(with_job_fields(audit_event), supply_secrets(self.config))) + "\n")
                except BaseException as error:
                    if isinstance(error, (KeyboardInterrupt, SystemExit)):
                        raise
                    return {"ok": False, "tool": "hardware_recover", "error_type": "recovery_audit_failed", "summary": "The retirement could not be written to the recovery ledger; no record was moved.", "backend_error": str(error), "audit_ok": False, "quarantine_id": quarantine_id, **remediation_fields("recovery_audit_failed")}
                resources = sorted(resource for resource, _ in retire if resource != self.project_key)
                released = self._base_record("released", resources)
                released.update({"recovered_at": utc_now_iso(), "safe_state_confirmed": True, "released_reason": "records_retired", **({"recovered_quarantine_id": quarantine_id} if quarantine_id else {})})
                try:
                    retired_directory = self._state_directory("coordination", "records", "retired")
                    for entry in entries:
                        resource = str(entry["resource"])
                        atomic_write_bytes(retired_directory / Path(str(entry["retired_as"])).name, contents[resource])
                        record = {**released, "owners": {}} if self.concurrent_bench and resource == self.project_key else released
                        self._write_record(resource, record)
                except BaseException as error:
                    if isinstance(error, (KeyboardInterrupt, SystemExit)):
                        raise
                    return {"ok": False, "tool": "hardware_recover", "error_type": "recovery_persist_failed", "summary": "The retirement is in the ledger but not every record could be set aside; run the same command again.", "backend_error": str(error), "retry_safe": True, **remediation_fields("recovery_persist_failed")}
                self.blocked = False
                self.audit_incident = False
                self.adopted_reason = None
                self.quarantine_id = None
                self.incident_resources.clear()
                return {
                    "ok": True,
                    "tool": "hardware_recover",
                    "retired": entries,
                    "left_alone": left_alone,
                    "safe_state_confirmed": True,
                    "actor": actor,
                    "attestation": attestation,
                    **({"recovered_quarantine_id": quarantine_id} if quarantine_id else {}),
                    "summary": (
                        f"Set aside {len(entries)} coordination record(s) of this project after operator-confirmed recovery; "
                        "each one's bytes are kept under `retired/` beside the records and named in the recovery ledger."
                    ),
                }
            finally:
                for lock in reversed(locks):
                    lock.release()
                project_lock.release()

    def close(self) -> None:
        with self._guard, (self._project_update() if self.project_lock is not None or self.leases else nullcontext()):
            if self._state == "closed":
                return
            self._state = "closing"
            errors: list[BaseException] = []
            for lease in list(self.leases.values()):
                if lease.state not in {"cleanup_required", "quarantined"}:
                    self._quarantine_registered_lease(lease, "owner_closed_with_active_lease")
                lease.state = "quarantined"
                self._persist_lease(lease)
                remaining: list[_LifetimeLock] = []
                for lock in reversed(lease.locks):
                    try:
                        lock.release()
                    except BaseException as error:
                        if lock.descriptor >= 0:
                            remaining.append(lock)
                            errors.append(error)
                lease.locks = list(reversed(remaining))
                lease.valid = False
            if self.leases:
                self._persist_project("quarantined")
            self.leases = {lease_id: lease for lease_id, lease in self.leases.items() if lease.locks}
            if self.project_lock is not None:
                try:
                    self.project_lock.release()
                except BaseException as error:
                    if self.project_lock.descriptor >= 0:
                        errors.append(error)
                if self.project_lock.descriptor < 0:
                    self.project_lock = None
            if errors:
                self._state = "cleanup_required"
                raise RuntimeError("Hardware coordinator lock cleanup failed: " + "; ".join(str(error) for error in errors)) from errors[0]
            self.leases.clear()
            # A closed owner holds nothing, run or no run: the machine-wide hold
            # must not outlive the process that took it, or a clean shutdown
            # would block the bench exactly the way a crash must not. This is the
            # path a lost MCP client takes: stdin reaches EOF, the server closes
            # its service, and an unclosed run is released here rather than
            # waiting for the operating system to reap the process.
            self.declared_resources = None
            self.declared_devices = DeviceSet()
            self.run_holds = []
            self.run_label = None
            self.run_started_at = None
            self.bench.release_all()
            self._state = "closed"

    def _acquire_lock(self, resource: str, requested: list[str], *, shared: bool = False, wait_s: float = 0.0) -> _LifetimeLock:
        path = self.lock_directory / f"{resource_digest(resource)}.lock"
        lock = _ProjectLock(path) if self.concurrent_bench and resource == self.project_key else _LifetimeLock(path, shared=shared)
        deadline = time.monotonic() + wait_s if wait_s else None
        while True:
            try:
                lock.acquire()
            except OSError as error:
                contended = isinstance(error, BlockingIOError) or (
                    os.name == "nt" and error.errno in {errno.EACCES, errno.EDEADLK}
                )
                if contended and deadline is not None and time.monotonic() < deadline:
                    time.sleep(0.01)
                    continue
                raise CoordinationError(
                    {
                        "ok": False,
                        "error_type": "resource_busy",
                        "summary": "Hardware resource is owned by another Agentic HIL process.",
                        "resources": requested,
                        "contended_resource": resource,
                        "contended_lock_id": resource_digest(resource),
                        "retry_safe": True,
                        "backend_error": str(error),
                        **remediation_fields("resource_busy"),
                    }
                ) from error
            if isinstance(lock, _ProjectLock):
                try:
                    # The record is advisory, like a machine device holder.
                    with suppress(ConfigError, OSError):
                        lock.publish_holder(self.owner_created)
                except BaseException:
                    lock.release()
                    raise
            return lock

    def _shares_discovery(self, resources: Sequence[str]) -> bool:
        # A standalone workspace keeps discovery in its probe incident records.
        # On a served bench, a named-probe incident must not claim peer probes.
        return (
            self.concurrent_bench
            and DEBUGGER_DISCOVERY_RESOURCE in resources
            and any(is_physical_resource(resource) for resource in resources)
        )

    def _lock_resource(self, resource: str, requested: list[str], shared_discovery: bool) -> _LifetimeLock:
        if shared_discovery and resource == DEBUGGER_DISCOVERY_RESOURCE:
            return self._acquire_lock(resource, requested, shared=True)
        return self._acquire_lock(resource, requested)

    def _persist_lease(self, lease: HardwareLease, state: str | None = None, incident_override: list[str] | None = None) -> None:
        record_state = state or lease.state
        resources = lease.record_resources
        incident = set(incident_override) if incident_override is not None else self.incident_resources
        if record_state in {"cleanup_required", "quarantined"} and incident:
            # Every incident marker carries the full incident resource union so
            # project record and resource markers stay recovery-consistent.
            resources = sorted(set(resources) | incident)
        record = self._base_record(record_state, resources)
        if self.concurrent_bench:
            record["owner_workspace"] = self.config.work_dir
        record.update(
            {
                "lease_id": lease.lease_id,
                "safe_state_confirmed": lease.safe_state_confirmed,
                "processes_reaped": lease.processes_reaped,
                "audit_ok": lease.audit_ok,
                "errors": list(lease.errors),
                "cleanup_events": list(lease.cleanup_events),
                "quarantine_id": lease.quarantine_id,
            }
        )
        for resource in lease.record_resources:
            self._write_record(resource, record)

    def _persist_project(self, state: str, resources: list[str] | None = None, *, leases: dict[str, HardwareLease] | None = None) -> None:
        if self.concurrent_bench and state == "active" and self.incident_stands:
            state = "cleanup_required"
        population = self.leases if leases is None else leases
        if resources is None:
            incident = state in {"cleanup_required", "quarantined"}
            resources = sorted(
                {resource for lease in population.values() for resource in (lease.record_resources if incident else lease.resources)}
                | (self.incident_resources if incident else set())
            )
        record = self._base_record(state, resources)
        record["leases"] = [lease.status() for lease in population.values()] + [lease.status() for lease_id, lease in self.incident_leases.items() if lease_id not in population]
        if state in {"cleanup_required", "quarantined"}:
            record["quarantine_id"] = self.quarantine_id
            if self.concurrent_bench and self.audit_incident:
                record["audit_ok"] = False
            if self.adopted_reason and not any(lease.status().get("cleanup_reasons") for lease in population.values()):
                # An incident with no lease left to name it. Without this the
                # record went out saying a bench was held and refusing to say
                # what for, which every automatic route reads as "unnamed" and
                # therefore refuses: the operator became the only way out of an
                # incident a reset settles.
                record["reason"] = self.adopted_reason
        if self.concurrent_bench:
            if state != "released":
                record["owner_workspace"] = self.config.work_dir
                record["shared_discovery"] = any(lease.shared_discovery for lease in population.values())
            self._replace_bench_owner(self.owner_marker, record)
        else:
            self._write_record(self.project_key, record)

    def _base_record(self, state: str, resources: list[str]) -> JsonObject:
        return {
            "version": LEASE_VERSION,
            "state": state,
            "owner_marker": self.owner_marker,
            "owner_pid": os.getpid(),
            "owner_created": self.owner_created,
            "owner_started_at": self.owner_started_at,
            "frontend": self.frontend,
            "workspace": self.ownership.workspace,
            "config_path": self.ownership.config_path,
            "config_sha256": self.config_sha256,
            "project_resource": self.project_key,
            # What this project's own policy and probe grants permit it to settle
            # without anybody at the bench, resolved here and written down.
            # Another workspace meeting this record cannot compute it: the policy
            # and the grant live in this configuration, the two configurations
            # need not agree, and a neighbour that substituted its own answer
            # would be reading #534's one question off the wrong file. Recorded
            # rather than derived is also what makes the honest silence possible,
            # because a record without this key is one written by a version whose
            # recoverable set is not the reader's.
            RECORD_RECOVERABLE_REASONS_KEY: sorted(self.recoverable_reasons(resources=resources)),
            "resources": list(resources),
            "updated_at": utc_now_iso(),
        }

    def _record_path(self, resource: str) -> Path:
        return self.record_directory / f"{resource_digest(resource)}.json"

    def _read_record(self, resource: str) -> JsonObject | None:
        # The record's absolute path lives under the environment-derived state_root
        # and must never appear in a result destined for an operator/MCP sink; the
        # resource name identifies the record safely for diagnostics.
        ownership = self.ownership if resource == self.project_key else None
        return _read_record_at(self._record_path(resource), resource, ownership=ownership)

    def _write_record(self, resource: str, record: JsonObject) -> None:
        # Masked before it reaches the disk, except the fields a record is matched
        # on: a successor finds its own project by them, so they stay as written.
        if resource == self.project_key and self.concurrent_bench and "owners" not in record:
            owners = self._bench_owners()
            if owners:
                record = {**record, "owners": owners}
        masked = redact_values(record, supply_secrets(self.config), preserve_keys=RECORD_MATCH_KEYS)
        atomic_write_text(self._record_path(resource), json.dumps(masked, indent=2) + "\n")

    def _foreign_incident_refusal(self, resource: str, record: JsonObject) -> JsonObject:
        """The refusal a neighbour's unresolved incident raises here.

        Everything below the seven fields it always carried comes out of the
        record this branch has already opened and read. It kept only the
        quarantine id, while every other quarantine refusal on this path goes
        through `_quarantined_result`, whose own comment says an acquire-time
        refusal names the reason too and not only `lease-status`: the reasons are
        what key the per-reason guidance the attach point applies to every tool
        result, and dropping them is what left the caller with a refusal that
        said nothing about the board.

        It is still a refusal, with the same `error_type` and the same summary.
        Nothing is released, nothing is adopted, and no second workspace settles
        an incident it does not own; what changes is only what the caller is
        told about where the incident lives and what would clear it."""
        entry = foreign_incident_entry(resource, record)
        return {
            "ok": False,
            "error_type": "resource_quarantined",
            "summary": "Physical resource belongs to another unresolved project incident.",
            "resource": resource,
            "cleanup_required": True,
            "quarantined": True,
            "retry_safe": False,
            "quarantine_id": record.get("quarantine_id"),
            "cleanup_reasons": entry["cleanup_reasons"],
            "project_resource": entry["project_resource"],
            **({"auto_recoverable": entry["auto_recoverable"]} if "auto_recoverable" in entry else {}),
            "next_step": foreign_incident_next_step(entry),
            **remediation_fields("resource_quarantined", FOREIGN_PROJECT_SCOPE),
        }

    def _quarantined_result(self, resources: list[str], summary: str, reasons: list[str] | None = None) -> JsonObject:
        if reasons is None:
            reasons = sorted({reason for lease in self.leases.values() for reason in lease.cleanup_reasons()})
        return {
            "ok": False,
            "error_type": "resource_quarantined",
            "summary": summary,
            "resources": resources,
            "cleanup_required": True,
            "quarantined": True,
            # The reason is what keys the signer guidance and the operator's
            # decision between retrying and walking to the bench, so an
            # acquire-time refusal names it too, not only lease-status.
            "cleanup_reasons": reasons,
            "retry_safe": False,
            "quarantine_id": self.quarantine_id,
            **remediation_fields("resource_quarantined"),
        }

    def _require_open(self) -> None:
        if self._state != "open":
            raise CoordinationError({"ok": False, "error_type": "coordination_closed", "summary": "Hardware coordinator is closed.", "side_effect_committed": False, **remediation_fields("coordination_closed")})

    def _valid_lease(self, lease: HardwareLease) -> bool:
        return (
            self._state == "open"
            and lease.valid
            and self.leases.get(lease.lease_id) is lease
            and lease.coordinator is self
            and self.project_lock is not None
            and self.project_lock.locked
            and all(lock.locked for lock in lease.locks)
        )

    def _adopt_incident(self, record: JsonObject, resources: list[str], reason: str | None = None) -> None:
        incident = record.get("quarantine_id")
        self.quarantine_id = incident if isinstance(incident, str) and incident else secrets.token_hex(16)
        self.incident_resources.update(resources)
        self.blocked = True
        recorded = record.get("reason")
        self.adopted_reason = reason or (recorded if isinstance(recorded, str) and recorded else None) or self.adopted_reason
        # Whether the inherited incident stands is the record's answer, not this
        # process's: the flag that raised it died with the owner, and the record
        # is what is left of the claim.
        self.audit_incident = self.audit_incident or record_audit_broken(record)

    def _quarantine_registered_lease(self, lease: HardwareLease, reason: str, error: object | None = None, *, audit_broken: bool = False) -> None:
        if self.quarantine_id is None:
            self.quarantine_id = secrets.token_hex(16)
        grew = not self.incident_resources.issuperset(lease.record_resources)
        self.incident_resources.update(lease.record_resources)
        lease.state = "cleanup_required"
        lease.quarantine_id = self.quarantine_id
        lease.audit_ok = lease.audit_ok and not audit_broken
        self.audit_incident = self.audit_incident or audit_broken
        details: JsonObject = {"reason": reason, "time": utc_now_iso(), "quarantine_id": self.quarantine_id}
        if error is not None:
            details.update({"error_type": type(error).__name__, "summary": str(error)})
        if not any(item.get("reason") == reason and item.get("summary") == details.get("summary") for item in lease.errors):
            lease.errors.append(details)
        self.blocked = True
        self._persist_lease(lease)
        if grew:
            # The incident union grew: re-persist markers of every other
            # quarantined lease so all markers agree on the same resource set.
            for item in self.leases.values():
                if item is not lease and item.state in {"cleanup_required", "quarantined"}:
                    self._persist_lease(item)
        self._persist_project("cleanup_required")

    def _record_matches_project(self, record: JsonObject) -> bool:
        return (
            record.get("project_resource") == self.project_key
            and record.get("workspace") == self.ownership.workspace
            and record.get("config_path") == self.ownership.config_path
        )

    def _record_matches_config(self, record: JsonObject) -> bool:
        return self._record_matches_project(record) and record.get("config_sha256") == self.config_sha256

    def _record_config_acceptable(self, record: JsonObject, accept_config_change: bool) -> bool:
        if self._record_matches_config(record):
            return True
        return accept_config_change and self._record_matches_project(record)

    def _mark_incident_resources(self, resources: list[str], reason: str, *, expected_project: str) -> None:
        locks: list[_LifetimeLock] = []
        try:
            for resource in sorted(set(resources)):
                lock = self._acquire_lock(resource, resources)
                locks.append(lock)
                marker = self._read_record(resource)
                if marker is not None and marker.get("state") not in {None, "released"} and marker.get("project_resource") != expected_project:
                    raise CoordinationError({"ok": False, "error_type": "coordination_state_invalid", "summary": "Physical resource marker belongs to a different unresolved project incident.", "resource": resource, **remediation_fields("coordination_state_invalid")})
                incident = {**self._base_record("quarantined", resources), "quarantined_at": utc_now_iso(), "reason": reason, "quarantine_id": self.quarantine_id}
                self._write_record(resource, incident)
        finally:
            for lock in reversed(locks):
                lock.release()


def _read_record_at(path: Path, resource: str, *, ownership: BenchOwnership | None = None) -> JsonObject | None:
    try:
        text = safe_read_text(path)
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError, ConfigError) as error:
        raise CoordinationError({"ok": False, "error_type": "coordination_state_invalid", "summary": "Hardware coordination state could not be read and requires operator recovery.", "resource": resource, **filesystem_error_detail(error), **remediation_fields("coordination_state_invalid")}) from error
    try:
        value = json.loads(text)
    except ValueError as error:
        raise CoordinationError({"ok": False, "error_type": "coordination_state_invalid", "summary": "Hardware coordination state is corrupted and requires operator recovery.", "resource": resource, "backend_error": str(error), **remediation_fields("coordination_state_invalid")}) from error
    if not isinstance(value, dict) or value.get("version") not in {1, LEASE_VERSION}:
        raise CoordinationError({"ok": False, "error_type": "coordination_state_invalid", "summary": "Hardware coordination state is invalid and requires operator recovery.", "resource": resource, **remediation_fields("coordination_state_invalid")})
    if value.get("version") == 1:
        value = {**value, "version": LEASE_VERSION}
        if value.get("state") in {"cleanup_required", "quarantined"}:
            value["quarantine_id"] = legacy_quarantine_id(value)
    state = value.get("state")
    resources_field = value.get("resources", [])
    owners = value.get("owners", {})
    project_fields = ("project_resource", "workspace", "config_path")
    typed = (
        (state is None or isinstance(state, str))
        and isinstance(resources_field, list)
        and all(isinstance(item, str) for item in resources_field)
        and all(value.get(field) is None or isinstance(value.get(field), str) for field in ("quarantine_id", "project_resource", "workspace", "config_path", "config_sha256", "owner_marker", "recovered_quarantine_id"))
    )
    owners_valid = isinstance(owners, dict) and (
        not owners or (
            all(isinstance(value.get(field), str) for field in project_fields)
            and (ownership is None or all(value[field] == getattr(ownership, field) for field in project_fields))
            and all(
                isinstance(owner, dict)
                and owner.get("owner_marker") == marker
                and isinstance(owner.get("state"), str)
                and isinstance(owner.get("resources"), list)
                and all(isinstance(item, str) for item in owner["resources"])
                and all(owner.get(field) == value[field] for field in project_fields)
                for marker, owner in owners.items()
            )
        )
    )
    if not (typed and owners_valid):
        raise CoordinationError({"ok": False, "error_type": "coordination_state_invalid", "summary": "Hardware coordination state has invalid field types and requires operator recovery.", "resource": resource, **remediation_fields("coordination_state_invalid")})
    return value


# The next step for an open incident that does not stand, wherever one is
# described: `lease-status`, the recovery routes, and a refusal the incident
# holds. The end of a call that settles the incident or stands it down says
# that instead.
NOT_STANDING_NEXT_STEP = "Nothing to sign for. The next hardware call settles this incident on what it reads back from the board, or stands it down."


def _with_status_sentences(status: JsonObject) -> JsonObject:
    """The lease status with the sentence a person reads first, and the next step.

    Every other result opens with a `summary`; this one carried nine facts and
    no sentence, so a clean bench rendered as `OK.` and a quarantined one as the
    containment block and nothing else, with the one command that clears it
    nowhere on the screen (#504). The sentence is derived from the facts already
    in the result and says which of the three states the bench is in: held,
    quarantined, or neither. The next step is the recovery command with this
    incident's id in it where an operator's signature is what the bench is
    waiting for, and the statement that nothing needs signing where it is not.

    Where the incident does not stand, the sentence follows `auto_recoverable`,
    which says whether a recovery action this bench allows can settle every
    reason. True, the next hardware call settles it on what it reads back; false,
    nothing runs that could, and that call stands it down unconfirmed. Saying
    "on its own evidence" beside a false field told a reader two opposite
    things about one incident.
    """
    devices = [str(item) for item in status.get("held_devices") or [] if isinstance(item, str)]
    reasons = [str(item) for item in status.get("cleanup_reasons") or [] if isinstance(item, str)]
    quarantine_id = status.get("quarantine_id")
    incident = f" under incident {quarantine_id}" if isinstance(quarantine_id, str) and quarantine_id else ""
    # A neighbour's standing incident is a fact about this bench in every one of
    # the three states below, and in two of them the sentence said the opposite
    # outright. It is appended rather than folded in, because it is a different
    # claim from the one about this project and an operator has to be able to
    # tell them apart: this project's incident is theirs to sign for, and the
    # neighbour's is not theirs to touch at all.
    standing = [entry for entry in status.get("standing_incidents") or [] if isinstance(entry, dict)]
    foreign = foreign_incident_sentence(standing)
    foreign_step = next((foreign_incident_next_step(entry) for entry in standing if entry.get("project_resource")), None)
    if status.get("cleanup_required") is True:
        opening = f"This bench is quarantined{incident}" + (f" for {', '.join(reasons)}" if reasons else "") + "."
        if status.get("incident_stands") is True:
            summary = f"{opening} The incident stands until an operator signs for the board's physical state; `quarantine_guidance` says what to check."
            next_step = (
                f"Check the board as `quarantine_guidance` describes, then run `{recovery_operator_command(str(quarantine_id) if quarantine_id else None)}`; "
                "the signature is a statement about the physical board and nothing on the bench moves until it is given."
            )
        elif status.get("auto_recoverable") is True:
            summary = f"{opening} Nothing needs signing: the next hardware call settles it on its own evidence, and `cleanup_reasons` names what it has to confirm."
            next_step = NOT_STANDING_NEXT_STEP
        else:
            summary = (
                f"{opening} Nothing needs signing: no recovery action this bench's `recovery.auto_recover` policy and probe "
                "grants allow can settle it, so the next hardware call stands it down unconfirmed, and `quarantine_guidance` "
                "says what nobody confirmed."
            )
            next_step = NOT_STANDING_NEXT_STEP
        if foreign:
            summary = f"{summary} {foreign}"
        return {**status, "summary": summary, "next_step": next_step}
    if status.get("bench_held") is True:
        held = f"This bench is held: {', '.join(devices)} under a live session." if devices else "This bench is held by a live session and no device is held under it yet."
        if foreign:
            return {**status, "summary": f"{held} {foreign}", **({"next_step": foreign_step} if foreign_step else {})}
        return {**status, "summary": f"{held} No incident is standing."}
    if foreign:
        return {**status, "summary": f"Nothing in this workspace is held or standing. {foreign}", **({"next_step": foreign_step} if foreign_step else {})}
    return {**status, "summary": "Nothing on this bench is held and no incident is standing."}


def nothing_standing_result(status: JsonObject) -> JsonObject:
    """What both recovery routes answer when no incident stands.

    An `ok` answer and not an error, because nothing went wrong: the caller
    asked to clear a quarantine and there is no quarantine, which since #216 is
    the ordinary state of a bench that had a bad run. Shaped like the
    already-idempotent "nothing needed clearing" answer so a caller that
    recovers twice, or recovers a bench a recovery action already settled, reads
    one thing in all three cases.

    ``cleanup_reasons`` travels with it when the bench has any, because a call
    that could not confirm its effect is still worth reading about; what is gone
    is the claim that somebody has to sign for it.

    An incident of this workspace's own that is open and does not stand is not
    nothing, though, and `lease-status` reports the bench quarantined under it.
    The answer says what that status says (the incident, its reasons, that it
    does not stand, that nothing needs signing and that the next hardware call
    settles it or stands it down) and that a recovery has nothing to clear
    there. It names the incident by `quarantine_id` and not in the sentence,
    because the end of a call that cannot give a lease back raises another in
    its place, and the field is what follows it. It is still a success, and
    claims no `quarantined` or `cleanup_required` of its own: the call did its
    job, which was to find nothing to clear, and an exit status or an MCP error
    flag that read it as a failed recovery would send the operator after a
    signature nobody owes."""
    reasons = [reason for reason in status.get("cleanup_reasons", []) if isinstance(reason, str)]
    result: JsonObject = {
        "ok": True,
        "tool": "hardware_recover",
        "was_quarantined": False,
        "nothing_to_recover": True,
        "resources": [],
        "summary": (
            "Nothing on this bench is standing. A quarantine is the audit halt, where a report that was never "
            "written cannot be written by a reset; every other incident proves itself at the next contact."
        ),
    }
    if reasons:
        result["cleanup_reasons"] = reasons
    standing = [entry for entry in status.get("standing_incidents") or [] if isinstance(entry, dict)]
    if status.get("cleanup_required") is True:
        opening = "This bench is quarantined" + (f" for {', '.join(reasons)}" if reasons else "")
        result.update(
            {
                "was_quarantined": True,
                "incident_stands": False,
                "quarantine_id": status.get("quarantine_id"),
                "summary": (
                    f"{opening}, and the incident does not stand: nothing needs signing, and the next hardware call "
                    "settles it on its own evidence, or stands it down. `recover` signs only for the audit halt, where "
                    "a report that was never written cannot be written by a reset; every other incident proves itself at "
                    "the next contact, so it has nothing to clear here."
                ),
                "next_step": NOT_STANDING_NEXT_STEP,
            }
        )
        if standing:
            result["standing_incidents"] = standing
            result["summary"] = f"{result['summary']} {foreign_incident_sentence(standing)}"
        return result
    # The third dead end (#531). This is the command the documented operator
    # path sends a refused caller to with the id the refusal named, and on a
    # bench held by a neighbour's incident it answered that nothing was
    # standing, which the caller had just been refused for. It still clears
    # nothing and settles nothing: a second workspace may not resolve an
    # incident it does not own, and that rule is what the quarantine is. What it
    # stops doing is contradicting the refusal.
    if standing:
        sentence = foreign_incident_sentence(standing)
        result["standing_incidents"] = standing
        result["summary"] = f"{sentence} Nothing in this workspace is standing, so there is nothing here to sign for."
        next_step = next((foreign_incident_next_step(entry) for entry in standing if entry.get("project_resource")), None)
        if next_step:
            result["next_step"] = next_step
    return result


def lease_config_sha256(config: AgenticHILConfig) -> str:
    """The configuration fingerprint a lease record is stamped with.

    Taken from the digest the load already computed over the bytes it parsed,
    never from a fresh read of the path. A second read can straddle an edit, and
    a record stamped with a document nobody parsed answers ``recover``'s question
    ("was the file the same then as it is now") wrong in both directions: it
    reports a change over an untouched file, or none over an edited one. The same
    decision is made one layer up for the report stamp; see
    ``agentic_hil.report.config_in_force``.

    The spelling stays the bare hex digest rather than ``config_digest``'s
    ``sha256:``-prefixed one. Both name the same bytes under the same algorithm,
    but they are not the same string, and records already on disk carry the bare
    form while ``_record_matches_config`` compares it literally: publishing the
    other spelling would report a change over every record written before this,
    which is the very answer this exists to get right.

    Only a configuration carrying no digest falls back to reading the file, and
    that is one that did not come from a file this process parsed.
    """
    digest = str(config.config_digest or "")
    _, _, hexdigest = digest.rpartition(":")
    return hexdigest or hashlib.sha256(safe_read_bytes(config.config_path)).hexdigest()


def project_resource(config: AgenticHILConfig) -> str:
    identity = "\0".join([os.path.normcase(str(Path(config.config_path).resolve())), os.path.normcase(str(Path(config.work_dir).resolve()))])
    return f"project:{hashlib.sha256(identity.encode('utf-8')).hexdigest()}"


# The four functions below are the coordination layer's view of a device's lock
# key. They derive nothing themselves any more: agentic_hil.devices owns the
# identity, so a backend, the reactor's declaration and a run over MCP cannot
# disagree about which lock a board falls under.
def _bound_debugger_device(config: AgenticHILConfig) -> DebuggerDevice:
    debugger = config.debugger
    if debugger is None:
        raise CoordinationError({"ok": False, "error_type": "invalid_argument", "summary": "No debugger is bound, so no probe resource can be leased.", "configured_debuggers": sorted(config.debuggers), "retry_safe": True})
    return DebuggerDevice(config_id=str(config.debugger_id), debugger=debugger)


def debugger_resource(config: AgenticHILConfig) -> str:
    return _bound_debugger_device(config).lock_key


def debugger_effect_resources(config: AgenticHILConfig, *, include_discovery: bool = True) -> tuple[str, ...]:
    # The discovery pseudo-resource is not a device: it names a host-wide
    # enumeration, and locking it machine-wide would serialize unrelated benches.
    # Every one of the debugger's own lock keys follows it, not just the primary:
    # a probe known by both a resource_id and a serial has to be held under both
    # here, or a flash under `physical:<resource_id>` would leave a bootstrap read
    # elsewhere free to take `probe:<serial>` and connect underneath it.
    keys = _bound_debugger_device(config).lock_keys
    return (DEBUGGER_DISCOVERY_RESOURCE, *keys) if include_discovery else keys


def debugger_effect_devices(config: AgenticHILConfig, *, include_discovery: bool = True) -> tuple[Device | str, ...]:
    # What a call driving the debugger hands `acquire`: the same names, with the
    # debugger left a device so that a run's declaration is checked against the
    # names it declares rather than every name it is held under. An esptool
    # entry is also held under the node the host resolves its port's name to
    # (`UartDevice.lock_keys`), and no run declares that one: spelled out, it
    # refused a run's own flash as undeclared whenever the port was configured
    # by a link. A run can declare the debugger directly. It cannot mix device
    # objects and resource names.
    debugger = _bound_debugger_device(config)
    return (DEBUGGER_DISCOVERY_RESOURCE, debugger) if include_discovery else (debugger,)


def com_resource(config: AgenticHILConfig, port_id: str) -> str:
    return UartDevice(config_id=port_id, port=config.com_ports[port_id]).lock_key


def can_resource(config: AgenticHILConfig, bus_id: str) -> str:
    return CanDevice(config_id=bus_id, bus=config.can_buses[bus_id]).lock_key


def legacy_quarantine_id(record: JsonObject) -> str:
    identity = "\0".join(str(record.get(field, "")) for field in ("owner_marker", "owner_started_at", "project_resource"))
    return "legacy-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]
