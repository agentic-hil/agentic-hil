from __future__ import annotations

import math
import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

import yaml

from agentic_hil import __version__, defmt
from agentic_hil.adopt import (
    PROJECT_CONFIG_ADOPT,
    configured_device_resources,
    configured_probe_resource,
    discover_under_hardware_lease,
    is_unset,
    project_config_adopt_hardware,
)
from agentic_hil.artifacts import ArtifactManager
from agentic_hil.backends.common import failure_text_lines
from agentic_hil.backends.openocd import OpenOCDBackend, openocd_probe_reenumerating_line
from agentic_hil.bench import BenchMutex, DeviceBusyError, resource_digest, validated_wait
from agentic_hil.bootstrap import (
    DEFAULT_PROJECT_PROFILE,
    PROBE_NAMED_BY_CALLER,
    PROBE_NAMED_BY_CONFIGURATION,
    apply_discovery_to_template,
    bound_off_incomplete_inventory,
    discover_attached_hardware,
    enumerate_attached_probes,
)
from agentic_hil.can import CanBusService
from agentic_hil.comports import ComPortService, DefmtStream
from agentic_hil.config import (
    CONFIG_ENV,
    DEFAULT_CONFIG_TEMPLATE,
    GENERATED_WRITE_PERMISSIONS,
    ConfigError,
    authoritative_config_target,
    bind_debugger,
    carry_over_permissions,
    generated_permissions,
    grant_every_permission,
    load_authoritative_config,
    permission_summary,
    provisionable_state_root,
    secure_atomic_write_text,
    secure_optional_read_text,
    secure_remove_file,
    secure_user_file_lock,
    write_generated_config,
)
from agentic_hil.configreload import PROJECT_CONFIG_RELOAD, reload_description
from agentic_hil.configstate import config_status, copy_pending_description_restarts, with_config_status
from agentic_hil.configwrite import (
    NOT_STARTED,
    PROJECT_CONFIG_DESCRIBE,
    PROJECT_CONFIG_SET,
    permission_surface,
    project_config_describe,
    project_config_set,
)
from agentic_hil.contracts import MCP_TOOL_NAMES, MCP_TOOLS, invalid_argument, validate_tool_arguments
from agentic_hil.coordination import (
    ATTESTATION_NO_CONTACT_CLASS,
    ATTESTATION_OPERATOR_VIA_AGENT,
    ATTESTATION_RECOVERY_ACTION,
    DEBUGGER_DISCOVERY_RESOURCE,
    DEBUGGER_READONLY_RESULT_REASON,
    DEBUGGER_READONLY_TARGET_STATE_REASON,
    NOT_STANDING_NEXT_STEP,
    RECOVERY_ACTION_REASONS,
    RECOVERY_ACTION_VIA,
    RECOVERY_ACTOR_AGENT,
    RETRYABLE_CLEANUP_REASONS,
    CoordinationError,
    HardwareCoordinator,
    HardwareLease,
    RecoveryHold,
    debugger_effect_devices,
    debugger_effect_resources,
    nothing_standing_result,
)
from agentic_hil.debugger import DebuggerBackend, create_debugger_backend
from agentic_hil.devices import (
    Device,
    DeviceError,
    can_device,
    debugger_device,
    power_supply_device,
    resolve_devices,
    uart_device,
)
from agentic_hil.knowledge import (
    AUDIT_BROKEN_SCOPE,
    ERROR_CATALOGUE,
    FLASH_CAPTURE_SCOPE,
    RECOVERY_PHYSICAL_CHECK_ERROR,
    UNBOUND_DEBUGGER_SCOPE,
    UNNAMED_PROBE_SCOPE,
    attach_quarantine_guidance,
    exclusive_permission_fields,
    exclusive_permission_summary,
    permission_denied_next_step,
    permission_denied_summary,
    permission_key,
    quarantine_reason_details,
    recovery_operator_command,
    remediation_fields,
)
from agentic_hil.power_supply import POWER_SUPPLY_WRITE_TOOLS, PowerSupplyService, supply_secrets
from agentic_hil.process import cleanup_registered_processes, managed_process_owner
from agentic_hil.provisional import cleanup_provisional_handles
from agentic_hil.redact import redact_values
from agentic_hil.report import (
    CONTACT_MARKER_KEY,
    CONTACT_MARKER_SOURCE_KEY,
    attach_canonical_audit_evidence,
    audit_error_detail,
    audit_unavailable,
    claim_auto_recover_default_warning,
    ensure_audit_ready,
    failed_success_check,
    merge_audit_status,
    overall_success,
    read_last_report,
    report_write_failed,
    write_report,
)
from agentic_hil.runlifecycle import request_run_stop, run_status
from agentic_hil.types import AgenticHILConfig, DebuggerPermissions, JsonObject, fold_hardware_id
from agentic_hil.upgrade import SERVER_UPGRADE, server_upgrade, upgrade_through_plugin_update


def _backend_kind(config: AgenticHILConfig | None) -> str | None:
    """Which backend class a configuration calls for, or None for no probe.

    The one thing `DebuggerBackend.reconfigure` cannot fix. Every backend keeps
    its own config, so this reads the same answer off an object as off a
    configuration and the two are compared without a second attribute to keep in
    step."""
    debugger = getattr(config, "debugger", None)
    return debugger.type if debugger is not None else None


# Why a recovery action's result was not a success, one clause per check
# `overall_success` folds together, written to be read into a sentence about the
# action that produced it. The `ok` check is deliberately absent: it is the only
# one that says the action itself did not report success, and each recovery
# action words that in its own terms. Every other entry is a fact about the
# *result* of an action the bench did carry out, and describing those in the
# words of the first is what told an operator that a target this recovery had
# just driven into halt, with `Core halted` in the log it wrote, had never
# confirmed the halt (#389).
RECOVERY_CHECK_CLAUSES: dict[str, str] = {
    "target_ok": "the result reports that the target itself failed",
    "audit_ok": "the result could not be written to the audit record",
    "cleanup_ok": "the cleanup behind it did not confirm",
    "cleanup_required": "the result still asks for cleanup",
    "quarantined": "the result came back quarantined",
    "lease_state": "the hardware lease behind it did not come back usable",
    "side_effect_status": "what it did to the target is not established",
    "hardware_state": "the state it left the target in is not established",
}


def recovery_check_clause(check: str) -> str:
    """The clause naming what a recovery action's result failed on.

    A fallback rather than a lookup that raises, because the table this reads
    against is `SUCCESS_CHECKS` and that table can grow: a check with no
    sentence yet must still be named in the verdict rather than turn a recovery
    into a crash. `test_every_success_check_has_a_recovery_clause` holds the two
    tables together, so the fallback stays a safety net rather than the thing an
    operator reads."""
    return RECOVERY_CHECK_CLAUSES.get(check, f"the result failed its {check} check")


# The waits between the recovery's attempts at a reset into halt that OpenOCD
# refused while the in-circuit debugger was still re-enumerating (#621): ten
# seconds in all, six attempts. Only the reset is tried again, never anything
# that writes flash, and only on the two lines
# `openocd_probe_reenumerating_line` names.
RECOVERY_RESET_RETRY_DELAYS_S = (0.5, 1.0, 2.0, 3.0, 3.5)


def recovery_reset_halt(backend: DebuggerBackend) -> JsonObject:
    """The recovery's reset into halt on `backend`.

    OpenOCD's runs one reset into halt ahead of it, which reaches the target again
    when a killed flash left the in-circuit debugger unable to (#621,
    `OPENOCD_RECONNECTING_RESET`); every other backend gets its plain
    `reset_target("halt")`."""
    if isinstance(backend, OpenOCDBackend):
        with backend.recovery_reset():
            return backend.reset_target("halt")
    return backend.reset_target("halt")


def probe_resets_target(config: AgenticHILConfig | None) -> bool:
    """Whether `probe_target` on the entry ``config`` binds resets the target to read it.

    Only esptool's does. It reaches an ESP32 through the chip's ROM bootloader
    alone, and gets there through the board's auto-reset circuit
    (`--before=default-reset`), so every probe is a reset that needs
    `allow_reset` and starts the application again unless the chip was held in
    its bootloader. OpenOCD `init; targets`, pyOCD `status` and the
    STM32CubeProgrammer CLI `mode=HOTPLUG` connect without one, which is what
    makes their re-read a read-only predicate for the recovery."""
    return _backend_kind(config) == "esptool"


def recovery_reset_retry_sleep(seconds: float) -> None:
    time.sleep(seconds)


def backend_error_line(result: JsonObject) -> str | None:
    """The backend's own line a failed action stopped on, or None when it wrote none.

    The probe's re-enumeration line when the result carries one, else the first
    line of the capture that reports an error, else the first that reports a
    failure: a debugger tool stops at the first command that fails, so the lines
    after it follow from it, and a warning ahead of it (OpenOCD's `Warn : target
    ... examination failed`, recorded on the bench right after a killed flash)
    is not what the call failed on."""
    reenumerating = openocd_probe_reenumerating_line(result)
    if reenumerating is not None:
        return reenumerating
    output = result.get("programmer_output")
    if not isinstance(output, dict):
        return None
    lines = [line.strip() for line in failure_text_lines(f"{output.get('stdout') or ''}\n{output.get('stderr') or ''}")]
    errors = [line for line in lines if line.lower().startswith("error")]
    if errors:
        return errors[0]
    return lines[0] if lines else None


class PlanDefmtProvenance:
    """Confirmed ELF artifacts on the probes used by one plan."""

    def __init__(self, com_ports: ComPortService) -> None:
        self.com_ports = com_ports
        self._by_debugger: dict[str, JsonObject] = {}

    def remember(self, debugger_id: str | None, artifact: JsonObject | None) -> None:
        if debugger_id is None:
            return
        if artifact is None:
            self._by_debugger.pop(debugger_id, None)
        else:
            self._by_debugger[debugger_id] = artifact

    def resolve(self) -> tuple[JsonObject | None, bool]:
        """Return the sole confirmed ELF, or report conflicting identities."""
        distinct = {
            identity: artifact
            for artifact in self._by_debugger.values()
            if (identity := elf_identity(artifact)) is not None
        }
        if len(distinct) == 1:
            return next(iter(distinct.values())), False
        return None, len(distinct) > 1


class AgenticHILToolService:
    def __init__(
        self,
        config: AgenticHILConfig,
        backend: DebuggerBackend | None = None,
        artifacts: ArtifactManager | None = None,
        com_ports: ComPortService | None = None,
        can_buses: CanBusService | None = None,
        coordinator: HardwareCoordinator | None = None,
        frontend: str = "python",
        *,
        plan_defmt: PlanDefmtProvenance | None = None,
        claude_code_plugin: bool = False,
    ):
        self.config = config
        # Whether the Claude Code plugin started this server. `server_upgrade` answers that the
        # plugin's bundled copy changes only with a plugin update, and installs nothing.
        self._claude_code_plugin = claude_code_plugin
        self.coordinator = coordinator or HardwareCoordinator(config, frontend)
        # An injected coordinator (e.g. a per-device multi-board service sharing
        # the base coordinator) is NOT owned here: this service must not close it
        # or run its owner-scoped process/handle cleanup on teardown.
        self._owns_coordinator = coordinator is None
        self.backend = backend or create_debugger_backend(self.config)
        # Which backend class drives this bench is decided by `debuggers.<n>.type`
        # and by whether a probe is bound at all, so a description reload can
        # invalidate the *object* and not only its config: a bench that
        # configured no debugger and now configures one holds an
        # UnboundDebuggerBackend that no `reconfigure` can turn into an OpenOCD
        # one. That rebuild is only ours to make when we built the backend: an
        # injected one belongs to its caller.
        self._owns_backend = backend is None
        self.artifacts = artifacts or ArtifactManager(self.config)
        self.com_ports = com_ports or ComPortService(self.config, self.coordinator)
        self.can_buses = can_buses or CanBusService(self.config, self.coordinator)
        # The supply tools see this server's own sessions through these two
        # read-only views, so a write on a board one of them holds is refused
        # naming that session instead of meeting it at the lease.
        self.power_supplies = PowerSupplyService(
            self.config,
            self.coordinator,
            com_sessions=lambda: {port_id: list(getattr(session.lease, "resources", ())) for port_id, session in getattr(self.com_ports, "sessions", {}).items()},
            debug_session=lambda: list(self._debug_lease.resources) if self._debug_lease is not None else [],
        )
        self._debug_artifact: JsonObject | None = None
        # The last ELF this service put on the target, kept so a backend with no
        # debug session of its own can still resolve a symbol against the image
        # the board is actually running. Only a confirmed flash writes it, and
        # only of a .elf: a .hex or .bin carries no symbol table, and an
        # unconfirmed flash is exactly the case where nobody knows what is on
        # the board. It is a fact about this bench, not an artifact handle:
        # nothing is staged or held open by it.
        self._symbol_elf: JsonObject | None = None
        self._plan_defmt = plan_defmt
        self._debug_lease: HardwareLease | None = None
        # A one-shot lease that quarantined has no session handle to reach it
        # again. Without this the lease stays registered and unreachable for the
        # rest of the process lifetime, so even a retryable incident could only
        # ever be cleared by an operator running `agentic-hil recover`.
        self._quarantined_lease: HardwareLease | None = None
        self._machine_recovery_incident: str | None = None
        self._machine_recovery_attempts = 0
        # Whether the last `_attempt_machine_recovery` drove a predicate (a reset
        # or a probe reached the backend), as opposed to returning at a guard
        # because the incident was never machine-recoverable. The refusal an
        # agent reads says `auto_recovery_attempted` only when this is true: the
        # agent is told to stop retrying on that field, and it has to mean that
        # the machine did try, not that a gate was in the way.
        self._machine_recovery_ran = False
        # What a `flash_firmware` capture's own COM session answered, from its
        # open to its stop, kept for the length of one call. The debugger lease
        # writes its own status over the flash result's lease fields, so the
        # session's are merged back in once that lease is settled; see
        # `_flash_with_capture`.
        self._capture_state: JsonObject | None = None
        self._lifecycle_lock = threading.RLock()
        self._dispatch_local = threading.local()
        self._state = "open"
        self._dispatch_depth = 0

    @property
    def _dispatch_depth(self) -> int:
        return int(getattr(self._dispatch_local, "depth", 0))

    @_dispatch_depth.setter
    def _dispatch_depth(self, value: int) -> None:
        self._dispatch_local.depth = value

    @property
    def debugger_permissions(self) -> DebuggerPermissions:
        """The bound probe's grants, or nothing at all.

        An unbound config has no board to authorize, and _call_unlocked refuses
        those calls with the name it needs before any of these gates run; the
        deny-all fallback only keeps a direct method call from reading grants
        off a probe that was never selected."""
        return self.config.debugger.permissions if self.config.debugger is not None else DebuggerPermissions()

    def debugger_permission_key(self, key: str) -> str:
        """The bound probe's grant, in the spelling the file and `grant` use.

        Built from the bound entry's own name rather than from a template, so a
        multi-probe bench names the entry the refusal is actually about (#443).
        """
        return permission_key("debuggers", self.config.debugger_id, key)

    def debugger_info(self) -> JsonObject:
        """Which debugger backend this server drives, and which file said so.

        The configuration is named in every case, including the two refusals.
        This is the answer an operator compares against `agentic-hil doctor`, and
        the two came apart silently once already: `doctor` read the file and said
        `pyocd` while this said `stlink` out of the version loaded at startup,
        with nothing anywhere to say which was which.

        The file is sampled after the backend has answered, never before.
        `backend.info()` runs a version subprocess and is allowed seconds; a
        status taken before it would report an edit made during that window as
        `unchanged`, which is the one answer this block exists to stop being
        given by accident."""
        if self.config.debugger is None:
            result = unbound_debugger_error("debugger_info", self.config)
        elif not self.config.probe_allowed():
            result = tool_error("debugger_info", "permission_denied", "Debugger execution is disabled by the authoritative config.", self.debugger_permission_key("allow_probe"))
        else:
            result = self.backend.info()
        return with_config_status(result, config_status(self.config), prominent=True)

    def debugger_probes_list(self) -> JsonObject:
        if self._dispatch_depth == 0:
            return self.call("debugger_probes_list")
        if not self._probe_listing_allowed():
            return tool_error("debugger_probes_list", "permission_denied", "Debugger probe discovery is disabled by the authoritative config.", self.debugger_permission_key("allow_probe"))
        result = self.backend.list_probes()
        if result.get("cleanup_required") is not True and result.get("side_effect_status") not in {"unknown", "partial"}:
            result = {**result, "side_effect_committed": False, "side_effect_status": "not_started", "retry_safe": True}
        return result

    def _probe_listing_allowed(self) -> bool:
        if _backend_kind(self.config) == "picotool":
            return any(entry.type == "picotool" and self.config.probe_allowed(entry) for entry in self.config.debuggers.values())
        return self.config.probe_allowed()

    def probe_target(self) -> JsonObject:
        if self._dispatch_depth == 0:
            return self.call("probe_target")
        return self.backend.probe_target()

    def flash_firmware(self, payload: JsonObject | None = None) -> JsonObject:
        if self._dispatch_depth == 0:
            return self.call("flash_firmware", payload)
        payload = payload or {}
        if not self.debugger_permissions.allow_flash:
            return tool_error("flash_firmware", "permission_denied", "Flashing is disabled by the authoritative config.", self.debugger_permission_key("allow_flash"))
        # The two grants flashing is interlocked against refuse here, before the
        # probe is leased and before a capture opens its port, as allow_flash
        # does and as `debug_start_session` refuses them: a refusal that needs
        # no board leaves no report, whichever permission gave it (#679). The
        # backends keep their own check behind this one.
        for blocking in ("allow_raw_debugger_commands", "allow_mass_erase"):
            if getattr(self.debugger_permissions, blocking):
                return {"ok": False, "tool": "flash_firmware", "error_type": "permission_denied", "summary": exclusive_permission_summary("Flashing", blocking, self.config.debugger_id), **exclusive_permission_fields(blocking, self.config.debugger_id)}
        image_path = payload.get("image_path")
        artifact_id = payload.get("artifact_id")
        if bool(image_path) == bool(artifact_id):
            return tool_error("flash_firmware", "invalid_argument", "Provide exactly one of image_path or artifact_id.")
        reset_after_flash = payload.get("reset_after_flash", False)
        if not isinstance(reset_after_flash, bool):
            return tool_error("flash_firmware", "invalid_argument", "reset_after_flash must be a boolean.")
        if reset_after_flash and not self.debugger_permissions.allow_reset:
            return tool_error("flash_firmware", "permission_denied", "Post-flash reset is disabled by the authoritative config.", self.debugger_permission_key("allow_reset"))
        checked = None if payload.get("capture") is None else self._capture_check(payload["capture"], reset_after_flash)
        if checked is not None and not checked["ok"]:
            return checked
        decoding = checked is not None and payload["capture"].get("defmt") is True
        # The bytes are asked for only by a decoding capture, so every other
        # flash calls the policy exactly as it always has.
        kept: JsonObject = {"keep_bytes": True} if decoding else {}
        validation = self.artifacts.validate_local_path(str(image_path), **kept) if image_path else self.artifacts.resolve_artifact_id(str(artifact_id), **kept)
        if not validation["ok"]:
            return validation
        image_bytes = validation.pop("data", None)
        if checked is not None and decoding:
            # The table is read out of the bytes the policy just validated, and
            # refused before anything is staged, the port opened or the board
            # flashed. Staging then copies only bytes with this same digest.
            resolved = self._defmt_binding(True, "flash_firmware", {"artifact": validation["artifact"], "data": image_bytes})
            if not resolved["ok"]:
                return resolved
            checked = {**checked, "defmt": resolved["stream"]}
        staged = self.artifacts.stage_for_backend(validation["artifact"], "flash_firmware")
        if not staged["ok"]:
            return staged
        try:
            result = self.backend.flash_firmware(staged["artifact"], reset_after_flash) if checked is None else self._flash_capturing(staged["artifact"], checked)
        except BaseException:
            # A backend that raised may have contacted or partly written the
            # target, so the ELF this bench remembered no longer provably
            # describes the image on the board. `_remember_symbol_elf` runs only
            # on a returned result and is never reached here, so drop the source
            # explicitly before the failure propagates: the coordination wrapper
            # reports the effect as unknown, and a later ST-Link dump must not
            # resolve a symbol against a build a failed flash may have replaced.
            # Only a returned result that proves the flash never started keeps the
            # old source (see `_remember_symbol_elf`).
            self._symbol_elf = None
            self._reprove_defmt_sessions()
            raise
        finally:
            self.artifacts.release_stage(staged["artifact"])
        self._remember_symbol_elf(validation["artifact"], result)
        if checked is not None and isinstance(checked.get("defmt"), DefmtStream):
            self._prove_capture(checked["defmt"])
        return result if checked is None else self._capture_result(result)

    def _remember_symbol_elf(self, artifact: JsonObject, result: JsonObject) -> None:
        """Record the flashed ELF as this bench's symbol source, or drop it.

        A confirmed flash decides what the target runs, so it decides the symbol
        source outright: an ELF becomes it, and a `.hex`/`.bin` carries no
        symbols, so whatever ELF this bench remembered no longer describes the
        image on the board and is dropped rather than left to answer for a build
        that is no longer there.

        An unconfirmed flash may have written part of a new image. Only a flash
        that provably never reached the target (`side_effect_status` still
        `not_started`) leaves the remembered ELF proven; anything else (an
        unknown or partial hardware effect) drops it rather than resolve a
        symbol against an image the board may no longer be running.

        "Confirmed" is `overall_success`, the documented predicate, and not `ok`
        on its own. A result may carry `ok: true` and still fail one of the other
        markers, and such a result proves nothing about the image on the board:
        one of them was a probe listing a pyOCD flash never got past, still
        wearing the `ok: true` of the enumeration that succeeded, which made an
        ELF the board never received this bench's proven symbol source, which is
        the exact outcome the paragraph above exists to prevent. Where such a
        result does prove the flash never started, the third branch keeps the
        source the board is still running; where it does not, the image is
        unproven and the source is dropped.

        The pre-staging artifact is kept, not the staged copy: staging is
        released as soon as the backend returns, while this path stays readable
        for as long as the file does. Its digest is kept with it and revalidated
        at dump time, so a rebuild that replaces the file cannot be read while
        the result still claims the flashed image's bytes."""
        if overall_success(result):
            self._symbol_elf = artifact if Path(str(artifact["resolved_path"])).suffix.lower() == ".elf" else None
        elif result.get("side_effect_status") != "not_started":
            self._symbol_elf = None
        # The same fact decides what a defmt session may claim: an open session
        # is proven exactly while its ELF is this confirmed programming.
        self._reprove_defmt_sessions()

    def share_plan_defmt(self) -> PlanDefmtProvenance:
        """Share the base UART's provenance when the plan first uses another probe."""
        if self._plan_defmt is None:
            self._plan_defmt = PlanDefmtProvenance(self.com_ports)
            self._plan_defmt.remember(self.config.debugger_id, self._symbol_elf)
        return self._plan_defmt

    def _confirmed_uart_elf(self) -> tuple[JsonObject | None, bool]:
        if self._plan_defmt is not None and self.com_ports is self._plan_defmt.com_ports:
            return self._plan_defmt.resolve()
        return self._symbol_elf, False

    def _reprove_defmt_sessions(self) -> None:
        """Tell the COM service's decoding sessions what the confirmed programming now is.

        A COM service injected by a caller that predates defmt decoding has no
        decoding sessions to tell, and is left alone."""
        if self._plan_defmt is not None:
            self._plan_defmt.remember(self.config.debugger_id, self._symbol_elf)
            if self.com_ports is not self._plan_defmt.com_ports:
                artifact, _ = self._plan_defmt.resolve()
                self._plan_defmt.com_ports.reprove_defmt(elf_identity(artifact))

        artifact, _ = self._confirmed_uart_elf()
        reprove = getattr(self.com_ports, "reprove_defmt", None)
        if callable(reprove):
            reprove(elf_identity(artifact))

    def _capture_check(self, capture: object, reset_after_flash: bool) -> JsonObject:
        """What refuses a capture, asked before the board is touched.

        The reset is required because the boot output is what the firmware
        prints after it: without one, the port would open onto a board still
        running whatever it ran before. The port's own refusals are the ones
        `com_session_start` and `com_read` give. Every refusal says the flash
        never started, because it did not.

        An esptool entry flashes through a serial port, and a capture on that
        same port would hold it open while esptool needs it: the capture's
        session would be refused for the port the flash already leases, after
        the artifact had been staged for nothing. So that one is refused here,
        with the order that works instead."""
        if not isinstance(capture, dict):
            refusal = invalid_argument("flash_firmware", "capture", "type", "capture must be an object.")
        elif reset_after_flash is not True:
            refusal = invalid_argument("flash_firmware", "capture", "dependentSchemas", "capture needs reset_after_flash: true, because the boot output it reads is printed after that reset. Set reset_after_flash to true or leave capture out.")
        elif self.config.debugger is not None and self.config.debugger.type == "esptool" and capture.get("port_id") == self.config.debugger.com_port:
            refusal = invalid_argument(
                "flash_firmware",
                "capture.port_id",
                "not",
                "capture.port_id names the serial port esptool flashes through, and esptool needs that port to itself until the flash and its reset are done. "
                "Flash with reset_after_flash: true and no capture, then open the port with com_session_start to read what the board prints.",
            )
        else:
            refusal = self.com_ports.capture_check(capture, "flash_firmware")
            if refusal["ok"]:
                return refusal
        return {**refusal, **NOT_STARTED}

    def _flash_capturing(self, artifact: JsonObject, checked: JsonObject) -> JsonObject:
        """Open the capture's port, flash with the reset, read the port, stop it.

        The port is opened, its input cleared, before the flash, so the first
        bytes after the reset land in the session's buffer rather than on a
        port nobody has open. `com_session_start` opens it, so the session is
        leased, audited and refused exactly as one that call opens; a refusal
        of the open flashes nothing. The read's wait counts from the end of the
        flash, so a slow flash does not spend it. Answers the flash's own
        result, or the refusal of the open."""
        state = self._capture_state if self._capture_state is not None else {"sessions": []}
        port_id = checked["port_id"]
        opened = self.com_ports.session_start(port_id, defmt=checked["defmt"]) if "defmt" in checked else self.com_ports.session_start(port_id)
        state["sessions"].append(opened)
        if opened.get("ok") is not True or not overall_success(opened):
            # The session's lease fields stay with the session: the debugger
            # lease writes its own over these, and the session's are merged
            # back in afterwards, so a port left to clean up is not read as the
            # probe's cleanup.
            refusal = {key: value for key, value in opened.items() if key not in _CAPTURE_SESSION_FIELDS}
            if opened.get("ok") is True:
                refusal.update({"error_type": "audit_unavailable", "summary": "The flash was not started: the capture's COM port session opened, but it could not be audited.", **remediation_fields("audit_unavailable")})
            return {**_flash_capture_advice(refusal), "ok": False, "tool": "flash_firmware", **NOT_STARTED}
        try:
            result = self.backend.flash_firmware(artifact, True)
        except BaseException:
            with suppress(BaseException):
                state["sessions"].append(self.com_ports.session_stop(port_id))
            raise
        # `ok` rather than `overall_success`, and deliberately: the wait asks
        # whether output is coming, which is a fact about the flash and its reset
        # and not about whether the call may be reported as a success. A flash
        # that reached the board and could then not be audited did reset it, so
        # the banner is on its way, and not waiting would answer with an empty
        # capture about a board that booted while the audit failure it is really
        # about is reported anyway. What must not reach here as `ok: true` is a
        # gate that refused before the flash: those are refusals in their own
        # right (the pyOCD backend's `_listing_refusal`), so they arrive false.
        capture, stop = self.com_ports.capture_finish(checked, "flash_firmware", wait=result.get("ok") is True)
        state["sessions"].append(stop)
        state.update(capture=capture, stop=stop)
        return result

    def _capture_result(self, result: JsonObject) -> JsonObject:
        """The flash result with the capture beside it, failed where the capture failed.

        A capture that failed after a good flash fails the call and keeps every
        field of the flash: the board was flashed and reset, and a caller who
        read `ok: false` as nothing flashed would flash it again. The error is
        the capture's own, the reader's or the stop's, with its decisive line in
        the summary. Where two things failed, the first one's error stands and
        the second one's line is kept as `cleanup_error`."""
        state = self._capture_state or {}
        capture = state.get("capture")
        if not isinstance(capture, dict):
            return result
        stop = state.get("stop") or {}
        port_id = capture["port_id"]
        answer: JsonObject = {**result, "capture": capture}
        stop_error = None if stop.get("ok") is True else str(stop.get("backend_error") or stop.get("summary") or "The COM port session could not be stopped.")
        reader_error = capture.get("reader_error")
        if result.get("ok") is not True:
            failure = None
        elif isinstance(reader_error, dict):
            detail = str(reader_error.get("backend_error") or reader_error.get("summary") or "")
            failure = {"error_type": reader_error.get("error_type", "serial_read_failed"), "summary": f"The firmware was flashed and the target reset, but reading its boot output from COM port {port_id} failed: {detail}", "backend_error": detail}
        elif stop_error is not None:
            failure = {"error_type": stop.get("error_type", "com_port_close_failed"), "summary": f"The firmware was flashed and its boot output read, but the COM port session on {port_id} could not be closed and remains registered for cleanup retry: {stop_error}", "backend_error": stop_error}
            stop_error = None
        else:
            failure = None
        if failure is not None:
            answer.update({"ok": False, "error_type": failure["error_type"], "summary": failure["summary"]})
            answer.setdefault("backend_error", failure["backend_error"])
            # The flash succeeded, so whatever advice it carried is not about
            # this failure; the capture's own takes its place.
            answer.pop("remediation", None)
            answer.pop("do_not", None)
            answer = _flash_capture_advice(answer, fallback=True)
        if stop_error is not None:
            answer["cleanup_error"] = stop_error
        return answer

    def _prove_capture(self, stream: DefmtStream) -> None:
        """Say whether a decoding capture's frames are proven to be the image this call flashed.

        The capture's session is stopped by the time the flash's outcome is
        known, so `reprove_defmt` no longer reaches it; the capture is told here,
        by the same rule: proven only when the flash was confirmed and the
        confirmed programming is the ELF the table was read from."""
        capture = (self._capture_state or {}).get("capture")
        if isinstance(capture, dict) and isinstance(capture.get("defmt"), dict):
            capture["defmt"] = {**capture["defmt"], "proven": stream.identity is not None and stream.identity == elf_identity(self._symbol_elf)}

    def com_session_start(self, args: JsonObject | None = None) -> JsonObject:
        """Open or answer for a COM session, decoding defmt when `defmt` says so.

        Without `defmt` this is the session start it always was. With it, the
        port configuration, power-supply reservation, permissions and identity
        are checked before the table is resolved. A table refusal comes before
        the port is opened or an open session is changed, including the clear
        `clear_buffer` would otherwise make. `false` turns decoding off on an
        open session."""
        if self._dispatch_depth == 0:
            return self.call("com_session_start", args)
        args = args or {}
        port_id = args.get("port_id", "")
        clear_buffer = args.get("clear_buffer", True)
        if "defmt" not in args:
            return self.com_ports.session_start(port_id, clear_buffer)
        if args["defmt"] is False:
            return self.com_ports.session_start(port_id, clear_buffer, defmt=None)
        return self.com_ports.session_start(
            port_id,
            clear_buffer,
            defmt_resolver=lambda: self._defmt_binding(args["defmt"], "com_session_start"),
        )

    def _defmt_binding(self, spec: object, tool: str, flashing: JsonObject | None = None) -> JsonObject:
        """The table a COM session or a flash capture decodes with, or the refusal of it.

        Three sources, each through the existing artifact policy and nothing
        weaker:

        * `flashing`, the image a `flash_firmware` with `capture.defmt` is about
          to write, already validated by that call with its bytes kept. Not
          proven until the flash is confirmed (`_prove_capture`).
        * `spec` true, the service's confirmed ELF or the sole confirmed ELF
          identity across the plan's probes. It is validated again and its
          digest compared with the one that was flashed. A rebuild on that path
          produces `defmt_table_changed`.
        * `spec` `{"image_path": ...}`, an ELF named outright, for a board
          flashed some other way. It decodes whether or not anything was flashed
          here, and is proven only when its path and digest are the confirmed
          programming's.

        The table is read from the bytes the policy hashed, never from the path
        again. Every refusal comes before any hardware is touched. Answers
        `{"ok": True, "stream": DefmtStream}`."""
        refused: JsonObject = {"ok": False, "tool": tool, **NOT_STARTED, "retry_safe": True}
        identity: tuple[str, str] | None
        flashed, conflicting = self._confirmed_uart_elf() if flashing is None else (None, False)
        if flashing is not None:
            artifact, data, origin = flashing["artifact"], flashing.get("data"), "capture"
            identity = elf_identity(artifact)
        elif spec is True:
            if flashed is None:
                summary = "defmt: true reads the table of the ELF the last confirmed flash_firmware of this server wrote, and there is none: nothing was flashed here, the flash was a .hex or .bin, or it was not confirmed."
                if conflicting:
                    summary = "defmt: true cannot select a table because probes in this plan confirmed different ELFs."
                return {
                    **refused,
                    "error_type": "defmt_table_not_available",
                    "summary": summary,
                    **remediation_fields("defmt_table_not_available"),
                }
            validation = self.artifacts.validate_local_path(str(flashed["resolved_path"]), keep_bytes=True)
            if not validation["ok"] or validation["artifact"].get("integrity_sha256") != (flashed.get("integrity_sha256") or flashed.get("sha256")):
                changed: JsonObject = {
                    **refused,
                    "error_type": "defmt_table_changed",
                    "summary": "The ELF the last confirmed flash_firmware wrote is no longer the file on disk: it was rebuilt, replaced or removed since, so its table is not the one of the image on the board.",
                    "image_path": flashed.get("path"),
                    **remediation_fields("defmt_table_changed"),
                }
                if not validation["ok"]:
                    changed["artifact_refusal"] = {key: value for key, value in validation.items() if key not in {"ok", "tool"}}
                return changed
            artifact, data, origin = {**validation["artifact"], "path": flashed.get("path")}, validation["data"], "flashed"
            identity = elf_identity(flashed)
        else:
            image_path = spec.get("image_path") if isinstance(spec, dict) else None
            validation = self.artifacts.validate_local_path(str(image_path), keep_bytes=True)
            if not validation["ok"]:
                # The policy's own refusal, as a flash of the same path gets it.
                return {**validation, "tool": tool}
            artifact, data, origin = validation["artifact"], validation["data"], "image_path"
            identity = elf_identity(artifact)
        try:
            table = defmt.load_table_bytes(data if isinstance(data, bytes) else b"")
        except defmt.DefmtTableError as error:
            return {
                **refused,
                "error_type": "defmt_table_invalid",
                "summary": f"{artifact.get('path')} carries no defmt table this server can decode with: {error.summary}",
                "table_error": error.reason,
                "image_path": artifact.get("path"),
                **remediation_fields("defmt_table_invalid"),
            }
        proven = identity is not None and identity == elf_identity(flashed)
        source: JsonObject = {"origin": origin, "path": artifact.get("path"), "sha256": artifact.get("integrity_sha256"), "proven": proven}
        return {"ok": True, "stream": DefmtStream(defmt.DefmtBinding(table, source), identity)}

    def artifact_upload(self, payload: JsonObject | None = None) -> JsonObject:
        return self.artifacts.upload(payload)

    def reset_target(self, mode: str = "run") -> JsonObject:
        if self._dispatch_depth == 0:
            return self.call("reset_target", {"mode": mode})
        if not self.debugger_permissions.allow_reset:
            return tool_error("reset_target", "permission_denied", "Target reset is disabled by the authoritative config.", self.debugger_permission_key("allow_reset"))
        return self.backend.reset_target(mode)

    def debug_start_session(self, payload: JsonObject | None = None) -> JsonObject:
        if self._dispatch_depth == 0:
            return self.call("debug_start_session", payload)
        payload = payload or {}
        image_path = payload.get("image_path")
        artifact_id = payload.get("artifact_id")
        if bool(image_path) == bool(artifact_id):
            return tool_error("debug_start_session", "invalid_argument", "Provide exactly one of image_path or artifact_id.")
        validation = self.artifacts.validate_local_path(str(image_path)) if image_path else self.artifacts.resolve_artifact_id(str(artifact_id), "debug_start_session")
        if not validation["ok"]:
            validation["tool"] = "debug_start_session"
            return validation
        artifact = validation["artifact"]
        if Path(str(artifact["resolved_path"])).suffix.lower() != ".elf":
            return {**tool_error("debug_start_session", "artifact_validation_failed", "Debug sessions require an ELF artifact with debug symbols."), **remediation_fields("artifact_validation_failed")}
        staged = self.artifacts.stage_for_backend(artifact, "debug_start_session")
        if not staged["ok"]:
            return staged
        mode = str(payload.get("mode", "attach"))
        try:
            result = self.backend.debug_start_session(staged["artifact"], mode, number_argument(payload.get("timeout_s")))
        except BaseException:
            self.artifacts.release_stage(staged["artifact"])
            if mode == "load":
                # A load that raised may have written part of this image, so
                # no image is proven to be on the board any more.
                self._symbol_elf = None
                self._reprove_defmt_sessions()
            raise
        if mode == "load":
            # A load programs the board as a flash does, and the same rule
            # decides what that leaves proven: the loaded ELF once the load is
            # confirmed, nothing where it may have reached the target unconfirmed.
            self._remember_symbol_elf(artifact, result)
        if result.get("ok") or result.get("cleanup_required"):
            self._debug_artifact = staged["artifact"]
        else:
            self.artifacts.release_stage(staged["artifact"])
        return result

    def debug_stop_session(self, payload: JsonObject | None = None) -> JsonObject:
        if self._dispatch_depth == 0:
            return self.call("debug_stop_session", payload)
        result = self.backend.debug_stop_session(number_argument((payload or {}).get("timeout_s")))
        if result.get("ok") and self._debug_artifact is not None:
            self.artifacts.release_stage(self._debug_artifact)
            self._debug_artifact = None
        return result

    def debug_get_session_status(self) -> JsonObject:
        return self._status_result(self.backend.debug_get_session_status())

    def _status_result(self, result: JsonObject) -> JsonObject:
        """Status reads must feed the same lease-quarantine path as effects when
        they surface a broken audit latch."""
        if result.get("audit_ok") is False and self._debug_lease is not None and self._debug_lease.audit_ok:
            self._debug_lease.quarantine("debug_audit_broken", audit_broken=True)
            return {**result, **self._debug_lease.status()}
        return result

    def debug_set_breakpoint(self, payload: JsonObject | None = None) -> JsonObject:
        if self._dispatch_depth == 0:
            return self.call("debug_set_breakpoint", payload)
        location = (payload or {}).get("location")
        has_symbol_location = isinstance(location, str) and bool(location.strip())
        has_typed_location = isinstance(location, dict) and bool(location)
        if not has_symbol_location and not has_typed_location:
            return tool_error("debug_set_breakpoint", "invalid_argument", "location must be a non-empty string or object.")
        return self.backend.debug_set_breakpoint({"location": location})

    def debug_list_breakpoints(self) -> JsonObject:
        return self._status_result(self.backend.debug_list_breakpoints())

    def debug_clear_breakpoints(self) -> JsonObject:
        if self._dispatch_depth == 0:
            return self.call("debug_clear_breakpoints")
        return self.backend.debug_clear_breakpoints()

    def debug_continue(self, payload: JsonObject | None = None) -> JsonObject:
        if self._dispatch_depth == 0:
            return self.call("debug_continue", payload)
        return self.backend.debug_continue(number_argument((payload or {}).get("timeout_s")))

    def debug_halt(self, payload: JsonObject | None = None) -> JsonObject:
        if self._dispatch_depth == 0:
            return self.call("debug_halt", payload)
        return self.backend.debug_halt(number_argument((payload or {}).get("timeout_s")))

    def debug_get_stop_reason(self) -> JsonObject:
        return self._status_result(self.backend.debug_get_stop_reason())

    def debug_symbol_info(self, payload: JsonObject | None = None) -> JsonObject:
        if self._dispatch_depth == 0:
            return self.call("debug_symbol_info", payload)
        symbol = (payload or {}).get("symbol")
        if not isinstance(symbol, str) or not symbol.strip():
            return tool_error("debug_symbol_info", "invalid_argument", "symbol must be a non-empty string.")
        # The same offer the two reads get, and this one needs it most: where a
        # symbol lives is a property of the image, so a backend with no session
        # to ask can answer it from the ELF a confirmed flash proved is on the
        # target, without opening a probe at all. A backend that has a session
        # ignores it.
        return self.backend.debug_symbol_info(symbol.strip(), self._symbol_elf)

    def debug_symbol_value(self, payload: JsonObject | None = None) -> JsonObject:
        if self._dispatch_depth == 0:
            return self.call("debug_symbol_value", payload)
        symbol = (payload or {}).get("symbol")
        if not isinstance(symbol, str) or not symbol.strip():
            return tool_error("debug_symbol_value", "invalid_argument", "symbol must be a non-empty string.")
        # The same offer the dump gets: an ELF a confirmed flash proved is on the
        # target, for a backend with no session to ask. A backend that has one
        # ignores it.
        return self.backend.debug_symbol_value(symbol.strip(), self._symbol_elf)

    def debug_dump_symbol_ihex(self, payload: JsonObject | None = None) -> JsonObject:
        if self._dispatch_depth == 0:
            return self.call("debug_dump_symbol_ihex", payload)
        payload = payload or {}
        symbol = payload.get("symbol")
        output_path = payload.get("output_path")
        if not isinstance(symbol, str) or not symbol.strip():
            return tool_error("debug_dump_symbol_ihex", "invalid_argument", "symbol must be a non-empty string.")
        if not isinstance(output_path, str) or not output_path.strip():
            return tool_error("debug_dump_symbol_ihex", "invalid_argument", "output_path must be a non-empty string.")
        output = self.artifacts.validate_output_path(output_path, "debug_dump_symbol_ihex")
        if not output["ok"]:
            return output
        return self.backend.debug_dump_symbol_ihex(symbol.strip(), output["output"], self._symbol_elf)

    def get_last_report(self) -> JsonObject:
        report = read_last_report(self.config)
        if report.get("ok") is not True and report.get("tool") == "get_last_report":
            return report
        return {"ok": True, "tool": "get_last_report", "report": attach_canonical_audit_evidence(self.config, report)}

    def classify_last_error(self) -> JsonObject:
        return self.backend.classify_last_error()

    def call(self, name: str, arguments: JsonObject | None = None) -> JsonObject:
        with self._lifecycle_lock:
            if self._state != "open":
                error_type = "service_closed" if self._state == "closed" else "service_cleanup_required"
                result: JsonObject = {"ok": False, "tool": name, "error_type": error_type, "summary": "Agentic HIL service is not accepting new calls.", "side_effect_committed": False, "cleanup_required": self._state == "cleanup_required", **remediation_fields(error_type)}
            else:
                result = self._call_unlocked(name, arguments)
                # A status read reports the incident as it found it and leaves it
                # there. The seam recovers and stands down, and a read that did
                # either would drive the board to answer a question about it and
                # report an incident it had just ended. `agentic-hil lease-status`
                # reads the same record with no seam at all.
                if name != "hardware_lease_status":
                    result = self._stand_down_after_call(result)
                if name in ESPTOOL_PORT_TOOLS:
                    result = self._name_the_session_holding_the_port(name, result)
                if name == "bench_run_stop":
                    # Only once the stand-down has run is the run's teardown
                    # over, so this is where what is still held can be read.
                    result = self._what_the_run_left_held(result)
            # A configuration that has moved since startup belongs in every
            # answer, not only in the two that name it outright: a caller reading
            # a flash result has the same reason to know that the policy it was
            # decided by is no longer the policy on disk. Answers that already
            # carry the block (`debugger_info`, and the configuration tools)
            # are left alone, so there is one statement per result and it always
            # comes from the same check.
            #
            # Prominence is decided by the tool that was *asked for*, not by
            # which code path answered it. `debugger_info` and
            # `project_config_describe` promise the block in every case, and
            # several of their answers never reach the body that attaches it: the
            # unbound-probe refusal is returned from the gate below, and a
            # `ConfigError` out of the describe path is caught before its own
            # result is built. Deciding here means an early refusal from one of
            # those two carries the same statement as a success.
            #
            # A quarantining result additionally carries, per reason, what was
            # attempted, what is confirmed, what remains unknown, and what the
            # operator checks on the physical board before signing
            # `--confirm-safe-state`. One catalogue (knowledge.py), one attach
            # point, so every tool's quarantine reads the same way.
            if name in debugger_tools():
                result = attach_debugger_remediation(result)
            result = attach_quarantine_guidance(result)
            # A supply serial leaves no tool result in clear, whichever subsystem
            # or exception put it there. Masked last, so nothing attached above
            # carries one past this point.
            if "config_status" in result:
                return redact_values(result, supply_secrets(self.config))
            return redact_values(with_config_status(result, config_status(self.config), prominent=name in prominent_config_status_tools()), supply_secrets(self.config))

    def _name_the_session_holding_the_port(self, name: str, result: JsonObject) -> JsonObject:
        """Name this server's own COM session where it is what refused an esptool call.

        An esptool entry reaches its board through the serial port its com_port
        names, so the call holds what that port holds, and a COM session this
        server keeps on the port refuses it with `device_busy`. That refusal's
        steps are about a hold somebody else has, and its holder record can even
        name the refused call's own run, which borrowed the session's hold. Here
        nobody else has it: the session is the caller's own, and the way through
        is to stop it, so the refusal says which session and the order that
        works."""
        debugger = self.config.debugger
        if not isinstance(result, dict) or result.get("error_type") != "device_busy" or debugger is None or debugger.type != "esptool" or debugger.com_port_config is None:
            return result
        device = debugger.com_port_config.device
        holding = sorted(
            port_id for port_id in self.com_ports.sessions if port_id == debugger.com_port or (port_id in self.config.com_ports and self.config.com_ports[port_id].device == device)
        )
        if not holding:
            return result
        return {
            **result,
            "held_by_com_session": holding[0],
            "next_step": f"Stop the COM session on {holding[0]} with com_session_stop, call {name} again, then start the session again to read what the board prints.",
        }

    def _stand_down_after_call(self, result: JsonObject) -> JsonObject:
        """End an incident this call left open that owes nobody a gate.

        The last thing a call does, and deliberately the last: the run teardown
        and the recovery-class settlement have both already run by the time this
        is asked. What has not, for a call outside a run, is the automatic
        recovery the acquire path used to run on the *next* call, and that is why
        it is attempted here first. The gate it used to sit behind is gone, so
        this is where it belongs: the report exists, the call is finished, and
        the reset-into-halt this bench's policy allows is exactly what settles an
        unconfirmed target. Nothing about the action changed, only when it is
        asked for.

        What it does not settle stands down, and that is the narrowing: an
        incident the policy withheld, or whose predicate did not confirm, is not
        a hold. The target's state is what the next reset and probe say it is,
        and a peripheral's is what the next open says.

        The envelope keeps its reasons and its guidance: what the call could not
        confirm is exactly what the caller needs to read, and it is the same text
        the quarantine carried. What goes is the claim that the bench is held,
        and the advice only a held bench needs, whichever ending ran, unless a
        lease given back on the way out has quarantined the bench again or the
        claim is about a neighbour's incident, which nothing here ended."""
        if not isinstance(result, dict) or self.coordinator.run_active or self._debug_lease is not None:
            # A declared run is the agent's own hold, and its teardown is where
            # the recovery belongs: resetting the board at the end of step one
            # because step one failed would drive the target out from under step
            # two, and the verdict is the run's. `bench_run_stop` brings the same
            # incident back here with the run closed.
            #
            # A registered debug session is the agent's own hold on this bench,
            # and it is what makes both halves of this seam wrong here. The
            # recovery action reaps this owner's debugger processes, so running
            # it would take the live session with it; and ending the incident
            # without it would leave a partially written image with nothing
            # having driven the target into a defined state. The same reasoning
            # keeps session-scoped calls out of `implicit_run_tools`. So the
            # incident waits for the session: `debug_stop_session` and the
            # recovery-class calls stay reachable through it, and whichever of
            # them ends the session brings the next call here with the hold gone.
            return result
        recovered = False
        # The one refusal this seam has to say out loud. Everything else it does
        # not do is either invisible to the caller (nothing was owed) or already
        # in the result; a recovery the selected entry's `allow_reset` withheld is
        # neither, and an operator who is not told reads a board that was left
        # unconfirmed for no stated reason.
        withheld: JsonObject = {}
        if self.coordinator.blocked:
            try:
                # A non-None report is a recovery that ran its action and cleared
                # the incident; None is a reason no action could settle, left for
                # the stand-down below or the operator.
                #
                # The entry and probe the just-finished call quarantined are carried
                # in so the reset and probe re-read run against that exact board. An
                # adoption bootstrap read selects a physical probe the startup
                # backend is not necessarily bound to (its `probe_id` argument
                # overrides the entry's configured id, and an unbound entry gives the
                # startup backend no selector at all), and a multi-debugger file is
                # loaded unbound entirely, so recovering through the startup binding
                # would otherwise reset the wrong probe or refuse through the unbound
                # backend and settle nothing. The `debugger_id` says which entry the
                # `probe_id` belongs to.
                selected_debugger, selected_probe = self._bootstrap_selection(result)
                recovered = self._attempt_machine_recovery(selected_probe, selected_debugger) is not None
                if not recovered and self._reset_grant_withheld(selected_probe, selected_debugger):
                    withheld = {"reason_not_attempted": "allow_reset_missing"}
            except Exception as error:
                # Same rule as everywhere else recovery runs: a fault inside it
                # never fails open, and never replaces the call's own answer.
                self._poison_quietly("machine_recovery_failed", error, audit_broken=isinstance(error, (ConfigError, OSError)))
        stood_down = self.coordinator.stand_down()
        if stood_down is None and not recovered:
            return {**result, **withheld} if withheld else result
        # Whatever the ended incident left registered goes back, because the call
        # that took it is over and the bench is not held for it any more. A
        # recovery action gives back what its own ending set `active`; this is
        # for the stand-down, and for a lease whose release inside the recovery
        # failed into an incident the stand-down has just ended.
        self._give_back_leftover_leases()
        if self._quarantined_lease is not None and self._quarantined_lease.state != "active":
            self._quarantined_lease = None
        # Attached while the flags still say quarantined, so the reasons keep the
        # remediation text they had; `call` re-attaching it is a no-op.
        result = attach_quarantine_guidance(result)
        if stood_down is not None:
            result = {**result, "incident_stood_down": stood_down, **withheld}
        if self._claims_a_neighbour_s_incident(result):
            return result
        if self.coordinator.blocked:
            # A lease given back above, or by the recovery action, could not be
            # released, and a release that cannot persist fails closed under an
            # incident of its own. The bench is held again, so the claim that it
            # is, and the advice for a held bench, stay as the call made them,
            # about the incident that holds it now.
            return self._named_after_the_holding_incident(result)
        # Nothing holds the bench now, whichever of the two endings ran, and
        # `quarantined` is the field that says it is held. Its neighbour
        # `cleanup_required` says something neither ending changed: this call
        # left work behind, a debug session to stop, a state nobody confirmed,
        # and a caller reading a failed result still has to know it.
        released: JsonObject = {**result, **({"quarantined": False} if result.get("quarantined") is True else {})}
        ending = "This call's own recovery has since ended the incident" if recovered else "The incident has since been stood down"
        # A `recovery` block from the run's teardown said what held the bench
        # when the teardown returned: an incident it could not settle, or one a
        # lease that could not be given back raised. That incident has ended
        # too, so the block stops calling it open and names no id as holding
        # the bench, and its summary is followed by how it ended. Its reasons
        # stay, for the same reason the top-level ones do.
        recovery = result.get("recovery")
        if isinstance(recovery, dict) and (recovery.get("incident_open") is True or recovery.get("quarantined") is True):
            ended: JsonObject = {key: value for key, value in recovery.items() if key != "quarantine_id"}
            for field in ("incident_open", "cleanup_required", "quarantined"):
                if ended.get(field) is True:
                    ended[field] = False
            if isinstance(recovery.get("incident_summary"), str):
                ended["incident_summary"] = f"{recovery['incident_summary']} {ending}, and nothing holds the bench."
            released["recovery"] = ended
        # A refusal built on the quarantine's own remediation sends the caller to
        # `agentic-hil recover` with an id that no longer names anything. That
        # advice goes, and the retry it was the precondition for is the next step.
        advice = remediation_fields("resource_quarantined")
        if advice and result.get("remediation") == advice["remediation"]:
            released.pop("remediation", None)
            if result.get("do_not") == advice.get("do_not"):
                released.pop("do_not", None)
            released["next_step"] = ended_incident_next_step(result)
        # The step for an incident that does not stand says the next hardware
        # call settles it. This call has, and a caller told to make another call
        # for it would be making one for nothing.
        if released.get("next_step") == NOT_STANDING_NEXT_STEP:
            released["next_step"] = "Nothing to sign for: the incident has ended, and nothing holds the bench."
        # The summary was written for a held bench and is not rewritten here. One
        # that says the board is quarantined is followed by how that ended.
        summary = result.get("summary")
        if isinstance(summary, str) and "quarantined" in summary:
            released["summary"] = f"{summary} {ending}, and nothing holds the bench."
        return released

    def _claims_a_neighbour_s_incident(self, result: JsonObject) -> bool:
        """Whether the result's claim is about another project's incident.

        A refusal for a neighbour's incident on a shared resource names the
        project that owns it. The end of a call settles or stands down an
        incident of this project's own and nothing else: the neighbour's still
        stands, refuses the next call the same way, and resolves only in the
        workspace that owns it, so its claim and its advice stay as they were."""
        owner = result.get("project_resource")
        return isinstance(owner, str) and owner != self.coordinator.project_key

    def _named_after_the_holding_incident(self, result: JsonObject) -> JsonObject:
        """Name the incident that holds the bench wherever the result names one as its own.

        The incident the call reported has ended, and a lease that could not be
        given back on the way out raised another in its place, under an id the
        call never saw. That id is the one `lease-status` reports and the one a
        signature has to name, so it replaces the ended one at the top, on every
        lease and in the `recovery` block; `incident_stood_down` goes on naming
        what ended. At the top the new incident's reasons join the ones already
        there, which the call still could not confirm, with the guidance for
        all of them, and `auto_recoverable` is the new incident's, computed the
        way `lease-status` computes it. Nothing else changes: the claim that the
        bench is held is true, and a result that carried no remediation is not
        given one."""
        holding = self.coordinator.quarantine_id
        if not isinstance(holding, str) or not holding:
            return result
        named: JsonObject = dict(result)
        if isinstance(result.get("quarantine_id"), str):
            reasons = sorted({reason for lease in self.coordinator.leases.values() for reason in lease.cleanup_reasons()})
            listed = result.get("cleanup_reasons")
            kept = [reason for reason in listed if isinstance(reason, str) and reason] if isinstance(listed, list) else []
            merged = kept + [reason for reason in reasons if reason not in kept]
            recoverable = self.coordinator.recoverable_reasons()
            named["quarantine_id"] = holding
            if merged:
                named["cleanup_reasons"] = merged
                named["quarantine_guidance"] = quarantine_reason_details(merged)
            named["auto_recoverable"] = bool(reasons) and all(reason in recoverable for reason in reasons)
        leases = result.get("leases")
        if isinstance(leases, list):
            named["leases"] = [{**lease, "quarantine_id": holding} if isinstance(lease, dict) and isinstance(lease.get("quarantine_id"), str) else lease for lease in leases]
        recovery = result.get("recovery")
        if isinstance(recovery, dict) and isinstance(recovery.get("quarantine_id"), str):
            named["recovery"] = {**recovery, "quarantine_id": holding}
        return named

    def _call_unlocked(self, name: str, arguments: JsonObject | None = None) -> JsonObject:
        if arguments is None:
            args: JsonObject = {}
        elif not isinstance(arguments, dict):
            return invalid_argument(name, "$", "type", "Tool arguments must be an object.")
        else:
            args = arguments
        validation_error = validate_tool_arguments(name, args)
        if validation_error is not None:
            return validation_error
        dispatch = {
            "debugger_info": lambda: self.debugger_info(),
            "debugger_probes_list": lambda: self.debugger_probes_list(),
            "probe_target": lambda: self.probe_target(),
            "flash_firmware": lambda: self.flash_firmware(args),
            "artifact_upload": lambda: self.artifact_upload(args),
            "reset_target": lambda: self.reset_target(args.get("mode", "run")),
            "debug_start_session": lambda: self.debug_start_session(args),
            "debug_stop_session": lambda: self.debug_stop_session(args),
            "debug_get_session_status": lambda: self.debug_get_session_status(),
            "debug_set_breakpoint": lambda: self.debug_set_breakpoint(args),
            "debug_list_breakpoints": lambda: self.debug_list_breakpoints(),
            "debug_clear_breakpoints": lambda: self.debug_clear_breakpoints(),
            "debug_continue": lambda: self.debug_continue(args),
            "debug_halt": lambda: self.debug_halt(args),
            "debug_get_stop_reason": lambda: self.debug_get_stop_reason(),
            "debug_symbol_info": lambda: self.debug_symbol_info(args),
            "debug_symbol_value": lambda: self.debug_symbol_value(args),
            "debug_dump_symbol_ihex": lambda: self.debug_dump_symbol_ihex(args),
            "get_last_report": lambda: self.get_last_report(),
            "classify_last_error": lambda: self.classify_last_error(),
            "com_ports_list": lambda: self.com_ports.list_ports(),
            "com_session_start": lambda: self.com_session_start(args),
            "com_session_stop": lambda: self.com_ports.session_stop(str(args.get("port_id", ""))),
            "com_write": lambda: self.com_ports.write(str(args.get("port_id", "")), {key: value for key, value in args.items() if key in {"text", "hex"}}),
            "com_read": lambda: self.com_ports.read(str(args.get("port_id", "")), args.get("max_bytes"), args.get("wait_timeout_s"), args.get("until")),
            "can_buses_list": lambda: self.can_buses.list_buses(),
            "can_session_start": lambda: self.can_buses.session_start(args.get("bus_id", ""), args.get("clear_rx_queue", True), args.get("participant")),
            "can_session_stop": lambda: self.can_buses.session_stop(str(args.get("bus_id", "")), args.get("participant")),
            "can_send": lambda: self.can_buses.send(str(args.get("bus_id", "")), {key: value for key, value in args.items() if key not in {"bus_id", "participant"}}, args.get("participant")),
            "can_read": lambda: self.can_buses.read(str(args.get("bus_id", "")), args.get("max_frames"), args.get("wait_timeout_s"), args.get("until_id"), args.get("participant")),
            "power_supply_status": lambda: self.power_supplies.status(args),
            "power_supply_set": lambda: self.power_supplies.set(args),
            "power_supply_output": lambda: self.power_supplies.output(args),
            "power_supply_cycle": lambda: self.power_supplies.cycle(args),
            "bench_run_start": lambda: self.bench_run_start(args),
            "bench_run_stop": lambda: self.bench_run_stop(),
            "bench_run_status": lambda: self.bench_run_status(),
            # Deliberately outside every set above this dispatch. A plan run is
            # not one hardware call: it declares its own run over its own
            # service, and each of its steps passes through this gate on that
            # service under the permissions of the device the step names. Putting
            # the wrapper in `audited_hardware_tools` or `implicit_run_tools`
            # would wrap a run in a run and add a refusal the command line does
            # not have; putting it in `probe_addressing_tools` would demand one
            # configured probe of a plan that addresses boards by name.
            "test_reactor_run": lambda: self.test_reactor_run(args),
            "test_reactor_status": lambda: self.test_reactor_status(args),
            "test_reactor_stop": lambda: self.test_reactor_stop(args),
            # Deliberately not in `audited_hardware_tools`: it is the one call
            # that exists to answer a blocked bench, so the gate above (which
            # refuses every hardware tool while an incident is open) must not
            # stand in front of it.
            "hardware_recover": lambda: self.hardware_recover(args.get("operator_statement"), args.get("accept_config_change") is True),
            # Outside every set above for the same reason: it is what a caller
            # reads about a blocked bench, so no gate stands in front of it, and
            # it needs no debugger bound to answer for a bench that has none.
            "hardware_lease_status": lambda: self.hardware_lease_status(),
            # On a configured server this is the authorized-rewrite half: a
            # configuration already exists, so the call is refused unless a
            # person set permissions.allow_config_write on it. It also reads a
            # board, so it goes in with this service's own coordinator and is
            # refused while this service holds a run or a session, exactly like
            # the adoption call below.
            PROJECT_CONFIG_CREATE: lambda: project_config_create(Path(self.config.work_dir), self.config, probe_id=args.get("probe_id"), coordinator=self.coordinator, open_holds=self.open_hardware_holds()),
            PROJECT_CONFIG_DESCRIBE: lambda: project_config_describe(Path(self.config.work_dir), self.config, open_holds=self.open_hardware_holds()),
            PROJECT_CONFIG_SET: lambda: project_config_set(Path(self.config.work_dir), self.config, args.get("changes"), open_holds=self.open_hardware_holds()),
            # This one reads a board, so it goes in with this service's own
            # coordinator: the locks it takes are the locks a run here already
            # holds, and a probe held by another process on this machine answers
            # device_busy instead of being connected to behind its owner's back.
            PROJECT_CONFIG_ADOPT: lambda: project_config_adopt_hardware(Path(self.config.work_dir), self.config, args, coordinator=self.coordinator, open_holds=self.open_hardware_holds()),
            # Reads the file and changes nothing on disk, so no grant gates it.
            # Reading is free here, and this cannot widen anything: it takes the
            # description and leaves every permission where it was. A bench whose
            # allow_config_description_write is false must still be able to pick
            # up a board somebody plugged in.
            PROJECT_CONFIG_RELOAD: lambda: self.reload_description(),
            # The one tool that changes neither the bench nor its configuration
            # but the code enforcing both. It takes this service's own
            # coordinator status rather than asking the locks a second time: a
            # declared run holds the devices and not the project lock, so
            # `bench_held` is the only reading that calls a held bench held,
            # and the refusal is the open-run rule applied to the release
            # instead of to the permissions.
            SERVER_UPGRADE: lambda: server_upgrade(
                self.config, self.coordinator.status(), claude_code_plugin=self._claude_code_plugin
            ),
        }
        if name in dispatch:
            if name in debugger_tools() and self.config.debugger is None:
                return unbound_debugger_error(name, self.config)
            # A naming check, not a hardware one: with only one configured
            # debugger this call can only ever mean that one entry, so there is
            # no other name it could be confused with and nothing to demand a
            # probe_id to resolve. Two or more configured debuggers do carry
            # that ambiguity, and the bound one is refused until its own
            # probe_id says which physical probe it is. See
            # unnamed_probe_error for what the single-debugger exemption does
            # and does not cover. An esptool entry has no probe to name: it
            # reaches its board through the serial port its com_port names,
            # which is a device path rather than a first-found probe, and whose
            # identity is checked against the attached adapter before every
            # call, as com_session_start checks it.
            if (
                name in probe_addressing_tools()
                and len(self.config.debuggers) > 1
                and self.config.debugger is not None
                and self.config.debugger.type != "esptool"
                and self.config.debugger.probe_id is None
            ):
                return unnamed_probe_error(name, self.config)
            # An operator's `recover` in another process may have signed an
            # incident this owner handed its locks into; learn it before the
            # incident is read below.
            self.coordinator.settle_external_recovery()
            blocked_before = self.coordinator.blocked
            if blocked_before and name in audited_hardware_tools() and name not in containment_tools():
                try:
                    recovered = self._attempt_machine_recovery()
                except Exception as error:
                    # Recovery is the one path allowed to unblock hardware, so a
                    # fault inside it must never fail open: the incident simply
                    # stays exactly as it was and the operator still owns it.
                    self._poison_quietly("machine_recovery_failed", error, audit_broken=isinstance(error, (ConfigError, OSError)))
                    recovered = None
                # The automatic attempt still runs for every tool: it is the
                # cheapest way out and it costs a caller nothing. What the
                # recovery class is exempt from is the *refusal* when that
                # attempt did not settle the incident: those calls are the
                # remedy, and refusing them was what left an incident with no
                # way out but a person at a shell.
                #
                # `incident_stands` rather than `blocked_before`, and that is the
                # whole of the narrowing on this path: the attempt is unchanged,
                # and only a broken evidence chain still refuses when it did not
                # settle. Anything else stands down at the end of this call and
                # the next one meets the bench with nothing on it.
                if recovered is None and self.coordinator.incident_stands and name not in recovery_class_tools():
                    refusal: JsonObject = {
                        "ok": False,
                        "tool": name,
                        "error_type": "resource_quarantined",
                        "summary": "Hardware effects are blocked until unresolved cleanup or audit state is recovered.",
                        "cleanup_required": True,
                        "quarantined": True,
                        "retry_safe": False,
                    }
                    # Only where the attempt in fact ran. An incident that was
                    # audit-broken from the start is never retryable, so nothing
                    # was driven, and a refusal claiming otherwise would tell the
                    # operator the machine reset a board it never touched.
                    if self._machine_recovery_ran:
                        refusal["auto_recovery_attempted"] = True
                    refusal["cleanup_reasons"] = sorted({reason for lease in self.coordinator.leases.values() for reason in lease.cleanup_reasons()})
                    refusal["quarantine_id"] = self.coordinator.quarantine_id
                    refusal.update(remediation_fields("resource_quarantined"))
                    return refusal
            if name in audit_gated_tools():
                try:
                    ensure_audit_ready(self.config)
                except (ConfigError, OSError) as error:
                    return audit_unavailable(name, error)
            action = dispatch[name]
            # Run semantics apply to every effectful interaction, whether it is
            # one action or fifty; a declared run is only the explicit spelling.
            # A bare effect call therefore declares its own single-action run
            # here, at the one place every tool passes through, so the wrap is
            # never a thing each tool has to remember to do.
            if name in implicit_run_tools() and not self.coordinator.run_active and not self.coordinator.incident_stands:
                if name in POWER_SUPPLY_WRITE_TOOLS and self.power_supplies.refuses_before_contact(name, args):
                    # A supply write refused before contact (its arguments, its
                    # grant, its limits, or this server's own session on a board
                    # the supply powers) leases nothing, so it declares no run:
                    # the run's hold would meet that very session first and
                    # answer as a hold that names nobody.
                    return self._dispatch_tool(name, args, blocked_before, action)
                return self._in_implicit_run(name, args, lambda: self._dispatch_tool(name, args, blocked_before, action))
            return self._dispatch_tool(name, args, blocked_before, action)
        return {"ok": False, "tool": name, "error_type": "unknown_tool", "summary": "Unknown Agentic HIL tool.", **remediation_fields("unknown_tool")}

    def _in_implicit_run(self, name: str, args: JsonObject, action) -> JsonObject:
        """Perform one bare effect call as the single-action run it really is.

        Before this, an effect tool called with no run open sat outside the run
        model entirely: it took its lease, did its thing, and if it failed into
        an incident there was no teardown to hang a recovery action on. The
        only way back was `hardware_recover` or a person at a shell. A declared
        run around the same call has had that since the abort seam existed.

        So the call declares the run itself, over exactly the resources it is
        about to lease, and the declaration is the same `begin_run` an agent's
        own `bench_run_start` makes: the same hold, the same lease record, the
        same audit trail. The teardown is the same too (literally
        `bench_run_stop`'s, shared rather than copied), so an incident left
        standing aborts into `recover_after_failed_run` exactly as a declared
        run's would.

        Never entered while a run is open (the declared run already holds
        everything, and a second declaration would be refused), and never while
        an incident stands: a new run is the stimulus class and waits for the
        one incident that still gates, while the recovery class must reach the
        board *through* it, and wrapping either in a run it cannot open would
        break both. An incident that is open and does not stand is not one of
        those cases: `begin_run` lets it through, and the teardown below is
        where its recovery action runs.
        """
        try:
            resources = implicit_run_resources(self.config, name, args)
        except (CoordinationError, DeviceError):
            # Nothing resolvable to declare means nothing to hold. The call
            # answers for its own argument exactly as it did before, rather than
            # having this layer restate a refusal it does not own.
            return action()
        try:
            declaration = self.coordinator.begin_run(resources, label=f"{IMPLICIT_RUN_LABEL}{name}")
        except CoordinationError as error:
            refusal = {"tool": name, "side_effect_committed": False, **error.result}
            if name == "flash_firmware" and args.get("capture") is not None:
                # A capture refused before its port was opened flashed nothing,
                # and says so the way its other refusals before the flash do.
                refusal = {**NOT_STARTED, **refusal}
            return refusal
        declared = [item for item in declaration.get("declared_devices") or [] if isinstance(item, str)]
        try:
            result = action()
        except BaseException:
            # The run still ends and still recovers: an exception on the way out
            # is the failure this seam exists for. Its own recovery block has
            # nowhere to go (the exception is the answer), but the bench is
            # given back either way.
            self._recover_if_run_left_an_incident(self._end_implicit_run(), declared)
            raise
        recovery = self._recover_if_run_left_an_incident(self._end_implicit_run(), declared)
        if not isinstance(result, dict):
            return result
        # Said in the result, because "this call ran in a run" and "an agent
        # declared a run around this call" are different facts and an operator
        # reading the report afterwards has to be able to tell them apart.
        run: JsonObject = {
            "implicit": True,
            "declared_devices": declared,
            "run_label": declaration.get("run_label"),
            "run_started_at": declaration.get("run_started_at"),
            "aborted": recovery is not None,
        }
        if recovery is None:
            return {**result, "run": run}
        # The same narrowing the stand-down makes, for the incident the run's own
        # teardown settled instead: the bench is not held for it any more, so the
        # one field that says it is stops saying it. `cleanup_required` and the
        # reasons stay, because what the call could not confirm is unchanged. A
        # refusal for a neighbour's incident is not about the one it settled.
        settled = recovery.get("incident_resolved") is True and result.get("quarantined") is True and not self._claims_a_neighbour_s_incident(result)
        return {**result, "run": run, "recovery": recovery, **({"quarantined": False} if settled else {})}

    def _end_implicit_run(self) -> bool:
        """Close the implicit run, never raising over the call's own answer."""
        try:
            self.coordinator.end_run()
        except CoordinationError:
            # `end_run` is idempotent and this run was opened two statements
            # ago, so this is close to unreachable; if it ever is reached, the
            # bench state below is still read honestly and the call's own result
            # is not replaced by a bookkeeping failure.
            return False
        return True

    def _dispatch_tool(self, name: str, args: JsonObject, blocked_before: bool, action) -> JsonObject:
        try:
            if name in debugger_effect_tools() or name == "debug_stop_session":
                permission_failure = self._debug_permission_failure(name, args)
                if permission_failure is not None:
                    return permission_failure
                if name == "flash_firmware" and args.get("capture") is not None:
                    return self._settle_after_recovery_class_call(name, blocked_before, self._flash_with_capture(action))
                return self._settle_after_recovery_class_call(name, blocked_before, self._coordinated_debug_call(name, lambda: self._invoke_dispatch(action)))
            return self._settle_after_recovery_class_call(name, blocked_before, self._invoke_dispatch(action))
        except BaseException as error:
            if name in audited_hardware_tools() or name in containment_tools():
                poison_error = self._poison_quietly("unknown_hardware_exception", error, audit_broken=isinstance(error, (ConfigError, OSError)))
                # Report the quarantine state that actually holds instead of a
                # hardcoded claim: a poison failure must not fake protection.
                # An open incident that owes no gate is not that state, so it is
                # not reported as one; the stand-down at the end of the call is
                # what makes the two agree.
                quarantined_now = self.coordinator.incident_stands
                if not isinstance(error, Exception):
                    if poison_error is not None:
                        error.args = (*error.args, f"Quarantine error: {poison_error}")
                    raise
                error_type = "audit_failed_after_action" if isinstance(error, (ConfigError, OSError)) else "hardware_action_exception"
                result: JsonObject = {
                    "ok": False,
                    "tool": name,
                    "error_type": error_type,
                    "summary": "Hardware action failed and its physical state is unconfirmed.",
                    "side_effect_status": "unknown",
                    "retry_safe": False,
                    "cleanup_required": True,
                    "quarantined": quarantined_now,
                    "quarantine_id": self.coordinator.quarantine_id,
                    "backend_error": str(error),
                    **remediation_fields(error_type),
                }
                if poison_error is not None:
                    result["quarantine_error"] = str(poison_error)
                # What the open leases could not confirm, the call's own reasons
                # beside the exception's, so the answer names them however the
                # incident ends.
                reasons = sorted({reason for lease in self.coordinator.leases.values() for reason in lease.cleanup_reasons()})
                if reasons:
                    result["cleanup_reasons"] = reasons
                if isinstance(error, (ConfigError, OSError)):
                    result.update({"audit_ok": False, "audit_error": audit_error_detail(error)})
                written = write_report(self.config, result)
                if written.get("audit_ok") is False:
                    self._poison_quietly("hardware_exception_audit_broken", audit_broken=True)
                    quarantined_now = self.coordinator.incident_stands or quarantined_now
                return {**written, "cleanup_required": True, "quarantined": quarantined_now, "quarantine_id": self.coordinator.quarantine_id}
            if isinstance(error, ConfigError):
                return {"tool": name, **error.to_dict()}
            raise

    def reload_description(self) -> JsonObject:
        """Take the device description on disk, keeping the permissions in force.

        The swap is one statement in the middle of this method, and everything
        around it is either the decision (in `configreload`, which builds a whole
        new configuration and hands it back rather than touching this one) or the
        handover to the collaborators. Nothing here field-pokes a live config:
        the object every collaborator holds is replaced with the new one, and the
        collaborators that keep state derived from it (an open COM session, a
        cached probe uid, a gdb session) are the ones that decide what of it
        survives.

        It runs on the dispatch path, so it is already under `_lifecycle_lock`
        and inside the same serialization every other call gets. That, plus the
        refusal while anything is held, is what makes "at a defined point" true:
        no call is part-way through reading `self.config` while it changes.
        """
        reloaded, result = reload_description(
            self.config,
            open_holds=self.open_hardware_holds(),
            quarantine=self._unresolved_incident(),
        )
        if reloaded is None:
            return result
        self._swap_config(reloaded)
        return result

    def _unresolved_incident(self) -> JsonObject | None:
        """This bench's open incident, or None when there is none.

        Separate from `open_hardware_holds` because it is a different fact: a
        quarantine can outlive every lease that produced it, and it is then
        standing with nothing held. A description reload is refused on it all
        the same: the operator is about to be asked to physically check the
        devices the incident names, and a name that meant another board by the
        time they read it is the one thing that check cannot survive.

        Only the standing kind refuses. An incident nobody has to check is one
        nobody is about to read a device name off, so there is nothing for a
        rename to invalidate."""
        if not self.coordinator.incident_stands:
            return None
        return {
            "quarantined": True,
            "quarantine_id": self.coordinator.quarantine_id,
            "cleanup_required": True,
            "cleanup_reasons": sorted({reason for lease in self.coordinator.leases.values() for reason in lease.cleanup_reasons()}),
        }

    def _swap_config(self, config: AgenticHILConfig) -> None:
        self.config = config
        self.coordinator.reconfigure(config)
        # `create_debugger_backend` dispatches on the bound probe's type, so a
        # config whose binding or type moved needs a different object and not a
        # different field. The old one is closed first: the reload is refused
        # while anything is held, so there is no session to lose here, and
        # dropping the object without closing it would leak whatever it opened.
        if self._owns_backend and _backend_kind(config) != _backend_kind(getattr(self.backend, "config", None)):
            self.backend.close()
            self.backend = create_debugger_backend(config)
        else:
            self.backend.reconfigure(config)
        self.artifacts.reconfigure(config)
        self.com_ports.reconfigure(config)
        self.can_buses.reconfigure(config)
        self.power_supplies.reconfigure(config)

    def hardware_lease_status(self) -> JsonObject:
        # A record this version cannot trust is answered with its own refusal,
        # the way every other tool that meets it answers, and not as a protocol
        # error a caller cannot tell from a broken server.
        #
        # A pure read, as its annotation says: a dead owner's record is reported
        # as found and settled by the next acquire, never here (#670).
        try:
            return self.coordinator.status(settle_dead_owner=False)
        except CoordinationError as error:
            return {"tool": "hardware_lease_status", "side_effect_committed": False, **error.result}

    def hardware_recover(self, operator_statement: str | None = None, accept_config_change: bool = False) -> JsonObject:
        """Clear this bench's quarantine, on its own or on a relayed statement.

        Before this tool a quarantine could be seen and explained over MCP and
        cleared nowhere but at a shell, so on a host that has no shell an agent
        watched a bench it could not return to service, including for incidents
        that had provably never touched a board.

        Two things gate it, and they are different in kind. `permissions
        .allow_recover` is authorization: this bench's operator decides whether an
        agent is in the recovery business at all, open by default like every grant
        since 0.8.0 and narrowable to false and not back, through the same
        one-way `project_config_set` as the rest.

        The class boundary is not authorization and no grant reaches it. Safe
        state (that a physical board is still and holds the firmware somebody
        expects) is a claim about the world, and the only entity that can make
        it is a person. That has not changed. What changed is who may carry the
        sentence: an agent in a chat window has a person on the other end of it,
        and telling that person to go find a shell, on a host that may not have
        one, was never protecting anything. It only meant the claim was made out
        of band and the ledger never saw it.

        So the boundary now reads: the agent may not *make* the claim, and may
        relay one. `operator_statement` is a string and not a boolean precisely
        because of that split: a boolean is a flag the caller sets for itself,
        which is why `confirm_safe_state` does not exist here and will not, while
        a sentence about a bench is something the caller has to have been given.
        Nothing here can verify it was; the tool's own description forbids
        inventing one, the refusal that asks for one says that doing so writes
        a false ledger record with the agent named as
        actor, and the ledger keeps `operator_statement_via_agent` distinct from
        an operator's own `operator_confirmation` so the two are never read as
        the same evidence afterwards. The operator's command line stays in every
        refusal as the direct route for when there is nobody to ask.

        The transition, when it is allowed, is the same `coordinator.recover`
        the CLI performs (one implementation, one set of marker-consistency
        checks, one ledger), with the actor and the attestation saying which of
        the two ways in was taken.

        `accept_config_change` is the second half of that sameness, and it is a
        boolean for the reason the paragraph above says `confirm_safe_state`
        cannot be one: it attests nothing about a board. It states that the
        difference between two configuration digests, both of which the refusal
        printed, has been looked at. The refusal named this override from the
        day it existed and the schema then refused the argument it named, so the
        one way forward the tool handed an agent dead-ended on the tool itself,
        for every incident older than a configuration edit, including the edit
        that granted `allow_recover` in the first place. It travels into the same
        ledger field the CLI writes, `config_change_accepted`, beside both
        digests.

        Idempotent, and honestly so: a bench with no open incident answers `ok`
        with `was_quarantined: false` rather than failing, the way `bench_run_stop`
        and `com_session_stop` do, so a second call after a successful one is
        free. An open incident that does not stand answers `ok` and
        `nothing_to_recover` too, and clears nothing, but it says
        `was_quarantined: true` and names the incident, because `lease-status`
        reports that bench quarantined under it and the two may not disagree.
        """
        # Read first, refuse second, and deliberately in that order. Reading this
        # bench's state needs no grant anywhere in this project, nothing is
        # cleared before the grant is checked, and a refusal that could not name
        # the incident would send the operator hunting for an id, on a host that
        # has no shell to run `lease-status` in, which is the situation this tool
        # exists for.
        try:
            status = self.coordinator.status()
        except CoordinationError as error:
            return {"tool": "hardware_recover", "side_effect_committed": False, **error.result}
        quarantine_id = status.get("quarantine_id")
        reasons = [reason for reason in status.get("cleanup_reasons", []) if isinstance(reason, str)]
        # Asked before the grant, because `allow_recover` gates the operator
        # route and this is not it: being told there is nothing to clear needs no
        # permission, and refusing the answer would send an agent hunting for a
        # shell to run a command that would do nothing. `incident_stands` comes
        # off the read above, so it is this bench's state and not a guess: an
        # incident that is open and owes no gate is one the next hardware call
        # answers for, and no signature moves it.
        if not status.get("incident_stands"):
            return nothing_standing_result(status)
        if not self.config.permissions.allow_recover:
            return {
                "ok": False,
                "tool": "hardware_recover",
                "error_type": "permission_denied",
                "permission": "permissions.allow_recover",
                "summary": "Clearing a quarantine over MCP is disabled by the authoritative config; the operator recovers this bench from the command line.",
                "quarantine_id": quarantine_id,
                "cleanup_reasons": reasons,
                "operator_command": recovery_operator_command(quarantine_id),
                "side_effect_committed": False,
                "retry_safe": False,
                **remediation_fields("permission_denied", "allow_recover"),
            }
        allowed = self.coordinator.agent_recoverable_reasons()
        # An incident with no named reason is not a reason class this can judge.
        # It goes to the operator with the rest, because "unnamed" is the one
        # thing an automatic clearance must never read as "harmless".
        physical = sorted(set(reasons) - allowed) if reasons else ["unnamed_incident"]
        # No sentence settles a broken audit. The reason names a ledger that
        # could not be written, and clearing it on a statement would put the
        # attestation into the very file whose failure raised the incident,
        # so this one family keeps the operator's own route, as it did before.
        audit_broken = sorted(reason for reason in reasons if "audit_broken" in reason)
        if audit_broken:
            # Answered the same with or without a statement, and never as a
            # missing one: a caller told to fetch a sentence that cannot help
            # asks the operator again and meets this refusal again. What clears
            # it is the operator's own command, so that is what the answer relays.
            command = recovery_operator_command(quarantine_id)
            return {
                "ok": False,
                "tool": "hardware_recover",
                "error_type": RECOVERY_PHYSICAL_CHECK_ERROR,
                "summary": (
                    "This quarantine names a broken audit trail, and no statement clears that: the attestation would go into "
                    "the very ledger whose failure raised it. The operator clears it by running operator_command at a shell."
                ),
                "next_step": f"Hand the operator this command to run at the bench, after they have checked the board: {command}",
                "quarantine_id": quarantine_id,
                "cleanup_reasons": reasons,
                "physical_check_reasons": physical,
                "audit_broken_reasons": audit_broken,
                "agent_clearable_reasons": sorted(allowed),
                "operator_command": command,
                "cleanup_required": True,
                "quarantined": True,
                "retry_safe": False,
                "side_effect_committed": False,
                **remediation_fields(RECOVERY_PHYSICAL_CHECK_ERROR, AUDIT_BROKEN_SCOPE),
            }
        if physical and operator_statement:
            # The operator answered, and the agent is relaying what they said.
            # This is not the agent attesting anything: it holds no opinion
            # about the board and the ledger does not record one. It records a
            # quoted person, under a label that stays distinct from a signature
            # made at the operator's own command line.
            cleared = self.coordinator.recover(
                safe_state_confirmed=True,
                quarantine_id=quarantine_id if isinstance(quarantine_id, str) else None,
                accept_config_change=accept_config_change,
                actor=RECOVERY_ACTOR_AGENT,
                via="mcp:hardware_recover",
                attestation=ATTESTATION_OPERATOR_VIA_AGENT,
                operator_statement=operator_statement,
            )
            if cleared.get("ok") is not True:
                return {**cleared, "cleanup_reasons": reasons, "operator_command": recovery_operator_command(quarantine_id)}
            return {**cleared, "was_quarantined": True, "cleared_reasons": reasons}
        if physical:
            # `quarantine_guidance` is attached by `call`, so the four facts the
            # signer needs travel with the command they are needed for.
            return {
                "ok": False,
                "tool": "hardware_recover",
                "error_type": RECOVERY_PHYSICAL_CHECK_ERROR,
                "summary": (
                    "This quarantine names a state only a person can speak for, so it needs an operator_statement: "
                    "ask the operator what state the bench is in and call again with their answer."
                    if reasons
                    else "This quarantine names no reason at all, so nothing here can classify it; an unnamed incident is the last "
                    "thing to read as harmless. Ask the operator what state the bench is in and call again with their answer."
                ),
                # The argument, not just the rule. A refusal that only says "a
                # person must do this" sends an agent looking for a shell it may
                # not have; what is actually needed is the person's sentence, and
                # the agent is talking to them.
                "next_step": (
                    "Ask the operator, in chat: is the board powered, still, and holding the firmware you expect? "
                    "Call hardware_recover again with operator_statement set to what they answered, in their words. "
                    "It is written to the recovery ledger verbatim, recorded as their statement relayed by you."
                ),
                "missing_argument": "operator_statement",
                "quarantine_id": quarantine_id,
                "cleanup_reasons": reasons,
                "physical_check_reasons": physical,
                "agent_clearable_reasons": sorted(allowed),
                # Said outright, because a reason this bench's own policy can
                # settle would otherwise read as needing a person: it does not,
                # it needs the predicate run, and the next hardware call runs it.
                "auto_recover_policy": status.get("auto_recover_policy"),
                "auto_recoverable": bool(status.get("auto_recoverable")),
                # The whole line, with this incident's id already in it.
                "operator_command": recovery_operator_command(quarantine_id),
                "cleanup_required": True,
                "quarantined": True,
                "retry_safe": False,
                "side_effect_committed": False,
                **remediation_fields(RECOVERY_PHYSICAL_CHECK_ERROR),
            }
        recovered = self.coordinator.recover(
            safe_state_confirmed=True,
            quarantine_id=quarantine_id if isinstance(quarantine_id, str) else None,
            accept_config_change=accept_config_change,
            actor=RECOVERY_ACTOR_AGENT,
            via="mcp:hardware_recover",
            attestation=ATTESTATION_NO_CONTACT_CLASS,
        )
        if recovered.get("ok") is not True:
            return {**recovered, "cleanup_reasons": reasons, "operator_command": recovery_operator_command(quarantine_id)}
        return {**recovered, "was_quarantined": True, "cleared_reasons": reasons}

    def open_hardware_holds(self) -> JsonObject | None:
        """What this server is holding, or None when it holds nothing.

        A configuration write while something is held would change the policy
        under an active lock: the mirror image of the rule that a run may only
        touch what it declared. Both a declared run and a lease taken outside one
        count: a COM session outlives `bench_run_stop` by design, so asking only
        whether a run is open would miss the case where a board is still held.

        `leases_under_incident` names the open leases registered under an
        incident that no live session holds: a call took each of them and could
        not give it back. No run declared them and no session stops them, so the
        refusals built from this name the incident they wait for instead of a
        stop call that frees nothing.
        """
        run = self.coordinator.run_status()
        leases = sorted(lease.lease_id for lease in self.coordinator.leases.values())
        if not run.get("run_active") and not leases:
            return None
        sessions = self._session_lease_ids()
        holds: JsonObject = {
            "run_active": bool(run.get("run_active")),
            "declared_devices": run.get("declared_devices") or [],
            "held_devices": run.get("held_devices") or [],
            "open_leases": leases,
            "leases_under_incident": sorted(
                lease.lease_id for lease in self.coordinator.leases.values() if lease.state in {"cleanup_required", "quarantined"} and lease.lease_id not in sessions
            ),
        }
        if run.get("run_label"):
            holds["run_label"] = run["run_label"]
        if run.get("run_started_at"):
            holds["run_started_at"] = run["run_started_at"]
        return holds

    def bench_run_start(self, payload: JsonObject | None = None) -> JsonObject:
        """Open a run that holds its devices across several calls.

        Without this the agent path had no run boundary at all: every MCP call
        took its device, released it at the end of the call, and left the board
        free between flash, reset and read. Decision 0018 promises the opposite
        (every device a run names is held for the run's duration), and that
        promise only held for `agentic-hil test-reactor` until now.

        The devices are resolved completely before anything is locked. Each
        attempt releases its tentative locks before waiting for a busy device
        and retrying. The run starts only after the complete set is acquired."""
        payload = payload or {}
        try:
            devices = resolve_devices(self.config, payload.get("devices"))
        except DeviceError as error:
            return {"tool": "bench_run_start", "side_effect_committed": False, **error.result}
        try:
            # The raw value, not `float()` over it. The mutex is the layer that
            # decides what a wait may be, and it rejects `bool` on purpose:
            # converting first handed it `1.0` for a `wait_s: true` nobody could
            # have meant, and handed it a `ValueError`/`TypeError` for a string
            # or a null that went straight past the handler below as a traceback.
            # The schema gate catches both over MCP; this method is also called
            # directly, and a conversion that only holds while something upstream
            # is watching is not a contract.
            wait_s = validated_wait(payload.get("wait_s", 0.0))
        except ConfigError as error:
            return {"tool": "bench_run_start", "side_effect_committed": False, "side_effect_status": "not_started", "hardware_state": "unchanged", "retry_safe": False, **error.to_dict()}
        try:
            return self.coordinator.begin_run(
                devices,
                label=str(payload["label"]) if payload.get("label") is not None else None,
                wait_s=wait_s,
            )
        except CoordinationError as error:
            return {"tool": "bench_run_start", "side_effect_committed": False, **error.result}

    def bench_run_stop(self) -> JsonObject:
        """Close the run and give the devices back.

        Idempotent: closing a run that is not open is how an agent recovers from
        losing track of its own state, so it answers instead of refusing.

        This is the interactive half of the run teardown, so it carries the same
        recovery seam the reactor's abort path does: an agent that drove its own
        steps and hit a failure ends its run here, and the bench it hands back
        should be one the next run can start on. The trigger is an incident still
        standing after the devices are released: an interactive run has no step
        list to read a verdict off, and an open incident is the same statement in
        the form this call can actually see."""
        declared = [item for item in (self.coordinator.run_status().get("declared_devices") or []) if isinstance(item, str)]
        try:
            stopped = self.coordinator.end_run()
        except CoordinationError as error:
            return {"tool": "bench_run_stop", "side_effect_committed": False, **error.result}
        recovery = self._recover_if_run_left_an_incident(True, declared)
        return stopped if recovery is None else {**stopped, "recovery": recovery}

    def _recover_if_run_left_an_incident(self, ended: bool, declared: list[str]) -> JsonObject | None:
        """The run teardown's trigger, shared by both interactive spellings.

        A declared run and an implicit single-action run end the same way, so
        they ask the same question in the same place rather than each carrying a
        copy of it: is an incident still standing now the devices are back? That
        is the failure signal an interactive run has (there is no step list to
        read a verdict off), and the implicit run inherits it unchanged, which is
        what makes a bare effect call abort and recover exactly as the same call
        does between `bench_run_start` and `bench_run_stop`.

        Returns the run result's `recovery` block, or None when there was nothing
        to recover from."""
        if not ended or not self.coordinator.blocked:
            return None
        return self.recover_after_failed_run(declared)

    def _what_the_run_left_held(self, result: JsonObject) -> JsonObject:
        """`bench_run_stop`'s account of what is still held, read once the call is over.

        The coordinator gives one when the run ends, and the run's teardown and
        the end of the call both come after that: a call inside the run that
        failed into an incident keeps its lease until one of them ends the
        incident and gives the lease back. Read again here, the account names
        what holds the bench when the call returns, which is what `lease-status`
        shows right after it, and the advice to stop sessions goes with the
        leases a live COM, CAN or debug session holds, since stopping a session
        frees only those."""
        if not isinstance(result, dict) or result.get("ok") is not True:
            return result
        released = result.get("released_devices")
        described = {key: value for key, value in result.items() if key not in ("open_leases", "still_held_devices")}
        return {**described, **self.coordinator.leases_still_open(len(released) if isinstance(released, list) else 0, self._session_lease_ids())}

    def _session_lease_ids(self) -> frozenset[str]:
        """The leases a live COM, CAN or debug session holds, by id.

        Stopping a session gives back its lease and no other, so these are the
        leases a caller frees by stopping one, and the only ones an ended
        incident leaves `active` that nothing here may give back: the session is
        still there, still usable, and still the thing that gives its device
        back."""
        leases: list[object] = [session.lease for session in self.com_ports.sessions.values()]
        leases.extend(session.lease for session in self.can_buses.sessions.values())
        if self._debug_lease is not None:
            leases.append(self._debug_lease)
        return frozenset(lease.lease_id for lease in leases if isinstance(lease, HardwareLease))

    def bench_run_status(self) -> JsonObject:
        return self.coordinator.run_status()

    def test_reactor_run(self, payload: JsonObject) -> JsonObject:
        """Run a plan, or start one detached, on the configuration this server holds.

        The whole of what this adds to the command line is the binding: the CLI
        runs the plan against the configuration it discovers from the working
        directory a person is standing in, and this runs it against the one this
        server was started on. Everything after that is the same code: the same
        plan loader, the same workspace check on the path, the same lock
        declaration, the same per-step permissions, the same report. So there is
        no capability here that `agentic-hil test-reactor` did not already have,
        and nothing an agent can reach through this that it could not reach by
        shelling out. The point is that it no longer has to.

        The two refusals the command line prints and exits non-zero on are
        returned rather than raised, and unchanged: a plan that does not load, or
        resolves outside `workspace_root`, and a coordination failure the run
        could not answer for itself.

        One refusal is this server's own, because only this server can see it.
        A plan is a run of its own and takes the devices it names up front, and
        an agent that opened `bench_run_start` on this server already has a run
        open: the plan used to meet that hold as `device_busy` naming this
        process's own pid, with the catalogue's advice to wait for another
        owner's run to end, which is a run that ends when this agent ends it.
        It is `run_already_active`, the one-run-per-owner answer, decided here
        before anything is spawned or locked, so the detached form is refused
        the same way and leaves no worker and no record behind.
        """
        if self.coordinator.run_active:
            run = self.coordinator.run_status()
            label = f" ({run['run_label']})" if run.get("run_label") else ""
            return {
                "ok": False,
                "tool": "test_reactor_run",
                "error_type": "run_already_active",
                "summary": (
                    f"This session already holds an open run through `bench_run_start`{label}, and a test plan is a run of its own "
                    "that takes the devices it names up front; end the open run with `bench_run_stop`, then run the plan."
                ),
                "declared_devices": run.get("declared_devices"),
                "run_label": run.get("run_label"),
                "run_started_at": run.get("run_started_at"),
                "next_step": "Call `bench_run_stop`, then `test_reactor_run` again; the plan declares and holds every device it names for itself.",
                "retry_safe": False,
                "side_effect_committed": False,
                "side_effect_status": "not_started",
                "hardware_state": "unchanged",
                **remediation_fields("run_already_active"),
            }
        # Deferred, and it has to be: `reactorrun` reaches the reactor, which
        # imports this module, so the import cannot stand at the top of this file.
        # Nothing is paid for it at startup either, since a server that is never
        # asked to run a plan never loads the reactor.
        from agentic_hil.reactorrun import run_plan, start_plan_detached

        path = payload.get("test_config_path")
        test_config_path = path if isinstance(path, str) else None
        try:
            if payload.get("detach") is True:
                return start_plan_detached(self.config, test_config_path)
            return run_plan(self.config, test_config_path, return_failed_report=True)
        except ConfigError as error:
            return {"tool": "test_reactor_run", "side_effect_committed": False, **error.to_dict()}
        except CoordinationError as error:
            return {"tool": "test_reactor_run", "side_effect_committed": False, **error.result}

    def test_reactor_status(self, payload: JsonObject) -> JsonObject:
        """What a run handle is doing, or what handles this bench knows."""
        handle = payload.get("run")
        try:
            return run_status(self.config, handle if isinstance(handle, str) else None)
        except ConfigError as error:
            return {"tool": "test_reactor_status", "side_effect_committed": False, **error.to_dict()}

    def test_reactor_stop(self, payload: JsonObject) -> JsonObject:
        """Ask a run to end after the step it is in."""
        try:
            return request_run_stop(self.config, str(payload.get("run", "")))
        except ConfigError as error:
            return {"tool": "test_reactor_stop", "side_effect_committed": False, **error.to_dict()}

    def _poison_quietly(self, reason: str, error: object | None = None, *, audit_broken: bool = False) -> Exception | None:
        """Quarantine the coordinator without letting a coordination failure mask the primary hardware error."""
        try:
            self.coordinator.poison(reason, error, audit_broken=audit_broken)
        except Exception as poison_error:
            return poison_error
        return None

    @staticmethod
    def _bootstrap_selection(result: JsonObject) -> tuple[str | None, str | None]:
        """The entry and probe an adoption's bootstrap read selected, for recovery to bind to.

        Only an adoption/create/init read carries a `hardware_discovery` block, and
        only such a read selects a physical probe the startup backend may not be
        bound to. Every other call's incident is raised on the configured probe the
        startup backend already targets, so this returns ``(None, None)`` and
        recovery keeps that backend.

        The probe is the enumerated spelling, never the folded resource id: it is
        what a toolchain's serial selector (`adapter serial`, `hla_serial`, `sn=`) is matched against, so a
        case-folded copy could select nothing. The entry is the `debugger_id` the
        read named: a configuration with several debuggers is loaded unbound, so the
        probe alone cannot say which toolchain and grants to recover the board
        under. The two travel together and both come off the adoption result."""
        if not isinstance(result, dict):
            return None, None
        discovery = result.get("hardware_discovery")
        if not isinstance(discovery, dict):
            return None, None
        probe_id = discovery.get("probe_id")
        probe = probe_id if isinstance(probe_id, str) and probe_id else None
        debugger_id = result.get("debugger_id")
        debugger = debugger_id if isinstance(debugger_id, str) and debugger_id else None
        return debugger, probe

    def _recovery_config(self, selected_probe: str | None, selected_debugger: str | None) -> AgenticHILConfig | None:
        """The config a recovery action drives, bound to the entry and probe that raised it.

        Returns None to mean "keep the startup config and its backend": there is no
        ``selected_probe``, or the startup config already targets exactly it. Any
        other answer is a throwaway config bound to the probe the read left in an
        unknown state, and it is both the permission the recovery is checked against
        and the binding its backend is built from.

        Two shapes need binding. When the startup config is bound to one entry, a
        ``selected_probe`` that does not fold equal to that entry's configured id is
        the read giving its `probe_id` argument precedence, or an unbound entry that
        gave the startup backend no selector at all: the entry is kept and only its
        probe is re-pointed. When the startup config is unbound -- a file with
        several debuggers, deliberately loaded with `config.debugger is None` -- the
        `probe_id` alone names no toolchain, so the entry adoption selected
        (``selected_debugger``) is bound with `bind_debugger` and then pointed at the
        probe. Recovering through the startup binding in either case would reset, and
        clear the incident from, the wrong board or no particular board at all.

        A configuration with no debugger to name (none configured, or the read
        named none) has nothing to bind a probe onto, so the startup config stands."""
        if selected_probe is None:
            return None
        debugger = self.config.debugger
        if debugger is not None:
            if debugger.probe_id is not None and fold_hardware_id(debugger.probe_id) == fold_hardware_id(selected_probe):
                return None
            recovery_config = replace(self.config, debugger=replace(debugger, probe_id=selected_probe))
            copy_pending_description_restarts(self.config, recovery_config)
            return recovery_config
        if selected_debugger is None or selected_debugger not in self.config.debuggers:
            return None
        bound = bind_debugger(self.config, selected_debugger)
        assert bound.debugger is not None  # bind_debugger sets it or raises
        recovery_config = replace(bound, debugger=replace(bound.debugger, probe_id=selected_probe))
        copy_pending_description_restarts(bound, recovery_config)
        return recovery_config

    def _recovery_backend(self, recovery_config: AgenticHILConfig | None) -> tuple[DebuggerBackend, bool]:
        """The backend a recovery action drives, and whether this call owns it.

        The startup backend is kept when there is nothing to rebind
        (``recovery_config`` is None; see `_recovery_config`), and when the backend
        was injected: an injected one is the caller's, not ours to rebuild (see
        `__init__`). Otherwise a backend is built for exactly the bound
        ``recovery_config``. Building one spawns no process and opens no probe (its
        work is in its calls), and the caller closes it."""
        if recovery_config is None or not self._owns_backend:
            return self.backend, False
        return create_debugger_backend(recovery_config), True

    def _reset_grant_withheld(self, selected_probe: str | None, selected_debugger: str | None) -> bool:
        """Whether a missing `allow_reset` is what left this incident standing.

        True in one shape only: the recovery had everything it needed except the
        grant for the physical act. The bench's policy asks for reset_halt, the
        open incident is a single reason that only a reset into halt settles (a
        re-read would have run and settled it otherwise), and the entry this call
        selected does not grant `allow_reset`.

        The refusal then names it `allow_reset_missing`, the word the run
        teardown's recovery block already uses for a reset its probe withholds,
        because it is the same withholding read at a different seam: the operator
        has the same single decision either way, to grant the reset on that entry
        or to go to the board. The entry it applies to is the `debugger_id` the
        refusal already carries.

        Asked before the stand-down, which ends the incident this reads."""
        config = self._recovery_config(selected_probe, selected_debugger) or self.config
        debugger = config.debugger
        if config.recovery.auto_recover != "reset_halt" or debugger is None or debugger.permissions.allow_reset:
            return False
        if not config.probe_allowed():
            # A bench that may not read the probe either was not stopped by this
            # grant alone, and naming one withholding as the reason would send an
            # operator to grant a reset that still could not run.
            return False
        reason = self.coordinator.retryable_incident(RECOVERY_ACTION_REASONS)
        return reason is not None and reason not in RETRYABLE_CLEANUP_REASONS

    def _attempt_machine_recovery(self, selected_probe: str | None = None, selected_debugger: str | None = None) -> JsonObject | None:
        """Clear a recoverable incident without an operator, or refuse to.

        Two safe-state predicates, and the weakest one that can settle the open
        reason is the one that runs. Both first reap this owner's leftover
        debugger processes. `readonly_probe` then re-reads the probe through
        probe_target, which connects without resetting on every backend but
        esptool (OpenOCD `init; targets`, pyOCD `status`, ST-Link `-HOTPLUG`),
        so it cannot change the state it is attesting to. esptool reads an ESP32
        only by resetting it into its ROM bootloader (`probe_resets_target`), so
        that board has no read-only predicate, and a reason only a re-read was
        to settle is left to stand down. `reset_halt` additionally drives the target
        into a defined halted state first, which is what settles an unconfirmed
        flash, reset, or session start: a physical act, gated on the bench's
        recovery.auto_recover policy and on the allow_reset of the entry it will
        be driven through.

        ``selected_probe`` and ``selected_debugger`` are the physical probe and
        the configured entry the just-finished call quarantined, when the call named
        them -- an adoption bootstrap read does. The reset and probe run through a
        backend bound to exactly that entry and probe, so the incident is both
        settled and cleared from the board that raised it and no other; without them
        the startup binding could reset, and clear the incident from, a different
        probe, or (a multi-debugger file loaded unbound) refuse through the startup
        `UnboundDebuggerBackend` and settle nothing at all. That same bound config
        is every permission this recovery is checked against, in both directions:
        an unbound service config neither withholds a read the selected entry in
        fact grants, nor lends the reset predicate a grant that entry withholds,
        because an unbound config carries neither. Every other incident is raised
        on the configured probe the startup backend already targets, so both being
        None keeps that backend and config.

        Returns the recovery report, or None when the incident is not machine
        recoverable or a predicate did not confirm the safe state."""
        # Resolved first, and once: it is the grant the recovery is authorized by,
        # the grant the reasons it may settle are derived from, and the binding its
        # backend is built from, so the three can never disagree about which board
        # is being driven or about what may be done to it. Deriving the reason set
        # from the unbound service config was exactly that disagreement: it admits
        # the reset set on `debugger is None`, so a selected entry's `allow_reset:
        # false` did not stop the reset the bound backend then performed.
        self._machine_recovery_ran = False
        recovery_config = self._recovery_config(selected_probe, selected_debugger)
        authority = recovery_config or self.config
        allowed = self.coordinator.recoverable_reasons(authority)
        reason = self.coordinator.retryable_incident(allowed) if allowed else None
        if reason is None or not authority.probe_allowed():
            return None
        # Never drive the board for a reason a re-read already settles: the
        # stronger predicate is a physical act, not a default.
        needs_reset = reason not in RETRYABLE_CLEANUP_REASONS
        if not needs_reset and probe_resets_target(authority):
            # Nor call a reset a re-read. A probe through esptool resets the
            # chip, so nothing here can settle a reason that asked for no
            # physical act. Nothing is held, counted or driven for it, and the
            # incident stands down when the call ends.
            return None
        # The probe is held before anything is counted, reaped or driven. A probe
        # another workspace holds refuses the recovery the way it refuses a call,
        # and that refusal is no attempt: the bound on attempts is for a
        # predicate that ran and did not confirm, not for a board that was never
        # this call's to drive.
        try:
            hold = self._hold_probe_for_recovery(authority)
        except CoordinationError:
            return None
        with hold:
            if not self._machine_recovery_attempt_allowed():
                return None
            if cleanup_registered_processes(owner_marker=self.coordinator.owner_marker):
                return None
            backend, owns_backend = self._recovery_backend(recovery_config)
            # From here on a predicate is driven, and whatever it answers (or
            # raises) the attempt has run.
            self._machine_recovery_ran = True
            try:
                if needs_reset:
                    reset = self._invoke_dispatch(lambda: recovery_reset_halt(backend))
                    if not overall_success(reset):
                        return None
                verification = self._invoke_dispatch(backend.probe_target)
            finally:
                # A backend built for this recovery holds no session and spawns its
                # work in its calls, so closing it only drops the throwaway object.
                if owns_backend:
                    backend.close()
        if not overall_success(verification) or verification.get("target_detected") is not True:
            return None
        policy = self.config.recovery
        record: JsonObject = {
            "ok": True,
            "tool": "hardware_recover",
            "recovery": "machine_attested",
            "reason": reason,
            "quarantine_id": self.coordinator.quarantine_id,
            "safe_state_confirmed": True,
            "processes_reaped": True,
            "safe_state_predicate": "reset_halt" if needs_reset else "readonly_probe",
            "auto_recover_policy": policy.auto_recover,
            "auto_recover_policy_source": "config" if policy.auto_recover_explicit else "default",
            "summary": (
                "Target was reset into a halted state, verified, and the incident cleared without operator attestation."
                if needs_reset
                else "Cleanup state was verified by a read-only probe re-read and cleared without operator attestation."
            ),
            "verification": {"tool": verification.get("tool"), "backend": verification.get("backend"), "target_detected": True},
        }
        if needs_reset and not policy.auto_recover_explicit and claim_auto_recover_default_warning(self.config):
            record["warnings"] = [
                "recovery.auto_recover is not named in the authoritative config, so it defaulted to reset_halt and this "
                "recovery reset the target without an operator. Set recovery.auto_recover explicitly to choose this bench's policy."
            ]
        # Evidence first: a quarantine must never be cleared without a durable
        # record of what attested the safe state, so a failed audit write aborts
        # the recovery instead of silently unblocking the hardware.
        report = write_report(self.config, record)
        if report.get("audit_ok") is False:
            self._poison_quietly("machine_recovery_audit_broken", audit_broken=True)
            return None
        # The same line the run teardown and a recovery-class call write, because
        # this is the same event: a recovery action ran, its predicate confirmed,
        # and the incident ended on that evidence. Which of the three asked for
        # it is not what an audit of a quarantine that ended without a person
        # needs to distinguish, and spelling this one differently said the safe
        # state came from a reason class when a reset had established it.
        if not self.coordinator.resolve_retryable_incident(
            reason,
            allowed=allowed,
            via=RECOVERY_ACTION_VIA,
            attestation=ATTESTATION_RECOVERY_ACTION,
        ):
            return None
        self._release_recovered_leases()
        return report

    def _hold_probe_for_recovery(self, config: AgenticHILConfig) -> RecoveryHold:
        """Hold the probe a recovery action drives through ``config``, or raise CoordinationError.

        The resources are the ones a call driving that probe leases. A config
        with no debugger bound names no probe, and its backend refuses whatever
        the recovery asks of it, so the hold is empty."""
        resources = (
            debugger_effect_resources(config, include_discovery=not probe_resets_target(config))
            if config.debugger is not None else ()
        )
        return self.coordinator.hold_for_recovery(resources)

    def recover_after_failed_run(self, devices: list[str] | None = None) -> JsonObject:
        """Put the bench back into a state the next run can start from.

        This is the run teardown's recovery seam. A run that failed has already
        delivered its verdict (the failure is the result, and nothing here
        changes it), so what is left to do is leave the bench usable instead of
        leaving a padlock on it for a person to come and take off. The actions
        are the ones `_attempt_machine_recovery` performs on the acquire path:
        reap this owner's leftover debugger processes, drive the target into a
        halted state where the bench's policy and the probe's grants allow it,
        and re-read the probe to see that it answers.

        It runs whether or not the failure raised an incident, because the two
        cases want the same thing: a step that failed on an assertion leaves a
        board in whatever state the test drove it to, and the next run should not
        inherit it. When there *is* an incident and the actions performed the
        thing it named as unconfirmed, the incident is resolved here too. See
        `RECOVERY_ACTION_REASONS` for which reasons that covers and why the
        `audit_broken` families are not among them.

        The actions run under a hold on the probe they drive, taken the way a
        call driving it takes one. A probe another owner holds, through a run, a
        call or an incident, is not this teardown's to reset or re-read: nothing
        is driven, and the block names `probe_held_elsewhere` and the refusal.

        Returns the run result's `recovery` block. It never raises: a fault
        inside recovery must not replace the run's own verdict with a crash."""
        block: JsonObject = {"attempted": False, "actions": [], "outcome": "skipped"}
        if devices:
            block["devices"] = sorted(devices)
        policy = self.config.recovery
        block["auto_recover_policy"] = policy.auto_recover
        block["auto_recover_policy_source"] = "config" if policy.auto_recover_explicit else "default"
        withheld = self._recovery_withheld_reason()
        if withheld is not None:
            reason, summary = withheld
            return {**block, "reason_not_attempted": reason, "summary": summary}
        try:
            try:
                hold = self._hold_probe_for_recovery(self.config)
            except CoordinationError as refusal:
                refused = f"{refusal.result.get('error_type')}: {str(refusal.result.get('summary', '')).rstrip('.')}"
                return {
                    **block,
                    "reason_not_attempted": "probe_held_elsewhere",
                    "summary": f"The probe this recovery would drive could not be held ({refused}), so nothing was driven and the target was left in whatever state the failed run put it in.",
                }
            return {**block, **self._perform_recovery_actions(hold)}
        except Exception as error:
            # Same rule as the acquire path: recovery may unblock hardware, so a
            # fault inside it fails closed. The incident, if there is one, stays.
            self._poison_quietly("run_recovery_failed", error, audit_broken=isinstance(error, (ConfigError, OSError)))
            return {
                **block,
                "attempted": True,
                "outcome": "error",
                "summary": f"Recovery after the failed run raised {type(error).__name__} and the bench was left held.",
            }

    def _recovery_withheld_reason(self) -> tuple[str, str] | None:
        """Why no recovery action will run, or None. Named in the run result.

        A bench that withholds recovery is a bench somebody has to attend to by
        hand, so the result says which setting made that choice rather than
        reporting an attempt that quietly did nothing."""
        policy = self.config.recovery
        if policy.auto_recover == "off":
            return (
                "auto_recover_policy_off",
                "recovery.auto_recover is off, so this bench takes no recovery action after a failed run.",
            )
        if not self.config.probe_allowed():
            return (
                "probe_not_permitted",
                "No configured probe may be read, so nothing here can establish what state the target is in.",
            )
        debugger = self.config.debugger
        if policy.auto_recover == "reset_halt" and (debugger is None or not debugger.permissions.allow_reset):
            return (
                "allow_reset_missing",
                "recovery.auto_recover asks for reset_halt but this probe does not grant allow_reset, so the target "
                "was left in whatever state the failed run put it in.",
            )
        if policy.auto_recover != "reset_halt" and probe_resets_target(self.config):
            # The re-read a readonly policy allows is a reset on this board, and
            # a policy that drives nothing physical is not overridden by a probe
            # that would.
            return (
                "probe_resets_target",
                f"recovery.auto_recover is {policy.auto_recover}, which drives nothing physical, and esptool reads an "
                "ESP32 only by resetting it into its ROM bootloader, so the target was not re-read and was left in "
                "whatever state the failed run put it in.",
            )
        return None

    def _perform_recovery_actions(self, hold: RecoveryHold) -> JsonObject:
        """Drive the recovery under the hold, give it back, then settle any incident.

        Settling takes the incident's own locks, and the probe can be among
        them, so the hold ends first."""
        with hold:
            actions = self._drive_recovery_actions()
        if actions.get("outcome") != "recovered":
            return actions
        return {**actions, **self._settle_incident_after_recovery(actions.get("safe_state_predicate") == "reset_halt")}

    def _drive_recovery_actions(self) -> JsonObject:
        """Reap, reset into halt, re-read the probe."""
        actions: list[str] = ["reap_processes"]
        result: JsonObject = {"attempted": True, "actions": actions}
        if cleanup_registered_processes(owner_marker=self.coordinator.owner_marker):
            return {
                **result,
                "outcome": "failed",
                "failed_action": "reap_processes",
                "summary": "Leftover debugger processes from this owner could not be reaped, so no target action followed.",
            }
        reset_halt = self.config.recovery.auto_recover == "reset_halt"
        if reset_halt:
            actions.append("reset_halt")
            reset, retried_on = self._reset_halt_for_recovery()
            attempts = len(retried_on) + 1
            result["reset_halt_attempts"] = attempts
            if retried_on:
                result["reset_halt_retried_on"] = retried_on
            failed_check = failed_success_check(reset)
            if failed_check is not None:
                failure = self._recovery_action_failed(
                    result,
                    "reset_halt",
                    failed_check,
                    # Only the `ok` check says the confirmation did not arrive.
                    # Under every other one the backend confirmed the halt off
                    # the line it looks for and the log it wrote carries that
                    # line, so the target is halted: the recovery still fails,
                    # because what failed is unresolved, but the verdict says
                    # which check failed and leaves the board's state standing
                    # instead of denying it (#389).
                    "The target did not confirm a reset into halt, so the bench stays as the failed run left it."
                    if failed_check == "ok"
                    else f"The target confirmed the reset into halt, but {recovery_check_clause(failed_check)}, so the incident stands even though the target is halted.",
                    reset,
                )
                return self._with_reset_halt_evidence(failure, reset, attempts)
        actions.append("probe_target")
        verification = self._invoke_dispatch(self.backend.probe_target)
        detected = verification.get("target_detected") is True
        failed_check = failed_success_check(verification)
        if failed_check is not None or not detected:
            return self._recovery_action_failed(
                result,
                "probe_target",
                failed_check,
                # The same split one action later: a probe that answered with a
                # detected target and then failed a check about its own result
                # did not fail to find the target, and saying it did would send
                # an operator to the wiring for an audit that could not be
                # written.
                "The probe did not report a detected target after the recovery action."
                if not detected or failed_check is None or failed_check == "ok"
                else f"The probe detected the target after the recovery action, but {recovery_check_clause(failed_check)}, so the incident stands.",
                verification,
            )
        result["safe_state_predicate"] = "reset_halt" if reset_halt else "readonly_probe"
        return {**result, "outcome": "recovered"}

    def _reset_halt_for_recovery(self) -> tuple[JsonObject, list[str]]:
        """The recovery's reset into halt, tried again while the probe re-enumerates (#621).

        Killing OpenOCD in the middle of a flash leaves the in-circuit debugger
        coming back for a moment, and a reset sent into that moment is refused by
        the adapter driver before any target is addressed. Only those refusals
        (`openocd_probe_reenumerating_line`) are tried again, on the bounded
        backoff of `RECOVERY_RESET_RETRY_DELAYS_S`; any other answer is the
        answer. Returns the last result and the line of every attempt that was
        tried again."""
        reset = self._invoke_dispatch(lambda: recovery_reset_halt(self.backend))
        retried_on: list[str] = []
        for delay in RECOVERY_RESET_RETRY_DELAYS_S:
            line = openocd_probe_reenumerating_line(reset)
            if line is None:
                break
            retried_on.append(line)
            recovery_reset_retry_sleep(delay)
            reset = self._invoke_dispatch(lambda: recovery_reset_halt(self.backend))
        return reset, retried_on

    @staticmethod
    def _with_reset_halt_evidence(failure: JsonObject, reset: JsonObject, attempts: int) -> JsonObject:
        """A failed reset into halt, with the attempts made and the backend's own line in its summary."""
        summary = str(failure.get("summary") or "")
        if attempts > 1:
            summary += f" It made {attempts} attempts while the in-circuit debugger was re-enumerating."
        line = backend_error_line(reset)
        if line is not None:
            failure["backend_error_line"] = line
            summary += f" The backend's line: {line}"
        failure["summary"] = summary
        return failure

    @staticmethod
    def _recovery_action_failed(result: JsonObject, action: str, failed_check: str | None, summary: str, source: JsonObject) -> JsonObject:
        """One recovery action that did not come back a success.

        `failed_check` names the `overall_success` check the action's result
        failed, so the block says what stopped the recovery rather than leaving
        a reader to take the worst reading of the summary. It travels beside the
        action's own audit status, because the check the verdict names is often
        `audit_ok`, and a block that named that check without the error line
        behind it would send an operator looking for evidence this result
        already holds."""
        failure: JsonObject = {**result, "outcome": "failed", "failed_action": action, "summary": summary}
        if failed_check is not None:
            failure["failed_check"] = failed_check
        return merge_audit_status(failure, source)

    def _settle_incident_after_recovery(self, reset_halt: bool) -> JsonObject:
        """Clear the incident the run was standing under, if the actions answered it.

        A read-only re-read only settles what a re-read can settle; a verified
        reset into halt settles everything but the `audit_broken` families. The
        distinction is the same one the acquire path draws, and it is the whole
        reason the wide set is not simply handed to every caller.

        "The incident the run raised" and "the incident the run inherited" are
        the same thing here, deliberately. A dead owner's unconfirmed cleanup is
        exactly what the reset just erased, so an incident this owner adopted
        ends on the same evidence as one its own lease raised; what the previous
        process failed to confirm is not a fact about the board any more."""
        allowed = RECOVERY_ACTION_REASONS if reset_halt else RETRYABLE_CLEANUP_REASONS
        reason = self.coordinator.retryable_incident(allowed)
        if reason is None:
            if not self.coordinator.blocked:
                return {"incident_resolved": False, "incident_open": False}
            return {
                "incident_resolved": False,
                "incident_open": True,
                "incident_summary": "The incident this run raised is not one a recovery action settles; it needs the operator's route.",
                "quarantine_id": self.coordinator.quarantine_id,
            }
        quarantine_id = self.coordinator.quarantine_id
        if not self.coordinator.resolve_retryable_incident(
            reason,
            allowed=allowed,
            via=RECOVERY_ACTION_VIA,
            attestation=ATTESTATION_RECOVERY_ACTION,
        ):
            return {"incident_resolved": False, "incident_open": True, "quarantine_id": quarantine_id}
        self._release_recovered_leases()
        reblocked = self._lease_release_reblocked()
        if reblocked is not None:
            return reblocked
        return {"incident_resolved": True, "incident_open": False, "resolved_reason": reason, "resolved_quarantine_id": quarantine_id}

    def _settle_after_recovery_class_call(self, name: str, blocked_before: bool, result: JsonObject) -> JsonObject:
        """Let a recovery-class call that succeeded clear the incident it ran under.

        The call is the predicate. Nothing else here attests anything: the reset
        that came back confirmed, or the probe that reported a detected target,
        is the same evidence the acquire path's own recovery collects, arrived at
        because the agent asked for it instead of because a gate ran it. So the
        incident ends the same way, with the same ledger line.

        Silent on failure by design: a recovery-class call whose incident could
        not be cleared still returns its own result. The bench stays held and the
        next call says so; swallowing the call's answer to report a bookkeeping
        problem would lose the thing the caller actually asked for."""
        if not blocked_before or name not in recovery_class_tools() or not isinstance(result, dict):
            return result
        allowed = recovery_class_settles(name, result)
        if allowed is None:
            return result
        reason = self.coordinator.retryable_incident(allowed)
        if reason is None:
            return result
        quarantine_id = self.coordinator.quarantine_id
        try:
            resolved = self.coordinator.resolve_retryable_incident(
                reason,
                allowed=allowed,
                via=RECOVERY_ACTION_VIA,
                attestation=ATTESTATION_RECOVERY_ACTION,
            )
        except Exception:
            return result
        if not resolved:
            return result
        self._release_recovered_leases()
        reblocked = self._lease_release_reblocked()
        if reblocked is not None:
            # The reason cleared, but giving the lease back could not be confirmed
            # and a fresh incident re-quarantined the bench. Forcing
            # `cleanup_required`/`quarantined` to false here would tell a caller to
            # continue on a bench `hardware_lease_status` still shows as held.
            return {**result, **reblocked}
        # The envelope was stamped while the incident still stood; saying
        # `cleanup_required` on the call that just ended it would send a caller
        # looking for a quarantine that is no longer there.
        return {
            **result,
            "cleanup_required": False,
            "quarantined": False,
            "incident_resolved": True,
            "resolved_reason": reason,
            "resolved_quarantine_id": quarantine_id,
        }

    def _machine_recovery_attempt_allowed(self) -> bool:
        """Bound recovery attempts per incident.

        Recovery can drive the target, and a refused attempt leaves the
        quarantine standing, so every later call would retry it. A flapping probe
        must not translate into an unbounded series of resets."""
        incident = self.coordinator.quarantine_id
        if incident != self._machine_recovery_incident:
            self._machine_recovery_incident = incident
            self._machine_recovery_attempts = 0
        if self._machine_recovery_attempts >= self.config.recovery.max_attempts:
            return False
        self._machine_recovery_attempts += 1
        return True

    def _release_recovered_leases(self) -> bool:
        """Drop every lease handle the cleared incident left behind.

        Machine recovery only runs while no lease is active and it reaps this
        owner's debugger processes, so any debug session is definitively gone.
        Keeping its handle would let a later call act as if a live session were
        still attached to the board. Dropping the service's own handle is not
        enough on its own, though: the backend that actually owns the session
        object (`GdbDebugSessions.session`) is told to discard it too, or a
        session left `cleanup_required` with `hardware_state_unconfirmed` set
        stays on file there and keeps refusing `debug_start_session` with
        `session_already_active` even after the coordinator considers the
        incident it raised settled.

        The handles are not all the incident held. Ending it set every lease it
        held back to `active`, still registered, and a lease the service keeps no
        handle on, such as the one an adoption read or a COM call took, goes back
        here too: the call that took it is over, and a lease left registered is
        a hold nothing ends, since no run declared it and no session stops it.

        Returns whether every release confirmed. `HardwareLease.release()` fails
        closed: a release that cannot persist its own record re-quarantines the
        bench under a fresh `lease_release_unconfirmed` incident, and a caller
        that stamped `incident_resolved: true` regardless would contradict what
        `hardware_lease_status` then reports."""
        handles: list[HardwareLease] = []
        for lease in (self._debug_lease, self._quarantined_lease):
            if lease is not None and not any(lease is held for held in handles):
                handles.append(lease)
        if self._debug_lease is not None:
            debug_sessions = getattr(self.backend, "_debug", None)
            if debug_sessions is not None:
                debug_sessions.discard_after_recovery()
        self._debug_lease = None
        self._quarantined_lease = None
        if self._debug_artifact is not None:
            self.artifacts.release_stage(self._debug_artifact)
            self._debug_artifact = None
        released = True
        for lease in handles:
            if not lease.release():
                released = False
        if not self._give_back_leftover_leases():
            released = False
        return released

    def _give_back_leftover_leases(self) -> bool:
        """Release every `active` lease no live session holds, and say whether each release confirmed.

        Asked once an incident has ended, by a recovery or a stand-down, which
        sets the leases it held back to `active` with the call that took them
        over. A lease a live session holds is the exception and the only one."""
        sessions = self._session_lease_ids()
        released = True
        for lease in list(self.coordinator.leases.values()):
            if lease.state != "active" or lease.lease_id in sessions:
                continue
            if not lease.release():
                released = False
        return released

    def _lease_release_reblocked(self) -> JsonObject | None:
        """The open-incident envelope when giving the leases back re-quarantined the bench.

        Inspected after `_release_recovered_leases`, and the coordinator's own
        final state is the authority: a release that could not be confirmed fails
        closed, so if the coordinator is blocked again the incident this run
        raised was cleared but the bench is not free: a new
        `lease_release_unconfirmed` incident stands in its place. Reporting
        success here would tell a caller to continue on a quarantined bench, so
        this returns the new open incident's cleanup/quarantine fields instead;
        `None` when the release confirmed and the bench really is clear."""
        if not self.coordinator.blocked:
            return None
        reasons = sorted({reason for lease in self.coordinator.leases.values() for reason in lease.cleanup_reasons()})
        return {
            "incident_resolved": False,
            "incident_open": True,
            "cleanup_required": True,
            "quarantined": True,
            "quarantine_id": self.coordinator.quarantine_id,
            "cleanup_reasons": reasons,
            "incident_summary": "The incident this run raised was cleared, but returning its hardware lease could not be confirmed, so the bench stays quarantined under a new incident.",
        }

    def _invoke_dispatch(self, callback) -> JsonObject:
        self._dispatch_depth += 1
        try:
            with managed_process_owner(self.coordinator.owner_marker):
                return callback()
        finally:
            self._dispatch_depth -= 1

    def _debug_permission_failure(self, name: str, args: JsonObject) -> JsonObject | None:
        if name == "flash_firmware":
            permissions = self.debugger_permissions
            if not permissions.allow_flash or permissions.allow_raw_debugger_commands or permissions.allow_mass_erase:
                return self._invoke_dispatch(lambda: self.flash_firmware(args))
            if args.get("reset_after_flash") is True and not self.debugger_permissions.allow_reset:
                return self._invoke_dispatch(lambda: self.flash_firmware(args))
        if name == "reset_target" and not self.debugger_permissions.allow_reset:
            return self._invoke_dispatch(lambda: self.reset_target(args.get("mode", "run")))
        if name == "probe_target" and not self.config.probe_allowed():
            return self._invoke_dispatch(self.probe_target)
        if name == "debugger_probes_list" and not self._probe_listing_allowed():
            return self._invoke_dispatch(self.debugger_probes_list)
        # A symbol read the backend serves with no session behind it is a
        # standalone probe contact the same way `probe_target` is, so it needs
        # the same gate. A backend that instead answers it through a session
        # (OpenOCD) names it in no `sessionless_debug_tools()` set, and
        # `debug_start_session` below is where that permission was already
        # checked.
        if name in self.backend.sessionless_debug_tools() and not self.config.probe_allowed():
            return self._invoke_dispatch(lambda: getattr(self, name)(args))
        if name == "debug_start_session":
            mode = args.get("mode", "attach")
            permissions = self.debugger_permissions
            denied = (
                not self.config.probe_allowed()
                or (mode != "attach" and not permissions.allow_reset)
                or permissions.allow_raw_debugger_commands
                or (mode == "load" and (not permissions.allow_flash or permissions.allow_mass_erase))
            )
            if denied:
                return self._invoke_dispatch(lambda: self.debug_start_session(args))
        return None

    def _flash_with_capture(self, action) -> JsonObject:
        """A `flash_firmware` with `capture`, on the probe's one-shot lease as any flash.

        The COM session the capture opens inside it keeps its own lease and its
        own answers, which `_settle_capture` merges in once the probe's lease has
        written its status over the flash result."""
        self._capture_state = {"sessions": []}
        try:
            result = self._coordinated_debug_call("flash_firmware", lambda: self._invoke_dispatch(action))
            state = self._capture_state
        finally:
            self._capture_state = None
        return self._settle_capture(result, state)

    def _settle_capture(self, result: JsonObject, state: JsonObject) -> JsonObject:
        """Merge what the capture's COM session left to clean up into the answer.

        The probe's lease writes its own lease fields over the flash result, so a
        session that could not be stopped, or whose audit failed, would vanish
        from the answer behind a probe lease that settled cleanly. Its
        `cleanup_required`, `quarantined`, reasons and audit errors are merged in
        as `com_session_start` and `com_session_stop` reported them, and the
        report is written again when that changed anything, so the record says
        what the answer says. The report keeps the capture's `until` and wait in
        force; the answer leaves them out."""
        sources = [source for source in state.get("sessions", []) if isinstance(source, dict)]
        merged = dict(result)
        for source in sources:
            if source.get("cleanup_required") is True:
                merged["cleanup_required"] = True
            if source.get("quarantined") is True:
                merged["quarantined"] = True
                if merged.get("quarantine_id") is None:
                    merged["quarantine_id"] = source.get("quarantine_id")
            reasons = [reason for reason in source.get("cleanup_reasons") or [] if reason not in (merged.get("cleanup_reasons") or [])]
            if reasons:
                merged["cleanup_reasons"] = [*(merged.get("cleanup_reasons") or []), *reasons]
        merged = merge_audit_status(merged, *sources)
        if merged != result:
            written = write_report(self.config, merged)
            if report_write_failed(merged, written):
                self._poison_quietly("debug_coordination_report_audit_broken", audit_broken=True)
                written = {**written, "ok": False, "cleanup_required": True, "quarantined": True, "quarantine_id": self.coordinator.quarantine_id}
            merged = written
        capture = merged.get("capture")
        if isinstance(capture, dict):
            merged["capture"] = {key: value for key, value in capture.items() if key not in {"until", "until_wait_s"}}
        elif merged.get("side_effect_committed") is False and "side_effect_status" not in merged:
            # Refused before the port was opened, as the probe's lease was:
            # nothing was flashed, and the answer says so as the capture's other
            # refusals before the flash do.
            merged = {**NOT_STARTED, **merged}
        return merged

    def _coordinated_debug_call(self, name: str, callback) -> JsonObject:
        # Backend-aware, because a symbol read is a one-shot on the backend that
        # has no session to hold its lease and a session-scoped call on the one
        # that does. Only the symbol reads are ever both, and only the backend
        # knows which it is, so that is the one thing asked and only about those
        # two: ST-Link and pyOCD name them so they take a real one-shot
        # debugger lease, OpenOCD names neither so they keep running on the
        # session lease. Every other debug tool's class is fixed, and a partial
        # double standing in for one of them is never asked to answer this.
        # Asked through `sessionless_debug_reads` rather than of the backend
        # directly, because the test reactor asks the same question of the same
        # place when it decides whether a plan step needs a `debug_start` before
        # it: a lease class and a plan gate that could disagree would run a step
        # outside any lease.
        sessionless_read = name in sessionless_debug_reads(self.backend)
        one_shot = name in debugger_one_shot_tools() or sessionless_read
        starts_session = name == "debug_start_session"
        lease = self._debug_lease
        for_recovery = name in recovery_class_tools() and self.coordinator.blocked
        if one_shot or starts_session:
            # A recovery-class one-shot runs on whichever hold the incident left
            # standing: the lease a quarantined session kept, or the one a
            # quarantined one-shot kept. Both still hold the locks it needs, so
            # asking for a second lease is refused as busy by the very hold the
            # incident left; queueing the remedy behind the incident is what
            # made the incident a padlock in the first place.
            held = next((item for item in (lease, self._quarantined_lease) if item is not None and item.state == "cleanup_required"), None)
            if one_shot and for_recovery and held is not None:
                lease = held
            elif lease is not None:
                if starts_session:
                    result = callback()
                    if self._result_requires_quarantine(result):
                        lease.quarantine("debug_session_start_unconfirmed", audit_broken=result.get("audit_ok") is False)
                    return self._lease_result(result, lease)
                resource = next((key for key in lease.resources if key != DEBUGGER_DISCOVERY_RESOURCE), None)
                return {
                    "ok": False,
                    "tool": name,
                    "error_type": "resource_busy",
                    "summary": "Debugger resource already has an active owner lease.",
                    **({"contended_lock_id": resource_digest(resource)} if resource is not None else {}),
                    "retry_safe": True,
                    **remediation_fields("resource_busy"),
                }
            else:
                try:
                    resources: tuple[Device | str, ...]
                    if name == "debugger_probes_list":
                        resources = (
                            tuple(debugger_device(self.config, entry_id) for entry_id, entry in self.config.debuggers.items()
                                  if entry.type == "picotool" and self.config.probe_allowed(entry))
                            if _backend_kind(self.config) == "picotool" else (DEBUGGER_DISCOVERY_RESOURCE,)
                        )
                    else:
                        resources = debugger_effect_devices(
                            self.config, include_discovery=not _esptool_flash(self.config, name),
                        )
                    lease = self.coordinator.acquire(*resources, for_recovery=for_recovery)
                except CoordinationError as error:
                    return {"tool": name, "side_effect_committed": False, **error.result}
        try:
            result = callback()
        except BaseException as error:
            if lease is not None:
                lease.quarantine("debugger_call_exception", error)
                if starts_session:
                    self._debug_lease = lease
                elif one_shot and lease is not self._debug_lease and lease.state != "released":
                    # Kept like a one-shot whose result quarantined it, so the
                    # recovery-class call the incident allows runs on this hold.
                    # Dropped, the locks stayed held by nothing anyone could
                    # reach, and the next probe_target was refused as owned by
                    # another process (#677).
                    self._quarantined_lease = lease
            raise
        if lease is None:
            return result
        if one_shot:
            requires_quarantine = self._result_requires_quarantine(result)
            # A sessionless symbol read is a memory read: `-r` attaches and reads,
            # so a failure the backend proved never reached the target leaves the
            # board unchanged, and one it could not confirm leaves the target's
            # state (not this host's bookkeeping) in question. It settles and
            # quarantines exactly like `probe_target`.
            read_only = name in {"debugger_probes_list", "probe_target"} or sessionless_read
            if requires_quarantine and read_only and self._readonly_failure_is_settled(result):
                # A failed read whose backend named an abort point before the
                # target is a failed call, not an unconfirmed board: the board is
                # exactly as the last effectful call left it. Quarantining here
                # is what turned an unplugged probe into a physical
                # `recover --confirm-safe-state` stop.
                requires_quarantine = False
                result = {**result, "hardware_state": "unchanged"}
                # An explicit retry_safe from the backend (e.g. an ambiguity a
                # retry cannot resolve) survives; only the absent field becomes
                # the reclassification's own answer.
                result.setdefault("retry_safe", True)
            if requires_quarantine:
                if not read_only:
                    unconfirmed = "debugger_result_unconfirmed"
                elif result.get("target_contacted") is False:
                    # The target was never addressed, so its run state is not in
                    # question and only this host's bookkeeping is: a re-read
                    # settles it.
                    unconfirmed = DEBUGGER_READONLY_RESULT_REASON
                else:
                    unconfirmed = DEBUGGER_READONLY_TARGET_STATE_REASON
                lease.quarantine(unconfirmed, audit_broken=result.get("audit_ok") is False)
            written = self._lease_result(result, lease)
            if not requires_quarantine and written.get("audit_ok") is not False and lease.state == "active":
                lease.release()
            if lease.state != "released":
                self._quarantined_lease = lease
            return self._recommit_lease_report(written, lease)
        if starts_session:
            retain_lease = False
            if result.get("ok") is True or result.get("cleanup_required") is True:
                self._debug_lease = lease
                retain_lease = True
                if self._result_requires_quarantine(result):
                    lease.quarantine("debug_session_start_unconfirmed", audit_broken=result.get("audit_ok") is False)
            elif self._result_requires_quarantine(result):
                lease.quarantine("debug_session_start_unconfirmed", audit_broken=result.get("audit_ok") is False)
                self._debug_lease = lease
                retain_lease = True
            written = self._lease_result(result, lease)
            if written.get("audit_ok") is False:
                self._debug_lease = lease
                retain_lease = True
            if not retain_lease and lease.state == "active":
                lease.release()
            return self._recommit_lease_report(written, lease)
        if name == "debug_stop_session":
            if overall_success(result):
                lease.resolve_retryable_cleanup("debug_session_cleanup_unconfirmed")
                written = self._lease_result(result, lease)
                # lease.release() handles both an active lease and a lease left in
                # the retryable "lease_release_unconfirmed" state by a prior
                # transient persist fault, so a debug release can converge instead
                # of sticking until process restart.
                if written.get("audit_ok") is not False and lease.release():
                    self._debug_lease = None
                    return self._recommit_lease_report(written, lease)
                if lease.state != "active":
                    written = self._lease_result({**result, "ok": False, "error_type": "cleanup_required", "summary": f"The debug session is over, but {_unsettled_debug_release(lease)}.", **remediation_fields("cleanup_required")}, lease)
                return self._recommit_lease_report(written, lease)
            else:
                lease.quarantine("debug_session_cleanup_unconfirmed", audit_broken=result.get("audit_ok") is False)
            return self._lease_result(result, lease)
        if name == "debug_clear_breakpoints" and overall_success(result) and result.get("backend_reconciled") is True:
            lease.resolve_retryable_cleanup("debug_breakpoint_cleanup_unconfirmed")
        if name == "debug_halt" and overall_success(result):
            lease.resolve_retryable_cleanup("debug_target_state_unconfirmed")
        if self._result_requires_quarantine(result):
            reason = "debug_breakpoint_cleanup_unconfirmed" if name in {"debug_set_breakpoint", "debug_clear_breakpoints"} else "debug_target_state_unconfirmed" if name in {"debug_continue", "debug_halt"} else "debug_session_result_unconfirmed"
            lease.quarantine(reason, audit_broken=result.get("audit_ok") is False)
        return self._lease_result(result, lease)

    def _lease_result(self, result: JsonObject, lease: HardwareLease) -> JsonObject:
        enriched = {**result, **lease.status()}
        written = write_report(self.config, enriched)
        if written.get("audit_ok") is False and lease.audit_ok:
            lease.quarantine("debug_coordination_report_audit_broken", audit_broken=True)
            written = write_report(self.config, {**written, **lease.status()})
        return {**written, **lease.status()}

    def _recommit_lease_report(self, written: JsonObject, lease: HardwareLease) -> JsonObject:
        """Re-commit the report after a terminal lease transition so the persisted
        report evidence carries the same lease_state as the returned result."""
        status = lease.status()
        if written.get("lease_state") == status.get("lease_state"):
            return {**written, **status}
        final = write_report(self.config, {**written, **status})
        if final.get("audit_ok") is False:
            if lease.state == "released":
                self._poison_quietly("lease_release_report_audit_broken", audit_broken=True)
                return {**final, "ok": False, "cleanup_required": True, "quarantined": True, "quarantine_id": self.coordinator.quarantine_id}
            if lease.audit_ok:
                lease.quarantine("debug_coordination_report_audit_broken", audit_broken=True)
                final = write_report(self.config, {**final, **lease.status()})
        return {**final, **lease.status()}

    def _readonly_failure_is_settled(self, result: JsonObject) -> bool:
        """Whether a read-only one-shot's failure result leaves nothing unknown.

        The abort point has to be the backend's claim, never this layer's
        inference from fields the backend did not write. Only the backend knows
        where its own run stopped, and each one says so the same way, with
        ``target_contacted: false`` and ``side_effect_status: not_started``,
        which it writes exactly where it has the evidence: OpenOCD when a
        classification that names a failure to reach the target meets an absent
        init-stage marker, pyOCD and ST-Link when the toolchain's own words say
        no probe was opened or no target answered.

        Absence of those fields is not the opposite claim, and it was read as one
        until this check demanded them. A returned result proves the spawned
        toolchain child was reaped, so nothing will act on the board from here
        on; it proves nothing about what already happened, and a read on this
        bench is not passive: an SWD attach halts the core, and a process killed
        at its deadline never ran the ``shutdown`` in its own command string.
        Exceptions never reach this: a raise proves nothing about the child
        process and keeps quarantining as ``debugger_call_exception``."""
        return (
            result.get("target_contacted") is False
            and result.get("side_effect_status") == "not_started"
            and result.get("audit_ok") is not False
            and result.get("cleanup_required") is not True
            and result.get("quarantined") is not True
            and result.get("side_effect_committed") is not True
        )

    def _result_requires_quarantine(self, result: JsonObject) -> bool:
        if result.get("audit_ok") is False:
            return True
        # A resource_quarantined response is a refusal on an incident already
        # under containment. It did not reach the session operation, and its
        # cleanup fields describe the existing hold rather than a new effect.
        if result.get("error_type") == "resource_quarantined":
            return False
        if result.get("cleanup_required") is True:
            return True
        if result.get("error_type") in {
            "permission_denied",
            "invalid_argument",
            "session_already_active",
            "session_not_active",
            "not_supported",
            "artifact_not_found",
            "artifact_validation_failed",
            "output_validation_failed",
            "resource_busy",
        }:
            return False
        if result.get("side_effect_status") in {"unknown", "partial"}:
            return True
        return result.get("error_type") is not None and result.get("side_effect_committed") is not False and result.get("side_effect_status") != "committed"

    def close(self) -> None:
        with self._lifecycle_lock:
            if self._state == "closed":
                return
            self._state = "closing"
            try:
                self._close_unlocked()
            except BaseException:
                self._state = "cleanup_required"
                raise
            self._state = "closed"

    def _close_unlocked(self) -> None:
        errors: list[tuple[str, BaseException]] = []
        interrupt: BaseException | None = None
        resources: list[tuple[str, DebuggerBackend | ArtifactManager | ComPortService | CanBusService]] = [
            ("backend", self.backend),
            ("artifacts", self.artifacts),
            ("com_ports", self.com_ports),
            ("can_buses", self.can_buses),
        ]
        for name, resource in resources:
            try:
                resource.close()
            except BaseException as error:
                errors.append((name, error))
                if name == "backend" and self._debug_lease is not None:
                    debug_sessions = getattr(self.backend, "_debug", None)
                    audit_broken = getattr(debug_sessions, "_audit_broken", None) is not None
                    try:
                        self._debug_lease.quarantine("debug_backend_cleanup_exception", error, audit_broken=audit_broken)
                    except BaseException as quarantine_error:
                        errors.append(("backend_coordination", quarantine_error))
                if interrupt is None and isinstance(error, (KeyboardInterrupt, SystemExit)):
                    interrupt = error
            else:
                if name == "backend" and self._debug_lease is not None:
                    lease = self._debug_lease
                    shutdown_result: JsonObject | None = None
                    try:
                        shutdown_result = self._lease_result(
                            {
                                "ok": True,
                                "tool": "debug_stop_session",
                                "active": False,
                                "status": "stopped",
                                "summary": "Debug session stopped during service shutdown.",
                            },
                            lease,
                        )
                        if shutdown_result.get("audit_ok") is False:
                            raise RuntimeError("Debug shutdown report could not be persisted.")
                        lease.resolve_retryable_cleanup("debug_backend_cleanup_exception")
                        # release() converges an active lease or one left retryable
                        # by a prior release-persist fault; a genuine quarantine
                        # returns False and stays unconfirmed for operator recovery.
                        if not lease.release():
                            raise RuntimeError(f"Debug shutdown ended the session, but {_unsettled_debug_release(lease)}.")
                    except BaseException as error:
                        try:
                            lease.quarantine("debug_shutdown_reporting_failed", error, audit_broken=bool(shutdown_result and shutdown_result.get("audit_ok") is False))
                        except BaseException as quarantine_error:
                            errors.append(("backend_coordination", quarantine_error))
                        errors.append(("backend_coordination", error))
                        if interrupt is None and isinstance(error, (KeyboardInterrupt, SystemExit)):
                            interrupt = error
                    else:
                        self._debug_lease = None
        if self._owns_coordinator:
            for provisional_error in cleanup_provisional_handles(self.coordinator.owner_marker):
                errors.append(("provisional_handle", RuntimeError(provisional_error)))
            process_errors = cleanup_registered_processes(owner_marker=self.coordinator.owner_marker)
            errors.extend(("process_registry", RuntimeError(error)) for error in process_errors)
            if not errors:
                self.coordinator.close()
        if interrupt is not None:
            if errors:
                cleanup_details = "; ".join(f"{name}: {type(error).__name__}: {error}" for name, error in errors)
                interrupt.args = (*interrupt.args, f"Cleanup errors: {cleanup_details}")
            raise interrupt
        if errors:
            details = "; ".join(f"{name}: {type(error).__name__}: {error}" for name, error in errors)
            raise RuntimeError(f"Agentic HIL service cleanup failed: {details}") from errors[0][1]


def number_argument(value: object) -> float | None:
    if value is None:
        return None
    try:
        parsed = float(value)  # type: ignore[arg-type]  # whatever float() refuses is caught here
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def tool_error(tool: str, error_type: str, summary: str, permission: str | None = None) -> JsonObject:
    """One refusal, and for a permission refusal the key it is about.

    `permission` is the dotted `<section>.<name>.permissions.<key>` the file
    uses and `agentic-hil grant` takes. It goes into the summary as well as into
    its own field: an agent instructed to name the permission it was denied
    reads the summary out, and a summary saying only that something is "disabled
    by the authoritative config" left it with nothing to name and the operator
    with nothing to paste (#443).
    """
    result = {"ok": False, "tool": tool, "error_type": error_type, "summary": summary}
    if error_type == "permission_denied":
        if permission:
            result["summary"] = permission_denied_summary(summary, permission)
            result["permission"] = permission
        # A refusal that only states a fact reads to a caller like a closed door
        # to walk around. One weak model called this tool first, was refused,
        # diagnosed correctly through the other tools, and then flashed the board
        # with st-flash. The instruction belongs where the caller is looking.
        # Deliberately no verb phrase a caller could act on. An earlier wording
        # said "ask the operator to change the authoritative config" and a small
        # model rewrote the config itself to grant allow_flash. The key travels
        # with it, and the command that opens it is named as the operator's, at
        # the operator's own shell, and reachable from no tool here.
        result["next_step"] = permission_denied_next_step(permission)
    return result


def audited_hardware_tools() -> set[str]:
    # project_config_adopt_hardware and project_config_create are here because
    # they read a probe, not because they write the configuration: both enumerate
    # and connect in HOTPLUG mode, which is the same board contact
    # debugger_probes_list makes. So they are blocked while this bench is
    # quarantined, and an exception inside either quarantines and comes back as
    # the standard structured hardware failure rather than escaping the service.
    # Proving the audit trail writable first is the one thing this set no longer
    # decides on its own; `audit_gated_tools` says why one of them is exempt.
    return {
        "debugger_probes_list", "probe_target", "flash_firmware", "reset_target", "debug_start_session",
        "debug_set_breakpoint", "debug_continue", "debug_symbol_info", "debug_symbol_value", "debug_dump_symbol_ihex",
        "com_session_start", "com_write", "com_read", "can_session_start", "can_send", "can_read",
        "power_supply_status", "power_supply_set", "power_supply_output", "power_supply_cycle",
        PROJECT_CONFIG_ADOPT, PROJECT_CONFIG_CREATE,
    }


def audit_gated_tools() -> set[str]:
    """The audited tools whose audit trail is proven writable before they run.

    Every audited hardware tool but one. `project_config_create` is the way out
    of an unusable `state_root`, and `ensure_audit_ready` writes under exactly
    that root, so gating the two together made the broken thing guard the call
    that replaces it: a bench whose generated `state_root` the enforcer refuses
    answered `audit_unavailable` to every hardware action *and* to the
    regeneration, and the only route left was hand-editing the file the doctrine
    forbids editing by hand (#353).

    What it costs is stated rather than hidden: this one call reads a probe with
    no proof that an audit trail can be written, because the proof it would ask
    for is the thing it exists to restore. It is still refused while a run or a
    session holds the bench, still blocked while this bench is quarantined, still
    leases the probe it reads, and it writes a `state_root` chosen by
    `provisionable_state_root`, whose whole job is that the next write passes.
    """
    return audited_hardware_tools() - {PROJECT_CONFIG_CREATE}


def containment_tools() -> set[str]:
    return {
        "debug_stop_session", "debug_clear_breakpoints", "debug_halt",
        "com_session_stop", "can_session_stop",
    }


# What an implicit single-action run is labelled with. It is a run label like any
# other, so it reaches `bench_run_status` and the owner record on every lease the
# run holds, and a reader there can tell which kind of run held the bench without
# being told separately. The tool name follows it.
IMPLICIT_RUN_LABEL = "implicit:"
# The audited hardware tools that only read the bench. Written out here rather
# than read off the annotation table in contracts.py: nothing in this package
# decides behaviour from those hints (contracts.py says so and a test enforces
# it), so the two are held in step by a test comparing them instead, in
# tests/test_implicit_single_action_run.py. `probe_target` is deliberately not
# among them, and for the reason contracts.py gives at length: it connects, and
# an SWD attach halts a running core, so it is an effect on the target and its
# own failure path treats it as one.
_READ_ONLY_HARDWARE_TOOLS = frozenset({"debugger_probes_list", "com_read", "can_read", "debug_symbol_info", "debug_symbol_value", "power_supply_status"})
# Session starts are deliberately outside the implicit run. The hold one takes
# outlives the call that opened it (that is what a session is), so a
# single-action run around a session start would end, and release, while the
# session it opened was still running; the release would be a statement that is
# not true.
_SESSION_START_TOOLS = frozenset({"com_session_start", "can_session_start", "debug_start_session"})
# What a `flash_firmware` capture's COM session answers about its own lease and
# audit. Kept out of the flash result where the session is refused, because the
# debugger lease reports under the same names; the session's are merged into the
# answer only after that lease has written its own.
_CAPTURE_SESSION_FIELDS = frozenset({"lease_id", "resources", "lease_state", "safe_state_confirmed", "processes_reaped", "audit_ok", "audit_error", "audit_errors", "cleanup_required", "quarantined", "cleanup_reasons", "quarantine_id", "report_path", CONTACT_MARKER_KEY, CONTACT_MARKER_SOURCE_KEY})
# The calls an esptool entry makes over its serial port, which a COM session of
# this server on that port refuses (`_name_the_session_holding_the_port`).
ESPTOOL_PORT_TOOLS = frozenset({"probe_target", "flash_firmware", "reset_target"})


def elf_identity(artifact: JsonObject | None) -> tuple[str, str] | None:
    """Which file a validated artifact is: where it resolves on this host, and its digest.

    Both halves, because each alone claims too much: the flashed path holding
    a rebuild is not the flashed image, and the flashed bytes copied elsewhere
    are not the flashed file. `proven` on a defmt table is this tuple compared
    with the confirmed programming's."""
    if artifact is None:
        return None
    digest = artifact.get("integrity_sha256") or artifact.get("sha256")
    path = artifact.get("resolved_path")
    if not isinstance(digest, str) or not isinstance(path, str) or not path:
        return None
    return os.path.normcase(os.path.normpath(path)), digest


def _flash_capture_advice(answer: JsonObject, *, fallback: bool = False) -> JsonObject:
    """`answer` with the advice for a `flash_firmware` capture's COM error.

    The COM session answers with the advice for a session the caller opened
    with `com_session_start`; the capture's session is the flash's own, so that
    advice names a tool the caller never called, or a session that is already
    stopped. The scoped entry replaces it where there is one. With `fallback`,
    an error with no scoped entry takes its bare entry, for an answer that
    carries no advice of its own (#663)."""
    error_type = answer.get("error_type")
    if not isinstance(error_type, str):
        return answer
    if f"{error_type}:{FLASH_CAPTURE_SCOPE}" not in ERROR_CATALOGUE and not fallback:
        return answer
    advice = remediation_fields(error_type, FLASH_CAPTURE_SCOPE)
    if not advice:
        return answer
    rest = {key: value for key, value in answer.items() if key not in ("remediation", "do_not")}
    return {**rest, **advice}


def debugger_one_shot_tools() -> set[str]:
    """Debugger tools that take their own lease for one call and give it back.

    Everything else in `debugger_effect_tools` runs through a session somebody
    already opened, on the lease that session holds, except the reads in
    `sessionless_capable_debug_tools`, whose class the backend decides."""
    return {"debugger_probes_list", "probe_target", "flash_firmware", "reset_target"}


def sessionless_capable_debug_tools() -> frozenset[str]:
    """The debug reads that are one-shot on a sessionless backend, session-scoped
    otherwise.

    A memory read is the one typed-debug operation a probe can serve with no GDB
    session behind it, so `debug_symbol_value` and `debug_dump_symbol_ihex` are
    the only tools whose one-shot-vs-session class is not fixed here but asked of
    the backend (`DebuggerBackend.sessionless_debug_tools`). Nothing else is ever
    leased as a one-shot on the strength of that answer, which is why it is the
    only question put to the backend and only for these two."""
    return frozenset({"debug_symbol_value", "debug_dump_symbol_ihex"})


def sessionless_debug_reads(backend: DebuggerBackend) -> frozenset[str]:
    """Which typed-debug reads this backend answers with no debug session open.

    The one place that answers that question, and it answers it from what the
    backend implements rather than from what it is called: the backend names the
    reads it serves standalone (`DebuggerBackend.sessionless_debug_tools`, which
    ST-Link answers with both of them because its `-r` attaches and reads with no
    GDB behind it), and that answer is narrowed to the reads whose class is the
    backend's to decide at all. No backend type is named here or in either
    caller, so a backend that grows the ability later is admitted by this same
    call, with nothing else to change.

    Two callers ask it, and they must not be able to disagree: the coordination
    layer, deciding whether a read takes its own one-shot debugger lease or runs
    on a session's, and the test reactor, deciding whether a plan carrying that
    read needs a `debug_start` step at all. A bench where one said yes and the
    other no would run a plan step outside any lease.

    Narrowed rather than trusted whole because a backend naming something outside
    that pair would be claiming a class this project never gives away: a
    breakpoint, a resume or a session lifecycle is a session operation on every
    backend, and honouring a wider claim would lease one as a standalone probe
    contact and let a plan carry it with no session open."""
    return frozenset(backend.sessionless_debug_tools()) & sessionless_capable_debug_tools()


def configured_sessionless_debug_reads(config: AgenticHILConfig, debugger_id: str | None = None) -> frozenset[str]:
    """The same answer, for a configured probe nothing has built a backend for.

    A caller holding a live backend asks `sessionless_debug_reads` directly. The
    test reactor's preflight holds none and must not acquire one: a plan it
    refuses has opened no service, taken no lock and created no directory. So it
    builds the backend object this configuration names, asks the one place above,
    and drops it again. That is affordable precisely because a backend does its
    work in its calls and not in its constructor: building one spawns no process,
    opens no probe, takes no lock and writes no file, and `close()` on one that
    never started a session only clears the session it does not have."""
    bound = config if debugger_id is None or debugger_id == config.debugger_id else bind_debugger(config, debugger_id)
    backend = create_debugger_backend(bound)
    try:
        return sessionless_debug_reads(backend)
    finally:
        backend.close()


def configured_opens_debug_sessions(config: AgenticHILConfig, debugger_id: str | None = None) -> bool:
    """Whether a configured probe's backend opens typed debug sessions.

    Built and dropped the way `configured_sessionless_debug_reads` builds and
    drops one, for the same caller and the same reason: the test reactor's
    preflight decides whether a plan's session steps can run on this probe at
    all, holds no backend and must not acquire one. Answered by the backend
    (`DebuggerBackend.opens_debug_sessions`), not by its type name."""
    bound = config if debugger_id is None or debugger_id == config.debugger_id else bind_debugger(config, debugger_id)
    backend = create_debugger_backend(bound)
    try:
        return backend.opens_debug_sessions() is True
    finally:
        backend.close()


_LISTING_CAN_TOOLS = frozenset({"can_buses_list", "can_session_start", "can_session_stop", "can_send", "can_read"})
_LISTING_POWER_SUPPLY_TOOLS = frozenset(
    {"power_supply_status", "power_supply_set", "power_supply_output", "power_supply_cycle"}
)
_LISTING_DEBUG_SESSION_TOOLS = frozenset(
    {
        "debug_start_session",
        "debug_stop_session",
        "debug_get_session_status",
        "debug_set_breakpoint",
        "debug_list_breakpoints",
        "debug_clear_breakpoints",
        "debug_continue",
        "debug_halt",
        "debug_get_stop_reason",
    }
)
_LISTING_DEBUG_SYMBOL_TOOLS = frozenset({"debug_symbol_info", "debug_symbol_value", "debug_dump_symbol_ihex"})
# The tools that act on the board, each with the phrase its catalogue description
# uses for the board and the words that stand before the named board in its place.
LISTING_BOARD_PHRASES = {
    "probe_target": ("the in-circuit debugger or programmer to the board", "to the "),
    "flash_firmware": ("board firmware via a debugger or programmer", "the "),
    "reset_target": ("the board through the in-circuit debugger or programmer", "the "),
}
# The length a tool description may not exceed (tests/test_tool_descriptions.py).
LISTING_DESCRIPTION_LIMIT = 400


def listed_tools(config: AgenticHILConfig | None) -> list[JsonObject]:
    """The tools a `tools/list` answer holds for `config`, in catalogue order.

    Without a configuration every tool is listed, as before. With one, a tool is
    hidden only when the configuration cannot use it: CAN tools need a CAN bus,
    power-supply tools need a supply, and the debug tools need the bound probe to
    open debug sessions with its permissions allowing it (the symbol reads also
    stand when the probe serves them without a session). A hidden tool still
    answers `tools/call` exactly as before; this decides only what is offered.
    The tools that act on the board name it when its name is a real one."""
    if config is None:
        return list(MCP_TOOLS)
    hidden = listing_hidden_names(config)
    board = listing_board_names(config)
    listed: list[JsonObject] = []
    for tool in MCP_TOOLS:
        if tool["name"] in hidden:
            continue
        listed.append(listing_board_tool(tool, board) if board is not None else tool)
    return listed


def listing_hidden_names(config: AgenticHILConfig) -> frozenset[str]:
    hidden: set[str] = set()
    if not config.can_buses:
        hidden |= _LISTING_CAN_TOOLS
    if not config.power_supplies:
        hidden |= _LISTING_POWER_SUPPLY_TOOLS
    session_row = listing_session_row(config)
    if not session_row:
        hidden |= _LISTING_DEBUG_SESSION_TOOLS
        if not listing_sessionless_symbol_reads(config):
            hidden |= _LISTING_DEBUG_SYMBOL_TOOLS
    return frozenset(hidden)


def listing_session_row(config: AgenticHILConfig) -> bool:
    """Whether the bound probe starts debug sessions this configuration allows.

    Raw debugger commands being allowed is the refusal here, as it is in each
    backend's own debug permission check: the session tools are not offered."""
    debugger = config.debugger
    if debugger is None or debugger.permissions.allow_raw_debugger_commands:
        return False
    return config.probe_allowed() and configured_opens_debug_sessions(config)


def listing_sessionless_symbol_reads(config: AgenticHILConfig) -> bool:
    """Whether the bound probe serves a symbol read with no debug session open."""
    if config.debugger is None or not config.probe_allowed():
        return False
    return bool(configured_sessionless_debug_reads(config) & _LISTING_DEBUG_SYMBOL_TOOLS)


def listing_board_names(config: AgenticHILConfig) -> tuple[str, str] | None:
    """The (controller, name) the board tools name, or None to keep their generic text.

    None without a bound debugger, when either value is unset or a placeholder
    (`adopt.is_unset`), and when either contains "unknown", which is how the loader
    and bootstrap spell a value nobody chose."""
    if config.debugger is None:
        return None
    name, controller = config.target.name, config.target.controller
    if is_unset(name, "target", "name") or is_unset(controller, "target", "controller"):
        return None
    if "unknown" in name.lower() or "unknown" in controller.lower():
        return None
    return controller.strip(), name.strip()


def listing_board_tool(tool: JsonObject, board: tuple[str, str]) -> JsonObject:
    """The tool with its board phrase replaced by the named board, or the tool as it is.

    The copy keeps every key in its place. The tool is returned unchanged when its
    phrase is not found exactly once, or when the named description would exceed
    the length limit."""
    phrase = LISTING_BOARD_PHRASES.get(str(tool["name"]))
    if phrase is None:
        return tool
    generic, lead = phrase
    description = str(tool["description"])
    if description.count(generic) != 1:
        return tool
    controller, name = board
    named = description.replace(generic, f"{lead}{controller} on the {name}")
    if len(named) > LISTING_DESCRIPTION_LIMIT:
        return tool
    return {**tool, "description": named}


def implicit_run_tools() -> set[str]:
    """Effect tools that a bare call wraps in a run it declares for itself.

    Derived rather than listed, so a tool that joins the incident-marking set
    later joins this one with it instead of being silently left outside the run
    model. The base is `audited_hardware_tools` (precisely the calls whose
    failure can raise an incident, and whose audit trail is proven writable
    before the board is touched), less four groups:

    * the read-only ones. A read leaves nothing for a recovery action to put
      back.
    * the session starts, for the reason given at `_SESSION_START_TOOLS`.
    * the calls made *through* an open debug session. A recovery action reaps
      this owner's debugger processes and drops the debug lease, so a run that
      opened and closed around one call inside a session would take the session
      with it, and a session is precisely the case where the agent's own hold
      already spans several calls. Its teardown is `debug_stop_session` and the
      containment tools beside it, which stay reachable through an incident on
      purpose.
    * the two configuration tools, which refuse while a run holds the bench:
      wrapping either in a run would make it refuse itself.

    A tool in this set is still only wrapped when there is no run open and no
    incident standing; see `_in_implicit_run`."""
    session_scoped_debug = debugger_effect_tools() - debugger_one_shot_tools()
    return audited_hardware_tools() - _READ_ONLY_HARDWARE_TOOLS - _SESSION_START_TOOLS - session_scoped_debug - {
        PROJECT_CONFIG_ADOPT,
        PROJECT_CONFIG_CREATE,
    }


def _esptool_flash(config: AgenticHILConfig, name: str) -> bool:
    return name == "flash_firmware" and _backend_kind(config) == "esptool"


def implicit_run_resources(config: AgenticHILConfig, name: str, args: JsonObject) -> list[Device | str]:
    """What a bare effect call is about to lease, for its own run to declare.

    Exactly the resources the call itself takes, and derived the same way it
    derives them, because a run that declared anything else would be refused by
    its own `_undeclared` check the moment the call reached for a lease. Raises
    the same `DeviceError` / `CoordinationError` the call would raise on an
    argument that names no configured device; the caller lets the call answer
    for that itself."""
    if name in debugger_effect_tools():
        capture = args.get("capture") if name == "flash_firmware" else None
        if _esptool_flash(config, name):
            resources = list(debugger_effect_devices(config, include_discovery=False))
            if isinstance(capture, dict):
                resources.append(uart_device(config, str(capture.get("port_id", ""))))
            return resources
        if isinstance(capture, dict):
            # A capture leases its port inside the call, beside the probe, so the
            # call's own run declares both: the port by the key a run declares
            # it under, while the capture's lease also takes the name the port
            # resolves to on the host.
            return [*debugger_effect_resources(config), *uart_device(config, str(capture.get("port_id", ""))).declared_keys]
        return list(debugger_effect_resources(config))
    if name == "com_write":
        return [uart_device(config, str(args.get("port_id", "")))]
    if name == "can_send":
        return [can_device(config, str(args.get("bus_id", "")), args.get("participant") if isinstance(args.get("participant"), str) else None)]
    if name in {"power_supply_set", "power_supply_output", "power_supply_cycle"}:
        # A supply write changes what the boards it powers run on, so the call
        # leases the supply and every board it powers, and its run declares them.
        supply = power_supply_device(config, str(args.get("supply_id", "")))
        return [supply, *(debugger_device(config, powered) for powered in supply.supply.powers)]
    return []


def recovery_class_tools() -> set[str]:
    """The calls that are the remedy for an incident, not a use of the bench.

    An incident is what a failed run leaves behind, and the answer to it is to
    put the target back into a known state. Refusing exactly the calls that do
    that (probe it, reset it, flash a known image onto it) made the incident a
    padlock: the one route out was a person at a command line, for a condition a
    reset settles. So these run *during* an incident.

    The line is what the call is for, not how physical it is: a reset drives the
    target harder than a `com_write` does. The stimulus class (`com_write`,
    `can_send`, session starts, new runs) stays behind the incident, because
    those neither establish a known state nor are meaningful without one, and a
    measurement taken across an unresolved incident is a measurement nobody can
    stand behind afterwards.

    `debug_halt` reaches the same conclusion from the other side and is already
    in `containment_tools`, which the same gate lets through."""
    return {"probe_target", "reset_target", "flash_firmware"}


def recovery_class_settles(name: str, result: JsonObject) -> frozenset[str] | None:
    """Which incident reasons this finished recovery-class call has answered.

    None when it answered none. A probe that reports a detected target has
    re-read the bench and nothing more, so it settles what a re-read settles; a
    confirmed reset into halt, or a flash that completed and reset, has put the
    target into a defined state and settles everything but the `audit_broken`
    families. Same distinction the acquire path draws between its two
    predicates, for the same reason: the evidence differs."""
    # The call's own answer, not `overall_success` of the envelope: a
    # recovery-class call runs on the incident's lease, so the result it comes
    # back in is still stamped `cleanup_required` by the very incident this is
    # deciding whether to clear. Asking the envelope would make the question
    # answer itself, always with no.
    if result.get("ok") is not True or result.get("audit_ok") is False:
        return None
    if name == "probe_target":
        return RETRYABLE_CLEANUP_REASONS if result.get("target_detected") is True else None
    if name == "reset_target":
        return RECOVERY_ACTION_REASONS if result.get("mode") == "halt" else RETRYABLE_CLEANUP_REASONS
    if name == "flash_firmware":
        return RECOVERY_ACTION_REASONS if result.get("reset_after_flash") is not False else RETRYABLE_CLEANUP_REASONS
    return None


def ended_incident_next_step(result: JsonObject) -> str:
    """The next step of a refusal whose incident ended before its call returned.

    Nothing holds the bench, so the recover advice the refusal was built on has
    nothing left to name. Whether the call can simply be made again is the
    result's own `retry_safe`: a read that may have changed the board says
    false, and a plain "call this again" beside it would contradict the field.
    The fields that say why are named, so the caller knows what to confirm."""
    if result.get("retry_safe") is True:
        return "Call this again: the incident it reported has ended, and nothing holds the bench."
    because: list[str] = []
    effect = result.get("side_effect_status")
    if isinstance(effect, str) and effect and effect != "not_started":
        because.append(f"`side_effect_status` is `{effect}`")
    if result.get("cleanup_required") is True:
        because.append("`cleanup_required` is true")
    why = f": {' and '.join(because)}" if because else ""
    return f"The incident this result reported has ended, and nothing holds the bench. This call is not safe to repeat as it stands{why}, so confirm the board's state before calling it again."


def _unsettled_debug_release(lease: HardwareLease) -> str:
    """What is left unsettled when a debug session ended and its lease could not be given back (#676).

    The session's own teardown succeeded, so the target state it proved is not
    what is open: the lease's reasons say what is. A release whose record could
    not be written, and a stop whose report could not be, are named as such; any
    other reason is the incident the lease is held under, named by its reasons."""
    reasons = lease.cleanup_reasons()
    if reasons and all(reason == "lease_release_unconfirmed" for reason in reasons):
        return "the probe lease's release could not be recorded"
    if any(reason.endswith("audit_broken") for reason in reasons):
        return "the stop's report could not be written, so the probe lease stays held"
    if reasons:
        return f"the probe lease stays held under {', '.join(reasons)}"
    return "the probe lease could not be handed back"


def unbound_debugger_error(tool: str, config: AgenticHILConfig) -> JsonObject:
    """Refuse a debugger call that has no probe to run on.

    Two different configurations land here and they need different answers. No
    MCP tool schema carries a probe name (this surface drives the one bound
    probe), so telling a caller to "name the debugger" would demand something
    the protocol cannot express, which is the shape of refusal that has already
    driven a model to reach for st-flash instead. Say what is actually wrong and
    which route exists, and mark the call unretryable so nobody loops on it."""
    configured = sorted(config.debuggers)
    if not configured:
        # The configuration tools can add one in place (#691): an entry written
        # with project_config_set is bound by project_config_reload_description,
        # since a server with no debugger binds the only one, and
        # project_config_create generates a configuration with one. Only where
        # this configuration grants neither is it the operator's to add.
        routes = []
        if config.permissions.allow_config_description_write:
            routes.append("write an entry with `project_config_set` and bind it with `project_config_reload_description`")
        if config.permissions.allow_config_write:
            routes.append("generate a configuration with one from the attached hardware with `project_config_create`")
        how = (
            f"One can be added here: {' or '.join(routes)}."
            if routes
            else "This configuration grants no configuration writes, so adding one is the operator's to do."
        )
        summary = f"No debugger is configured in the authoritative config, so this tool has no probe to act on. {how}"
    else:
        summary = (
            f"This MCP surface drives a single debug probe, and the authoritative config declares {len(configured)}, "
            "so none is bound. Debugger tools are unavailable here until the project configures exactly one probe. "
            "A multi-board run goes through `test_reactor_run` (`agentic-hil test-reactor` on the command line) with "
            "a plan whose steps name their probe."
        )
    return {
        "ok": False,
        "tool": tool,
        # not_supported, not permission_denied: nothing is switched off here, the
        # surface simply cannot address a probe in this configuration.
        "error_type": "not_supported",
        "summary": summary,
        "configured_debuggers": configured,
        "side_effect_committed": False,
        "side_effect_status": "not_started",
        # No argument to this tool can change the outcome; retrying only wastes turns.
        "retry_safe": False,
        **remediation_fields("not_supported", UNBOUND_DEBUGGER_SCOPE),
    }


def unbound_power_supply_error(config: AgenticHILConfig, tool: str, supply_id: str | None) -> JsonObject:
    """Refuse a supply call whose supply type has no backend in this build.

    Nothing was sent and no lease was taken. No argument binds a backend, so
    the call is not retry safe."""
    supply = config.power_supplies.get(supply_id) if supply_id is not None else None
    supply_type = supply.type if supply is not None else None
    subject = f"Power supply '{supply_id}'" if supply_id is not None else "This power supply"
    kind = f"is a {supply_type}, a type" if supply_type is not None else "has a type"
    return {
        "ok": False,
        "tool": tool,
        "error_type": "not_supported",
        "summary": f"{subject} {kind} this build has no backend for, so nothing was sent to it.",
        "supply_id": supply_id,
        "supply_type": supply_type,
        "side_effect_committed": False,
        "side_effect_status": "not_started",
        "hardware_state": "unchanged",
        "retry_safe": False,
        **remediation_fields("not_supported", "unbound_power_supply"),
    }


def probe_addressing_tools() -> set[str]:
    """Tools that drive one specific physical probe.

    Excludes the two that must keep working while an operator is still finding
    out which probes exist: debugger_probes_list enumerates them, and
    debugger_info only runs the toolchain's version command."""
    return debugger_tools() - {"debugger_probes_list", "debugger_info"}


def unnamed_probe_error(tool: str, config: AgenticHILConfig) -> JsonObject:
    """Refuse to drive a board when the bound probe cannot be told apart from
    another configured one.

    This is a naming check, not a hardware one. A call here always drives
    whichever debugger this server is bound to; if that entry has no
    probe_id while other debuggers are configured, nothing says the bound
    name and the physical probe actually agree, which is the gap
    `config.validate_debuggers` closes between *configured* entries and
    cannot close here, because config load must work with no hardware
    attached and cannot demand an id nobody has discovered yet. This refusal
    is what closes it once a board is actually about to be driven, where
    picking the wrong one is the failure that matters. It fires only once
    more than one debugger is configured, because that is the only place the
    naming ambiguity this guards against can exist: a single configured
    debugger has no other entry to be confused with, so every call here can
    only ever mean that one, whether or not it names its probe. Refusing it
    too would not remove any ambiguity; it would only block the common
    single-board bench, including the Nucleo-F446RE + ST-Link + OpenOCD bench
    this project documents as its supported first path, for which
    `debugger_probes_list` answers `not_supported` (OpenOCD cannot
    self-enumerate a serial to write down), and it would give a probe with no
    serial pyOCD or ST-Link can read either (the debugger analogue of the
    CH340-style adapters `com_ports` already has to tolerate) no way to
    satisfy the demand at all.

    What the single-debugger exemption does not cover: whether the one probe
    behind an unnamed debugger is still the physical unit it was last run.
    Nothing here, and nothing at the pyOCD/ST-Link/OpenOCD boundary either,
    pins that without a probe_id: the coordination lock has the identical
    blind spot for the identical reason (see
    devices.DebuggerDevice.identity_warning). An operator who wants that
    guarantee sets probe_id, checked against the attached probe at the pyOCD
    and ST-Link hardware boundary and passed to OpenOCD as the serial of the
    probe to open, whether one debugger is configured or several."""
    return {
        "ok": False,
        "tool": tool,
        "error_type": "not_supported",
        "summary": (
            f"Debugger '{config.debugger_id}' has no probe_id, so this call cannot confirm it means "
            f"'{config.debugger_id}' and not one of the project's other configured debuggers. "
            "Run `agentic-hil debugger-probes` to list the connected probes and give each entry its own probe_id. "
            "OpenOCD cannot enumerate probes; read the serial from the probe itself, or use a pyocd or stlink entry to discover it."
        ),
        "configured_debuggers": sorted(config.debuggers),
        "side_effect_committed": False,
        "side_effect_status": "not_started",
        "retry_safe": False,
        **remediation_fields("not_supported", UNNAMED_PROBE_SCOPE),
    }


def attach_debugger_remediation(result: JsonObject) -> JsonObject:
    """A debugger-backed refusal with the catalogue's advice for its backend (#644).

    The backends and the debug session answer most of their refusals without the
    remediation fields, and the advice for those depends on which debugger said
    it: an OpenOCD timeout and a pyOCD timeout are different waits with different
    reads. So the one place a debugger tool's result leaves the service fills it
    here, under the rule below and nowhere else:

    - only a top-level refusal (`ok` false) with an `error_type` is filled; a
      success that names a target fault (`target_error_type`) is the session's
      own report and carries its own `suggested_actions`, and a refusal nested
      inside another object belongs to whatever produced that object;
    - a refusal that already carries `remediation` keeps it: the producer that
      wrote advice for its own case knows more than the catalogue does;
    - a refusal that names no `backend` is left alone, because the scoped entry
      is chosen by it and a bare fallback without it would be a guess;
    - the lookup is the catalogue's own, scoped first and bare second, so a
      pair #516 deliberately keeps silent stays silent: neither key exists.
    """
    if result.get("ok") is not False or "remediation" in result:
        return result
    error_type = result.get("error_type")
    backend = result.get("backend")
    if not isinstance(error_type, str) or not error_type or not isinstance(backend, str) or not backend:
        return result
    permission = result.get("permission")
    advice = remediation_fields(error_type, backend, permission=permission if isinstance(permission, str) and permission else None)
    if not advice:
        return result
    return {**result, **advice}


def debugger_tools() -> set[str]:
    """Every tool that acts on, or reports about, one debug probe. These need a
    bound probe: without one there is no board the call could mean."""
    return {
        *debugger_effect_tools(),
        "debugger_info", "debug_stop_session", "debug_get_session_status",
        "debug_list_breakpoints", "debug_get_stop_reason",
    }


def prominent_config_status_tools() -> set[str]:
    """The tools that state which configuration decided the answer, always.

    Every other result carries the block only when there is something to report.
    These two are where an operator goes to compare two answers about one bench
    (`debugger_info` against `agentic-hil doctor`, and `project_config_describe`
    for what the file leaves open), so for them "nothing has moved" has to be a
    statement rather than an absence. It holds for their refusals too: a call
    that is refused still answered out of some configuration, and which one it
    was is exactly what the operator is trying to establish."""
    return {"debugger_info", PROJECT_CONFIG_DESCRIBE}


def debugger_effect_tools() -> set[str]:
    return {
        "debugger_probes_list", "probe_target", "flash_firmware", "reset_target", "debug_start_session",
        "debug_set_breakpoint", "debug_continue", "debug_halt", "debug_clear_breakpoints", "debug_symbol_info", "debug_symbol_value", "debug_dump_symbol_ihex",
    }


# ---------------------------------------------------------------------------
# One-time agent provisioning of the project configuration.
#
# The engine is bootstrap.discover_attached_hardware(): probe id, controller and
# the probe's own COM device are precisely the values that are laborious to write
# by hand and impossible to guess, and they are the ONLY values the agent side
# contributes. Everything else is the fixed skeleton. The agent authors no
# content, so it does not decide allow_flash either: the skeleton does, and from
# 0.8.0 it decides it open, so the bench an operator gets back is one they
# can use without opening an editor.
#
# The gate still needs no state outside the configuration. A configuration
# deleted out of band lets an agent generate a fresh one, and the fresh one is
# this same skeleton. What the cycle costs is whatever a person or an agent had
# narrowed, and what it yields is the file `agentic-hil init` writes. The
# invariant is no longer in what the generation withholds; it is in the direction
# `project_config_set` allows, which is `true` to `false` and never back.
PROJECT_CONFIG_CREATE = "project_config_create"
# The fixed profile the generated document is filled from, shared with the CLI's
# own no-profile path so the two write one file for one machine. It is *fixed*
# here in a way it is not there: a profile read out of the workspace would be
# repository-controlled data deciding what the board may be told to do, which is
# exactly the self-authorization this path exists to avoid, so this path never
# looks for one. `agentic-hil init` does, because the file it would find is the
# operator's own.
GENERATED_PROJECT_PROFILE: JsonObject = DEFAULT_PROJECT_PROFILE
GENERATED_CONFIG_HEADER_OPENING = """# Generated by Agentic HIL for an AI agent that found no configuration for this
# workspace, out of what was attached to this machine at the time. No part of it
# was authored by the agent: the hardware facts come from discovery, and the
# permissions come from the fixed skeleton or from the configuration the server
# that wrote this had loaded.
"""
GENERATED_CONFIG_HEADER_CLOSING = """#
# You are the one who narrows it. Tell the agent in prose which permission a bench
# should not have and it writes false here, with a note in `provenance`. That write
# is `project_config_set`, and it puts false into a permission and no other value,
# so nothing an agent sends through it widens this file: closing
# permissions.allow_config_permissions_write is the last permission change it can
# make there at all.
#
# Regenerating is the other door and it is not that ratchet. Both
# `agentic-hil init --force` at your shell and `project_config_create` over MCP,
# while permissions.allow_config_write is true, write this file again from
# attached hardware: entries already in it keep the permissions of the
# configuration the writing server loaded, an entry the discovery finds for the
# first time arrives at the skeleton's defaults, and a file that has been deleted
# comes back at those defaults. That loaded state is the one it parsed at
# startup: a narrowing made over MCP since then is in this file and not in what
# that server holds, so a regeneration before it is restarted writes the older,
# wider value back. Set allow_config_write to false if this bench should not be
# regenerated from the agent side at all.
#
# One combination is worth knowing before you widen anything: validated flashing
# and unrestricted debugger access are mutually exclusive, so while
# allow_raw_debugger_commands or allow_mass_erase is true on a probe,
# flash_firmware on that probe is refused. That is why this file leaves both
# false. Set one true only if something outside these tools drives the probe that
# way, and expect flashing through them to stop while it is.
"""


def generated_default_narrowings(document: JsonObject) -> set[str]:
    """The paths a generation writes false itself, by dotted path.

    The `EXCLUSIVE_FLASH_PERMISSIONS` pair on every debugger entry, in practice:
    read from `generated_permissions` so it stays the same answer as the values
    actually written, for whatever set of sections and flags that covers."""
    expected: set[str] = set()
    for section in GENERATED_WRITE_PERMISSIONS:
        entries = document.get(section)
        if not isinstance(entries, dict):
            continue
        withheld = [flag for flag, granted in generated_permissions(section).items() if not granted]
        for name, entry in entries.items():
            if isinstance(entry, dict):
                expected.update(f"{section}.{name}.permissions.{flag}" for flag in withheld)
    return expected


def narrowed_permissions(document: JsonObject) -> list[str]:
    """Every permission this document withholds *beyond the generated default*.

    Read off the document that is about to be written, which is the only place
    the answer is. A regeneration puts the permissions of the file it replaces
    back on the entries that were already there, so a document leaving this list
    empty and one leaving it long are both ordinary outcomes of the same call,
    and a result that claimed the first while writing the second would be telling
    an operator their narrowed bench had just been reopened.

    "Beyond the generated default" rather than "every false value", because a
    generation writes two of them false itself, and those two are
    not a narrowing: nobody chose them for this bench and there is nothing for an
    operator to restore. Reporting them here would answer the question this list
    exists to answer (did anything survive, or get taken away?) with a standing
    yes on every fresh file. They are stated in the generated header instead, and
    `permissions` in the same result still carries the full true/false surface."""
    by_default = generated_default_narrowings(document)
    return sorted(path for path, granted in permission_surface(document).items() if not granted and path not in by_default)


def _generated_config_header(document: JsonObject) -> str:
    """The header of a generated file, saying what the file below it says.

    Not a fixed sentence. `# every permission below is true` was written on a
    regeneration that had just carried a narrowing over, and a header that
    contradicts the document under it is worse than no header: it is the one part
    a person reads before the keys.

    Two things can put a `false` in the document and they read differently, so
    they are stated apart: the pair a generation writes false on purpose, which is
    fixed text, and a permission carried over from what the writing server had
    loaded, which is listed."""
    carried = narrowed_permissions(document)
    opening = (
        "# Every permission below is true (probing, resetting, flashing, and the serial\n"
        "# and CAN writes of every entry here) except the two that are false so that\n"
        "# flashing works: allow_raw_debugger_commands and allow_mass_erase. Neither has\n"
        "# a tool behind it, and either one being true refuses flash_firmware on that\n"
        "# probe. See the interlock at the end of this header.\n"
    )
    if not carried:
        middle = opening
    else:
        listed = "\n".join(f"#   {path}" for path in carried)
        middle = (
            opening + "#\n"
            f"# {len(carried)} further permission(s) below are false, carried over from the\n"
            "# configuration the writing server had loaded rather than reset to the\n"
            "# skeleton's open default:\n"
            f"{listed}\n"
        )
    return GENERATED_CONFIG_HEADER_OPENING + middle + GENERATED_CONFIG_HEADER_CLOSING


def _create_discovery_next_step(discovery: JsonObject, current: AgenticHILConfig | None) -> str:
    """The way forward a failed generation hands back, usable from where the caller is.

    Discovery's own `next_step` is right wherever it points at a command that can
    run from here. The one place it does not is `probe_inventory_incomplete` on a
    workspace with no configuration yet: that refusal is written for an operator at
    a shell, and it says "run this again", which over MCP means this tool and not a
    command. It is also the one refusal that must never send this caller to
    `agentic-hil adopt-hardware`, which begins by loading the authoritative
    configuration: an unprovisioned workspace has none, so following it would land
    on `config_file_not_found` and redirect straight back to this tool -- a loop
    rather than a step (review round 2, finding 2). So the unprovisioned case is
    rewritten to what actually reaches a bound bench from here: attach a probe this
    host's inventory can see, which this call then binds on its own, or install the
    vendor CLI for an authoritative count.
    """
    if current is None and discovery.get("error_type") == "probe_inventory_incomplete":
        return (
            "This workspace has no configuration yet, and this host's USB serial inventory saw no ST-Link at all, so "
            "there is no serial to bind. Ask the operator to attach a probe that publishes a virtual COM port, which "
            "this call then binds on its own, or to install STM32CubeProgrammer for an authoritative probe count, then "
            "call this tool again. Nothing was written."
        )
    if current is None and discovery.get("error_type") == "ambiguous_hardware":
        return (
            "Read the listed probe serials, ask which board belongs to this workspace, then call "
            f"`{PROJECT_CONFIG_CREATE}` with that serial as `probe_id`. No configuration was written."
        )
    return str(discovery.get("next_step") or "Attach exactly one supported probe and target, then call this tool again. Nothing was written.")


def project_config_create(
    workspace: Path,
    existing: AgenticHILConfig | None,
    *,
    probe_id: str | None = None,
    coordinator: HardwareCoordinator | None = None,
    open_holds: JsonObject | None = None,
) -> JsonObject:
    """Generate this workspace's authoritative configuration.

    ``existing`` is the configuration this server is bound to, or None when it
    started without one. It is never taken from a caller's argument: generation
    is for the workspace the server is bound to and for no other, and no
    parameter exists that could name a different one.

    ``coordinator`` and ``open_holds`` are the caller's own, and a configured
    server passes both. Generation reads a board (hardware discovery enumerates
    probes and connects in HOTPLUG mode), so it is a hardware call and is held to
    what every hardware call on this machine is held to: it is refused while this
    server holds a run or a session, and the probe it reads is leased, so a board
    another process owns answers `device_busy` instead of being connected to
    behind its owner's back. A server that has no configuration yet has neither,
    and there is nothing for it to coordinate against: no policy, no state root,
    no lease directory, and no run that could be holding anything."""
    try:
        return _project_config_create(workspace, existing, probe_id=probe_id, coordinator=coordinator, open_holds=open_holds)
    except ConfigError as error:
        return {"tool": PROJECT_CONFIG_CREATE, **error.to_dict(), "side_effect_committed": False, "side_effect_status": "not_started", "hardware_state": "unchanged"}


def _project_config_create(
    workspace: Path,
    existing: AgenticHILConfig | None,
    *,
    probe_id: str | None,
    coordinator: HardwareCoordinator | None,
    open_holds: JsonObject | None,
) -> JsonObject:
    # Before the lock and before discovery. Those holds were taken under the
    # policy this file states, and a regeneration replaces that policy while it
    # also talks to the board the run is holding: one step earlier than a
    # configuration write is refused, for the same reason adoption refuses here.
    if existing is not None and open_holds:
        return _create_in_open_run_refusal(existing, open_holds)
    target_path = authoritative_config_target(workspace)
    # `generation_locks` beside the file lock: the repair path takes its device
    # locks into this bench during discovery and keeps them held through the write
    # below, so a foreign UART- or CAN-only run cannot start between the read and
    # the replacement (review round 1, finding 2). Empty and a no-op on every
    # other path.
    with secure_user_file_lock(target_path), generation_locks(frontend="mcp") as generation_bench:
        # The gate is the configuration and nothing else. A server bound to one
        # is gated by the permissions it loaded, even if the file has since been
        # removed underneath it: that server has a policy and may not replace it
        # with a fresh one. A server bound to none re-reads the path here, inside
        # the lock, so two of them racing cannot both conclude "no configuration"
        # and have the second overwrite what the first wrote.
        current = existing if existing is not None else _configuration_on_disk(workspace)
        if current is not None and probe_id is not None:
            return invalid_argument(
                PROJECT_CONFIG_CREATE,
                "probe_id",
                "not",
                "probe_id selects an attached probe only during initial configuration creation. Omit it to regenerate the existing configuration.",
            )
        if current is not None and not current.permissions.allow_config_write:
            return _config_write_denied(current, target_path)
        # Read-only, and the values it returns are the only ones the agent side
        # contributes. A file generated without discovery would name no probe and
        # no port, which leaves the project worse off than the
        # config_file_not_found it started from, so it refuses instead. Read-only
        # is not the same as free, though: this enumerates probes and connects to
        # one, so on a configured server it goes in under that server's own
        # coordinator.
        # `GENERATED_PROJECT_PROFILE` is repository-controlled data and names no
        # controller, so over MCP the target is still read off the board or left
        # unnamed; a workspace profile does not decide it here, exactly as it
        # decides no permission here.
        discovery, refusal, unaudited = discover_for_generation(
            current,
            coordinator,
            generation_bench=generation_bench,
            profile=GENERATED_PROJECT_PROFILE,
            probe_id=probe_id,
        )
        if refusal is not None:
            return refusal
        if not overall_success(discovery):
            return {
                **discovery,
                "tool": PROJECT_CONFIG_CREATE,
                "summary": f"{discovery.get('summary', 'Hardware discovery failed.')} No configuration was generated.",
                "workspace_root": str(workspace),
                # A refusal discovery itself produced keeps its own next step. A
                # probe another process is holding aborts the read from inside
                # `before_connect`, and telling that caller to attach a probe
                # would be advice about the one thing that is not the problem.
                "next_step": _create_discovery_next_step(discovery, current),
                **(
                    {
                        "remediation": [
                            "Ask which attached board this new workspace should use.",
                            "Call `debugger_probes_list` to read the available serials, then call `project_config_create` with the selected serial as `probe_id`.",
                        ]
                    }
                    if current is None and discovery.get("error_type") == "ambiguous_hardware"
                    else {}
                ),
            }
        # Decided from where the file is going, so the two roots this call writes
        # cannot disagree about the profile they are both describing (#387).
        state_root = provisionable_state_root(workspace, target_path)
        document = _generated_document(workspace, state_root, discovery)
        # Grant everything in both cases, so that "a generation decides the
        # permission state completely" holds by construction rather than by
        # reading what filled the skeleton in: a workspace profile must not be
        # what decides a permission on this path either way. A regeneration then
        # puts back exactly the permissions of `current`, so a bench somebody
        # narrowed does not come back open off a call made to refresh a probe id.
        #
        # `current` is this server's own loaded configuration whenever it has one,
        # and deliberately not a fresh read: the file may have been narrowed since
        # startup and the policy this server enforces has not moved with it, so
        # generating against the file would write permissions this server is not
        # running under. The cost is stated rather than fixed: in one session a
        # narrow-then-regenerate puts the loaded grant back, which is accepted
        # because regeneration is creation and the operator's.
        grant_every_permission(document)
        dropped: list[str] = [] if current is None else carry_over_permissions(document, current)
        narrowed = narrowed_permissions(document)
        text = _generated_config_header(document) + yaml.safe_dump(document, sort_keys=False, allow_unicode=False)

        previous_text = secure_optional_read_text(target_path)
        write_generated_config(target_path, workspace, text)
        try:
            written = load_authoritative_config(workspace)
        except ConfigError as error:
            # The generated text validated on a temporary file, so reaching here
            # means the authoritative rules refused what parsing accepted. The
            # operator's own file must not be what pays for that.
            return _rolled_back(target_path, previous_text, error)

    created = current is None
    # One check, one answer. A server that started without a configuration binds
    # what this call wrote and has nothing to reload; one that already had a
    # configuration is now serving a file that no longer exists in that form, and
    # `reload_required` here has to be the same fact that the staleness block in
    # every following answer reports, or an operator gets "no change" from one
    # mechanism and "restart needed" from the other.
    status = config_status(existing) if existing is not None else None
    result = {
        "ok": True,
        "tool": PROJECT_CONFIG_CREATE,
        # Read off the document that was written, never asserted. A regeneration
        # carries the permissions of the configuration this server loaded onto the
        # entries that were already in it and gives anything newly discovered the
        # skeleton's open default, so "every permission is granted" and "every
        # permission was carried over unchanged" are each true only sometimes, and
        # an operator cannot tell which from a sentence that never varies.
        "summary": _generated_summary(created=created, narrowed=narrowed),
        "created": created,
        "path": written.config_path,
        "workspace_root": written.workspace_root,
        "state_root": written.state_root,
        "optional_override": f"{CONFIG_ENV}={written.config_path}",
        "permissions": permission_summary(written),
        "narrowed_permissions": narrowed,
        "dropped_entries": dropped,
        # A server that started without a configuration binds the one it just
        # wrote. A server that already had one keeps serving what it loaded,
        # because swapping a configuration under open sessions and held device
        # leases is not something a tool call may do behind their back.
        "reload_required": status is not None and bool(status["reload_required"]),
        "hardware_discovery": discovery,
        "side_effect_committed": False,
        "side_effect_status": "not_started",
        "hardware_state": "unchanged",
        "cleanup_required": False,
        "next_steps": _generated_next_steps(written, created=created, narrowed=narrowed, discovery=discovery),
        **_unaudited_read_note(unaudited),
    }
    return result if status is None else with_config_status(result, status)


def _unaudited_read_note(reason: str | None) -> JsonObject:
    """What a regeneration says about reading the board without an audit trail.

    Only where it happened, and never quietly. The bench this exists for could
    not write a byte under the `state_root` its own configuration named, so the
    read that repaired it is the one read of that bench with no record of it, and
    a result that did not say so would be the same silence the defect was made
    of.
    """
    if reason is None:
        return {}
    return {
        "hardware_read_audited": False,
        "hardware_read_unaudited_reason": reason,
        "hardware_read_note": (
            "The previous configuration's state_root could not be written, so the attached probe was read without a "
            "lease and without an audit record, the way the first generation of a workspace is read. The machine-wide "
            "device locks were still held, so no board another owner holds was connected to. The state_root this call "
            "wrote passes the same check every later write applies, so the next read of this bench is audited again."
        ),
    }


def _generated_summary(*, created: bool, narrowed: list[str]) -> str:
    if created:
        return (
            "Project configuration generated from attached hardware; this server can probe, reset and flash the bench "
            "from it and write to its serial and CAN entries, and can narrow any of those on the operator's request. "
            "The two permissions `flash_firmware` is interlocked against (allow_raw_debugger_commands and "
            "allow_mass_erase) are false, which is what makes flashing work; see `next_steps`."
        )
    if not narrowed:
        return (
            "Project configuration regenerated from attached hardware; every permission in it is granted except the two "
            "that are false so that flashing works. The permissions come from the configuration this server loaded at "
            "startup, so a narrowing made over MCP since then is not among them."
        )
    return (
        f"Project configuration regenerated from attached hardware; {len(narrowed)} permission(s) were carried over as "
        "false from the configuration this server loaded at startup, and every other permission in it is granted "
        "except the two that are false so that flashing works. "
        "`narrowed_permissions` names them; anything this regeneration discovered for the first time is not among them "
        "and starts at the generated defaults, and so is anything narrowed over MCP since this server started."
    )


def _create_in_open_run_refusal(existing: AgenticHILConfig, open_holds: JsonObject) -> JsonObject:
    return {
        "ok": False,
        "tool": PROJECT_CONFIG_CREATE,
        "error_type": "config_write_in_open_run",
        "summary": (
            "This server is holding hardware right now. Regenerating reads the attached probe and replaces the policy "
            "those holds were taken under, so nothing was read and nothing was written."
        ),
        "open_holds": open_holds,
        "path": existing.config_path,
        "workspace_root": existing.workspace_root,
        **remediation_fields("config_write_in_open_run"),
        "side_effect_committed": False,
        "side_effect_status": "not_started",
        "hardware_state": "unchanged",
        "retry_safe": True,
    }


@contextmanager
def generation_locks(*, frontend: str = "mcp") -> Iterator[BenchMutex]:
    """The bench a repair generation holds its device locks in, from the read to the write.

    Passed to ``discover_for_generation`` as ``generation_bench``. On the
    broken-`state_root` repair path -- the one generation path with no open-run
    check behind it -- discovery takes every configured device lock into this
    bench and leaves them held; every other path leaves it empty and the release
    here is a no-op. Releasing only on the way out, once the document has been
    generated, written and validated (and any rollback done), is what closes the
    window a foreign UART- or CAN-only run could otherwise start in between the
    read and the replacement and have its configuration rewritten beneath it
    (review round 1, finding 2)."""
    bench = BenchMutex(frontend=frontend)
    try:
        yield bench
    finally:
        bench.release_all()


def _generation_probe_id(current: AgenticHILConfig | None) -> str | None:
    """The bound probe serial a regeneration reads, when the file names exactly one.

    Generation reads a single board, and when the configuration being regenerated
    already binds one debugger to a probe serial, that serial is the board this
    project is about, recorded in the authoritative file. Handing it to discovery
    selects that board, so an OpenOCD-only host regenerates the already-bound entry
    instead of refusing it `probe_inventory_incomplete` for a count it could not
    prove complete (review round 2, finding 1). This is the generation analogue of
    what `project_config_adopt_hardware` already does with `configured_probe_id`.

    What it is not is anybody naming a probe. The serial in the file was itself
    read off the USB serial inventory in the ordinary case, so carrying it back
    proves nothing about how many probes are attached now, and the caller passes it
    as `probe_named_by: configuration` so the sole-probe caveat is made again.
    Treating it as the operator's own choice is what silently dropped the caveat
    off `agentic-hil init --force` over a bound file (#423).

    Returned only when there is exactly one configured debugger and it names a
    probe: an unbound placeholder leaves the read unbound as before, and a bench of
    several debuggers is one a single-board read would not resolve unambiguously,
    so neither carries a selection here. A serial the inventory cannot see is still
    refused by discovery's own `select_probe_id`, so this only ever narrows a read
    to the operator's recorded board; it never invents one."""
    if current is None or len(current.debuggers) != 1:
        return None
    (entry,) = current.debuggers.values()
    return entry.probe_id


def discover_for_generation(
    current: AgenticHILConfig | None,
    coordinator: HardwareCoordinator | None,
    *,
    tool: str = PROJECT_CONFIG_CREATE,
    reason_prefix: str = "config_create",
    frontend: str = "mcp",
    generation_bench: BenchMutex | None = None,
    profile: JsonObject | None = None,
    probe_id: str | None = None,
) -> tuple[JsonObject, JsonObject | None, str | None]:
    """Read what is attached, holding everything a probe read holds.

    Public because `agentic-hil init` writes the same file out of the same read
    and so is held to the same lifecycle. ``tool``,
    ``reason_prefix`` and ``frontend`` are the whole of what a caller varies:
    which name the audit record and every refusal carry, which name an incident
    is filed under, and which frontend an owned coordinator announces itself as.
    What is read, what is locked and what happens when any of it fails are not
    a caller's to vary: that was the defect.

    ``generation_bench`` is the one thing a caller must vary on the repair path,
    and it is a lifetime rather than a policy. The broken-`state_root` path takes
    its device locks into this bench and leaves them held so the caller can keep
    them across the authoritative write; passing `generation_locks()` and
    releasing it once the write commits is what closes the window between this
    read and the replacement (review round 1, finding 2). Every other path leaves
    it untouched.

    Not a partial copy of the adoption path any more but the same function:
    `discover_under_hardware_lease` proves the audit trail writable before the
    board is touched, locks the enumeration pseudo-resource and the probe the
    enumeration selects, writes the read to the audit trail, checks every release
    and re-commits the state the leases ended in, and quarantines on an
    exception, a failed release or a record it cannot write. A regeneration that
    reported `ok: true` over a board this process is still holding was the one
    thing that could not be allowed to differ between the two callers, so they no
    longer have two implementations to differ in.

    ``resources`` is what this call is about, and for a regeneration that is every
    configured entry that names a physical board, not only the bound one. The
    file being rewritten states the policy for all of them, so none may be under
    another owner's run while it is replaced, and the entry another process holds
    through its `resource_id` is exactly the case a lock on the enumerated serial
    alone would miss.

    A workspace with no configuration at all has none of that machinery: no
    policy to audit against, no `state_root` under which a lease could be
    recorded. It is the first `init` and the first `project_config_create` of a
    workspace, so refusing it outright would leave no way to reach a configured
    one at all; the audit trail and the lease record are what it goes without,
    and the caller says so in its own result rather than letting the read pass
    unremarked. But "this project holds no lease" was never "nobody holds this
    board": another workspace, another server, or an `adopt-hardware` in a
    different project can be mid-HOTPLUG on the same physical ST-Link right now.
    The enumeration pseudo-resource and the probe lock live under the user's
    home, keyed on the device and reachable with no configuration
    (`agentic_hil.bench`), so the bootstrap read still takes them (the host-wide
    enumeration before it enumerates, `probe:<serial>` before it says the first
    word to the selected board) and answers `device_busy` without connecting
    when either is held. Physical-device exclusion is not the part that needed a
    policy.

    ``current`` decides that, and ``coordinator`` never does. An unprovisioned
    server has no coordinator and hands None, and the in-lock reread is exactly
    where it may still find a configuration: the second of two racing servers
    creates none, it loads the one the first just wrote. Treating "no coordinator"
    as "no configuration" made that server read the board directly: unaudited,
    unleased, past the `resource_id` holder the file it had just loaded names, and
    outside the quarantine path. So a configuration without a coordinator gets one
    of its own for the length of the read, and the read goes through the same
    function every other caller uses.

    The third value is why the read went without a lease and an audit record,
    when it did, for the caller to publish. It is filled in for the one case this
    function decides on its own: a configuration that loads and names a
    `state_root` the enforcer refuses, which a regeneration will replace with a
    usable one, `generation_audit_barrier` is where that case is told apart from
    a corrupt report state or any other audit failure a regeneration does not
    repair, which stay refused. A caller that handed None already knows why it did
    and gets None back rather than a reason invented here.
    """
    if current is None:
        # No third answer here: the caller handed the None and already holds a
        # better reason than this function could invent for it. Nothing is bound
        # yet either, so there is no configured probe to carry into the read.
        return (
            *_discover_without_policy(
                tool=tool,
                frontend=frontend,
                profile=profile,
                probe_id=probe_id,
                probe_named_by=PROBE_NAMED_BY_CALLER if probe_id is not None else PROBE_NAMED_BY_CONFIGURATION,
            ),
            None,
        )
    # The board this file already binds, when it binds exactly one, carried into
    # discovery as the selection it is. Regeneration reads a single board, and a
    # file that names one probe names the board this project is about; passing it
    # lets an OpenOCD-only host regenerate the bound entry instead of refusing it
    # `probe_inventory_incomplete` off a USB inventory that cannot rule out a second
    # probe. Absent (unprovisioned, unbound, or more than one debugger) it stays
    # None and the incomplete-inventory refusal holds (review round 2, finding 1).
    # It travels as `probe_named_by: configuration` on both routes below, because
    # what the file can settle is which board, never how many (#423).
    bound_probe = _generation_probe_id(current)
    unusable = generation_audit_barrier(current)
    if unusable is not None:
        # The configuration loads and its `state_root` is the broken thing that a
        # regeneration replaces, so the machinery this read would go through does
        # not exist any more than it does before the first `init`: no report can
        # be written under that root, and no lease recorded. Gating generation on
        # it made the broken root guard the one call that replaces it, and letting
        # the read go through the leased path instead would touch the board and
        # then quarantine the bench on the audit record it cannot write, which is
        # the same dead end with a probe read spent on it (#353). The barrier
        # returns only for that one repairable case, see `generation_audit_barrier`
        #, so a corrupt report state or any other audit failure a regeneration
        # does not repair reaches the leased path below and its `audit_unavailable`
        # refusal, rather than being read around here (review round 0, finding 1).
        #
        # So this takes the route the first `init` takes, with locks the first
        # `init` has no way to hold: a first init has no configuration and so no
        # aliases, but this bench does, and a device another owner holds under a
        # configured name must not have its policy rewritten out from under it
        # just because the `state_root` that would record a lease is broken.
        # Every machine-wide device lock this configuration names -- probe, UART
        # and CAN, not the probes alone -- is taken here beside the host-wide
        # enumeration lock and `probe:<serial>`. A UART- or CAN-only run in
        # another workspace holds no probe alias, so a probes-only acquisition
        # missed exactly the case the skipped open-run check existed to catch;
        # now a foreign holder on any of them comes back `device_busy` with
        # nothing said to the board (review round 0, finding 2). The caller is
        # told the read went unaudited rather than being left to infer it.
        #
        # Those locks are taken into the caller's `generation_bench` and left held
        # when it hands one in: releasing them the moment discovery returned would
        # reopen the very window the open-run check cannot cover, letting a foreign
        # UART- or CAN-only run start between this read and the authoritative write
        # and have its configuration replaced beneath it. The caller holds them
        # across the whole generation and releases once the write is done (review
        # round 1, finding 2). Without a bench (a direct caller that does not opt
        # in) the read still refuses a live holder; it just does not span the
        # write, which is the pre-existing behaviour.
        aliases = configured_device_resources(current)
        return (*_discover_without_policy(tool=tool, frontend=frontend, resources=aliases, bench=generation_bench, profile=profile, probe_id=bound_probe), unusable.error_type)
    if coordinator is None:
        owned = HardwareCoordinator(current, frontend=frontend)
        try:
            discovery, refusal = _discover_under_lease(current, owned, tool=tool, reason_prefix=reason_prefix, profile=profile, probe_id=bound_probe)
        finally:
            # Closing hands back the project lock and leaves any incident this
            # read raised persisted, so the next owner adopts it rather than
            # starting clean. A close that cannot give a lock back marks the
            # coordinator `cleanup_required` and raises; this owner exists only
            # for the length of the read, so that has to become an answer rather
            # than an exception out of an MCP call.
            cleanup_error = _closed_cleanly(owned)
        if refusal is None and cleanup_error is not None:
            return {}, _lock_cleanup_refusal(cleanup_error, tool), None
        return discovery, refusal, None
    return (*_discover_under_lease(current, coordinator, tool=tool, reason_prefix=reason_prefix, profile=profile, probe_id=bound_probe), None)


def generation_audit_barrier(current: AgenticHILConfig) -> ConfigError | None:
    """The `state_root` path failure a regeneration repairs, or None.

    `ensure_audit_ready` refuses for two unrelated reasons, and only one of them
    is this call's to route around. `unsafe_configured_path` is the `state_root`
    spelling itself being one the enforcer will not accept, it resolves
    elsewhere, leaves the workspace, or cannot be written, and that is exactly
    what a regeneration replaces, because `provisionable_state_root` chooses a
    root that passes the same check. Every other failure is about content under a
    `state_root` that is otherwise fine: a corrupt `report-state.json` is
    `report_state_damaged`, a full disk or a vanished mount is an `OSError`. A
    regeneration does not touch those, so reading the board around them would
    bypass the audit gate for a failure it does not repair and then report a
    repair that never happened, the next hardware call would meet the very same
    wall (review round 0, finding 1).

    So only the path refusal returns here, and only when the root this workspace
    would regenerate onto is a real one and a *different* one. A regeneration that
    lands back on the same broken spelling repairs nothing, and is left to the
    ordinary `audit_unavailable` refusal, the same answer every other unrepaired
    audit failure gets.
    """
    try:
        ensure_audit_ready(current)
    except OSError:
        return None
    except ConfigError as error:
        if error.error_type != "unsafe_configured_path":
            return None
        return error if _regeneration_moves_state_root(current) else None
    return None


def _regeneration_moves_state_root(current: AgenticHILConfig) -> bool:
    """Whether regenerating this workspace names a usable, different `state_root`.

    `provisionable_state_root` returns the exact root a regeneration writes,
    chosen to pass every check a later write applies, so a value it returns is
    usable by construction. The one thing left to establish is that it *moves*: a
    broken `state_root` whose replacement is the same spelling, a compromised
    subtree under a root that itself resolves cleanly, for one, is not repaired
    by writing the file to name it again, and reading the board around that would
    claim a repair that never lands. When nothing is provisionable at all a
    regeneration repairs nothing either, so that is False too, and the read is
    refused rather than spent.
    """
    try:
        # The file in force is the one a regeneration rewrites, and where it
        # stands is half of what the replacement root is chosen from, so this
        # asks the same question the write will ask rather than a neighbouring
        # one that could answer "moves" about a root the write would not pick.
        replacement = provisionable_state_root(Path(current.workspace_root), Path(current.config_path))
    except (ConfigError, OSError):
        return False
    return os.path.normcase(str(replacement)) != os.path.normcase(str(current.state_root))


def _discover_without_policy(*, tool: str, frontend: str, resources: list[str] | None = None, bench: BenchMutex | None = None, profile: JsonObject | None = None, probe_id: str | None = None, probe_named_by: str = PROBE_NAMED_BY_CONFIGURATION) -> tuple[JsonObject, JsonObject | None]:
    """Bootstrap discovery with machine-wide physical exclusion but no lease.

    Two callers, and both read the board with no `state_root` to record a lease
    under and no policy to audit against: the first `init`/`project_config_create`
    of a workspace, which has no configuration at all, and a regeneration whose
    configuration loads but names a `state_root` the enforcer refuses, which has
    the same absence of a place to write. What is *not* absent is the risk the
    mutex exists for: the enumeration and the HOTPLUG connect are the same
    hardware read they are under a lease, and the same ST-Link can be held by
    another workspace on this machine. So the device locks are taken directly
    through `BenchMutex` (the host-wide enumeration pseudo-resource around the
    whole read, and `probe:<serial>` in `before_connect`, which is the last point
    before anything is said to the selected board), and a board another owner is
    holding comes back `device_busy` here exactly as it would through
    `discover_under_hardware_lease`, with nothing said to it.

    ``resources`` are the configured lock aliases the caller wants held for the
    read, and they are the whole of what the regeneration caller adds over a first
    `init`. A first init knows no alias, but a configured bench does, and a run
    another owner holds through a debugger's `resource_id` locks
    ``physical:<resource_id>``, a key no enumeration derives, so the
    `probe:<serial>` locks alone would read the board out from under it. On the
    broken-`state_root` repair path the caller passes every machine-wide device
    lock the configuration names -- UART and CAN as well as the probes -- because
    the open-run check that would otherwise have caught a foreign UART- or
    CAN-only run was skipped, and those runs hold no probe alias
    (`configured_device_resources`). Acquired up front beside the enumeration
    lock, so the regeneration honours the same device exclusion a leased run would
    even though it has no `state_root` under which to record a lease (review round
    0, finding 2).

    ``bench`` is who releases those locks. Without one this function owns a bench
    for the length of the read and releases everything on the way out, which is
    the first-`init` case with no configuration to hold the read past. A
    regeneration hands its own bench in and does *not* have it released here: the
    file it is about to rewrite is one a foreign UART- or CAN-only run could
    otherwise take between this read and the authoritative write, so the caller
    keeps every configured device lock held across discovery, document generation
    and the replacement, and releases only once that is done (review round 1,
    finding 2).

    ``probe_id`` is the selection a regeneration carries out of the file being
    rewritten, when that file already binds one probe. Passing it makes the read an
    explicit selection rather than an inference off the USB serial inventory, so an
    OpenOCD-only host regenerates the bound entry instead of refusing it
    `probe_inventory_incomplete` off a count that could not rule out a second probe
    (review round 2, finding 1). None on the first `init`/`project_config_create`
    of a workspace, which binds nothing yet.

    It is carried as `probe_named_by: configuration`, which is the whole of what
    this path claims about it: a serial out of a file is not somebody looking at
    the bench and naming a board, so it selects exactly like an operator's
    `--probe-id` and suppresses nothing. The USB inventory that produced it could
    not rule out a VCP-less probe when the file was written and still cannot, so
    the regenerated file carries the same caveat the first one did rather than
    losing it on the way through (#423).

    Returns the discovery and, when a lock refused, the refusal that is the whole
    answer. A refusal from `before_connect` is surfaced as that refusal rather
    than as the discovery result: `discover_attached_hardware` would otherwise
    hand it back as an unsuccessful read, which the caller would write a
    placeholder file from instead of refusing.
    """
    caller_owns_bench = bench is not None
    if bench is None:
        bench = BenchMutex(frontend=frontend)
    try:
        try:
            bench.acquire_named(DEBUGGER_DISCOVERY_RESOURCE)
            if resources:
                bench.acquire(resources)
        except DeviceBusyError as busy:
            return {}, _bootstrap_device_busy(busy.result, tool)

        refused: JsonObject = {}

        def before_connect(selected: str) -> JsonObject | None:
            resource = f"probe:{fold_hardware_id(selected)}"
            try:
                bench.acquire([resource])
            except DeviceBusyError as busy:
                refusal = _bootstrap_device_busy(busy.result, tool)
                refused.update(refusal)
                return refusal
            return None

        discovery = discover_attached_hardware(probe_id=probe_id, probe_named_by=probe_named_by, before_connect=before_connect, profile=profile)
        if refused:
            return {}, refused
        return discovery, None
    finally:
        # A caller-supplied bench keeps its locks past this read on purpose; the
        # caller releases it once the whole generation has committed. A bench this
        # function owns has no reader past the read and is released here.
        if not caller_owns_bench:
            bench.release_all()


def _bootstrap_device_busy(busy: JsonObject, tool: str) -> JsonObject:
    """A bootstrap read refused because the physical probe is held elsewhere.

    The machine-wide lock answered (another workspace or server is on this
    board) before anything was said to it. `discover_attached_hardware` reads
    the device directly here because there is no configuration to lease against,
    but "no lease" was never "no exclusion": the refusal names the holder, or
    carries no `holder` while the holder's record does not name it yet, and is
    retry-safe either way, exactly as the leased path's `device_busy` is."""
    return {**busy, "tool": tool, "side_effect_status": "not_started", "hardware_state": "unchanged"}


def _closed_cleanly(coordinator: HardwareCoordinator) -> Exception | None:
    try:
        coordinator.close()
    except Exception as error:  # noqa: BLE001 - reported, never swallowed
        return error
    return None


def _lock_cleanup_refusal(error: Exception, tool: str) -> JsonObject:
    return {
        "ok": False,
        "tool": tool,
        "error_type": "resource_quarantined",
        "summary": (
            "The attached probe was read and the coordination locks taken for that read could not all be given back, so "
            "nothing was written to the configuration."
        ),
        "backend_error": str(error),
        "next_step": "Resolve the incident with `agentic-hil recover` once the bench is known to be in a safe state, then call this again.",
        "cleanup_required": True,
        "quarantined": True,
        **NOT_STARTED,
        "retry_safe": False,
    }


def _discover_under_lease(current: AgenticHILConfig, coordinator: HardwareCoordinator, *, tool: str, reason_prefix: str, profile: JsonObject | None = None, probe_id: str | None = None) -> tuple[JsonObject, JsonObject | None]:
    resources = [key for name in current.debuggers for key in configured_probe_resource(current, name)]
    return discover_under_hardware_lease(
        current,
        coordinator,
        tool=tool,
        reason_prefix=reason_prefix,
        resources=resources,
        probe_id=probe_id,
        # Every serial that reaches this wrapper came out of `current`, the
        # configuration being regenerated, and never off an operator's
        # `--probe-id`: this is the generation route, and adoption calls
        # `discover_under_hardware_lease` itself. So the read selects that board and
        # still says the count behind it was never authoritative (#423).
        probe_named_by=PROBE_NAMED_BY_CONFIGURATION,
        profile=profile,
    )


def _configuration_on_disk(workspace: Path) -> AgenticHILConfig | None:
    """This workspace's configuration as it is right now, or None if there is none.

    Only an absent file counts as none. A configuration that exists and does not
    load is an error the caller has to see, not an empty slot to write over."""
    try:
        return load_authoritative_config(workspace)
    except ConfigError as error:
        if error.error_type == "config_file_not_found":
            return None
        raise


def _rolled_back(target_path: Path, previous_text: str | None, error: ConfigError) -> JsonObject:
    """Put back whatever was at the configuration path, and say so."""
    result: JsonObject = {
        "tool": PROJECT_CONFIG_CREATE,
        **error.to_dict(),
        "summary": "The generated configuration did not load as authoritative and the previous state of the file was restored.",
        "path": str(target_path),
        "side_effect_committed": False,
        "side_effect_status": "not_started",
        "hardware_state": "unchanged",
    }
    try:
        if previous_text is None:
            secure_remove_file(target_path)
        else:
            secure_atomic_write_text(target_path, previous_text)
    except (ConfigError, OSError) as failure:
        result["rollback_error"] = str(failure)
    return result


def _generated_document(workspace: Path, state_root: Path, discovery: JsonObject) -> JsonObject:
    template = yaml.safe_load(DEFAULT_CONFIG_TEMPLATE)
    if not isinstance(template, dict):  # pragma: no cover - the shipped skeleton is a mapping
        raise ConfigError("config_invalid", "The bundled configuration skeleton is not a mapping.", {"field": "template"})
    configured = apply_discovery_to_template(template, GENERATED_PROJECT_PROFILE, discovery)
    return {
        "workspace_root": str(workspace),
        "state_root": str(state_root),
        "provenance": {
            "created_by": "agent",
            "created_via": f"mcp:{PROJECT_CONFIG_CREATE}",
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "agentic_hil_version": __version__,
        },
        **configured,
    }


def _generated_next_steps(config: AgenticHILConfig, *, created: bool, narrowed: list[str], discovery: JsonObject) -> list[str]:
    granted = (
        "that every permission in it is granted except the two that are false so that flashing works"
        if not narrowed
        else (
            f"that every permission in it is granted except the two that are false so that flashing works and the "
            f"{len(narrowed)} listed in `narrowed_permissions`, which were carried over from the configuration this "
            "server loaded at startup"
        )
    )
    steps = [
        f"Report where this configuration is, that an agent generated it, and {granted}. Read `permissions` for the "
        "whole list. Name allow_mass_erase in particular wherever it is true: it cannot be taken back once it has run.",
        f"Ask the operator which of them this bench should not have. You can write false into any permission in "
        f"{config.config_path} with `project_config_set`; that call writes no other value, so nothing you do through it widens this file.",
    ]
    if created:
        steps.append(
            "Hardware tools read this configuration from now on; `debugger_info` confirms the bench is reachable, and "
            "probing, resetting, flashing and COM and CAN writes work as written."
        )
        steps.append(
            f"Two permissions are false in it on purpose: "
            f"`debuggers.{config.debugger_id or '<name>'}.permissions.allow_raw_debugger_commands` and "
            "`.allow_mass_erase`. Validated flashing and unrestricted debugger access are mutually exclusive policies, "
            "so either one being true refuses `flash_firmware` on that probe. Neither has a tool behind it here, so "
            "nothing is unavailable to you because of them. Do not ask the operator to turn them on to make flashing "
            "work: that is the one change that would stop it."
        )
    else:
        steps.append(
            "This server is still serving the configuration it loaded at startup. Ask the operator to restart the "
            "MCP server before relying on anything this rewrite changed, and note that the permissions just written "
            "came from that same loaded state, so any permission narrowed with `project_config_set` since this server "
            "started is granted again in the file now on disk."
        )
    # A board bound off this host's USB serial inventory says so, first, and in the
    # same words `agentic-hil init` uses for the same read. The file carries the
    # matching `probe_inventory` and `discovered_by` on the entry, so an agent
    # reporting this and a person reading the configuration later are told the same
    # thing about how the probe was chosen (#423).
    inventory_caveat = bound_off_incomplete_inventory(discovery)
    if inventory_caveat is not None:
        steps.insert(
            0,
            f"Report this to the operator: {inventory_caveat} The same is recorded in the file under "
            f"`debuggers.{config.debugger_id or '<name>'}.probe_inventory` and `.discovered_by`.",
        )
    return steps


def _config_write_denied(existing: AgenticHILConfig, target_path: Path) -> JsonObject:
    # The canonical dotted key goes straight into `tool_error`, which is the one
    # place the summary and the next step are built for a permission refusal: the
    # summary names the key, and the next step is the exact `agentic-hil grant`
    # line. The short `allow_config_write` that `resolve_permission_key` rejects
    # never reaches the `permission` field, so this refusal advertises the key a
    # caller can act on like every other one does (round 1, finding 3).
    result = tool_error(
        PROJECT_CONFIG_CREATE,
        "permission_denied",
        "Writing this project's configuration is denied by the authoritative configuration itself. "
        "This server may read it and not change it, and only a person editing that file can change that.",
        "permissions.allow_config_write",
    )
    return {
        **result,
        "reason": "config_write_denied",
        "workspace_root": existing.workspace_root,
        "path": str(target_path),
        "side_effect_committed": False,
        "side_effect_status": "not_started",
        "hardware_state": "unchanged",
        "retry_safe": False,
    }


def unprovisioned_debugger_probes_list(workspace: Path) -> JsonObject:
    """List probes before configuration exists under the machine-wide lock."""
    bench = BenchMutex(frontend="mcp")
    try:
        try:
            bench.acquire_named(DEBUGGER_DISCOVERY_RESOURCE)
        except DeviceBusyError as busy:
            return _bootstrap_device_busy(busy.result, "debugger_probes_list")
        listed = enumerate_attached_probes()
        result: JsonObject = {
            **listed,
            "tool": "debugger_probes_list",
            "source": "bootstrap",
            "workspace_root": str(workspace),
        }
        if result.get("ok") is True:
            result["next_step"] = (
                "Ask which attached board belongs to this workspace, then call `project_config_create` with its listed "
                "serial as `probe_id`. With one probe, `probe_id` may be omitted."
            )
        return result
    finally:
        bench.release_all()


def unprovisioned_tool_error(tool: str, workspace: Path) -> JsonObject:
    """Refuse a hardware call on a server that has no configuration yet."""
    return {
        "ok": False,
        "tool": tool,
        "error_type": "config_file_not_found",
        "summary": (
            "This workspace has no Agentic HIL configuration, so this call has no bench, no permission and no state "
            f"directory to use. `{PROJECT_CONFIG_CREATE}` generates one from attached hardware, once."
        ),
        "workspace_root": str(workspace),
        "next_step": (
            "Call `debugger_probes_list` to read attached serials before creating the configuration. If several probes "
            f"are listed, ask which board belongs to this workspace and call `{PROJECT_CONFIG_CREATE}` with that serial "
            "as `probe_id`; with one probe, the selector may be omitted. Creation writes this workspace's configuration "
            "with every permission granted but the two that refuse flashing while true. Report what it granted and ask "
            "the operator which permissions to take back."
        ),
        **remediation_fields("config_file_not_found"),
        "side_effect_committed": False,
        "side_effect_status": "not_started",
        "hardware_state": "unchanged",
        "retry_safe": False,
    }


def root_folder(uri: str) -> Path | None:
    """The local folder an MCP root names, or None for any root that is not one.

    Decoded once and by hand rather than through `url2pathname`, which on
    Windows leaves `file:///c%3A/...`, the spelling VS Code sends, as a path
    with no drive. A root on another machine, or one that is not an existing
    directory, names nothing this server could bind."""
    parts = urlsplit(uri)
    if parts.scheme.lower() != "file" or parts.query or parts.fragment:
        return None
    path = unquote(parts.path)
    if parts.netloc not in ("", "localhost"):
        if os.name != "nt":
            return None
        path = f"//{parts.netloc}{path}"
    elif os.name == "nt" and len(path) > 2 and path[0] == "/" and path[2] == ":":
        path = path[1:]
    folder = Path(path)
    if not folder.is_absolute() or not folder.is_dir():
        return None
    return folder.resolve()


def _loads_configuration(folder: Path) -> bool:
    try:
        load_authoritative_config(folder)
    except ConfigError:
        return False
    return True


class UnprovisionedToolService:
    """The MCP server for a workspace whose configuration does not exist yet.

    Until a configuration exists it lists every tool and refuses all but one of
    them. The moment a configuration exists it binds a real service to it, lists
    the tools that configuration can use, and hands every call on, so the session
    that generated the configuration is the session that can then read the bench.
    The host is told of the change with `notifications/tools/list_changed` (see
    `agentic_hil.mcp.tool_list_changed`).
    """

    def __init__(self, workspace: Path, frontend: str = "mcp", *, claude_code_plugin: bool = False):
        self.workspace = Path(workspace).resolve()
        self._frontend = frontend
        # Carried to the service this object binds once a configuration exists, so a
        # plugin server that started before its project was configured keeps the answer.
        self._claude_code_plugin = claude_code_plugin
        self._service: AgenticHILToolService | None = None
        self._lock = threading.RLock()
        # Whether the host declared at initialize that it answers `roots/list`.
        # Only then is it asked which folder it has open.
        self.host_names_folders = False

    @property
    def movable(self) -> bool:
        """Whether a folder the host names may still become the workspace.

        Only until a configuration is bound: after that the session has a
        policy, a state directory and possibly a run, and none of them moves."""
        with self._lock:
            return self._service is None

    def serve_host_roots(self, uris: list[str]) -> None:
        """Serve the folder the host has open, when its roots name exactly one.

        One local folder is that folder, configured or not, so a configuration
        generated from here is generated for it. Several are narrowed to the ones
        with a configuration that loads, and serve only if that leaves one. Any
        other answer leaves the workspace where the server started: guessing
        between projects would bind the wrong bench's policy."""
        folders = list(dict.fromkeys(folder for uri in uris if (folder := root_folder(uri)) is not None))
        if len(folders) > 1:
            folders = [folder for folder in folders if _loads_configuration(folder)]
        if len(folders) != 1:
            return
        with self._lock:
            if self._service is None:
                self.workspace = folders[0]

    @property
    def config(self) -> AgenticHILConfig | None:
        service = self._bind()
        return service.config if service is not None else None

    def _bind(self) -> AgenticHILToolService | None:
        with self._lock:
            if self._service is None:
                try:
                    config = load_authoritative_config(self.workspace)
                except ConfigError:
                    return None
                self._service = AgenticHILToolService(
                    config, frontend=self._frontend, claude_code_plugin=self._claude_code_plugin
                )
            return self._service

    def call(self, name: str, arguments: JsonObject | None = None) -> JsonObject:
        service = self._bind()
        # Once a configuration exists this object is a forwarder and nothing
        # else. Every call goes through the bound service, including
        # `project_config_create`: that service is what attaches the staleness
        # block to a result, and the sequence this class exists for (start with
        # no configuration, create one, let the operator edit it, call create
        # again) ends in exactly the refusal that would otherwise be returned
        # around it. A `permission_denied` from an edited file, with nothing to
        # say the file had been edited, is the silence this whole block reports.
        if service is not None:
            return service.call(name, arguments)
        if name == PROJECT_CONFIG_CREATE:
            if arguments is not None and not isinstance(arguments, dict):
                return invalid_argument(name, "$", "type", "Tool arguments must be an object.")
            validation_error = validate_tool_arguments(name, arguments if isinstance(arguments, dict) else {})
            if validation_error is not None:
                return validation_error
            # The genuinely unprovisioned case, and the only one that bootstraps:
            # there is no configuration to be gated by, so the gate is the path
            # re-read under the lock inside `project_config_create`.
            args = arguments if isinstance(arguments, dict) else {}
            result = project_config_create(self.workspace, None, probe_id=args.get("probe_id"))
            if overall_success(result):
                # Bind what this call just wrote, so the tools it unblocks are
                # usable from the session that unblocked them.
                self._bind()
            return result
        if name == "debugger_probes_list":
            if arguments is not None and not isinstance(arguments, dict):
                return invalid_argument(name, "$", "type", "Tool arguments must be an object.")
            validation_error = validate_tool_arguments(name, arguments if isinstance(arguments, dict) else {})
            if validation_error is not None:
                return validation_error
            return unprovisioned_debugger_probes_list(self.workspace)
        if name == SERVER_UPGRADE and self._claude_code_plugin:
            # The plugin's answer is fixed by how the plugin started this process, not
            # by a configuration, so it is given here too rather than sending the
            # caller to `project_config_create` first.
            if arguments is not None and not isinstance(arguments, dict):
                return invalid_argument(name, "$", "type", "Tool arguments must be an object.")
            validation_error = validate_tool_arguments(name, arguments if isinstance(arguments, dict) else {})
            if validation_error is not None:
                return validation_error
            return upgrade_through_plugin_update()
        if name not in MCP_TOOL_NAMES:
            return {"ok": False, "tool": name, "error_type": "unknown_tool", "summary": "Unknown Agentic HIL tool.", **remediation_fields("unknown_tool")}
        return unprovisioned_tool_error(name, self.workspace)

    def close(self) -> None:
        with self._lock:
            if self._service is not None:
                self._service.close()
