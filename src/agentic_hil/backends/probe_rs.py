"""Non-interactive probe-rs 0.32 operations on a serial-pinned probe."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from agentic_hil.backends.common import CONTACT_UNPROVEN, NOT_CONTACTED, invocation, spawn_command
from agentic_hil.childenv import TOOLCHAIN_ENV, child_environment
from agentic_hil.config import (
    AgenticHILConfig,
    display_path,
    executable_is_disabled,
    host_debugger_executable,
    valid_probe_rs_value,
)
from agentic_hil.knowledge import (
    exclusive_permission_fields,
    exclusive_permission_summary,
    permission_denied_fields,
    permission_denied_summary,
    permission_key,
    remediation_fields,
)
from agentic_hil.redact import redact_stream_text, redact_values
from agentic_hil.report import classify_failure_report, logs_directory, mark_audit_failure, write_audit_log
from agentic_hil.types import DebuggerConfig, JsonObject

_BACKEND = "probe-rs"
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_VERSION = re.compile(r"probe-rs (0\.32\.\d+)(?: \([^\r\n]*\))?")
_FINISHED = re.compile(r"Finished in \d+(?:\.\d+)?s")
_RAM_RANGE = re.compile(
    r"(?im)^[ \t]*RAM:[ \t]*(0x[0-9a-f]+)[ \t]*\.\.[ \t]*(0x[0-9a-f]+)"
    r"(?:[ \t]+\(\d+(?:\.\d+)?[ \t]+(?:[kmgt]i?)?B\))?[ \t]*\r?$"
)
_RAM_WORD = re.compile(r"(?im)^[ \t]*(?:0x)?[0-9a-f]{8}[ \t]*\r?$")
_HEADER = "The following debug probes were found:"
_EMPTY = "No debug probes were found."
_ROW = re.compile(
    r"\[\d+\]: (?P<name>.+?) -- (?P<vid>[\da-fA-F]{4}):(?P<pid>[\da-fA-F]{4})"
    r"(?:-(?P<interface>\d+))?:(?P<serial>[^()\r\n]*?) \((?P<driver>[^)]+)\)"
    r"(?P<inaccessible> \(inaccessible\))?"
)
_SELECTOR = re.compile(r"\b[\da-fA-F]{4}:[\da-fA-F]{4}(?:-\d+)?:[^\s'\"]+")
_HOST_PATH = re.compile(r"""(?<![\w:/])(?:[a-zA-Z]:[\\/]|\\\\|/(?!/))[^\r\n\t '"<>]+""")
_VERIFY_FAILURES = ("flash content verification failed", "verification failed: contents do not match")
_ADAPTER_FAILURES = (
    "no connected probes were found", "probe not found", "failed to open probe", "failed to open the debug probe",
)
_ATTACH_FAILURES = (
    "error while probing target", "could not attach to target", "connecting to the chip was unsuccessful",
    "the protocol speed could not be set",
)


@dataclass(frozen=True)
class _Run:
    result: JsonObject
    status: int | None = None
    stdout: str = ""
    stderr: str = ""

    @property
    def output(self) -> str:
        return (self.stdout + "\n" + self.stderr).casefold()

    @property
    def failed(self) -> bool:
        return self.status != 0 or re.search(r"(?m)^\s*(?:error\b|fatal\b)", self.output) is not None


def _failure(tool: str, error_type: str, summary: str, *, contact: JsonObject = NOT_CONTACTED, **details: object) -> JsonObject:
    return {
        "ok": False, "tool": tool, "backend": _BACKEND, "error_type": error_type, "summary": summary,
        **contact, **details, **remediation_fields(error_type, _BACKEND),
    }


def unsupported_debug(tool: str) -> JsonObject:
    return _failure(tool, "not_supported", "The probe-rs backend has no typed debugging or symbol reads.")


def _ram_word_address(chip_info: str) -> int | None:
    for region in _RAM_RANGE.finditer(chip_info):
        start, end = (int(bound, 16) for bound in region.groups())
        if start % 4 == 0 and start + 4 <= end <= 1 << 64:
            return start
    return None


def _rows(stdout: str) -> list[JsonObject] | None:
    lines = stdout.strip().splitlines()
    if lines == [_EMPTY]:
        return []
    if len(lines) < 2 or lines[0] != _HEADER:
        return None
    rows = []
    for line in lines[1:]:
        match = _ROW.fullmatch(line.strip())
        if match is None:
            return None
        rows.append({
            "name": match["name"], "vid": match["vid"], "pid": match["pid"], "probe_id": match["serial"] or None,
            "interface": int(match["interface"]) if match["interface"] is not None else None,
            "driver": match["driver"], "accessible": not match["inaccessible"],
        })
    return rows


def _redact_output(value: str, secrets: set[str]) -> str:
    value = redact_values(value, secrets)
    return redact_stream_text(_HOST_PATH.sub("[redacted]", _SELECTOR.sub("[redacted]", value)))


class ProbeRsBackend:
    backend_name = _BACKEND

    def __init__(self, config: AgenticHILConfig):
        self.config = config

    @property
    def debugger(self) -> DebuggerConfig:
        assert self.config.debugger is not None
        return self.config.debugger

    def reconfigure(self, config: AgenticHILConfig) -> None:
        self.config = config

    def close(self) -> None:
        pass

    def opens_debug_sessions(self) -> bool:
        return False

    def sessionless_debug_tools(self) -> frozenset[str]:
        return frozenset()

    def classify_last_error(self) -> JsonObject:
        return classify_failure_report(self.config, lambda error: [])

    def _run(
        self, tool: str, executable: str, args: list[str], *, selection: str | None = None, serials: tuple[str, ...] = (),
    ) -> _Run:
        try:
            path = Path(executable).resolve()
            adjacent_config = any(item.name.casefold().startswith(".probe-rs.") for item in path.parent.iterdir())
            if adjacent_config:
                return _Run(_failure(
                    tool, "debugger_not_found", "Install probe-rs in a directory without .probe-rs.* files.",
                    backend_error_type="probe_rs_config_isolation_failed",
                ))
            private_dir = TemporaryDirectory(prefix="agentic-hil-probe-rs-")
        except OSError:
            return _Run(_failure(
                tool, "debugger_not_found", "Could not isolate the probe-rs configuration.",
                backend_error_type="probe_rs_config_isolation_failed",
            ))

        command = [*invocation(str(path)), args[0]]
        if selection is not None:
            command.extend(("--probe", selection, "--chip", str(self.debugger.target_type), "--non-interactive"))
        command.extend(args[1:])
        with private_dir as directory:
            # The allowlist carries no PROBE_RS_* settings. Set the home and
            # application directories used on Unix and Windows to the private cwd.
            homes = {
                "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "XDG_CONFIG_HOME",
            }
            env = {key: value for key, value in child_environment(TOOLCHAIN_ENV).items()
                   if key.upper() not in homes | {"HOMEDRIVE", "HOMEPATH", "OPENOCD_SCRIPTS"}}
            env.update(dict.fromkeys(homes, directory))
            completed = spawn_command(command, directory, self.debugger.timeout_s, env, close_stdin=True)

        stdout = _ANSI.sub("", completed.stdout)
        stderr = _ANSI.sub("", completed.stderr)
        secrets = {directory, str(path), self.config.work_dir, *serials, *(arg for arg in args if Path(arg).is_absolute())}
        if self.debugger.probe_id:
            secrets.add(self.debugger.probe_id)
        if selection:
            secrets.add(selection)
        if args == ["list"]:
            # Scrub selectors even if a listing is malformed and won't be returned.
            secrets.update(match["serial"] for line in stdout.splitlines() if (match := _ROW.fullmatch(line.strip())))
        scrubbed_stdout, scrubbed_stderr = (_redact_output(value, secrets) for value in (stdout, stderr))
        if args[0] == "read":
            # The RAM word proves a response without becoming part of the evidence.
            scrubbed_stdout = _RAM_WORD.sub("[RAM word redacted]", scrubbed_stdout)
        log_path = str(Path(logs_directory(self.config)) / f"probe-rs-{uuid4().hex}.log")
        log = {
            "command": [_redact_output(arg, secrets) for arg in command],
            "returncode": completed.returncode, "timed_out": completed.timed_out,
            "stdout": scrubbed_stdout, "stderr": scrubbed_stderr,
        }
        audit_error = write_audit_log(self.config, log_path, json.dumps(log, indent=2) + "\n")
        if completed.not_found or completed.not_executable:
            result = _failure(
                tool, "debugger_not_found", "The configured probe-rs executable could not be started.",
                backend_error_type="probe_rs_not_found",
            )
        elif completed.timed_out:
            result = _failure(tool, "timeout", "probe-rs exceeded the configured timeout.",
                              contact=CONTACT_UNPROVEN if selection is not None else NOT_CONTACTED)
        else:
            result = {"ok": True, "tool": tool, "backend": _BACKEND}
        result.update(log_path=display_path(self.config, log_path), backend_output=(scrubbed_stdout + "\n" + scrubbed_stderr).strip())
        if audit_error is not None:
            result = mark_audit_failure(result, audit_error)
            result.update(CONTACT_UNPROVEN if selection is not None else NOT_CONTACTED)
            result.update(ok=False, retry_safe=False)
        return _Run(result, completed.returncode, stdout, stderr)

    def _version(self, tool: str) -> tuple[str | None, JsonObject]:
        executable = self.debugger.executable or host_debugger_executable(_BACKEND)
        if not executable or executable_is_disabled(executable) or not Path(executable).is_file():
            return None, _failure(
                tool, "debugger_not_found", "The native probe-rs executable was not found.",
                backend_error_type="probe_rs_not_found",
            )
        run = self._run(tool, executable, ["--version"])
        if not run.result["ok"]:
            return None, run.result
        version = _VERSION.fullmatch(run.stdout.strip())
        if run.failed or version is None:
            return None, {**run.result, **_failure(
                tool, "debugger_not_found", "probe-rs must report version 0.32.x.",
                backend_error_type="probe_rs_version_unsupported",
            )}
        return executable, {**run.result, "version": version[1], "summary": "probe-rs 0.32.x is available."}

    def info(self) -> JsonObject:
        return self._version("debugger_info")[1]

    def _check_chip(self, tool: str, executable: str) -> _Run:
        chip = self.debugger.target_type
        if not valid_probe_rs_value(chip):
            return _Run(_failure(tool, "target_type_invalid", "Configure a valid probe-rs target_type.", status="unsupported"))
        assert chip is not None
        run = self._run(tool, executable, ["chip", "info", chip])
        if not run.result["ok"]:
            return run
        if run.failed or "not found in the database" in run.output or not re.search(r"(?m)^\s*Cores\s*\(\d+\):", run.stdout):
            return replace(run, result={**run.result, **_failure(
                tool, "target_type_invalid", "The probe-rs registry did not confirm the configured target_type.",
                target_type=chip, status="unsupported",
            )})
        return replace(run, result={
            **run.result, "status": "supported", "source": "builtin", "target_type": chip,
            "summary": "The configured chip is in the probe-rs registry.",
        })

    def target_support(self) -> JsonObject:
        tool = "debugger_target_support"
        executable, result = self._version(tool)
        return result if executable is None else self._check_chip(tool, executable).result

    def _list(self, tool: str, executable: str) -> JsonObject:
        run = self._run(tool, executable, ["list"])
        if not run.result["ok"]:
            return run.result
        probes = _rows(run.stdout)
        if run.failed or probes is None:
            return {**run.result, **_failure(
                tool, "probe_discovery_failed", "probe-rs did not confirm its probe inventory.",
            )}
        return {**run.result, **NOT_CONTACTED, "probes": probes, "summary": "Probe inventory read without opening a target."}

    def list_probes(self) -> JsonObject:
        tool = "debugger_probes_list"
        if not self.config.probe_allowed():
            return self._permission_denied(tool, "Probe discovery is disabled.", "allow_probe")
        executable, result = self._version(tool)
        return result if executable is None else self._list(tool, executable)

    def _open(self, tool: str, args: list[str]) -> _Run:
        serial = self.debugger.probe_id
        if not valid_probe_rs_value(serial):
            return _Run(_failure(tool, "invalid_argument", "Configure a valid probe_id for probe-rs."))
        executable, version = self._version(tool)
        if executable is None:
            return _Run(version)
        chip = self._check_chip(tool, executable)
        if not chip.result["ok"]:
            return chip
        listing = self._list(tool, executable)
        if not listing["ok"]:
            return _Run(listing)
        rows = listing["probes"]
        matching = [row for row in rows if row["probe_id"] == serial]
        if len(matching) != 1 or not matching[0]["accessible"]:
            return _Run({**listing, "probes": [], **_failure(
                tool, "adapter_not_found", "The configured serial must match exactly one accessible probe.",
                probe_present=bool(matching),
            )})
        row = matching[0]
        selector = f"{row['vid']}:{row['pid']}:{serial}"
        serials = tuple(row["probe_id"] for row in rows if row["probe_id"])
        if args == ["read"]:
            address = _ram_word_address(chip.stdout)
            if address is None:
                return _Run({**chip.result, **_failure(
                    tool, "target_not_detected", "The probe-rs registry did not report a RAM range for an aligned word read.",
                    probe_present=True,
                )})
            args = ["read", "--format", "simple-hex", "b32", hex(address), "1"]
        run = self._run(tool, executable, args, selection=selector, serials=serials)
        # Presence comes from the inventory. Opening a listed probe can still fail.
        return replace(run, result={**run.result, "probe_present": True})

    def _diagnostic(self, tool: str, run: _Run) -> JsonObject | None:
        output = run.output
        if any(message in output for message in _VERIFY_FAILURES):
            return _failure(tool, "verify_failed", "probe-rs reported a verification mismatch.", contact=CONTACT_UNPROVEN)
        contact = NOT_CONTACTED if tool == "probe_target" and _RAM_WORD.search(run.stdout) is None else CONTACT_UNPROVEN
        if "probe is already in use" in output:
            return _failure(tool, "device_busy", "The selected probe is already in use.", contact=contact)
        if any(message in output for message in _ADAPTER_FAILURES):
            return _failure(tool, "adapter_not_found", "probe-rs could not open the selected probe.", contact=contact)
        if "not found in the database" in output:
            return _failure(tool, "target_type_invalid", "probe-rs did not recognize the configured chip.", contact=CONTACT_UNPROVEN)
        if any(message in output for message in _ATTACH_FAILURES):
            return _failure(tool, "target_not_detected", "probe-rs could not confirm a target response.", contact=CONTACT_UNPROVEN)
        return None

    def probe_target(self) -> JsonObject:
        tool = "probe_target"
        if not self.config.probe_allowed():
            return self._permission_denied(tool, "Probing is disabled.", "allow_probe")
        # Native `info` ignores --chip and relies on automatic detection.
        run = self._open(tool, ["read"])
        if not run.result["ok"]:
            return run.result
        diagnostic = self._diagnostic(tool, run)
        if diagnostic is not None:
            return {**run.result, **diagnostic}
        if run.failed or _RAM_WORD.fullmatch(run.stdout.strip()) is None:
            return {**run.result, **_failure(
                tool, "target_not_detected", "probe-rs did not confirm a target response.", contact=CONTACT_UNPROVEN,
            )}
        return {
            **run.result, "target_detected": True, "target_contacted": True,
            "success_confirmed": True, "target_state": "unknown",
            "summary": "The target responded. Attaching can leave the core halted. Core state was not confirmed.",
        }

    def flash_firmware(self, artifact: JsonObject, reset_after_flash: bool = False) -> JsonObject:
        tool = "flash_firmware"
        permissions = self.debugger.permissions
        if not permissions.allow_flash:
            return self._permission_denied(tool, "Flashing is disabled.", "allow_flash")
        for blocking in ("allow_raw_debugger_commands", "allow_mass_erase"):
            if getattr(permissions, blocking):
                name = self.config.debugger_id
                return _failure(tool, "permission_denied", exclusive_permission_summary("Flashing", blocking, name),
                                **exclusive_permission_fields(blocking, name))
        if reset_after_flash and not permissions.allow_reset:
            return self._permission_denied(tool, "Post-flash reset is disabled.", "allow_reset")
        path = Path(str(artifact["resolved_path"])).absolute()
        image_format = path.suffix.lower().removeprefix(".")
        if image_format not in {"elf", "hex", "bin"}:
            return _failure(tool, "invalid_argument", "probe-rs flashes ELF, Intel HEX or BIN.")
        args = ["download", "--verify", "--disable-progressbars", "--binary-format", image_format]
        if image_format == "bin":
            value = self.debugger.flash_address or ""
            try:
                address = int(value, 16 if value.lower().startswith("0x") else 10)
            except ValueError:
                address = -1
            if not 0 <= address <= 0xFFFFFFFFFFFFFFFF:
                return _failure(tool, "invalid_argument", "BIN flashing requires a valid flash_address.")
            args.extend(("--base-address", hex(address)))
        if self.debugger.connect_mode == "under_reset":
            args.append("--connect-under-reset")
        if reset_after_flash:
            args.append("--reset")
        run = self._open(tool, [*args, str(path)])
        if not run.result["ok"]:
            return run.result
        diagnostic = self._diagnostic(tool, run)
        if diagnostic is not None:
            return {**run.result, **diagnostic}
        lines = run.stderr.strip().splitlines()
        if run.failed or "the flashing procedure failed for" in run.output or not lines or _FINISHED.fullmatch(lines[-1].strip()) is None:
            return {**run.result, **_failure(
                tool, "flash_failed", "probe-rs did not confirm that the verified download finished.", contact=CONTACT_UNPROVEN,
            )}
        return {
            **run.result, "success_confirmed": True, "verify": True, "reset_after_flash": reset_after_flash,
            "target_detected": True, "target_contacted": True, "side_effect_committed": True,
            "target_state": "running" if reset_after_flash else "halted",
            "summary": "The image was written and verified. " + (
                "The target was reset to run." if reset_after_flash else "The core was left halted."
            ),
        }

    def reset_target(self, mode: str = "run") -> JsonObject:
        tool = "reset_target"
        if mode != "run":
            return _failure(tool, "not_supported", "probe-rs supports only run reset.", mode=mode, supported_modes=["run"])
        if not self.debugger.permissions.allow_reset:
            return self._permission_denied(tool, "Reset is disabled.", "allow_reset")
        run = self._open(tool, ["reset"])
        if not run.result["ok"]:
            return run.result
        diagnostic = self._diagnostic(tool, run)
        if diagnostic is not None:
            return {**run.result, **diagnostic}
        if run.failed or "reset failed" in run.output:
            return {**run.result, **_failure(
                tool, "reset_failed", "probe-rs did not confirm the requested reset.", contact=CONTACT_UNPROVEN,
            )}
        return {
            **run.result, "mode": mode, "success_confirmed": True, "target_contacted": True,
            "side_effect_committed": True, "target_state": "running", "summary": "The target was reset to run.",
        }

    def _permission_denied(self, tool: str, summary: str, key: str) -> JsonObject:
        permission = permission_key("debuggers", self.config.debugger_id, key)
        return _failure(tool, "permission_denied", permission_denied_summary(summary, permission), **permission_denied_fields(permission))

    def debug_start_session(self, artifact: JsonObject, mode: str = "attach", timeout_s: float | None = None) -> JsonObject:
        return unsupported_debug("debug_start_session")

    def debug_stop_session(self, timeout_s: float | None = None) -> JsonObject:
        return unsupported_debug("debug_stop_session")

    def debug_get_session_status(self) -> JsonObject:
        return unsupported_debug("debug_get_session_status")

    def debug_set_breakpoint(self, location: JsonObject) -> JsonObject:
        return unsupported_debug("debug_set_breakpoint")

    def debug_list_breakpoints(self) -> JsonObject:
        return unsupported_debug("debug_list_breakpoints")

    def debug_clear_breakpoints(self) -> JsonObject:
        return unsupported_debug("debug_clear_breakpoints")

    def debug_continue(self, timeout_s: float | None = None) -> JsonObject:
        return unsupported_debug("debug_continue")

    def debug_halt(self, timeout_s: float | None = None) -> JsonObject:
        return unsupported_debug("debug_halt")

    def debug_get_stop_reason(self) -> JsonObject:
        return unsupported_debug("debug_get_stop_reason")

    def debug_symbol_info(self, symbol: str, symbol_elf: JsonObject | None = None) -> JsonObject:
        return unsupported_debug("debug_symbol_info")

    def debug_symbol_value(self, symbol: str, symbol_elf: JsonObject | None = None) -> JsonObject:
        return unsupported_debug("debug_symbol_value")

    def debug_dump_symbol_ihex(self, symbol: str, output: JsonObject, symbol_elf: JsonObject | None = None) -> JsonObject:
        return unsupported_debug("debug_dump_symbol_ihex")
