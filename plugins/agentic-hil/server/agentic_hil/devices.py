"""Devices: what drives the DUT, and what the mutex locks.

The DUT is what a test *examines*; it holds nothing and locks nothing. A device
is what *reaches* it: the debug probe, the serial line, the CAN adapter, and
whatever comes after them. Everything those three have in common lives here
instead of once per backend:

**One identity, derived from hardware.** ``lock_key`` is the name the machine-wide
mutex locks, and it is built from what the config says about the *unit* (a
``resource_id``, a probe serial, a serial device, an adapter and channel), never
from the name of the config entry. Two entries describing one physical unit
therefore produce one key and collapse to one lock, which is the whole point: a
board reachable as ``dut_uart`` and as ``bootloader_uart`` is still one board.
Case follows what the component *is*, not what the host happens to do with it:
opaque hardware ids fold identically everywhere and path-like values fold as
their own filesystem does. See ``types.fold_hardware_id`` and
``types.fold_device_path``, which say why that distinction is load-bearing.

**One mutex.** ``Device.acquire`` / ``DeviceSet.acquire`` are the only way a
device is taken. Backends no longer each reach for the lock in their own shape,
and a run acquires its whole declared set up front, in a fixed order, all or
nothing (see ``DeviceSet.acquire``).

Devices run nothing themselves: a plan step reaches its tool through the test
reactor's step devices, which take the argument that names the config entry
from ``scope_field`` here.
"""
from __future__ import annotations

import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import ClassVar

from agentic_hil.bench import BenchMutex, fold_resource_name, is_physical_resource
from agentic_hil.knowledge import remediation_fields
from agentic_hil.types import (
    AdapterConfig,
    AgenticHILConfig,
    CanBusConfig,
    ComPortConfig,
    DebuggerConfig,
    JsonObject,
    PowerSupplyConfig,
    com_port_carries_hardware_identity,
    com_port_identity_source,
    com_port_is_unbound,
    fold_device_path,
    fold_hardware_id,
)

DEVICE_KINDS = ("debugger", "uart", "can", "power_supply", "adapter")

# Named once so the refusal, the docs and the warning cannot drift apart. This is
# the one identity in this module that is NOT hardware-derived; see
# DebuggerDevice.identity_warning.
UNIDENTIFIED_DEBUGGER_WARNING = (
    "This debugger names no resource_id and no probe_id, so its lock identity falls back to the backend "
    "toolchain rather than to hardware. Two boards driven by the same backend on this machine would share "
    "one lock, and one board reached through two backends would take two. Give the entry a probe_id (or a "
    "resource_id shared by every entry that names this unit) so the lock follows the board."
)

# The same failure one kind down, and the reason it is worse: a debugger without
# hardware identity falls back to a name that at least does not move, while a
# serial port falls back to a name that moves the moment a second adapter is
# attached. Named once for the same reason as above.
VOLATILE_SERIAL_DEVICE_WARNING = (
    "This COM port names no serial_number and no resource_id, so its identity is the kernel name in `device`, "
    "and a kernel name is an enumeration order, not hardware: attaching a second adapter can hand this "
    "entry another board, at which point the lock protects a name rather than a board and nothing refuses "
    "the wrong one. Run `agentic-hil adopt-hardware` to record the port's serial_number (and, on Linux, its "
    "/dev/serial/by-id/... name), or give the entry the resource_id its probe already carries. An adapter "
    "that publishes no serial at all (the cheap CH340 clones) can still name `vid`/`pid`, which refuses at "
    "least a different kind of adapter under this name."
)

# The middle ground the vid/pid keys create: an entry that names a device *type*
# and no unit. Weaker than the two warnings above rather than a variant of them,
# because half the problem is genuinely solved (a CH340 answering to a name
# written for an ST-Link is refused at open), and the other half provably cannot
# be, since two identical adapters publish identical ids.
# What an entry that names a port and no device yet is told about itself. It is
# not the volatile-name warning: that one is about a name that may come to reach
# another board, and this entry has no name to reach anything with.
UNBOUND_SERIAL_DEVICE_WARNING = (
    "This COM port names no device yet, so nothing can be opened on it. The entry exists because the project "
    "declared this port by name, baudrate and permissions before any bench was attached; run `agentic-hil "
    "adopt-hardware` with the board plugged in to fill the device in from the hardware, or set "
    "`com_ports.<name>.device` yourself. `agentic-hil com-ports` lists what this host has."
)

TYPE_ONLY_SERIAL_DEVICE_WARNING = (
    "This COM port is identified by `vid`/`pid` and a kernel name: the type check refuses a different kind of "
    "adapter under this name, but two adapters of the same type are indistinguishable to it, and the lock "
    "still follows the kernel name. That is as far as identity goes for an adapter that publishes no serial "
    "number; if this one does publish one, `agentic-hil adopt-hardware` records it and the entry names a unit."
)


class DeviceError(RuntimeError):
    """A device could not be named, and the result says which name failed."""

    def __init__(self, result: JsonObject):
        super().__init__(str(result.get("summary", "Device could not be resolved.")))
        self.result = result


@dataclass(frozen=True)
class Device:
    """One physical unit that drives the DUT.

    Subclasses supply the identity and the tool vocabulary; the mutex is
    inherited and identical for all of them."""

    kind: ClassVar[str] = "device"
    # The argument name a tool uses to address this device's config entry.
    # None for the debugger: no MCP tool schema carries a probe name, because
    # that surface drives exactly one bound probe.
    scope_field: ClassVar[str | None] = None
    # Tool names this device owns, plus short action aliases onto them.
    tools: ClassVar[frozenset[str]] = frozenset()
    actions: ClassVar[dict[str, str]] = {}

    config_id: str

    @property
    def lock_key(self) -> str:
        raise NotImplementedError

    @property
    def lock_keys(self) -> tuple[str, ...]:
        """Every machine-wide name that must be held to hold this unit.

        ``lock_key`` is the one canonical identity: what a set dedups on and
        what config validation mirrors; a call inside a run is checked against
        ``declared_keys``, which always holds it.
        This is the set the mutex actually takes, and for most devices it is just
        that one key; a `device_busy` refusal names whichever of them collided.
        It is more than one only where a single physical unit answers to two
        names that no other owner can be made to agree on from its own side: a
        debugger known by both an operator ``resource_id`` and a probe serial, so
        that a first `init` in another workspace (which can derive the serial
        from enumeration but not the operator's alias) still collides on the
        serial; an executable-identified debugger, which must also hold the
        legacy ``probe:<path>`` an unupgraded process or a raw caller still takes
        (see ``DebuggerDevice.lock_keys``); and a serial port named by its
        device, which also holds the spelling the host resolves that name to (see
        ``UartDevice.lock_keys``).

        Two of these names come from the host rather than from the file. The
        executable is resolved on the host once, when the configuration loads
        (``config.configured_executable``), and stays fixed from then on. A serial
        port's resolved spelling is the second, and it is read every time it is
        asked for, because the node behind a link is the host's to give and can
        appear after a run began. That name is held and never declared: a run's
        declaration is what every later call is checked against, and a name that
        changes when a board is plugged in would turn the run's own device into
        an undeclared one. ``declared_keys`` is the declared part."""
        return (self.lock_key,)

    @property
    def declared_keys(self) -> tuple[str, ...]:
        """The names a run holding this device declares, and the ones a call
        reaching for it inside a run is checked against.

        Every lock key but one the device reads from the host each time it is
        asked; see ``lock_keys``."""
        return self.lock_keys

    @property
    def identity_source(self) -> str:
        """Which config field the lock key was derived from."""
        raise NotImplementedError

    @property
    def identity_warning(self) -> str | None:
        """Set when this key cannot tell two physical units apart on one machine."""
        return None

    def as_json(self) -> JsonObject:
        payload: JsonObject = {
            "kind": self.kind,
            "id": self.config_id,
            "lock_key": self.lock_key,
            "identity_source": self.identity_source,
        }
        warning = self.identity_warning
        if warning:
            payload["identity_warning"] = warning
        return payload

    # --- the mutex, in one place instead of per backend ------------------

    def acquire(self, bench: BenchMutex, *, wait_s: float = 0.0) -> bool:
        """Take this device machine-wide. True when this call newly took a key.

        Every name in ``lock_keys`` goes into one all-or-nothing acquire, so a
        unit with a second exclusion key is taken whole or not at all: the same
        property ``DeviceSet.acquire`` gives a declared set, here for one device."""
        return bool(bench.acquire(list(self.lock_keys), wait_s=wait_s))

    def release(self, bench: BenchMutex) -> None:
        bench.release(list(self.lock_keys))

    def is_held(self, bench: BenchMutex) -> bool:
        return bench.holds(self.lock_key)

    def holder(self, bench: BenchMutex) -> JsonObject | None:
        """The recorded holder of this device, whoever it is."""
        return bench.holder(self.lock_key)


@dataclass(frozen=True)
class DebuggerDevice(Device):
    """A debug probe.

    Identity prefers the operator-declared ``resource_id`` (the only field that
    can say "these two entries are one unit"), then the probe serial. The
    remaining fallbacks name a toolchain, not a board. See
    ``identity_warning``."""

    kind: ClassVar[str] = "debugger"
    tools: ClassVar[frozenset[str]] = frozenset(
        {
            "debugger_info", "debugger_probes_list", "probe_target", "flash_firmware", "reset_target",
            "debug_start_session", "debug_stop_session", "debug_get_session_status", "debug_set_breakpoint",
            "debug_list_breakpoints", "debug_clear_breakpoints", "debug_continue", "debug_halt",
            "debug_get_stop_reason", "debug_symbol_info", "debug_symbol_value", "debug_dump_symbol_ihex",
        }
    )
    actions: ClassVar[dict[str, str]] = {
        "info": "debugger_info",
        "probes_list": "debugger_probes_list",
        "probe": "probe_target",
        "flash": "flash_firmware",
        "reset": "reset_target",
        "debug_start": "debug_start_session",
        "debug_stop": "debug_stop_session",
        "set_breakpoint": "debug_set_breakpoint",
        "clear_breakpoints": "debug_clear_breakpoints",
        "continue": "debug_continue",
        "halt": "debug_halt",
        "symbol_info": "debug_symbol_info",
        "dump_memory": "debug_dump_symbol_ihex",
    }

    debugger: DebuggerConfig = field(repr=False)

    def _port_device(self) -> UartDevice | None:
        """The serial line an esptool entry reaches its board through, or None.

        An ESP32 has no probe of its own: esptool opens the board's USB-UART
        bridge and talks to the ROM bootloader over it, so the `com_ports` entry
        the debugger names is the one physical unit both halves drive. Its
        identity is therefore the port's, key for key, and not a second one
        derived beside it. Sharing the port's keys is what makes a flash and a
        COM session on that line exclude each other, which they have to: the
        operating system lets only one of them open the device, and esptool
        resets the chip through the same DTR and RTS lines a session holds.

        None for every other backend, and for an esptool entry whose port was
        never resolved: that one falls through to the generic keys below, and
        the backend refuses to drive it before any key matters."""
        if self.debugger.type != "esptool" or self.debugger.com_port is None or self.debugger.com_port_config is None:
            return None
        return UartDevice(config_id=self.debugger.com_port, port=self.debugger.com_port_config)

    @property
    def lock_key(self) -> str:
        port = self._port_device()
        if port is not None:
            return port.lock_key
        if self.debugger.resource_id:
            return f"physical:{fold_hardware_id(self.debugger.resource_id)}"
        if self.debugger.probe_id:
            # A probe serial is an opaque hardware id and never a path: one
            # ST-Link is 0669FF… to STM32CubeProgrammer and 0669ff… to udev, and
            # it is one probe on Windows and on Linux alike.
            return f"probe:{fold_hardware_id(self.debugger.probe_id)}"
        if self.debugger.executable:
            # The fallback that genuinely is a path, and the only component of a
            # debugger key whose case rule belongs to the host. Its own prefix so
            # the fold rule survives a round trip through a bare resource name:
            # `probe:` is now unambiguously a hardware id (a serial or the type
            # fallback) and folds case on every platform, while `probe-exe:` is a
            # host path and folds only where the host does. Sharing `probe:`
            # between the two forced one rule on both, and a hand-written
            # `probe:<SERIAL>` then split from the `probe:<serial>` a configured
            # probe_id locks on POSIX.
            return f"probe-exe:{fold_device_path(self.debugger.executable)}"
        return f"probe:{fold_hardware_id(self.debugger.type)}"

    @property
    def lock_keys(self) -> tuple[str, ...]:
        """The primary key, plus the second name a stranger can still derive.

        ``resource_id`` is the primary key and the one that collapses a probe and
        its virtual COM port onto one lock; it is an operator's own alias, so a
        first `init` in another workspace cannot know it. What that workspace
        *can* derive, from enumerating the attached ST-Link, is the probe serial.
        A debugger that carries both therefore holds both, so the two workspaces
        collide on the serial even though only one of them knows the alias:
        without it a run here holding ``physical:<resource_id>`` and a bootstrap
        read there taking ``probe:<serial>`` would each believe it had the probe.

        The executable fallback holds, besides its own ``probe-exe:`` key, the
        legacy ``probe:<path>`` this key was spelled as before it moved to its own
        prefix. A process still running the old build, or a raw caller handing an
        already-derived name, takes that legacy key; holding it here means an
        upgrade in progress cannot let an old owner and a new one both take the
        one debugger. ``fold_resource_name`` keeps ``probe:<path>`` a host path so
        the two spellings land on one lock.

        An esptool entry holds exactly what its port holds; see ``_port_device``."""
        port = self._port_device()
        if port is not None:
            return port.lock_keys
        if self.debugger.resource_id and self.debugger.probe_id:
            return (self.lock_key, f"probe:{fold_hardware_id(self.debugger.probe_id)}")
        if self.identity_source == "executable" and self.debugger.executable:
            return (self.lock_key, f"probe:{fold_device_path(self.debugger.executable)}")
        return (self.lock_key,)

    @property
    def declared_keys(self) -> tuple[str, ...]:
        # An esptool entry declares what its port declares: the name the host
        # resolves a device link to is held and never declared (`Device.lock_keys`).
        port = self._port_device()
        return port.declared_keys if port is not None else self.lock_keys

    @property
    def identity_source(self) -> str:
        if self._port_device() is not None:
            return "com_port"
        if self.debugger.resource_id:
            return "resource_id"
        if self.debugger.probe_id:
            return "probe_id"
        return "executable" if self.debugger.executable else "type"

    @property
    def identity_warning(self) -> str | None:
        port = self._port_device()
        if port is not None:
            # Whatever the port's own entry says about how well it names its
            # adapter, because that entry is all this debugger is named by.
            return port.identity_warning
        return None if self.identity_source in {"resource_id", "probe_id"} else UNIDENTIFIED_DEBUGGER_WARNING


# The Windows device namespace, in which `\\.\COM7` opens what `COM7` opens.
_WINDOWS_DEVICE_NAMESPACE = "\\\\.\\"


def _host_device_name(device: str) -> str:
    """The spelling the host itself gives a configured serial device name.

    On POSIX an absolute name is resolved through its links, not strictly, so a
    ``/dev/serial/by-id`` or ``/dev/serial/by-path`` link comes out as the kernel
    node it leads to, and a link that is not there yet comes out as itself. A
    relative name, or one of pyserial's URL handlers (``socket://``,
    ``rfc2217://``), is left as written: neither is a path to resolve.

    On Windows the name is folded the way the host folds it and one leading
    ``\\\\.\\`` is dropped, the prefix pyserial itself puts in front of a port
    above COM8. There only the string is looked at, and on neither platform is
    anything asked of the device itself."""
    if os.name == "nt":
        folded = fold_device_path(device)
        return folded[len(_WINDOWS_DEVICE_NAMESPACE) :] if folded.startswith(_WINDOWS_DEVICE_NAMESPACE) else folded
    if not os.path.isabs(device):
        return device
    try:
        return os.path.realpath(device)
    except ValueError:
        # A name the host cannot look up at all (an embedded NUL) has no other
        # spelling to find.
        return device


@dataclass(frozen=True)
class UartDevice(Device):
    """A configured serial line.

    Identity prefers the operator-declared ``resource_id``, then the adapter's
    own USB serial, and falls back to the device name only when the entry says
    nothing about hardware. See ``identity_warning`` for why that fallback is a
    hazard rather than a default."""

    kind: ClassVar[str] = "uart"
    scope_field: ClassVar[str | None] = "port_id"
    tools: ClassVar[frozenset[str]] = frozenset({"com_session_start", "com_session_stop", "com_write", "com_read"})
    actions: ClassVar[dict[str, str]] = {
        "open": "com_session_start",
        "close": "com_session_stop",
        "write": "com_write",
        "read": "com_read",
        "uart_open": "com_session_start",
        "uart_close": "com_session_stop",
        "uart_write": "com_write",
        "uart_read": "com_read",
    }

    port: ComPortConfig = field(repr=False)

    @property
    def lock_key(self) -> str:
        if self.port.resource_id:
            return f"physical:{fold_hardware_id(self.port.resource_id)}"
        if self.port.serial_number:
            # The adapter's USB serial is an opaque hardware id and never a path,
            # exactly like a probe serial: it is one adapter on Windows and on
            # Linux, and it does not move when the enumeration order does.
            #
            # Its own prefix rather than the probe's. One ST-Link is a debug
            # probe and a virtual COM port carrying one serial, and the two are
            # independently usable (flashing while watching the UART is the
            # normal shape of a HIL run), so collapsing `probe:<serial>` and this
            # key on the strength of an equal serial would deadlock every
            # single-board bench. Saying that two entries *are* one unit stays
            # what it has always been: an equal `resource_id`, which folds them
            # both into `physical:`.
            #
            # An adapter exposing two ports under one serial does over-collapse
            # here: two independent lines, one lock. That is the direction this
            # repository already chose for hardware identity (see
            # types.fold_hardware_id): an over-collapse costs concurrency and
            # announces itself as a wait naming its holder, while an
            # under-collapse lets two runs each believe they hold the board.
            return f"com:serial:{fold_hardware_id(self.port.serial_number)}"
        if com_port_is_unbound(self.port):
            # An entry that names no device yet. There is no physical unit to
            # exclude anybody from, and `com:` for every such entry on the host
            # would be one key shared by unrelated benches, so the entry's own
            # name is the key. Nothing can open the port while it is unbound, so
            # this key is never the thing that keeps two owners apart; it exists
            # so that a lock key is always something, and so that a regeneration
            # holding this bench's entries holds a name of its own.
            return f"com:unbound:{fold_hardware_id(self.config_id)}"
        # A serial device is a host path: COM7 and com7 are one port on Windows,
        # /dev/ttyACM0 and /dev/ttyacm0 are two names on Linux.
        return f"com:{fold_device_path(self.port.device)}"

    @property
    def lock_keys(self) -> tuple[str, ...]:
        """The configured key, and beside it the host's own spelling of the port.

        One port answers to several device names: a ``/dev/serial/by-id`` or
        ``/dev/serial/by-path`` link and the kernel node it leads to on POSIX,
        ``\\\\.\\COM7`` and ``COM7`` on Windows. Two owners that configured two of
        them derived two keys, and each opened the one port believing it was its
        own. An entry named by its device therefore also holds ``com:`` plus the
        name ``_host_device_name`` gives it, which every spelling of one port
        shares, so two owners collide there whichever spelling each wrote.

        Read afresh each time and never declared; see ``Device.lock_keys``. An
        entry identified by ``resource_id`` or by its adapter's serial already
        names the hardware, and an unbound entry names no device, so each keeps
        its one key."""
        if self.port.resource_id or self.port.serial_number or com_port_is_unbound(self.port):
            return (self.lock_key,)
        resolved = f"com:{_host_device_name(self.port.device)}"
        return (self.lock_key,) if resolved == self.lock_key else (self.lock_key, resolved)

    @property
    def declared_keys(self) -> tuple[str, ...]:
        # The configured key alone: the resolved spelling is held, not declared.
        return (self.lock_key,)

    @property
    def identity_source(self) -> str:
        """Which key of this entry says which hardware it is.

        Every value is the name of the key (or keys) that carries the identity,
        strongest first, so the answer is something an operator can go and read.
        ``vid_pid`` (or ``vid``/``pid`` alone, when only one is set) is the
        honest name for the type check: it says the entry names a kind of
        adapter and not a unit, which is exactly what those keys are.

        Computed in `types.com_port_identity_source`, because a version 3
        configuration declares this answer in the file and that declaration is
        checked against it at load. One function, so what the file has to say and
        what this reports cannot come apart.

        The exception is an entry with no device, where there is nothing for the
        file to say: both version 3 checks skip it, so `unbound` is reported
        here without becoming a value anybody may declare. Falling through to
        the shared function reported `identity_source: device` beside `device:
        ""`, which names a key that is empty as the thing that identifies the
        port."""
        if com_port_is_unbound(self.port):
            return "unbound"
        return com_port_identity_source(self.port)

    @property
    def identity_warning(self) -> str | None:
        """Set when this entry's identity is a name the host may reassign.

        A ``/dev/serial/by-id/...`` name is exempt: udev builds it out of the
        vendor, the product and the device's own serial, so a lock key derived
        from it already follows the board. Every other device name (``COM7``,
        ``/dev/ttyACM0``) is an enumeration order.

        The key is deliberately *not* rewritten to the hardware behind such a
        name. ``lock_key`` is a pure function of the configuration, asked on hosts
        where nothing is attached; deriving it from what is currently enumerated
        would make one entry's key change as boards come and go, which is a worse
        failure than the one being fixed. What the host says only ever goes
        beside it: ``lock_keys`` adds the name a link resolves to, which can add
        a collision and never removes one, and which does not make a kernel name
        follow the board either, since ``/dev/ttyACM0`` resolves to itself. The
        entry says what it knows, and this says when that is not enough.

        An entry identified by `vid`/`pid` is not silent and not sound either:
        it names a type, the lock still follows the kernel name, and saying so is
        a different sentence rather than the same one. A `serial_number` without
        them is complete and warns about nothing: the serial is the anchor and
        the ids only narrow it."""
        if com_port_is_unbound(self.port):
            # Not a warning about which board a name reaches: this entry has no
            # name yet, so nothing reaches anything. Said plainly rather than
            # dressed as the volatile-name warning, which would tell an operator
            # their port might come to mean another board when it currently
            # means none.
            return UNBOUND_SERIAL_DEVICE_WARNING
        if com_port_carries_hardware_identity(self.port):
            return None
        return TYPE_ONLY_SERIAL_DEVICE_WARNING if self.identity_source != "device" else VOLATILE_SERIAL_DEVICE_WARNING


@dataclass(frozen=True)
class CanDevice(Device):
    """A configured CAN adapter and channel."""

    kind: ClassVar[str] = "can"
    scope_field: ClassVar[str | None] = "bus_id"
    tools: ClassVar[frozenset[str]] = frozenset({"can_session_start", "can_session_stop", "can_send", "can_read"})
    actions: ClassVar[dict[str, str]] = {
        "open": "can_session_start",
        "close": "can_session_stop",
        "send": "can_send",
        "read": "can_read",
        "can_open": "can_session_start",
        "can_close": "can_session_stop",
    }

    bus: CanBusConfig = field(repr=False)
    participant: str | None = None

    @property
    def lock_key(self) -> str:
        bus_key = self._bus_lock_key
        return fold_resource_name(f"{bus_key}#{self.participant}") if self.participant is not None else bus_key

    @property
    def _bus_lock_key(self) -> str:
        if self.bus.resource_id:
            return f"physical:{fold_hardware_id(self.bus.resource_id)}"
        # Neither part is a path. The adapter is a fixed keyword and the channel
        # is the adapter's own name for a port (PCAN_USBBUS1, can0), so both fold
        # the same way wherever the bench runs.
        return f"can:{fold_hardware_id(self.bus.adapter)}:{fold_hardware_id(self.bus.channel)}"

    @property
    def identity_source(self) -> str:
        return "resource_id" if self.bus.resource_id else "channel"


@dataclass(frozen=True)
class PowerSupplyDevice(Device):
    """A configured bench power supply, the unit behind its serial port.

    A supply is locked and declared by its port: the port's entry names the
    hardware (a `resource_id`, which the loader requires of a supply's port), so
    the supply and its port are one unit and take one key. The tools address
    it by `supply_id`."""

    kind: ClassVar[str] = "power_supply"
    scope_field: ClassVar[str | None] = "supply_id"
    tools: ClassVar[frozenset[str]] = frozenset({"power_supply_status", "power_supply_set", "power_supply_output", "power_supply_cycle"})

    supply: PowerSupplyConfig = field(repr=False)
    port: ComPortConfig = field(repr=False)

    @property
    def _port_device(self) -> UartDevice:
        return UartDevice(config_id=self.supply.com_port, port=self.port)

    @property
    def lock_key(self) -> str:
        return self._port_device.lock_key

    @property
    def lock_keys(self) -> tuple[str, ...]:
        return self._port_device.lock_keys

    @property
    def declared_keys(self) -> tuple[str, ...]:
        return self._port_device.declared_keys

    @property
    def identity_source(self) -> str:
        return self._port_device.identity_source

    @property
    def identity_warning(self) -> str | None:
        return self._port_device.identity_warning


@dataclass(frozen=True)
class AdapterDevice(Device):
    """A configured SCPI adapter, the signal source behind its local program.

    Locked by the `resource_id` the loader requires of it. No port and no serial
    could stand in: the program reaches the instrument its own way, and a serial
    is not printed where locks are."""

    kind: ClassVar[str] = "adapter"
    scope_field: ClassVar[str | None] = "adapter_id"
    tools: ClassVar[frozenset[str]] = frozenset(
        {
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
        }
    )

    adapter: AdapterConfig = field(repr=False)

    @property
    def lock_key(self) -> str:
        return f"physical:{fold_hardware_id(self.adapter.resource_id)}"

    @property
    def identity_source(self) -> str:
        return "resource_id"


@dataclass(frozen=True)
class DeviceSet:
    """The devices of one run, in the order they are taken.

    Built once by ``of()``, which fixes the order and collapses entries that name
    the same physical unit. Both properties matter for correctness, not for
    tidiness: without the fixed order two runs with overlapping devices can each
    hold what the other needs next, and without the collapse a run would ask for
    one board twice."""

    devices: tuple[Device, ...] = ()

    @classmethod
    def of(cls, devices: Iterable[Device]) -> DeviceSet:
        unique: dict[str, Device] = {}
        for device in devices:
            # Collapsed on the primary key, which is what the mutex dedups on and
            # is identical for two entries naming one unit. When both carry that
            # key the richer identity is retained: a probe and its virtual COM
            # port share a `resource_id`, but only the probe half also names the
            # serial, and dropping it would leave the collapsed unit locking one
            # name where its two entries between them name two. A
            # tie keeps the one named first.
            current = unique.get(device.lock_key)
            if current is None or len(device.lock_keys) > len(current.lock_keys):
                unique[device.lock_key] = device
        return cls(tuple(unique[key] for key in sorted(unique)))

    def __bool__(self) -> bool:
        return bool(self.devices)

    def __len__(self) -> int:
        return len(self.devices)

    def __iter__(self):
        return iter(self.devices)

    @property
    def lock_keys(self) -> list[str]:
        """Sorted and deduplicated, which is the acquisition order.

        The union of every member's own ``lock_keys``, not one key per member: a
        device that names a second physical id contributes it here so the whole
        set is taken under it too, and two members that share a key (a collapsed
        composite unit) still produce it once."""
        return sorted({key for device in self.devices for key in device.lock_keys})

    def acquire(self, bench: BenchMutex, *, wait_s: float = 0.0, stop_requested: Callable[[], bool] | None = None) -> list[str]:
        """Hold every device in this set, or hold none of them.

        The whole set goes into one ``BenchMutex.acquire`` on purpose. That is
        where the mechanism lives: it walks the keys in sorted order under one
        deadline and unwinds everything it already took when one of them is busy.
        Taking them here one device at a time would rebuild both, worse, and a
        partially acquired set is exactly what must never escape.
        ``stop_requested`` is handed through unchanged: a wait it ends is ended
        by the mutex, with the same unwind.

        Returns every name it holds the set under, asked once. A UART's resolved
        spelling is the host's and can change between two askings, so a caller
        gives back this list rather than asking ``lock_keys`` again."""
        self.require_lockable()
        held = self.lock_keys
        bench.acquire(held, wait_s=wait_s, stop_requested=stop_requested)
        return held

    def unlockable_keys(self) -> list[str]:
        """Keys the machine-wide mutex would ignore rather than lock.

        BenchMutex locks physical resource names and silently passes over the
        rest, which is right for the host-wide probe enumeration and
        catastrophic for a device: the run would believe it held a board it
        never took. Always empty for the three shipped kinds; this exists so a
        fourth cannot introduce the gap quietly."""
        return [key for key in self.lock_keys if not is_device_lock_key(key)]

    def require_lockable(self) -> None:
        unlockable = self.unlockable_keys()
        if unlockable:
            raise DeviceError(
                {
                    "ok": False,
                    "error_type": "coordination_state_invalid",
                    "summary": "A declared device produced a lock key the machine-wide mutex does not lock; the run would have believed it held a board it never took.",
                    "unlockable_lock_keys": unlockable,
                    "side_effect_committed": False,
                    "retry_safe": False,
                }
            )

    def release(self, bench: BenchMutex) -> None:
        bench.release(self.lock_keys)

    def as_json(self) -> list[JsonObject]:
        return [device.as_json() for device in self.devices]

    def warnings(self) -> list[str]:
        return sorted({warning for device in self.devices if (warning := device.identity_warning)})


def debugger_device(config: AgenticHILConfig, debugger_id: str | None = None) -> DebuggerDevice:
    """The probe a call means: the one named, the one bound, or the only one.

    With several configured and none named there is no board this could mean, and
    picking one is how the wrong board gets flashed."""
    name = debugger_id or config.debugger_id or (next(iter(config.debuggers)) if len(config.debuggers) == 1 else None)
    if name is None or name not in config.debuggers:
        raise DeviceError(
            {
                "ok": False,
                "error_type": "invalid_argument" if name is None else "unknown_device",
                "summary": (
                    "No debugger is named and the project does not configure exactly one, so this run cannot say which probe it means."
                    if name is None
                    else f"The authoritative config declares no debugger named '{name}'."
                ),
                "configured_debuggers": sorted(config.debuggers),
                "side_effect_committed": False,
                "retry_safe": False,
                **(remediation_fields("unknown_device") if name is not None else {}),
            }
        )
    return DebuggerDevice(config_id=name, debugger=config.debuggers[name])


def uart_device(config: AgenticHILConfig, port_id: str) -> UartDevice:
    port = config.com_ports.get(port_id)
    if port is None:
        raise DeviceError(_unknown_device("uart", port_id, sorted(config.com_ports)))
    return UartDevice(config_id=port_id, port=port)


def can_device(config: AgenticHILConfig, bus_id: str, participant: str | None = None) -> CanDevice:
    bus = config.can_buses.get(bus_id)
    if bus is None:
        raise DeviceError(_unknown_device("can", bus_id, sorted(config.can_buses)))
    if participant is not None and participant not in bus.shares:
        raise DeviceError({"ok": False, "error_type": "can_participant_not_configured", "summary": "The authoritative config declares no such participant view on this CAN bus.", "bus_id": bus_id, "participant": participant, "configured_participants": sorted(bus.shares), "side_effect_committed": False, "retry_safe": False})
    return CanDevice(config_id=bus_id, bus=bus, participant=participant)


def power_supply_device(config: AgenticHILConfig, supply_id: str) -> PowerSupplyDevice:
    supplies = config.power_supplies
    supply = supplies.get(supply_id)
    if supply is None:
        raise DeviceError(_unknown_device("power_supply", supply_id, sorted(supplies)))
    return PowerSupplyDevice(config_id=supply_id, supply=supply, port=config.com_ports[supply.com_port])


def adapter_device(config: AgenticHILConfig, adapter_id: str) -> AdapterDevice:
    adapter = config.adapters.get(adapter_id)
    if adapter is None:
        raise DeviceError(_unknown_device("adapter", adapter_id, sorted(config.adapters)))
    return AdapterDevice(config_id=adapter_id, adapter=adapter)


def _unknown_device(kind: str, name: str, configured: list[str]) -> JsonObject:
    return {
        "ok": False,
        "error_type": "unknown_device",
        "summary": f"The authoritative config declares no {kind} device named '{name}'.",
        "kind": kind,
        "id": name,
        "configured_devices": configured,
        "side_effect_committed": False,
        "retry_safe": False,
        **remediation_fields("unknown_device"),
    }


def config_devices(config: AgenticHILConfig) -> DeviceSet:
    """Every device the authoritative config declares.

    The DUT (``target``) is deliberately absent: it is what the devices drive,
    not something that drives, so it has nothing to lock."""
    devices: list[Device] = [DebuggerDevice(config_id=name, debugger=entry) for name, entry in config.debuggers.items()]
    devices += [UartDevice(config_id=name, port=entry) for name, entry in config.com_ports.items()]
    devices += [CanDevice(config_id=name, bus=entry) for name, entry in config.can_buses.items()]
    devices += [AdapterDevice(config_id=name, adapter=entry) for name, entry in config.adapters.items()]
    return DeviceSet.of(devices)


def resolve_device(config: AgenticHILConfig, selector: object) -> Device:
    """One device from a caller-supplied ``{"kind": ..., "id": ...}``."""
    if not isinstance(selector, dict):
        raise DeviceError(
            {
                "ok": False,
                "error_type": "invalid_argument",
                "summary": "A device selector must be an object naming a kind and an id.",
                "value": selector,
                "device_kinds": list(DEVICE_KINDS),
                "side_effect_committed": False,
                "retry_safe": False,
            }
        )
    kind = selector.get("kind")
    name = selector.get("id")
    participant = selector.get("participant")
    if participant is not None and (kind != "can" or not isinstance(participant, str) or not participant):
        raise DeviceError({"ok": False, "error_type": "invalid_argument", "summary": "participant is a non-empty selector available only for named CAN share views.", "kind": kind, "participant": participant, "side_effect_committed": False, "retry_safe": False})
    if kind == "debugger":
        # The only kind whose id may be omitted, and only when the project
        # configures exactly one probe; debugger_device says so when it cannot.
        return debugger_device(config, str(name) if name is not None else None)
    if kind in {"uart", "can", "power_supply", "adapter"}:
        if name is None:
            configured = {
                "uart": sorted(config.com_ports),
                "can": sorted(config.can_buses),
                "power_supply": sorted(config.power_supplies),
                "adapter": sorted(config.adapters),
            }[kind]
            raise DeviceError(
                {
                    "ok": False,
                    "error_type": "invalid_argument",
                    "summary": f"A {kind} device must be named by the id of its config entry; only a debugger may be left unnamed, and only with one configured.",
                    "kind": kind,
                    "configured_devices": configured,
                    "side_effect_committed": False,
                    "retry_safe": False,
                }
            )
        if kind == "power_supply":
            return power_supply_device(config, str(name))
        if kind == "adapter":
            return adapter_device(config, str(name))
        if kind == "can" and str(name) in config.can_buses and config.can_buses[str(name)].shares and participant is None:
            raise DeviceError({"ok": False, "error_type": "can_participant_required", "summary": "A shared CAN bus run selector must name the participant view it declares.", "bus_id": str(name), "configured_participants": sorted(config.can_buses[str(name)].shares), "side_effect_committed": False, "retry_safe": False})
        return uart_device(config, str(name)) if kind == "uart" else can_device(config, str(name), str(selector["participant"]) if selector.get("participant") is not None else None)
    raise DeviceError(
        {
            "ok": False,
            "error_type": "invalid_argument",
            "summary": f"'{kind}' is not a device kind. The DUT is not a device: it is what the devices drive.",
            "kind": kind,
            "device_kinds": list(DEVICE_KINDS),
            "side_effect_committed": False,
            "retry_safe": False,
        }
    )


def resolve_devices(config: AgenticHILConfig, selectors: object) -> DeviceSet:
    """Every named device, resolved before anything is locked.

    Resolution is complete before acquisition begins on purpose: a run whose
    third selector names nothing must fail without ever having held the first
    two."""
    if not isinstance(selectors, (list, tuple)):
        raise DeviceError(
            {
                "ok": False,
                "error_type": "invalid_argument",
                "summary": "A run declares its devices as a list of selectors.",
                "value": selectors,
                "side_effect_committed": False,
                "retry_safe": False,
            }
        )
    return DeviceSet.of([resolve_device(config, selector) for selector in selectors])


def lock_keys(resources: Iterable[object]) -> list[str]:
    """Lock keys from a mix of devices and already-derived resource names.

    A name is folded on the way through. A device's key arrives normalised
    because ``lock_key`` built it that way; a name arrives however its caller
    spelled it, and the two have to be the same key or they are two locks on one
    board. Folding here rather than only in ``BenchMutex`` is deliberate: the
    coordinator's own per-resource lock files, its lease records and its
    declared-device check are all built from this list, and a run that declared
    a device under one spelling must recognise it under the other."""
    keys: list[str] = []
    for item in resources:
        if isinstance(item, Device):
            # Every exclusion name the device carries, not only its primary key,
            # so a lease taken on a device holds the same second id a run holding
            # the same device does.
            keys.extend(item.lock_keys)
        elif isinstance(item, str):
            keys.append(fold_resource_name(item))
    return keys


def declared_keys(resources: Iterable[object]) -> list[str]:
    """What a run declares, from the same mix ``lock_keys`` takes.

    Each device's ``declared_keys`` rather than every lock key it holds, so a
    name the device reads from the host is held without being declared. A name
    is folded exactly as ``lock_keys`` folds it."""
    keys: list[str] = []
    for item in resources:
        if isinstance(item, Device):
            keys.extend(item.declared_keys)
        elif isinstance(item, str):
            keys.append(fold_resource_name(item))
    return keys


def is_device_lock_key(key: str) -> bool:
    """Whether a name locks a physical unit rather than a project or a host."""
    return is_physical_resource(key)
