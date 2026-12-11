from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Any

from jsonschema import Draft202012Validator

from agentic_hil.config import format_field_path
from agentic_hil.knowledge import TOOL_REFERENCE_URI_PREFIX, remediation_fields
from agentic_hil.readuntil import CAN_ID_MAX, UNTIL_MAX_CHARACTERS, UNTIL_MAX_ENTRIES
from agentic_hil.types import AgenticHILConfig, JsonObject

EMPTY_OBJECT_SCHEMA: JsonObject = {"type": "object", "properties": {}, "additionalProperties": False}
NONEMPTY_STRING: JsonObject = {"type": "string", "minLength": 1}
SYMBOL_NAME: JsonObject = {"type": "string", "pattern": r"^[A-Za-z_][A-Za-z0-9_]*(?:::[A-Za-z_][A-Za-z0-9_]*)*$"}
TIMEOUT: JsonObject = {"type": "number", "minimum": 0}
# What a read waits for: one text or arbitration id, or a short list of them.
# The limits are the ones `readuntil` checks, which a caller outside these
# schemas goes through as well, together with the check no schema can make:
# that each text can be encoded in the port's own encoding.
UNTIL_TEXT: JsonObject = {"type": "string", "minLength": 1, "maxLength": UNTIL_MAX_CHARACTERS}
UNTIL: JsonObject = {"oneOf": [UNTIL_TEXT, {"type": "array", "minItems": 1, "maxItems": UNTIL_MAX_ENTRIES, "items": UNTIL_TEXT}]}
UNTIL_CAN_ID: JsonObject = {"type": "integer", "minimum": 0, "maximum": CAN_ID_MAX}
UNTIL_ID: JsonObject = {"oneOf": [UNTIL_CAN_ID, {"type": "array", "minItems": 1, "maxItems": UNTIL_MAX_ENTRIES, "items": UNTIL_CAN_ID}]}
BREAKPOINT_LOCATION: JsonObject = {
    "oneOf": [
        {"type": "string", "pattern": r"^[A-Za-z_][A-Za-z0-9_]*(?:::[A-Za-z_][A-Za-z0-9_]*)*$"},
        {
            "type": "object",
            "additionalProperties": False,
            "required": ["symbol"],
            "properties": {"symbol": {"type": "string", "pattern": r"^[A-Za-z_][A-Za-z0-9_]*(?:::[A-Za-z_][A-Za-z0-9_]*)*$"}},
        },
        {
            "type": "object",
            "additionalProperties": False,
            "required": ["function"],
            "properties": {"function": {"type": "string", "pattern": r"^[A-Za-z_][A-Za-z0-9_]*(?:::[A-Za-z_][A-Za-z0-9_]*)*$"}},
        },
        {
            "type": "object",
            "additionalProperties": False,
            "required": ["file", "line"],
            "properties": {
                "file": {"type": "string", "pattern": r"^[A-Za-z0-9_./\\:-]+$", "not": {"pattern": r"(?:^|[/\\])\.\.(?:$|[/\\])"}},
                "line": {"type": "integer", "minimum": 1},
            },
        },
    ]
}


def object_schema(
    properties: JsonObject | None = None,
    *,
    required: list[str] | None = None,
    one_of: list[JsonObject] | None = None,
) -> JsonObject:
    schema: JsonObject = {"type": "object", "properties": properties or {}, "additionalProperties": False}
    if required:
        schema["required"] = required
    if one_of:
        schema["oneOf"] = one_of
    return schema


# Where a COM session's defmt table comes from: `true` for the ELF the last
# confirmed flash wrote, an ELF named outright, or `false` to stop decoding.
DEFMT_SOURCE: JsonObject = {
    "oneOf": [
        {"type": "boolean"},
        object_schema({"image_path": {**NONEMPTY_STRING, "description": "An ELF in the workspace, validated as flash_firmware validates the image it flashes."}}, required=["image_path"]),
    ]
}

# The two arguments every power supply tool takes.
SUPPLY_ID: JsonObject = {**NONEMPTY_STRING, "description": "A `power_supplies` entry of the authoritative configuration, else `unknown_device`."}
SUPPLY_CHANNEL: JsonObject = {"type": "integer", "minimum": 1, "description": "Output channel, numbered from 1. Required on a supply with more than one channel."}


# One entry of a run's declaration. `id` names the *config entry*; the lock this
# resolves to is derived from the hardware behind it, so two entries describing
# one physical unit collapse onto one lock. The DUT is not a kind here: it is
# what the devices drive, not something that drives.
DEVICE_SELECTOR: JsonObject = {
    "type": "object",
    "additionalProperties": False,
    "required": ["kind"],
    "properties": {
        "kind": {
            "type": "string",
            "enum": ["debugger", "uart", "can", "power_supply"],
            "description": "debugger (a `debuggers` entry), uart (`com_ports`), can (`can_buses`) or power_supply (`power_supplies`). The board under test is not a kind.",
        },
        # Optional only for a debugger, and then it means the debugger this
        # server is bound to, or the only one configured: with several and no
        # binding, naming none is how the wrong board is taken, so it is refused.
        "id": {
            **NONEMPTY_STRING,
            "description": (
                "The config entry's name, else `unknown_device`. Required for uart, can and power_supply; a debugger may "
                "omit it, meaning the one this server is bound to or the only one, else `invalid_argument`."
            ),
        },
        "participant": {
            **NONEMPTY_STRING,
            "description": (
                "Only for can, else `invalid_argument`. Required on a bus with `shares` (`can_participant_required`); "
                "a name the bus lacks fails `can_participant_not_configured`."
            ),
        },
    },
}

MCP_TOOLS: list[JsonObject] = [
    {"name": "debugger_info", "description": "Check the debugger backend is installed: runs only --version, at most 10 s; contacts no probe or board. Replaces openocd. Returns backend, executable, version, config_status. Next: debugger_probes_list (probe ids), probe_target (board). Failures: debugger_not_found (missing), timeout; not_supported unless exactly one debugger is configured; permission_denied without allow_probe (config version 1).", "inputSchema": EMPTY_OBJECT_SCHEMA},
    {"name": "debugger_probes_list", "description": "List probe ids without contacting a board. Before config: locked bootstrap; afterward: configured backend. Returns each probe_id to set on the debugger entry. STM32CubeProgrammer uses its fixed listing; pyOCD runs `pyocd json --probes --no-config` instead of st-info. OpenOCD reads USB serial inventory (complete false, unreadable adapters: not_supported). Failure: probe_discovery_failed.", "inputSchema": EMPTY_OBJECT_SCHEMA},
    {"name": "probe_target", "description": "Connect the in-circuit debugger or programmer to the board and confirm it answers (target_detected true), with no reset and no flash; reset_target resets. Replaces openocd. Refused with resource_busy while a debug session is open. Failures: adapter_not_found (no probe), target_not_detected (board silent), debugger_not_found (backend missing), timeout (one command over debugger.timeout_s).", "inputSchema": EMPTY_OBJECT_SCHEMA},
    {"name": "artifact_upload", "description": "Store a firmware image in artifacts.upload_directory and return its artifact_id for flash_firmware or debug_start_session; no board needed. Give image_path, or filename with data_base64, else invalid_argument. Needs allow_upload, else permission_denied. The id is the sha256 of the bytes plus the lowercased extension: same bytes and extension, same id. Unsafe destination: unsafe_configured_path.", "inputSchema": object_schema({"image_path": {**NONEMPTY_STRING, "description": "Local file to store, inside the workspace and artifacts.allowed_roots (build if unset), with an allowed extension (.elf, .hex, .bin). Missing: artifact_not_found; invalid: artifact_validation_failed."}, "filename": {**NONEMPTY_STRING, "description": "Bare name for data_base64, no path (like app.elf); its lowercased extension picks the format check and ends the artifact_id. A path: invalid_argument."}, "data_base64": {**NONEMPTY_STRING, "description": "The image as padded standard base64, whitespace ignored, else invalid_argument. Decoded, at most artifacts.max_upload_size_mb MiB (default 64), else artifact_too_large."}}, one_of=[{"required": ["image_path"]}, {"required": ["filename", "data_base64"]}])},
    {"name": "flash_firmware", "description": "Flash board firmware via a debugger or programmer, not st-flash; every call writes it again. Needs allow_flash, else permission_denied; exactly one: image_path or artifact_id. resource_busy: debug_stop_session first; device_busy: held elsewhere. timeout_s (default 60 seconds) caps each debugger command, else timeout. No bench_run_start needed; capture with reset_after_flash adds boot output.", "inputSchema": object_schema({"image_path": {**NONEMPTY_STRING, "description": "A .elf, .hex or .bin inside the workspace and artifacts.allowed_roots (build if unset). A .bin needs flash_address on every backend. pyOCD does not verify (verify false)."}, "artifact_id": {**NONEMPTY_STRING, "description": "An artifact_id from artifact_upload, not with image_path; needs allow_upload, else permission_denied. Refused: artifact_not_found, artifact_validation_failed, artifact_too_large (max_upload_size_mb)."}, "reset_after_flash": {"type": "boolean", "default": False, "description": "Reset the board after flashing; needs allow_reset, else permission_denied. Default false: not reset. If a failed flash leaves an incident, recovery.auto_recover may try a reset into halt."}, "capture": {**object_schema({"port_id": {**NONEMPTY_STRING, "description": "Configured COM port to read."}, "until": {**UNTIL, "description": "Text to wait for, or up to 8 texts of at most 256 characters each, as in com_read."}, "wait_timeout_s": {**TIMEOUT, "description": "Seconds to wait once the flash ends; 10 by default, 60 at most."}, "max_bytes": {"type": "integer", "minimum": 1, "description": "Most bytes to return; the port's max_buffer_bytes by default."}, "defmt": {"type": "boolean", "default": False, "description": "true: decode the boot output as defmt with the table of the ELF this call flashes, read before the flash; an image without one is defmt_table_invalid and flashes nothing."}}, required=["port_id"]), "description": "Read a COM port across the flash: opened before it, ended by a match, max_bytes or the wait. Needs reset_after_flash. A read failing after a good flash is ok false, image written."}}, one_of=[{"required": ["image_path"]}, {"required": ["artifact_id"]}])},
    {"name": "reset_target", "description": "Reset the board through the in-circuit debugger or programmer: the firmware restarts, flash is kept. Replaces st-util. Needs allow_reset (else permission_denied). Refused with resource_busy while a debug session is open: debug_stop_session first. To check the board without a reset use probe_target. Failures: reset_failed (reset not confirmed), timeout (one command over debugger.timeout_s).", "inputSchema": object_schema({"mode": {"type": "string", "enum": ["run", "halt", "init"], "default": "run", "description": "Default 'run' (core executes); 'halt' stops the core at reset; 'init' also runs the reset-init script (clocks, wait states, watchdog), OpenOCD-only, else not_supported."}})},
    {"name": "debug_start_session", "description": "Opens a GDB session on an ELF for debug_continue and debug_halt. OpenOCD, pyOCD or ST-LINK_gdbserver; else not_supported. Needs GDB (debug.gdb_executable or PATH), the debugger's executable and allow_raw_debugger_commands off. Returns the core halted: session (status, stop_reason), log_path. A second start: session_already_active. debug_get_session_status inspects it; debug_stop_session ends it.", "inputSchema": object_schema({"image_path": {**NONEMPTY_STRING, "description": "Path to a .elf file, relative to the workspace or absolute, inside the workspace and (by default) artifacts.allowed_roots. Give this or artifact_id, not both."}, "artifact_id": {**NONEMPTY_STRING, "description": "Id of an ELF stored with artifact_upload. Give this or image_path, not both."}, "mode": {"type": "string", "enum": ["attach", "reset_halt", "load"], "default": "attach", "description": "attach (default): halts the core, no reset. reset_halt: resets, halts; needs allow_reset. load: resets, flashes the ELF, resets, halts; needs allow_reset and allow_flash, not allow_mass_erase."}, "timeout_s": {**TIMEOUT, "description": "Seconds. Default and ceiling: the debugger entry's timeout_s (60 unless set); 0.1 at least. Bounds the debug server's start and each GDB step (10 s at most). Expiry: timeout."}}, one_of=[{"required": ["image_path"]}, {"required": ["artifact_id"]}])},
    {"name": "debug_stop_session", "description": "Ends the debug_start_session session; debug_halt keeps it open. Confirms core halted, disables resume on detach, ends GDB and debug server, drops breakpoints, frees flash_firmware and reset_target. OpenOCD, pyOCD or ST-LINK_gdbserver only; else not_supported. Success: safe_state_confirmed true. No session: ok, active false. Unproven: ok false, cleanup_required, hardware_state unknown, quarantined.", "inputSchema": object_schema({"timeout_s": {**TIMEOUT, "description": "Seconds per teardown step. Default and ceiling: 5, or the debugger's timeout_s if lower; 0.1 at least. Fails: halt_not_confirmed, breakpoints_not_removed, detach_resume_not_confirmed, cleanup_failed."}})},
    {"name": "debug_get_session_status", "description": "Reports if the debug_start_session session is open and its status: halted, running, error or cleanup_required. Records new stops; never halts or resumes the core; debug_halt halts, debug_get_stop_reason reads the last stop. Abnormal stop: ok true, target_ok false, target_error_type. No session: ok, active false, status stopped. GDB server only, exactly one debugger configured; else not_supported.", "inputSchema": EMPTY_OBJECT_SCHEMA},
    {"name": "debug_set_breakpoint", "description": "Adds a breakpoint in the debug_start_session session (else session_not_active) without resuming the core. Each call adds one and returns its breakpoint id; debug_list_breakpoints lists them. A location without a grant answers permission_denied. An unconfirmed insert answers cleanup_required; call debug_clear_breakpoints. GDB server only, exactly one debugger configured; else not_supported.", "inputSchema": object_schema({"location": {**BREAKPOINT_LOCATION, "description": "\"main\", {\"symbol\": \"main\"}, {\"function\": \"main\"}: C identifier, needs debug.allowed_symbols or debug.allow_all_symbols. {\"file\": \"a.c\", \"line\": 9}: line from 1, no '..', needs debug.allow_all_symbols."}}, required=["location"])},
    {"name": "debug_list_breakpoints", "description": "Lists the breakpoints from the debug_start_session session's own record without asking GDB: breakpoints (id, backend_id, location), status, and cleanup_required, quarantined and hardware_state when cleanup is unconfirmed. Never halts or resumes the core. No session: ok, active false. debug_clear_breakpoints removes them. GDB server only, exactly one debugger configured; else not_supported.", "inputSchema": EMPTY_OBJECT_SCHEMA},
    {"name": "debug_clear_breakpoints", "description": "Removes every breakpoint GDB holds in the debug_start_session session (else session_not_active), then checks none is left. It neither resumes nor halts the core. It answers cleared (the count) and backend_reconciled true; a second call clears 0. Unconfirmed: ok false, breakpoint_reconciliation_failed; a retry is safe. GDB server only, exactly one debugger configured; else not_supported.", "inputSchema": EMPTY_OBJECT_SCHEMA},
    {"name": "debug_continue", "description": "Resumes the core in the debug_start_session session until it stops. Needs allow_debug_execution, else permission_denied. Returns stop_reason, stop (frame): breakpoint_hit is ok; unexpected_breakpoint and target_exception are not. An exception or debugger_error stop is not resumed. No session: session_not_active. GDB server only, exactly one debugger configured; else not_supported.", "inputSchema": object_schema({"timeout_s": {**TIMEOUT, "description": "Seconds to wait for a stop. Default and ceiling: the debugger entry's timeout_s (60 unless set); under 0.1 counts as 0.1 first. Expiry: interrupt, its stop, up to 5 s each; timeout, halt_confirmed."}})},
    {"name": "debug_halt", "description": "Halts the core; the session stays open. Needs debug_start_session (else session_not_active) on a GDB server, exactly one debugger configured, else not_supported. Returns stop_reason halted or a stopped core's recorded stop. If an acknowledged interrupt's stop times out, ok and halt_confirmed are false, target_state unknown, quarantined; a confirmed halt lifts it unless the session is in error.", "inputSchema": object_schema({"timeout_s": {**TIMEOUT, "description": "Seconds each for the interrupt and stop. The default and ceiling is 10, or the debugger's timeout_s if lower; under 0.1 counts as 0.1 first. Expiry answers timeout. A stopped core gets no interrupt."}})},
    {"name": "debug_get_stop_reason", "description": "Reads why the core last stopped: stop_reason (breakpoint_hit, halted, exception), stop (frame). Records a new stop; never halts or resumes the core. Abnormal stop: ok true, target_ok false, target_error_type. None yet: stop_reason_not_available. Without debug_start_session: session_not_active. Session: debug_get_session_status. GDB server only, exactly one debugger configured; else not_supported.", "inputSchema": EMPTY_OBJECT_SCHEMA},
    {"name": "debug_symbol_info", "description": "Find a symbol's hex address, size_bytes and resolved_from in the ELF. Reads no target memory; for bytes use debug_symbol_value, for Intel HEX debug_dump_symbol_ihex. OpenOCD needs debug_start_session (else session_not_active). pyOCD and STM32CubeProgrammer use an open session, else the ELF flash_firmware last wrote (else symbol_source_not_available; symbol_source_changed if changed since).", "inputSchema": object_schema({"symbol": {**SYMBOL_NAME, "description": "C identifier, optionally ::-qualified, e.g. boot_counter. Allowed if in debug.allowed_symbols or debug.allow_all_symbols is true (default false), else permission_denied. Not in ELF: symbol_not_found."}}, required=["symbol"])},
    {"name": "debug_symbol_value", "description": "Reads a symbol from target memory, like gdb print. Address: debug_symbol_info; file: debug_dump_symbol_ihex. Returns hex plus value_unsigned and value_signed at 1/2/4/8 bytes. OpenOCD needs debug_start_session (else session_not_active); pyOCD and STM32CubeProgrammer use an open session, else flash_firmware's last ELF (else symbol_source_not_available). Over max_dump_size_bytes: permission_denied.", "inputSchema": object_schema({"symbol": {**SYMBOL_NAME, "description": "C identifier, optionally ::-qualified, e.g. boot_counter. Allowed if in debug.allowed_symbols or debug.allow_all_symbols is true (default false), else permission_denied. Not in ELF: symbol_not_found."}}, required=["symbol"])},
    {"name": "debug_dump_symbol_ihex", "description": "Read a symbol from target memory and write it as Intel HEX to output_path; returns address, size_bytes and output. Value inline: debug_symbol_value. OpenOCD needs debug_start_session (else session_not_active); pyOCD and STM32CubeProgrammer use an open session, else the ELF flash_firmware last wrote (else symbol_source_not_available). Over debug.max_dump_size_bytes: permission_denied.", "inputSchema": object_schema({"symbol": {**SYMBOL_NAME, "description": "C identifier, optionally ::-qualified, e.g. boot_counter. Allowed if in debug.allowed_symbols or debug.allow_all_symbols is true (default false), else permission_denied. Not in ELF: symbol_not_found."}, "output_path": {**NONEMPTY_STRING, "description": "Workspace path ending .hex or .ihex, no '..' segment, under artifacts.allowed_roots if validation.require_allowed_root (default true), else output_validation_failed. Folders created, a file replaced."}}, required=["symbol", "output_path"])},
    {"name": "get_last_report", "description": "Return the newest stored hardware report, pass or fail, under `report`. For the last failure diagnosed, even after successes, use classify_last_error. Needs no board; reading changes nothing. After a failure it can be the recovery's reset_target or probe_target (report.tool). ok stays true for a failed report: judge report.ok, report.audit_ok, report.cleanup_required. None yet: report_not_found.", "inputSchema": EMPTY_OBJECT_SCHEMA},
    {"name": "classify_last_error", "description": "Explain the last hardware failure. Unlike get_last_report, the failure survives later successes. Returns error_type (its code), likely_causes (what to check), report_path and log_path (evidence). source_tool is the failed tool, or reset_target if a flash's recovery reset failed too. Flash refusals by allow_flash or allow_mass_erase record nothing. Needs no board; no failure yet: report_not_found.", "inputSchema": EMPTY_OBJECT_SCHEMA},
    {"name": "com_ports_list", "description": "List `com_ports` entries in ports by port_id, which com_session_start takes (not a device path), with `session_active`. Opens no port. `available_com_ports` holds host ports, or `permission_denied` on version 1 unless a configured port may be read, `serial_backend_not_available` without pyserial, `com_port_discovery_failed` on OS errors; the call stays ok. Use this instead of picocom or /dev/tty*.", "inputSchema": EMPTY_OBJECT_SCHEMA},
    {"name": "com_session_start", "description": "Open the serial port a com_ports entry names and hold it, with its machine-wide lock, until com_session_stop; a reader buffers what the board sends for com_read. DTR and RTS are driven as configured on open, which can reset a board. device_busy, resource_busy or com_port_busy: another server, process or program has the port. permission_denied: neither reading nor writing is allowed.", "inputSchema": object_schema({"port_id": {**NONEMPTY_STRING, "description": "Name of a com_ports entry (com_ports_list shows them), not a device path. Unknown names fail with com_port_not_configured; a device that will not open, with com_port_open_failed."}, "clear_buffer": {"type": "boolean", "default": True, "description": "Default true: discard bytes received so far, also on a repeat start for the same port_id, which keeps a live session (already_active) and replaces a failed one. False keeps them for com_read."}, "defmt": {**DEFMT_SOURCE, "description": "Decode defmt frames for com_read. true: the ELF flash_firmware last wrote; {\"image_path\": ...}: that ELF, proven false unless flashed here; false: stop. A bad table opens nothing."}}, required=["port_id"])},
    {"name": "com_session_stop", "description": "Stop the com_session_start reader on port_id, close the port and release its lock. The session log at log_path keeps unread bytes. Without a session it returns ok with was_active false. If the reader is still running after a total wait of max(1 s, timeout_s + 0.5 s), it returns com_port_close_failed and keeps the session registered for retry.", "inputSchema": object_schema({"port_id": {**NONEMPTY_STRING, "description": "Name of a com_ports entry in the project configuration (com_ports_list shows them), not a device path; an unknown name fails with com_port_not_configured."}}, required=["port_id"])},
    {"name": "com_write", "description": "Send bytes over the session com_session_start opened on port_id (else session_not_active); needs the port's allow_write (else permission_denied). At most max_write_bytes encoded bytes, 4096 by default. bytes_written counts the bytes sent; a short write returns serial_write_incomplete. Example: com_session_start port_id \"uart0\", com_write text \"hello\\r\\n\", com_read until \"\\n\", com_session_stop.", "inputSchema": object_schema({"port_id": {**NONEMPTY_STRING, "description": "Name of a com_ports entry in the project configuration (com_ports_list shows them), not a device path; an unknown name fails with com_port_not_configured."}, "text": {"type": "string", "description": "Characters to send, encoded with the port's configured encoding (utf-8 by default) and sent as is: no line ending is added, so include \\r\\n yourself. Give text or hex, not both."}, "hex": {"type": "string", "description": "Bytes as hexadecimal byte pairs, whitespace ignored, for example \"0d 0a\". Give hex or text, not both; hex suits binary payloads."}}, required=["port_id"], one_of=[{"required": ["text"]}, {"required": ["hex"]}])},
    {"name": "com_read", "description": "Read what the board sent on a COM port session from com_session_start (else session_not_active), instead of screen, minicom or picocom. With until, one call waits for a pattern instead of polling. Each byte is returned once, as text and hex. If until is not seen in time, the answer is still ok, with until_matched false and the bytes so far.", "inputSchema": object_schema({"port_id": {**NONEMPTY_STRING, "description": "The com_ports entry name (see com_ports_list), not a device path; an unknown name gives com_port_not_configured. Under config version 1, permission_denied unless allow_read is true."}, "max_bytes": {"type": "integer", "minimum": 1, "description": "Most bytes to return; default the port's max_buffer_bytes (65536 unless configured). The rest stays buffered, see buffer_remaining_bytes. With until, a wait also ends once max_bytes are buffered."}, "wait_timeout_s": {**TIMEOUT, "description": "Seconds to wait. Without until the default is 0 and a wait ends at the first bytes to arrive; with until the default is 10 s. Waits are capped at 60 s."}, "until": {**UNTIL, "description": "Text, or up to 8 texts, matched literally as bytes in the port's encoding, not as a regex. Returns the feedback through the first match; the rest stays buffered."}}, required=["port_id"])},
    {"name": "can_buses_list", "description": "List every `can_buses` entry in `buses`, keyed by bus_id, the name can_session_start, can_send and can_read take. Each shows `session_active`, `listen_only` with its `listen_only_enforcement`, `fd`, `max_frame_data_bytes` and `max_buffer_frames`; a bus with `shares` adds `active_participants`. Needs no session and opens no adapter. Use this instead of ip link or candump.", "inputSchema": EMPTY_OBJECT_SCHEMA},
    {"name": "can_session_start", "description": "Open a session on a configured CAN bus for can_send and can_read, until can_session_stop or server exit. Returns `session`; a repeat call answers `already_active: true`. Fails `can_bus_not_configured`, `device_busy` or `resource_busy` (bus held), `can_adapter_timeout` (bridge `timeout_s`, default 10 s), and on a `listen_only` bus `can_listen_only_unsupported` or `can_listen_only_unconfirmed`.", "inputSchema": object_schema({"bus_id": {**NONEMPTY_STRING, "description": "A `can_buses` entry (can_buses_list). peak needs PCAN-Basic, socketcan an up interface, both via python-can (`agentic-hil[can]`, else `can_backend_not_available`); process runs a bridge `executable`."}, "participant": {**NONEMPTY_STRING, "description": "Required on a bus with `shares`; any other name, or any name on a bus without `shares`, fails `can_participant_not_configured`. A broker owns the adapter; each participant gets its own filtered queue."}, "clear_rx_queue": {"type": "boolean", "default": True, "description": "Default true: discard frames already queued, also on a repeat call, counted in `frames_drained`. Bounded: a queue that keeps filling fails `can_queue_clear_limit`. Ignored for a participant."}}, required=["bus_id"])},
    {"name": "can_session_stop", "description": "Close the can_session_start session on bus_id when done with the bus; its lease is released. Its adapter closes unless other participants share the bus. A declared run still holds the bus. can_send and can_read then answer `session_not_active`. With no session open, `was_active` is false. If the close fails or a bridge is silent for 1 s, it returns `can_adapter_close_failed` and keeps the session.", "inputSchema": object_schema({"bus_id": {**NONEMPTY_STRING, "description": "A `can_buses` entry from can_buses_list, else `can_bus_not_configured`. Example: can_session_start(bus_id=\"bench\"), can_read(bus_id=\"bench\", max_frames=10), can_session_stop(bus_id=\"bench\")."}, "participant": {**NONEMPTY_STRING, "description": "Required on a bus with `shares`: only this participant detaches, the others stay. A name with no open session, or any name on a bus without `shares`, answers `was_active: false` and closes nothing."}}, required=["bus_id"])},
    {"name": "can_send", "description": "Send one CAN frame (CAN FD on an `fd: true` bus) on the can_session_start session, else `session_not_active`. Needs the bus `allow_write`, else `permission_denied`; a `listen_only` bus refuses with `can_listen_only_mode`. A repeat sends again. `ok`: the adapter accepted it, not that a node ACKed it. `can_send_failed` sets `cleanup_required`: it may have gone out. Use this instead of cansend.", "inputSchema": object_schema({"bus_id": {**NONEMPTY_STRING, "description": "A `can_buses` entry (can_buses_list), else `can_bus_not_configured`. The adapter gets the bus `timeout_s` (default 10 s) to take the frame; replies come from can_read."}, "participant": {**NONEMPTY_STRING, "description": "Required with `shares`; needs its own `allow_write`. frame_id must pass its filter (`can_participant_filter_violation`). Sends spend its budget; `can_participant_frame_budget_exhausted` ends its run."}, "frame_id": {"oneOf": [{"type": "integer", "minimum": 0}, {"type": "string", "pattern": r"^(?:0[xX][0-9A-Fa-f]+|[0-9]+)$"}], "description": "Arbitration id: an integer, a decimal string or a 0x hex string. 0 to 0x7FF, or 0 to 0x1FFFFFFF when extended, else `invalid_argument`. The result echoes the sent `frame`."}, "extended": {"type": "boolean", "default": False, "description": "Default false: 11-bit standard id. True: 29-bit extended id."}, "rtr": {"type": "boolean", "default": False, "description": "Default false: a data frame. True sends a remote frame; an `fd: true` bus refuses it with `can_fd_remote_frame_unsupported`."}, "data_hex": {"type": "string", "default": "", "description": "Hex byte pairs, whitespace ignored; default empty. At most `max_frame_data_bytes`; classic over 8 bytes: `can_classic_frame_too_large`; FD only 0-8,12,16,20,24,32,48,64: `can_fd_frame_length_invalid`."}}, required=["bus_id", "frame_id"])},
    {"name": "can_read", "description": "Read the CAN frames your can_session_start session received into `frames`, counted by `frames_read`. Use it instead of candump; to wait for a reply, pass until_id rather than polling. Without a session: `session_not_active`. Returned frames are consumed; an empty read is still ok. Adapter faults: `can_read_failed`; after `can_adapter_invalid_response`, can_session_stop and start again.", "inputSchema": object_schema({"bus_id": {**NONEMPTY_STRING, "description": "A `can_buses` entry (can_buses_list), else `can_bus_not_configured`."}, "participant": {**NONEMPTY_STRING, "description": "Required on a bus with `shares`. It reads only frames its filter accepts, never its own sends. Each frame read spends its budget; `can_participant_frame_budget_exhausted` ends its run."}, "max_frames": {"type": "integer", "minimum": 1, "description": "Most frames to return, 1 to the bus `max_buffer_frames` (1024 unless configured), else `invalid_argument`. Default `max_buffer_frames`."}, "wait_timeout_s": {**TIMEOUT, "description": "Seconds to wait for frames. Without until_id: default 0 (answer at once with what is queued), at most the bus `timeout_s` (default 10 s) and 60 s. With until_id: default 10 s, at most 60 s."}, "until_id": {**UNTIL_ID, "description": "Integer id (0 to 0x1FFFFFFF) to wait for, or a list of 1 to 8. Returns the frames read through the first match. Only the numeric id is compared, not the extended flag."}}, required=["bus_id"])},
    {"name": "power_supply_status", "description": "Read a configured bench power supply: per channel its set points, measured voltage and current, output state, protection and effective limits, each exact or null where the type cannot read it. Writes nothing and needs no grant. `missing_limits` and `writes_refused_reason` say why writes on a channel would be refused. A unit other than the configured one fails `power_supply_identity_mismatch`.", "inputSchema": object_schema({"supply_id": SUPPLY_ID, "channel": {**SUPPLY_CHANNEL, "description": "Output channel, numbered from 1. Without it every channel is read."}}, required=["supply_id"])},
    {"name": "power_supply_set", "description": "Set the voltage, the current or both on one supply channel. Needs `allow_set`. Refused before contact when the configuration sets no limit for the channel, or a value is above its effective limit (`power_supply_limit_exceeded`). Arms the supply's protection at the limits first, writes, and reads every value back exactly (`power_supply_readback_mismatch`). Does not switch the output.", "inputSchema": object_schema({"supply_id": SUPPLY_ID, "channel": SUPPLY_CHANNEL, "voltage_v": {"type": "number", "minimum": 0, "description": "Voltage set point in V, a multiple of the type's resolution and at most the effective limit. Never rounded."}, "current_a": {"type": "number", "minimum": 0, "description": "Current set point in A, a multiple of the type's resolution and at most the effective limit. Never rounded."}}, required=["supply_id"])},
    {"name": "power_supply_output", "description": "Switch one supply channel's output on or off and read the state back. Needs `allow_output`. Before switching on, the stored set points are held to the effective limits and the protection is armed at them. A type that cannot read its output state is refused before contact (`not_supported`). Switching to the state already held changes nothing.", "inputSchema": object_schema({"supply_id": SUPPLY_ID, "channel": SUPPLY_CHANNEL, "on": {"type": "boolean", "description": "true switches the output on, false switches it off."}}, required=["supply_id", "on"])},
    {"name": "power_supply_cycle", "description": "Power-cycle the board on one supply channel: output off, wait `off_s`, output on, each state read back. Needs `allow_output`. The stored set points are held to the effective limits and the protection is armed at them first. A type that cannot read its output state is refused before contact (`not_supported`). Every call cycles the board again.", "inputSchema": object_schema({"supply_id": SUPPLY_ID, "channel": SUPPLY_CHANNEL, "off_s": {"type": "number", "minimum": 0.5, "maximum": 30, "description": "Seconds the output stays off, 0.5 to 30."}}, required=["supply_id", "off_s"])},
    {
        "name": "bench_run_start",
        "description": (
            "Declare a run holding the devices a sequence like flash, reset, read needs until bench_run_stop or "
            "server exit, no timeout; without one the board is free between calls. All or nothing: a refused start "
            "holds none. Other devices fail `undeclared_device`; a second start, `run_already_active`; a standing "
            "incident, `resource_quarantined`. A single call, or flash_firmware with capture, needs no run."
        ),
        "inputSchema": object_schema(
            {
                "devices": {
                    "type": "array",
                    "minItems": 1,
                    "items": DEVICE_SELECTOR,
                    "description": (
                        "The devices the run holds, one selector each, all resolved before any is locked. Success "
                        "returns them as `declared_devices`, with `run_label`."
                    ),
                },
                "label": {
                    **NONEMPTY_STRING,
                    "description": (
                        "Optional, no default: free text returned as `run_label` and shown as the holder's label to "
                        "anyone refused `device_busy`."
                    ),
                },
                "wait_s": {
                    "type": "number",
                    "minimum": 0,
                    "maximum": 900,
                    "description": (
                        "Seconds to wait for a device another holder has, 0 to 900. Default 0: a held device fails "
                        "`device_busy` at once."
                    ),
                },
            },
            required=["devices"],
        ),
    },
    {
        "name": "bench_run_stop",
        "description": (
            "End the bench_run_start run and release its devices (`released_devices`). With no run open it answers "
            "`run_was_active: false`. A COM, CAN or debug session still open keeps its own device: `open_leases`, "
            "`still_held_devices`. With an incident open it runs the recovery `recovery.auto_recover` allows (by "
            "default reset into halt, then a probe re-read), reported in `recovery`."
        ),
        "inputSchema": EMPTY_OBJECT_SCHEMA,
    },
    {
        "name": "bench_run_status",
        "description": (
            "Report whether this server has a run open (`run_active`), what it declared (`declared_devices`, "
            "`run_label`) and which devices it holds (`held_devices`); read it when unsure whether you still hold the "
            "bench. In memory only: what another process holds shows in hardware_lease_status."
        ),
        "inputSchema": EMPTY_OBJECT_SCHEMA,
    },
    # The plan is the declaration, so this tool takes no devices and no steps:
    # what a run touches is what its reviewed file says it touches, and an
    # argument that could add to that would put the plan and the run out of step.
    # `test_config_path` therefore selects a plan and nothing else, and is held to
    # the workspace exactly as the command line holds it.
    {
        "name": "test_reactor_run",
        "description": (
            "Run a test plan file (agentic-hil://reference/test-plan) on the board. For calls made one by one, use "
            "bench_run_start, whose open run refuses this with `run_already_active`. `permission_denied` and "
            "`device_busy` refuse at once, before any step. A failing step gets the recovery `recovery.auto_recover` "
            "allows, reported in `recovery`. With detach, poll test_reactor_status; test_reactor_stop ends it."
        ),
        "inputSchema": object_schema(
            {
                "test_config_path": {
                    **NONEMPTY_STRING,
                    "description": (
                        "Path inside workspace_root, relative to it; default `.agentic-hil/testconfig.yaml`. Missing: "
                        "`test_config_not_found`; unreadable: `test_config_unreadable`; outside or malformed: "
                        "`test_config_invalid`."
                    ),
                },
                "detach": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Default false: answers at the plan's end with `ok`, `steps`. True: once a worker holds the "
                        "devices (30 s max), not at the plan's end: `run`, `state` or the verdict; else "
                        "`run_worker_unresponsive`."
                    ),
                },
            }
        ),
    },
    {
        "name": "test_reactor_status",
        "description": (
            "Follow a detached test_reactor_run by its handle; for a bench_run_start run, use bench_run_status. `state` "
            "goes starting, running, then finished or stopped, or worker_gone if its process died; "
            "`stop_requested_at` dates a test_reactor_stop. Once ended, `run_ok` is the verdict and "
            "`canonical_report_path` its own report; `report_path` is a mirror the next run overwrites. Fails "
            "`run_state_invalid`."
        ),
        "inputSchema": object_schema(
            {
                "run": {
                    **NONEMPTY_STRING,
                    "description": (
                        "A handle from test_reactor_run's `run`: `run-` and 16 hex digits, else `invalid_argument`; "
                        "unknown: `run_not_found`. Leave it out to list this bench's runs: `runs`, `active_runs`."
                    ),
                },
            }
        ),
    },
    {
        "name": "test_reactor_stop",
        "description": (
            "Ask a test plan run to stop by writing a request it reads between steps. It finishes the step it is in "
            "(a delay or device wait ends early), closes its devices and writes its report; one still starting ends "
            "before any step. Answers at once `stop_requested: true`, also on a repeat; an ended run answers "
            "`stop_requested: false`. Fails `run_state_invalid`, or `run_worker_gone` (its process died)."
        ),
        "inputSchema": object_schema(
            {
                "run": {
                    **NONEMPTY_STRING,
                    "description": (
                        "A handle from test_reactor_run's `run`: `run-` and 16 hex digits, else `invalid_argument`; "
                        "one this bench never issued fails `run_not_found`."
                    ),
                },
            },
            required=["run"],
        ),
    },
    # Two optional arguments, and their types are the contract. There is no
    # `confirm_safe_state` boolean here and there will not be: that flag attests
    # that a physical board is still and holds the expected firmware, and a flag
    # the caller sets for itself is not a confirmation of anything. A schema test
    # pins its absence, as another pins the absent version argument on the
    # upgrade tool. `operator_statement` is the opposite shape and that is why it
    # is allowed to exist: it cannot be satisfied by a value the caller invents,
    # because what it has to contain is what a person said. A boolean can be
    # guessed into existence; a sentence about the state of a bench has to come
    # from somebody. The tool refuses an empty one for the same reason.
    #
    # `accept_config_change` is a boolean and belongs here all the same, because
    # it attests nothing about a board. It says the difference between two
    # configuration digests, both printed in the refusal that asks for it, has
    # been looked at. The refusal named this override from the day it existed
    # while the schema refused the argument it named, so the one way forward the
    # tool handed an agent dead-ended on the tool itself.
    {
        "name": "hardware_recover",
        "description": (
            "Clear the standing quarantine that blocks hardware calls. Call it when hardware_lease_status shows "
            "incident_stands, rather than deleting state files. It needs allow_recover and touches no hardware. A "
            "no-contact reason clears with no argument. Any other reason answers recovery_requires_physical_check: ask "
            "the operator, pass their answer verbatim as operator_statement, never invent one."
        ),
        "inputSchema": object_schema(
            {
                "operator_statement": {
                    **NONEMPTY_STRING,
                    "description": (
                        "The operator's own answer, asked in chat, passed verbatim; recorded in the ledger as theirs. "
                        "Never invent one. No statement clears an audit_broken reason: only its operator_command does."
                    ),
                },
                "accept_config_change": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Default false. True only after the operator has reviewed both digests a config_changed refusal "
                        "reports: accepts the configuration change since the incident; recorded in the ledger."
                    ),
                },
            }
        ),
    },
    # Reading is free, so this takes no arguments: it answers for the bench this
    # server is bound to, as `agentic-hil lease-status` does at a shell. The
    # server instructions, AGENTS.md and the error catalogue send a caller here
    # before `hardware_recover`, so the text says which incident is its to clear.
    {
        "name": "hardware_lease_status",
        "description": (
            "Read who holds this bench, from any process (`bench_held`, `held_devices`), and any open incident: "
            "`blocked`, `cleanup_reasons`, `auto_recoverable`, `quarantine_guidance`, `next_step`. Only "
            "`incident_stands: true` needs hardware_recover; otherwise the next hardware call settles it or stands it "
            "down. `standing_incidents` are other projects' incidents, not yours to clear. Drives no device."
        ),
        "inputSchema": EMPTY_OBJECT_SCHEMA,
    },
    # The optional selector only names an attached probe during initial
    # creation. The configuration still belongs to the workspace this server
    # is bound to, and no argument can supply configuration content or policy.
    {"name": "project_config_create", "description": "Generate this workspace's config from hardware, not by hand. Initial optional listed probe_id selects its probe and matching COM port when available; no config content or workspace path accepted. Writes every permission true except allow_raw_debugger_commands and allow_mass_erase, which it writes false so flashing works. Never ask for them to be turned on. Regeneration is the operator's call.", "inputSchema": object_schema({"probe_id": {**NONEMPTY_STRING, "description": "Optional attached serial from debugger_probes_list, for initial creation only. Unknown serials are refused before target contact."}})},
    # Reading is free, so this takes no arguments either: it answers for the one
    # configuration this server is bound to, in the state it is in.
    {
        "name": "project_config_describe",
        "description": (
            "List the keys project_config_set may change: writable_keys with current_value and value_schema, locked_keys "
            "naming in unlocked_by the permission that opens each. Read it before project_config_set instead of "
            "guessing; it needs no permission. writes_blocked_by_open_run is true while this server holds a run or "
            "session. Bad YAML answers config_invalid, an unreadable file config_unreadable."
        ),
        "inputSchema": EMPTY_OBJECT_SCHEMA,
    },
    # Field-wise and scalar-valued, and both halves of that are the contract.
    # There is no argument that takes a document, and `value` admits no object
    # and no array, so no subtree, and therefore no permissions: block hidden
    # inside one, can arrive as a value. The agent names keys from a closed set;
    # it does not author this file.
    {
        "name": "project_config_set",
        "description": (
            "Write values you choose to named keys of the configuration file. Call it after project_config_describe "
            "lists the keys, rather than editing the configuration file. Device keys need allow_config_description_write, "
            "permission keys allow_config_permissions_write, else permission_denied. Permissions only narrow: closing "
            "allow_config_permissions_write freezes them all at once (permissions_frozen)."
        ),
        "inputSchema": object_schema(
            {
                "changes": {
                    "type": "array",
                    "minItems": 1,
                    "description": (
                        "One or more {key, value} pairs, each key at most once, validated together: an unknown or "
                        "repeated key or a value its value_schema refuses answers invalid_argument and nothing is written."
                    ),
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["key", "value"],
                        "properties": {
                            "key": {"type": "string", "minLength": 1, "description": "Dotted key project_config_describe lists. Not in force until re-read (reload_required): project_config_reload_description takes target, debuggers, com_ports, can_buses keys, not debug or permissions."},
                            "value": {"type": ["string", "number", "integer", "boolean", "null"], "description": "A single scalar matching the key's value_schema; objects and arrays are refused. A permission key takes only false: true answers permission_widening_denied, since only the operator widens."},
                        },
                    },
                }
            },
            required=["changes"],
        ),
    },
    # Arguments select, never supply. Which of several attached probes, which
    # configured entry receives it, and nothing that could put a value of the
    # caller's choosing into the file. The values come from what is attached to
    # this machine, exactly as project_config_create's do.
    {
        "name": "project_config_adopt_hardware",
        "description": (
            "Fill the configuration keys that still hold placeholders from the attached probe. Call it once a board is "
            "attached, so nobody retypes its serial. It may also rename a COM device to its stable name and correct a "
            "stale identity_source. It writes only when apply is true, never flashes or erases. A read that leaves the "
            "board state unknown may get it reset into halt by recovery (resource_quarantined)."
        ),
        "inputSchema": object_schema(
            {
                "apply": {"type": "boolean", "default": False, "description": "Default false writes nothing. true writes carried via project_config_set (allow_config_description_write, else permission_denied), then call project_config_reload_description; none: applied false."},
                "probe_id": {**NONEMPTY_STRING, "description": "Serial of the attached probe to read, each read step taking up to 10 s; defaults to the configured probe_id. With neither, several attached probes answer ambiguous_hardware. Selects, never adds one."},
                "debugger_id": {**NONEMPTY_STRING, "description": "Configured debuggers entry that receives the values; needed when there are several (else invalid_argument). Not configured: unknown_device. An entry naming another probe: hardware_mismatch."},
                "com_port_id": {**NONEMPTY_STRING, "description": "com_ports entry for the discovered device; default: the one naming it, else the only one, else a new dut_uart, created with every permission false. Several, none named: unavailable."},
            }
        ),
    },
    # No arguments, and that is the contract twice over. There is nothing to
    # select (this server is bound to one configuration and re-reads that one),
    # and there is no flag, because a flag is where "also take the permissions"
    # would eventually be asked for, and the answer to that is that no such flag
    # exists on this surface at all.
    {
        "name": "project_config_reload_description",
        "description": (
            "Re-read target, debuggers, com_ports and can_buses from this workspace's configuration into the running "
            "server, never permissions or debug. Call it after project_config_set, project_config_adopt_hardware or a "
            "hand edit, rather than a restart. New devices get every permission false; changed grants need a restart "
            "(restart_required_for). description_changes lists what moved."
        ),
        "inputSchema": EMPTY_OBJECT_SCHEMA,
    },
    # No arguments, and here the empty schema is the security property rather
    # than a convenience. There is deliberately no way to name a
    # version: this tool lifts the installation to the newest release and can do
    # nothing else. A `version` argument would put the whole permission model
    # behind it: an agent that can install 0.7.x installs a release that reads
    # `permissions:` under weaker rules, and every narrowing an operator made is
    # undone by a downgrade rather than by a permission change. Downgrades and
    # exact versions stay at the shell, with the operator, and
    # `additionalProperties: false` is what refuses one that arrives anyway.
    {
        "name": "server_upgrade",
        "description": (
            "Upgrade this installation to the newest release with the uv, pipx or pip that installed it. Use it when the "
            "operator asks; it takes no arguments and needs allow_upgrade. Each manager run may take 600 s. "
            "running_version stays old until this server restarts. On Windows, ask the operator to run agentic-hil "
            "upgrade (upgrade_cli_only_on_host). On failure the operator runs any reinstall_command."
        ),
        "inputSchema": EMPTY_OBJECT_SCHEMA,
    },
]

# ---------------------------------------------------------------------------
# Tool annotations.
#
# `ToolAnnotations` as defined in the MCP schema for revision 2025-06-18 (the
# version this server advertises in `initialize`) and unchanged word for word
# in the current 2026-07-28 revision: `title`, `readOnlyHint`,
# `destructiveHint`, `idempotentHint`, `openWorldHint`.
#
# The title goes in `annotations.title` and not in the tool's own top-level
# `title`, deliberately. Both exist and the top-level one wins where a host
# supports it, but it only arrives with 2025-06-18 while `annotations.title`
# has been understood since 2025-03-26, and this server still negotiates down
# to 2024-11-05. One string, in the field the widest set of revisions reads.
#
# Without them a host has the tool's name and nothing else, and it judges by
# appearance: `project_config_reload_description` sits beside
# `project_config_set` and `project_config_create`, which do write, so a host
# blocked the one call that re-reads the file and the operator reconnected twice
# instead. The description says the reload re-reads the file, in prose, not in
# the field a machine reads.
#
# Three rules govern what may be written here, and two definitions decide the
# hard cases.
#
# **They are claims about behaviour, so they have to be true.** Each entry
# below follows what the implementation demonstrably does, not what the name
# suggests; where the answer is arguable the argument is in the comment above
# the entry. The by-name test in tests/test_tool_annotations.py is the gate.
#
# **Silence is a claim, because two of the defaults are not `false`.** Per the
# schema, `destructiveHint` defaults to **true** and `openWorldHint` defaults to
# **true**; only `readOnlyHint` and `idempotentHint` default to false. So a tool
# that does not say `destructiveHint: false` has said it may destroy, and every
# tool has to state `openWorldHint: false` outright. Conversely
# `destructiveHint` and `idempotentHint` are, in the schema's own words,
# "meaningful only when `readOnlyHint == false`", so a read-only tool declares
# neither: a `destructiveHint` beside `readOnlyHint: true` is a contradiction,
# not a belt-and-braces.
#
# **They are hints, and this server enforces nothing by them.** The schema says
# so ("all properties in ToolAnnotations are hints ... clients should never make
# tool use decisions based on ToolAnnotations received from untrusted servers"),
# and nothing in this package reads this table to decide anything. What decides
# is the authoritative configuration's permissions and the machine-wide device
# locks, exactly as before.
#
# What `readOnlyHint` is measured against here: the bench (the target and its
# probe, the configured COM ports and CAN buses, the workspace and the
# authoritative configuration). It is *not* measured against this server's own
# record that a call happened. Every hardware tool writes a report, most take a
# device lease, and several append to the audit ledger; if that counted as
# modifying the environment then no tool here could ever be read-only and the
# distinction the host needs would not exist. The carve-out is for the trail
# only, and it is the sole carve-out.
#
# `openWorldHint` is `false` on every tool that acts on the bench, which is all
# of them but one. A bench is a closed, named set: the target and the probe, the
# COM ports and CAN buses the authoritative configuration declares, the artifact
# store under the workspace, and that configuration itself. The four tools that
# read what is physically attached rather than what is configured
# (`debugger_probes_list`, `com_ports_list`, `project_config_adopt_hardware` and
# `project_config_create`) are bounded by one machine's hardware, which is
# still a closed domain and not the open world the schema contrasts a web search
# against.
#
# `server_upgrade` is the exception and the first honest `openWorldHint: true`
# here. It hands the installation to `uv`, `pipx` or `pip`, which
# resolve against a package index over the network: what arrives is whatever the
# newest release is at that moment, from an entity outside this machine and
# outside this configuration. That is the open world exactly as the schema means
# it, and a `false` there would be the one place this table told a host the
# opposite of what the code does.
TOOL_ANNOTATIONS: dict[str, JsonObject] = {
    # Runs `<backend executable> --version` and reads the configuration. No
    # probe is opened and no board is contacted.
    "debugger_info": {"title": "Debugger backend availability", "readOnlyHint": True, "openWorldHint": False},
    # Enumerates USB probes and stops there: `pyocd json --probes --no-config`
    # and `STM32_Programmer_CLI -l st-link-only`, both of which the backends
    # document as never connecting to a target (pyocd.py, stlink.py). OpenOCD
    # reads the host's USB serial inventory instead and reports complete false;
    # only an adapter that publishes no USB serial identity there is refused
    # not_supported (openocd.py). Nothing on the board is touched.
    "debugger_probes_list": {"title": "List connected debug probes", "readOnlyHint": True, "openWorldHint": False},
    # The arguable one, and it is deliberately *not* read-only.
    #
    # It reads, and it connects without resetting (OpenOCD `init; targets`,
    # pyOCD `status`, ST-Link `-HOTPLUG`), which is exactly why recovery is
    # allowed to use it as a predicate (docs/security-design.md). But connecting
    # is not nothing, and this repository has already said so twice, in the
    # quarantine inventory (knowledge.py) and in
    # docs/security-design.md: "being read-only is not being passive: an SWD
    # attach halts the core". Bringing a running core under debug control is a
    # change to the target's execution state, and the failure path treats it as
    # one: a probe that names no abort point leaves the physical state unknown
    # and is settled by a verified reset-into-halt, never by re-reading, which
    # is not what one does about a call that changed nothing. The repository's
    # own classification agrees: `probe_target` is in `debugger_effect_tools()`.
    #
    # So: it acts on the board, reversibly (destructiveHint false: nothing is
    # erased and a reset restores execution) and repeatably (idempotentHint true:
    # it connects, reads, disconnects, and leaves the target where the first
    # call left it).
    "probe_target": {"title": "Probe the target", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    # Content-addressed: the artifact id is `sha256(bytes) + suffix` and the
    # stored path is that id, so the only file a second upload of the same bytes
    # can overwrite is the byte-identical one already there, and a symlink
    # destination is refused outright. Additive, and idempotent by construction.
    "artifact_upload": {"title": "Upload a firmware artifact", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    # The irreversible one. Erases and programs the target's flash: what was on
    # the device before the call cannot be recovered from anything this server
    # holds. Not idempotent: a second flash of the same image erases and writes
    # the same sectors again, and with `reset_after_flash` resets the board
    # again; the end state matches but the call is not free.
    "flash_firmware": {"title": "Flash firmware", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    # Resets the running target. Nothing stored is lost, so this is not
    # destructive; it is also not idempotent, because a second reset throws away
    # whatever the firmware did since the first one.
    "reset_target": {"title": "Reset the target", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    # Destructive because of one mode: `mode: "load"` programs the ELF into
    # flash, which is why the gate demands `allow_flash` for it (tools.py): the
    # same irreversible write as flash_firmware, reached through a different
    # tool. `reset_halt` additionally resets. Only `attach` is passive, and a
    # hint cannot be conditional on an argument, so the tool is annotated for
    # what it may do.
    "debug_start_session": {"title": "Start a debug session", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    # Containment: tears the session down and releases what it held. Calling it
    # with no session open answers `ok` with `active: false` rather than
    # failing, so repeating it is genuinely free.
    "debug_stop_session": {"title": "Stop the debug session", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "debug_get_session_status": {"title": "Debug session status", "readOnlyHint": True, "openWorldHint": False},
    # Sets a breakpoint in the live session. Not idempotent: GDB numbers
    # breakpoints, so setting the same location twice yields two of them.
    "debug_set_breakpoint": {"title": "Set a breakpoint", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    "debug_list_breakpoints": {"title": "List breakpoints", "readOnlyHint": True, "openWorldHint": False},
    # Reconciles against GDB's own list and deletes only what GDB reports, so a
    # second call finds nothing left and clears nothing; the backend states
    # outright that clearing breakpoints does not change target execution state.
    "debug_clear_breakpoints": {"title": "Clear all breakpoints", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    # Resumes the target, which then runs. Not idempotent: a second continue
    # runs further from wherever the first one stopped.
    "debug_continue": {"title": "Continue the target", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    # Interrupts the target and waits for the stop to be confirmed. The stop is
    # an effect, so not read-only; nothing is lost by it, so not destructive.
    "debug_halt": {"title": "Halt the target", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    "debug_get_stop_reason": {"title": "Last stop reason", "readOnlyHint": True, "openWorldHint": False},
    # Answered out of the ELF's debug information: on OpenOCD by two GDB
    # expression evaluations, `(unsigned long)&symbol` and `sizeof(symbol)`,
    # through the live session; on pyOCD and STM32CubeProgrammer from the ELF
    # last flashed, without a session. No target memory is read and nothing
    # is written, so this is a read.
    "debug_symbol_info": {"title": "Resolve a debug symbol", "readOnlyHint": True, "openWorldHint": False},
    # Reads target memory and returns it. A read changes nothing on the board,
    # and unlike the dump below it writes no file either, so nothing anywhere
    # is replaced, and this is the one memory-reading tool that is read-only in
    # the full sense. Repeating it is free in the same way `com_read` is:
    # the bytes may differ because the firmware moved on, which is the target's
    # doing and not the call's.
    "debug_symbol_value": {"title": "Read a symbol's value", "readOnlyHint": True, "openWorldHint": False},
    # Reads target memory, which changes nothing, and then writes the Intel HEX
    # file at `output_path`: an atomic replace of whatever was at that path
    # inside the workspace. That replacement is the destructive part, and it is
    # in the workspace rather than on the board. Not idempotent: the bytes come
    # from live memory, so a second call writes a different snapshot.
    "debug_dump_symbol_ihex": {"title": "Dump a symbol as Intel HEX", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    "get_last_report": {"title": "Last structured report", "readOnlyHint": True, "openWorldHint": False},
    "classify_last_error": {"title": "Classify the last failure", "readOnlyHint": True, "openWorldHint": False},
    # `serial.tools.list_ports.comports()` plus the configuration and this
    # server's own session state. No port is opened.
    "com_ports_list": {"title": "List COM ports", "readOnlyHint": True, "openWorldHint": False},
    # Destructive on two counts, both of them in the code. The open sets the
    # modem lines, and `assert_dtr`/`assert_rts` default to true: on a board
    # that wires DTR to reset, opening the port to listen restarts the target,
    # which comports.py says in as many words, and on Linux the open was
    # measured to pulse DTR once even with `assert_dtr` false. And
    # `clear_buffer` defaults to true, so a call against an already-open
    # session purges the driver's input buffer and the session's own: received
    # bytes that no read returned are gone. That purge is also why it is not
    # idempotent.
    "com_session_start": {"title": "Open a COM session", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    # Containment. Closing with no session open answers `ok` with
    # `was_active: false`.
    "com_session_stop": {"title": "Close a COM session", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    # The bytes themselves are additive (a stream is appended to), but what the
    # target does with them is the firmware's business and not knowable from
    # here, and stimulus cannot be taken back off the wire. This is the tool
    # `allow_write` exists to gate, and the hint should not read safer than the
    # permission does.
    "com_write": {"title": "Write to a COM port", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    # Read-only, with one thing worth stating plainly: it *consumes*. The bytes
    # it returns are deleted from the session buffer, so two calls do not return
    # the same data. What it does not do is touch the port, the target, or the
    # configuration: it never reaches the serial handle at all, only the buffer
    # a background reader fills. `readOnlyHint` asks about the environment, and
    # the environment is unchanged.
    "com_read": {"title": "Read from a COM port", "readOnlyHint": True, "openWorldHint": False},
    # The configuration plus each adapter's own `status()`. No adapter is opened
    # and no frame is exchanged.
    "can_buses_list": {"title": "List CAN buses", "readOnlyHint": True, "openWorldHint": False},
    # Opening a CAN channel puts a node on a shared bus: on PCAN the channel is
    # initialized and ACKs, and at a wrong bitrate emits error frames: can.py
    # says exactly that, and it is why the failure path quarantines. Nothing
    # this server does afterwards takes those ACKs back off the bus. The default
    # `clear_rx_queue` additionally drains queued frames on a repeat call, which
    # is the second reason it is not idempotent.
    "can_session_start": {"title": "Open a CAN session", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    # Containment. Stopping with no session open answers `ok` with
    # `was_active: false`.
    "can_session_stop": {"title": "Close a CAN session", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    # Same reasoning as com_write: one frame on a shared bus, gated by a
    # permission, and not recallable.
    "can_send": {"title": "Send a CAN frame", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    # `recv()` transmits nothing (can.py relies on exactly that to prove a
    # failed read sent no frame), so the bus is untouched. Like com_read it
    # consumes: the frames it returns are off the queue.
    "can_read": {"title": "Read CAN frames", "readOnlyHint": True, "openWorldHint": False},
    # Reads the supply and writes nothing to it, so it holds no grant.
    "power_supply_status": {"title": "Read a power supply", "readOnlyHint": True, "openWorldHint": False},
    # Setting the same value twice leaves the supply where the first call left
    # it, so a repeat is absorbed; a set point still reaches the board.
    "power_supply_set": {"title": "Set a power supply channel", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
    # Switching to the state already held changes nothing, so a repeat is absorbed.
    "power_supply_output": {"title": "Switch a power supply output", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
    # Every call takes the board's power away and gives it back again.
    "power_supply_cycle": {"title": "Power-cycle a board", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    # Takes the machine-wide locks for every declared device and holds them
    # until bench_run_stop. It destroys nothing. It is not idempotent either: a
    # second call while a run is open is refused with `run_already_active`
    # rather than being absorbed, so a host must not treat repeating it as free.
    "bench_run_start": {"title": "Declare a bench run", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    # Releases the run's devices, and closing a run that is not open is how an
    # agent recovers from losing track of its own state: it answers `ok` with
    # `run_was_active: false`. Open run or not, an incident still standing once
    # the devices are released is recovered by this call, which can reset the
    # board into halt and writes reports and ledger entries. destructiveHint
    # stays false under the rule reset_target follows.
    "bench_run_stop": {"title": "End the bench run", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    # In-memory only; it does not even read the holder files.
    "bench_run_status": {"title": "Bench run status", "readOnlyHint": True, "openWorldHint": False},
    # Annotated for what the plan it runs may do, the same rule
    # `debug_start_session` is annotated by: a hint cannot be conditional on the
    # file a caller names, and a plan is free to contain a `flash` step, which is
    # the irreversible write flash_firmware carries `destructiveHint: true` for.
    # A plan that only reads is not the one the hint has to be safe for. Not
    # idempotent for the same reason: a second run flashes, resets and stimulates
    # again, and a plan bounded by wall time does not even run the same length.
    "test_reactor_run": {"title": "Run a test plan", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    # Reads the run records under `state_root` and asks the operating system
    # whether the lock behind a handle is still held. It writes nothing and
    # reaches no device.
    "test_reactor_status": {"title": "Test run status", "readOnlyHint": True, "openWorldHint": False},
    # Not read-only: it leaves a stop request under the handle, and what that
    # changes is when the run ends. Not destructive to anything: the run it ends
    # closes its devices in the same order and writes the same report a passing
    # run does, so nothing is left half done and nothing on the target is erased
    # that the plan had not already written. Idempotent: a second request on a
    # still-running run asks for the end that is already coming, and one on a run
    # that has ended answers `ok` with `stop_requested: false` and writes nothing.
    "test_reactor_stop": {"title": "Stop a test run", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    # Not read-only: it rewrites this project's lease records and appends to the
    # recovery ledger, and what that changes is which calls the bench will accept
    # next. Not destructive, and that is a claim about what it reaches rather
    # than a comfortable default: it never drives the target, never opens a
    # port or a bus, and only ever clears an incident whose evidence chain is
    # what broke; the ones that might have left a board somewhere settle
    # themselves at the next contact and are not its to clear. Idempotent: a
    # second call finds nothing standing and answers `ok` with
    # `nothing_to_recover: true`.
    "hardware_recover": {"title": "Clear a bench quarantine", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    # Reads this project's lease and incident records and the device holds on
    # this machine, and changes neither: the end-of-call seam that recovers and
    # stands an incident down passes this call by, so the answer describes the
    # bench as the call found it and leaves it that way.
    "hardware_lease_status": {"title": "Bench lease status", "readOnlyHint": True, "openWorldHint": False},
    # Rewrites the authoritative configuration with no backup on disk, and
    # carries over the permissions of the document *this server loaded at
    # startup*, so a narrowing made with project_config_set in this session is
    # put back wider, and nothing here can undo that. It also re-reads the board
    # on every call and a newly discovered entry arrives fully granted, so two
    # calls are equal only if the bench did not move between them, which is not
    # a property this tool can promise.
    "project_config_create": {"title": "Generate the project configuration", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    # Reads the file and the loaded configuration and classifies keys. The only
    # writes anywhere in configwrite.py are on the `set` path.
    "project_config_describe": {"title": "Describe the configuration", "readOnlyHint": True, "openWorldHint": False},
    # Replaces named values in the authoritative file; the previous value is
    # kept in memory for a rollback and nowhere else. Not idempotent, and for a
    # concrete reason rather than a cautious one: every accepted call stamps
    # provenance and increments `modification_count`, so setting a key to the
    # value it already holds still rewrites the file.
    "project_config_set": {"title": "Change configuration keys", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    # Not read-only: it reads the attached probe on every call, and with
    # `apply: true` it writes the configuration. Not destructive: it fills only
    # keys that are unset or still hold the skeleton's placeholder, and reports
    # a key somebody set rather than replacing it. Idempotent: after the first
    # apply every key matches, so the second call proposes nothing, never
    # reaches the write, and answers "Nothing was written."
    "project_config_adopt_hardware": {"title": "Adopt attached hardware", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    # The tool the annotations were written for, and the claim holds: it writes
    # nothing. No configuration write, no report, no audit record:
    # configreload.py contains no write call of any kind and the tool is not in
    # `audited_hardware_tools()`. It contacts no hardware. What it changes is
    # this process's own view: it re-reads the authoritative file and swaps in
    # the device description, leaving every permission byte-for-byte as parsed
    # at startup. A second call against the same file reports that nothing
    # moved.
    "project_config_reload_description": {"title": "Reload the bench description", "readOnlyHint": True, "openWorldHint": False},
    # Not read-only: it replaces the installed package on disk. Not destructive
    # either, and the distinction is the point: nothing is erased that this
    # server holds, the configuration and the bench are untouched, and the
    # previous release is a `uv tool install "agentic-hil==X.Y.Z"` away because
    # the index still has it. Idempotent: it can only lift to the newest release,
    # so a second call finds the installation already there and answers
    # `already_current` without replacing anything. `openWorldHint: true` because
    # the package comes off a network index. See the note above.
    "server_upgrade": {"title": "Upgrade this Agentic HIL installation", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
}

# Attached here rather than written into each literal above so that the
# reasoning can sit next to the decision instead of at the end of a long line.
# A name missing from the table ships without annotations rather than raising at
# import: an unannotated tool is a degraded tool, not a broken server, and the
# by-name test in tests/test_tool_annotations.py is what refuses to let one
# through.
for _tool in MCP_TOOLS:
    _tool_annotations = TOOL_ANNOTATIONS.get(str(_tool["name"]))
    if _tool_annotations is not None:
        _tool["annotations"] = _tool_annotations

MCP_TOOL_NAMES = [str(tool["name"]) for tool in MCP_TOOLS]
TOOL_SCHEMAS = {str(tool["name"]): tool["inputSchema"] for tool in MCP_TOOLS}
TOOL_VALIDATORS = {name: Draft202012Validator(schema) for name, schema in TOOL_SCHEMAS.items()}

# Validate complete schemas; publish shallow copies without root combinators.
_ROOT_SCHEMA_COMBINATORS = frozenset({"oneOf", "allOf", "anyOf"})
for _tool in MCP_TOOLS:
    _schema = _tool["inputSchema"]
    _tool["inputSchema"] = {key: value for key, value in _schema.items() if key not in _ROOT_SCHEMA_COMBINATORS}


# ---------------------------------------------------------------------------
# The text a host is sent for each tool, and which tools it is sent (#1056).
#
# The literal descriptions above are each tool's full text as it stood before
# #1056. `TOOL_DETAILS` keeps every one of them verbatim, and
# `agentic-hil://reference/tools/<name>` serves it. A tool lists one sentence
# from `TOOL_SUMMARIES` (what it does and its main refusal) and then the sentence
# that names that reference. A board tool's sentence holds `{board}`, which is
# filled with `board_phrase` when the list is built.
BOARD_SLOT = "{board}"
GENERIC_BOARD = "the configured board"

# Tools that act on the board, named by the board and its MCU.
BOARD_TOOLS = frozenset(
    {
        "probe_target",
        "flash_firmware",
        "reset_target",
        "debug_start_session",
        "debug_stop_session",
        "debug_halt",
        "debug_continue",
        "debug_set_breakpoint",
        "debug_clear_breakpoints",
        "debug_symbol_value",
        "debug_dump_symbol_ihex",
    }
)
# Tools refused, or answering only that nothing is there, while the configuration has no such device.
CAN_TOOLS = frozenset({"can_buses_list", "can_session_start", "can_session_stop", "can_send", "can_read"})
POWER_SUPPLY_TOOLS = frozenset({"power_supply_status", "power_supply_set", "power_supply_output", "power_supply_cycle"})
DEBUG_TOOLS = frozenset(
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
        "debug_symbol_info",
        "debug_symbol_value",
        "debug_dump_symbol_ihex",
    }
)
# The session tools a bound debugger with `allow_raw_debugger_commands` cannot open.
RAW_DEBUGGER_HIDDEN_TOOLS = frozenset(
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

TOOL_SUMMARIES: dict[str, str] = {
    "debugger_info": "Checks the debugger backend is installed by running only --version, at most 10 s, in place of openocd; it contacts no probe or board and returns backend, executable, version and config_status; failures are debugger_not_found and timeout, and not_supported unless one debugger is configured",
    "debugger_probes_list": "Lists the probe ids to set on a debugger entry without contacting a board, in place of st-info; OpenOCD's list reads USB serial inventory and answers complete false when some adapters are unreadable; a discovery failure answers probe_discovery_failed",
    "probe_target": "Connects the in-circuit debugger to the board and confirms {board} answers (target_detected true), with no reset and no flash, replacing openocd; a debug session open refuses it with resource_busy; failures are adapter_not_found, target_not_detected and timeout",
    "artifact_upload": "Stores a firmware image in artifacts.upload_directory and returns its artifact_id for flash_firmware or debug_start_session, with no board needed; the artifact_id is the sha256 of the bytes and extension, the extension lowercased, so the same bytes and extension give the same id; it needs allow_upload, else permission_denied.",
    "flash_firmware": "Flashes {board} via debugger/programmer, not st-flash; every call writes it again; needs allow_flash, else permission_denied, one of image_path/artifact_id; resource_busy: debug_stop_session first; timeout_s (default 60 seconds) caps each debugger command, answers timeout",
    "reset_target": "Resets the target, {board}, through the in-circuit debugger or programmer, keeps flash, replacing st-util; needs allow_reset, else permission_denied; resource_busy: debug_stop_session first; to check without a reset use probe_target; failures: reset_failed or timeout",
    "debug_start_session": "Opens a GDB session on an ELF on {board} for debug_continue and debug_halt, via OpenOCD, pyOCD or ST-LINK_gdbserver, else not_supported; a second start answers session_already_active; refused with permission_denied while allow_raw_debugger_commands is granted",
    "debug_stop_session": "Ends the debug_start_session session on {board} (OpenOCD, pyOCD or ST-LINK_gdbserver, else not_supported) and frees flash_firmware and reset_target on a proven halt; unproven: ok false, cleanup_required, hardware_state unknown, quarantined. No session: ok, active false",
    "debug_get_session_status": "Reports whether a debug_start_session session is open and its status (halted, running, error or cleanup_required) without halting or resuming the core; it records new stops, and an abnormal stop answers ok true with target_ok false and target_error_type; with no session it answers ok, active false, status stopped",
    "debug_set_breakpoint": "Adds a breakpoint to the debug_start_session session on {board}, not resuming the core; a location without a grant: permission_denied; an unconfirmed insert answers cleanup_required, cleared by debug_clear_breakpoints; with no session it answers session_not_active",
    "debug_list_breakpoints": "Lists the breakpoints in the debug_start_session session's own record without asking GDB or moving the core, each with its id, backend_id and location; cleanup_required, quarantined and hardware_state appear when cleanup is unconfirmed; with no session it answers ok and active false",
    "debug_clear_breakpoints": "Removes every breakpoint GDB holds in the debug_start_session session on {board}, neither resuming nor halting the core; an unconfirmed removal answers ok false, breakpoint_reconciliation_failed, and a retry is safe; with no session it answers session_not_active",
    "debug_continue": "Resumes the core of {board} in the debug_start_session session until a stop, returning stop_reason; breakpoint_hit is ok; unexpected_breakpoint and target_exception are not; needs allow_debug_execution, else permission_denied; with no session it answers session_not_active",
    "debug_halt": "Halts the core of {board} in the debug_start_session session, which stays open, returning stop_reason halted; if the interrupt's stop times out, halt_confirmed is false and the core stays quarantined until a confirmed halt; with no session it answers session_not_active",
    "debug_get_stop_reason": "Reads why the core last stopped (stop_reason and its frame) without halting or resuming it, recording a new stop; an abnormal stop answers ok true with target_ok false and target_error_type; before any stop it answers stop_reason_not_available, and with no session session_not_active",
    "debug_symbol_info": "Finds a symbol's hex address, size_bytes and resolved_from in the ELF without reading target memory; for bytes use debug_symbol_value; OpenOCD needs debug_start_session, while pyOCD and STM32CubeProgrammer use an open session or else the ELF flash_firmware last wrote; a missing symbol answers symbol_not_found",
    "debug_symbol_value": "Reads a symbol from the memory of {board}, as gdb print does, returning hex and its unsigned and signed values; a symbol outside debug.allowed_symbols is refused",
    "debug_dump_symbol_ihex": "Reads a symbol from the memory of {board} and writes it as Intel HEX to output_path; the value inline is debug_symbol_value; over debug.max_dump_size_bytes it answers permission_denied",
    "get_last_report": "Returns the newest report under report, needs no board; reading changes nothing; none yet: report_not_found. After a failure it can be the recovery's reset_target or probe_target (report.tool); ok stays true after a failure, so judge report.ok, report.audit_ok, report.cleanup_required; classify_last_error gives the last failure",
    "classify_last_error": "Explains the last hardware failure with its error_type, likely_causes, evidence paths and source_tool, the failed tool; the failure survives later successes, unlike get_last_report; flash refusals by allow_flash or allow_mass_erase record nothing; no failure yet: report_not_found",
    "com_ports_list": "Lists the com_ports entries by port_id, which com_session_start takes, with whether each session is open; host ports come back in available_com_ports, and a missing pyserial answers serial_backend_not_available; it opens no port, so use this instead of picocom or /dev/tty*",
    "com_session_start": "Opens the serial port a com_ports entry names and holds it until com_session_stop, buffering what the board sends for com_read; DTR and RTS are driven as configured on open, which can reset a board; a port another holder has answers device_busy or resource_busy; permission_denied refuses reading and writing both",
    "com_session_stop": "Stops the com_session_start reader on port_id, closes the port and releases its lock; without a session it answers was_active false; the session log at log_path keeps unread bytes; a reader still running after its total wait keeps the session registered for retry, answering com_port_close_failed",
    "com_write": "Sends bytes over the session com_session_start opened on port_id, adding no line ending, and needs the port's allow_write, else permission_denied; at most max_write_bytes, 4096 by default, and bytes_written counts what was sent; with no session open it answers session_not_active",
    "com_read": "Reads what the board sent on a com_session_start session, as text and hex, in place of screen, minicom or picocom; each byte is returned once, and with until one call waits for the pattern, answering until_matched false when time runs out; with no session it answers session_not_active",
    "can_buses_list": "Lists every can_buses entry by bus_id, the name can_session_start, can_send and can_read take, with session_active, listen_only and fd for each, and opens no adapter; a bus with shares adds active_participants; use this instead of ip link or candump",
    "can_session_start": "Opens a session on a configured CAN bus for can_send and can_read until can_session_stop or server exit, returning session; a repeat answers already_active true; a missing bus answers can_bus_not_configured, a held bus device_busy or resource_busy, and a silent bridge can_adapter_timeout after its timeout_s",
    "can_session_stop": "Closes the can_session_start session on bus_id and releases its lease, its adapter closing unless other participants share the bus; a declared run still holds the bus; with no session open it answers was_active false, and a failed close answers can_adapter_close_failed and keeps the session",
    "can_send": "Sends one CAN frame (CAN FD on an fd bus) on the can_session_start session, in place of cansend; it needs the bus allow_write, else permission_denied, and a listen_only bus refuses with can_listen_only_mode; ok means the adapter accepted it, not that a node acknowledged it; with no session open it answers session_not_active",
    "can_read": "Reads the CAN frames the can_session_start session received into frames, counted by frames_read, in place of candump; to wait for a reply pass until_id; returned frames are consumed, and an empty read is still ok; with no session open it answers session_not_active; an adapter fault answers can_read_failed",
    "power_supply_status": "Reads a configured bench power supply's set points, measured voltage and current, output state, protection and effective limits, writing nothing and needing no grant; missing_limits and writes_refused_reason say why writes would be refused; a unit other than the configured one fails power_supply_identity_mismatch",
    "power_supply_set": "Sets the voltage or the current on one supply channel, needing allow_set; refused before contact when no limit is configured for the channel, or a value is above it (power_supply_limit_exceeded); arms the protection at the limits, then reads every value back (power_supply_readback_mismatch); it never switches the output",
    "power_supply_output": "Switches one supply channel's output on or off and reads the state back, needing allow_output; before switching on, the stored set points are held to the effective limits and the protection armed at them; a type that cannot read its output state answers not_supported before contact",
    "power_supply_cycle": "Power-cycles the board on one supply channel, with the output off for off_s seconds, 0.5 to 30, and then on, each state read back, needing allow_output; the stored set points are held to the effective limits and armed first; a type that cannot read its output state answers not_supported",
    "bench_run_start": "Declares a run holding the devices needed until bench_run_stop or server exit, all or nothing; without one the board is free between calls; a device not declared fails undeclared_device, a second start run_already_active; a single call, or flash_firmware with capture, needs no run",
    "bench_run_stop": "Ends the bench_run_start run and releases its devices (released_devices), answering run_was_active false when none is open; a COM, CAN or debug session still open keeps its own device, listed in still_held_devices; with an incident open it runs the recovery that recovery.auto_recover allows, reported in recovery",
    "bench_run_status": "Reports whether this server has a run open (run_active), what it declared (declared_devices, run_label) and which devices it holds (held_devices); read it when unsure whether you still hold the bench; in memory only, so what another process holds shows in hardware_lease_status",
    "test_reactor_run": "Runs a test plan file on the board, answering when the plan ends, or with detach at once so that test_reactor_status and test_reactor_stop can follow it; a failing step gets the recovery that recovery.auto_recover allows; the plan's format is at agentic-hil://reference/test-plan",
    "test_reactor_status": "Follows a detached test_reactor_run by its handle; state goes starting, running, then finished or stopped, or worker_gone if its process died; once ended, run_ok is the verdict and canonical_report_path its own report; a bench_run_start run is followed with bench_run_status instead; an invalid state answers run_state_invalid",
    "test_reactor_stop": "Asks a test plan run to stop by a request it reads between steps; it finishes its current step (a delay or device wait ends early), closes its devices and writes its report, and answers stop_requested true at once, also on a repeat; an ended run answers stop_requested false; a dead worker answers run_worker_gone",
    "hardware_recover": "Clears the standing quarantine that blocks hardware calls, in place of deleting state files, touching no hardware and needing allow_recover; a no-contact reason clears with no argument, and any other answers recovery_requires_physical_check: ask the operator, pass their answer verbatim as operator_statement, never invent one.",
    "hardware_lease_status": "Reads who holds this bench from any process (bench_held, held_devices) and any open incident (blocked, cleanup_reasons, next_step), and drives no device; only incident_stands true needs hardware_recover, else the next hardware call settles the incident; standing_incidents are other projects' incidents, not yours to clear",
    "project_config_create": "Generates this workspace's configuration from attached hardware, never by hand, and writes every permission true except allow_raw_debugger_commands and allow_mass_erase, which it writes false; never ask for them to be turned on, as regeneration is the operator's call.",
    "project_config_describe": "Lists the keys project_config_set may change, writable_keys with their value_schema, and the locked_keys with the permission that opens each, and needs no permission; read it before project_config_set rather than guessing; bad YAML answers config_invalid",
    "project_config_set": "Writes values you choose to named keys of the configuration file, after project_config_describe lists them, rather than editing the configuration file itself; device keys need allow_config_description_write and permission keys allow_config_permissions_write, else permission_denied, and permissions only narrow.",
    "project_config_adopt_hardware": "Fills the configuration keys that still hold placeholders from the attached probe, so nobody retypes its serial, and may rename a COM device to its stable name; it writes only when apply is true, never flashing or erasing; a debugger_id naming another probe answers hardware_mismatch",
    "project_config_reload_description": "Re-reads target, debuggers, com_ports and can_buses into the running server, never permissions or debug, after project_config_set or a hand edit, rather than a restart; new devices get every permission false, changed grants need a restart (restart_required_for), and description_changes lists what moved",
    "server_upgrade": "Upgrades this installation to the newest release with the uv, pipx or pip that installed it, when the operator asks; it takes no arguments and needs allow_upgrade; running_version stays old until this server restarts; on Windows the operator runs agentic-hil upgrade instead",
}


def listed_description(name: str, board: str) -> str:
    """The text the list sends for one tool, with the board's name in it where the tool acts on the board.

    The reference pointer joins the summary's last sentence rather than standing as a sentence of its own, so the
    text is one sentence, or two where a summary needs two: the list's own rule of at most two sentences holds."""
    summary = TOOL_SUMMARIES[name].replace(BOARD_SLOT, board).rstrip(".")
    return f"{summary}; details: {TOOL_REFERENCE_URI_PREFIX}{name}."


TOOL_DETAILS: dict[str, str] = {}
for _tool in MCP_TOOLS:
    _name = str(_tool["name"])
    TOOL_DETAILS[_name] = str(_tool["description"])
    _tool["description"] = listed_description(_name, GENERIC_BOARD)

# What a configured board is called in a description. A name or controller is used only when it is a short
# plain word: a value a person typed into the configuration never reaches a host in another shape.
BOARD_VALUE_PATTERN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,30}[A-Za-z0-9])?")
PLACEHOLDER_BOARD_VALUES = frozenset({"example-target", "unknown-target", "unknown-controller", "detected-target"})


def usable_board_value(value: object) -> str | None:
    if not isinstance(value, str) or BOARD_VALUE_PATTERN.fullmatch(value) is None:
        return None
    if value.lower() in PLACEHOLDER_BOARD_VALUES or "unknown" in value.lower():
        return None
    return value


def board_phrase(config: AgenticHILConfig | None) -> str:
    """How a tool that acts on the board names it: the MCU on the board, from what the bound debugger's target says.

    Generic until a debugger is bound, and for any part the configuration has only as a placeholder."""
    if config is None or config.debugger is None:
        return GENERIC_BOARD
    controller = usable_board_value(config.target.controller)
    name = usable_board_value(config.target.name)
    if controller and name:
        return f"the {controller} on the {name}"
    if controller:
        return f"the {controller}"
    if name:
        return f"the {name}"
    return GENERIC_BOARD


def hidden_tools(config: AgenticHILConfig | None) -> frozenset[str]:
    """The tools a configuration cannot use, which its list leaves out (#1056).

    A tool is hidden only where a call to it is already refused by that configuration, or answers only that the device or session is absent. Calling a hidden tool by name answers exactly as before."""
    if config is None:
        return frozenset()
    hidden: set[str] = set()
    if not config.can_buses:
        hidden |= CAN_TOOLS
    if not config.power_supplies:
        hidden |= POWER_SUPPLY_TOOLS
    if config.debugger is None:
        hidden |= DEBUG_TOOLS
    else:
        permissions = config.debugger.permissions
        if permissions.allow_raw_debugger_commands:
            hidden |= RAW_DEBUGGER_HIDDEN_TOOLS
        if permissions.allow_raw_debugger_commands or not permissions.allow_debug_execution:
            hidden.add("debug_continue")
    return frozenset(hidden)


def listed_tools(config: AgenticHILConfig | None) -> list[JsonObject]:
    """The tools a host is sent for this configuration, as new copies: `MCP_TOOLS` is never changed here.

    None is the unconfigured server, which lists every tool with the generic board wording."""
    hidden = hidden_tools(config)
    phrase = board_phrase(config)
    listed: list[JsonObject] = []
    for tool in MCP_TOOLS:
        name = str(tool["name"])
        if name in hidden:
            continue
        entry = dict(tool)
        if name in BOARD_TOOLS:
            entry["description"] = listed_description(name, phrase)
        listed.append(entry)
    return listed


def validate_tool_arguments(
    name: str, arguments: JsonObject, validators: Mapping[str, Draft202012Validator] = TOOL_VALIDATORS,
) -> JsonObject | None:
    validator = validators.get(name)
    if validator is None:
        return None
    nonfinite_field = find_nonfinite(arguments)
    if nonfinite_field is not None:
        return invalid_argument(name, nonfinite_field, "finite", "Tool arguments must contain only finite numbers.")
    errors = sorted(validator.iter_errors(arguments), key=lambda item: (list(item.absolute_path), str(item.validator)))
    if not errors:
        return None
    error = errors[0]
    parts = [str(part) for part in error.absolute_path]
    if error.validator == "required":
        missing = next((field for field in error.validator_value if field not in error.instance), None)
        if missing is not None:
            parts.append(str(missing))
    elif error.validator == "additionalProperties":
        match = re.search(r"'([^']+)' was unexpected", error.message)
        if match:
            parts.append(match.group(1))
    result = invalid_argument(name, format_field_path(parts), str(error.validator), "Tool arguments failed schema validation.")
    if error.validator == "enum":
        result["allowed_values"] = error.validator_value
    return result


def invalid_argument(tool: str, field: str, validator: str, summary: str) -> JsonObject:
    # Every schema refusal on the MCP surface is built here, so this is where the
    # catalogue's fix is attached: the same one `agentic-hil://reference/errors`
    # serves and the same one `ConfigError.to_dict` merges in, rather than a
    # second wording that would drift from it. The scope is the tool rather than
    # the field: a per-field entry would be a copy of the input schemas that
    # nothing keeps in step with them, and the bare entry says how to read
    # `field` and `validator`, which is what the caller is missing.
    return {"ok": False, "tool": tool, "error_type": "invalid_argument", "field": field, "validator": validator, "summary": summary, **remediation_fields("invalid_argument", tool)}


def find_nonfinite(value: Any, parts: list[str] | None = None) -> str | None:
    current = parts or []
    if isinstance(value, float) and not math.isfinite(value):
        return format_field_path(current)
    if isinstance(value, dict):
        for key, child in value.items():
            found = find_nonfinite(child, [*current, str(key)])
            if found is not None:
                return found
    elif isinstance(value, list):
        for index, child in enumerate(value):
            found = find_nonfinite(child, [*current, str(index)])
            if found is not None:
                return found
    return None
