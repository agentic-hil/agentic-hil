from __future__ import annotations

import codecs
import errno
import json
import math
import os
import re
import select
import sys
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from agentic_hil import bench, defmt
from agentic_hil.config import ADOPT_HARDWARE_COMMAND, ConfigError, display_path, safe_append_text, without_fsync
from agentic_hil.coordination import (
    CoordinationError,
    DetachedHardwareLease,
    HardwareCoordinator,
    HardwareLease,
)
from agentic_hil.devices import VOLATILE_SERIAL_DEVICE_WARNING, uart_device
from agentic_hil.knowledge import (
    COM_PORT_BUSY_ERROR,
    permission_denied_fields,
    permission_denied_summary,
    permission_key,
    remediation_fields,
)
from agentic_hil.provisional import (
    cleanup_provisional_handles,
    discharge_provisional_handle,
    register_provisional_handle,
)
from agentic_hil.readuntil import find_until, until_patterns, until_wait_s
from agentic_hil.report import (
    ContactMarker,
    append_jsonl,
    append_jsonl_audited,
    audit_unavailable,
    logs_directory,
    mark_audit_failure,
    mark_side_effect,
    no_contact_refusal,
    open_log_for_sync,
    overall_success,
    plan_step_cost,
    recommit_report_with_status,
    report_write_failed,
    safe_filename,
    timestamp_for_filename,
    utc_now_iso,
    with_job_fields,
    write_report,
)
from agentic_hil.types import (
    SERIAL_BY_ID_DIRECTORY,
    AgenticHILConfig,
    ComPortConfig,
    JsonObject,
    com_port_is_unbound,
    fold_device_path,
    fold_hardware_id,
    format_usb_id,
    is_stable_device_name,
    raised_errno,
)


def list_available_com_ports(tool: str = "com_ports_available") -> JsonObject:
    try:
        from serial.tools import list_ports
    except ImportError as error:
        # The import's own line, with its type, is what tells a missing package
        # from a blocked module or a pyserial failing inside its own imports.
        return {
            "ok": False,
            "tool": tool,
            "error_type": "serial_backend_not_available",
            "summary": "pyserial is not installed or could not be imported.",
            "backend_error": f"{type(error).__name__}: {error}",
            "likely_causes": ["install Agentic HIL with its runtime dependencies", "pyserial installation is broken"],
            **remediation_fields("serial_backend_not_available"),
        }
    try:
        # Read once for the whole enumeration rather than per port: it is a
        # directory listing whose answer is the same for every port in it.
        stable_names = serial_by_id_links()
        ports = [available_port_info(port, stable_names) for port in list_ports.comports()]
        # A supply's serial is a secret from the moment the host reports it, so it
        # is registered before this reading reaches any output that masks it.
        from agentic_hil.power_supply import register_inventory_serials

        register_inventory_serials(ports)
        return {"ok": True, "tool": tool, "ports": ports, "summary": f"{len(ports)} available COM port(s)."}
    except OSError as error:
        return {
            "ok": False,
            "tool": tool,
            "error_type": "com_port_discovery_failed",
            "summary": "Available COM ports could not be listed.",
            "backend_error": str(error),
            "likely_causes": ["serial backend reported an OS error", "USB serial driver state changed during discovery"],
            **remediation_fields("com_port_discovery_failed"),
        }


# ---------------------------------------------------------------------------
# Which of the ports this host lists is a debug probe.
#
# An ST-Link publishes its serial in the USB descriptor of the virtual COM
# port it exposes, and that string is exactly what OpenOCD selects the probe by
# (`adapter serial` from 0.12, the adapter driver's own command before). So
# the inventory above is also a probe enumeration, and it is the only one two
# callers have: bootstrap discovery on a host with no
# STM32CubeProgrammer, and the configured OpenOCD backend, which has no
# backend-independent command of its own to enumerate probes with. It lives
# here, beside the reading it interprets, so those two cannot grow different
# answers to one question about one host.

# Which enumeration produced a probe id, carried on every result that reports
# one. The vendor CLI reads the probe itself; this reads the USB descriptor the
# probe published to the host, and only the first of those has also spoken to a
# target. A caller that has to tell them apart reads this rather than inferring
# it from which fields are present.
DISCOVERED_BY_USB_INVENTORY = "usb_serial_inventory"

# STMicroelectronics' USB vendor id, and the product ids the ST-Link generations
# enumerate under. One vendor and a closed set of products, because a serial
# number is unique only within a vendor: matching on the vendor alone would read
# any ST USB device's serial as a probe serial, and matching on "it has a
# serial" would read a CH340's.
#
# The list is the ST-Link products whose composite device publishes a virtual
# COM port, which is what puts them in a serial inventory at all: V2-1 and V3 in
# their several personalities. An ST-Link this does not know is not enumerated
# here, and the refusal says the CLI is the way to reach it, which is honest:
# guessing from the vendor id would be the wrong-board failure this repository
# spends its identity rules avoiding.
STLINK_USB_VENDOR_ID = 0x0483
STLINK_USB_PRODUCT_IDS = frozenset({0x3744, 0x3748, 0x374B, 0x374D, 0x374E, 0x374F, 0x3752, 0x3753, 0x3754})

def usb_stlink_ports(available: JsonObject) -> list[JsonObject]:
    """The host serial ports that are an ST-Link, off one inventory reading.

    The whole of the fallback enumeration's evidence, kept as records rather
    than as bare serials so that a refusal can say *which port* carried each
    one. That is the sentence the reported failure was missing: an operator
    whose ST-Link and its VCP are both in the listing was told no bench was
    found, with nothing in the result to argue against it.

    Vendor *and* product, never vendor alone: a USB serial number is unique
    within a vendor and nowhere else, so `0483` plus "it published a serial"
    would read an ST sensor bridge's serial as a probe serial.

    A port that publishes no serial number is still listed here, and is
    deliberately *not* an enumerated probe below. The two answer different
    questions: this one is what the host is showing, and that has to include the
    ST-Link nobody can name, because "no bench was found" beside a listed
    ST-Link VCP is exactly the contradiction this evidence exists to prevent.
    """
    ports = available.get("ports") if available.get("ok") is True else None
    if not isinstance(ports, list):
        return []
    matched: list[JsonObject] = []
    for port in ports:
        if not isinstance(port, dict):
            continue
        vid, pid = port.get("vid"), port.get("pid")
        if isinstance(vid, bool) or isinstance(pid, bool) or vid != STLINK_USB_VENDOR_ID or pid not in STLINK_USB_PRODUCT_IDS:
            continue
        matched.append(dict(port))
    return matched


def usb_stlink_probe_ids(available: JsonObject) -> list[str]:
    """One serial per attached ST-Link, in the spelling the host published.

    A V2-1 or V3 enumerates several interfaces under one serial (the VCP and,
    on some hosts, a second port), so the same physical probe appears in the
    inventory more than once. Folded with ``fold_hardware_id``, which is the
    identity rule everything else here selects, locks and compares by, so two
    interfaces of one probe collapse to one probe and never to
    ``ambiguous_hardware``. The first spelling wins, so what is written into a
    configuration is what the host actually said.

    A port that published no serial number is not a probe this can name, and a
    probe with no id is one OpenOCD cannot be told to open, so it is left out
    rather than guessed at. It stays in ``usb_stlink_ports`` above, which is
    what lets the refusal say the ST-Link is there and unnameable rather than
    that no bench was found.
    """
    found: dict[str, str] = {}
    for port in usb_stlink_ports(available):
        serial = str(port.get("serial_number") or "")
        if serial:
            found.setdefault(fold_hardware_id(serial), serial)
    return list(found.values())


# ---------------------------------------------------------------------------
# Which board is behind this entry.
#
# `device` says how to reach a port, not which one it is. On both platforms
# that name is an enumeration order: plug a second ST-Link into a Linux host
# and the UART that was ttyACM0 can come up as ttyACM1, and the board that
# takes the vacated name is opened in its place with nothing in the result
# saying so. The entry is therefore asked what hardware it means, and the
# answer is compared against what is actually behind that name before the port
# is opened.

COM_PORT_IDENTITY_MISMATCH = "com_port_identity_mismatch"
# A declared identity that could not be confirmed before opening: the host has
# no serial backend, the port is not enumerated exactly once, the matched port
# reports no serial, or it reports no vendor and product ids while the entry
# names them. Distinct from a mismatch: the name may still lead to
# the right board, but nothing proved it does, and an entry that asked for the
# guarantee is not opened on a check that did not run.
COM_PORT_IDENTITY_UNVERIFIED = "com_port_identity_unverified"


# A configured port that names no device yet. Distinct from
# `com_port_not_configured`, which is a name the project does not declare at all:
# there the plan or the call is wrong, here the plan is right and the bench is
# not filled in. `agentic-hil init` writes such entries when a project profile
# names its ports and no bench was attached.
COM_PORT_NOT_BOUND = "com_port_not_bound"


def com_port_power_supply(config: AgenticHILConfig, port_id: str) -> str | None:
    """The configured power supply whose serial link this port is, if any."""
    return next((name for name, supply in sorted(config.power_supplies.items()) if supply.com_port == port_id), None)


def com_port_reserved_for_power_supply(tool: str, port_id: str, supply_id: str) -> JsonObject:
    """Refuse a COM session or capture on the port of a power supply.

    The port belongs to the supply, and two writers on one serial line would
    interleave their bytes. Decided from the configuration alone, before the
    port is touched."""
    return {
        "ok": False,
        "tool": tool,
        "port_id": port_id,
        "error_type": "com_port_reserved_for_power_supply",
        "power_supply": supply_id,
        "summary": (
            f"COM port '{port_id}' is the serial link of power supply '{supply_id}', so it is reserved for the "
            "supply's own tools. Nothing was opened."
        ),
        "retry_safe": False,
        "side_effect_committed": False,
        "side_effect_status": "not_started",
        "hardware_state": "unchanged",
        **remediation_fields("com_port_reserved_for_power_supply"),
    }


def com_port_unbound(tool: str, port_id: str) -> JsonObject:
    """Refuse a declared COM port that has no device to open.

    Nothing is reached, so this is a refusal rather than an incident, and it is
    retry-safe in the only sense that matters: bind the port and call again. The
    summary names the port and the key that is empty, because the whole failure
    this replaces was a message that named neither."""
    return {
        "ok": False,
        "tool": tool,
        "port_id": port_id,
        "error_type": COM_PORT_NOT_BOUND,
        "field": f"com_ports.{port_id}.device",
        "summary": (
            f"COM port '{port_id}' is declared in the authoritative config and names no device yet, so there is "
            "nothing to open. The entry carries this port's name, baudrate and permissions; what it does not "
            "carry is which of this host's serial devices it is."
        ),
        "next_step": (
            f"Plug the board in and run `{ADOPT_HARDWARE_COMMAND}`, which fills `com_ports.{port_id}.device` in from "
            "the attached hardware together with its serial number, or name the device yourself. `agentic-hil "
            "com-ports` lists what this host has."
        ),
        "target_contacted": False,
        "side_effect_committed": False,
        "side_effect_status": "not_started",
        "hardware_state": "unchanged",
        "retry_safe": True,
        **remediation_fields(COM_PORT_NOT_BOUND),
    }


def usb_id_phrase(vid: int | None, pid: int | None) -> str:
    """The vendor/product pair as a refusal says it out loud, or ``""``.

    Hexadecimal, because that is the spelling on the datasheet, in `lsusb` and
    in pyserial's own ``hwid``; the integers travel in the payload beside it."""
    if vid is not None and pid is not None:
        return f"type {format_usb_id(vid)}:{format_usb_id(pid)}"
    if vid is not None:
        return f"vendor {format_usb_id(vid)}"
    return f"product {format_usb_id(pid)}" if pid is not None else ""


def host_usb_id(value: object) -> int | None:
    """One USB id as the host inventory reports it, or nothing.

    pyserial hands out integers. Anything else is a host that did not answer the
    question, which is the same as not answering it, and an entry that named an
    id is then refused rather than opened, exactly as it is for a serial the host
    does not report."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


@dataclass(frozen=True)
class PortIdentity:
    """The hardware a configured COM port claims, and the fields that claim it.

    ``expected`` is the unit (a USB serial) and is None for an adapter that
    publishes none. ``vid``/``pid`` are the type, and either half may stand
    alone: they narrow a serial that matches (a USB serial is unique only within
    a vendor) and they are the whole claim when there is no serial to narrow."""

    expected: str | None
    field: str | None
    vid: int | None = None
    pid: int | None = None

    @property
    def claim(self) -> str:
        """What this entry says its port is, in one phrase a refusal can quote."""
        ids = usb_id_phrase(self.vid, self.pid)
        if self.expected is None:
            return f"a device of {ids}"
        return f"hardware '{self.expected}' of {ids}" if ids else f"hardware '{self.expected}'"

    @property
    def fields(self) -> JsonObject:
        """The claim as result keys: only what this entry actually names."""
        stated: JsonObject = {}
        if self.expected is not None:
            stated["expected_serial_number"] = self.expected
            stated["expected_from"] = self.field
        if self.vid is not None:
            stated["expected_vid"] = self.vid
        if self.pid is not None:
            stated["expected_pid"] = self.pid
        return stated


def expected_port_identity(config: AgenticHILConfig, port_id: str) -> PortIdentity | None:
    """The hardware this entry says its port belongs to, if it says any.

    Two sources for the serial, and no third. ``serial_number`` is the entry
    stating its own hardware. A ``resource_id`` shared with a configured debugger
    is the operator stating that this port and that probe are one unit (which
    they are on any Nucleo), so the probe's serial is the port's serial.

    ``vid``/``pid`` ride along with whichever of those answered, and stand on
    their own when neither did: an adapter that publishes no serial can still say
    what kind of adapter it is, and a check that refuses a CH340 answering to a
    name written for an ST-Link is worth more than no check at all.

    What is deliberately absent is a guess. A project with one debugger and one
    COM port is *probably* one board, and probably is exactly what must not
    decide which hardware a write reaches: a bench with a separate USB-serial
    adapter has the same shape and a different answer. An entry that names
    neither gets no expectation, no check, and the behaviour it has today,
    together with the warning that says why (``UartDevice.identity_warning``).

    Ambiguity is the same answer as silence: two debuggers sharing one
    ``resource_id`` under different probe serials say nothing about which of them
    this port is."""
    port = config.com_ports.get(port_id)
    if port is None:  # pragma: no cover - callers resolve the entry first
        return None
    if port.serial_number:
        return PortIdentity(port.serial_number, f"com_ports.{port_id}.serial_number", port.vid, port.pid)
    if port.resource_id:
        shared = fold_hardware_id(port.resource_id)
        named = sorted(
            (name, debugger.probe_id)
            for name, debugger in config.debuggers.items()
            if debugger.probe_id and debugger.resource_id and fold_hardware_id(debugger.resource_id) == shared
        )
        if len(named) == 1:
            debugger_id, probe_id = named[0]
            return PortIdentity(str(probe_id), f"debuggers.{debugger_id}.probe_id", port.vid, port.pid)
    if port.vid is None and port.pid is None:
        return None
    return PortIdentity(None, None, port.vid, port.pid)


def port_identity_fields(config: AgenticHILConfig, port_id: str) -> JsonObject:
    """How one configured entry is identified, without asking the hardware.

    A pure read of the configuration, so it answers on a host with nothing
    attached, which is where `doctor` and `com_ports_list` are usually run."""
    device = uart_device(config, port_id)
    fields: JsonObject = {"identity_source": device.identity_source}
    if device.port.serial_number:
        fields["serial_number"] = device.port.serial_number
    if device.port.vid is not None:
        fields["vid"] = device.port.vid
    if device.port.pid is not None:
        fields["pid"] = device.port.pid
    if device.port.resource_id:
        fields["resource_id"] = device.port.resource_id
    expectation = expected_port_identity(config, port_id)
    if expectation is not None:
        fields.update(expectation.fields)
    warning = device.identity_warning
    if warning:
        fields["identity_warning"] = warning
    return fields


def port_names_device(host_port: JsonObject, configured_device: str) -> bool:
    """Whether one enumerated host port is the device a configuration names.

    Either spelling counts, because both name it: a configuration written by
    adoption on Linux holds ``/dev/serial/by-id/...`` while the enumerator
    reports ``/dev/ttyACM0``, and the link between the two was already resolved
    when the inventory was taken. Case folds as a path, which is the host's rule
    and not ours. See ``types.fold_device_path``."""
    wanted = fold_device_path(configured_device)
    candidates = (str(host_port.get("device") or ""), str(host_port.get("stable_device") or ""))
    return any(name and fold_device_path(name) == wanted for name in candidates)


def _identity_unverified(tool: str, port_id: str, port: ComPortConfig, expectation: PortIdentity, identity: JsonObject) -> JsonObject:
    """Refuse a declared port whose identity could not be confirmed before opening.

    Distinct from a mismatch: a mismatch found the wrong board behind the name,
    this found no way to check which board is behind it. Both refuse before the
    port is opened and for the same reason: an entry that names hardware is
    opened only against a `confirmed` comparison, and a check that could not run
    is not one. ``identity['status']`` says which of the three ways the question
    had no answer, and ``identity['summary']`` says it in a sentence.

    Retry-safe and no-contact by construction: the port was never touched, so
    restoring the check (installing the serial backend, plugging the board in,
    a host that reports the adapter's serial) or setting `device` explicitly to
    the name the host lists for the board, then calling again, is the whole
    repair. Not adoption: the entry's `device` is set, or this would be
    `com_port_not_bound`, and adoption keeps a `device` that is set (#658)."""
    return {
        "ok": False,
        "tool": tool,
        "port_id": port_id,
        "error_type": COM_PORT_IDENTITY_UNVERIFIED,
        "summary": (
            f"'{port.device}' names {expectation.claim}, but that could not be confirmed before opening, so "
            f"the port was not opened: {identity['summary']}"
        ),
        "identity": identity,
        "configured_device": port.device,
        **expectation.fields,
        "next_step": (
            "This entry names a board on purpose, so it is opened only once the host confirms the name still leads to it. "
            "Restore the check (install the serial backend, plug the board in, or use a host that reports the adapter's "
            "serial), or set `device` explicitly to the name this host lists for the board (`agentic-hil com-ports` "
            "shows it) and call `project_config_reload_description`. Drop the entry's "
            "`serial_number`/`vid`/`pid`/`resource_id` only if it genuinely names no fixed board."
        ),
        # Nothing was reached, so the bench stays in service and this is not an
        # incident: restore the check and call again.
        "side_effect_committed": False,
        "side_effect_status": "not_started",
        "hardware_state": "unchanged",
        "retry_safe": True,
        **remediation_fields(COM_PORT_IDENTITY_UNVERIFIED),
    }


def port_identity_listing_timeout(config: AgenticHILConfig, port_id: str, tool: str) -> JsonObject:
    """Report a confirmation that arrived after the window on the first poll."""
    port = config.com_ports[port_id]
    expectation = expected_port_identity(config, port_id)
    assert expectation is not None
    identity = {
        "device": port.device,
        **expectation.fields,
        "status": "wait_window_elapsed",
        "summary": "The host confirmed the serial port identity after the wait window elapsed.",
    }
    result = _identity_unverified(tool, port_id, port, expectation, identity)
    result["next_step"] = "Retry with a `wait_present_s` window long enough to verify the identity and open the port."
    return result


def _identity_mismatch(
    tool: str,
    port_id: str,
    port: ComPortConfig,
    expectation: PortIdentity,
    identity: JsonObject,
    *,
    summary: str,
    likely_causes: list[str],
) -> JsonObject:
    """Refuse a declared port that is currently other hardware than it names.

    One refusal with two ways in, because from the caller's side they are one
    thing: the name no longer leads to what the entry says. The serial says this
    is another *unit*, the vendor and product ids say it is another *kind* of
    device, and the second is not the weaker of the two, since a USB serial
    number is unique only within a vendor and a matching one across vendors
    proves nothing at all. Both sides of the comparison are in
    the payload, whichever ran: ``expected_*`` from the configuration,
    ``found_*`` from the host."""
    identity["status"] = "mismatch"
    return {
        "ok": False,
        "tool": tool,
        "port_id": port_id,
        "error_type": COM_PORT_IDENTITY_MISMATCH,
        "summary": summary,
        "identity": identity,
        "configured_device": port.device,
        **expectation.fields,
        **{name: identity[name] for name in ("found_serial_number", "found_vid", "found_pid") if name in identity},
        "likely_causes": likely_causes,
        # Nothing was reached, so the bench stays in service and this is not an
        # incident: fix the named cause (plug the board in, or set `device` to
        # `expected_device` where the board moved) and call again.
        "side_effect_committed": False,
        "side_effect_status": "not_started",
        "hardware_state": "unchanged",
        "retry_safe": True,
        **remediation_fields(COM_PORT_IDENTITY_MISMATCH),
    }


def verify_port_identity(config: AgenticHILConfig, port_id: str, tool: str) -> JsonObject:
    """Refuse a configured port that is currently a different board.

    ``{"ok": True, "identity": ...}`` when the port may be opened, and the
    identity block says on what grounds. ``{"ok": False, ...}`` is the refusal,
    and it is returned before anything is opened: connecting to find out which
    board a name now leads to is itself the failure.

    An entry that declares hardware is opened on one ground only: the attached
    device was `confirmed` to be the board it names. The four ways that question
    has no answer (the serial backend is missing (`backend_unavailable`), the
    device is not enumerated exactly once (`port_not_enumerated`), the matched
    port reports no serial (`serial_unknown`), or it reports no USB ids while the
    entry names them (`usb_ids_unknown`)) are refusals too, not opens with
    a note. The entry asked that this name be proved to still
    reach its board before use, and "the check could not run" does not prove it;
    reporting the gap in a result the caller reads *after* it has already written
    to whatever the name now reaches is no protection at all. Every one is
    retry-safe and no-contact: restore the check, or set `device` explicitly,
    and call again.

    An entry that declares no hardware costs nothing here: the host is not
    enumerated at all, so a configuration written before any of this existed
    behaves exactly as it did, `not_declared` and openable."""
    port = config.com_ports[port_id]
    expectation = expected_port_identity(config, port_id)
    identity: JsonObject = {"device": port.device}
    if expectation is None:
        identity["status"] = "not_declared"
        identity["summary"] = "This entry names no hardware, so which board it reaches was not verified."
        if not is_stable_device_name(port.device):
            identity["warning"] = VOLATILE_SERIAL_DEVICE_WARNING
        return {"ok": True, "identity": identity}

    identity.update(expectation.fields)
    available = list_available_com_ports("com_ports_available")
    if not available.get("ok"):
        # The inventory is how this question is answered at all. This entry named
        # a board so that the name would be proved to still reach it before use;
        # pyserial missing means it cannot be, and opening anyway is the wrong-
        # board write the identity exists to prevent. Nothing was contacted, so
        # the refusal is retry-safe: install the backend and call again.
        identity["status"] = "backend_unavailable"
        identity["summary"] = "Host serial ports could not be enumerated, so this port's identity was not verified."
        # The inventory's own line where it has one, a failed import and an OS
        # error from the enumeration alike; its summary only where it has none.
        identity["backend_error"] = str(available.get("backend_error") or available.get("summary", ""))
        return _identity_unverified(tool, port_id, port, expectation, identity)

    ports = [entry for entry in available.get("ports", []) if isinstance(entry, dict)]
    matches = [entry for entry in ports if port_names_device(entry, port.device)]
    if len(matches) != 1:
        identity["status"] = "port_not_enumerated"
        identity["summary"] = (
            "The host's serial port inventory does not name this device exactly once, so its identity was not "
            "verified. A pseudo-terminal, a URL handler and a port that has gone away all look like this."
        )
        return _identity_unverified(tool, port_id, port, expectation, identity)

    found = str(matches[0].get("serial_number") or "")
    stable = matches[0].get("stable_device")
    if stable:
        identity["stable_device"] = stable
    found_vid = host_usb_id(matches[0].get("vid"))
    found_pid = host_usb_id(matches[0].get("pid"))
    if found:
        identity["found_serial_number"] = found
    # Reported when this entry names them, and only then. The host reports vid
    # and pid for every USB adapter, so recording them unconditionally would add
    # fields to the result of every configuration written before these keys
    # existed, and an entry that names no type has had no type compared.
    if expectation.vid is not None or expectation.pid is not None:
        if found_vid is not None:
            identity["found_vid"] = found_vid
        if found_pid is not None:
            identity["found_pid"] = found_pid

    if expectation.expected is not None:
        if not found:
            identity["status"] = "serial_unknown"
            identity["summary"] = "This host port reports no serial number, so it could not be compared with the hardware this entry names."
            return _identity_unverified(tool, port_id, port, expectation, identity)
        if fold_hardware_id(found) != fold_hardware_id(expectation.expected):
            elsewhere = next((entry for entry in ports if fold_hardware_id(str(entry.get("serial_number") or "")) == fold_hardware_id(expectation.expected)), None)
            result = _identity_mismatch(
                tool,
                port_id,
                port,
                expectation,
                identity,
                summary=(
                    f"'{port.device}' currently belongs to hardware '{found}', but this entry names '{expectation.expected}'. "
                    "The port was not opened: a device name is an enumeration order, so this is another board under the "
                    "name this entry used to have."
                ),
                likely_causes=[
                    "another serial adapter was attached, so the kernel handed this name to a different device",
                    "the boards were replugged in a different order, or the host was rebooted with both attached",
                    "this entry was written for a board that is no longer the one behind this name",
                    (
                        "this entry shares a resource_id with a probe whose virtual COM port it is not, so it is being "
                        "compared against that probe's serial; give the port its own serial_number if the two really are "
                        "separate devices"
                    ),
                ],
            )
            if isinstance(elsewhere, dict):
                # The board this entry means is still attached, under another
                # name. Say where, because that is the whole repair.
                moved = str(elsewhere.get("stable_device") or elsewhere.get("device") or "")
                result["expected_device"] = moved
                result["summary"] += f" The hardware it names is attached as '{moved}'."
                # The key and its value, because adoption keeps a `device` that
                # is set and would leave this refusal standing (#658).
                result["next_step"] = (
                    f"Set `com_ports.{port_id}.device` to '{moved}' with `project_config_set`, or have the operator edit "
                    "the configuration, then call `project_config_reload_description` and `com_session_start` again."
                )
            return result

    # The type check. It runs after the serial and never instead of it: a serial
    # that matches proves the unit only once the vendor agrees, because a USB
    # serial number is unique within a vendor and nowhere else. For an adapter
    # that publishes no serial this is the whole check, and it is honest about
    # being one: it separates a CH340 from an ST-Link, not one CH340 from
    # another.
    declared = [(claimed, seen) for claimed, seen in ((expectation.vid, found_vid), (expectation.pid, found_pid)) if claimed is not None]
    if any(seen is None for _, seen in declared):
        identity["status"] = "usb_ids_unknown"
        identity["summary"] = (
            "This host port reports no USB vendor and product id, so the device type this entry names could not be "
            "compared with what is behind the name."
        )
        return _identity_unverified(tool, port_id, port, expectation, identity)
    if any(claimed != seen for claimed, seen in declared):
        return _identity_mismatch(
            tool,
            port_id,
            port,
            expectation,
            identity,
            summary=(
                f"'{port.device}' is currently a device of {usb_id_phrase(found_vid, found_pid)}, but this entry names "
                f"{usb_id_phrase(expectation.vid, expectation.pid)}. The port was not opened: this is a different kind of "
                "device under the name this entry used to have"
                + (
                    ", and its serial number matching proves nothing, because a USB serial is unique only within a vendor."
                    if expectation.expected is not None
                    else "."
                )
            ),
            likely_causes=[
                "a different USB-serial adapter was attached and the kernel handed this name to it",
                "this entry was written for an adapter that is no longer the one behind this name",
                (
                    "the serial numbers agree by coincidence: a USB serial number is scoped to its vendor, and cheap "
                    "adapters ship duplicates of it, which is the case `vid`/`pid` exist to separate"
                ),
            ],
        )

    identity["status"] = "confirmed"
    identity["summary"] = (
        "The port behind this entry is the hardware it names."
        if expectation.expected is not None
        else (
            "The port behind this entry is a device of the type it names. This entry names no serial number, so that "
            "is a type check: it separates this kind of adapter from another kind, not one of them from an identical one."
        )
    )
    return {"ok": True, "identity": identity}


# The OS numbers that mean "another program is holding this port", and nothing
# else. `EWOULDBLOCK`/`EAGAIN` is what a non-blocking exclusive lock answers when
# the lock is already taken: one number on Linux, not necessarily one number
# everywhere, so both are named. `EBUSY` is what a driver answers when the kernel
# is holding the line exclusively on somebody else's behalf.
#
# `EACCES` is deliberately absent. On a serial device it is far more often a
# missing group membership than a second holder, and answering "busy" to a
# permissions problem sends the reader hunting for a process that does not exist.
PORT_BUSY_ERRNOS = (errno.EWOULDBLOCK, errno.EAGAIN, errno.EBUSY)


def _serial_device_not_ready(error: BaseException) -> bool:
    return (
        any(raised_errno(error, number) for number in (errno.ENODEV, errno.ENOENT, errno.EIO))
        and not any(raised_errno(error, number) for number in (errno.EACCES, errno.EPERM))
    )


def serial_port_busy(
    error: BaseException, port_id: str, port_config: ComPortConfig, *, lock_root: Path | None = None,
) -> JsonObject | None:
    """The refusal for a port another program already holds, or ``None``.

    Open time only and by OS number only, and both halves of that are the
    contract: the same shape the SocketCAN missing-interface refusal is cut to,
    for the same reason. A refused open leaves no handle behind: the port keeps
    doing whatever its holder is doing with it, this session put nothing on the
    line, and the failure is about which process owns a device name rather than
    about a board whose state is in doubt.

    Reachable at all only because the handle is opened exclusively. Without that
    the second open succeeds on POSIX, two processes interleave bytes on one
    line, and the failure surfaces much later as a response that does not match
    the stimulus: an unknown board state, which is a quarantine. The whole point
    of asking for exclusivity is to move that failure to here, where it is a
    refusal nobody has to walk to the bench for.

    ``None`` on Windows even for a busy port, and that is a limit rather than an
    oversight: the Win32 open refusal arrives as a message-only exception with no
    number anywhere in its chain, and classifying on the message would answer
    differently under a translated system. That case keeps
    `com_port_open_failed`, whose likely causes already name a second program
    holding the port, and loses only the specific name for it.
    """
    if not any(raised_errno(error, number) for number in PORT_BUSY_ERRNOS):
        return None
    summary = (
        f"COM port {port_config.device} is held by another program, so the session was refused at the open. "
        "No handle was created and nothing was written to the line."
    )
    if lock_root is not None:
        directory = "the machine's device-lock directory" if lock_root == bench.MACHINE_DEVICE_LOCK_ROOT else "this account's own device-lock directory"
        summary += (
            f" This server holds the port's device lock in {directory}. "
            "The holder is outside that lock domain: it uses a different directory under another account, "
            "an older installation's home directory, or a tool that takes no device lock."
        )
    return {
        "ok": False,
        "tool": "com_session_start",
        "port_id": port_id,
        "error_type": COM_PORT_BUSY_ERROR,
        # `configured_device`, and deliberately no `field`. A `field` names the
        # configuration key that is wrong, and here nothing in the configuration
        # is: the entry reaches exactly the port it means, and somebody else has
        # it. Naming a key invites the one repair the remediation warns against:
        # pointing the entry at whichever device is free, which is another board.
        "configured_device": port_config.device,
        "summary": summary,
        "backend_error": str(error),
        "target_contacted": False,
        "side_effect_committed": False,
        "side_effect_status": "not_started",
        "retry_safe": True,
        **remediation_fields(COM_PORT_BUSY_ERROR),
    }


# How long the log writer waits for new input before it looks again whether
# the drain has ended. The drain wakes it for every read and once more as it
# ends, so this bounds how late an ended drain is noticed, never how late
# input is logged.
RECEIVED_LOG_WAIT_S = 0.05
# How much log text of one session may be written and not yet synced, in bytes.
# At this bound a write waits before it sends and the reader waits before it
# logs, and the drain leaves the port unread once that much input waits for the
# log. So neither the memory for it nor what a power loss can take grows with a
# disk that falls behind. A design bound, not a measurement.
UNSYNCED_LOG_LIMIT_BYTES = 4 * 1024 * 1024


# How many records one read of a decoding session hands out. A board in a log
# burst can fill the whole buffer with frames, and decoding every one of them
# in one call would make the cost of a read the size of the buffer rather than
# of the answer; the rest stays buffered, undecoded, for the next read. A design
# bound, not a measurement.
DEFMT_MAX_FRAMES_PER_READ = 256
# `session_start`'s `defmt` when the call does not name it: the session keeps
# whatever mode it is in. `None` turns decoding off.
KEEP_DEFMT_MODE = object()


@dataclass
class DefmtStream:
    """How one COM session decodes: the table, and what the stream has lost.

    `identity` is the resolved path and digest of the ELF the table was read
    from, compared with the confirmed programming whenever that changes, so
    `proven` follows the board rather than the moment the session started. The
    stream itself lives in the session's byte buffer: whatever a read does not
    hand out, a partial frame or the frames past the bound, stays there."""

    binding: defmt.DefmtBinding
    identity: tuple[str, str] | None
    # The raw encoding has no frame boundary to resume at once a frame fails
    # to decode or bytes are dropped, so this stays set until a clearing start.
    desynchronized: bool = False
    # `overflow_bytes` as this stream last saw it; more than that means the
    # buffer cap dropped bytes out of the middle of the stream.
    overflow_seen: int = 0

    @property
    def proven(self) -> bool:
        return self.binding.source.get("proven") is True

    def prove(self, proven: bool) -> None:
        self.binding = defmt.DefmtBinding(self.binding.table, {**self.binding.source, "proven": proven})

    def describe(self) -> JsonObject:
        return {**self.binding.describe(), "desynchronized": self.desynchronized}


# How many fresh copies of its head a read decodes before it decodes under the
# lock instead: a commit only lands on the buffer its copy was taken from.
DEFMT_COMMIT_ATTEMPTS = 3
DEFMT_DESYNCHRONIZED_DETAIL = (
    "the raw stream lost a frame boundary to an undecodable frame, a frame cut off, or bytes the buffer dropped, "
    "so these bytes cannot be decoded; a com_session_start with clear_buffer: true starts the stream again"
)
# What a decode of one head answers: the records, the bytes they took, the
# `until` entry the last one matched, and whether the stream is desynchronized.
DefmtTake = tuple[list[JsonObject], int, int | None, bool]


def _defmt_snapshot(session: ComPortSession, max_bytes: int) -> tuple[DefmtStream, bytes, int, int, bool, bool] | None:
    """What a decode of the head of a decoding session needs, copied. Under `session.lock`.

    None once decoding is off. A head may be forced out as an incomplete frame
    only when it is the whole buffer and the buffer is at its cap: a head that
    is short because the caller asked for few bytes would cut a frame that is
    still arriving whole. Desynchronization belongs to the raw encoding alone;
    an rzCOBS stream finds its next frame at the next separator."""
    stream = session.defmt
    if stream is None:
        return None
    head = bytes(session.buffer[:max_bytes])
    full = len(session.buffer) >= session.port_config.max_buffer_bytes and len(head) == len(session.buffer)
    raw = stream.binding.table.encoding == "raw"
    desynchronized = raw and (stream.desynchronized or session.overflow_bytes > stream.overflow_seen)
    return stream, head, session.overflow_bytes, session.buffer_epoch, full, desynchronized


def _decode_head(table: defmt.DefmtTable, head: bytes, entries: list[str], desynchronized: bool, full: bool) -> DefmtTake:
    """The records a read takes from a copy of the head. Touches no session state.

    At most `DEFMT_MAX_FRAMES_PER_READ` are decoded, whatever the encoding, and
    nothing past an `until` match is taken. On the raw encoding, every byte of
    a desynchronized stream is handed out as one `desynchronized` error record,
    never guessed at, and so are the bytes consumed as an incomplete frame,
    because the next frame's start is then unknown too."""
    if not head:
        return [], 0, None, desynchronized
    if desynchronized:
        return [defmt.error_record("desynchronized", DEFMT_DESYNCHRONIZED_DETAIL, head)], len(head), None, True
    batch = defmt.decode_stream(table, head, limit=DEFMT_MAX_FRAMES_PER_READ)
    if not batch.records and full:
        # A full buffer that holds no whole frame would hold every later read
        # up behind it, and the buffer cap is about to drop its front anyway;
        # it is reported and consumed.
        batch = defmt.decode_stream(table, head, final=True, limit=DEFMT_MAX_FRAMES_PER_READ)
    raw = table.encoding == "raw"
    desynchronized = raw and (batch.desynchronized or any(record.get("error") == "incomplete_frame" for record in batch.records))
    count = len(batch.records)
    matched: int | None = None
    for index, record in enumerate(batch.records):
        matched = _matching_entry(record, entries)
        if matched is not None:
            count = index + 1
            break
    return batch.records[:count], batch.ends[count - 1] if count else 0, matched, desynchronized


def _commit_frames(session: ComPortSession, stream: DefmtStream, overflow: int, taken: DefmtTake) -> DefmtTake:
    """Take what a decode consumed out of the buffer and record the stream's state. Under `session.lock`."""
    _, consumed, _, desynchronized = taken
    stream.desynchronized = desynchronized
    stream.overflow_seen = overflow
    del session.buffer[:consumed]
    if consumed > 0:
        session.buffer_epoch += 1
    return taken


def _matching_entry(record: JsonObject, entries: list[str]) -> int | None:
    """The index of the first `until` entry a decoded frame's text holds, matched literally."""
    text = record.get("text")
    if not isinstance(text, str):
        return None
    return next((index for index, entry in enumerate(entries) if entry in text), None)


class ComPortSession:
    def __init__(self, port_id: str, port_config: ComPortConfig, serial_handle: object, log_path: str, lease: HardwareLease | None = None, *, start_reader: bool = True, contact: ContactMarker | None = None):
        self.port_id = port_id
        self.port_config = port_config
        self.serial_handle = serial_handle
        # A supplied marker is authoritative and is never written over here: the
        # open that produced it is the evidence, and a constructor is not. Only
        # the marker-less case is filled in, which is the direct construction in
        # tests: those describe an open port, so that is what their marker says.
        self.contact = contact if contact is not None else ContactMarker()
        if contact is None:
            self.contact.record("serial_open")
        self.log_path = log_path
        # Capture on the worker thread; passive feedback is written by a reader
        # thread which does not inherit context variables.
        self.job_fields = with_job_fields({})
        self.started_at = utc_now_iso()
        self.active = True
        self.buffer = bytearray()
        self.overflow_bytes = 0
        # Set while the session decodes defmt; changed only under `lock`.
        self.defmt: DefmtStream | None = None
        # Counts buffer clears, overflow trims and committed prefix consumption,
        # so a decode of a copy commits only to the buffer it was copied from.
        self.buffer_epoch = 0
        # Only deliberate clears invalidate frames already decoded from this session.
        self.buffer_clear_generation = 0
        self.reader_error: JsonObject | None = None
        self.lock = threading.Lock()
        self.io_lock = threading.Lock()
        # The one writer for this session's log. Re-entrant, because the write
        # path holds it across the line as well as across its own append: see
        # `append_audit` for what that buys and `ComPortService.write_bytes`
        # for why the append alone was not enough.
        self.audit_lock = threading.RLock()
        # Input the drain has received and the log has not yet recorded, in
        # arrival order. Filled under `lock` in the same step that buffers it,
        # emptied by `log_received` under `audit_lock`.
        self.received: list[bytes] = []
        self.received_bytes = 0
        self.received_ready = threading.Event()
        self.read_failure: JsonObject | None = None
        self.reader: threading.Thread | None = None
        self.audit_broken = False
        # What is written to the log and not yet known to be on the disk
        # (#1230). Changed only under `audit_lock`; `log_synced` is a condition
        # on that lock, so waiting on it lets everybody else at the log.
        self.log_synced = threading.Condition(self.audit_lock)
        self.sync_running = False
        self.unsynced_bytes = 0
        # Size and time of each write whose entry is among them.
        self.unsynced_writes: list[tuple[int, str]] = []
        # Set while the ledger, or on Windows its digest, is among them.
        self.unsynced_ledger: AgenticHILConfig | None = None
        # The first sync that failed, and the writes it left unconfirmed.
        self.sync_error: Exception | None = None
        self.unconfirmed_writes: JsonObject | None = None
        # Time spent waiting at `UNSYNCED_LOG_LIMIT_BYTES`, added up over the
        # writes and the reader.
        self.log_wait_s = 0.0
        # Set once the handle is closed and the reader joined, so a stop that is
        # retried for the lease alone does not close and log the port again.
        self.handle_closed = False
        self.lease = lease or DetachedHardwareLease()
        if start_reader:
            self.start_reader()

    def append_audit(self, event: JsonObject, config: AgenticHILConfig | None = None) -> Exception | None:
        """Append one entry to this session's log, in the order it happened.

        Every appender goes through here: the reader thread recording what
        arrived, and the write path recording what was sent. They used to
        append on their own, so the file's line order was the order two threads
        reached it rather than the order of the events, and a `tx` entry could
        land behind the `rx` entry of the answer it caused. `safe_append_text`
        already keeps each line whole; what was missing is which line goes
        first, which is what a reader of the log actually follows.

        The timestamp is taken inside this same section, so the line order and
        the timestamps are one order rather than two, and a log read top to
        bottom says what a log sorted by its own `time` field says.

        The entry is in its files when this returns, so it outlives this
        process, but it is not yet on the disk: the fsync runs beside the
        session and nobody waits for it (#1230). Returns what `append_jsonl`
        returns and raises what it raises, for the write itself. A sync that
        fails later is answered by `_sync_log`.

        ``config`` marks an agent-initiated hardware effect, whose line is
        mirrored into the trusted canonical ledger as well as the workspace
        log. The reader's own feedback lines pass none and stay in the
        workspace log, as they always have.
        """
        with self.audit_lock:
            event = {**event, **self.job_fields}
            event.setdefault("time", utc_now_iso())
            if config is not None:
                # Before the append: the ledger is written first, so it can
                # hold an entry that the workspace log then refused.
                self.unsynced_ledger = config
            with without_fsync():
                if config is None:
                    audit_error = append_jsonl(self.log_path, event)
                else:
                    audit_error = append_jsonl_audited(config, self.log_path, event)
            if audit_error is not None or self.sync_error is not None:
                return audit_error
            self.unsynced_bytes += len(json.dumps(event)) + 1
            if event.get("direction") == "tx":
                self.unsynced_writes.append((event["bytes"], event["time"]))
            if self.sync_running:
                return None
            self.sync_running = True
            # Not a daemon, although the reader that may start it is one: a
            # process that ends without closing the session still waits for it.
            sync = threading.Thread(target=self._sync_log, name="com-log-sync", daemon=False)
            try:
                sync.start()
            except RuntimeError:
                # No thread to be had, as during interpreter shutdown.
                return self._sync_log()
            return None

    def _sync_log(self) -> Exception | None:
        """Sync until everything written is on the disk, or until a sync fails.

        A failed fsync is not repeated. The kernel may have dropped the pages it
        could not write, and the next fsync would then succeed without them. The
        session is audit-broken instead: it sends nothing more, and
        `unconfirmed_writes` names the writes that were already answered."""
        while True:
            error = self._sync_written()
            with self.audit_lock:
                if error is None and self.unsynced_bytes:
                    continue
                self.sync_running = False
                self.log_synced.notify_all()
                if error is not None:
                    if self.unconfirmed_writes is not None:
                        self.lease.quarantine("com_write_audit_broken", error, audit_broken=True)
                    else:
                        self.lease.quarantine("com_reader_audit_broken", error, audit_broken=True)
                return error

    def _sync_written(self, *, closing: bool = False) -> Exception | None:
        """Sync what is written by now. The files are opened under `audit_lock` and synced outside it."""
        descriptors: list[int] = []
        try:
            with self.audit_lock:
                covered_bytes, covered_writes = self.unsynced_bytes, len(self.unsynced_writes)
                descriptors = open_log_for_sync(self.log_path, self.unsynced_ledger, closing=closing)
                if closing or os.name != "nt":
                    self.unsynced_ledger = None
            for descriptor in descriptors:
                os.fsync(descriptor)
        except Exception as error:
            with self.audit_lock:
                # In one step: a write that takes the lock next must already be
                # refused, because nothing would count it as unconfirmed.
                self.sync_error = error
                self.audit_broken = True
                if self.unsynced_writes:
                    sizes = [size for size, _ in self.unsynced_writes]
                    self.unconfirmed_writes = {"count": len(sizes), "bytes": sum(sizes), "first_time": self.unsynced_writes[0][1]}
            return error
        finally:
            for descriptor in descriptors:
                os.close(descriptor)
        with self.audit_lock:
            self.unsynced_bytes -= covered_bytes
            del self.unsynced_writes[:covered_writes]
            self.log_synced.notify_all()
        return None

    def finish_log(self) -> Exception | None:
        """Wait until everything written is on the disk, however long that takes, and return what prevented it."""
        with self.audit_lock:
            while self.sync_running:
                self.log_synced.wait(RECEIVED_LOG_WAIT_S)
            if self.sync_error is None and (self.unsynced_bytes or self.unsynced_ledger is not None):
                self._sync_written(closing=True)
            return self.sync_error

    def wait_for_log(self) -> float:
        """At the bound on unsynced log text, wait for the disk. Returns the seconds waited.

        A session that is closing does not wait, because its stop has to log
        the last input and then syncs everything, and neither does one whose
        sync failed, because nothing would end the wait."""
        waited_s = 0.0
        with self.audit_lock:
            while self.active and self.sync_error is None and self.unsynced_bytes >= UNSYNCED_LOG_LIMIT_BYTES:
                began = time.monotonic()
                self.log_synced.wait(RECEIVED_LOG_WAIT_S)
                slice_s = time.monotonic() - began
                waited_s += slice_s
                self.log_wait_s += slice_s
        return waited_s

    def unconfirmed_fields(self) -> JsonObject:
        """What an answer says about writes that were answered and may be missing from the log: nothing if there are none."""
        return {} if self.unconfirmed_writes is None else {"unconfirmed_writes": self.unconfirmed_writes}

    def start_reader(self) -> None:
        if self.reader is not None:
            return
        reader = threading.Thread(target=self._reader_loop, daemon=True)
        self.reader = reader
        try:
            reader.start()
        except BaseException:
            if not reader.is_alive():
                self.reader = None
            raise

    def _reader_loop(self) -> None:
        """Log what the drain receives, for as long as it runs (#578).

        Reading the port and writing its log used to be one loop, so the port
        went unread for as long as each log line took. On a loaded host that
        stall is long enough for a board that transmits without pause to fill
        the port's receive buffer, and what the line delivered then was lost
        before it reached the session, where `overflow_bytes` could not count
        it. The drain now runs on a thread of its own, which the log holds up
        only at `UNSYNCED_LOG_LIMIT_BYTES`, and this thread writes what it
        received, as one entry per batch: a batch that grows while an entry is
        written costs one more entry, not one more per read.

        This thread stays the session's one reader handle. It joins the drain
        and records the last of its input before it returns, so a caller that
        joined `reader` knows everything received is on the log, which is what
        `_stop_session` relies on to write its stop entry last.
        """
        drain = threading.Thread(target=self._drain_loop, daemon=True)
        try:
            drain.start()
            logging = True
            while logging and drain.is_alive():
                self.received_ready.wait(RECEIVED_LOG_WAIT_S)
                self.received_ready.clear()
                logging = self.log_received()
            drain.join()
            if logging and self.log_received() and self.read_failure is not None:
                self.append_audit({"event": "error", **self.read_failure})
        except Exception as error:
            self.active = False
            if drain.is_alive():
                drain.join()
            self.reader_error = {"error_type": "serial_read_failed", "summary": "COM port reader failed.", "backend_error": str(error), "likely_causes": likely_causes("serial_read_failed")}
            self.append_audit({"event": "error", **self.reader_error})

    def _drain_loop(self) -> None:
        """Read the port into the session buffer until the session ends.

        Never touches the log, so the port itself paces it, except at the bound:
        once `UNSYNCED_LOG_LIMIT_BYTES` of input wait for the log, the port is
        left unread until the log has taken them. Each read is buffered and
        queued for `log_received` in one step under `lock`, which is also where
        `overflow_bytes` counts what the buffer cap drops: input can leave the
        buffer through a read or through that cap, and either way it is on the
        log.
        """
        try:
            while self.active:
                if self.received_bytes >= UNSYNCED_LOG_LIMIT_BYTES:
                    time.sleep(0.01)
                    continue
                with self.io_lock:
                    if not self.active:
                        break
                    waiting = int(getattr(self.serial_handle, "in_waiting", 0) or 0)
                    if not self.active:
                        break
                    read_size = min(max(waiting, 1), self.port_config.max_buffer_bytes, 4096)
                    data = self.serial_handle.read(read_size)
                    if data:
                        chunk = bytes(data)
                        with self.lock:
                            self.buffer.extend(chunk)
                            overflow = len(self.buffer) - self.port_config.max_buffer_bytes
                            if overflow > 0:
                                del self.buffer[:overflow]
                                self.overflow_bytes += overflow
                                self.buffer_epoch += 1
                            self.received.append(chunk)
                            self.received_bytes += len(chunk)
                        self.received_ready.set()
                if not data:
                    time.sleep(0.01)
        except Exception as error:  # serial backends raise implementation-specific exception classes
            if self.active:
                self.read_failure = {
                    "error_type": "serial_read_failed",
                    "summary": "COM port reader failed.",
                    "backend_error": str(error),
                    "likely_causes": likely_causes("serial_read_failed"),
                }
                self.reader_error = self.read_failure
        finally:
            self.received_ready.set()

    def log_received(self) -> bool:
        """Record the input received since the last entry, as one `rx` entry.

        Taken under `audit_lock` from before the queue is emptied until after
        the entry is written, so input already received is on the log ahead of
        any write that takes the lock after it: the write path calls this
        before it sends. Input that meets the bound on unsynced log text stays
        queued until the disk has caught up. Returns False once the entry could
        not be written; the session's audit is broken then, and the session
        stops.
        """
        with self.audit_lock:
            if self.received:
                self.wait_for_log()
            with self.lock:
                chunks, self.received = self.received, []
                self.received_bytes = 0
            if not chunks:
                return True
            data = b"".join(chunks)
            audit_error = self.append_audit({"direction": "rx", "bytes": len(data), "hex": data.hex(), "text": decode_bytes(data, self.port_config.encoding)})
        if audit_error is None:
            return True
        self.reader_error = {"error_type": "audit_write_failed", "summary": "COM port feedback could not be audited.", "backend_error": str(audit_error)}
        self.audit_broken = True
        self.lease.quarantine("com_reader_audit_broken", audit_error, audit_broken=True)
        self.active = False
        return False


# A short write is retried against exactly its own remainder, and only a few
# times. The common cause is a full OS send buffer draining the moment it is
# asked again, which one or two more calls already answers; a handle that
# keeps confirming zero further bytes on every attempt stops this before the
# budget does, and the budget itself exists so a link that is genuinely this
# slow fails the call instead of blocking it for an unbounded number of
# round trips at the configured write_timeout_s each.
SHORT_WRITE_RETRY_LIMIT = 3


def _write_with_bounded_retry(serial_handle: object, data: bytes) -> int:
    """Write ``data``, retrying a short return against its own remainder.

    Returns the number of bytes pyserial's own return value confirms were
    queued: never assumed, and never ``len(data)`` by default the way a
    return value nobody read used to mean. A handle that answers ``None``
    is trusted for the call it made, because some fakes and older backends
    report nothing on a completed write; that trust is per call, not
    inherited by the next one, so a real short return is still caught.

    Stops the moment a call makes no progress at all, so a port that is
    genuinely stuck is answered in one extra round trip rather than by
    exhausting the retry budget doing nothing every time.
    """
    sent = 0
    attempt = 0
    while True:
        remaining = data[sent:]
        written = serial_handle.write(remaining)
        chunk = len(remaining) if written is None else max(0, min(int(written), len(remaining)))
        sent += chunk
        attempt += 1
        if sent >= len(data) or chunk == 0 or attempt > SHORT_WRITE_RETRY_LIMIT:
            return sent


# On Linux a write with a write_timeout_s is paced by the line itself. pyserial's
# POSIX write hands the whole payload to the tty, then waits for room with a
# select bounded by write_timeout and raises "Write timeout" when that runs out,
# even after the tty took every byte, so the count is lost. Over a pseudo-terminal
# whose far end had stopped reading, a 4096-byte write raised after one second
# and all 4096 bytes reached the far end once it read again; on an FT232R at
# 9600 baud, where 4096 bytes are more than four seconds of line, the same write
# raised after one second. So the line is handed no more than it carries within
# write_timeout_s at its own rate and framing, and the bytes beyond that are not
# sent at all, which is what makes the count exact and the call last about
# write_timeout_s. Windows and macOS keep pyserial's own write.
class _PosixLine:
    """The descriptor under a pyserial POSIX port, written without pyserial's write timeout."""

    def __init__(self, fd: int) -> None:
        self.fd = fd

    def write_some(self, data: bytes) -> int:
        """Hand ``data`` to the tty: the count it took now, 0 while its queue is full."""
        try:
            return os.write(self.fd, data)
        except BlockingIOError:
            return 0

    def wait_writable(self, timeout_s: float) -> bool:
        """Whether the tty's queue made room within ``timeout_s``."""
        _readable, ready, _failed = select.select([], [self.fd], [], max(0.0, timeout_s))
        return bool(ready)


def _posix_line(serial_handle: object) -> _PosixLine | None:
    """The line a write to ``serial_handle`` is paced on, or None where pyserial's own write stays."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        from serial import serialposix
    except ImportError:
        return None
    if not isinstance(serial_handle, serialposix.Serial):
        return None
    fd = getattr(serial_handle, "fd", None)
    return _PosixLine(fd) if isinstance(fd, int) and fd >= 0 else None


def _line_allowance(serial_handle: object, size: int, timeout_s: float) -> int:
    """How many of ``size`` bytes the line carries within ``timeout_s``.

    A character is a start bit, its data bits, a parity bit unless parity is
    none, and its stop bits. The product never sets the framing, so a handle
    that names none runs at pyserial's 8N1.
    """
    bytesize = getattr(serial_handle, "bytesize", 8)
    parity = getattr(serial_handle, "parity", "N")
    stopbits = getattr(serial_handle, "stopbits", 1)
    frame_bits = 1 + bytesize + (0 if parity == "N" else 1) + stopbits
    return max(0, min(size, int(timeout_s * serial_handle.baudrate / frame_bits)))


def _paced_write(line: _PosixLine, data: bytes, timeout_s: float, allowance: int, clock: Callable[[], float] = time.monotonic) -> int:
    """Hand the line the first ``allowance`` bytes of ``data`` within ``timeout_s``, and return how many it took.

    Each offer is exactly the part of the allowance not yet taken, and a full
    queue is waited on for no longer than what is left of ``timeout_s``.
    """
    deadline = clock() + timeout_s
    sent = 0
    while sent < allowance:
        sent += max(0, min(int(line.write_some(data[sent:allowance])), allowance - sent))
        if sent >= allowance:
            break
        remaining = deadline - clock()
        if remaining <= 0 or not line.wait_writable(remaining):
            break
    return sent


class ComPortService:
    def __init__(self, config: AgenticHILConfig, coordinator: HardwareCoordinator | None = None):
        self.config = config
        self.coordinator = coordinator or HardwareCoordinator(config, "com-service")
        self._owns_coordinator = coordinator is None
        self.sessions: dict[str, ComPortSession] = {}

    def reconfigure(self, config: AgenticHILConfig) -> None:
        # Unreachable with a session open, and kept for the day it is not. The
        # description reload is the only caller, and it refuses with
        # config_reload_in_open_run as soon as this server holds one lease; a COM
        # session holds one from before its port is opened until after its
        # release is confirmed, so the stop below cannot be written while there
        # is a session to write it for.
        #
        # The comparison is not a permission check. A reload revokes nothing:
        # every entry it builds carries the grants parsed at startup, so for a
        # port this server already knows, the permissions block of the new entry
        # is the one the session is already holding, and what can differ is a
        # description field or the entry disappearing.
        #
        # The loop stays because it is the local fail-safe. If that refusal is
        # ever narrowed to the sections nothing holds, this is what keeps a held
        # device name meaning the same physical board.
        for port_id, session in list(self.sessions.items()):
            if config.com_ports.get(port_id) != session.port_config:
                self._stop_session(session, "config_reloaded")
                self.sessions.pop(port_id, None)
        self.config = config

    def list_ports(self) -> JsonObject:
        ports: JsonObject = {}
        for port_id, port_config in self.config.com_ports.items():
            ports[port_id] = self._port_status(port_id, port_config, self.sessions.get(port_id))
        # Host discovery is not scoped to one configured port. Where reading
        # needs no grant (version 2) it runs with or without an entry, because
        # listing the host's ports is how a new project finds the adapter its
        # first entry will name (#656). A version 1 file still needs at least
        # one port the operator allowed reading from.
        if self.config.read_free or any(self.config.com_read_allowed(port_config) for port_config in self.config.com_ports.values()):
            available = list_available_com_ports()
        else:
            available = {
                "ok": False,
                "tool": "com_ports_available",
                "error_type": "permission_denied",
                "summary": (
                    "Host COM port discovery is disabled by the authoritative config; no configured COM port has permissions.allow_read."
                    if self.config.com_ports
                    else "Host COM port discovery is disabled by the authoritative config: a version 1 configuration lists host ports only "
                    "once a `com_ports` entry with permissions.allow_read is configured, and none is."
                ),
            }
        available_count = len(available.get("ports", [])) if available.get("ok") else 0
        return {
            "ok": True,
            "tool": "com_ports_list",
            "ports": ports,
            "available_com_ports": available,
            "summary": f"{len(ports)} configured COM port(s), {available_count} available host COM port(s).",
        }

    def session_start(
        self,
        port_id: str,
        clear_buffer: bool = True,
        defmt: object = KEEP_DEFMT_MODE,
        defmt_resolver: Callable[[], JsonObject] | None = None,
    ) -> JsonObject:
        """Open the port, or answer for the session already open on it.

        `defmt` is a `DefmtStream` whose table the caller has already validated,
        `None` to stop decoding, or left out to keep the mode the session is in.
        `defmt_resolver` defers table validation until after the port and read
        permissions and identity have been checked. A table refusal therefore
        never clears or changes an active session."""
        if not isinstance(port_id, str) or not isinstance(clear_buffer, bool):
            return self._write_report({"ok": False, "tool": "com_session_start", "error_type": "invalid_argument", "summary": "port_id must be a string and clear_buffer must be a boolean.", "side_effect_committed": False})
        port = self._configured_port(port_id, "com_session_start")
        if not port["ok"]:
            return self._write_report(port)
        supply_id = com_port_power_supply(self.config, port_id)
        if supply_id is not None:
            return self._write_report(com_port_reserved_for_power_supply("com_session_start", port_id, supply_id))
        # A write-only line is a legitimate configuration, and the session is the
        # only way to reach the port at all: gating the open on allow_read alone
        # made allow_write without allow_read a grant that could never be used.
        port_permissions = port["port_config"].permissions
        if not self.config.com_read_allowed(port["port_config"]) and not port_permissions.allow_write:
            return self._write_report(self._permission_denied("com_session_start", "Reading and writing this COM port are disabled by the authoritative config.", port_id, "allow_read"))
        if (isinstance(defmt, DefmtStream) or defmt_resolver is not None) and not self.config.com_read_allowed(port["port_config"]):
            # Decoding is reading: the frames are what the board sent. A port
            # that may only be written answers to the grant `com_read` names.
            # A deferred resolver also expresses this read intent, before its
            # table is loaded.
            return self._write_report(self._permission_denied("com_session_start", "Decoding defmt reads this COM port, and reading it is disabled by the authoritative config.", port_id, "allow_read"))
        if clear_buffer and not self.config.com_read_allowed(port["port_config"]):
            # Clearing drains the receive buffer, which is a read.
            clear_buffer = False

        # Before the log file, before the lease, before the handle: a mismatch
        # means this name leads to a board nobody meant, and every one of those
        # steps is already a step taken on its behalf. Enumerating the host to
        # ask which board a configured entry reaches is part of opening it
        # safely, not a read of the target, so it is not gated on a permission,
        # and it names only the port being opened, never the inventory.
        identity = verify_port_identity(self.config, port_id, "com_session_start")
        if not identity["ok"]:
            return self._write_report(identity)
        identity_status = identity["identity"]

        if defmt_resolver is not None:
            resolved = defmt_resolver()
            if not resolved.get("ok"):
                return self._write_report(resolved)
            defmt = resolved["stream"]

        existing = self.sessions.get(port_id)
        if existing and self._session_is_active(existing):
            if clear_buffer:
                cleared = self._clear_buffers(existing)
                if not cleared["ok"]:
                    return self._write_report(cleared)
            active: JsonObject = {"ok": True, "tool": "com_session_start", "port_id": port_id, "already_active": True}
            if defmt is not KEEP_DEFMT_MODE:
                active["defmt"] = self._change_defmt_mode(existing, defmt)
            active.update({"session": self._session_status(existing), "identity": identity_status, "summary": "COM port session is already active."})
            return self._write_report(active)
        if existing:
            # Deferred as on the stop path: a close that raised leaves the session
            # registered with its lease, so the retried stop finds both. Nothing
            # of this start reached the port, so its refusal commits no effect.
            try:
                self._stop_session(existing, "replaced", defer_release=True)
            except Exception as error:
                return self._audit_broken_close({**self._close_failure("com_session_start", port_id, error), "side_effect_committed": False}, existing)
            held = self._end_session_lease(existing, "com_session_start")
            if held is not None:
                return held
            self.sessions.pop(port_id, None)

        try:
            log_path = str(Path(logs_directory(self.config)) / f"com-{timestamp_for_filename()}-{safe_filename(port_id, 'port')}.jsonl")
            with without_fsync():
                safe_append_text(log_path, "")
        except (ConfigError, OSError) as error:
            return audit_unavailable("com_session_start", error)
        try:
            lease = self.coordinator.acquire(uart_device(self.config, port_id))
        except CoordinationError as error:
            return self._write_report({"tool": "com_session_start", "port_id": port_id, "side_effect_committed": False, **error.result})
        contact = ContactMarker()
        try:
            opened = self._open_serial(port_id, port["port_config"], log_path, lease, contact)
        except BaseException as error:
            # An interrupt that lands before the open has nothing to contain: the
            # port was never reached, so the lease goes back instead of holding a
            # bench for a physical inspection of a board this call never touched.
            # A release that will not confirm is itself an unknown and keeps the
            # quarantine, as does an interrupt after contact.
            if not contact.proves_no_contact or not lease.release():
                lease.quarantine("com_open_interrupted", error)
            raise
        if not opened["ok"]:
            # The marker is consulted before the backend's own claim about its
            # side effect, and it can only ever widen the refusal: an open that
            # never reached the port is a refusal whatever exception class ended
            # it, including one nothing here has ever seen. Where contact was
            # made, or cannot be ruled out, the fields the backend wrote decide
            # exactly as they did before.
            opened = no_contact_refusal({**opened, **contact.report_fields()}, contact)
            safe_to_release = opened.get("side_effect_committed") is False or opened.get("cleanup_confirmed") is True
            if not safe_to_release:
                # The open failed and the teardown of whatever handle it got as
                # far as could not be confirmed. That is recorded, in the same
                # detail and under the same reason, and it travels into this
                # refusal so the caller reads what is unconfirmed and what to
                # check. What it no longer does is hold the port: a handle that
                # is really still open makes the next `com_session_start` fail
                # through the operating system, and one that is not makes it
                # succeed, which is the proof this reason was waiting for.
                lease.record_cleanup_event("com_open_cleanup_unconfirmed", opened.get("backend_error"))
            return self._write_unattached_lease_report(opened, lease, release_if_safe=True)
        session = opened["session"]
        if isinstance(defmt, DefmtStream):
            # Before the reader starts, so the first byte is already one of the
            # stream's.
            session.defmt = DefmtStream(defmt.binding, defmt.identity, overflow_seen=session.overflow_bytes)
        self.sessions[port_id] = session
        audit_error = session.append_audit({"event": "start", "port_id": port_id, "device": session.port_config.device}, self.config)
        if audit_error is not None:
            session.audit_broken = True
            with suppress(BaseException):
                self._stop_session(session, "audit_failed")
            result = {"ok": True, "tool": "com_session_start", "port_id": port_id, "already_active": False, "session": self._session_status(session), "identity": identity_status, "cleanup_required": True, "summary": "COM port opened, but audit initialization failed; resource is quarantined."}
            return self._write_report(mark_audit_failure(result, audit_error))
        if clear_buffer:
            cleared = self._clear_buffers(session)
            if not cleared["ok"]:
                try:
                    self._stop_session(session, "buffer_clear_failed", defer_release=True)
                except BaseException as close_error:
                    return self._write_report(self._close_failure("com_session_start", port_id, close_error))
                written = self._write_report({**cleared, "cleanup_confirmed": True})
                if written.get("audit_ok") is not False:
                    session.lease.resolve_retryable_cleanup("com_buffer_clear_unconfirmed")
                    if not session.lease.release():
                        # The handle is closed and the lease is still held: the
                        # cleanup this answer can confirm stops at the handle.
                        held = {**written, "cleanup_confirmed": False, "next_step": self.coordinator.held_lease_next_step("com_session_stop")}
                        return recommit_report_with_status(self.config, held, session.lease.status())
                    self.sessions.pop(port_id, None)
                return recommit_report_with_status(self.config, written, session.lease.status())
        try:
            # The background reader buffers incoming bytes, so it only runs for
            # a port the operator allowed reading from.
            if self.config.com_read_allowed(port["port_config"]):
                session.start_reader()
        except BaseException as error:
            try:
                self._stop_session(session, "start_failed", defer_release=True)
            except BaseException as close_error:
                written = self._write_report(self._close_failure("com_session_start", port_id, close_error))
                if isinstance(error, (KeyboardInterrupt, SystemExit)):
                    error.args = (*error.args, f"Cleanup error: {close_error}")
                    raise error from close_error
                if isinstance(close_error, (KeyboardInterrupt, SystemExit)):
                    raise
                return written
            failure = {"ok": False, "tool": "com_session_start", "port_id": port_id, "error_type": "com_reader_start_failed", "summary": "COM port reader could not be started; the port was closed.", "backend_error": str(error), "cleanup_confirmed": True, "side_effect_committed": False, **remediation_fields("com_reader_start_failed")}
            written = self._write_report(failure)
            if written.get("audit_ok") is False:
                return written
            if not session.lease.release():
                return self._write_report(self._close_failure("com_session_start", port_id, RuntimeError("Lease release remained unconfirmed.")))
            self.sessions.pop(port_id, None)
            if isinstance(error, (KeyboardInterrupt, SystemExit)):
                raise error
            return recommit_report_with_status(self.config, written, session.lease.status())
        result = {"ok": True, "tool": "com_session_start", "port_id": port_id, "already_active": False, "session": self._session_status(session), "identity": identity_status, "summary": "COM port session started."}
        if defmt is not KEEP_DEFMT_MODE:
            result["defmt"] = session.defmt.describe() if session.defmt is not None else None
        return self._write_report(mark_audit_failure(result, audit_error) if audit_error is not None else result)

    def session_stop(self, port_id: str) -> JsonObject:
        port = self._configured_port(port_id, "com_session_stop")
        if not port["ok"]:
            return self._write_report(port)
        session = self.sessions.get(port_id)
        if session is None:
            return self._write_report({"ok": True, "tool": "com_session_stop", "port_id": port_id, "was_active": False, "summary": "COM port session was not active."})
        try:
            audit_error = self._stop_session(session, "requested", defer_release=True)
        except Exception as error:
            return self._audit_broken_close(self._close_failure("com_session_stop", port_id, error), session)
        result = {"ok": True, "tool": "com_session_stop", "port_id": port_id, "was_active": True, "session": self._session_status(session), "summary": "COM port session stopped."}
        written = self._write_report(mark_audit_failure(result, audit_error) if audit_error is not None else result)
        if written.get("audit_ok") is False:
            # The handle is closed and the ledger is broken. The lease goes into
            # the standing incident, so the operator's `recover` can sign it
            # while this server runs, and the session has nothing left to stop.
            if self.coordinator.hand_over_to_incident(session.lease):
                self.sessions.pop(port_id, None)
            return {**written, "cleanup_required": True, "quarantined": True}
        held = self._end_session_lease(session, "com_session_stop")
        if held is not None:
            return held
        self.sessions.pop(port_id, None)
        return recommit_report_with_status(self.config, written, session.lease.status())

    def write(self, port_id: str, payload: JsonObject) -> JsonObject:
        port = self._configured_port(port_id, "com_write")
        if not port["ok"]:
            return self._write_report(port)
        encoded = payload_bytes(port["port_config"], payload)
        if not encoded["ok"]:
            encoded["port_id"] = port_id
            return self._write_report(encoded)
        return self._write_report(self.write_bytes(port_id, encoded["data"], "com_write"))

    def write_bytes(self, port_id: str, data: bytes, tool: str = "com_write") -> JsonObject:
        port = self._configured_port(port_id, tool)
        if not port["ok"]:
            return port
        if not port["port_config"].permissions.allow_write:
            return self._permission_denied(tool, "Writing to this COM port is disabled by the authoritative config.", port_id, "allow_write")
        session_result = self._active_session(port_id, tool)
        if not session_result["ok"]:
            return session_result
        session = session_result["session"]
        if len(data) > session.port_config.max_write_bytes:
            return {"ok": False, "tool": tool, "port_id": port_id, "error_type": "invalid_argument", "summary": "COM port write exceeds configured max_write_bytes.", "bytes_requested": len(data), "max_write_bytes": session.port_config.max_write_bytes}
        # The bytes on the line and the entry that records them are one section,
        # not two. A target can answer while the write is still in flight, and
        # the reader appends what it received the moment it has it, so with only
        # the appends serialised the answer still reaches the file first and the
        # log reads as a board replying before it was asked. Held from before
        # the write, the entry for a stimulus is in the file ahead of the entry
        # for anything that stimulus provoked.
        #
        # What waits here is the reader's next line, for the length of one
        # write, which `write_timeout_s` already bounds. Not the feedback
        # itself: the reader puts received bytes in the session buffer before it
        # reaches its append, so a `com_read` during that window hands out
        # everything that arrived.
        step = plan_step_cost()
        with session.audit_lock:
            waited_s = session.wait_for_log()
            waited: JsonObject = {"log_wait_ms": math.ceil(waited_s * 1000)} if waited_s > 0 else {}
            # Asked again under the lock: since the check above, and while this
            # waited, a sync can have failed or the session can have closed.
            if session.audit_broken or not session.active:
                return self._active_session(port_id, tool)
            # Input the drain received before this write and the log has not
            # yet recorded goes on the log first: it arrived first (#578).
            if not session.log_received():
                return self._active_session(port_id, tool)
            try:
                timeout_s = session.port_config.write_timeout_s
                line = _posix_line(session.serial_handle) if timeout_s > 0 else None
                if line is None:
                    sent = _write_with_bounded_retry(session.serial_handle, data)
                else:
                    sent = _paced_write(line, data, timeout_s, _line_allowance(session.serial_handle, len(data), timeout_s))
                flush = getattr(session.serial_handle, "flush", None)
                if callable(flush):
                    flush()
            except BaseException as error:
                result = {"ok": False, "tool": tool, "port_id": port_id, "error_type": "serial_write_failed", "summary": "COM port write failed.", "backend_error": str(error), "likely_causes": likely_causes("serial_write_failed"), "log_path": display_path(self.config, session.log_path)}
                session.lease.quarantine("com_write_effect_unconfirmed", error)
                result.update({"side_effect_status": "unknown", "retry_safe": False, "cleanup_required": True, "quarantined": True})
                audit_error = session.append_audit({"event": "error", **result}, self.config)
                # The advice goes to the caller, not into the log entry: the log
                # records what happened on the line.
                result.update({**waited, **remediation_fields("serial_write_failed")})
                if audit_error is not None:
                    session.audit_broken = True
                    session.lease.quarantine("com_write_audit_broken", audit_error, audit_broken=True)
                    return mark_audit_failure(result, audit_error)
                if not isinstance(error, Exception):
                    raise
                return result
            sent_data = data[:sent]
            sent_at = 0.0 if step is None else step.clock()
            audit_error = session.append_audit({"direction": "tx", "bytes": len(sent_data), "hex": sent_data.hex(), "text": decode_bytes(sent_data, session.port_config.encoding)}, self.config)
            if step is not None:
                step.after_send_s = step.clock() - sent_at
        if sent < len(data):
            # Confirmed short, not unknown: every attempt returned normally,
            # nothing raised, and the counts, pyserial's own return values or
            # the paced write's, say fewer bytes reached the line than were
            # asked for, even after `_write_with_bounded_retry`'s own retry of
            # the remainder, or within write_timeout_s on a paced line, where
            # the rest was never handed over. There is no missing proof here for
            # a later call to supply, so this does not hold the lease the
            # way an exception mid-write does: it records what happened,
            # by its own reason, and leaves the session usable.
            shortfall = (
                ", even after a bounded retry of the remainder."
                if line is None
                else f" within write_timeout_s ({timeout_s:g} s); the rest was not sent."
            )
            result = {
                "ok": False,
                "tool": tool,
                "port_id": port_id,
                "error_type": "serial_write_incomplete",
                "summary": f"COM port write was short: {sent} of {len(data)} byte(s) reached the line{shortfall}",
                "bytes_written": sent,
                "bytes_requested": len(data),
                "data": data_result(sent_data, session.port_config.encoding),
                "log_path": display_path(self.config, session.log_path),
                "side_effect_committed": True,
                "side_effect_status": "committed",
                "retry_safe": False,
                "likely_causes": likely_causes("serial_write_incomplete"),
                **waited,
                **remediation_fields("serial_write_incomplete"),
            }
            session.lease.record_cleanup_event("serial_write_incomplete", RuntimeError(result["summary"]))
            if audit_error is not None:
                session.audit_broken = True
                session.lease.quarantine("com_write_audit_broken", audit_error, audit_broken=True)
                return mark_audit_failure(result, audit_error)
            return result
        result = {"ok": True, "tool": tool, "port_id": port_id, "bytes_written": sent, "data": data_result(sent_data, session.port_config.encoding), "log_path": display_path(self.config, session.log_path), **waited, "summary": "Stimulus written to COM port."}
        if audit_error is not None:
            session.audit_broken = True
            session.lease.quarantine("com_write_audit_broken", audit_error, audit_broken=True)
            return mark_audit_failure(result, audit_error)
        return result

    def read(self, port_id: str, max_bytes: object | None = None, wait_timeout_s: object | None = None, until: object | None = None) -> JsonObject:
        written = self._write_report(self.read_bytes(port_id, max_bytes, wait_timeout_s, "com_read", until=until))
        if until is None:
            return written
        # The report keeps what the call waited for and for how long. The answer
        # does not repeat either to the caller that asked for them.
        return {key: value for key, value in written.items() if key not in {"until", "until_wait_s"}}

    def read_bytes(self, port_id: str, max_bytes: object | None = None, wait_timeout_s: object | None = None, tool: str = "com_read", *, until: object | None = None) -> JsonObject:
        port = self._configured_port(port_id, tool)
        if not port["ok"]:
            return port
        if not self.config.com_read_allowed(port["port_config"]):
            return self._permission_denied(tool, "Reading this COM port is disabled by the authoritative config.", port_id, "allow_read")
        session_result = self._active_session(port_id, tool)
        if session_result["ok"]:
            session = session_result["session"]
        else:
            # A reader that died before this call was made still leaves behind
            # whatever it had already pulled off the line, and those bytes are
            # feedback the bench really received. They are drained and handed
            # out below instead of being lost to a refusal that is right about
            # the reader and wrong about the bytes, which is the same answer
            # this call already gives when the reader dies after the read
            # rather than before it: which side of the read the death landed on
            # was only ever a matter of scheduling. The refusal is not dropped
            # here, it is deferred. A reader that buffered nothing has nothing
            # to hand out, and the empty read below still answers
            # `session_not_active` with the reader's error nested. Only that
            # plain refusal is reopened, and only for a reader that recorded an
            # error: a quarantine, a lease that is no longer active, and a port
            # with no session at all are refusals about more than the reader,
            # and they stand as they are.
            session = self.sessions.get(port_id)
            if session is None or session.reader_error is None or session_result.get("error_type") != "session_not_active":
                return session_result
        try:
            parsed_max_bytes = session.port_config.max_buffer_bytes if max_bytes is None else int(max_bytes)
            parsed_wait_timeout_s = 0.0 if wait_timeout_s is None else float(wait_timeout_s)
        except (TypeError, ValueError):
            return {"ok": False, "tool": tool, "port_id": port_id, "error_type": "invalid_argument", "summary": "max_bytes must be an integer and wait_timeout_s must be a number."}
        if parsed_max_bytes < 1:
            return {"ok": False, "tool": tool, "port_id": port_id, "error_type": "invalid_argument", "summary": "max_bytes must be at least 1."}
        if not math.isfinite(parsed_wait_timeout_s):
            return {"ok": False, "tool": tool, "port_id": port_id, "error_type": "invalid_argument", "summary": "wait_timeout_s must be finite."}
        if until is not None:
            patterns = until_patterns(until, session.port_config.encoding, tool=tool)
            if not patterns["ok"]:
                return {**patterns, "port_id": port_id}
            return self._read_until(session, port_id, tool, parsed_max_bytes, until_wait_s(None if wait_timeout_s is None else parsed_wait_timeout_s), patterns)
        deadline = time.monotonic() + max(0.0, min(parsed_wait_timeout_s, 60.0))
        decoded: tuple[int, int] | None = None
        while self._session_is_active(session):
            with session.lock:
                state = (len(session.buffer), session.overflow_bytes)
            if state[0]:
                if session.defmt is None:
                    break
                # A decoding session waits for a whole record rather than for
                # the first byte of one, and decodes again only once the
                # buffer has changed.
                if state != decoded:
                    decoded = state
                    if self._take_frames(session, parsed_max_bytes, [], commit=False)[0]:
                        break
            if time.monotonic() >= deadline:
                break
            time.sleep(0.01)
        if session.defmt is not None:
            return self._read_frames(session, port_id, tool, parsed_max_bytes)
        with session.lock:
            data = bytes(session.buffer[:parsed_max_bytes])
            del session.buffer[:parsed_max_bytes]
            if data:
                session.buffer_epoch += 1
            remaining = len(session.buffer)
        if not data and session.reader_error is not None:
            # Empty, and against a reader that is no longer running: either it
            # died while this call was waiting on it, or it was already dead
            # when the call arrived and had buffered nothing to hand over. Both
            # are a failed read rather than the quiet "no feedback" an empty
            # buffer means on a healthy session, and both are refused with the
            # same answer `_active_session` gives, rather than a second way of
            # saying that a session is not active.
            failure = self._active_session(port_id, tool)
            if not failure["ok"]:
                return failure
        result: JsonObject = {"ok": True, "tool": tool, "port_id": port_id, "bytes_read": len(data), "buffer_remaining_bytes": remaining, "overflow_bytes": session.overflow_bytes, "data": data_result(data, session.port_config.encoding), "log_path": display_path(self.config, session.log_path), "summary": "Feedback read from COM port." if data else "No COM port feedback was available."}
        if session.reader_error:
            result["reader_error"] = session.reader_error
        return result

    def _read_until(self, session: ComPortSession, port_id: str, tool: str, max_bytes: int, wait_s: float, until: JsonObject) -> JsonObject:
        # Waits until the first max_bytes buffered bytes hold an until entry or
        # are full without one, the reader stops, or the wait runs out. The
        # buffer is searched as the port's bytes, so a match split across two
        # reader chunks is found like any other, and it is searched again only
        # once the reader has added to it. What follows the match stays
        # buffered for the next read.
        patterns = until["patterns"]
        deadline = time.monotonic() + wait_s
        searched: tuple[int, int] | None = None
        while self._session_is_active(session):
            with session.lock:
                state = (len(session.buffer), session.overflow_bytes)
                head = bytes(session.buffer[:max_bytes]) if state != searched else None
            # On a decoding session `until` is a claim about a frame's text, so
            # the buffer is asked through the decoder: a match, a read's worth of
            # frames, or a full head ends the wait.
            complete = self._frames_ready(session, max_bytes, until["entries"]) if head is not None and session.defmt is not None else None
            if head is not None:
                searched = state
                if complete is not None:
                    if complete:
                        break
                elif len(head) >= max_bytes or find_until(head, patterns) is not None:
                    break
            if time.monotonic() >= deadline:
                break
            time.sleep(0.01)
        if session.defmt is not None:
            return self._read_frames(session, port_id, tool, max_bytes, until, wait_s)
        with session.lock:
            head = bytes(session.buffer[:max_bytes])
            found = find_until(head, patterns)
            data = head if found is None else head[: found[0]]
            del session.buffer[: len(data)]
            if data:
                session.buffer_epoch += 1
            remaining = len(session.buffer)
        # Not repeated to the caller: `read` keeps these for the report only.
        waited: JsonObject = {"until": until["entries"], "until_wait_s": wait_s}
        if not data and session.reader_error is not None:
            # The same refusal a read without until gives here, and for the same
            # reason: a reader that stopped with nothing buffered is a failed
            # read, not a pattern that did not appear.
            failure = self._active_session(port_id, tool)
            if not failure["ok"]:
                return {**failure, **waited}
        if found is not None:
            summary = "Feedback read from COM port through the first until match."
        elif len(data) >= max_bytes:
            summary = f"max_bytes ({max_bytes}) was reached before an until match; any match lies beyond it."
        elif session.reader_error is not None:
            summary = "The COM port reader stopped before an until entry was seen; the feedback it buffered is returned."
        elif not self._session_is_active(session):
            summary = "The COM port session stopped before an until entry was seen."
        elif data:
            summary = f"No until entry was seen within {wait_s:g} s; the feedback buffered so far is returned."
        else:
            summary = f"No until entry was seen within {wait_s:g} s, and no COM port feedback was available."
        result: JsonObject = {"ok": True, "tool": tool, "port_id": port_id, "bytes_read": len(data), "buffer_remaining_bytes": remaining, "overflow_bytes": session.overflow_bytes, "data": data_result(data, session.port_config.encoding), "log_path": display_path(self.config, session.log_path), "summary": summary, "until_matched": found is not None}
        if found is not None:
            result["matched"] = until["entries"][found[1]]
        if session.reader_error:
            result["reader_error"] = session.reader_error
        return {**result, **waited}

    def _take_frames(self, session: ComPortSession, max_bytes: int, entries: list[str], *, commit: bool) -> tuple[list[JsonObject], int, int | None, bool]:
        """The records at the head of a decoding session's buffer, and the bytes they took.

        Called without `session.lock`, which it takes itself only to copy the
        head and to commit: the decode runs on the copy, so the drain is never
        kept from buffering input while frames are rendered, and a burst cannot
        stall the port into losing bytes `overflow_bytes` would not count.
        Answers the records, the bytes they were decoded from, the index of the
        `until` entry the last one matched (or None), and whether the stream is
        desynchronized after them. At most `DEFMT_MAX_FRAMES_PER_READ` records
        are decoded and nothing past a match is taken, and only their bytes
        leave the buffer: the frames after them, and a frame still arriving,
        wait there for the next read. With `commit` false nothing is changed,
        which is how a waiting read asks whether it is done.

        A commit lands only on the buffer the copy was taken from. Bytes the cap
        dropped from its front, another reader consumed, or a mode change can
        move what the consumed count refers to, so the decode is repeated on a
        fresh copy."""
        for _ in range(DEFMT_COMMIT_ATTEMPTS):
            with session.lock:
                snapshot = _defmt_snapshot(session, max_bytes)
            if snapshot is None:
                return [], 0, None, False
            stream, head, overflow, epoch, full, desynchronized = snapshot
            taken = _decode_head(stream.binding.table, head, entries, desynchronized, full)
            if not commit:
                return taken
            with session.lock:
                if session.defmt is stream and session.overflow_bytes == overflow and session.buffer_epoch == epoch:
                    return _commit_frames(session, stream, overflow, taken)
        # The buffer kept moving under the decode. One bounded decode under the
        # lock settles it: the cap keeps it to a read's worth of frames.
        with session.lock:
            snapshot = _defmt_snapshot(session, max_bytes)
            if snapshot is None:
                return [], 0, None, False
            stream, head, overflow, _, full, desynchronized = snapshot
            taken = _decode_head(stream.binding.table, head, entries, desynchronized, full)
            return _commit_frames(session, stream, overflow, taken) if commit else taken

    def _frames_ready(self, session: ComPortSession, max_bytes: int, entries: list[str]) -> bool:
        """Whether a waiting read on a decoding session has its answer. Not under `session.lock`."""
        records, _, matched, _ = self._take_frames(session, max_bytes, entries, commit=False)
        with session.lock:
            buffered = len(session.buffer)
        return matched is not None or len(records) >= DEFMT_MAX_FRAMES_PER_READ or buffered >= min(max_bytes, session.port_config.max_buffer_bytes)

    def _read_frames(self, session: ComPortSession, port_id: str, tool: str, max_bytes: int, until: JsonObject | None = None, wait_s: float | None = None) -> JsonObject:
        """`com_read` on a decoding session: whole decoded records in place of text and hex.

        `bytes_read` counts the bytes the records were decoded from; what they
        leave in the buffer is `buffer_remaining_bytes`. With `until`, the read
        ends with the first record whose text holds an entry. The session log
        records every raw byte either way, as it does without defmt."""
        entries: list[str] = list(until["entries"]) if until is not None else []
        records, consumed, matched, _ = self._take_frames(session, max_bytes, entries, commit=True)
        with session.lock:
            remaining = len(session.buffer)
            stream = session.defmt
            described: JsonObject = {**(stream.describe() if stream is not None else {}), **defmt.describe_records(records)}
        waited: JsonObject = {"until": until["entries"], "until_wait_s": wait_s} if until is not None else {}
        if not records and session.reader_error is not None:
            # As without defmt: a reader that stopped with nothing buffered is a
            # failed read, not a quiet line.
            failure = self._active_session(port_id, tool)
            if not failure["ok"]:
                return {**failure, **waited}
        if matched is not None:
            summary = "Decoded defmt frames read from COM port through the first frame matching until."
        elif session.reader_error is not None:
            summary = "The COM port reader stopped; the defmt frames it buffered are returned."
        elif records:
            summary = "Decoded defmt frames read from COM port."
        else:
            summary = "No complete defmt frame was available on the COM port."
        result: JsonObject = {"ok": True, "tool": tool, "port_id": port_id, "bytes_read": consumed, "buffer_remaining_bytes": remaining, "overflow_bytes": session.overflow_bytes, "frames": records, "defmt": described, "log_path": display_path(self.config, session.log_path), "summary": summary}
        if until is not None:
            result["until_matched"] = matched is not None
            if matched is not None:
                result["matched"] = until["entries"][matched]
        if session.reader_error:
            result["reader_error"] = session.reader_error
        return {**result, **waited}

    def capture_check(self, capture: JsonObject, tool: str) -> JsonObject:
        """Whether a capture of one port may start, asked before anything is touched.

        A capture opens its own session around another tool's effect and reads
        it with `com_read`'s rules, so what would refuse it is asked here, with
        the answers `com_session_start` and `com_read` give: a port that is not
        configured, a read permission that is off, an `until` entry the port's
        encoding cannot carry. A port that already has a session is refused as
        well. That session is the caller's and may hold bytes the caller has not
        read yet, so a capture neither clears it nor reads it.

        Answers the checked capture, its wait already capped, or the refusal."""
        port_id = str(capture.get("port_id", ""))
        port = self._configured_port(port_id, tool)
        if not port["ok"]:
            return port
        supply_id = com_port_power_supply(self.config, port_id)
        if supply_id is not None:
            return com_port_reserved_for_power_supply(tool, port_id, supply_id)
        port_config = port["port_config"]
        if not self.config.com_read_allowed(port_config):
            return self._permission_denied(tool, "Reading this COM port is disabled by the authoritative config.", port_id, "allow_read")
        until: JsonObject | None = None
        if capture.get("until") is not None:
            until = until_patterns(capture["until"], port_config.encoding, tool=tool, field="capture.until")
            if not until["ok"]:
                return {**until, "port_id": port_id}
        if port_id in self.sessions:
            return {"ok": False, "tool": tool, "port_id": port_id, "error_type": "invalid_argument", "field": "capture.port_id", "summary": f"COM port {port_id} already has a session, and a capture opens its own. Read that session with com_read or stop it with com_session_stop first."}
        max_bytes = capture.get("max_bytes")
        wait_timeout_s = capture.get("wait_timeout_s")
        return {"ok": True, "port_id": port_id, "until": until, "max_bytes": port_config.max_buffer_bytes if max_bytes is None else int(max_bytes), "wait_s": until_wait_s(None if wait_timeout_s is None else float(wait_timeout_s))}

    def capture_finish(self, checked: JsonObject, tool: str, *, wait: bool) -> tuple[JsonObject, JsonObject]:
        """Read a capture's session with `com_read`'s rules, then stop it.

        Answers the capture and the stop, the stop exactly as `com_session_stop`
        answers it. The read waits only when `wait` is true: after an effect
        that failed there is no output to wait for, and what the session had
        already buffered is all the capture holds. Without `until` nothing can
        match, so the read runs until `max_bytes` are buffered or the wait is
        over rather than answering on the first fragment of a banner.

        `truncated` says the session still held bytes the capture did not
        return when it stopped; the session log has every one of them. The wait
        and the entries waited for are carried for the report."""
        port_id = checked["port_id"]
        session = self.sessions[port_id]
        until = checked["until"]
        try:
            read = self._read_until(session, port_id, tool, checked["max_bytes"], checked["wait_s"] if wait else 0.0, until or {"entries": [], "patterns": []})
        except BaseException:
            with suppress(BaseException):
                self.session_stop(port_id)
            raise
        stop = self.session_stop(port_id)
        with session.lock:
            remaining = len(session.buffer)
        capture: JsonObject = {"port_id": port_id, "bytes_read": read.get("bytes_read", 0)}
        if session.defmt is not None:
            # A decoding capture hands out what `com_read` on its session would:
            # the records, and the table they were decoded with.
            capture["frames"] = read.get("frames") or []
            capture["defmt"] = read.get("defmt") or session.defmt.describe()
        else:
            capture["data"] = read.get("data") or data_result(b"", session.port_config.encoding)
        if until is not None:
            capture["until_matched"] = read.get("until_matched") is True
            if "matched" in read:
                capture["matched"] = read["matched"]
        if remaining:
            capture["truncated"] = True
        capture.update({"overflow_bytes": session.overflow_bytes, "log_path": display_path(self.config, session.log_path)})
        if read.get("reader_error") is not None:
            capture["reader_error"] = read["reader_error"]
        if until is not None:
            capture["until"] = read["until"]
        capture["until_wait_s"] = read["until_wait_s"]
        return capture, stop

    def close(self) -> None:
        errors: list[tuple[str, BaseException]] = []
        interrupt: BaseException | None = None
        for port_id in list(self.sessions):
            try:
                result = self.session_stop(port_id)
                # A session whose lease went into the standing incident is not
                # a cleanup failure: its handle is closed and the incident
                # records the rest for the operator.
                if not overall_success(result) and port_id in self.sessions:
                    raise RuntimeError(str(result.get("summary", "COM port cleanup failed.")))
            except BaseException as error:
                errors.append((port_id, error))
                if interrupt is None and isinstance(error, (KeyboardInterrupt, SystemExit)):
                    interrupt = error
        for provisional_error in cleanup_provisional_handles(self.coordinator.owner_marker):
            errors.append(("provisional_handle", RuntimeError(provisional_error)))
        if self._owns_coordinator and not errors:
            self.coordinator.close()
        if interrupt is not None:
            interrupt.args = (*interrupt.args, "Cleanup errors: " + "; ".join(f"{port_id}: {type(error).__name__}: {error}" for port_id, error in errors))
            raise interrupt
        if errors:
            details = "; ".join(f"{port_id}: {type(error).__name__}: {error}" for port_id, error in errors)
            raise RuntimeError(f"COM port cleanup failed: {details}") from errors[0][1]

    def _open_serial(self, port_id: str, port_config: ComPortConfig, log_path: str, lease: HardwareLease, contact: ContactMarker) -> JsonObject:
        """Open the port, recording contact the moment it becomes provable.

        ``contact`` is created by the caller rather than here, because the caller
        also has to be able to read it when this method does not return at all: a
        `KeyboardInterrupt` between the constructor and the open leaves a marker
        that says, truthfully, that nothing was reached.

        What the marker means on this backend: the successful return of
        ``open()``. pyserial applies the configured DTR and RTS states inside
        ``open()``, so by the time it returns the modem lines have been driven and
        a board that wires DTR to reset has been reset. The marker is exactly the
        line between "that may have happened" and "it cannot have".

        A failed ``open()`` stays a refusal, and deliberately, even though on
        POSIX the descriptor is created before the parts of the open that can
        fail. That reading has not changed: a failed open does at most what a
        normal open/close cycle does, and that cycle has never needed a physical
        inspection. The marker draws its line where the *session* begins, not
        where the first syscall does.
        """
        try:
            import serial
        except ImportError as error:
            return {"ok": False, "tool": "com_session_start", "port_id": port_id, "error_type": "serial_backend_not_available", "summary": "pyserial is not installed or could not be imported.", "backend_error": f"{type(error).__name__}: {error}", "likely_causes": ["install Agentic HIL with its runtime dependencies", "pyserial installation is broken"], "side_effect_committed": False, **remediation_fields("serial_backend_not_available")}

        def open_failure(error: BaseException) -> JsonObject:
            return {"ok": False, "tool": "com_session_start", "port_id": port_id, "error_type": "com_port_open_failed", "summary": "COM port could not be opened.", "backend_error": str(error), "likely_causes": open_failure_causes(error), **remediation_fields("com_port_open_failed")}

        try:
            # Built unopened so the modem lines are decided BEFORE the port is
            # opened. Passing the device to the constructor opens it immediately
            # with pyserial's own defaults, which raise DTR and RTS, and on a
            # board that wires DTR to reset, listening to a target restarts it.
            # pyserial applies the requested states as part of open(), and the
            # open itself can still move a line: on Linux an FT232R opened with
            # DTR requested released asserted it once during the open, for 239
            # to 943 microseconds per open over 65 opens, and kept it released
            # from then on and at close. This code does not suppress that pulse,
            # which is why this pair is described as what a session holds the
            # lines at, not as a guarantee that the open moved nothing.
            serial_handle = serial.Serial()
            serial_handle.port = port_config.device
            serial_handle.baudrate = port_config.baudrate
            serial_handle.timeout = port_config.timeout_s
            serial_handle.write_timeout = port_config.write_timeout_s
            serial_handle.dtr = port_config.assert_dtr
            serial_handle.rts = port_config.assert_rts
            # Asked for exclusively, because sharing a line was never a mode this
            # could work in. Two processes on one port interleave their bytes,
            # and what a caller then sees is a reply that does not answer the
            # stimulus: an unknown board state, which is a quarantine, arriving
            # mid-session and blaming the wrong thing. The machine-wide device
            # lock never covered this: it binds the runs that take it, and a
            # foreign test runner or serial monitor does not.
            #
            # Windows opens serial devices exclusively whatever this says (the
            # handle is created with a share mode of zero), so there the flag is
            # a declaration of what is already true. On POSIX it is the whole
            # difference: without it a second open succeeds and nothing refuses
            # anything. A handle that will not accept the flag is not opened, and
            # falls to the pre-open refusal below with the rest of the
            # configuration failures.
            serial_handle.exclusive = True
        except Exception as error:
            # No OS handle exists before open(): configuring the unopened
            # object cannot touch the device, so this failure proves the port
            # was never reached and must refuse rather than quarantine.
            return {**open_failure(error), "side_effect_committed": False, "side_effect_status": "not_started", "retry_safe": True}
        try:
            serial_handle.open()
        except Exception as error:
            # The dominant failures (device absent, port held by another
            # program, adapter unplugged) end here. pyserial's contract for a
            # failed open() is that no open handle remains (it closes any
            # partially created descriptor on its own error path and leaves
            # is_open False); that contract is verified rather than assumed,
            # and a handle that contradicts it is closed here. Only a close
            # that then fails leaves the unknown state that still quarantines.
            # The port never carried a byte of this session either way: a
            # failed open does at most what a normal open/close cycle does, and
            # that cycle never needed a physical inspection.
            busy = serial_port_busy(error, port_id, port_config, lock_root=self.coordinator.bench.root)
            failure = busy if busy is not None else open_failure(error)
            if busy is None and _serial_device_not_ready(error):
                failure["device_not_ready"] = True
            if not getattr(serial_handle, "is_open", False):
                return {**failure, "cleanup_confirmed": True, "side_effect_committed": False, "side_effect_status": "not_started", "retry_safe": True}
            # A handle that says it is open after the open that failed
            # contradicts the contract, and a descriptor on the device is the
            # thing that contradiction would mean. That is not proof of contact
            # (a flag left standing by an object that mismanaged its own state is
            # not evidence of a syscall), but it is squarely not proof of the
            # absence of it either, so the marker withholds both answers and the
            # handling below decides on the close exactly as it always has.
            contact.record_unproven("serial_open_left_a_handle")
            try:
                serial_handle.close()
            except Exception as close_error:
                # A handle that contradicts the contract and then will not close
                # is the one unknown here, and it outranks any classification of
                # why the open failed.
                return {**open_failure(error), "cleanup_error": str(close_error)}
            return {**failure, "cleanup_confirmed": True, "side_effect_committed": False, "side_effect_status": "not_started", "retry_safe": True}
        contact.record("serial_open")
        try:
            provisional = register_provisional_handle(self.coordinator.owner_marker, f"com:{port_id}", serial_handle.close)
        except BaseException as register_error:
            # The open handle could not be registered for retried cleanup, so
            # it is closed right here; a close failure leaves the markerless
            # result whose quarantine is exactly the unconfirmed handle.
            try:
                serial_handle.close()
            except BaseException as cleanup_error:
                if not isinstance(register_error, Exception):
                    register_error.args = (*register_error.args, f"Cleanup error: {cleanup_error}")
                    raise
                return {**open_failure(register_error), "cleanup_error": str(cleanup_error)}
            if not isinstance(register_error, Exception):
                raise
            return {**open_failure(register_error), "cleanup_confirmed": True}
        try:
            session = ComPortSession(port_id, port_config, serial_handle, log_path, lease, start_reader=False, contact=contact)
        except BaseException as primary_error:
            try:
                serial_handle.close()
            except BaseException as cleanup_error:
                # The raw handle stays registered so service.close() can retry
                # closing it; do not discharge the provisional owner here. The
                # unconfirmed handle is exactly the unknown that justifies the
                # quarantine the caller raises over this markerless result.
                if not isinstance(primary_error, Exception):
                    primary_error.args = (*primary_error.args, f"Cleanup error: {cleanup_error}")
                    raise
                return {**open_failure(primary_error), "cleanup_error": str(cleanup_error)}
            discharge_provisional_handle(provisional)
            if not isinstance(primary_error, Exception):
                raise
            # The raw handle was confirmed closed, so the port ends where a
            # normal open/close cycle ends it.
            return {**open_failure(primary_error), "cleanup_confirmed": True, "side_effect_committed": False, "side_effect_status": "not_started", "retry_safe": True}
        discharge_provisional_handle(provisional)
        return {"ok": True, "session": session}

    def _configured_port(self, port_id: str, tool: str) -> JsonObject:
        if not port_id:
            return {"ok": False, "tool": tool, "error_type": "invalid_argument", "summary": "port_id is required."}
        port_config = self.config.com_ports.get(port_id)
        if port_config is None:
            return {"ok": False, "tool": tool, "port_id": port_id, "error_type": "com_port_not_configured", "summary": "COM port is not available in the authoritative config.", "configured_ports": sorted(self.config.com_ports.keys()), **remediation_fields("com_port_not_configured")}
        if com_port_is_unbound(port_config):
            # Declared and not yet bound to a device. The one gate every COM
            # tool already goes through, so `com_session_start`, `com_write`,
            # `com_read` and `com_session_stop` all answer the same thing rather
            # than each finding out for itself at an open on the empty string.
            # A distinct error_type, because "this project does not configure
            # that port" and "this port has no device yet" have different
            # remedies and only one of them is a mistake in the caller.
            return com_port_unbound(tool, port_id)
        return {"ok": True, "port_config": port_config}

    def _active_session(self, port_id: str, tool: str) -> JsonObject:
        port = self._configured_port(port_id, tool)
        if not port["ok"]:
            return port
        session = self.sessions.get(port_id)
        if session is None or self.coordinator.incident_stands or session.audit_broken or session.lease.state != "active" or not self._session_is_active(session):
            result: JsonObject = {"ok": False, "tool": tool, "port_id": port_id, "error_type": "session_not_active", "summary": "COM port session is not active. Start it with com_session_start first."}
            if session is not None and (self.coordinator.incident_stands or session.audit_broken or session.lease.state != "active"):
                result.update({"error_type": "resource_quarantined", "summary": "COM port requires cleanup or audit recovery before further actions.", "cleanup_required": True, "quarantined": True, **session.unconfirmed_fields(), **remediation_fields("resource_quarantined")})
            else:
                result.update(remediation_fields("session_not_active"))
            if session is not None and session.reader_error:
                result["reader_error"] = session.reader_error
                result["summary"] = "COM port session failed and is no longer active. Start it again with com_session_start."
            return result
        return {"ok": True, "session": session}

    def _port_status(self, port_id: str, port_config: ComPortConfig, session: ComPortSession | None) -> JsonObject:
        # assert_dtr/assert_rts are reported because they decide what a session
        # on this port holds the target's modem lines at; a reader judging how
        # passive an observation was needs to see them without opening the config.
        result: JsonObject = {"device": port_config.device, "baudrate": port_config.baudrate, "encoding": port_config.encoding, "max_buffer_bytes": port_config.max_buffer_bytes, "max_write_bytes": port_config.max_write_bytes, "assert_dtr": port_config.assert_dtr, "assert_rts": port_config.assert_rts, "session_active": False}
        # Which hardware this entry names, next to the name it is reached by. A
        # reader deciding whether a port is safely addressed needs both.
        result.update(port_identity_fields(self.config, port_id))
        if session is not None:
            result.update(self._session_status(session))
        return result

    def _session_status(self, session: ComPortSession) -> JsonObject:
        result: JsonObject = {"session_active": self._session_is_active(session), "started_at": session.started_at, "rx_buffer_bytes": len(session.buffer), "overflow_bytes": session.overflow_bytes, "log_path": display_path(self.config, session.log_path)}
        if session.defmt is not None:
            result["defmt"] = session.defmt.describe()
        if session.reader_error:
            result["reader_error"] = session.reader_error
        if session.log_wait_s > 0:
            result["log_wait_ms"] = math.ceil(session.log_wait_s * 1000)
        result.update(session.unconfirmed_fields())
        return result

    def _change_defmt_mode(self, session: ComPortSession, stream: object) -> JsonObject | None:
        """Enable, replace or disable decoding on an open session, and say what is in force.

        Whatever the session has buffered stays: the next read decodes it with
        the table now in force, or hands it out as text and hex once decoding
        is off. A raw table that replaces another without a clear keeps a raw
        desynchronization, because the bytes the boundary was lost in are still
        the stream. An rzCOBS table never inherits one: that encoding finds its
        next frame at the next separator."""
        with session.lock:
            if not isinstance(stream, DefmtStream):
                session.defmt = None
                return None
            previous = session.defmt
            raw = stream.binding.table.encoding == "raw"
            session.defmt = DefmtStream(
                stream.binding,
                stream.identity,
                desynchronized=raw and previous is not None and previous.desynchronized,
                overflow_seen=previous.overflow_seen if previous is not None else session.overflow_bytes,
            )
            return session.defmt.describe()

    def reprove_defmt(self, confirmed: tuple[str, str] | None) -> None:
        """Say again, for every decoding session, whether its ELF is the confirmed programming.

        Called whenever the confirmed programming changes. A flash of the named
        file proves a session; a flash of anything else, or one nobody can
        confirm, takes the proof back. The table is not touched either way."""
        for session in list(self.sessions.values()):
            with session.lock:
                if session.defmt is not None:
                    session.defmt.prove(session.defmt.identity is not None and session.defmt.identity == confirmed)

    def _session_is_active(self, session: ComPortSession) -> bool:
        if session.reader_error is not None:
            return False
        return session.active and bool(getattr(session.serial_handle, "is_open", True))

    def _clear_buffers(self, session: ComPortSession) -> JsonObject:
        reset_started = False
        try:
            with session.io_lock:
                reset = getattr(session.serial_handle, "reset_input_buffer", None)
                if callable(reset):
                    reset_started = True
                    reset()
                with session.lock:
                    session.buffer.clear()
                    session.overflow_bytes = 0
                    session.buffer_epoch += 1
                    session.buffer_clear_generation += 1
                    if session.defmt is not None:
                        # A cleared buffer is a new stream: the one way a raw
                        # desynchronization ends.
                        session.defmt.desynchronized = False
                        session.defmt.overflow_seen = 0
        except BaseException as error:
            result: JsonObject = {"ok": False, "tool": "com_session_start", "port_id": session.port_id, "error_type": "com_buffer_clear_failed", "summary": "COM input buffers could not be cleared.", "backend_error": str(error), "side_effect_committed": reset_started, "side_effect_status": "unknown" if reset_started else "not_started", "retry_safe": not reset_started, **remediation_fields("com_buffer_clear_failed")}
            if _serial_device_not_ready(error):
                result["device_not_ready"] = True
            if reset_started:
                session.lease.quarantine("com_buffer_clear_unconfirmed", error)
                result.update({"cleanup_required": True, "quarantined": True})
            if not isinstance(error, Exception):
                raise
            return result
        return {"ok": True}

    def _stop_session(self, session: ComPortSession, reason: str, *, defer_release: bool = False) -> Exception | None:
        session.active = False
        if session.handle_closed:
            # Closed and joined by an earlier stop; what is left is the lease,
            # which the caller gives back, or the broken ledger, which stays.
            if session.audit_broken:
                raise RuntimeError("COM audit state is broken; resource remains quarantined.")
            return None
        errors: list[tuple[str, BaseException]] = []
        interrupt: BaseException | None = None
        reader = session.reader
        if reader is threading.current_thread():
            reader = None
        join_timeout = max(1.0, session.port_config.timeout_s + 0.5)
        cancel_read = getattr(session.serial_handle, "cancel_read", None)
        if callable(cancel_read):
            stage = "cancel_read"
            try:
                cancel_read()
                if reader is not None:
                    # POSIX pyserial wakes read() through a pipe that close()
                    # destroys. Let the reader consume the wakeup first, while
                    # reserving half a second for a reader that needs close().
                    stage = "reader"
                    reader.join(timeout=join_timeout - 0.5)
                    join_timeout = 0.5
            except BaseException as error:
                errors.append((stage, error))
                if isinstance(error, (KeyboardInterrupt, SystemExit)):
                    interrupt = error
        try:
            session.serial_handle.close()
        except BaseException as error:
            errors.append(("close", error))
            if interrupt is None and isinstance(error, (KeyboardInterrupt, SystemExit)):
                interrupt = error
        if reader is not None:
            try:
                reader.join(timeout=join_timeout)
                if reader.is_alive():
                    raise RuntimeError("COM port reader remained active after close.")
            except BaseException as error:
                errors.append(("reader", error))
                if interrupt is None and isinstance(error, (KeyboardInterrupt, SystemExit)):
                    interrupt = error
        session.handle_closed = not errors
        # After the reader has been joined above, so the stop entry is the last
        # line rather than one racing whatever the reader had left to write.
        audit_error = session.append_audit({"event": "stop", "reason": reason}, self.config)
        # No stop is answered before the whole log is on the disk, however long
        # that takes. A sync that fails here is a stop entry that failed.
        sync_error = session.finish_log()
        audit_error = sync_error if audit_error is None else audit_error
        if audit_error is not None or session.audit_broken:
            session.audit_broken = True
            session.lease.quarantine("com_audit_broken", audit_error, audit_broken=True)
            errors.append(("audit", audit_error or RuntimeError("COM audit state was already broken.")))
        if errors:
            if session.audit_broken:
                # The audit is the one thing no later call re-establishes, so a
                # cleanup that failed beside a broken ledger keeps the incident
                # it always had.
                session.lease.quarantine("com_cleanup_unconfirmed", errors[0][1], audit_broken=True)
            else:
                # Recorded and released. The close, the reader join, or both did
                # not confirm, and the failure below still says so with the same
                # reason and the same remediation; the port is not held for it,
                # because the next open is what settles a handle either way.
                session.lease.record_cleanup_event("com_cleanup_unconfirmed", errors[0][1])
                if not defer_release:
                    session.lease.release()
            details = "; ".join(f"{name}: {type(error).__name__}: {error}" for name, error in errors)
            if interrupt is not None:
                interrupt.args = (*interrupt.args, f"Cleanup errors: {details}")
                raise interrupt
            raise RuntimeError(details) from errors[0][1]
        if not defer_release and not session.lease.release():
            raise RuntimeError("COM resource release remains unconfirmed.")
        return audit_error

    def _audit_broken_close(self, failure: JsonObject, session: ComPortSession) -> JsonObject:
        """Answer a close failure, handing the lease over when only the ledger is left.

        A handle that is closed beside a broken audit log has nothing a later
        call can retry. Its lease goes into the standing incident, so the
        operator's `recover` signs it while this server runs, and the session
        is dropped; the answer still says the close is unconfirmed and
        quarantined."""
        failure = {**failure, **session.unconfirmed_fields()}
        if not (session.handle_closed and session.audit_broken and self.coordinator.hand_over_to_incident(session.lease)):
            return self._write_report(failure)
        self.sessions.pop(session.port_id, None)
        failure = {**failure, "summary": "COM port handle is closed, but its audit log broke; the port stays with the incident until an operator recovers it."}
        # The session is gone, so the lease's status is merged in here: the
        # incident's reasons and id are what the operator signs.
        return recommit_report_with_status(self.config, self._write_report(failure), session.lease.status())

    def _end_session_lease(self, session: ComPortSession, tool: str) -> JsonObject | None:
        """Give back the lease of a session whose handle is closed.

        None once the lease is released, or handed into a standing incident;
        the caller then drops the session. Otherwise the answer to return, and
        the session stays registered: `session_lease_held` while an incident
        this call may not end holds the lease, naming the call that ends it,
        and the close failure for a release that did not confirm."""
        if session.lease.release() or self.coordinator.hand_over_to_incident(session.lease):
            return None
        if session.lease.state in {"cleanup_required", "quarantined"}:
            return self._write_report({"ok": False, "tool": tool, "port_id": session.port_id, "error_type": "session_lease_held", "summary": "COM port handle is closed; its lease stays held under an open incident this call may not end.", "side_effect_committed": False, "next_step": self.coordinator.held_lease_next_step("com_session_stop"), **remediation_fields("session_lease_held")})
        return self._write_report(self._close_failure(tool, session.port_id, RuntimeError("Lease release remained unconfirmed.")))

    def _close_failure(self, tool: str, port_id: str, error: Exception) -> JsonObject:
        return {
            "ok": False,
            "tool": tool,
            "port_id": port_id,
            "error_type": "com_port_close_failed",
            "summary": "COM port session could not be closed and remains registered for cleanup retry.",
            "backend_error": str(error),
            **remediation_fields("com_port_close_failed"),
        }

    def _write_report(self, result: JsonObject) -> JsonObject:
        prepared = mark_side_effect(result)
        port_id = prepared.get("port_id")
        session = self.sessions.get(port_id) if isinstance(port_id, str) else None
        unsafe_effect = prepared.get("side_effect_status") in {"unknown", "partial"}
        # A failure whose handle this call closed again leaves nothing on the
        # port to be unsure about, as on the CAN path.
        if session is not None and unsafe_effect and prepared.get("cleanup_confirmed") is not True:
            # Nothing consults the marker here, and that is the intended
            # asymmetry: a registered session exists only downstream of a
            # successful open, so every failure that reaches this line is an
            # after-contact failure and keeps precisely the quarantine it has
            # always had.
            session.lease.quarantine("com_effect_unconfirmed")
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
            session.lease.quarantine("com_report_audit_broken", audit_broken=True)
            written = write_report(self.config, {**written, **session.lease.status()})
        return written

    def _write_unattached_lease_report(self, result: JsonObject, lease: HardwareLease, *, release_if_safe: bool) -> JsonObject:
        prepared = {**mark_side_effect(result), **lease.status()}
        written = write_report(self.config, prepared)
        if report_write_failed(prepared, written):
            lease.quarantine("com_report_audit_broken", audit_broken=True)
            return write_report(self.config, {**written, **lease.status()})
        if release_if_safe and not lease.release():
            return write_report(self.config, {**written, **lease.status(), "ok": False, "cleanup_required": True, "summary": "COM lease release remained unconfirmed."})
        return recommit_report_with_status(self.config, written, lease.status())

    def _permission_denied(self, tool: str, summary: str, port_id: str | None = None, permission: str | None = None) -> JsonObject:
        """A refusal one permission caused, carrying which one and what to do.

        `permission` is the dotted key the file uses and `agentic-hil grant`
        takes, built off the entry's own name. It is named in the summary as
        well as carried as a field, because an agent asked to report the
        permission it was denied reads the summary out (#443)."""
        result: JsonObject = {"ok": False, "tool": tool, "error_type": "permission_denied", "summary": summary}
        if port_id:
            result["port_id"] = port_id
        if permission:
            key = permission_key("com_ports", port_id, permission)
            result["summary"] = permission_denied_summary(summary, key)
            result.update(permission_denied_fields(key))
            result.update(remediation_fields("permission_denied", permission=key))
        return result


def payload_bytes(port_config: ComPortConfig, payload: JsonObject) -> JsonObject:
    encoded = _payload_bytes(port_config, payload)
    if encoded["ok"] and not encoded["data"]:
        # A payload that encodes to no byte is a caller's mistake, such as an
        # unfilled template, not a stimulus: answering it "written" would send
        # the caller to wait on a reply to a command the line never carried,
        # and the session log would record a transmission of nothing (#634).
        return {"ok": False, "tool": "com_write", "error_type": "invalid_argument", "summary": "The payload is empty: text or hex must encode to at least one byte."}
    return encoded


def _payload_bytes(port_config: ComPortConfig, payload: JsonObject) -> JsonObject:
    if set(payload) - {"text", "hex"}:
        return {"ok": False, "tool": "com_write", "error_type": "invalid_argument", "summary": "COM write payload contains unsupported fields."}
    has_text = payload.get("text") is not None
    has_hex = payload.get("hex") is not None
    if has_text == has_hex:
        return {"ok": False, "tool": "com_write", "error_type": "invalid_argument", "summary": "Provide exactly one of text or hex."}
    if has_text:
        if not isinstance(payload.get("text"), str):
            return {"ok": False, "tool": "com_write", "error_type": "invalid_argument", "summary": "text must be a string."}
        try:
            return {"ok": True, "data": payload["text"].encode(port_config.encoding)}
        except LookupError:
            return {"ok": False, "tool": "com_write", "error_type": "config_invalid", "summary": "COM port encoding is not supported by Python.", "encoding": port_config.encoding}
        except UnicodeEncodeError:
            return {"ok": False, "tool": "com_write", "error_type": "invalid_argument", "summary": "text cannot be encoded with the configured COM port encoding.", "encoding": port_config.encoding}
    if not isinstance(payload.get("hex"), str):
        return {"ok": False, "tool": "com_write", "error_type": "invalid_argument", "summary": "hex must be a string."}
    cleaned = re.sub(r"\s+", "", payload["hex"])
    if len(cleaned) % 2 != 0 or re.fullmatch(r"[0-9a-fA-F]*", cleaned) is None:
        return {"ok": False, "tool": "com_write", "error_type": "invalid_argument", "summary": "hex must contain valid hexadecimal bytes."}
    return {"ok": True, "data": bytes.fromhex(cleaned)}


def data_result(data: bytes, encoding: str) -> JsonObject:
    return {"hex": data.hex(), "text": decode_bytes(data, encoding), "encoding": encoding}


def decode_bytes(data: bytes, encoding: str) -> str:
    try:
        return data.decode(encoding, errors="replace")
    except LookupError:
        return data.decode("utf-8", errors="replace")


def matched_span_bytes(received: bytes, encoding: str, span: tuple[int, int]) -> bytes | None:
    """The raw wire bytes a ``[start, end)`` character span was decoded from.

    ``decode_bytes`` decodes with ``errors="replace"``, which is not reversible:
    an invalid ``ff`` becomes ``�`` and a stateful codec can add a BOM, so
    re-encoding a matched string invents bytes the port never sent. A green
    report that documents ``matched_text`` in the same ``{hex, text, encoding}``
    shape as the raw tail must not attest to fabricated wire bytes, so the byte
    field is sliced out of ``received`` itself instead.

    The map from character index to byte offset is built by feeding ``received``
    to an incremental decoder one byte at a time, which pins each produced
    character to the byte run it consumed even across a ``replace``. The whole
    decode is checked against ``decode_bytes`` so the span indices align with the
    string the match was made against; ``None`` when they do not (an encoding
    whose incremental and one-shot decodes disagree), which the caller reads as
    "omit the byte field" rather than as a reason to re-encode.

    One decoder call can emit several characters at once -- a stateful codec such
    as UTF-7 buffers a run and yields it only when the closing byte arrives -- and
    the interior byte boundaries of such a run are not recoverable. A span that
    begins or ends on one of those interior boundaries also returns ``None`` (a
    match on ``本`` alone inside a UTF-7 ``日本語`` run, for one), so the byte field
    is omitted rather than reported as an empty or misaligned slice (review round
    1, finding 4).

    A single character can also depend on decoder state carried from earlier
    bytes even when it is emitted on its own. In an ISO-2022-JP stream the escape
    that switches into two-byte mode arrives before the run, so the interior
    ``本`` maps to the bytes ``4b 5c`` -- which read as the two ASCII characters
    ``K`` and a backslash when decoded from the initial state, not as ``本``.
    Every candidate slice is therefore checked to decode, on its own, back to
    exactly the matched substring; a slice that does not is state-dependent, so
    ``None`` is returned and the caller keeps the honest text-only match (review
    round 2, finding 2)."""
    start, end = span
    if start < 0 or end < start:
        return None
    try:
        make_decoder = codecs.getincrementaldecoder(encoding)
    except LookupError:
        make_decoder = codecs.getincrementaldecoder("utf-8")
    decoder = make_decoder(errors="replace")
    char_byte_starts: list[int] = []
    produced: list[str] = []
    # The boundaries that fall inside a run of characters one decoder call emitted
    # at once. A stateful codec (UTF-7, an ISO-2022 escape run, any codec that
    # buffers until a terminator) yields several characters only when the byte
    # closing the run arrives, and which byte within the run each of them actually
    # began at is not recoverable. The run's outer edges are sound -- it began
    # where the codec resumed consuming and ended at the closing byte -- so only
    # the interior starts are ambiguous, and a span that begins or ends on one
    # cannot be sliced honestly (review round 1, finding 4).
    ambiguous: set[int] = set()
    pending = 0
    for index in range(len(received)):
        out = decoder.decode(received[index : index + 1])
        for offset, character in enumerate(out):
            if offset > 0:
                ambiguous.add(len(char_byte_starts))
            char_byte_starts.append(pending if offset == 0 else index)
            produced.append(character)
        if out:
            pending = index + 1
    for offset, character in enumerate(decoder.decode(b"", final=True)):
        if offset > 0:
            ambiguous.add(len(char_byte_starts))
        char_byte_starts.append(pending)
        produced.append(character)
    # A sentinel so an end index at the very end of the string maps to len().
    char_byte_starts.append(len(received))
    if end >= len(char_byte_starts) or "".join(produced) != decode_bytes(received, encoding):
        return None
    if start in ambiguous or end in ambiguous:
        # The span begins or ends inside a multi-character emission, where the
        # byte boundary is a guess. Report no byte evidence rather than invent a
        # span -- an empty or misaligned slice -- and let the caller fall back to
        # the honest text-only match (review round 1, finding 4).
        return None
    candidate = received[char_byte_starts[start] : char_byte_starts[end]]
    if decode_bytes(candidate, encoding) != "".join(produced[start:end]):
        # The slice reads as the matched substring only in the decoder state the
        # bytes before it established. A stateful codec that carries shift state
        # -- an ISO-2022-JP run switched in by an earlier escape, whose interior
        # ``本`` is the two ASCII-looking bytes ``4b 5c`` -- decodes that same
        # slice to something else from the initial state (here ``K`` and a
        # backslash), so on its own it is false wire evidence, not a
        # multi-character emission the ``ambiguous`` set already caught. Omit the
        # byte field and let the caller fall back to the honest text-only match
        # (review round 2, finding 2).
        return None
    return candidate


def encode_text(text: str, encoding: str) -> bytes:
    """``decode_bytes`` the other way round, for text this port already spoke.

    The port's own encoding, with the same fallback and the same refusal to
    raise: a caller here is describing bytes that already arrived, so an
    unconfigurable codec or a character the codec cannot write must produce a
    poorer answer, never an exception in place of an answer."""
    try:
        return text.encode(encoding, errors="replace")
    except LookupError:
        return text.encode("utf-8", errors="replace")


def serial_by_id_links(directory: str = SERIAL_BY_ID_DIRECTORY) -> dict[str, str]:
    """Every stable serial-port name this host publishes, keyed by what it resolves to.

    Linux's udev maintains ``/dev/serial/by-id/``: one symlink per port, named
    after the vendor, the product and the device's own serial number, and
    therefore unmoved by the enumeration order that decides ``ttyACM0`` from
    ``ttyACM1``. That name is what a configuration should hold.

    Windows publishes no counterpart that can be *opened*. It knows the identity
    perfectly well (the device instance path carries the same USB serial), but
    the only openable name is ``COMn``, and ``COMn`` moves. There the stable half
    of this fix is ``com_ports.<name>.serial_number`` plus the check at open
    time, and this returns nothing rather than pretending otherwise.

    Never raises: an unreadable ``/dev`` is a host without stable names, which is
    the same answer as a host that has none. Windows is short-circuited rather
    than left to fail the listing, because there a POSIX path is resolved against
    the current drive and probing ``C:\\dev`` once per enumeration would be a
    filesystem call whose answer is known."""
    if os.name == "nt":
        return {}
    links: dict[str, str] = {}
    try:
        entries = sorted(Path(directory).iterdir())
    except OSError:
        return {}
    for entry in entries:
        try:
            resolved = os.path.realpath(str(entry))
        except OSError:  # pragma: no cover - realpath does not raise for a plain string on POSIX
            continue
        # First spelling wins, and the listing above is sorted, so a port that
        # udev gave two links keeps the same one across runs. Both name one
        # device, so there is no wrong answer here, only an unstable one, and an
        # unstable answer would make adoption rewrite the file on every call.
        links.setdefault(resolved, str(entry))
    return links


def available_port_info(port_info: object, stable_names: dict[str, str] | None = None) -> JsonObject:
    result: JsonObject = {"device": str(getattr(port_info, "device", "") or getattr(port_info, "name", ""))}
    for attr, output_name in [("name", "name"), ("description", "description"), ("hwid", "hwid"), ("manufacturer", "manufacturer"), ("product", "product"), ("interface", "interface"), ("location", "location"), ("serial_number", "serial_number")]:
        value = getattr(port_info, attr, None)
        if value is not None:
            result[output_name] = str(value)
    for attr, output_name in [("vid", "vid"), ("pid", "pid")]:
        value = getattr(port_info, attr, None)
        if value is not None:
            result[output_name] = value
    stable = stable_device_name(result["device"], stable_names or {})
    if stable is not None:
        result["stable_device"] = stable
    return result


def stable_device_name(device: str, stable_names: dict[str, str]) -> str | None:
    """The replug-proof name for one enumerated port, if this host publishes one.

    A device that already *is* a stable name is returned unchanged, so a caller
    that hands this an entry read out of a configuration gets the same answer as
    one that hands it a kernel name.

    The listing is keyed by what udev's symlinks resolve to, which for the
    ordinary ``/dev/ttyACM0`` is that name itself, so the direct lookup answers
    the common case without a syscall, and ``realpath`` is the fallback for a
    device node that is itself a link."""
    if not device:
        return None
    if is_stable_device_name(device):
        return device
    if not stable_names:
        return None
    direct = stable_names.get(device)
    if direct is not None:
        return direct
    try:
        return stable_names.get(os.path.realpath(device))
    except OSError:  # pragma: no cover - realpath does not raise for a plain string on POSIX
        return None


def open_failure_causes(error: BaseException) -> list[str]:
    """The likely causes of an open the OS refused, read off its number where the number decides.

    One number has a cause of its own. `EACCES` on a POSIX host is the device
    node's mode refusing this user, which on a Linux bench is the most common
    first-run failure of all: the user is not in the group that owns
    `/dev/ttyACM0`. The comment beside `PORT_BUSY_ERRNOS` keeps that number out
    of the busy set for exactly this reason, and a refusal that then listed a
    second holder among its causes sent the reader hunting for a process that
    does not exist. Read the way `serial_port_busy` reads its own numbers,
    through `raised_errno` and never the message, so a wrapper or a libc in
    another language changes nothing.

    On Windows the same number is the opposite thing: pyserial reports
    `CreateFile` on a port another program holds as errno 13, "Access is
    denied", so there the causes stay the ones the open failure always had,
    with the second holder among them.
    """
    if os.name != "nt" and raised_errno(error, errno.EACCES):
        return [
            "this user may not open the device: on Linux add the user to the group that owns it (dialout on Debian and Ubuntu, uucp on Arch and Fedora) and log in again",
            "a udev rule or the device node's mode denies this user (ls -l on the device shows its owner and group)",
        ]
    return likely_causes("com_port_open_failed")


def likely_causes(error_type: str) -> list[str]:
    return {
        "com_port_open_failed": ["configured COM port device does not exist", "COM port is already open in another program", "USB serial adapter is unplugged or driver is missing"],
        "serial_read_failed": ["COM port was disconnected", "serial driver reported an I/O error", "another process interfered with the port"],
        "serial_write_failed": ["COM port was disconnected", "serial driver write timed out", "target or USB serial adapter stopped responding"],
        "serial_write_incomplete": ["configured write_timeout_s is too short for this payload size and baudrate", "target or USB serial adapter is applying flow control", "COM port was disconnected partway through the write"],
    }.get(error_type, ["inspect the COM port log for details"])
