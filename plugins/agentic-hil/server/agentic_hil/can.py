from __future__ import annotations

import errno as errno_module
import importlib
import json
import math
import os
import re
import subprocess
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from agentic_hil.backends.common import command_for_log, invocation
from agentic_hil.bridge import BRIDGE_PROTOCOL_VERSION, BridgeCleanupError, ProcessBridgeSession, public_backend_result
from agentic_hil.childenv import PYTHON_INSTALL_ENV, child_environment
from agentic_hil.config import ConfigError, display_path, resolve_work_path, safe_append_text
from agentic_hil.coordination import (
    CoordinationError,
    DetachedHardwareLease,
    HardwareCoordinator,
    HardwareLease,
)
from agentic_hil.devices import DeviceError, can_device
from agentic_hil.knowledge import (
    CAN_ADAPTER_LIBRARY_MISSING_ERROR,
    CAN_CHANNEL_NOT_AVAILABLE_ERROR,
    CAN_CLASSIC_FRAME_TOO_LARGE_ERROR,
    CAN_FD_FRAME_LENGTH_INVALID_ERROR,
    CAN_FD_REMOTE_FRAME_ERROR,
    CAN_INTERFACE_DOWN_ERROR,
    CAN_INTERFACE_NOT_FOUND_ERROR,
    CAN_QUEUE_CLEAR_FAILED_ERROR,
    CAN_SEND_FAILED_ERROR,
    LISTEN_ONLY_MODE_ERROR,
    LISTEN_ONLY_UNCONFIRMED_ERROR,
    LISTEN_ONLY_UNSUPPORTED_ERROR,
    permission_denied_fields,
    permission_denied_summary,
    permission_key,
    remediation_fields,
)
from agentic_hil.process import (
    cleanup_registered_processes,
    current_process_owner,
    managed_process_owner,
    spawn_managed_process,
)
from agentic_hil.provisional import (
    cleanup_provisional_handles,
    discharge_provisional_handle,
    register_provisional_handle,
)
from agentic_hil.readuntil import until_ids, until_wait_s
from agentic_hil.report import (
    ContactMarker,
    append_jsonl_audited,
    audit_unavailable,
    logs_directory,
    mark_audit_failure,
    mark_side_effect,
    no_contact_refusal,
    overall_success,
    recommit_report_with_status,
    report_write_failed,
    safe_filename,
    timestamp_for_filename,
    utc_now_iso,
    write_report,
)
from agentic_hil.types import AgenticHILConfig, CanBusConfig, JsonObject, raised_errno

SUPPORTED_CAN_ADAPTERS = ["peak", "socketcan", "process"]
CAN_DRAIN_BATCH_LIMIT = 16
CAN_DRAIN_TIMEOUT_S = 1.0

# How far each adapter can be held to `listen_only: true`, and by what evidence.
# Read as data by `can_buses_list`, so a caller can see the scope of the
# guarantee before it starts a session rather than after a refusal.
#
# The three are genuinely different mechanisms, not one mechanism with three
# names. python-can 4.6.1 accepts a `listen_only=` keyword on exactly three
# backends (slcan, vector and nixnet), and none of them is reachable from here.
# Neither `pcan` nor `socketcan` takes that keyword, and neither rejects it: it
# lands in `**kwargs`, is forwarded to `BusABC.__init__(**kwargs: object)`, and
# is discarded without a word. That is why passing it through was never going to
# be the fix.
LISTEN_ONLY_ENFORCEMENT: dict[str, str] = {
    # PcanBus expresses listen-only as `state=BusState.PASSIVE`, which sets
    # PCAN_LISTEN_ONLY through PCANBasic. Set, re-asserted after the channel is
    # initialized, and read back from the driver before the session opens.
    "peak": "driver_verified",
    # SocketCAN's listen-only is a controller ctrlmode owned by the kernel and
    # set out of band with `ip link`. A raw CAN socket cannot change it, so here
    # the flag is a precondition that is measured, never a setting that is
    # applied.
    "socketcan": "link_verified",
    # A bridge is code this project did not write. It is told, and its `open`
    # response must say it complied; forwarding alone proves nothing.
    "process": "bridge_confirmed",
}

# `ip` is read for a *proof*, so it is not resolved off PATH: a PATH entry an
# unprivileged process can write is a PATH entry that can answer "listen-only"
# for an interface that is ACKing. These are the locations iproute2 installs to.
IP_COMMAND_PATHS = ("/sbin/ip", "/usr/sbin/ip", "/bin/ip", "/usr/bin/ip")
LINK_QUERY_TIMEOUT_S = 5.0

# Where the kernel publishes every netdev it has, one directory per interface.
# The administrative state is read here rather than through the `ip` reader below
# that already asks about this same interface, and the divergence is deliberate:
# reading a file needs no subprocess on the path that refuses a session, it
# answers on a host with no iproute2 installed at all (where the `ip` reader can
# only report that it could not look, and a non-answer may never become a
# refusal), and the two are not the same question anyway. Listen-only is a
# ctrlmode belonging to a CAN controller, which a `vcan` does not have; `IFF_UP`
# is carried by every netdev the kernel has. The `ip` reader stays where it is,
# for the one mode it was written for.
SYSFS_NET_CLASS = "/sys/class/net"
# `IFF_UP` in <linux/if.h>: the administrative up bit, and the whole of the
# signal. `operstate` is not it, and cannot be: an up `vcan` reads `unknown`
# there, because a virtual link has no carrier to report on.
IFF_UP = 0x1
# What may be joined onto SYSFS_NET_CLASS. `can_buses.<name>.channel` is whatever
# string the configuration carries, and this read turns it into a filesystem
# path, so a channel that is not a single path component names no netdev and is
# not read as one: the kernel's own interface names are at most IFNAMSIZ - 1
# characters and contain no separator or whitespace.
SOCKETCAN_INTERFACE_NAME = re.compile(r"[^\s/\\:]{1,15}")

# What may have caused each CAN refusal, keyed by the error type it answers with.
#
# One table, read from two places that have to agree: every refusal below carries
# its entry, and `classify_last_error` reads the same entry for a recorded failure
# whose type is one of these. The classifier prefers a report's own
# `likely_causes` and otherwise asks a table for them, and the tables it is handed
# are the COM port's and the bound debugger's, both keyed by their own error types
# with a generic fallback. A CAN type reached neither, so a session refused on a
# channel that is not a network device answered `inspect the COM port log for
# details`, or `inspect the debugger log for details` through a service whose
# backend is a debugger: an operator sent to read a serial or debug log that does
# not exist for this failure and would say nothing about it if it did (#517).
#
# `can_interface_down` was closed on its own in #511 by carrying these three
# strings on the refusal, and they are unchanged here: the entry is what that
# refusal now reads, so the two cannot drift into two wordings of one answer.
#
# Keyed by name and not by a `can_` prefix. The CAN error types outside this
# table keep the generic answer until each is decided on its own terms.
CAN_LIKELY_CAUSES: dict[str, list[str]] = {
    "can_participant_required": [
        "the CAN bus declares named `shares`, so the session or operation must name one configured participant",
        "the run declared the physical CAN bus without the participant resource that owns the session view",
    ],
    "can_participant_not_configured": [
        "the participant name is misspelled or was removed from `can_buses.<id>.shares`",
        "the selected participant belongs to a different CAN bus; use a name declared on this bus",
    ],
    CAN_INTERFACE_NOT_FOUND_ERROR: [
        "the SocketCAN interface was never created (`ip link add dev <dev> type can` has not been run for it, or `type vcan` for a virtual one)",
        "`can_buses.<id>.channel` names an interface this host does not have, or names it with a typo",
        "a USB CAN adapter was unplugged, and the interface it registered went away with it",
    ],
    CAN_INTERFACE_DOWN_ERROR: [
        "the interface was created and never brought up (`ip link set <dev> up` has not been run for it)",
        "the link was taken down out of band, by an operator or by a script, and nothing brought it back",
        "a USB CAN adapter was re-enumerated and its interface came back down",
    ],
    CAN_ADAPTER_LIBRARY_MISSING_ERROR: [
        "the python-can interface for this adapter is not installed (`agentic-hil[can]` installs python-can itself, and several adapters need a vendor library beside it)",
        "the vendor library this adapter is driven through is not on the library search path of the interpreter running this server",
        "the library is installed for a different Python, or for a different architecture, than the one running this server",
    ],
    CAN_CHANNEL_NOT_AVAILABLE_ERROR: [
        "the adapter is not connected, so the driver has no channel of that name to open",
        "`can_buses.<id>.channel` names a channel handle this driver does not have, and the driver's own enumeration lists the ones it does",
        "another program holds the channel, and the driver reports it unavailable for as long as that lasts",
    ],
    LISTEN_ONLY_UNSUPPORTED_ERROR: [
        "the kernel CAN controller is not in listen-only mode, which belongs to the link and is set out of band with `ip link set <dev> type can listen-only on`",
        "the interface is virtual, and a vcan has no controller, so it has no mode to be in and cannot carry the claim",
        "this python-can installation is too old to express listen-only for this adapter",
    ],
    CAN_QUEUE_CLEAR_FAILED_ERROR: [
        "the adapter stopped answering between the session opening and the queue drain, so the frames already buffered could not be read out",
        "the link went down under the open session, and every read on it fails from there on",
        "the driver or the interface was reset out of band while the queue was being drained",
    ],
    CAN_SEND_FAILED_ERROR: [
        "the interface went down under the open session, so the controller had nothing to put the frame on",
        "no other node is on the bus to acknowledge the frame, and the controller gave up retransmitting it",
        "the controller is bus-off or error-passive after earlier failed transmissions",
    ],
    # The rest of the CAN error types this path raises (#523). Every one of them
    # answered the COM port's or the bound debugger's generic line until it got a
    # row here, `can_listen_only_mode` most visibly: a bus declared to carry no
    # transmit is not a fault at all, and its refusal sent the reader to a serial
    # log. The four at the end are built by `agentic_hil.bridge` out of
    # `ProcessCanAdapterSession.error_prefix` and the kind at the call site, so
    # this table is the only place in the tree they are spelled.
    LISTEN_ONLY_MODE_ERROR: [
        "`can_buses.<id>.listen_only: true` declares this bus to be observed and not driven, so a transmit on it is refused before any driver is called",
        "the transmit was meant for a second entry: one channel may be listed twice, once `listen_only: true` to observe it and once `listen_only: false` to drive it",
        "the declaration no longer matches what this bus is for, and `can_buses.<id>.listen_only: false` is the one place that changes it",
    ],
    LISTEN_ONLY_UNCONFIRMED_ERROR: [
        "the driver took the listen-only request and would not report it back, so the mode this bus claims could not be confirmed on the controller it was opened on",
        "this adapter's python-can interface does not expose the listen-only parameter, so there is no state to read the confirmation out of",
        "the channel was opened by another program first and is in the mode that program set, which is not the one this bus asked for",
    ],
    "can_queue_clear_limit": [
        "the bus carries more traffic than the bounded drain can read out, so the receive queue refilled as fast as it was emptied",
        "`can_buses.<id>.max_buffer_frames` is small for this bus, so each drain pass reads few frames and the queue outlives the budget",
        "a node on this bus is transmitting continuously, which is a fact about the bus rather than a fault in the adapter",
    ],
    "can_read_failed": [
        "the interface went down under the open session, so every read on the socket fails from there on",
        "the adapter was unplugged or reset while the session held it open, and the driver refuses further work on the handle it left behind",
        "another program reconfigured the channel underneath this session, and the driver reports the receive path as broken",
    ],
    "can_adapter_open_failed": [
        "the adapter is not connected, or its driver is not running, so the open had nothing to attach to",
        "the channel is already open in another program, and the driver hands out one handle for it at a time",
        "the bus parameters this entry asks for cannot be applied to this adapter, `can_buses.<id>.bitrate` and `fd` among them",
    ],
    "can_adapter_close_failed": [
        "the adapter stopped answering before the session could be closed, so the close was never confirmed and the bus stays registered for a cleanup retry",
        "the driver's own shutdown raised, which leaves the channel open on a handle this session no longer controls",
        "a bridge was still running when the close was attempted, and the bus is kept until a retry confirms it is gone",
    ],
    "can_adapter_not_found": [
        "`can_buses.<id>.executable` names a file that is not there, or names it relative to a directory other than the workspace root it is resolved against",
        "the bridge program was moved or renamed after this bus entry was written",
        "the path exists and is not a regular file, a directory or a dangling link where the adapter bridge was expected",
    ],
    "can_adapter_process_start_failed": [
        "the bridge file is there and is not executable, so the operating system refused to run it",
        "the interpreter or runtime the bridge needs is not installed, so the command could not be started",
        "the directory the bridge is started in no longer exists, or this account may not spawn a process there",
    ],
    "can_adapter_invalid_response": [
        "the bridge answered in a shape this protocol cannot read, so what it did on the bus for that request cannot be accounted for",
        "the bridge writes something other than one JSON object per line on its output, a log line or a banner among the answers",
        "the bridge and this adapter disagree about the fields an answer carries, which is a version skew between the two",
    ],
    "can_adapter_protocol_unsupported": [
        "the bridge speaks an older protocol version than this adapter requires, and the open response is where the two are compared",
        "the bridge answered the open with fields this protocol does not define, so its answer cannot be read as a version 2 open result",
        "a program that is not a CAN adapter bridge at all is configured as one, and its first answer happened to parse",
    ],
    "can_backend_not_available": [
        "python-can is not installed for the interpreter running this server, and `agentic-hil[can]` is what installs it",
        "this server runs on a different interpreter than the one the backend was installed into",
        "the installation is broken rather than absent, and importing the backend raises where the driver bindings are loaded",
    ],
    "can_bus_not_configured": [
        "`can_buses` in the authoritative configuration has no entry under this id, and the ids it does have are listed beside this refusal",
        "the bus id is spelled differently here than in `can_buses`, a hyphen for an underscore or a differing case",
        "a configuration reload removed this bus, or a different configuration file is authoritative for this project than the one that declared it",
    ],
    CAN_FD_REMOTE_FRAME_ERROR: [
        "the frame was built for a classic bus and sent on one configured `fd: true`, where the bit that would mark it remote is the bit that marks it FD",
        "`rtr: true` was carried over from a template, and a remote request has no meaning on this bus",
        "the frame was meant for a second `can_buses` entry on this channel that is not configured `fd: true`",
    ],
    CAN_CLASSIC_FRAME_TOO_LARGE_ERROR: [
        "the payload is longer than the eight bytes a classic CAN frame carries, and this bus is not configured `fd: true`",
        "`can_buses.<id>.fd: true` is what a payload of this size needs, on a bus and a controller that can carry FD frames",
        "the payload was assembled for an FD bus and sent on the classic entry for the same channel",
    ],
    CAN_FD_FRAME_LENGTH_INVALID_ERROR: [
        "CAN FD carries a discrete set of payload lengths, and a length between two of them has no DLC code to be sent as",
        "the payload was padded to a round number of bytes rather than to the next length the standard defines",
        "the payload was built for a classic bus, where any length up to eight bytes is legal, and sent on this FD one",
    ],
    "can_adapter_timeout": [
        "the bridge did not answer within `can_buses.<id>.timeout_s`, and what it did on the bus in that time is the bridge's to know",
        "the bridge is blocked on the bus or on its own driver, so the answer is late rather than absent",
        "the adapter stopped responding under the bridge, and the bridge is still waiting on it as this request timed out",
    ],
    "can_adapter_process_exited": [
        "the bridge is no longer running: it exited, or it was killed, after this bus was opened",
        "the bridge ended itself on an error of its own, and its last output is captured beside this refusal",
        "this session was already closed, so the request had no running bridge left to be written to",
    ],
    "can_adapter_invalid_request": [
        "the request could not be written to the bridge, whose input stream was closed under this session",
        "the frame carried a value that cannot be written as JSON, so nothing was handed to the bridge",
        "the bridge ended between the check on it and the write, and the pipe to it was already gone",
    ],
    "can_adapter_close_interrupted": [
        "the close request to the bridge was interrupted, so whether the bridge left the bus is unknown and it is kept for a cleanup retry",
        "the server was stopped while this bus was being closed, and the interrupt reached the close before the bridge answered",
        "the bridge took longer over the close than the session waited, and it may still be on the bus",
    ],
}


def can_likely_causes(error_type: object) -> JsonObject:
    """``{"likely_causes": [...]}`` for a CAN error type, or ``{}`` for any other.

    Spread into a refusal the way `remediation_fields` is, so that a type the
    table does not key adds nothing rather than an empty list: a refusal carrying
    ``likely_causes: []`` would read as "nothing may have caused this", and would
    also take the classifier's own lookup away from it.
    """
    causes = CAN_LIKELY_CAUSES.get(error_type) if isinstance(error_type, str) else None
    return {"likely_causes": list(causes)} if causes else {}


@dataclass(frozen=True)
class CanFrame:
    id: int
    extended: bool
    rtr: bool
    data: bytes


class CanAdapterSession(Protocol):
    adapter_name: str

    def send(self, frame: CanFrame) -> JsonObject: ...

    def read(self, max_frames: int, wait_timeout_s: float) -> JsonObject: ...

    def close(self) -> JsonObject | None: ...

    def status(self) -> JsonObject: ...


class CanBusSession:
    def __init__(self, bus_id: str, bus_config: CanBusConfig, adapter_session: CanAdapterSession, log_path: str, lease: HardwareLease | None = None, contact: ContactMarker | None = None, participant: str | None = None):
        self.bus_id = bus_id
        self.participant = participant
        self.bus_config = bus_config
        self.adapter_session = adapter_session
        self.log_path = log_path
        self.started_at = utc_now_iso()
        self.active = True
        self.audit_broken = False
        self.lease = lease or DetachedHardwareLease()
        self.safe_state_confirmed = False
        self.process_reaped = False
        # Set once nothing is left to close: the adapter closed, or its bridge
        # process is gone. A stop retried for the lease alone then does not
        # close and log the adapter again.
        self.handle_closed = False
        # A supplied marker is authoritative and is never written over here. One
        # caller builds a session around a bridge that refused honestly and then
        # would not close (a live child process, and no bus contact), and a
        # constructor that "helpfully" recorded contact for it would put a time
        # into that report for something that never happened.
        #
        # Only the marker-less case is filled in, which is the direct
        # construction in tests: those describe an open bus, so that is what
        # their marker says.
        self.contact = contact if contact is not None else ContactMarker()
        if contact is None:
            self.contact.record("can_adapter_opened")


class BrokerCanAdapterSession:
    """Adapt one named broker participant to the CAN service session interface."""

    adapter_name = "broker"

    def __init__(self, participant):
        self.participant = participant
        self.active = True
        self.detach_unconfirmed = False
        # The first transport failure of this connection, kept. After a timeout
        # the broker's late answer is still in the pipe and would be read as the
        # answer to the next request, so no request is put after one: every later
        # send, read and status answers this failure until the session is stopped.
        self.broker_failure: JsonObject | None = None

    def _broker_failed(self, error: BaseException) -> JsonObject:
        from agentic_hil.canbroker import broker_request_failure

        if self.broker_failure is None:
            name = getattr(self.participant, "name", None)
            self.broker_failure = broker_request_failure(error, str(getattr(self.participant, "bus_id", "")), str(name) if name is not None else "")
        return dict(self.broker_failure)

    def send(self, frame: CanFrame) -> JsonObject:
        from agentic_hil.canbroker import ParticipantError

        if self.broker_failure is None:
            try:
                return self.participant.send(frame.id, frame.data, extended=frame.extended, rtr=frame.rtr)
            except (ParticipantError, OSError, EOFError) as error:
                self._broker_failed(error)
        # The request may have reached the broker, and the broker the bus, so
        # what became of the frame is unknown, as on any send left unanswered.
        return {**(self.broker_failure or {}), "ok": False, "side_effect_status": "unknown", "retry_safe": False}

    def read(self, max_frames: int, wait_timeout_s: float) -> JsonObject:
        from agentic_hil.canbroker import ParticipantError

        result: JsonObject | None = None
        if self.broker_failure is None:
            try:
                result = self.participant.read(max_frames, wait_timeout_s)
            except (ParticipantError, OSError, EOFError) as error:
                self._broker_failed(error)
        if result is None:
            # A read puts nothing on the bus. Frames the broker may have handed
            # out in an answer that never arrived are lost to this view, not sent.
            return {**(self.broker_failure or {}), "ok": False, "side_effect_committed": False, "side_effect_status": "not_started", "retry_safe": False}
        frames = result.get("frames") if isinstance(result.get("frames"), list) else []
        result["frames"] = [{key: value for key, value in frame.items() if key in {"id", "extended", "rtr", "data_hex", "dlc", "frame_seq", "origin", "delivery_status"}} for frame in frames if isinstance(frame, dict)]
        for frame in result["frames"]:
            frame.setdefault("dlc", len(bytes.fromhex(str(frame.get("data_hex", "")))))
        return result

    def close(self) -> JsonObject:
        result = self.participant.detach()
        self.active = False
        if result.get("ok") is not True or result.get("broker_unreachable") is True:
            self.detach_unconfirmed = True
        return {
            **result,
            # This session owns only its broker connection. A confirmed detach
            # is the safe-state proof for that participant; it never owns the
            # shared broker process, so there is no broker process to reap.
            "safe_state_confirmed": not self.detach_unconfirmed,
            "process_reaped": True,
        }

    def status(self) -> JsonObject:
        if not self.active:
            return {"ok": True, "active": False, "detached": True, "cleanup_required": self.detach_unconfirmed}
        from agentic_hil.canbroker import ParticipantError

        if self.broker_failure is not None:
            return dict(self.broker_failure)
        try:
            result = self.participant.status()
        except (ParticipantError, OSError, EOFError) as error:
            # Not `active: false`: the session is still registered and holds its
            # lease, and the call that meets the failure names it. Stopping the
            # session is what ends it.
            return self._broker_failed(error)
        return {**result, "active": result.get("abort") is None and result.get("bus_gated") is not True}


def broker_incident_scope(result: JsonObject) -> str | None:
    """Read the broker's nested abort scope while preserving its public result."""
    abort = result.get("abort")
    scope = abort.get("scope") if isinstance(abort, dict) else result.get("incident_scope")
    if scope in {"bus", "participant"}:
        return str(scope)
    if result.get("bus_gated") is True or result.get("error_type") == "can_bus_incident":
        return "bus"
    if result.get("error_type") == "can_participant_incident":
        return "participant"
    return None


def backend_remediation_fields(result: JsonObject) -> JsonObject:
    """The advice for a refusal a backend answered, by its type.

    A `permission_denied` the broker answers names the key it read closed under
    `permission`; the advice for that key is the one the server's own refusal
    carries, and without the key the keyed entry has nothing to say (#657)."""
    permission = result.get("permission")
    return remediation_fields(result.get("error_type"), permission=permission if isinstance(permission, str) and permission else None)


def socketcan_bitrate_honesty_fields(bus_config: CanBusConfig) -> JsonObject:
    """Whether this bus's ``bitrate`` is a fact this session set, said honestly.

    Empty for a bus that actually opens through PCANBasic and for `process`. On
    such a `peak` bus, `PcanBus.__init__` maps `bitrate` to a driver baud-rate
    constant and hands it to `PCANBasic.Initialize`, which is what actually
    configures the channel: the value reported is the value applied. A
    `process` bridge is told the rate in its own `open` request and is the
    party that would apply it; that is unchanged here.

    Not empty for a bus that opens through `socketcan` -- whether configured
    that way directly, or a `peak` bus whose channel names a Linux kernel
    netdev instead of a PCANBasic handle (`effective_can_adapter`,
    `peak_channel_uses_socketcan`) and is routed to the same backend. Neither
    takes a `bitrate` argument: Linux CAN bit timing is netdev state, set with
    `ip link set <dev> type can bitrate <rate>` before this process ever opens
    a socket, so a `bitrate` this call put in `can.Bus(**kwargs)` landed in
    `**kwargs` and was dropped without a word, the same shape of no-op
    `listen_only` would have been on this backend. Reporting the configured
    value next to an open session implied this call had set it. It had not,
    and does not try to: setting Linux bit timing from here would mean a raw
    `CAN_RAW` socket reaching for `ip link` behind the operator's back, on an
    interface bit timing is not this session's to own. `bitrate_verified:
    false` says so next to the number, rather than leaving the number to imply
    it on its own.
    """
    if effective_can_adapter(bus_config) != "socketcan":
        return {}
    return {
        "bitrate_verified": False,
        "bitrate_note": (
            "python-can's SocketCAN backend does not accept `bitrate`; Linux CAN bit timing belongs to the "
            "interface and is set outside this session, typically with `ip link set <dev> type can bitrate "
            "<rate>`. The `bitrate` above is this bus's configuration, not a measurement of what the interface is "
            "actually running at."
        ),
    }


class CanBusService:
    def __init__(self, config: AgenticHILConfig, coordinator: HardwareCoordinator | None = None):
        self.config = config
        self.coordinator = coordinator or HardwareCoordinator(config, "can-service")
        self._owns_coordinator = coordinator is None
        self.sessions: dict[tuple[str, str | None], CanBusSession] = {}

    def reconfigure(self, config: AgenticHILConfig) -> None:
        # Unreachable with a session open, and kept for the day it is not. The
        # description reload is the only caller, and it refuses with
        # config_reload_in_open_run as soon as this server holds one lease; a CAN
        # session holds one from before its bus is opened until after its
        # release is confirmed, so the stop below cannot be written while there
        # is a session to write it for.
        #
        # The comparison is not a permission check. A reload revokes nothing:
        # every entry it builds carries the grants parsed at startup, so for a
        # bus this server already knows, the permissions block of the new entry
        # is the one the session is already holding, and what can differ is a
        # description field or the entry disappearing.
        #
        # The loop stays because it is the local fail-safe. If that refusal is
        # ever narrowed to the sections nothing holds, this is what keeps a held
        # device name meaning the same physical board.
        for key, session in list(self.sessions.items()):
            if config.can_buses.get(session.bus_id) != session.bus_config:
                self._stop_session(session, "config_reloaded")
                self.sessions.pop(key, None)
        self.config = config

    def list_buses(self) -> JsonObject:
        buses: JsonObject = {}
        for bus_id, bus_config in self.config.can_buses.items():
            sessions = [session for (session_bus, _), session in self.sessions.items() if session_bus == bus_id]
            active = [session for session in sessions if self._session_is_active(session)]
            status = self._bus_status(bus_config, active[0] if active else (sessions[0] if sessions else None))
            if bus_config.shares:
                status["active_participants"] = sorted(session.participant for session in active if session.participant is not None)
            buses[bus_id] = status
        summary = f"{len(buses)} configured CAN bus(es)."
        shared = sum(1 for bus_config in self.config.can_buses.values() if bus_config.shares)
        if shared:
            # Said in the summary as well as per bus: the summary is the line an
            # agent reads first, and "shareable" without the rest of the sentence
            # is the claim this listing must not make.
            summary += f" {shared} shared bus(es) support named participant sessions."
        return {"ok": True, "tool": "can_buses_list", "buses": buses, "supported_adapters": SUPPORTED_CAN_ADAPTERS, "summary": summary}

    def session_start(self, bus_id: str, clear_rx_queue: bool = True, participant: str | None = None) -> JsonObject:
        if not isinstance(bus_id, str) or not isinstance(clear_rx_queue, bool):
            return self._write_report({"ok": False, "tool": "can_session_start", "error_type": "invalid_argument", "summary": "bus_id must be a string and clear_rx_queue must be a boolean.", "side_effect_committed": False})
        if participant is not None:
            return self._participant_session_start(bus_id, participant, clear_rx_queue)
        bus = self._configured_bus(bus_id, "can_session_start")
        if not bus["ok"]:
            return self._write_report(bus)
        if bus["bus_config"].shares:
            return self._write_report({"ok": False, "tool": "can_session_start", "bus_id": bus_id, "error_type": "can_participant_required", "summary": "This bus declares shares:; name the participant view opened by this session.", "configured_participants": sorted(bus["bus_config"].shares), "side_effect_committed": False, **remediation_fields("can_participant_required")})
        bus_permissions = bus["bus_config"].permissions
        if not self.config.can_read_allowed(bus["bus_config"]) and not bus_permissions.allow_write:
            return self._write_report(self._permission_denied("can_session_start", "Reading and writing this CAN bus are disabled by the authoritative config.", bus_id, "allow_read"))
        if clear_rx_queue and not self.config.can_read_allowed(bus["bus_config"]):
            return self._write_report(self._permission_denied("can_session_start", "Clearing this CAN bus receive queue requires permissions.allow_read on the bus.", bus_id, "allow_read"))
        key = (bus_id, None)
        existing = self.sessions.get(key)
        if existing and self._session_is_active(existing):
            if clear_rx_queue:
                cleared = self._drain_rx_queue(existing)
                if not cleared["ok"]:
                    return self._write_report(cleared)
            return self._write_report({"ok": True, "tool": "can_session_start", "bus_id": bus_id, "already_active": True, "frames_drained": cleared.get("frames_drained", 0) if clear_rx_queue else 0, "session": self._session_status(existing), "summary": "CAN bus session is already active."})
        if existing:
            retired = self._retire_session(existing)
            if retired is not None:
                return retired
        bus_config = bus["bus_config"]
        try:
            log_path = str(Path(logs_directory(self.config)) / f"can-{timestamp_for_filename()}-{safe_filename(bus_id, 'bus')}.jsonl")
            safe_append_text(log_path, "")
        except (ConfigError, OSError) as error:
            return audit_unavailable("can_session_start", error)
        try:
            lease = self.coordinator.acquire(can_device(self.config, bus_id))
        except CoordinationError as error:
            # A second session on a bus with `shares:` meets exactly this refusal,
            # and it is where the agent that trusted the advertisement finds out
            # why: the fields say the bus is declared shareable and taken whole.
            return self._write_report({"tool": "can_session_start", "bus_id": bus_id, "side_effect_committed": False, **error.result, **sharing_advertisement(bus_config)})
        contact = ContactMarker()
        try:
            with managed_process_owner(self.coordinator.owner_marker):
                opened = open_adapter(self.config, bus_id, bus_config, False, contact)
        except BaseException as error:
            # An interrupt that lands before the adapter joined the bus has
            # nothing to contain, and the marker is what says so, including for
            # a bridge, which answers "cannot tell" rather than "no" and keeps
            # its quarantine on that basis. A release that will not confirm is an
            # unknown of its own and quarantines too.
            if not contact.proves_no_contact or not lease.release():
                lease.quarantine("can_open_interrupted", error)
            raise
        if not opened["ok"]:
            if opened.get("cleanup_required") and isinstance(opened.get("session"), ProcessCanAdapterSession):
                session = CanBusSession(bus_id, bus_config, opened["session"], log_path, lease, contact)
                session.active = False
                self.sessions[(bus_id, None)] = session
                # The bridge child would not be cleaned up. The session stays
                # registered holding its lease, exactly as a live session does,
                # and the refusal below carries the reason and its remediation.
                # No incident: the next `can_session_start` tears this session
                # down before it opens anything, and whether that succeeds is
                # the answer this reason was waiting for.
                lease.record_cleanup_event("can_open_cleanup_unconfirmed", opened.get("cleanup_error"))
            failure = {key: value for key, value in opened.items() if key != "session"}
            # Consulted before the backend's own claim, and only ever widening
            # the refusal: an open that never reached a controller is a refusal
            # whatever ended it, and a `cleanup_required` bridge child keeps its
            # registered session because a process that is still running can
            # still act.
            failure = no_contact_refusal({**failure, **contact.report_fields()}, contact)
            if opened.get("cleanup_required"):
                return self._write_report(failure)
            safe_to_release = failure.get("side_effect_committed") is False or failure.get("cleanup_confirmed") is True
            if not safe_to_release:
                # An open whose own teardown is unconfirmed, the PCAN
                # `SetValue`-after-`Initialize` family included. Recorded under
                # the same reason, with the same remediation in the refusal, and
                # the bus is not held for it: an adapter that is really still on
                # the bus makes the next open fail, and one that is not makes it
                # succeed.
                lease.record_cleanup_event("can_open_cleanup_unconfirmed", opened.get("backend_error"))
            return self._write_unattached_lease_report(failure, lease, release_if_safe=True)
        adapter_session = opened["session"]
        adapter_provisional = register_provisional_handle(self.coordinator.owner_marker, f"can-adapter:{bus_id}", adapter_session.close)
        try:
            session = CanBusSession(bus_id, bus_config, adapter_session, log_path, lease, contact)
        except BaseException as error:
            try:
                adapter_session.close()
            except BaseException as close_error:
                lease.quarantine("can_session_setup_cleanup_unconfirmed", close_error)
                raise RuntimeError(f"CAN session setup failed and adapter cleanup remains unconfirmed: {close_error}") from error
            discharge_provisional_handle(adapter_provisional)
            lease.release()
            raise
        discharge_provisional_handle(adapter_provisional)
        self.sessions[(bus_id, None)] = session
        cleared: JsonObject = {"ok": True, "frames_drained": 0}
        if clear_rx_queue and self.config.can_read_allowed(bus_config):
            try:
                cleared = self._drain_rx_queue(session)
                if not overall_success(cleared):
                    if cleared.get("audit_ok") is False:
                        session.audit_broken = True
                    raise RuntimeError(str(cleared.get("summary", cleared.get("error_type", "CAN queue clear failed."))))
            except BaseException as error:
                try:
                    self._stop_session(session, "start_failed", defer_release=True)
                except BaseException as close_error:
                    written = self._write_report({"ok": False, "tool": "can_session_start", "bus_id": bus_id, "error_type": "can_adapter_close_failed", "summary": "CAN initialization failed and the session remains registered for cleanup retry.", "backend_error": str(close_error), **remediation_fields("can_adapter_close_failed"), **can_likely_causes("can_adapter_close_failed")})
                    if isinstance(error, (KeyboardInterrupt, SystemExit)):
                        error.args = (*error.args, f"Cleanup error: {close_error}")
                        raise error from close_error
                    if isinstance(close_error, (KeyboardInterrupt, SystemExit)):
                        raise
                    return written
                failure = {**cleared, "ok": False, "tool": "can_session_start", "bus_id": bus_id, "summary": "CAN receive queue could not be cleared; the adapter was closed.", "backend_error": str(error), "cleanup_confirmed": True}
                written = self._write_report(failure)
                if written.get("audit_ok") is False:
                    return written
                if not session.lease.release(safe_state_confirmed=session.safe_state_confirmed, processes_reaped=session.process_reaped):
                    return self._write_report({"ok": False, "tool": "can_session_start", "bus_id": bus_id, "error_type": "can_adapter_close_failed", "summary": "CAN lease release remained unconfirmed.", "cleanup_required": True, **remediation_fields("can_adapter_close_failed"), **can_likely_causes("can_adapter_close_failed")})
                self.sessions.pop((bus_id, None), None)
                if isinstance(error, (KeyboardInterrupt, SystemExit)):
                    raise error
                return recommit_report_with_status(self.config, written, session.lease.status())
        bitrate_honesty = socketcan_bitrate_honesty_fields(bus_config)
        audit_error = append_jsonl_audited(self.config, session.log_path, {"event": "start", "bus_id": bus_id, "adapter": bus_config.adapter, "channel": bus_config.channel, "bitrate": bus_config.bitrate, **bitrate_honesty})
        result = {"ok": True, "tool": "can_session_start", "bus_id": bus_id, "already_active": False, "adapter": adapter_session.adapter_name, "adapter_result": public_backend_result(opened), "frames_drained": cleared.get("frames_drained", 0), "session": self._session_status(session), "summary": "CAN bus session started.", **bitrate_honesty}
        if audit_error is not None:
            session.audit_broken = True
            with suppress(BaseException):
                self._stop_session(session, "audit_failed")
            result["cleanup_required"] = True
        return self._write_report(mark_audit_failure(result, audit_error) if audit_error is not None else result)

    def _participant_session_start(self, bus_id: str, participant: str, clear_rx_queue: bool) -> JsonObject:
        bus = self._configured_bus(bus_id, "can_session_start")
        if not bus["ok"]:
            return self._write_report(bus)
        bus_config = bus["bus_config"]
        if not isinstance(participant, str) or not participant:
            return self._write_report({"ok": False, "tool": "can_session_start", "bus_id": bus_id, "error_type": "invalid_argument", "summary": "participant must be a non-empty configured share name."})
        share = bus_config.shares.get(participant)
        if share is None:
            return self._write_report({"ok": False, "tool": "can_session_start", "bus_id": bus_id, "participant": participant, "error_type": "can_participant_not_configured", "summary": "The authoritative config declares no such participant view on this CAN bus.", "configured_participants": sorted(bus_config.shares), "side_effect_committed": False, "retry_safe": False, **remediation_fields("can_participant_not_configured")})
        read_allowed = self.config.can_read_allowed(bus_config) and (self.config.read_free or share.permissions.allow_read)
        write_allowed = bus_config.permissions.allow_write and share.permissions.allow_write
        if not read_allowed and not write_allowed:
            permission = "allow_read" if not self.config.can_read_allowed(bus_config) else "allow_read"
            is_share = self.config.can_read_allowed(bus_config) and not share.permissions.allow_read and not write_allowed
            return self._write_report(self._permission_denied("can_session_start", "Reading and writing this CAN participant are disabled by the authoritative config.", bus_id, permission, participant if is_share else None))
        key = (bus_id, participant)
        existing = self.sessions.get(key)
        if existing and self._session_is_active(existing):
            return self._write_report({"ok": True, "tool": "can_session_start", "bus_id": bus_id, "participant": participant, "already_active": True, "frames_drained": 0, "session": self._session_status(existing), "summary": "CAN participant session is already active."})
        if existing:
            retired = self._retire_session(existing)
            if retired is not None:
                return retired
        try:
            log_path = str(Path(logs_directory(self.config)) / f"can-{timestamp_for_filename()}-{safe_filename(bus_id, 'bus')}-{safe_filename(participant, 'participant')}.jsonl")
            safe_append_text(log_path, "")
        except (ConfigError, OSError) as error:
            return audit_unavailable("can_session_start", error)
        try:
            lease = self.coordinator.acquire(can_device(self.config, bus_id, participant))
        except (CoordinationError, DeviceError) as error:
            return self._write_report({"tool": "can_session_start", "bus_id": bus_id, "participant": participant, "side_effect_committed": False, **error.result})
        try:
            from agentic_hil.canbroker import ParticipantError, attach_participant

            attached = attach_participant(self.config, bus_id, participant, mutex=self.coordinator.bench, lock_already_held=True)
        except BaseException as error:
            if isinstance(error, ParticipantError):
                result = {"tool": "can_session_start", "bus_id": bus_id, "participant": participant, "side_effect_committed": False, **remediation_fields(error.result.get("error_type")), **error.result}
                lease.release()
                return self._write_report(result)
            lease.quarantine("can_participant_attach_unconfirmed", error)
            raise
        adapter_session = BrokerCanAdapterSession(attached)
        session = CanBusSession(bus_id, bus_config, adapter_session, log_path, lease, participant=participant)
        self.sessions[key] = session
        audit_error = append_jsonl_audited(self.config, log_path, {"event": "start", "bus_id": bus_id, "participant": participant, "adapter": "broker", "clear_rx_queue_requested": clear_rx_queue, "frames_drained": 0})
        result = {"ok": True, "tool": "can_session_start", "bus_id": bus_id, "participant": participant, "already_active": False, "adapter": "broker", "frames_drained": 0, "session": self._session_status(session), "summary": "CAN participant session started."}
        if audit_error is not None:
            session.audit_broken = True
            with suppress(BaseException):
                self._stop_session(session, "audit_failed")
            result["cleanup_required"] = True
        return self._write_report(mark_audit_failure(result, audit_error) if audit_error is not None else result)

    def session_stop(self, bus_id: str, participant: str | None = None) -> JsonObject:
        bus = self._configured_bus(bus_id, "can_session_stop")
        if not bus["ok"]:
            return self._write_report(bus)
        key = (bus_id, participant)
        configured = self.config.can_buses.get(bus_id)
        if configured is not None and configured.shares and participant is None:
            return self._write_report({"ok": False, "tool": "can_session_stop", "bus_id": bus_id, "error_type": "can_participant_required", "summary": "This bus is shared; name the participant whose session this call stops.", "configured_participants": sorted(configured.shares), "side_effect_committed": False, **remediation_fields("can_participant_required")})
        if configured is not None and participant is not None and participant not in configured.shares:
            # Refused as the other CAN tools refuse it. Looked up instead, a name
            # the config does not declare finds no session and answers "was not
            # active" while the session it was meant to stop still holds the bus.
            return self._write_report({"ok": False, "tool": "can_session_stop", "bus_id": bus_id, "participant": participant, "error_type": "can_participant_not_configured", "summary": "The authoritative config declares no such participant view on this CAN bus.", "configured_participants": sorted(configured.shares), "side_effect_committed": False, "retry_safe": False, **remediation_fields("can_participant_not_configured")})
        session = self.sessions.get(key)
        if session is None:
            return self._write_report({"ok": True, "tool": "can_session_stop", "bus_id": bus_id, "was_active": False, "summary": "CAN bus session was not active."})
        try:
            audit_error = self._stop_session(session, "requested", defer_release=True)
        except Exception as error:
            if session.handle_closed and not session.audit_broken:
                return self._end_unconfirmed_close(session, "can_session_stop", error)
            return self._audit_broken_close({"ok": False, "tool": "can_session_stop", "bus_id": bus_id, "error_type": "can_adapter_close_failed", "summary": "CAN bus session could not be closed and remains registered for cleanup retry.", "backend_error": str(error), **remediation_fields("can_adapter_close_failed"), **can_likely_causes("can_adapter_close_failed")}, session)
        result = {"ok": True, "tool": "can_session_stop", "bus_id": bus_id, **({"participant": session.participant} if session.participant is not None else {}), "was_active": True, "session": self._session_status(session), "summary": "CAN bus session stopped."}
        written = self._write_report(mark_audit_failure(result, audit_error) if audit_error is not None else result)
        if written.get("audit_ok") is False:
            # The adapter is closed and the ledger is broken. The lease goes
            # into the standing incident, so the operator's `recover` can sign
            # it while this server runs, and the session has nothing left to stop.
            if self.coordinator.hand_over_to_incident(session.lease):
                self.sessions.pop(key, None)
            return {**written, "cleanup_required": True, "quarantined": True}
        held = self._end_session_lease(session, "can_session_stop", safe_state_confirmed=session.safe_state_confirmed, processes_reaped=session.process_reaped)
        if held is not None:
            return held
        self.sessions.pop(key, None)
        return recommit_report_with_status(self.config, written, session.lease.status())

    def send(self, bus_id: str, payload: JsonObject, participant: str | None = None) -> JsonObject:
        bus = self._configured_bus(bus_id, "can_send")
        if not bus["ok"]:
            return self._write_report(bus)
        # Mode before permission, and the order is the contract rather than an
        # accident of layout. `allow_write: true` on a `listen_only: true` bus is
        # a configuration that says two incompatible things, and answering it
        # with `permission_denied` would name the half that is not the problem:
        # the reader would grant the permission it already has. So the bus's own
        # claim is settled first and the permission is never reached.
        mode = listen_only_send_refusal(bus_id, bus["bus_config"])
        if mode is not None:
            return self._write_report(mode)
        if not bus["bus_config"].permissions.allow_write:
            return self._write_report(self._permission_denied("can_send", "Writing to this CAN bus is disabled by the authoritative config.", bus_id, "allow_write"))
        session_result = self._active_session(bus_id, "can_send", participant)
        if not session_result["ok"]:
            return self._write_report(session_result)
        session = session_result["session"]
        if session.participant is not None and not session.bus_config.shares[session.participant].permissions.allow_write:
            return self._write_report(self._permission_denied("can_send", "Writing to this CAN participant is disabled by the authoritative config.", bus_id, "allow_write", session.participant))
        parsed = payload_frame(session.bus_config, payload)
        if not parsed["ok"]:
            parsed["bus_id"] = bus_id
            return self._write_report(parsed)
        frame = parsed["frame"]
        try:
            sent = session.adapter_session.send(frame)
        except BaseException as error:
            session.lease.quarantine("can_send_effect_unconfirmed", error)
            raise
        if not sent["ok"]:
            if session.participant is not None and broker_incident_scope(sent) == "bus":
                session.lease.quarantine("can_send_effect_unconfirmed", sent)
            # The causes go in ahead of `**sent` so that a backend answering with
            # its own keeps them: the direct python-can adapter does, and a
            # process bridge is code this project did not write and need not.
            # Both are the same error type to the caller, so both name the same
            # causes about the bus (#517).
            result = {"tool": "can_send", "bus_id": bus_id, **({"participant": session.participant} if session.participant is not None else {}), "adapter": session.adapter_session.adapter_name, "frame": frame_result(frame), "log_path": display_path(self.config, session.log_path), **backend_remediation_fields(sent), **can_likely_causes(sent.get("error_type")), **sent}
            if result.get("side_effect_committed") is not False and result.get("side_effect_status") is None:
                result.update({"side_effect_status": "unknown", "cleanup_required": True})
            audit_error = append_jsonl_audited(self.config, session.log_path, {"event": "error", "direction": "tx", **result})
            return self._write_report(mark_audit_failure(result, audit_error) if audit_error is not None else result)
        result = {"ok": True, "tool": "can_send", "bus_id": bus_id, **({"participant": session.participant} if session.participant is not None else {}), "adapter": session.adapter_session.adapter_name, "frame": frame_result(frame), "adapter_result": public_backend_result(sent), "log_path": display_path(self.config, session.log_path), "summary": "CAN frame sent."}
        audit_error = append_jsonl_audited(self.config, session.log_path, {"direction": "tx", **result})
        return self._write_report(mark_audit_failure(result, audit_error) if audit_error is not None else result)

    def read(self, bus_id: str, max_frames: object | None = None, wait_timeout_s: object | None = None, until_id: object | None = None, participant: str | None = None) -> JsonObject:
        bus = self._configured_bus(bus_id, "can_read")
        if not bus["ok"]:
            return self._write_report(bus)
        if not self.config.can_read_allowed(bus["bus_config"]):
            return self._write_report(self._permission_denied("can_read", "Reading this CAN bus is disabled by the authoritative config.", bus_id, "allow_read"))
        session_result = self._active_session(bus_id, "can_read", participant)
        if not session_result["ok"]:
            return self._write_report(session_result)
        session = session_result["session"]
        if session.participant is not None and not session.bus_config.shares[session.participant].permissions.allow_read and not self.config.read_free:
            return self._write_report(self._permission_denied("can_read", "Reading this CAN participant is disabled by the authoritative config.", bus_id, "allow_read", session.participant))
        try:
            parsed_max_frames = session.bus_config.max_buffer_frames if max_frames is None else int(max_frames)
            parsed_wait_timeout_s = 0.0 if wait_timeout_s is None else float(wait_timeout_s)
        except (TypeError, ValueError):
            return self._write_report({"ok": False, "tool": "can_read", "bus_id": bus_id, "error_type": "invalid_argument", "summary": "max_frames must be an integer and wait_timeout_s must be a number."})
        if parsed_max_frames < 1 or parsed_max_frames > session.bus_config.max_buffer_frames:
            return self._write_report({"ok": False, "tool": "can_read", "bus_id": bus_id, "error_type": "invalid_argument", "summary": "max_frames must be between 1 and configured max_buffer_frames.", "max_buffer_frames": session.bus_config.max_buffer_frames})
        if not math.isfinite(parsed_wait_timeout_s):
            return self._write_report({"ok": False, "tool": "can_read", "bus_id": bus_id, "error_type": "invalid_argument", "summary": "wait_timeout_s must be finite."})
        if until_id is not None:
            checked = until_ids(until_id)
            if not checked["ok"]:
                return self._write_report({**checked, "bus_id": bus_id})
            return self._read_until_id(session, bus_id, parsed_max_frames, until_wait_s(None if wait_timeout_s is None else parsed_wait_timeout_s), checked["ids"])
        try:
            read = session.adapter_session.read(parsed_max_frames, max(0.0, min(parsed_wait_timeout_s, session.bus_config.timeout_s, 60.0)))
        except BaseException as error:
            session.lease.quarantine("can_read_effect_unconfirmed", error)
            raise
        if not read["ok"]:
            if session.participant is not None and broker_incident_scope(read) == "bus":
                session.lease.quarantine("can_read_effect_unconfirmed", read)
            result = {"tool": "can_read", "bus_id": bus_id, **({"participant": session.participant} if session.participant is not None else {}), "adapter": session.adapter_session.adapter_name, "log_path": display_path(self.config, session.log_path), **backend_remediation_fields(read), **read}
            if result.get("side_effect_committed") is not False and result.get("side_effect_status") is None:
                result.update({"side_effect_status": "unknown", "cleanup_required": True})
            audit_error = append_jsonl_audited(self.config, session.log_path, {"event": "error", "direction": "rx", **result})
            return self._write_report(mark_audit_failure(result, audit_error) if audit_error is not None else result)
        frames = normalize_received_frames(read.get("frames", []))
        if frames is None:
            return self._write_report({"ok": False, "tool": "can_read", "bus_id": bus_id, **({"participant": session.participant} if session.participant is not None else {}), "adapter": session.adapter_session.adapter_name, "error_type": "can_adapter_invalid_response", "summary": "CAN adapter returned malformed frame data.", "side_effect_status": "unknown", "cleanup_required": True, **remediation_fields("can_adapter_invalid_response"), **can_likely_causes("can_adapter_invalid_response")})
        result = {"ok": True, "tool": "can_read", "bus_id": bus_id, **({"participant": session.participant} if session.participant is not None else {}), "adapter": session.adapter_session.adapter_name, "frames_read": len(frames), "frames": frames, "adapter_result": public_backend_result(read, ["frames"]), "log_path": display_path(self.config, session.log_path), "summary": "CAN frame(s) read." if frames else "No CAN frames were available."}
        audit_error = append_jsonl_audited(self.config, session.log_path, {"direction": "rx", **result})
        return self._write_report(mark_audit_failure(result, audit_error) if audit_error is not None else result)

    def _read_until_id(self, session: CanBusSession, bus_id: str, max_frames: int, wait_s: float, ids: list[int]) -> JsonObject:
        # One frame per adapter read, each read held to the cap a read without
        # until_id has, until a frame with a wanted id, max_frames, or the
        # deadline. Asking for one frame at a time takes nothing off the bus
        # behind the match: the frames after it wait for the next call, and
        # neither the adapters nor the bridge protocol are asked anything new.
        wanted = set(ids)
        bus_config = session.bus_config
        adapter = session.adapter_session.adapter_name
        deadline = time.monotonic() + wait_s
        frames: list[JsonObject] = []
        matched_id: int | None = None
        while True:
            started = time.monotonic()
            read_wait = max(0.0, min(deadline - started, bus_config.timeout_s, 60.0))
            try:
                read = session.adapter_session.read(1, read_wait)
            except BaseException as error:
                session.lease.quarantine("can_read_effect_unconfirmed", error)
                raise
            # Frames that earlier reads of this call took off the bus are
            # feedback the bench really produced, so a read that fails after
            # them keeps them next to its own error.
            kept: JsonObject = {"frames": frames, "until_matched": False} if frames else {}
            if not read["ok"]:
                if session.participant is not None and broker_incident_scope(read) == "bus":
                    session.lease.quarantine("can_read_effect_unconfirmed", read)
                result = {"tool": "can_read", "bus_id": bus_id, **({"participant": session.participant} if session.participant is not None else {}), "adapter": adapter, "log_path": display_path(self.config, session.log_path), **backend_remediation_fields(read), **read, **kept}
                if result.get("side_effect_committed") is not False and result.get("side_effect_status") is None:
                    result.update({"side_effect_status": "unknown", "cleanup_required": True})
                audit_error = append_jsonl_audited(self.config, session.log_path, {"event": "error", "direction": "rx", **result})
                return self._write_report(mark_audit_failure(result, audit_error) if audit_error is not None else result)
            batch = normalize_received_frames(read.get("frames", []))
            if batch is None:
                result = {"ok": False, "tool": "can_read", "bus_id": bus_id, **({"participant": session.participant} if session.participant is not None else {}), "adapter": adapter, "error_type": "can_adapter_invalid_response", "summary": "CAN adapter returned malformed frame data.", "side_effect_status": "unknown", "cleanup_required": True, **remediation_fields("can_adapter_invalid_response"), **can_likely_causes("can_adapter_invalid_response"), **kept}
                audit_error = append_jsonl_audited(self.config, session.log_path, {"event": "error", "direction": "rx", **result}) if kept else None
                return self._write_report(mark_audit_failure(result, audit_error) if audit_error is not None else result)
            frames.extend(batch)
            matched_id = next((received["id"] for received in batch if received["id"] in wanted), None)
            if matched_id is not None or len(frames) >= max_frames:
                break
            if batch:
                # Read on at once. Past the deadline a read no longer waits, so
                # it only hands out frames that are already queued, the way a
                # read without until_id drains the queue.
                continue
            if time.monotonic() >= deadline:
                break
            if time.monotonic() - started < read_wait:
                # An empty answer that came back before its wait was over would
                # otherwise be asked again at once, as fast as the adapter answers.
                time.sleep(min(bus_config.poll_interval_ms / 1000, max(0.0, deadline - time.monotonic())))
        if matched_id is not None:
            summary = "CAN frame(s) read through the first frame whose id is in until_id."
        elif len(frames) >= max_frames:
            summary = f"max_frames ({max_frames}) was reached before a frame whose id is in until_id."
        elif frames:
            summary = f"No frame whose id is in until_id arrived within {wait_s:g} s; the frames read so far are returned."
        else:
            summary = f"No frame whose id is in until_id arrived within {wait_s:g} s, and no CAN frames were available."
        result = {"ok": True, "tool": "can_read", "bus_id": bus_id, **({"participant": session.participant} if session.participant is not None else {}), "adapter": adapter, "frames_read": len(frames), "frames": frames, "adapter_result": public_backend_result(read, ["frames"]), "log_path": display_path(self.config, session.log_path), "summary": summary, "until_matched": matched_id is not None}
        if matched_id is not None:
            result["matched_id"] = matched_id
        audit_error = append_jsonl_audited(self.config, session.log_path, {"direction": "rx", **result})
        return self._write_report(mark_audit_failure(result, audit_error) if audit_error is not None else result)

    def close(self) -> None:
        errors: list[tuple[str, BaseException]] = []
        interrupt: BaseException | None = None
        for bus_id, participant in list(self.sessions):
            try:
                result = self.session_stop(bus_id, participant)
                # A session whose lease went into the standing incident is not
                # a cleanup failure: its adapter is closed and the incident
                # records the rest for the operator.
                if not overall_success(result) and (bus_id, participant) in self.sessions:
                    raise RuntimeError(str(result.get("summary", "CAN bus cleanup failed.")))
            except BaseException as error:
                errors.append((bus_id, error))
                if interrupt is None and isinstance(error, (KeyboardInterrupt, SystemExit)):
                    interrupt = error
        errors.extend(("provisional_handle", RuntimeError(error)) for error in cleanup_provisional_handles(self.coordinator.owner_marker))
        if self._owns_coordinator:
            errors.extend(("process_registry", RuntimeError(error)) for error in cleanup_registered_processes(owner_marker=self.coordinator.owner_marker))
            if not errors:
                self.coordinator.close()
        if interrupt is not None:
            interrupt.args = (*interrupt.args, "Cleanup errors: " + "; ".join(f"{bus_id}: {type(error).__name__}: {error}" for bus_id, error in errors))
            raise interrupt
        if errors:
            details = "; ".join(f"{bus_id}: {type(error).__name__}: {error}" for bus_id, error in errors)
            raise RuntimeError(f"CAN bus cleanup failed: {details}") from errors[0][1]

    def _configured_bus(self, bus_id: str, tool: str) -> JsonObject:
        if not bus_id:
            return {"ok": False, "tool": tool, "error_type": "invalid_argument", "summary": "bus_id is required."}
        bus_config = self.config.can_buses.get(bus_id)
        if bus_config is None:
            return {"ok": False, "tool": tool, "bus_id": bus_id, "error_type": "can_bus_not_configured", "summary": "CAN bus is not available in the authoritative config.", "configured_buses": sorted(self.config.can_buses.keys()), **remediation_fields("can_bus_not_configured"), **can_likely_causes("can_bus_not_configured")}
        return {"ok": True, "bus_config": bus_config}

    def _active_session(self, bus_id: str, tool: str, participant: str | None = None) -> JsonObject:
        bus = self._configured_bus(bus_id, tool)
        if not bus["ok"]:
            return bus
        if bus["bus_config"].shares and participant is None:
            return {"ok": False, "tool": tool, "bus_id": bus_id, "error_type": "can_participant_required", "summary": "This bus is shared; name the participant whose session this call uses.", "configured_participants": sorted(bus["bus_config"].shares), "side_effect_committed": False, **remediation_fields("can_participant_required")}
        if participant is not None and participant not in bus["bus_config"].shares:
            return {"ok": False, "tool": tool, "bus_id": bus_id, "participant": participant, "error_type": "can_participant_not_configured", "summary": "The authoritative config declares no such participant view on this CAN bus.", "configured_participants": sorted(bus["bus_config"].shares), "side_effect_committed": False, **remediation_fields("can_participant_not_configured")}
        session = self.sessions.get((bus_id, participant))
        if session is None or self.coordinator.incident_stands or session.audit_broken or session.lease.state != "active" or not self._session_is_active(session):
            if session is not None and (self.coordinator.incident_stands or session.audit_broken or session.lease.state != "active"):
                return {"ok": False, "tool": tool, "bus_id": bus_id, "error_type": "resource_quarantined", "summary": "CAN bus requires cleanup or audit recovery before further actions.", "cleanup_required": True, "quarantined": True}
            return {"ok": False, "tool": tool, "bus_id": bus_id, "error_type": "session_not_active", "summary": "CAN bus session is not active. Start it with can_session_start first.", **remediation_fields("session_not_active")}
        return {"ok": True, "session": session}

    def _bus_status(self, bus_config: CanBusConfig, session: CanBusSession | None) -> JsonObject:
        # `listen_only` is reported here, and with it the evidence that would
        # back it on this adapter, so the scope of the guarantee is readable
        # before a session is started rather than only in the refusal that
        # follows one.
        result: JsonObject = {"adapter": bus_config.adapter, "channel": bus_config.channel, "bitrate": bus_config.bitrate, "fd": bus_config.fd, "listen_only": bus_config.listen_only, "listen_only_enforcement": LISTEN_ONLY_ENFORCEMENT[effective_can_adapter(bus_config)], "max_buffer_frames": bus_config.max_buffer_frames, "max_frame_data_bytes": bus_config.max_frame_data_bytes, "session_active": False}
        # `bitrate` above is this bus's configuration on every adapter; on
        # `socketcan` it is nothing more; see `socketcan_bitrate_honesty_fields`.
        # Empty, and therefore invisible, everywhere else.
        result.update(socketcan_bitrate_honesty_fields(bus_config))
        # Only for a brokered bus. A bus with no `shares:` is the single-owner bus
        # this tool has always described, and it keeps describing it in exactly
        # the same words: the participant vocabulary appears where participants
        # exist and nowhere else.
        if bus_config.shares:
            from agentic_hil.canbroker import listen_only_proof, share_view

            result["shares"] = {name: share_view(share) for name, share in bus_config.shares.items()}
            result.update(sharing_advertisement(bus_config))
            result["listen_only_enforcement_level"] = bus_config.listen_only_enforcement
            result["listen_only_proof"] = listen_only_proof(bus_config)
            if bus_config.listen_only_enforcement == "service":
                # The adapter's own evidence is not what backs the flag on this
                # bus, so it does not get to answer "how is listen-only enforced
                # here". `driver_verified` sitting above a proof of
                # `software_filter` is the exact misreading the configuration key
                # exists to prevent: an operator acting on the first line would
                # believe a controller had been put in a state nobody put it in.
                # The capability is not lost, only renamed to what it is.
                result["listen_only_adapter_capability"] = result["listen_only_enforcement"]
                result["listen_only_enforcement"] = listen_only_proof(bus_config)
        if session is not None:
            result.update(self._session_status(session))
        return result

    def _session_status(self, session: CanBusSession) -> JsonObject:
        result = {"session_active": self._session_is_active(session), "started_at": session.started_at, "adapter": session.adapter_session.adapter_name, "adapter_status": session.adapter_session.status(), "log_path": display_path(self.config, session.log_path)}
        if session.participant is not None:
            result["participant"] = session.participant
        return result

    def _session_is_active(self, session: CanBusSession) -> bool:
        adapter_status = session.adapter_session.status()
        return session.active and adapter_status.get("active") is not False and adapter_status.get("cleanup_required") is not True

    def _drain_rx_queue(self, session: CanBusSession) -> JsonObject:
        drained = 0
        audit_error = append_jsonl_audited(self.config, session.log_path, {"event": "queue_clear_start", "bus_id": session.bus_id})
        if audit_error is not None:
            session.audit_broken = True
            session.lease.quarantine("can_queue_clear_audit_broken", audit_error, audit_broken=True)
            return mark_audit_failure({"ok": False, "tool": "can_session_start", "bus_id": session.bus_id, "error_type": CAN_QUEUE_CLEAR_FAILED_ERROR, "summary": "CAN receive queue clear could not be audited before execution.", "side_effect_committed": False, "side_effect_status": "not_started", **remediation_fields(CAN_QUEUE_CLEAR_FAILED_ERROR), **can_likely_causes(CAN_QUEUE_CLEAR_FAILED_ERROR)}, audit_error)
        # The drain budget bounds adapter time only, so it starts after the pre-drain audit write.
        deadline = time.monotonic() + CAN_DRAIN_TIMEOUT_S
        for _ in range(CAN_DRAIN_BATCH_LIMIT):
            if time.monotonic() >= deadline:
                break
            result = session.adapter_session.read(session.bus_config.max_buffer_frames, 0)
            if not overall_success(result):
                cleared = {"ok": False, "tool": "can_session_start", "bus_id": session.bus_id, "error_type": CAN_QUEUE_CLEAR_FAILED_ERROR, "summary": str(result.get("summary", "CAN receive queue could not be cleared.")), **remediation_fields(CAN_QUEUE_CLEAR_FAILED_ERROR), **can_likely_causes(CAN_QUEUE_CLEAR_FAILED_ERROR), "backend_result": public_backend_result(result), "frames_drained": drained, "side_effect_committed": drained > 0, "side_effect_status": "partial" if drained else "not_started", "retry_safe": drained == 0}
                return self._audit_queue_clear_result(session, cleared)
            frames = result.get("frames")
            if not isinstance(frames, list):
                cleared = {"ok": False, "tool": "can_session_start", "bus_id": session.bus_id, "error_type": CAN_QUEUE_CLEAR_FAILED_ERROR, "summary": "CAN adapter returned an invalid queue-drain response.", **remediation_fields(CAN_QUEUE_CLEAR_FAILED_ERROR), **can_likely_causes(CAN_QUEUE_CLEAR_FAILED_ERROR), "frames_drained": drained, "side_effect_committed": drained > 0, "side_effect_status": "partial" if drained else "not_started", "retry_safe": drained == 0}
                return self._audit_queue_clear_result(session, cleared)
            drained += len(frames)
            if not frames:
                return self._audit_queue_clear_result(session, {"ok": True, "frames_drained": drained, "side_effect_committed": drained > 0, "side_effect_status": "committed" if drained else "not_started", "retry_safe": drained == 0})
        return self._audit_queue_clear_result(session, {"ok": False, "tool": "can_session_start", "bus_id": session.bus_id, "error_type": "can_queue_clear_limit", "summary": "CAN receive queue did not become empty within the bounded drain limit.", "frames_drained": drained, "side_effect_committed": drained > 0, "side_effect_status": "partial" if drained else "not_started", "retry_safe": drained == 0, **remediation_fields("can_queue_clear_limit"), **can_likely_causes("can_queue_clear_limit")})

    def _audit_queue_clear_result(self, session: CanBusSession, result: JsonObject) -> JsonObject:
        audit_error = append_jsonl_audited(self.config, session.log_path, {"event": "queue_clear_complete", **result})
        if audit_error is None:
            return result
        session.audit_broken = True
        session.lease.quarantine("can_queue_clear_audit_broken", audit_error, audit_broken=True)
        return mark_audit_failure(result, audit_error)

    def _stop_session(self, session: CanBusSession, reason: str, *, defer_release: bool = False) -> Exception | None:
        if session.handle_closed:
            # Closed by an earlier stop; what is left is the lease, which the
            # caller gives back, or the broken ledger, which stays.
            session.active = False
            if session.audit_broken:
                raise RuntimeError("CAN audit state is broken; resource remains quarantined.")
            return None
        try:
            close_result = session.adapter_session.close() or {"safe_state_confirmed": True, "process_reaped": True}
        except BaseException as error:
            session.active = False
            details = error.result if isinstance(error, BridgeCleanupError) else error
            if isinstance(error, BridgeCleanupError) and error.result.get("process_reaped") is True:
                # The bridge process is gone, reaped, without confirming its
                # close. A retried close would only ask a process that no longer
                # exists, so this is final: the caller records it and gives the
                # bus back rather than keeping a session nothing can close.
                session.process_reaped = True
                session.handle_closed = True
            if session.audit_broken:
                # A cleanup that failed beside a ledger that is already broken
                # keeps the incident: no later open re-writes a missing record.
                session.lease.quarantine("can_adapter_cleanup_unconfirmed", details)
            else:
                # Recorded and released. The adapter close did not confirm, the
                # failure below still says so under the same reason, and the bus
                # is not held for it: the next open is what settles an adapter.
                session.lease.record_cleanup_event("can_adapter_cleanup_unconfirmed", details)
                if not defer_release:
                    session.lease.release()
            raise
        session.active = False
        session.safe_state_confirmed = close_result.get("safe_state_confirmed") is True
        session.process_reaped = close_result.get("process_reaped") is True
        session.handle_closed = True
        audit_error = append_jsonl_audited(self.config, session.log_path, {"event": "stop", "reason": reason})
        if audit_error is not None or session.audit_broken:
            session.audit_broken = True
            session.lease.quarantine("can_audit_broken", audit_error, audit_broken=True)
            raise RuntimeError("CAN audit state is broken; resource remains quarantined.")
        elif not defer_release:
            released = session.lease.release(
                safe_state_confirmed=session.safe_state_confirmed,
                processes_reaped=session.process_reaped,
            )
            if not released:
                raise RuntimeError("CAN safe-state release remains unconfirmed.")
        return audit_error

    def _retire_session(self, existing: CanBusSession) -> JsonObject | None:
        """Stop a registered session that is no longer active, before a start replaces it.

        Deferred as on the stop path: a close that raised leaves the session
        registered with its lease, so the retried stop finds both. None once the
        session is gone; otherwise the answer for the start, which reached
        nothing of its own and so commits no effect."""
        participant = {"participant": existing.participant} if existing.participant is not None else {}
        try:
            self._stop_session(existing, "replaced", defer_release=True)
        except Exception as error:
            if existing.handle_closed and not existing.audit_broken:
                return self._end_unconfirmed_close(existing, "can_session_start", error)
            return self._audit_broken_close({"ok": False, "tool": "can_session_start", "bus_id": existing.bus_id, **participant, "error_type": "can_adapter_close_failed", "summary": "Previous CAN bus session could not be closed and remains registered for cleanup retry.", "backend_error": str(error), "side_effect_committed": False, **remediation_fields("can_adapter_close_failed"), **can_likely_causes("can_adapter_close_failed")}, existing)
        held = self._end_session_lease(existing, "can_session_start", safe_state_confirmed=existing.safe_state_confirmed, processes_reaped=existing.process_reaped)
        if held is not None:
            return held
        self.sessions.pop((existing.bus_id, existing.participant), None)
        return None

    def _audit_broken_close(self, failure: JsonObject, session: CanBusSession) -> JsonObject:
        """Answer a close failure, handing the lease over when only the ledger is left.

        An adapter that is closed beside a broken audit log has nothing a later
        call can retry. Its lease goes into the standing incident, so the
        operator's `recover` signs it while this server runs, and the session
        is dropped; the answer still says the close is unconfirmed and
        quarantined."""
        if not (session.handle_closed and session.audit_broken and self.coordinator.hand_over_to_incident(session.lease)):
            return self._write_report(failure)
        self.sessions.pop((session.bus_id, session.participant), None)
        failure = {**failure, "summary": "CAN session is closed, but its audit log broke; the bus stays with the incident until an operator recovers it."}
        # The session is gone, so the lease's status is merged in here: the
        # incident's reasons and id are what the operator signs.
        return recommit_report_with_status(self.config, self._write_report(failure), session.lease.status())

    def _end_session_lease(self, session: CanBusSession, tool: str, **release: bool) -> JsonObject | None:
        """Give back the lease of a session whose adapter is closed.

        None once the lease is released, or handed into a standing incident;
        the caller then drops the session. Otherwise the answer to return, and
        the session stays registered: `session_lease_held` while an incident
        this call may not end holds the lease, naming the call that ends it,
        and the close failure for a release that did not confirm."""
        if session.lease.release(**release) or self.coordinator.hand_over_to_incident(session.lease):
            return None
        if session.lease.state in {"cleanup_required", "quarantined"}:
            participant = {"participant": session.participant} if session.participant is not None else {}
            return self._write_report({"ok": False, "tool": tool, "bus_id": session.bus_id, **participant, "error_type": "session_lease_held", "summary": "CAN session is closed; its lease stays held under an open incident this call may not end.", "side_effect_committed": False, "next_step": self.coordinator.held_lease_next_step("can_session_stop"), **remediation_fields("session_lease_held")})
        return self._write_report({"ok": False, "tool": tool, "bus_id": session.bus_id, "error_type": "can_adapter_close_failed", "summary": "CAN lease release remained unconfirmed.", "cleanup_required": True, **remediation_fields("can_adapter_close_failed"), **can_likely_causes("can_adapter_close_failed")})

    def _end_unconfirmed_close(self, session: CanBusSession, tool: str, error: Exception) -> JsonObject:
        """Answer, once, a close the bridge process ended without confirming (#633).

        The unconfirmed close is already recorded on the lease. The lease is
        given back, or handed into a standing incident, and the session is
        dropped, so the next stop finds nothing and the next start opens a
        fresh bridge. The answer still says the close was not confirmed, under
        the reason it was recorded with."""
        held = self._end_session_lease(session, tool)
        if held is not None:
            return held
        self.sessions.pop((session.bus_id, session.participant), None)
        participant = {"participant": session.participant} if session.participant is not None else {}
        start = {"side_effect_committed": False} if tool == "can_session_start" else {}
        written = self._write_report({"ok": False, "tool": tool, "bus_id": session.bus_id, **participant, "error_type": "can_adapter_close_failed", "summary": "The adapter bridge process ended without confirming its close; the unconfirmed close is recorded under cleanup_reasons and the bus was given back.", "backend_error": str(error), **start, **remediation_fields("can_adapter_close_failed"), **can_likely_causes("can_adapter_close_failed")})
        return recommit_report_with_status(self.config, written, session.lease.status())

    def _write_report(self, result: JsonObject) -> JsonObject:
        prepared = mark_side_effect(result)
        bus_id = prepared.get("bus_id")
        participant = prepared.get("participant")
        session = self.sessions.get((bus_id, participant if isinstance(participant, str) else None)) if isinstance(bus_id, str) else None
        unsafe_effect = prepared.get("side_effect_status") in {"unknown", "partial"}
        broker_bus_incident = session is not None and session.participant is not None and broker_incident_scope(prepared) == "bus"
        if session is not None and unsafe_effect and prepared.get("cleanup_confirmed") is not True and not broker_bus_incident:
            # No marker consult here, and that is the intended asymmetry: a
            # registered session exists only downstream of an adapter that
            # opened, so every failure reaching this line is an after-contact
            # failure and keeps precisely the quarantine it has always had.
            session.lease.quarantine("can_effect_unconfirmed")
        if session is not None:
            # Published on every report this session writes, not only on the one
            # that opened it, because the reader that needs it (the release of a
            # dead owner's devices) sees whichever report was committed last.
            prepared = {**prepared, **session.contact.report_fields(), **session.lease.status()}
        written = write_report(self.config, prepared)
        # The report's own failure and nothing carried in: the lease status
        # above brings `audit_ok: false` with it once the lease is audit-broken,
        # and reading that back as this write failing filed a second reason,
        # that a report could not be persisted, against a report that had just
        # landed (see `report_write_failed`).
        if session is not None and report_write_failed(prepared, written):
            session.audit_broken = True
            session.lease.quarantine("can_report_audit_broken", audit_broken=True)
            written = write_report(self.config, {**written, **session.lease.status()})
        return written

    def _write_unattached_lease_report(self, result: JsonObject, lease: HardwareLease, *, release_if_safe: bool) -> JsonObject:
        prepared = {**mark_side_effect(result), **lease.status()}
        written = write_report(self.config, prepared)
        if report_write_failed(prepared, written):
            lease.quarantine("can_report_audit_broken", audit_broken=True)
            return write_report(self.config, {**written, **lease.status()})
        if release_if_safe and not lease.release():
            return write_report(self.config, {**written, **lease.status(), "ok": False, "cleanup_required": True, "summary": "CAN lease release remained unconfirmed."})
        return recommit_report_with_status(self.config, written, lease.status())

    def _permission_denied(self, tool: str, summary: str, bus_id: str | None = None, permission: str | None = None, participant: str | None = None) -> JsonObject:
        """A refusal one permission caused, carrying which one and what to do.

        `permission` is the dotted key the file uses and `agentic-hil grant`
        takes, built off the entry's own name. It is named in the summary as
        well as carried as a field, because an agent asked to report the
        permission it was denied reads the summary out (#443)."""
        result: JsonObject = {"ok": False, "tool": tool, "error_type": "permission_denied", "summary": summary}
        if bus_id:
            result["bus_id"] = bus_id
        if permission:
            key = f"can_buses.{bus_id}.shares.{participant}.permissions.{permission}" if participant is not None else permission_key("can_buses", bus_id, permission)
            result["summary"] = permission_denied_summary(summary, key)
            result.update(permission_denied_fields(key))
            result.update(remediation_fields("permission_denied", permission=key))
        return result


def listen_only_send_refusal(bus_id: str, bus_config: CanBusConfig, tool: str = "can_send") -> JsonObject | None:
    """The one gate that stops a transmit on a bus configured ``listen_only: true``.

    Placed at the tool layer, once, and deliberately not per adapter. `listen_only`
    is a property of the bus entry, so the answer cannot differ between PEAK,
    SocketCAN and the process bridge without the flag meaning three things; and
    the layer that has the `CanBusConfig` in hand is the only one that can refuse
    *before* a driver is called, which is the requirement: a refusal produced by
    an adapter would already have handed the frame over.

    It also does not lean on the adapter to fail the send, because the installed
    adapter does not. python-can 4.6.1's ``PcanBus.send()`` never reads the bus
    state: it builds the TPCANMsg and calls ``PCANBasic.Write()``, raising only
    when the driver's return code is not ``PCAN_ERROR_OK``. A PASSIVE channel's
    transmit is therefore accepted and reported as sent, which is how a bench with
    a driver-verified listen-only bus came to be told "CAN frame sent." with no
    frame on the wire. ``test_can_listen_only.py`` pins that behaviour against the
    installed library so this reasoning fails loudly if it ever stops being true.

    Returns ``None`` for a bus that never made the claim, so the caller's ordinary
    path is untouched.
    """
    if not bus_config.listen_only:
        return None
    return {
        "ok": False,
        "tool": tool,
        "bus_id": bus_id,
        "error_type": LISTEN_ONLY_MODE_ERROR,
        "field": f"can_buses.{bus_id}.listen_only",
        "listen_only": True,
        "listen_only_enforcement": LISTEN_ONLY_ENFORCEMENT[effective_can_adapter(bus_config)],
        "summary": (
            f"CAN bus {bus_id} is configured `listen_only: true` (the claim that observing it sends nothing), so a "
            "transmit on it is refused before any driver is called, whatever permissions.allow_write says. To "
            "transmit, add a second can_buses entry for this channel with `listen_only: false` and send on that one, "
            f"or set `can_buses.{bus_id}.listen_only: false` if this bus may be transmitted on after all."
        ),
        # About this call, and true of every adapter: nothing was handed to a
        # driver, so no frame can be in any transmit queue. Not `retry_safe`:
        # the same call gets the same answer until the configuration changes,
        # and calling it again is not the remedy.
        "side_effect_committed": False,
        "side_effect_status": "not_started",
        "retry_safe": False,
        **remediation_fields(LISTEN_ONLY_MODE_ERROR),
        **can_likely_causes(LISTEN_ONLY_MODE_ERROR),
    }


def open_adapter(config: AgenticHILConfig, bus_id: str, bus_config: CanBusConfig, clear_rx_queue: bool, contact: ContactMarker | None = None) -> JsonObject:
    """Open the configured adapter, recording contact into ``contact``.

    The marker is optional so that a caller with no interest in it (and every
    direct call in a test) still gets a working open; the caller that decides
    between a refusal and a quarantine passes its own and reads it afterwards.
    """
    marker = contact if contact is not None else ContactMarker()
    if bus_config.adapter == "process":
        return open_process_adapter(config, bus_id, bus_config, clear_rx_queue, marker)
    return open_python_can_adapter(config, bus_id, bus_config, clear_rx_queue, marker)


class PythonCanAdapterSession:
    def __init__(self, adapter_name: str, bus: object, timeout_s: float, is_fd: bool = False):
        self.adapter_name = adapter_name
        self.bus = bus
        self.timeout_s = timeout_s
        # The bus's own mode, retained rather than re-derived, because `send()`
        # builds a fresh `can.Message` per call and has no other way to know it.
        # Without this, every outgoing message defaults to `is_fd=False` whatever
        # the bus was opened with, so an `fd: true` bus would keep ACKing its own
        # sends while writing nothing but classic frames, accepted by python-can
        # without complaint, since a classic frame is a legal thing to put on an
        # FD-capable socket, just not the frame that was asked for.
        self.is_fd = is_fd
        self.active = True

    def send(self, frame: CanFrame) -> JsonObject:
        """Hand the frame to python-can. ``ok`` here is acceptance, not arrival.

        Worth being exact about, because the layer above turns this into "CAN
        frame sent." On PEAK, ``PcanBus.send()`` in the installed python-can
        (4.6.1) builds a TPCANMsg, calls ``PCANBasic.Write()``, and raises only
        when the return code is not ``PCAN_ERROR_OK``: a code that reports the
        frame was taken into the controller's transmit queue. It says nothing
        about arbitration, about an ACK, or about any node having seen it.

        The measured consequence: that ``send()`` never reads the bus state.
        There is no ``BusState`` or ``PASSIVE`` check in it, so a channel put
        into listen-only through ``state=BusState.PASSIVE`` accepts a transmit
        and answers success, on hardware that emits no dominant bit. python-can
        will not refuse this for us, which is why `listen_only_send_refusal()`
        settles the mode at the tool layer before anything reaches here rather
        than relying on a backend error that does not come.

        Not widened into a claim this call cannot make: nothing here waits for an
        ACK or reads a transmit-confirmation, so the honest report is that the
        adapter accepted the frame, and the wire is a bench observation.
        """
        try:
            import can

            message = can.Message(arbitration_id=frame.id, is_extended_id=frame.extended, is_remote_frame=frame.rtr, is_fd=self.is_fd, data=frame.data)
            self.bus.send(message, timeout=self.timeout_s)
            return {"ok": True, "backend": self.adapter_name}
        except Exception as error:
            return {"ok": False, "error_type": CAN_SEND_FAILED_ERROR, "summary": "CAN adapter failed to send a frame.", "backend_error": str(error), **can_likely_causes(CAN_SEND_FAILED_ERROR)}

    def read(self, max_frames: int, wait_timeout_s: float) -> JsonObject:
        frames = []
        deadline = time.monotonic() + wait_timeout_s
        try:
            while len(frames) < max_frames:
                # Held to the wait asked for: on a clock that has not moved
                # since the deadline was set, `deadline - now` can round one
                # step over it.
                timeout = max(0.0, min(wait_timeout_s, deadline - time.monotonic())) if wait_timeout_s > 0 and not frames else 0
                message = self.bus.recv(timeout=timeout)
                if message is None:
                    break
                frames.append({"id": message.arbitration_id, "id_hex": f"0x{message.arbitration_id:x}", "extended": bool(message.is_extended_id), "rtr": bool(message.is_remote_frame), "data_hex": bytes(message.data).hex(), "dlc": int(message.dlc)})
            return {"ok": True, "backend": self.adapter_name, "frames": frames}
        except Exception as error:
            # recv() transmits nothing: a failed direct-adapter read proves no
            # frame was sent by this call, so it refuses instead of reporting
            # an unknown bus effect. The process-bridge adapter
            # stays markerless: a broken bridge process is an unknown.
            return {"ok": False, "error_type": "can_read_failed", "summary": "CAN adapter failed to read frames.", "backend_error": str(error), "side_effect_committed": False, "side_effect_status": "not_started", "retry_safe": True, **can_likely_causes("can_read_failed")}

    def close(self) -> JsonObject:
        shutdown = getattr(self.bus, "shutdown", None)
        if callable(shutdown):
            shutdown()
        self.active = False
        return {"ok": True, "safe_state_confirmed": True, "process_reaped": True}

    def status(self) -> JsonObject:
        return {"active": self.active, "backend": self.adapter_name}


# A Linux `peak` channel shaped like a kernel netdev rather than a PCANBasic
# handle. Shared between the channel-shape guard below, the interface this bus
# opens through, and `socketcan_interface_missing`'s own guard, so the three
# cannot drift into naming three different sets of channels "SocketCAN-shaped".
PEAK_LINUX_NETDEV_CHANNEL = re.compile(r"can\d+|vcan\d+|slcan\d+")


def peak_channel_uses_socketcan(channel: str) -> bool:
    """Whether a `peak` bus's channel names a SocketCAN netdev rather than a PCANBasic handle.

    Linux reaches PEAK hardware two ways, and they do not share a channel
    namespace. PCANBasic (the vendor's own API, `libpcanbasic`) is addressed by
    the handles it enumerates: `PCAN_USBBUS1`, or the hex handle
    `is_windows_peak_channel` also recognises. The kernel's own `peak_usb`
    driver needs no vendor library at all and publishes an ordinary SocketCAN
    netdev instead: `can0` for a real adapter, `vcan0`/`slcan0` for the virtual
    and serial-line variants the same driver family creates. A channel shaped
    like one of those names is a request for the second path, and python-can's
    `PcanBus` cannot open a netdev: it speaks PCANBasic and nothing else, so
    routing such a channel to `pcan` was never going to open it. There is no
    such split on Windows, where PCANBasic is the only route and this is always
    `False`.
    """
    return os.name != "nt" and not is_windows_peak_channel(channel) and PEAK_LINUX_NETDEV_CHANNEL.fullmatch(channel) is not None


# A bus with `shares:` supports named participant sessions. A bus without
# `shares:` keeps its original exclusive-session semantics.
SHARING_NOTE = (
    "This bus declares shares: and supports participant sessions. Name one configured participant on "
    "can_session_start, can_session_stop, can_send and can_read; each run declares that same participant. "
    "The broker owns the physical bus once and keeps each participant's filtered view and permissions separate."
)


def sharing_advertisement(bus_config: CanBusConfig) -> JsonObject:
    if not bus_config.shares:
        return {}
    return {"shares_declared": True, "session_takes_whole_bus": False, "participant_sessions": True, "sharing_note": SHARING_NOTE}


def effective_can_adapter(bus_config: CanBusConfig) -> str:
    """Which entry in `LISTEN_ONLY_ENFORCEMENT` -- and every other place keyed by
    adapter to describe what a session actually proves -- names this bus's route.

    Identity for every adapter but `peak`, which is the one configured name that
    can route through either of two backends. A PCANBasic handle opens as
    `peak` and inherits everything that implies. A channel shaped like a Linux
    kernel netdev (`peak_channel_uses_socketcan`) opens through `socketcan`
    instead, and inherits *that* backend's proof, not PCANBasic's: what
    listen-only actually verifies there is the kernel's ctrlmode, not a
    driver read-back, and a reported bitrate is configuration nobody applied,
    not a measurement, exactly as for a bus configured `socketcan` from the
    start. Resolved once so opening, bitrate honesty, listen-only enforcement
    and status cannot each answer a different question about the one bus that
    actually opened.

    This is not `bus_config.adapter`, and callers that mean the *logical*
    adapter -- what the bench is configured as, reported back unchanged in
    every result's `adapter` field -- must keep reading that directly. This is
    only for the question of which backend's semantics actually apply.
    """
    if bus_config.adapter == "peak" and peak_channel_uses_socketcan(bus_config.channel):
        return "socketcan"
    return bus_config.adapter


def socketcan_interface_missing(error: BaseException, bus_id: str, bus_config: CanBusConfig) -> JsonObject | None:
    """The refusal for a SocketCAN interface that does not exist, or ``None``.

    Constructor time only, ENODEV only, and both halves of that are the contract.

    ``SocketcanBus()`` creates a raw socket and binds it to the named interface.
    `ENODEV` there means the kernel has no such netdev: the bind never happened,
    no controller was addressed, and contact was not merely unproven but
    impossible. That is a refusal about the host's configuration, in the same
    class as a missing toolchain: the bench stays in service.

    Not widened past the constructor, and not past this one number. `ENETDOWN`
    on a bound socket is an interface that exists and went down under a session
    that may already have been on the bus, and a send failure says nothing about
    what the controller did with the frame; both keep the markerless result and
    the quarantine it earns.

    Why this exists at all: the SocketCAN classifier above admits
    only `CanInitializationError` as proof of no contact, and python-can never
    raises that class for a failed bind: 4.6.1 re-raises the bare `OSError`, and
    the wrapper it uses elsewhere is `CanOperationError`, which is not a subclass
    of it. So the one failure that is provably harmless (a `can0` that is simply
    not there after a re-enumeration) quarantined a bench that nothing had
    touched.

    A `peak` bus reaches here too, and is excluded on the same terms as any
    other adapter rather than by name: `bus_config.adapter` alone used to decide
    it, back when a `peak` bus only ever opened through `pcan`. It can now open
    through `socketcan` instead, for the Linux netdev channels
    `peak_channel_uses_socketcan` recognises, and a netdev that vanished out
    from under one of those is exactly the same provable non-event a native
    `socketcan` bus's missing interface is: the exclusion below follows the
    channel's actual route rather than the adapter's name.
    """
    routed_through_socketcan = effective_can_adapter(bus_config) == "socketcan"
    if not routed_through_socketcan or not raised_errno(error, errno_module.ENODEV):
        return None
    return {
        "ok": False,
        "tool": "can_session_start",
        "bus_id": bus_id,
        "adapter": bus_config.adapter,
        "error_type": CAN_INTERFACE_NOT_FOUND_ERROR,
        "field": f"can_buses.{bus_id}.channel",
        "channel": bus_config.channel,
        "summary": (
            f"SocketCAN interface {bus_config.channel} does not exist on this host, so the session was refused before "
            "any controller was addressed: the socket had nothing to bind to."
        ),
        "backend_error": str(error),
        "target_contacted": False,
        "side_effect_committed": False,
        "side_effect_status": "not_started",
        "retry_safe": True,
        **can_likely_causes(CAN_INTERFACE_NOT_FOUND_ERROR),
        **remediation_fields(CAN_INTERFACE_NOT_FOUND_ERROR),
    }


def names_one_netdev(channel: str) -> bool:
    """Whether this channel is a name the kernel could have given an interface.

    Asked before the name is joined onto ``SYSFS_NET_CLASS``, because the answer
    decides whether a filesystem path is built out of it at all. `.` and `..`
    match the character class and are excluded by name: both are directories that
    exist under every root and neither is an interface.
    """
    return channel not in {".", ".."} and SOCKETCAN_INTERFACE_NAME.fullmatch(channel) is not None


def socketcan_interface_state(channel: str) -> str | None:
    """``"up"``, ``"down"``, or ``None`` when the state was not read.

    ``None`` is the answer to every question that is not a reading: this host has
    no sysfs (it is not Linux), the interface has no directory under it (the name
    is not a netdev here), the flags file cannot be opened or is not a number, or
    the channel is not a name a netdev could have. Only a positive reading of a
    clear ``IFF_UP`` bit is a down link, because the refusal this feeds is a
    claim about the host and an unread state proves nothing about one.
    """
    if not names_one_netdev(channel):
        return None
    try:
        raw = Path(SYSFS_NET_CLASS, channel, "flags").read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        flags = int(raw.strip(), 16)
    except ValueError:
        return None
    return "up" if flags & IFF_UP else "down"


def socketcan_interface_down(bus_id: str, bus_config: CanBusConfig) -> JsonObject | None:
    """The refusal for a SocketCAN interface that is here and is down, or ``None``.

    The mirror of `socketcan_interface_missing`, and asked earlier than it for
    the reason the two answers differ. A missing interface announces itself: the
    bind fails with ENODEV and there is an exception to read. A down one does
    not, because the kernel binds a raw CAN socket to it quite happily and only
    the first receive or send says ENETDOWN, by which point the product has
    opened a socket and, without a drain, reported a started session over a link
    that carries nothing. So this is read before anything is opened, and it reads
    the state directly rather than inferring it from a failure that has not
    happened yet.

    The route decides, not the configured name, exactly as in
    `socketcan_interface_missing`: a `peak` bus whose channel is a Linux netdev
    opens through socketcan and reaches this, and a PCANBasic handle does not,
    whatever a directory of that name might happen to contain.

    Reads no python-can. A link that is down is a fact about the host, and the
    answer must not depend on whether an optional library imported.
    """
    if effective_can_adapter(bus_config) != "socketcan" or socketcan_interface_state(bus_config.channel) != "down":
        return None
    channel = bus_config.channel
    return {
        "ok": False,
        "tool": "can_session_start",
        "bus_id": bus_id,
        "adapter": bus_config.adapter,
        "error_type": CAN_INTERFACE_DOWN_ERROR,
        "field": f"can_buses.{bus_id}.channel",
        "channel": channel,
        "interface_state": "down",
        "summary": (
            f"SocketCAN interface {channel} is on this host and is down, so the session was refused before the socket "
            f"was opened: a socket bound to a down link carries no frame in either direction. Bring it up with `sudo "
            f"ip link set {channel} up`."
        ),
        # Carried on the refusal so that `classify_last_error` answers about this
        # link, and read from `CAN_LIKELY_CAUSES` rather than written out here so
        # that the classifier's own lookup for this type cannot say anything
        # else. #511 decided these three strings and this is still them; what
        # changed in #517 is that every other CAN refusal is answered the same
        # way instead of falling through to the COM port or debugger table.
        **can_likely_causes(CAN_INTERFACE_DOWN_ERROR),
        "target_contacted": False,
        "side_effect_committed": False,
        "side_effect_status": "not_started",
        "retry_safe": True,
        **remediation_fields(CAN_INTERFACE_DOWN_ERROR),
    }


def pcan_basic_library_error() -> str | None:
    """What the installed PCAN-Basic API says when it will not load, or ``None``.

    Asked by constructing the same ``PCANBasic`` object ``PcanBus.__init__``
    constructs as its very first statement, so the answer comes from the library
    rather than from a sentence written here. It raises ``OSError`` when
    ``find_library`` finds nothing and when the file it found will not load, and
    those are the two ways a host can have python-can and not have the driver.

    Reading it costs a ``LoadLibrary`` and touches no channel: the object is a
    handle onto the API, and every call that reaches a CAN controller is a method
    on it that this never makes.
    """
    try:
        from can.interfaces.pcan.basic import PCANBasic
    except Exception:
        # An import failure here is the interface module being unavailable, which
        # `CanInterfaceNotImplementedError` already answers for on the way in.
        return None
    try:
        PCANBasic()
    except OSError as error:
        return str(error)
    except Exception:
        # Anything else is not the library being absent, and a non-answer must
        # never be read as one.
        return None
    return None


def pcan_illegal_handle_text() -> str | None:
    """What the installed driver calls ``PCAN_ERROR_ILLHANDLE``, or ``None``.

    ``PcanBus`` builds its initialization exception out of
    ``PCANBasic.GetErrorText(status, 0x9)`` and carries the text and nothing
    else: the status code is not copied onto the exception, so the text is the
    only thing a classifier has to work with. Rather than hard-coding the
    sentence the bench happened to see, this asks the same function, in the same
    language, for the same code, and the comparison is against the library.
    """
    try:
        from can.interfaces.pcan.basic import PCAN_ERROR_ILLHANDLE, PCAN_ERROR_OK, PCANBasic
    except Exception:
        return None
    try:
        status, text = PCANBasic().GetErrorText(PCAN_ERROR_ILLHANDLE, 0x9)
    except Exception:
        return None
    if status != PCAN_ERROR_OK or not isinstance(text, bytes):
        return None
    return text.decode("utf-8", errors="replace")


def pcan_available_channels() -> list[str]:
    """The PCAN channel names the driver enumerates right now.

    python-can's own detection, so a channel this reports is a channel
    ``can.Bus(interface="pcan")`` could be pointed at. Empty is deliberately not
    read as "nothing is attached": the same list comes back empty when the
    library is absent and when the attached-channel query itself fails, and a
    non-answer must not become evidence.
    """
    try:
        from can.interfaces.pcan.pcan import PcanBus

        configs = PcanBus._detect_available_configs()
    except Exception:
        return []
    return [str(entry["channel"]) for entry in configs if isinstance(entry, dict) and entry.get("channel")]


def can_adapter_library_missing(error: BaseException, bus_id: str, bus_config: CanBusConfig) -> JsonObject | None:
    """The refusal for an adapter whose backend library is not installed, or ``None``.

    The strongest no-contact claim on this path, and the one the bench met
    twice: python-can raises before a driver object exists, so there is no frame,
    no ACK and no bus state that could have been touched, because there was
    nothing to touch them through. The contact-marker rule has always covered
    this shape; the peak open path classified it into the unproven bucket
    instead and every attempt cost an operator a `recover`.

    Two ways in, and both are answered by the installed library rather than by a
    string. ``CanInterfaceNotImplementedError`` is what ``can.Bus`` raises when
    the interface module will not import at all. And for a `peak` bus that
    actually opens through PCANBasic, ``PcanBus.__init__`` constructs
    ``PCANBasic()`` as its first statement, so a host where that construction
    fails is a host where nothing after it ran, whatever the exception that
    came back said.

    A `peak` bus whose channel routes it through `socketcan` instead (see
    `peak_channel_uses_socketcan`) is read as `socketcan` here too, on both
    questions: `CanInterfaceNotImplementedError` on such a bus names the
    interface module that actually failed to import, and a missing PCANBasic
    API is not asked about at all, since this bus was never going to construct
    one. Without that, a host that has SocketCAN but not PCANBasic (an
    ordinary Linux box `peak_channel_uses_socketcan` exists for) could see an
    unrelated socketcan failure misreported as a missing vendor library.
    """
    effective_adapter = effective_can_adapter(bus_config)
    interface = "pcan" if effective_adapter == "peak" else effective_adapter
    library: str | None = None
    detail: str | None = None
    with suppress(Exception):
        import can

        not_implemented = getattr(can, "CanInterfaceNotImplementedError", None)
        if isinstance(not_implemented, type) and isinstance(error, not_implemented):
            library, detail = f"python-can interface for {interface}", str(error)
    if library is None and interface == "pcan":
        absent = pcan_basic_library_error()
        if absent is not None:
            library, detail = "PCAN-Basic API", absent
    if library is None:
        return None
    return {
        "ok": False,
        "tool": "can_session_start",
        "bus_id": bus_id,
        "adapter": bus_config.adapter,
        "error_type": CAN_ADAPTER_LIBRARY_MISSING_ERROR,
        "channel": bus_config.channel,
        "missing_library": library,
        "summary": (
            f"The {library} this bus is driven through is not installed on this host, so the session was refused "
            "before any driver object existed: nothing was opened and no controller was addressed."
        ),
        "backend_error": detail or str(error),
        "target_contacted": False,
        "side_effect_committed": False,
        "side_effect_status": "not_started",
        "retry_safe": True,
        **can_likely_causes(CAN_ADAPTER_LIBRARY_MISSING_ERROR),
        **remediation_fields(CAN_ADAPTER_LIBRARY_MISSING_ERROR),
    }


def peak_channel_not_available(error: BaseException, bus_id: str, bus_config: CanBusConfig) -> JsonObject | None:
    """The refusal for a PCAN channel the driver does not have, or ``None``.

    ``Initialize`` only, and that is the contract. ``PcanBus.__init__`` calls
    ``PCANBasic.Initialize`` and raises on anything but ``PCAN_ERROR_OK`` before
    it makes the four ``SetValue`` calls below it, and only those four run on a
    channel that is already on the bus. ``PCAN_ERROR_ILLHANDLE`` from the first
    of those two places says the handle names no channel: nothing was opened,
    nothing ACKed, and the bench is exactly as the last call that did reach it
    left it.

    The exception carries the driver's error text and not its status code, so the
    text is compared against what the same ``GetErrorText`` call answers for that
    code. A driver that words it differently is caught by the second question:
    a channel absent from a non-empty enumeration is a channel that is not there.
    An empty enumeration answers nothing and is not used, because it is also what
    a driver that will not enumerate returns.

    Unlike `can_adapter_library_missing`, a `peak` bus routed through
    `socketcan` needs no extra guard here: `PcanCanInitializationError` is
    raised only from inside `PcanBus.__init__`, which such a bus never
    reaches, so the `isinstance` check below already excludes it on its own.
    """
    if bus_config.adapter != "peak":
        return None
    initialization = None
    with suppress(Exception):
        from can.interfaces.pcan.pcan import PcanCanInitializationError

        initialization = PcanCanInitializationError
    if not isinstance(initialization, type) or not isinstance(error, initialization):
        return None
    channels = pcan_available_channels()
    illegal_handle = pcan_illegal_handle_text()
    absent = bool(channels) and bus_config.channel not in channels
    if not absent and not (illegal_handle is not None and str(error).strip() == illegal_handle.strip()):
        return None
    result = {
        "ok": False,
        "tool": "can_session_start",
        "bus_id": bus_id,
        "adapter": bus_config.adapter,
        "error_type": CAN_CHANNEL_NOT_AVAILABLE_ERROR,
        "field": f"can_buses.{bus_id}.channel",
        "channel": bus_config.channel,
        "summary": (
            f"PCAN channel {bus_config.channel} is not a channel this driver has, so the session was refused where "
            "the channel would have been initialized: no channel was opened and nothing was put on any bus."
        ),
        "backend_error": str(error),
        "target_contacted": False,
        "side_effect_committed": False,
        "side_effect_status": "not_started",
        "retry_safe": True,
        **can_likely_causes(CAN_CHANNEL_NOT_AVAILABLE_ERROR),
        **remediation_fields(CAN_CHANNEL_NOT_AVAILABLE_ERROR),
    }
    if channels:
        result["available_channels"] = sorted(channels)
    return result


def open_python_can_adapter(config: AgenticHILConfig, bus_id: str, bus_config: CanBusConfig, clear_rx_queue: bool, contact: ContactMarker | None = None) -> JsonObject:
    """Open a python-can bus, recording contact where it becomes provable.

    What the marker means on this backend: the successful return of
    ``can.Bus()``. Everything a python-can backend does to join a bus happens
    inside that constructor (SocketCAN creates and binds its raw socket there,
    PCAN runs `PCANBasic.Initialize` and its follow-up `SetValue` calls there),
    so a constructor that returned is a controller that is on the bus, ACKing.
    Nothing before it has addressed a controller at all.

    The marker is optional here and on the bridge for the same reason it is on
    ``open_adapter``: a caller that only wants the adapter still gets one. The
    caller that decides between a refusal and a quarantine passes its own.
    """
    contact = contact if contact is not None else ContactMarker()
    if (
        bus_config.adapter == "peak"
        and not is_windows_peak_channel(bus_config.channel)
        and os.name != "nt"
        and not PEAK_LINUX_NETDEV_CHANNEL.fullmatch(bus_config.channel)
    ):
        return {"ok": False, "tool": "can_session_start", "bus_id": bus_id, "adapter": bus_config.adapter, "error_type": "config_invalid", "field": f"can_buses.{bus_id}.channel", "summary": "PEAK adapter on Linux expects a SocketCAN-style interface name such as can0.", "side_effect_committed": False}
    try:
        import can
    except ImportError as error:
        # The import's own line, with its type, is what tells a missing package
        # from a blocked module or a python-can failing inside its own imports.
        return {"ok": False, "tool": "can_session_start", "bus_id": bus_id, "adapter": bus_config.adapter, "error_type": "can_backend_not_available", "summary": "python-can is not installed or could not be imported. Install agentic-hil[can] to use direct CAN adapters.", "backend_error": f"{type(error).__name__}: {error}", "side_effect_committed": False, **remediation_fields("can_backend_not_available"), **can_likely_causes("can_backend_not_available")}

    def open_failure(error: BaseException) -> JsonObject:
        return {"ok": False, "tool": "can_session_start", "bus_id": bus_id, "adapter": bus_config.adapter, "error_type": "can_adapter_open_failed", "summary": "CAN adapter could not be opened.", "backend_error": str(error), **remediation_fields("can_adapter_open_failed"), **can_likely_causes("can_adapter_open_failed")}

    # A `peak` bus whose channel names a Linux kernel netdev is routed to
    # `socketcan`, the same interface a `socketcan` bus opens through, rather
    # than to `pcan`: `PcanBus` speaks PCANBasic and cannot open a netdev at
    # all, so a channel the guard above accepted as SocketCAN-shaped and then
    # handed to `pcan` was never going to open: it would fail exactly as if
    # the channel did not exist, on hardware that does. `effective_can_adapter`
    # is the one place that answers this, so everything below that depends on
    # which backend actually opened -- listen-only enforcement, bitrate
    # honesty, the summary -- reads the same answer this does.
    effective_adapter = effective_can_adapter(bus_config)
    peak_via_socketcan = bus_config.adapter == "peak" and effective_adapter == "socketcan"
    # Before the listen-only precondition, and that order is part of the
    # contract rather than an accident of where the line was added. The
    # precondition's SocketCAN branch reads the kernel's ctrlmode and, for a CAN
    # link carrying no ctrlmode flags, answers "<channel> is up without
    # listen-only, so its controller sends dominant ACK bits" -- which is false
    # about a link that is administratively down, and was the refusal a
    # `listen_only: true` bus on a down interface got. A down link is settled
    # first, so the one refusal an operator reads is the one that is true.
    down = socketcan_interface_down(bus_id, bus_config)
    if down is not None:
        return down
    interface = "pcan" if effective_adapter == "peak" else effective_adapter
    bus_kwargs: JsonObject = {
        "interface": interface,
        "channel": bus_config.channel,
        "bitrate": bus_config.bitrate,
        "fd": bus_config.fd,
        "receive_own_messages": bus_config.receive_own_messages,
    }
    if bus_config.listen_only:
        refused = listen_only_precondition(can, interface, bus_id, bus_config, bus_kwargs)
        if refused is not None:
            return refused
    # Which backend can prove, from the exception class alone, that it never
    # joined the bus. SocketCAN can: the controller is brought up out of band
    # with `ip link`, and `SocketcanBus()` only creates and binds a raw socket,
    # so a failure there leaves the interface exactly as this call found it.
    #
    # PCAN deliberately cannot, and is deliberately absent. python-can 4.6.1
    # raises `PcanCanInitializationError` from four `SetValue` calls that run
    # *after* `PCANBasic.Initialize` has already succeeded (error frames, echo
    # frames, auto-reset, the receive event), and every one of them raises
    # before `BusABC.__init__`, so no bus object exists to shut down, the
    # best-effort destructor has no `_is_shutdown` state to consult, and nothing
    # is returned here that could be closed. The class carries no phase marker
    # to tell those apart from the `Initialize` refusal above them. An
    # initialized PCAN channel is on the bus: it ACKs, and at a wrong bitrate it
    # emits error frames. That is the unknown quarantine exists for, so this
    # path keeps the markerless result and the lease stays contained.
    #
    # What does prove it on this backend is not the class but two answers from
    # the installed library, and `can_adapter_library_missing` and
    # `peak_channel_not_available` below ask for them: an API that will not load
    # at all, and an `Initialize` refusal over a handle the driver itself calls
    # invalid. Neither is a phase marker on the exception, which is why they are
    # asked separately and after this check rather than folded into it.
    #
    # Read defensively off the module because tests (and old python-can) may not
    # provide the class.
    proves_no_contact = getattr(can, "CanInitializationError", None) if interface == "socketcan" else None
    initialization_errors = (proves_no_contact,) if isinstance(proves_no_contact, type) else ()
    try:
        bus = can.Bus(**bus_kwargs)
    except Exception as error:
        if interface == "socketcan":
            # Asked before the class check below, because it answers a stronger
            # question than that check can: the class says which failures
            # *cannot* have joined the bus, and this says the interface the bind
            # would have joined is not on this host at all.
            missing = socketcan_interface_missing(error, bus_id, bus_config)
            if missing is not None:
                return missing
        # Asked for every backend, and in this order. A library that is not
        # installed leaves nothing for a driver call to have happened through, so
        # it answers before any question about a channel; a channel the driver
        # does not have was never initialized. Both are the same claim the
        # SocketCAN check above makes, on the two places a PCAN bus can be
        # provably innocent, and neither reaches the marker below.
        absent = can_adapter_library_missing(error, bus_id, bus_config) or peak_channel_not_available(error, bus_id, bus_config)
        if absent is not None:
            return absent
        failure = open_failure(error)
        if initialization_errors and isinstance(error, initialization_errors):
            # Provably never on the bus: refuse, do not quarantine. Every other
            # exception class, and every failure on a backend that is not in
            # `initialization_errors`, keeps the markerless result: a
            # partially initialized channel participates on the bus (it ACKs
            # and can emit error frames at a wrong bitrate), and nothing here
            # can disprove one was left behind.
            failure.update({"side_effect_committed": False, "side_effect_status": "not_started", "retry_safe": True})
        else:
            # And this is why the marker has a third state rather than being a
            # flag. A constructor that raised somewhere other than the two places
            # that prove innocence may have left a controller on the bus; an
            # unset marker read as "no contact" would hand that bench straight
            # back. The failure keeps its quarantine, and the marker says why it
            # is not the one deciding.
            contact.record_unproven("python_can_bus_constructor")
        return failure
    contact.record("python_can_bus_constructed")
    shutdown = getattr(bus, "shutdown", None)
    try:
        provisional = register_provisional_handle(current_process_owner(), f"can:{bus_id}", shutdown if callable(shutdown) else lambda: None)
    except BaseException as register_error:
        try:
            if callable(shutdown):
                shutdown()
        except BaseException as cleanup_error:
            if not isinstance(register_error, Exception):
                register_error.args = (*register_error.args, f"Cleanup error: {cleanup_error}")
                raise
            return {**open_failure(register_error), "cleanup_error": str(cleanup_error)}
        if not isinstance(register_error, Exception):
            raise
        return {**open_failure(register_error), "cleanup_confirmed": True}
    try:
        session = PythonCanAdapterSession(bus_config.adapter, bus, bus_config.timeout_s, bus_config.fd)
    except BaseException as primary_error:
        try:
            if callable(shutdown):
                shutdown()
        except BaseException as cleanup_error:
            # Keep the raw bus registered for a retried service.close(); the
            # markerless result is what quarantines the lease over the
            # unconfirmed adapter.
            if not isinstance(primary_error, Exception):
                primary_error.args = (*primary_error.args, f"Cleanup error: {cleanup_error}")
                raise
            return {**open_failure(primary_error), "cleanup_error": str(cleanup_error)}
        discharge_provisional_handle(provisional)
        if not isinstance(primary_error, Exception):
            raise
        # The adapter was confirmed shut down, so the bus ends where a normal
        # open/shutdown cycle ends it.
        return {**open_failure(primary_error), "cleanup_confirmed": True}
    unconfirmed = listen_only_unconfirmed(can, interface, bus, bus_id, bus_config)
    if unconfirmed is not None:
        # An initialized PCAN channel is already on the bus, so unlike the
        # SocketCAN precondition above this cannot refuse before contact. What
        # it bounds is the exposure: an unconfirmed listen-only is closed at the
        # open instead of being carried, silently, for the length of a session.
        try:
            session.close()
        except BaseException as cleanup_error:
            # Keep the bus registered for a retried service.close() and stay
            # markerless, so the lease quarantines over the unconfirmed adapter.
            if not isinstance(cleanup_error, Exception):
                raise
            return {**unconfirmed, "cleanup_error": str(cleanup_error)}
        discharge_provisional_handle(provisional)
        return {**unconfirmed, "cleanup_confirmed": True}
    discharge_provisional_handle(provisional)
    summary = "CAN adapter opened."
    if peak_via_socketcan:
        # `backend` already says `socketcan`; this is the sentence an operator
        # reading past that field sees, since a `peak` bus opening through
        # anything but `pcan` is the one thing here worth explaining rather than
        # only naming.
        summary = f"CAN adapter opened through SocketCAN: channel {bus_config.channel} names a Linux kernel netdev, which PCANBasic cannot open, so this `peak` bus was routed to the socketcan backend instead of pcan."
    result = {"ok": True, "tool": "can_session_start", "bus_id": bus_id, "adapter": bus_config.adapter, "backend": interface, "session": session, "summary": summary}
    if bus_config.listen_only:
        result.update({"listen_only": True, "listen_only_enforcement": LISTEN_ONLY_ENFORCEMENT[effective_adapter]})
    return result


def listen_only_precondition(can_module: object, interface: str, bus_id: str, bus_config: CanBusConfig, bus_kwargs: JsonObject) -> JsonObject | None:
    """Settle `listen_only: true` before anything is opened, where that is possible.

    Returns a refusal, or ``None`` and the mutated ``bus_kwargs`` the mode is
    requested through. Two backends, two different answers, and the asymmetry is
    the whole point of this function existing.
    """
    if interface == "socketcan":
        link = socketcan_link_listen_only(bus_config.channel)
        if link["listen_only"] is True:
            return None
        return {
            "ok": False,
            "tool": "can_session_start",
            "bus_id": bus_id,
            "adapter": bus_config.adapter,
            "error_type": LISTEN_ONLY_UNSUPPORTED_ERROR,
            "field": f"can_buses.{bus_id}.listen_only",
            "listen_only_requested": True,
            "listen_only_confirmed": False,
            "link_state": link["detail"],
            "summary": (
                f"`listen_only: true` cannot be honoured on SocketCAN interface {bus_config.channel}: the mode belongs to the "
                f"kernel's CAN controller, not to the socket this process opens, and it is not in force. {link['detail']}"
            ),
            "side_effect_committed": False,
            "side_effect_status": "not_started",
            "retry_safe": True,
            **can_likely_causes(LISTEN_ONLY_UNSUPPORTED_ERROR),
            **remediation_fields(LISTEN_ONLY_UNSUPPORTED_ERROR, bus_config.adapter),
        }
    # PCAN. python-can takes no `listen_only` keyword; the mode is
    # `state=BusState.PASSIVE`, which sets PCAN_LISTEN_ONLY through PCANBasic.
    passive = getattr(getattr(can_module, "BusState", None), "PASSIVE", None)
    if passive is None:
        return {
            "ok": False,
            "tool": "can_session_start",
            "bus_id": bus_id,
            "adapter": bus_config.adapter,
            "error_type": LISTEN_ONLY_UNSUPPORTED_ERROR,
            "field": f"can_buses.{bus_id}.listen_only",
            "listen_only_requested": True,
            "listen_only_confirmed": False,
            "summary": (
                "`listen_only: true` cannot be honoured: this python-can installation exposes no `can.BusState.PASSIVE`, which is "
                "the only way the PCAN backend expresses listen-only. Install python-can 4.x."
            ),
            "side_effect_committed": False,
            "side_effect_status": "not_started",
            "retry_safe": True,
            **can_likely_causes(LISTEN_ONLY_UNSUPPORTED_ERROR),
            **remediation_fields(LISTEN_ONLY_UNSUPPORTED_ERROR, bus_config.adapter),
        }
    bus_kwargs["state"] = passive
    return None


def listen_only_unconfirmed(can_module: object, interface: str, bus: object, bus_id: str, bus_config: CanBusConfig) -> JsonObject | None:
    """Whether an opened adapter failed to confirm the listen-only it was asked for.

    Returns ``None`` when there is nothing to answer for: the flag is off, or
    the backend settled it before the bus existed.
    """
    if not bus_config.listen_only or interface != "pcan":
        return None
    state = pcan_listen_only_state(can_module, bus)
    if state["listen_only"] is True:
        return None
    return {
        "ok": False,
        "tool": "can_session_start",
        "bus_id": bus_id,
        "adapter": bus_config.adapter,
        "error_type": LISTEN_ONLY_UNCONFIRMED_ERROR,
        "field": f"can_buses.{bus_id}.listen_only",
        "listen_only_requested": True,
        "listen_only_confirmed": False,
        "driver_state": state["detail"],
        "summary": (
            f"`listen_only: true` was requested on PCAN channel {bus_config.channel} and the driver did not confirm it, so the "
            f"channel was closed rather than used to observe a bus it would have ACKed on. {state['detail']}"
        ),
        **remediation_fields(LISTEN_ONLY_UNCONFIRMED_ERROR, bus_config.adapter),
        **can_likely_causes(LISTEN_ONLY_UNCONFIRMED_ERROR),
    }


def pcan_listen_only_state(can_module: object, bus: object) -> JsonObject:
    """Re-assert PCAN's listen-only parameter after initialization, then measure it.

    Both halves are needed. python-can 4.6.1 applies `state` from the
    constructor *before* `PCANBasic.Initialize` and discards the `SetValue`
    return code, so the constructor's request may never have reached an
    initialized channel and nothing would have said so. Assigning the property
    again runs the same `SetValue` against a channel that exists; reading
    PCAN_LISTEN_ONLY back turns the result from a promise into a measurement.
    """
    passive = getattr(getattr(can_module, "BusState", None), "PASSIVE", None)
    if passive is not None:
        try:
            bus.state = passive
        except Exception as error:
            return {"listen_only": False, "detail": f"PCAN refused the listen-only mode: {type(error).__name__}: {error}."}
    basic = _optional_module("can.interfaces.pcan.basic")
    parameter = getattr(basic, "PCAN_LISTEN_ONLY", None)
    expected = getattr(basic, "PCAN_PARAMETER_ON", None)
    error_ok = getattr(basic, "PCAN_ERROR_OK", None)
    get_value = getattr(getattr(bus, "m_objPCANBasic", None), "GetValue", None)
    handle = getattr(bus, "m_PcanHandle", None)
    if parameter is None or expected is None or error_ok is None or not callable(get_value) or handle is None:
        return {"listen_only": False, "detail": "The PCANBasic listen-only parameter could not be read back from this python-can build, so the mode is unverifiable here."}
    try:
        status, value = get_value(handle, parameter)
    except Exception as error:
        return {"listen_only": False, "detail": f"Reading PCAN_LISTEN_ONLY back from the driver failed: {type(error).__name__}: {error}."}
    if status != error_ok:
        return {"listen_only": False, "detail": f"The driver refused to report PCAN_LISTEN_ONLY (status {status})."}
    if value != expected:
        return {"listen_only": False, "detail": "The driver reports PCAN_LISTEN_ONLY off: this channel would send dominant ACK bits."}
    return {"listen_only": True, "detail": "The driver reports PCAN_LISTEN_ONLY on."}


def socketcan_link_listen_only(channel: str) -> JsonObject:
    """Whether the kernel has this CAN interface in listen-only mode.

    Nothing here sets anything: SocketCAN's listen-only is a controller ctrlmode
    carried on the netdev, and a raw CAN socket cannot change it. Every answer
    that is not a positive reading is reported as *not* in listen-only, because
    the flag exists to be a proof and an unread ctrlmode proves nothing.
    """
    unknown = "The interface's control mode could not be read"
    executable = next((path for path in IP_COMMAND_PATHS if Path(path).is_file()), None)
    if executable is None:
        # The platform answer is the more useful one where it applies, and it is
        # decided by what was found rather than before looking, so that the whole
        # path stays reachable from a test on either operating system.
        return {"listen_only": False, "detail": "SocketCAN interfaces, and the listen-only control mode, exist only on Linux." if os.name == "nt" else f"{unknown}: iproute2 (`ip`) is not installed at any of {', '.join(IP_COMMAND_PATHS)}."}
    command = [executable, "-details", "-json", "link", "show", "dev", channel]
    try:
        completed = subprocess.run(
            command,
            env=child_environment(),
            capture_output=True,
            text=True,
            timeout=LINK_QUERY_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return {"listen_only": False, "detail": f"{unknown}: `ip link show dev {channel}` could not be run ({type(error).__name__}: {error})."}
    if completed.returncode != 0:
        return {"listen_only": False, "detail": f"{unknown}: `ip link show dev {channel}` exited {completed.returncode} ({completed.stderr.strip()[:200] or 'no output'})."}
    try:
        links = json.loads(completed.stdout)
    except (json.JSONDecodeError, ValueError):
        return {"listen_only": False, "detail": f"{unknown}: `ip -json link show` returned no JSON; iproute2 4.15 or newer reports the control mode this way."}
    if not isinstance(links, list) or len(links) != 1 or not isinstance(links[0], dict):
        return {"listen_only": False, "detail": f"{unknown}: `ip -json link show dev {channel}` did not describe exactly one interface."}
    link_info = links[0].get("linkinfo")
    kind = link_info.get("info_kind") if isinstance(link_info, dict) else None
    if kind != "can":
        if not isinstance(kind, str):
            return {"listen_only": False, "detail": f"{unknown}: `ip -json link show dev {channel}` reported no link kind, so nothing says this is a CAN controller."}
        return {"listen_only": False, "detail": f"{channel} is a {kind} interface, which has no CAN controller and therefore no listen-only mode to be in."}
    info_data = link_info.get("info_data")
    # A CAN link with no ctrlmode flags set omits the key; that is a reading, not
    # a gap. `ctrlmode` is an array in every iproute2 that emits JSON; a scalar
    # is accepted defensively rather than read as an absence.
    raw_modes = info_data.get("ctrlmode", []) if isinstance(info_data, dict) else None
    modes = raw_modes if isinstance(raw_modes, list) else [raw_modes]
    if raw_modes is None or not all(isinstance(mode, str) for mode in modes):
        return {"listen_only": False, "detail": f"{unknown}: `ip -json link show dev {channel}` reported no readable ctrlmode."}
    if not any(mode.strip().lower() == "listen-only" for mode in modes):
        return {"listen_only": False, "detail": f"{channel} is up without listen-only, so its controller sends dominant ACK bits."}
    return {"listen_only": True, "detail": f"The kernel reports {channel} in listen-only mode."}


def _optional_module(name: str) -> object | None:
    try:
        return importlib.import_module(name)
    except Exception:
        return None


class ProcessCanAdapterSession(ProcessBridgeSession):
    adapter_name = "process"
    error_prefix = "can_adapter"
    bridge_label = "CAN adapter bridge"

    def __init__(self, child: subprocess.Popen[str], timeout_s: float = 10.0):
        super().__init__(child)
        self.timeout_s = timeout_s

    def _bridge_error(self, kind: str, summary: str) -> JsonObject:
        """The transport's own refusal, carrying the causes of its CAN error type.

        `agentic_hil.bridge` builds the type out of `error_prefix` and the kind
        it is called with and knows nothing about CAN, so the row is attached
        here, where the prefix that makes it a CAN error type is set. These
        dictionaries go back to `open_process_adapter` and into the report
        unchanged, so this is the one place the causes can be put on them.
        """
        result = super()._bridge_error(kind, summary)
        return {**result, **can_likely_causes(result.get("error_type"))}

    def send(self, frame: CanFrame) -> JsonObject:
        result = self.request("send", {"frame": bridge_frame(frame)}, self.timeout_s)
        if result.get("ok") is True and (set(result) - {"ok", "backend", "summary"} or not _optional_strings(result, "backend", "summary")):
            return invalid_can_bridge_response("send")
        return result

    def read(self, max_frames: int, wait_timeout_s: float) -> JsonObject:
        request_timeout_s = min(wait_timeout_s, self.timeout_s) + 1.0
        result = self.request("read", {"max_frames": max_frames, "wait_timeout_s": wait_timeout_s}, request_timeout_s)
        if result.get("ok") is True and (set(result) - {"ok", "backend", "summary", "frames"} or not _optional_strings(result, "backend", "summary") or not isinstance(result.get("frames"), list)):
            return invalid_can_bridge_response("read")
        return result


# The `open` failures the bridge transport synthesizes *after* the request was
# handed to the child: nothing came back (`timeout`), or something came back that
# this protocol cannot read (`invalid_response`). The bridge may have acted on the
# request in either case, and nothing that arrived says whether it did. The two
# raised before the write (`can_adapter_process_exited`,
# `can_adapter_invalid_request`) are deliberately absent: they prove the bridge
# was never asked, which is what lets a refusal say the bus was not touched.
BRIDGE_OPEN_UNANSWERED = frozenset({"can_adapter_timeout", "can_adapter_invalid_response"})

# The field a bridge sets on its own `ok: false` to say its channel was already
# on the bus when the step that failed ran.
BRIDGE_CHANNEL_OPEN_KEY = "channel_open"


def bridge_opened_before_failing(opened: JsonObject) -> bool:
    """Whether a bridge's own refusal of `open` says the channel was already up.

    Where the boundary runs, and why it is read off a field rather than off the
    error type:

    Protocol v2 is one request and one response, so there is no separate open
    acknowledgment for a later failure to arrive after: everything the bridge
    has to say about a failed `open` is in that one error object. A bridge that
    never got a channel and a bridge that opened one and then failed at a later
    step of its own initialization answer in the same envelope, and the error
    type cannot separate them: it names what went wrong, not when, and it is a
    string the bridge chose. So the bridge is asked to say which of the two it
    is, in the first person, about the only thing it alone can know.

    ``channel_open: true`` is that statement. Anything else (the field absent,
    ``false``, or not a boolean) leaves the failure where it has always been: a
    refusal that says the bus was not touched and is safe to retry. That keeps
    the most common bridge failure of all unchanged: a mistyped channel, `open`
    refused cleanly before anything was opened, which is a bad config and not a
    bench incident. A field on the error response and not a version bump, the
    same way `listen_only` was added to the success response: a bridge that does
    not know the field is unaffected.

    The asymmetry is deliberate. Withholding the marker costs a bench a
    `side_effect_status: unknown` it may not have earned; claiming
    `side_effect_committed: false` over a bridge that is sitting on the bus hands
    back a bench that is still being driven. Only a positive statement moves it.

    The two failures raised before the request was written
    (`can_adapter_process_exited`, `can_adapter_invalid_request`) cannot acquire
    the field by accident: the transport synthesizes those itself and never sets
    it. A bridge that spells one of those error types *and* claims an open
    channel has answered, and is taken at its word in the safe direction.
    """
    return opened.get("ok") is False and opened.get(BRIDGE_CHANNEL_OPEN_KEY) is True


def open_process_adapter(config: AgenticHILConfig, bus_id: str, bus_config: CanBusConfig, clear_rx_queue: bool, contact: ContactMarker | None = None) -> JsonObject:
    """Open the bridge, recording contact from what the bridge itself said.

    What the marker means on this backend: the bridge answered its open request
    with ``ok: true``. That is the bridge's own claim to be on the bus, and it is
    the only evidence available: this is code the project did not write, and
    forwarding a request proves nothing about what the far side did with it.

    The two unanswered outcomes get the third state instead. A request that was
    written to the child and then timed out, or came back in a shape this
    protocol cannot read, leaves the far side's state to the far side: neither
    contact nor its absence can be shown, and reading silence as innocence is
    what would give a bench back while a bridge is sitting on the bus.

    A bridge's own ``ok: false`` gets the third state too, but only where the
    bridge says its channel was already open when it failed. See
    ``bridge_opened_before_failing`` for where that boundary runs. A clean
    refusal of `open` keeps saying the bus was not touched.
    """
    contact = contact if contact is not None else ContactMarker()
    if not bus_config.executable:
        return {"ok": False, "tool": "can_session_start", "bus_id": bus_id, "adapter": "process", "error_type": "config_invalid", "field": f"can_buses.{bus_id}.executable", "summary": "adapter: process requires executable.", "side_effect_committed": False}
    executable = resolve_work_path(config, bus_config.executable)
    if not Path(executable).is_file():
        return {"ok": False, "tool": "can_session_start", "bus_id": bus_id, "adapter": "process", "error_type": "can_adapter_not_found", "summary": "CAN adapter bridge executable could not be found.", "side_effect_committed": False, **remediation_fields("can_adapter_not_found"), **can_likely_causes("can_adapter_not_found")}
    command = invocation(executable)
    try:
        child = spawn_managed_process(
            command,
            cwd=str(Path(executable).parent),
            env=child_environment(PYTHON_INSTALL_ENV),
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as error:
        return {"ok": False, "tool": "can_session_start", "bus_id": bus_id, "adapter": "process", "error_type": "can_adapter_process_start_failed", "summary": "CAN adapter bridge process could not be started.", "backend_error": str(error), "side_effect_committed": False, **remediation_fields("can_adapter_process_start_failed"), **can_likely_causes("can_adapter_process_start_failed")}
    session = ProcessCanAdapterSession(child, bus_config.timeout_s)
    try:
        opened = session.request("open", {"channel": bus_config.channel, "bitrate": bus_config.bitrate, "fd": bus_config.fd, "data_bitrate": bus_config.data_bitrate, "receive_own_messages": bus_config.receive_own_messages, "listen_only": bus_config.listen_only, "clear_rx_queue": clear_rx_queue, "poll_interval_ms": bus_config.poll_interval_ms}, bus_config.timeout_s)
    except BaseException as primary_error:
        # An interrupt raised across the request may have left the open request
        # sitting with the child, which is the unanswered case again and not a
        # proof of anything.
        contact.record_unproven("can_bridge_open_interrupted")
        try:
            session.close()
        except BaseException as cleanup_error:
            primary_error.args = (*primary_error.args, f"Bridge cleanup error: {cleanup_error}")
        raise
    opened_before_failing = bridge_opened_before_failing(opened)
    if opened.get("ok") is True:
        contact.record("can_bridge_open_confirmed")
    elif opened.get("error_type") in BRIDGE_OPEN_UNANSWERED:
        contact.record_unproven("can_bridge_open_unanswered")
    elif opened_before_failing:
        contact.record_unproven("can_bridge_failed_after_channel_open")
    valid_open = (
        opened.get("ok") is True
        and opened.get("protocol_version") == BRIDGE_PROTOCOL_VERSION
        and not set(opened) - {"ok", "protocol_version", "backend", "summary", "listen_only"}
        and _optional_strings(opened, "backend", "summary")
        and ("listen_only" not in opened or isinstance(opened["listen_only"], bool))
    )
    # Being told is not the same as complying. The request has always carried
    # `listen_only`; a bridge that dropped it answered `ok` all the same, and the
    # caller was told a bus was being observed passively by a node that ACKed.
    # So the confirmation is required from the response, and only where the
    # guarantee was actually asked for: a bridge that never sees
    # `listen_only: true` is unaffected.
    listen_only_confirmed = not bus_config.listen_only or opened.get("listen_only") is True
    if not valid_open or not listen_only_confirmed:
        # `side_effect_committed: False` is a claim that the bridge is not on the
        # bus, and this path makes it only where something backs it: a bridge's
        # own `ok: false` that does not report an open channel, or a failure
        # raised before its open request was sent. A bridge that answered
        # `ok: true` has opened, whatever disqualified the response afterwards
        # (its shape, or a listen-only it did not confirm). A request that was
        # delivered and then not answered leaves the far side's state to the far
        # side, and a bridge that refused while reporting `channel_open: true`
        # failed with its channel already on the bus. Those withhold the marker
        # rather than assume the reading that looks better, and
        # `mark_side_effect` renders the absence as
        # `side_effect_status: unknown`. `cleanup_confirmed` still releases the
        # lease, so what changes is what the report claims and not whether a
        # bench goes into recovery.
        bus_contact_unknown = opened.get("ok") is True or opened.get("error_type") in BRIDGE_OPEN_UNANSWERED or opened_before_failing
        if opened.get("ok") is True:
            opened = (
                {"ok": False, "error_type": "can_adapter_protocol_unsupported", "summary": "CAN process adapter must return a valid protocol version 2 open response.", **remediation_fields("can_adapter_protocol_unsupported"), **can_likely_causes("can_adapter_protocol_unsupported")}
                if not valid_open
                else {
                    "ok": False,
                    "error_type": LISTEN_ONLY_UNCONFIRMED_ERROR,
                    "field": f"can_buses.{bus_id}.listen_only",
                    "listen_only_requested": True,
                    "listen_only_confirmed": False,
                    "summary": (
                        "`listen_only: true` was sent to this CAN bridge in the open request and its response did not confirm it, so the "
                        "session was refused rather than opened on an unproven promise. A bridge that honours the mode answers "
                        "`listen_only: true` in its open result."
                    ),
                    **remediation_fields(LISTEN_ONLY_UNCONFIRMED_ERROR, "process"),
                    **can_likely_causes(LISTEN_ONLY_UNCONFIRMED_ERROR),
                }
            )
        try:
            session.close()
        except BridgeCleanupError as cleanup_error:
            return {"tool": "can_session_start", "bus_id": bus_id, "adapter": "process", "command": command_for_log(command), **remediation_fields(opened.get("error_type"), "process"), **can_likely_causes(opened.get("error_type")), **opened, "cleanup_required": True, "cleanup_error": cleanup_error.result, "session": session}
        # Named apart from the marker parameter it used to shadow: three branches
        # above now write to that marker, and a rebind here read as one of them.
        no_contact_field: JsonObject = {} if bus_contact_unknown else {"side_effect_committed": False}
        # The causes go in ahead of `**opened` for the reason `can_send` does
        # it: a bridge that answered with causes of its own keeps them, and a
        # bridge that named one of these error types without them gets the row
        # the same failure has everywhere else.
        return {"tool": "can_session_start", "bus_id": bus_id, "adapter": "process", "command": command_for_log(command), **remediation_fields(opened.get("error_type"), "process"), **can_likely_causes(opened.get("error_type")), **opened, "cleanup_confirmed": True, **no_contact_field}
    result = {"ok": True, "tool": "can_session_start", "bus_id": bus_id, "adapter": "process", "command": command_for_log(command), "backend": opened.get("backend", "process"), "session": session, "summary": "CAN adapter bridge opened."}
    if bus_config.listen_only:
        result.update({"listen_only": True, "listen_only_enforcement": LISTEN_ONLY_ENFORCEMENT["process"]})
    return result


# Classic CAN's data field is eight bytes, full stop, on every controller that
# speaks it: not a configured ceiling but the format itself. The schema lets
# `max_frame_data_bytes` be set past this on a bus that never declared
# `fd: true` (`minimum`/`maximum` there bound the field alone, not its relation
# to `fd`), so this is checked here rather than trusted to that value.
CLASSIC_CAN_MAX_FRAME_DATA_BYTES = 8
# The sixteen lengths a CAN FD DLC nibble can encode: one for one up to eight
# bytes, then by fours, eights and sixteens. A length between two of these has
# no code at all, and no config value implies rounding one up to the next
# legal length. That is why this is a fixed tuple and not a range.
CAN_FD_FRAME_DATA_LENGTHS = (0, 1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, 48, 64)


def payload_frame(bus_config: CanBusConfig, payload: JsonObject) -> JsonObject:
    if set(payload) - {"frame_id", "extended", "rtr", "data_hex"}:
        return {"ok": False, "tool": "can_send", "error_type": "invalid_argument", "summary": "CAN frame contains unsupported fields."}
    parsed_id = parse_can_id(payload.get("frame_id"))
    if parsed_id is None:
        return {"ok": False, "tool": "can_send", "error_type": "invalid_argument", "summary": "frame_id must be an integer or hexadecimal string such as 0x123."}
    extended = payload.get("extended", False)
    rtr = payload.get("rtr", False)
    if not isinstance(extended, bool) or not isinstance(rtr, bool):
        return {"ok": False, "tool": "can_send", "error_type": "invalid_argument", "summary": "extended and rtr must be booleans."}
    max_id = 0x1FFFFFFF if extended else 0x7FF
    if parsed_id < 0 or parsed_id > max_id:
        return {"ok": False, "tool": "can_send", "error_type": "invalid_argument", "summary": "Extended CAN frame_id must be between 0 and 0x1fffffff." if extended else "Standard CAN frame_id must be between 0 and 0x7ff."}
    if rtr and bus_config.fd:
        return {
            "ok": False,
            "tool": "can_send",
            "error_type": CAN_FD_REMOTE_FRAME_ERROR,
            "field": "rtr",
            "summary": (
                "This bus is configured `fd: true`, and CAN FD has no remote frame: the FDF bit that marks a frame "
                "as FD occupies the position RTR held in classic CAN, so an FD controller has none to send."
            ),
            **remediation_fields(CAN_FD_REMOTE_FRAME_ERROR),
            **can_likely_causes(CAN_FD_REMOTE_FRAME_ERROR),
        }
    data_hex = payload.get("data_hex", "")
    if not isinstance(data_hex, str):
        return {"ok": False, "tool": "can_send", "error_type": "invalid_argument", "summary": "data_hex must be a string."}
    data = parse_hex_bytes(data_hex)
    if data is None:
        return {"ok": False, "tool": "can_send", "error_type": "invalid_argument", "summary": "data_hex must contain valid hexadecimal bytes."}
    if bus_config.fd:
        if len(data) not in CAN_FD_FRAME_DATA_LENGTHS:
            return {
                "ok": False,
                "tool": "can_send",
                "error_type": CAN_FD_FRAME_LENGTH_INVALID_ERROR,
                "summary": f"CAN FD data length must be one of {CAN_FD_FRAME_DATA_LENGTHS}; {len(data)} bytes matches no DLC code.",
                "bytes_requested": len(data),
                "allowed_lengths": list(CAN_FD_FRAME_DATA_LENGTHS),
                **remediation_fields(CAN_FD_FRAME_LENGTH_INVALID_ERROR),
                **can_likely_causes(CAN_FD_FRAME_LENGTH_INVALID_ERROR),
            }
    elif len(data) > CLASSIC_CAN_MAX_FRAME_DATA_BYTES:
        return {
            "ok": False,
            "tool": "can_send",
            "error_type": CAN_CLASSIC_FRAME_TOO_LARGE_ERROR,
            "summary": f"Classic CAN carries at most {CLASSIC_CAN_MAX_FRAME_DATA_BYTES} data bytes; this bus is not configured `fd: true`, so {len(data)} bytes cannot go in one frame.",
            "bytes_requested": len(data),
            "classic_max_frame_data_bytes": CLASSIC_CAN_MAX_FRAME_DATA_BYTES,
            **remediation_fields(CAN_CLASSIC_FRAME_TOO_LARGE_ERROR),
            **can_likely_causes(CAN_CLASSIC_FRAME_TOO_LARGE_ERROR),
        }
    if len(data) > bus_config.max_frame_data_bytes:
        return {"ok": False, "tool": "can_send", "error_type": "invalid_argument", "summary": "CAN frame data exceeds configured max_frame_data_bytes.", "bytes_requested": len(data), "max_frame_data_bytes": bus_config.max_frame_data_bytes}
    return {"ok": True, "frame": CanFrame(id=parsed_id, extended=extended, rtr=rtr, data=data)}


def parse_can_id(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value, 16 if value.lower().startswith("0x") else 10)
        except ValueError:
            return None
    return None


def parse_hex_bytes(value: str) -> bytes | None:
    cleaned = re.sub(r"\s+", "", value)
    if len(cleaned) % 2 != 0 or re.fullmatch(r"[0-9a-fA-F]*", cleaned) is None:
        return None
    return bytes.fromhex(cleaned)


def frame_result(frame: CanFrame) -> JsonObject:
    return {"id": frame.id, "id_hex": f"0x{frame.id:x}", "extended": frame.extended, "rtr": frame.rtr, "data_hex": frame.data.hex(), "dlc": len(frame.data)}


def bridge_frame(frame: CanFrame) -> JsonObject:
    return frame_result(frame)


def normalize_received_frames(raw_frames: object) -> list[JsonObject] | None:
    if not isinstance(raw_frames, list):
        return None
    frames: list[JsonObject] = []
    for raw in raw_frames:
        if not isinstance(raw, dict) or set(raw) - {"id", "id_hex", "frame_id", "extended", "rtr", "data_hex", "hex", "dlc", "frame_seq", "origin", "delivery_status"}:
            return None
        frame_id = parse_can_id(raw.get("id", raw.get("frame_id")))
        data_hex = raw.get("data_hex", raw.get("hex", ""))
        extended = raw.get("extended", False)
        rtr = raw.get("rtr", False)
        if frame_id is None or not isinstance(data_hex, str) or not isinstance(extended, bool) or not isinstance(rtr, bool):
            return None
        data = parse_hex_bytes(data_hex)
        max_id = 0x1FFFFFFF if extended else 0x7FF
        dlc = raw.get("dlc", len(data) if data is not None else -1)
        expected_id_hex = f"0x{frame_id:x}"
        if data is None or frame_id < 0 or frame_id > max_id or not isinstance(dlc, int) or isinstance(dlc, bool) or dlc != len(data) or ("id_hex" in raw and raw["id_hex"] != expected_id_hex):
            return None
        frame = {"id": frame_id, "id_hex": f"0x{frame_id:x}", "extended": extended, "rtr": rtr, "data_hex": data.hex(), "dlc": len(data)}
        frame_seq = raw.get("frame_seq")
        if frame_seq is not None:
            if not isinstance(frame_seq, int) or isinstance(frame_seq, bool) or frame_seq < 1:
                return None
            frame["frame_seq"] = frame_seq
        if raw.get("origin") in {"participant_tx", "adapter_rx"}:
            frame["origin"] = raw["origin"]
        if raw.get("delivery_status") in {"adapter_accepted", "adapter_received"}:
            frame["delivery_status"] = raw["delivery_status"]
        frames.append(frame)
    return frames


def invalid_can_bridge_response(method: str) -> JsonObject:
    return {"ok": False, "error_type": "can_adapter_invalid_response", "summary": f"CAN process adapter returned an invalid {method} response.", "side_effect_status": "unknown", "cleanup_required": True, **remediation_fields("can_adapter_invalid_response"), **can_likely_causes("can_adapter_invalid_response")}


def _optional_strings(result: JsonObject, *fields: str) -> bool:
    return all(field not in result or isinstance(result[field], str) for field in fields)


def is_windows_peak_channel(channel: str) -> bool:
    return channel.upper().startswith("PCAN_") or channel.lower().startswith("0x")
