"""Debugger and CAN backend errors."""

from __future__ import annotations

from typing import TYPE_CHECKING

from agentic_hil._remedy_constants import (
    CAN_ADAPTER_LIBRARY_MISSING_ERROR,
    CAN_CHANNEL_NOT_AVAILABLE_ERROR,
    CAN_CLASSIC_FRAME_TOO_LARGE_ERROR,
    CAN_FD_FRAME_LENGTH_INVALID_ERROR,
    CAN_FD_REMOTE_FRAME_ERROR,
    CAN_INTERFACE_DOWN_ERROR,
    CAN_INTERFACE_NOT_FOUND_ERROR,
    GDB_AUTODETECTED_MISSING_SCOPE,
    GDB_NOT_CONFIGURED_SCOPE,
    LISTEN_ONLY_MODE_ERROR,
    LISTEN_ONLY_UNCONFIRMED_ERROR,
    LISTEN_ONLY_UNSUPPORTED_ERROR,
)

if TYPE_CHECKING:
    from agentic_hil.knowledge import ErrorRemedy as _ErrorRemedy


def backends_remedies(ErrorRemedy: type[_ErrorRemedy]) -> dict[str, _ErrorRemedy]:
    return {
        # A capability this configuration does not have, and the way to one

        # Debugger capabilities and setup
        "not_supported:stlink": ErrorRemedy(
            meaning=(
                "This bench runs `type: stlink`, which drives STM32CubeProgrammer's CLI. That CLI programs, resets and "
                "reads memory; it is not a debug server. Typed debug sessions on this backend run on ST-LINK_gdbserver, "
                "the GDB server STM32CubeCLT installs beside the CLI (#624), and this debugger has none: "
                "`debuggers.<name>.gdb_server_executable` is not set, and none was found beside the configured "
                "STM32_Programmer_CLI or elsewhere on the host when the configuration loaded. Without it there is no "
                "session on this backend to hold a breakpoint, resume a core, or report why one stopped, so "
                "`debug_start_session`, `debug_stop_session`, `debug_get_session_status`, `debug_set_breakpoint`, "
                "`debug_list_breakpoints`, `debug_clear_breakpoints`, `debug_continue`, `debug_halt` and "
                "`debug_get_stop_reason` are refused. `reset_target` with mode `init` is refused here whatever is "
                "configured, because its reset-init event script is an OpenOCD thing.\n\n"
                "What is *not* refused any more is the read half of the typed-debug family. `debug_symbol_info`, "
                "`debug_symbol_value` and `debug_dump_symbol_ihex` are served on this backend with no session behind them: "
                "the first resolves an address and a size out of the ELF `flash_firmware` put on the board and opens no "
                "probe at all, and the other two read the target with STM32CubeProgrammer's own memory read. Refusing a "
                "read this hardware can perform was the bug (#342): it sent a bench that wanted a RAM measurement away "
                "from its own probe. The two reads that do reach the board also connect hot plug now, because the connect "
                "they shipped with reset the target, and a read that resets destroys the RAM it was asked for.\n\n"
                "Nothing was sent to the bench for this refusal. The target is exactly as the last call that did reach it "
                "left it."
            ),
            remediation=(
                "First check whether a read answers the question. If what is wanted is a value out of the target (a "
                "counter, a coverage buffer, a status word, a structure), `debug_symbol_value` and "
                "`debug_dump_symbol_ihex` do that here without a session, and `debug_symbol_info` answers where a symbol "
                "lives without touching the board. They resolve against the ELF this service flashed, so flash the ELF "
                "with `flash_firmware` first and keep the symbol in `debug.allowed_symbols`.",
                "If the step genuinely needs a session (a breakpoint, a resume, a stop reason, stepping), the way out is "
                "a configuration change and not a different probe. The smaller one keeps this backend: install "
                "STM32CubeCLT, whose ST-LINK_gdbserver is found by itself beside its own STM32_Programmer_CLI, or name the "
                "server as `debuggers.<name>.gdb_server_executable`. Sessions then run through it with the GDB "
                "`debug.gdb_executable` names, and flashing, probing and reading are unchanged.",
                "The other keeps the probe and changes the stack: the same in-circuit debugger is one OpenOCD drives. Set "
                "`debuggers.<name>.type` to `openocd`, with `interface_cfg: interface/stlink.cfg` and the `target_cfg` for "
                "this part, `target/stm32f4x.cfg` for an STM32F4.",
                "Either is one `project_config_set` call behind `allow_config_description_write`: send "
                "`debuggers.<name>.gdb_server_executable`, or `debuggers.<name>.type` together with the fields the new "
                "backend requires, and it lands whole or is refused naming what is missing. Which debug stack a bench "
                "runs is the operator's decision, so report the change and get their word before making it. Afterwards "
                "the server adopts it through `project_config_reload_description` or a restart.",
                "Say what the move to OpenOCD costs before it is made, because parts of this bench change hands with it. "
                "OpenOCD has "
                "to be installed and reachable, by PATH or `debuggers.<name>.executable`. A typed debug session is GDB, so "
                "`debug.gdb_executable` has to name a GDB that speaks this target, such as `arm-none-eabi-gdb`. A "
                "`connect_mode: under_reset` on that debugger has to go: OpenOCD refuses the value at load with "
                "`config_invalid`, and connecting under reset becomes a `reset_config` decision inside the interface and "
                "target scripts. And the part stops identifying itself: STM32CubeProgrammer reports the device name on "
                "every connect, while OpenOCD is told what the part is by `target_cfg`, so a wrong script fails to detect "
                "the target instead of adapting.",
                "If the bench has to stay on STM32CubeProgrammer, report the step as unavailable on this configuration and "
                "name which of the two halves was needed. A missing capability that is stated is a decision for the "
                "operator; one that is worked around quietly is a plan that reports something it did not do.",
            ),
            do_not=(
                "Do not read this as no debug on this bench. Three of the twelve typed-debug tools work here, and they are "
                "the three that answer what is in memory.",
                "Do not reach for `openocd`, `gdb`, `ST-LINK_gdbserver`, `st-util` or a raw debugger command to get a "
                "breakpoint anyway. That goes around the policy this refusal comes from, takes the probe out from under the "
                "bench's own coordination, and leaves the operator with no record of what ran.",
                "Do not swap the probe. The in-circuit debugger is not what refused; the configuration around it is, and "
                "the same probe serves both ways out.",
            ),
        ),
        "not_supported:pyocd": ErrorRemedy(
            meaning=(
                "This bench runs `type: pyocd`. The typed-debug family is served here: the session tools run through "
                "`pyocd gdbserver` with the GDB `debug.gdb_executable` names (#624), and `debug_symbol_value` and "
                "`debug_dump_symbol_ihex` also read the target with no session open, through pyOCD's own `savemem` on "
                "`--connect attach`, the one of pyOCD's connect modes that neither halts nor resets the core, with the target "
                "pack's DebugCoreStart sequence disabled so that the connect does not let a halted core run either.\n\n"
                "What pyOCD refuses is `reset_target` with mode `init`. On OpenOCD that mode halts the core and then runs "
                "the target's reset-init event script, which is where a board's clock tree, wait states and watchdog are "
                "set up; pyOCD's commander has no equivalent, and sending its plain `reset halt` under that name would "
                "report an initialised core that nobody initialised.\n\n"
                "Nothing was sent to the bench for this refusal. The target is exactly as the last call that did reach it "
                "left it."
            ),
            remediation=(
                "If stopping the core is what the step needs, use mode `halt`: on pyOCD it is `reset halt`, and the core "
                "stops at the reset vector. A typed debug session started with mode `reset_halt` does the same and keeps "
                "the core under GDB for a breakpoint, a resume or a stop reason.",
                "If the step genuinely needs the reset-init script, the way out is a configuration change rather than "
                "different hardware: the probe this backend is driving is one OpenOCD drives too. Set "
                "`debuggers.<name>.type` to `openocd`, with the `interface_cfg` for the probe that is actually plugged in "
                "(`interface/stlink.cfg` for an ST-Link, `interface/cmsis-dap.cfg` for a CMSIS-DAP probe) and the "
                "`target_cfg` for this part.",
                "The switch is one `project_config_set` call behind `allow_config_description_write`: send "
                "`debuggers.<name>.type` together with the fields the new backend requires, and it lands whole or is "
                "refused naming what is missing. Which debug stack a bench runs is the operator's decision, so report "
                "the change and get their word before making it. Afterwards the server adopts it through "
                "`project_config_reload_description` or a restart.",
                "Say what the move costs before it is made. OpenOCD has to be installed and reachable, by PATH or "
                "`debuggers.<name>.executable`. `debuggers.<name>.target_type` stops being read: OpenOCD is told what the "
                "part is by `target_cfg`, so the CMSIS device-family pack that made pyOCD resolve the part is no longer "
                "what decides whether the bench works, and a wrong `target_cfg` fails to detect the target rather than "
                "adapting.",
                "If the bench has to stay on pyOCD, report the step as unavailable on this configuration. A missing "
                "capability that is stated is a decision for the operator; one that is worked around quietly is a plan "
                "that reports something it did not do.",
            ),
            do_not=(
                "Do not send mode `halt` and report the core as initialised. The reset-init script did not run, and a "
                "step that needed it reads registers and memory a board that was never set up holds.",
                "Do not reach for `pyocd commander`, `pyocd gdbserver`, `gdb` or a raw debugger command to run an "
                "initialisation anyway. That goes around the policy this refusal comes from and takes the probe out from "
                "under the bench's own coordination.",
                "Do not swap the probe. The probe is not what refused; the backend the configuration names for it is.",
            ),
        ),
        "not_supported:openocd_probe_selection": ErrorRemedy(
            meaning=(
                "This configuration names its probe by `probe_id`, and the installed OpenOCD has no way to select that "
                "probe by its serial. OpenOCD 0.12.0 and newer select every adapter driver's probe with `adapter serial`. "
                "Older releases, such as the 0.11 Ubuntu 22.04 packages, select one only through a command of the adapter "
                "driver's own: `hla_serial` for the hla driver `interface/stlink.cfg` loads, `st-link serial` for the "
                "st-link driver, `cmsis_dap_serial` for cmsis-dap. So the OpenOCD backend asks the installed OpenOCD which "
                "release it is and, before 0.12, which driver `interface_cfg` loads, both at OpenOCD's configuration stage "
                "where no adapter is opened, and uses that driver's command. `openocd_version` and `adapter_driver` on the "
                "result say what it was told: a driver with no command that takes this serial (`jlink serial` takes numbers "
                "only), or `undefined` for an interface script that loads no driver at all.\n\n"
                "The call was refused rather than sent without a selector, because without one OpenOCD opens whichever "
                "probe it finds first, and that need not be the board this configuration binds. Nothing was sent to the "
                "bench for this refusal. The target is exactly as the last call that did reach it left it."
            ),
            remediation=(
                "Read `openocd_version` and `adapter_driver` on the result: they are what the installed OpenOCD said about "
                "itself and about `debuggers.<name>.interface_cfg`. `debugger_info` reports the same release.",
                "Install OpenOCD 0.12.0 or newer, which selects every adapter driver's probe with `adapter serial`, and "
                "have `debuggers.<name>.executable` or PATH name it. Which OpenOCD a bench runs is the operator's "
                "decision, so report the refusal and get their word before changing it.",
                "If the probe is one an older OpenOCD can select by serial, an interface script for that driver does it on "
                "this release as well: `interface/stlink.cfg` (hla) or `interface/stlink-dap.cfg` (st-link) for an "
                "ST-Link, `interface/cmsis-dap.cfg` for a CMSIS-DAP probe. `debuggers.<name>.interface_cfg` changes "
                "through `project_config_set` behind `allow_config_description_write`, with the operator's word.",
                "Retry the call once the cause is fixed. The bench was not driven, so nothing has to be inspected or "
                "recovered first.",
            ),
            do_not=(
                "Do not remove `probe_id` to get past this refusal. Without a selector OpenOCD opens whichever probe it "
                "finds first, which is the wrong-board risk `probe_id` exists to rule out.",
                "Do not reach for `openocd` or a raw debugger command to select the probe by hand. That goes around the "
                "policy this refusal comes from and takes the probe out from under the bench's own coordination.",
                "Do not inspect the hardware or run `agentic-hil recover` for this result. It is a refused call, not an "
                "unconfirmed target state.",
            ),
        ),

        # The debugger backends and the debug session, in their own words (#644)
        "timeout:openocd": ErrorRemedy(
            meaning=(
                "OpenOCD, or the GDB a debug session drives through it, did not answer before its deadline. The wait that "
                "ran out is one of these: OpenOCD's version check, an OpenOCD run for probe_target, flash_firmware or "
                "reset_target, the debug server's ready line at a session start (`backend_error_type` "
                "`gdb_server_not_ready`), or one GDB/MI command inside a session, a symbol lookup included. A process that "
                "runs out of time is stopped at the deadline, so the result knows about the board only what its state "
                "fields say."
            ),
            remediation=(
                "Read `target_state`, `side_effect_status`, `target_contacted` and `cleanup_required` first, where the "
                "result carries them. A version check reaches nothing, and a flash, a reset or a session command can have "
                "stopped partway.",
                "When `target_state` is `unknown` inside a debug session, call debug_halt: a confirmed halt settles the "
                "unconfirmed state, and the session goes on from the halted core.",
                "`gdb_server_not_ready` means OpenOCD did not print `Listening on port ... for gdb connections` in time. "
                "That line needs OpenOCD 0.11.0 or newer, so an older OpenOCD, or one configured to log elsewhere, times "
                "out here every time; the server output in the log at `log_path` says which.",
                "Every wait is bounded by `debuggers.<name>.timeout_s`, and a call's own `timeout_s`, where a tool takes "
                "one, only shortens it. A slow bench that needs a longer ceiling is the operator's edit of the "
                "authoritative file: project_config_set does not write that key.",
            ),
            do_not=(
                "Do not repeat an effectful call (flash_firmware, reset_target, debug_continue) before the state fields say "
                "where the one that timed out left the board. A second run over an unknown state adds a second unknown.",
                "Do not raise `timeout_s` in the call to wait longer. It can only shorten the configured ceiling.",
            ),
        ),
        "timeout:pyocd": ErrorRemedy(
            meaning=(
                "pyOCD, or the GDB this backend reads symbols out of the flashed ELF with or drives a debug session "
                "through, did not finish before its deadline: the version check, the probe listing, a run for "
                "probe_target, flash_firmware, reset_target or a memory read, a symbol lookup, the debug server's ready "
                "line at a session start (`backend_error_type` `gdb_server_not_ready`), or one GDB/MI command inside a "
                "session. A process that runs out of time is stopped at the deadline, so the result knows about the board "
                "only what its state fields say. The probe listing and the symbol lookup never contact the target."
            ),
            remediation=(
                "Read `side_effect_status`, `target_contacted` and `target_state` first, where the result carries them. A "
                "flash, a reset or a session command that timed out can have stopped partway, and the log at `log_path` "
                "holds what pyOCD printed before it was stopped.",
                "When `target_state` is `unknown` inside a debug session, call debug_halt: a confirmed halt settles the "
                "unconfirmed state, and the session goes on from the halted core.",
                "`gdb_server_not_ready` means `pyocd gdbserver` did not print `GDB server listening on port ...` (pyOCD "
                "0.40.0 to 0.46.1) or `Listening on port ...` (0.47.0) for the session's port in time. A pyOCD that words "
                "that line another way, as the ones older than 0.40.0 do, times out here every time; the server output in "
                "the log at `log_path` says which.",
                "The deadline comes from `debuggers.<name>.timeout_s`, and a slow bench that needs more is the operator's "
                "edit of the authoritative file: project_config_set does not write that key. The probe listing already "
                "waits at least 30 seconds whatever the key says.",
            ),
            do_not=(
                "Do not repeat a flash, a reset or a memory read before the state fields say where the one that timed out "
                "left the board. A second run over an unknown state adds a second unknown.",
                "Do not run `pyocd` by hand to see whether it is faster. The bench's coordination does not see that run, "
                "and the board it drives is the one this incident is about.",
            ),
        ),
        "timeout:stlink": ErrorRemedy(
            meaning=(
                "STM32CubeProgrammer (STM32_Programmer_CLI), ST-LINK_gdbserver, or the GDB this backend reads symbols out "
                "of the flashed ELF with or drives a debug session through, did not finish before its deadline: the "
                "version check, the probe listing, a run for probe_target, flash_firmware, reset_target or a memory read, "
                "a symbol lookup, the debug server's ready line at a session start (`backend_error_type` "
                "`gdb_server_not_ready`), or one GDB/MI command inside a session. A process that runs out of time is "
                "stopped at the deadline, so the result knows about the board only what its state fields say. The probe "
                "listing and the symbol lookup never contact the target."
            ),
            remediation=(
                "Read `side_effect_status`, `target_contacted` and `target_state` first, where the result carries them. A "
                "flash, a reset or a session command that timed out can have stopped partway, and the log at `log_path` "
                "holds what STM32CubeProgrammer or ST-LINK_gdbserver printed before it was stopped.",
                "When `target_state` is `unknown` inside a debug session, call debug_halt: a confirmed halt settles the "
                "unconfirmed state, and the session goes on from the halted core.",
                "`gdb_server_not_ready` means ST-LINK_gdbserver did not print `Waiting for debugger connection...` in "
                "time; the server output in the log at `log_path` says why.",
                "The deadline comes from `debuggers.<name>.timeout_s`, and a slow bench that needs more is the operator's "
                "edit of the authoritative file: project_config_set does not write that key.",
            ),
            do_not=(
                "Do not repeat a flash, a reset or a memory read before the state fields say where the one that timed out "
                "left the board. A second run over an unknown state adds a second unknown.",
                "Do not run `STM32_Programmer_CLI` by hand to see whether it is faster. The bench's coordination does not "
                "see that run, and the board it drives is the one this incident is about.",
            ),
        ),
        "debugger_not_found:openocd": ErrorRemedy(
            meaning=(
                "The OpenOCD this entry needs could not be run: `debuggers.<name>.executable` names nothing that exists, "
                "or, left unset, no `openocd` is on PATH. A debug session start reports the same when the operating system "
                "refused to spawn its debug server, with the reason in `backend_error`. Nothing was started, so the target "
                "was not contacted and the board is as the last call that reached it left it."
            ),
            remediation=(
                "Read `backend_error` where the result carries it, and `likely_causes`: they say whether the binary is "
                "missing or the spawn was refused.",
                "Install OpenOCD (0.11.0 or newer for debug sessions) and put it on PATH, or name its binary by absolute "
                "path in `debuggers.<name>.executable`. That key is written with project_config_set behind "
                "`allow_config_description_write`, and which toolchain a bench runs is the operator's, so get their word.",
                "Run `agentic-hil doctor` afterwards: it repeats the lookup and reports the version once OpenOCD runs.",
            ),
            do_not=(
                "Do not copy an OpenOCD binary into the workspace and point the configuration at it. A configured "
                "executable inside the workspace is repository-controlled code running as the debugger.",
                "Do not run `openocd` by hand to get past it. A server this service did not start is one its coordination "
                "cannot see, stop or account for.",
            ),
        ),
        "debugger_not_found:pyocd": ErrorRemedy(
            meaning=(
                "The pyOCD this entry needs could not be run: `debuggers.<name>.executable` names nothing that exists, or, "
                "left unset, no `pyocd` is on PATH. A debug session start reports the same when the operating system "
                "refused to spawn its debug server, `pyocd gdbserver`, with the reason in `backend_error`. Nothing was "
                "started, so the target was not contacted and the board is as the last call that reached it left it."
            ),
            remediation=(
                "Read `backend_error` where the result carries it: it says why the spawn was refused.",
                "Install pyOCD into the environment the server runs from (`pip install agentic-hil[pyocd]` or "
                "`pip install pyocd`) so `pyocd` is on PATH, or name its binary by absolute path in "
                "`debuggers.<name>.executable`. That key is written with project_config_set behind "
                "`allow_config_description_write`, and which toolchain a bench runs is the operator's, so get their word.",
                "Run `agentic-hil doctor` afterwards: it repeats the lookup and reports the version once pyOCD runs.",
            ),
            do_not=(
                "Do not install pyOCD into the workspace and point the configuration at it. A configured executable inside "
                "the workspace is repository-controlled code running as the debugger.",
                "Do not run `pyocd` by hand to get past it. A run this service did not start is one its coordination "
                "cannot see or account for.",
            ),
        ),
        "debugger_not_found:stlink": ErrorRemedy(
            meaning=(
                "The STM32CubeProgrammer command-line tool this entry needs, STM32_Programmer_CLI, could not be run: "
                "`debuggers.<name>.executable` names nothing that exists, or, left unset, it is neither on PATH nor in the "
                "standard STM32CubeProgrammer and STM32CubeIDE install locations. At a debug session start it can instead "
                "be ST-LINK_gdbserver (`backend_error_type` `gdb_server_not_found`): the path "
                "`debuggers.<name>.gdb_server_executable` resolved to when the configuration loaded holds no file any "
                "more, and `field` names that key. A session start reports the same when the operating system refused to "
                "spawn the server, with the reason in `backend_error`. The target was not contacted, and the board is as "
                "the last call that reached it left it."
            ),
            remediation=(
                "Install STM32CubeProgrammer, which brings STM32_Programmer_CLI, or put the directory that holds it on "
                "PATH.",
                "For `gdb_server_not_found`, reinstall STM32CubeCLT, which brings ST-LINK_gdbserver, or name the server by "
                "absolute path in `debuggers.<name>.gdb_server_executable`. The path is resolved when the configuration "
                "loads, so a server installed elsewhere is adopted through `project_config_reload_description` or a "
                "restart.",
                "Where it lives somewhere else, name the binary by absolute path in `debuggers.<name>.executable`. That key "
                "is written with project_config_set behind `allow_config_description_write`, and which toolchain a bench "
                "runs is the operator's, so get their word.",
                "Run `agentic-hil doctor` afterwards: it repeats the lookup and reports the version once the tool runs.",
            ),
            do_not=(
                "Do not copy STM32_Programmer_CLI into the workspace and point the configuration at it. A configured "
                "executable inside the workspace is repository-controlled code running as the debugger.",
                "Do not run STM32_Programmer_CLI or ST-LINK_gdbserver by hand to get past it. A run this service did not "
                "start is one its coordination cannot see or account for.",
            ),
        ),
        "debugger_not_found": ErrorRemedy(
            meaning=(
                "The debugger program a call needed could not be run: it is not where the configuration points, not on "
                "PATH, or it was found and disappeared before it could be started. Probe discovery says so when neither "
                "STM32CubeProgrammer's command-line tool nor OpenOCD is installed. Nothing was started, so the target was "
                "not contacted."
            ),
            remediation=(
                "Read `summary`, and `executable` or `tools_searched` where present: they name the program that was looked "
                "for and where.",
                "Install the toolchain the summary names and put it on PATH, or, for a configured entry, name the binary by "
                "absolute path in `debuggers.<name>.executable` with the operator's word.",
                "Run `agentic-hil doctor` afterwards: it repeats the lookup and reports what it finds.",
            ),
            do_not=(
                "Do not copy a toolchain binary into the workspace and point the configuration at it. A configured "
                "executable inside the workspace is repository-controlled code running as the debugger.",
                "Do not drive the probe by hand with whatever debugger happens to be installed. The bench's coordination "
                "does not see that run.",
            ),
        ),
        "not_supported:openocd": ErrorRemedy(
            meaning=(
                "debugger_probes_list has no enumeration for this entry's adapter. OpenOCD has no command that lists "
                "connected probes, and this host lists a probe from its USB serial inventory only for adapters whose USB "
                "identity it can read there; `interface_cfg` names another one. Nothing was contacted."
            ),
            remediation=(
                "Read the probe's serial off its label, or off the adapter vendor's own listing tool, and record it as "
                "`debuggers.<name>.probe_id` with project_config_set behind `allow_config_description_write`, with the "
                "operator's word.",
                "The calls that act on the probe, probe_target, flash_firmware, reset_target and the debug session, select "
                "it by that `probe_id` and are unaffected by this refusal.",
            ),
            do_not=(
                "Do not guess a `probe_id` from a vendor id or a port name. A selector that matches the wrong probe is the "
                "wrong-board risk the id exists to rule out.",
            ),
        ),
        "audit_broken:openocd": ErrorRemedy(
            meaning=(
                "The debug session's own evidence could not be written: the audit record of a GDB command, or the session "
                "log at `log_path`, failed to persist (`backend_error_type` `audit_write_failed`). The service latches on "
                "the first such failure. From then on it refuses every new debug session and every GDB command that is "
                "not containment, debug_halt still runs, and the quarantine stands. A start refusal with this type is that "
                "latch, set by an earlier failure."
            ),
            remediation=(
                "Hand it to the operator. The audit destination is fixed first: free disk space, and permissions on the "
                "reports and logs directories under `state_root`.",
                "The operator then restarts the MCP server, which is what clears the latch, checks the board against the "
                "last committed report (`get_last_report`), and ends the incident with `agentic-hil recover`.",
            ),
            do_not=(
                "Do not retry the session or its commands to get the evidence written. Every call after the latch is "
                "refused, and the one that failed left no record of itself.",
                "Do not start `openocd` and a GDB by hand to go on debugging. The latch refuses sessions so that no GDB "
                "command reaches the board unrecorded, and a server this service did not start is one its coordination "
                "cannot see, stop or account for.",
                "Do not delete or edit reports or logs to make room. They are the evidence the operator checks the board "
                "against.",
                "Do not expect hardware_recover to settle it. A broken audit is the operator's own route.",
            ),
        ),
        "audit_broken:pyocd": ErrorRemedy(
            meaning=(
                "The debug session's own evidence could not be written: the audit record of a GDB command, or the session "
                "log at `log_path`, failed to persist (`backend_error_type` `audit_write_failed`). The service latches on "
                "the first such failure. From then on it refuses every new debug session and every GDB command that is "
                "not containment, debug_halt still runs, and the quarantine stands. A start refusal with this type is that "
                "latch, set by an earlier failure."
            ),
            remediation=(
                "Hand it to the operator. The audit destination is fixed first: free disk space, and permissions on the "
                "reports and logs directories under `state_root`.",
                "The operator then restarts the MCP server, which is what clears the latch, checks the board against the "
                "last committed report (`get_last_report`), and ends the incident with `agentic-hil recover`.",
            ),
            do_not=(
                "Do not retry the session or its commands to get the evidence written. Every call after the latch is "
                "refused, and the one that failed left no record of itself.",
                "Do not start `pyocd gdbserver` and a GDB by hand to go on debugging. The latch refuses sessions so that no GDB "
                "command reaches the board unrecorded, and a server this service did not start is one its coordination "
                "cannot see, stop or account for.",
                "Do not delete or edit reports or logs to make room. They are the evidence the operator checks the board "
                "against.",
                "Do not expect hardware_recover to settle it. A broken audit is the operator's own route.",
            ),
        ),
        "audit_broken:stlink": ErrorRemedy(
            meaning=(
                "The debug session's own evidence could not be written: the audit record of a GDB command, or the session "
                "log at `log_path`, failed to persist (`backend_error_type` `audit_write_failed`). The service latches on "
                "the first such failure. From then on it refuses every new debug session and every GDB command that is "
                "not containment, debug_halt still runs, and the quarantine stands. A start refusal with this type is that "
                "latch, set by an earlier failure."
            ),
            remediation=(
                "Hand it to the operator. The audit destination is fixed first: free disk space, and permissions on the "
                "reports and logs directories under `state_root`.",
                "The operator then restarts the MCP server, which is what clears the latch, checks the board against the "
                "last committed report (`get_last_report`), and ends the incident with `agentic-hil recover`.",
            ),
            do_not=(
                "Do not retry the session or its commands to get the evidence written. Every call after the latch is "
                "refused, and the one that failed left no record of itself.",
                "Do not start ST-LINK_gdbserver and a GDB by hand to go on debugging. The latch refuses sessions so that no GDB "
                "command reaches the board unrecorded, and a server this service did not start is one its coordination "
                "cannot see, stop or account for.",
                "Do not delete or edit reports or logs to make room. They are the evidence the operator checks the board "
                "against.",
                "Do not expect hardware_recover to settle it. A broken audit is the operator's own route.",
            ),
        ),

        # The ESP32 through esptool and its ROM bootloader

        # ESP tooling
        "debugger_not_found:esptool": ErrorRemedy(
            meaning=(
                "The esptool this entry needs could not be run, or is not one this backend reads. `backend_error_type` "
                "says which: `esptool_not_found` means `debuggers.<name>.executable` names nothing that exists, or, left "
                "unset, there is no `esptool` console script beside the Python this server runs on and none on PATH. "
                "`esptool_version_unsupported` means the esptool found is not 5.x (tested with 5.5.0): `version` holds the "
                "version it reported, null when none was readable, and esptool 4 spells its commands and success lines "
                "differently, so its output would be read against lines it never prints. The version check opens no port, "
                "so the board was not contacted and is as the last call that reached it left it."
            ),
            remediation=(
                "Read `backend_error_type`, and `version` and `supported_versions` where the result carries them.",
                "Install esptool into the environment this server runs from: `pip install agentic-hil[esptool]` installs a "
                "supported one beside agentic-hil, and that copy is found before anything on PATH.",
                "Where a supported esptool lives somewhere else, name it by absolute path in "
                "`debuggers.<name>.executable`. That key is written with project_config_set behind "
                "`allow_config_description_write`, and which toolchain a bench runs is the operator's, so get their word.",
                "Run `agentic-hil doctor` afterwards: it repeats the lookup and the version check.",
            ),
            do_not=(
                "Do not install esptool into the workspace and point the configuration at it. A configured executable "
                "inside the workspace is repository-controlled code running as the debugger.",
                "Do not run `esptool` by hand to get past it. Its connect resets the chip through the bridge's control "
                "lines, and a run this service did not start is one its coordination cannot see or account for.",
            ),
        ),
        "timeout:esptool": ErrorRemedy(
            meaning=(
                "esptool did not finish before its deadline. The wait that ran out is one of two. The version check is "
                "bounded by `debuggers.<name>.timeout_s`, at most 10 seconds, and opens no port, so its result says "
                "`target_contacted` false. A run for probe_target, flash_firmware or reset_target is stopped at the "
                "`debuggers.<name>.timeout_s` deadline, and by then esptool may have pulled the chip into its ROM "
                "bootloader through DTR and RTS, or written part of an image, so the result knows about the board only "
                "what its state fields say."
            ),
            remediation=(
                "Read `target_contacted`, `side_effect_status` and `target_state` first, where the result carries them, "
                "and then the log at `log_path`.",
                "Then call probe_target: it reads the chip back through its ROM bootloader and writes nothing. A flash "
                "that timed out is settled only by a flash that verifies.",
                "Every wait is bounded by `debuggers.<name>.timeout_s`. A large image at 460800 baud needs more time than "
                "a small one, and a bench that needs a longer ceiling is the operator's edit of the authoritative file, "
                "because project_config_set does not write that key.",
            ),
            do_not=(
                "Do not repeat a flash or a reset before the state fields say where the one that timed out left the board. "
                "A second run over an unknown state adds a second unknown.",
                "Do not run `esptool` by hand to see whether it is faster. The bench's coordination does not see that run, "
                "and the board it resets is the one this failure is about.",
            ),
        ),
        "not_supported:esptool": ErrorRemedy(
            meaning=(
                "This entry is `type: esptool`, which flashes and resets an ESP32 through its ROM bootloader over the "
                "board's USB-UART bridge. There is no debug probe on that line and no debug interface to the CPU, so three "
                "kinds of call are refused before anything is opened: debugger_probes_list has no probe to list "
                "(com_ports_list lists the bridge, and probing every port for a bootloader would reset every board on it); "
                "all twelve typed-debug tools are refused, the session tools because there is no debug interface to run a "
                "session on and the symbol reads because those read the ELF this service flashed, while esptool flashes "
                "binary images; and reset_target mode `init` is refused, because the reset-init event script is OpenOCD's. "
                "Nothing was sent to the board."
            ),
            remediation=(
                "If the step needs the chip stopped, use `reset_target` with mode `halt`: it resets the ESP32 into its ROM "
                "bootloader and leaves it there, so the application is stopped until mode `run` lets it go.",
                "Read what the application prints with `com_session_start` on the bridge's com_ports entry, then com_read. "
                "The session and esptool take turns on that port, so stop the session before the next flash or reset.",
                "A breakpoint or a symbol read needs a JTAG connection to the chip and an OpenOCD entry for it "
                "(Espressif's build of OpenOCD). Setting that up is a change to the configuration, made with "
                "project_config_set behind `allow_config_description_write` or by the operator, with the operator's word "
                "in either case; say that this project has not tested that route and that it needs a GDB for the chip's "
                "architecture.",
                "Where the entry stays on esptool, report the step as unavailable on this bench.",
            ),
            do_not=(
                "Do not run `esptool`, `idf.py monitor`, `openocd` or a GDB yourself to get the step done. Each of them "
                "opens the board's port or its JTAG pins outside the policy this refusal comes from.",
                "Do not report mode `halt` as a halted core that can be inspected. The ROM bootloader is waiting for a "
                "command, and the application's registers and memory are not readable through it.",
            ),
        ),
        "flash_failed:esptool": ErrorRemedy(
            meaning=(
                "esptool did not confirm the flash, so the board holds an image nobody can vouch for. `backend_error_type` "
                "says how: `flash_failed` is esptool's own failure, such as `Write failed, the written flash region is "
                "empty.` (the region read back erased after the write), a chip that stopped responding or timed out "
                "mid-write, or an image or security check esptool refused; `flash_unconfirmed` is an exit status 0 without "
                "`Hash of data verified.` or without the line the `--after` mode prints, and operation_result names which "
                "lines did print. A chip in Secure Download Mode, or an encrypted write, reports no hash at all. The run "
                "is `write-flash` at 460800 baud, at `flash_address` for a .bin and at the records' own addresses for a "
                ".hex, and programmer_output carries esptool's transcript."
            ),
            remediation=(
                "Read programmer_output, and the log at `log_path`, for the line esptool stopped on.",
                "Check the address and the fit: an application image belongs at 0x10000 on an ESP32, a `merge-bin` image "
                "at the offset merge-bin printed (`ready to flash to offset 0x0` unless it was built with "
                "`--target-offset`), and `debuggers.<name>.flash_address` is where a .bin is written. probe_target reports "
                "the chip's `flash_size`.",
                "A line ending in `Use --force to flash anyway.` means the image at the bootloader offset (0x1000 on an "
                "ESP32) was built for another chip or chip revision: rebuild it for the `chip_type` probe_target reports.",
                "A chip that stopped responding points at power or the cable first; check both before the next flash.",
                "Flash encryption or Secure Boot on the chip goes to the operator: this backend writes plain images and "
                "passes neither `--encrypt` nor `--force`.",
                "Treat the board as holding an indeterminate image until a flash writes and verifies, and flash again once "
                "the cause is fixed.",
            ),
            do_not=(
                "Do not run `esptool erase-flash` or add `--erase-all` or `--force` to get past it. Erasing loses what the "
                "chip holds, a granted `allow_mass_erase` stops flash_firmware working at all, and `--force` writes an "
                "image esptool has just said is wrong for the chip.",
                "Do not report the board as flashed on a partial transcript. Only all of the expected lines together "
                "confirm a flash.",
            ),
        ),
        "verify_failed:esptool": ErrorRemedy(
            meaning=(
                "esptool wrote the image, then read the MD5 of the written flash region back from the chip, and it did not "
                "match the image's: `MD5 of file does not match data in flash!`, with both sums in programmer_output. The "
                "write happened, so the board holds an indeterminate image."
            ),
            remediation=(
                "Read programmer_output and the log at `log_path`: the two MD5 lines say what was expected and what the "
                "flash holds.",
                "Check power and the USB cable first, since the write ran at 460800 baud, and flash again; an identical "
                "failure a second time goes to the operator with the transcript, because then the flash chip itself is "
                "suspect.",
                "Treat the board as holding an indeterminate image until a flash writes and verifies.",
            ),
            do_not=(
                "Do not report the board as flashed. The bytes in flash are not the image, whatever ran before the check.",
                "Do not run `esptool erase-flash` or add `--erase-all` to start clean. An erase removes everything the "
                "chip holds and confirms nothing about why the check failed.",
            ),
        ),
        "target_not_detected:esptool": ErrorRemedy(
            meaning=(
                "esptool opened the serial port and the ESP32's ROM bootloader did not answer. esptool pulls the chip into "
                "that bootloader through the bridge's DTR and RTS lines, which the board's auto-reset circuit wires to EN "
                "and IO0, and the run ended on `Failed to connect to`, `Wrong boot mode detected` or `No serial data "
                "received.` The control lines were driven, so the chip may have been reset; nothing was written. "
                "`Wrong boot mode detected` is a chip that restarted and printed its boot line but did not start its "
                "bootloader: the lines reach EN and not IO0. `No serial data received.` is no boot line after esptool's "
                "last reset and no byte in answer to its last sync: the lines reached neither, the chip has no power, or "
                "its TX does not reach the bridge. A board without an auto-reset circuit, whose bootloader is entered by "
                "holding a FLASH or BOOT button while RST is pressed, ends every attempt that way, or on `Invalid head of "
                "packet` while its application is printing."
            ),
            remediation=(
                "Confirm with com_ports_list that `com_ports.<name>.device` is still the ESP32 board's bridge: a device "
                "name is an enumeration order, and a CH340 bridge publishes no serial number to tell boards apart by.",
                "On `Wrong boot mode detected`, the board's circuit restarts the chip without holding IO0 low. Ask the "
                "operator to hold BOOT (IO0) while the call runs, pressing EN once, or to tie IO0 to ground for one attempt.",
                "On `No serial data received.` or `Invalid head of packet`, ask the operator whether the board's "
                "bootloader is entered with a FLASH or BOOT button. Such a board can be flashed only while somebody does "
                "that for each call, and no reset from here starts its application either, so an unattended bench needs a "
                "board whose bridge drives EN and IO0, as Espressif's ESP32-DevKitC does.",
                "Check that the board is powered and that the USB cable carries data.",
                "Then call probe_target, which writes nothing, to see whether the change helped.",
            ),
            do_not=(
                "Do not point `com_ports.<name>.device` at whichever port answers. A port that answers is a board, and not "
                "necessarily this one.",
                "Do not run esptool without `--port`, or against each port in turn: its port scan resets every board it "
                "reaches.",
            ),
        ),
        "target_state_unconfirmed:esptool": ErrorRemedy(
            meaning=(
                "esptool exited with status 0 from probe_target without printing every line that confirms the probe: `Chip "
                "type:`, `Detected flash size:`, and `Hard resetting` or `Staying in bootloader.` for the `--after` mode "
                "it ran. operation_result lists expected_success_text and matched_success_text. The chip's state is "
                "unknown: it may be in its application, in its ROM bootloader, or between the two."
            ),
            remediation=(
                "Read operation_result for the lines that did print, then the log at `log_path` for the rest of the "
                "transcript.",
                "Check that `debuggers.<name>.executable` names esptool itself, since a wrapper that filters esptool's "
                "output looks exactly like this: debugger_info reports the version it answers with.",
                "Read quarantine_guidance where the result carries it, then call `reset_target` with mode `run` or `halt` "
                "to put the chip into a state a confirmed call reports.",
            ),
            do_not=(
                "Do not read it as `target_not_detected`. esptool exited successfully, so the bootloader may well have "
                "answered; what is missing is the proof.",
                "Do not take a later probe that answers as proof of what this one left behind. It describes the chip after "
                "its own reset.",
            ),
        ),
        "target_type_invalid:esptool": ErrorRemedy(
            meaning=(
                "The chip family esptool was given does not fit. `backend_error_type` says which way: "
                "`chip_argument_invalid` means esptool refused `--chip` itself before anything was opened, and "
                "`agentic-hil doctor` answers the same in `debuggers.<name>.target_support`, with close_matches and "
                "supported_chips; `chip_mismatch` means the ROM bootloader answered as another family than "
                "`debuggers.<name>.target_type` names (`This chip is ESP32-S3, not ESP32. Wrong chip argument?`), so the "
                "port was opened and the chip was reset on the way."
            ),
            remediation=(
                "Read `backend_error_type` and programmer_output: the line esptool printed names the family it found or "
                "the names it accepts.",
                "Ask the operator to set `debuggers.<name>.target_type` to the chip family on this board (esp32, esp32s3, "
                "esp32c3, ...), or to remove it so esptool detects the chip. That is an edit of the authoritative file, "
                "since project_config_set does not write that key, and project_config_reload_description takes it up.",
                "Run `agentic-hil doctor` afterwards: its target support check puts the name to esptool and opens no port.",
            ),
            do_not=(
                "Do not ask for `target_type` to be set to whatever the chip reported without asking whether this is the "
                "right board. A chip of another family behind this port can be another board.",
                "Do not run esptool by hand with another `--chip` to get past the check. The check is what keeps an image "
                "built for one chip off another.",
            ),
        ),
        "com_port_open_failed:esptool": ErrorRemedy(
            meaning=(
                "esptool could not open the serial port this entry's com_port names, and said `Could not open <port>, the "
                "port is busy or doesn't exist.` The port is this backend's whole transport, so the board was not "
                "contacted, unless the transcript shows esptool got further than the port."
            ),
            remediation=(
                "Read programmer_output and likely_causes: esptool's line says which port and the reason the operating "
                "system gave.",
                "A COM session of this server on the same port is refused with `device_busy` before esptool starts, so a "
                "port busy here is held by something outside this server: a terminal, an IDE's serial monitor or another "
                "flashing tool. Ask the operator to close it.",
                "On Linux, the device's group is usually `dialout` (or `uucp`), and a permission refusal means this user "
                "is outside it; the operator adds the account to that group, and it takes effect at the next login.",
                "A port that does not exist means the board was unplugged or enumerated under another name: com_ports_list "
                "lists what this host has now.",
            ),
            do_not=(
                "Do not point `com_ports.<name>.device` at another port because that one opens. The board behind it is a "
                "different one.",
                "Do not run the server, or esptool, as root or through sudo to get the port open.",
            ),
        ),
        "reset_failed:esptool": ErrorRemedy(
            meaning=(
                "reset_target runs esptool's `flash-id` with `--before=default-reset`, which pulls the chip into its ROM "
                "bootloader through DTR and RTS, and `--after=hard-reset` for mode `run` or `--after=no-reset` for mode "
                "`halt`. `backend_error_type` `reset_failed` is esptool's own failure line; `reset_unconfirmed` is an exit "
                "status 0 without `Hard resetting` or `Staying in bootloader.` Either way the chip's state is unknown."
            ),
            remediation=(
                "Read `side_effect_status`, `target_state` and `quarantined` first, and the log at `log_path`.",
                "Then call probe_target, which reads the chip back through its ROM bootloader: on this backend it needs "
                "`allow_reset` as well as `allow_probe`, because it resets the chip to read it.",
                "Check the auto-reset wiring from DTR and RTS to EN and IO0, the board's power and the USB cable.",
            ),
            do_not=(
                "Do not repeat reset_target or flash_firmware before the state fields and probe_target have said where the "
                "chip is. A second reset over an unknown state adds a second unknown.",
            ),
        ),
        "debugger_error:esptool": ErrorRemedy(
            meaning=(
                "esptool failed in a way none of its known lines name, or before it reached the board. "
                "`backend_error_type` says which: `unknown_debugger_error` is a failure whose words matched no known line; "
                "`usage_error` is an argument this backend built that esptool refused before it opened the port, which "
                "points at a change in esptool's command line; `esptool_workdir_unavailable` means the private run "
                "directory and its empty configuration file could not be created, so esptool was not started, and "
                "`backend_error` is the operating system's reason."
            ),
            remediation=(
                "Read the log at `log_path` and programmer_output for the line esptool stopped on.",
                "Call classify_last_error: it classifies the recorded failure and lists its likely causes.",
                "For `usage_error`, debugger_info reports the esptool version. A version outside 5.x is refused before "
                "this point, so a usage error from a 5.x esptool is a defect in this backend: report it with the log.",
                "For `esptool_workdir_unavailable`, check the free space and the permissions of the temporary directory "
                "(TMPDIR, or TEMP on Windows).",
                "Read `side_effect_status` and `target_state` before the next call: a failure after the port opened may "
                "have reset the chip.",
            ),
            do_not=(
                "Do not repeat the call unchanged before the output is read. An unclassified failure repeats the same way, "
                "and a run that got past the port may reset the chip each time.",
            ),
        ),
        "com_port_not_configured:esptool": ErrorRemedy(
            meaning=(
                "This esptool entry's `debuggers.<name>.com_port` is unset, or names a com_ports entry that does not "
                "exist. A configuration that loads refuses both with config_invalid, so the backend was handed one that "
                "was never validated. Nothing was opened: without a port, esptool would scan every serial port on the host "
                "and reset whatever board it found."
            ),
            remediation=(
                "Ask the operator to set `debuggers.<name>.com_port` to the name of the com_ports entry for the board's "
                "USB-UART bridge. That is an edit of the authoritative file, since project_config_set does not write that "
                "key, and project_config_reload_description takes it up.",
                "Run `agentic-hil doctor`: it validates the file and names the key it refuses.",
            ),
            do_not=(
                "Do not run esptool without `--port` to find the board. Its port scan resets every board it reaches.",
            ),
        ),
        "breakpoint_reconciliation_failed": ErrorRemedy(
            meaning=(
                "debug_clear_breakpoints could not prove that the backend holds no breakpoints: GDB's breakpoint list "
                "could not be read, or it still listed breakpoints after the deletes (`remaining_backend_breakpoints`). The "
                "cleanup is unconfirmed: `cleanup_required` is true and `side_effect_status` is `unknown`."
            ),
            remediation=(
                "Read `remaining_backend_breakpoints` and the log at `log_path`: the numbers GDB still lists, or why its "
                "list could not be read.",
                "Call debug_clear_breakpoints again. A retry reads GDB's own list first and deletes only what GDB reports, "
                "so it is safe to repeat.",
                "A result with `backend_reconciled` true settles the unconfirmed cleanup, and the session goes on from "
                "there.",
            ),
            do_not=(
                "Do not call debug_continue while the clear is unconfirmed. A breakpoint GDB still holds can stop the "
                "target where the test does not expect it.",
            ),
        ),

        # Debug sessions and target effects
        "debug_session_setup_failed": ErrorRemedy(
            meaning=(
                "debug_start_session spawned the debug server and could not start the threads that read its output, so "
                "the start was abandoned before GDB ran. `backend_error` holds the host's reason, usually a host out of "
                "threads or memory. The server was then stopped: `cleanup_confirmed` says it was, and `cleanup_required` "
                "with `cleanup_error` says it could not be."
            ),
            remediation=(
                "Read `backend_error`, and `cleanup_required` and `cleanup_error` for what is left: a cleanup that failed "
                "leaves a debug server the session still owns.",
                "When `cleanup_confirmed` and `retry_safe` are both true, the server is gone and nothing reached the "
                "target: call debug_start_session again once the host has the resources back.",
                "When `cleanup_required` is true, the probe is held under an incident, and the quarantine guidance on the "
                "result names what settles it.",
            ),
            do_not=(
                "Do not kill the leftover debug server by hand. The session still owns it, and the recovery that reaps it "
                "records that it did.",
            ),
        ),
        "gdb_start_failed": ErrorRemedy(
            meaning=(
                "debug_start_session started the debug server, and the GDB `debug.gdb_executable` names could not be "
                "started for GDB/MI. `backend_error` holds the reason. The debug server was then stopped: "
                "`cleanup_confirmed` says it was, and `cleanup_required` with `cleanup_error` says it could not be."
            ),
            remediation=(
                "Read `backend_error`, and the configured `debug.gdb_executable`, which project_config_describe reports. A "
                "GDB built for another machine, or against a Python or a shared library this host lacks, exits at once.",
                "Point `debug.gdb_executable` at a GDB that runs on this host and knows this target's architecture "
                "(`arm-none-eabi-gdb` or `gdb-multiarch` for an Arm Cortex-M part) with project_config_set, with the "
                "operator's word, and "
                "restart the MCP server, which reads `debug` only at startup.",
                "Read `cleanup_required` and `cleanup_error` as well: a server the cleanup could not stop still holds the "
                "probe under an incident, and the quarantine guidance on the result names what settles it.",
                "When `cleanup_confirmed` and `retry_safe` are both true, call debug_start_session again once GDB runs.",
            ),
            do_not=(
                "Do not drive the board with a GDB started by hand to get past it. A session outside the service has no "
                "evidence, no breakpoint ledger and no containment.",
            ),
        ),
        "gdb_async_unsupported": ErrorRemedy(
            meaning=(
                "The GDB this bench names refused `-gdb-set mi-async on`. A debug session needs asynchronous GDB/MI to "
                "interrupt a running target when a wait times out, so this GDB cannot run one. The refusal comes before "
                "the target is connected: `target_contacted` is false and the board did not change."
            ),
            remediation=(
                "Read `backend_error` for GDB's own words.",
                "Point `debug.gdb_executable` at a GDB release that accepts asynchronous MI; GDB 7.8 and newer have the "
                "setting. The change is project_config_set behind `allow_config_description_write`, with the operator's "
                "word, and the MCP server restarts to use it, because it reads `debug` only at startup.",
            ),
            do_not=(
                "Do not repeat debug_start_session with the same GDB. It refuses the setting the same way every time.",
                "Do not run a session in synchronous MI by hand. A timeout in it cannot interrupt the target, and the "
                "board keeps running with nobody watching it.",
            ),
        ),
        "session_already_active": ErrorRemedy(
            meaning=(
                "debug_start_session was refused because this server still has a debug session that has not ended: a "
                "running one, or one left in `cleanup_required` by a stop or a start that could not finish. `session` in "
                "the refusal describes it. Nothing was started."
            ),
            remediation=(
                "Read `session` in the refusal: its status says whether it is running or waiting on a cleanup.",
                "End a running one with debug_stop_session, then call debug_start_session for the new one.",
                "One in `cleanup_required` is held under the incident its last result named. Read that result's own entry "
                "first, because a stop repeated over an unconfirmed halt settles nothing.",
            ),
            do_not=(
                "Do not kill the debug server or GDB by hand to free the probe. The session record still names them, and "
                "the next start is refused the same way.",
            ),
        ),
        "stop_reason_not_available": ErrorRemedy(
            meaning=(
                "debug_get_stop_reason had no stop to report: this session has recorded no stop yet. The session is "
                "active, and nothing changed on the target."
            ),
            remediation=(
                "Run the target with debug_continue to a breakpoint, or stop it where it is with debug_halt; then call "
                "debug_get_stop_reason.",
            ),
            do_not=(
                "Do not read this refusal as a target that is running, or as one that stopped cleanly. It says only that "
                "no stop has been recorded.",
            ),
        ),
        "target_exception": ErrorRemedy(
            meaning=(
                "The target stopped in an exception or a fault: a debug session found the core halted in its handler "
                "(`stop_reason` `exception` or `fault`) on a continue, a halt or right at the attach. A session reports "
                "it with `ok` true, `target_ok` false and `target_error_type` `target_exception`, and a test reactor step "
                "publishes the same type as its own `error_type`. The core is halted, and the stop record says why."
            ),
            remediation=(
                "Read the stop record first: `frame` (function, address, file, line), `exception_type`, `fault_type` and "
                "`signal` say where the core stopped and what it took.",
                "Collect the evidence the diagnosis needs while the core is still halted: debug_symbol_value for the "
                "variables that matter, debug_dump_symbol_ihex for a buffer or a fault log in memory, and the firmware's "
                "own log.",
                "Once the evidence is in hand, end the session with debug_stop_session and bring the target back from reset "
                "with reset_target, or start a fresh session with debug_start_session, before the test runs again.",
            ),
            do_not=(
                "Do not call debug_continue to get past it. The core goes back into the handler or takes the same fault "
                "again, and the stop record that says where it happened is replaced.",
            ),
        ),
        "unexpected_breakpoint": ErrorRemedy(
            meaning=(
                "The target stopped at a breakpoint the session did not expect: one GDB holds that this session did not "
                "set or set and forgot, or a `BKPT` instruction or an assert in the firmware itself. A session reports it "
                "with `ok` true, `target_ok` false and `target_error_type` `unexpected_breakpoint`, and a test reactor "
                "step publishes the same type as its own `error_type`. The core is halted there."
            ),
            remediation=(
                "Read `frame` and `backend_breakpoint_id` in the stop record, and compare them with what "
                "debug_list_breakpoints reports.",
                "For a stale breakpoint, call debug_clear_breakpoints and set only the expected ones again with "
                "debug_set_breakpoint.",
                "For a `BKPT` or an assert in the firmware, collect the log and the memory evidence, then reset the target "
                "or restart the debug session.",
            ),
            do_not=(
                "Do not call debug_continue blindly. The target is halted where nobody planned it to stop, and resuming "
                "runs on from a state the test did not set up.",
            ),
        ),
        "debugger_error": ErrorRemedy(
            meaning=(
                "The debugger failed, and its output matched none of the failures this server classifies. The backend's "
                "own name for it travels in `backend_error_type`: `unknown_debugger_error` for a probe, flash or reset run, "
                "`gdb_error` for a GDB/MI command in a debug session. A debug session can also stop with `stop_reason` "
                "`debugger_error`, and a test reactor step publishes the same type as its own `error_type`."
            ),
            remediation=(
                "Read what the debugger printed: the log at `log_path`, and `programmer_output` where the result carries "
                "it, end with the debugger's own words for what went wrong.",
                "Call classify_last_error: it reads the last failure report back and names its classification and likely "
                "causes.",
                "Read `side_effect_status` and `target_state` before the next call that drives the board. A failure after "
                "the target was contacted leaves it where the debugger stopped.",
            ),
            do_not=(
                "Do not repeat the call unchanged before the output is read. An unclassified failure names no cause, and a "
                "repeat over a contacted target can add a second unknown effect to the first.",
            ),
        ),
        "unknown_debugger_error": ErrorRemedy(
            meaning=(
                "classify_last_error read back the last failure record and found no error type in it: the record named "
                "neither `error_type` nor `target_error_type` and did not fail its audit, and it still failed one of the "
                "checks every result is held to: `ok` not true, `target_ok` or `cleanup_ok` false, `cleanup_required` or "
                "`quarantined` true, a `lease_state` that is set and is neither `active` nor `released` (a missing or "
                "null one passes this check), `side_effect_status` `unknown` or `partial`, or `hardware_state` "
                "`unknown`. This name stands in for the missing type. It is not something a debugger reported, unlike "
                "the `backend_error_type` of the same name a `debugger_error` carries. `source_tool` names the call that "
                "wrote the record, and `summary` is that call's own sentence."
            ),
            remediation=(
                "Read `summary`, `source_tool` and `log_path` on this result: with no error type, they are what says "
                "what happened. While no other call has finished since, `get_last_report` returns the whole record, and "
                "the fields named above say which check it failed.",
                "If the record has `quarantined` or `cleanup_required` true, or a `lease_state` that is set and is neither "
                "`active` nor `released` (a missing or null one is no reason), call `hardware_lease_status` and settle "
                "what it holds before the next hardware call.",
                "If `side_effect_status` is `unknown` or `partial`, or `hardware_state` is `unknown`, treat the board's "
                "state as unknown until a later call confirms it, such as a `probe_target` that succeeds.",
            ),
            do_not=(
                "Do not report this as a debugger fault. The name stands for a missing error type, and the failing call's "
                "own words are in `summary` and `log_path`.",
                "Do not read this classification's own `ok: true` as the call having passed. It says the record was read "
                "back; the record itself is a failure.",
            ),
        ),
        "reset_failed": ErrorRemedy(
            meaning=(
                "A reset the debugger was asked for did not complete: the backend reported a reset failure, or the reset "
                "never printed its success marker. It is reset_target's own failure, or the reset after a flash: a "
                "flash_firmware result with `side_effect_status` `partial` wrote the image, and only the reset after it "
                "failed. A test reactor step publishes the same type as its own `error_type`."
            ),
            remediation=(
                "Read `side_effect_status`, `target_state` and `quarantined` first: they say whether the reset was "
                "attempted and whether the board is now held under an incident.",
                "Call probe_target to read the target back. Where the bench's `recovery.auto_recover` is `reset_halt` and "
                "the probe grants `allow_reset`, the automatic recovery runs first, drives the target into a defined "
                "halted state and reads it back, which ends the incident; elsewhere the incident is the operator's.",
                "Check what `likely_causes` names before the next reset: the reset line between the in-circuit debugger or "
                "programmer and the target, the target's power, and for OpenOCD the `reset_config` in `target_cfg`.",
            ),
            do_not=(
                "Do not repeat reset_target or flash_firmware to get past it before the state fields and probe_target "
                "have said where the target is. A second reset over an unconfirmed one adds a second unknown, and a "
                "reflash over a partial one writes the board blind.",
            ),
        ),
        "probe_discovery_failed": ErrorRemedy(
            meaning=(
                "Probe discovery could not run, so it says nothing about which probes are attached: the debugger's listing "
                "command failed or answered something that is not a probe listing, or the USB serial inventory a listing "
                "reads could not be read. Nothing was contacted."
            ),
            remediation=(
                "Read `summary` first, and `backend_error` or `programmer_output` where present: `discovered_by` says "
                "which listing ran, and these say what it answered.",
                "Fix what they name, the debugger install, the serial backend or a probe that USB does not see, and call "
                "debugger_probes_list again.",
            ),
            do_not=(
                "Do not set, change or remove `probe_id` on the strength of this result. The listing did not run, so an "
                "empty or partial answer is no evidence about the bench.",
            ),
        ),
        "output_write_failed": ErrorRemedy(
            meaning=(
                "debug_dump_symbol_ihex could not leave the Intel HEX file at `output_path`: its directory could not be "
                "prepared, the file could not be written, or the programmer confirmed the read and left no parseable Intel "
                "HEX behind. The failure is the file's. A test reactor step publishes the same type as its own "
                "`error_type`."
            ),
            remediation=(
                "Read `backend_error` where present: the file system's own reason, such as a missing or read-only "
                "directory, a path outside the workspace, or a full disk.",
                "Call debug_dump_symbol_ihex again with an `output_path` inside the workspace that this user can write.",
                "Read `target_contacted`: true means the bytes left the target and only the file is missing, and a debug "
                "session's dump read the target before writing too.",
            ),
            do_not=(
                "Do not reset or reflash the target over this. The read leaves the target as it found it, and the failure "
                "is the output file's.",
            ),
        ),
        "symbol_not_found": ErrorRemedy(
            meaning=(
                "The symbol passed `debug.allowed_symbols` and is absent from the symbol table of the ELF that describes "
                "the target: misspelled, removed by the compiler or the linker, or never part of this build. A test "
                "reactor step publishes the same type as its own `error_type`."
            ),
            remediation=(
                "Check the name against the firmware source and the linker map: it is matched as the linked identifier.",
                "If it is defined and missing from the ELF, the build dropped it: an unused object is removed by the "
                "linker's garbage collection and a static one can be folded away. Mark it `volatile` or "
                "`__attribute__((used))`, rebuild, and flash the new ELF with flash_firmware.",
            ),
            do_not=(
                "Do not add names to `debug.allowed_symbols` to get past this. The allowlist was passed, and widening it "
                "changes what may be read, not what is in the image.",
            ),
        ),
        "symbol_resolution_failed": ErrorRemedy(
            meaning=(
                "GDB found no usable address or size for the symbol: it answered something this server could not parse, "
                "or the ELF's symbol table has the name without a size, more than once, or could not be read at all. A "
                "test reactor step publishes the same type as its own `error_type`."
            ),
            remediation=(
                "Read `symbol_table_lookup` where present, and `summary`. `no_size` is a symbol the ELF lists without a "
                "size, which an assembly label without a `.size` directive is; `ambiguous` is a name defined more than "
                "once; `unreadable` is an ELF the server could not parse.",
                "Give the object a size and a single definition the toolchain records (a C object, or `.size` on an "
                "assembly label), rebuild, flash it with flash_firmware, and confirm it with debug_symbol_info before "
                "reading it.",
            ),
            do_not=(
                "Do not repeat the same read unchanged. The ELF and the GDB that answered are the same, so the answer is "
                "too.",
            ),
        ),
        "symbol_ambiguous": ErrorRemedy(
            meaning=(
                "The name matches more than one symbol in the ELF, typically a `static` object defined in several "
                "translation units, and GDB will not pick one. A test reactor step publishes the same type as its own "
                "`error_type`."
            ),
            remediation=(
                "Give the object a name that is unique in the image, then rebuild and flash it with flash_firmware.",
            ),
            do_not=(
                "Do not read an address by hand in place of the symbol. The value tools read only a name that resolves to "
                "one object, so the guess would skip the check that makes the read mean something.",
            ),
        ),
        "symbol_source_changed": ErrorRemedy(
            meaning=(
                "The ELF flashed through this service has changed on disk since it was flashed (its digest no longer "
                "matches, because it was rebuilt or replaced), or it can no longer be read, so its symbol table is not "
                "proven to describe the image on the target. Nothing was contacted. A test reactor step publishes the "
                "same type as its own `error_type`."
            ),
            remediation=(
                "Flash the current build with flash_firmware, so the image on the target and the ELF on disk are the same "
                "file again.",
                "Then call debug_symbol_info, debug_symbol_value or debug_dump_symbol_ihex again.",
            ),
            do_not=(
                "Do not read symbols out of the rebuilt ELF by hand with GDB. Its addresses describe a build that is not "
                "on the target.",
            ),
        ),
        "symbol_source_not_available": ErrorRemedy(
            meaning=(
                "No ELF has been flashed through this service, so no symbol table is known to describe the image on the "
                "target. The pyOCD and STM32CubeProgrammer backends answer symbol reads out of the ELF the last "
                "successful flash_firmware wrote, and there is none: no flash has succeeded in this session, the image was "
                "a .hex or a .bin, or the firmware was flashed outside Agentic HIL. Nothing was contacted. A test reactor "
                "step publishes the same type as its own `error_type`."
            ),
            remediation=(
                "Flash the ELF itself with flash_firmware: the `.elf` the build produced carries the symbols, and the "
                "flash records it.",
                "Then call debug_symbol_info, debug_symbol_value or debug_dump_symbol_ihex again.",
            ),
            do_not=(
                "Do not flash a .hex or a .bin to get symbols. Neither carries a symbol table, and the reads stay refused.",
            ),
        ),

        # Serial decoding and debug data
        "defmt_table_not_available": ErrorRemedy(
            meaning=(
                "com_session_start was asked for defmt: true, which needs a confirmed ELF. The server may have no "
                "confirmed ELF because nothing was flashed here, the last flash wrote a .hex or a .bin, or the flash "
                "was unconfirmed. A plan also refuses implicit selection when its probes have confirmed different ELFs. "
                "Nothing was opened and an open session kept the mode it had."
            ),
            remediation=(
                "If there is no confirmed ELF, flash the ELF the build produced with flash_firmware, then retry with defmt: true.",
                "If the plan's probes confirmed different ELFs, pass the ELF of the board behind this port as defmt "
                "with its image_path. It decodes with proven: false while different images are confirmed. To retry "
                "defmt: true, confirm the same ELF on every probe in the run.",
                "For a board flashed some other way, pass the ELF it runs as defmt with its image_path. The session "
                "decodes with proven: false when the server has no confirmed ELF.",
            ),
            do_not=(
                "Do not decode the line by hand or with another tool's table. Frames read against a table that does not "
                "describe the image on the board decode to the wrong messages.",
            ),
        ),
        "defmt_table_changed": ErrorRemedy(
            meaning=(
                "com_session_start was asked for defmt: true, and the ELF the last confirmed flash_firmware wrote is no "
                "longer the file on disk: it was rebuilt or replaced since (its digest no longer matches), or it no "
                "longer passes the artifact policy. Its table is not proven to describe the image on the board, so "
                "nothing was opened and an open session kept the mode it had."
            ),
            remediation=(
                "Flash the current build with flash_firmware, so the board and the ELF on disk are the same file again, "
                "then call com_session_start with defmt: true.",
                "If the board still runs the earlier build, name the ELF of that build as defmt with its image_path; the "
                "session decodes with it and says proven: false.",
            ),
            do_not=(
                "Do not name the rebuilt ELF for a board that was not flashed with it. Its table indexes another build's "
                "log statements.",
            ),
        ),
        "defmt_table_invalid": ErrorRemedy(
            meaning=(
                "The image named for a defmt table carries none this server can decode with. table_error says why: "
                "elf_unreadable (not an ELF, or a .hex or .bin), table_missing (no .defmt section: the firmware does not "
                "log with defmt, or was linked without -Tdefmt.x), table_invalid (the section is not what defmt writes) "
                "or version_unsupported (a defmt wire format other than versions 3 and 4). Nothing was opened, nothing "
                "was flashed, and an open session kept the mode it had."
            ),
            remediation=(
                "Name the ELF the firmware was linked into, built with defmt 0.3 or 1.x and linked with -Tdefmt.x, not a "
                ".hex or a .bin.",
                "Then call com_session_start, or flash_firmware with capture.defmt, again.",
            ),
            do_not=(
                "Do not read the line without defmt and match the bytes by hand. Without the table the frames are "
                "indexes and raw arguments, not messages.",
            ),
        ),
        "cleanup_failed": ErrorRemedy(
            meaning=(
                "A cleanup could not finish. In debug_stop_session it is the session's processes: GDB or the debug server "
                "could not be stopped (`cleanup_error`), the session stays `cleanup_required` with `hardware_state` "
                "unknown, and `halt_not_confirmed`, `breakpoints_removed_confirmed` and `detach_resume_guard_confirmed` "
                "say whether the target was proven halted, rid of the session's breakpoints and kept from resuming before "
                "that. In a test reactor run it is the run's teardown: "
                "`cleanup_errors` lists each device and action that failed, and `step_error_type` keeps the failure that "
                "came before it."
            ),
            remediation=(
                "Read `cleanup_error`, or each entry of `cleanup_errors`, with the log at `log_path`: they name what could "
                "not be stopped or closed.",
                "Where it is the debug session, call probe_target. The automatic recovery the bench's "
                "`recovery.auto_recover` allows runs first: it reaps leftover debugger processes and reads the target "
                "back, and a confirmed read ends the incident and the session with it.",
                "When `halt_not_confirmed` is false and `breakpoints_removed_confirmed` and `detach_resume_guard_confirmed` "
                "are true, debug_stop_session called once more repeats only the process cleanup and can finish it.",
                "An entry for a COM port or a CAN bus is that session's own teardown, which a probe read cannot speak for: "
                "the quarantine guidance on the result names what settles it. Where `recovery.auto_recover` is `off`, the "
                "incident is the operator's to end with `agentic-hil recover`.",
            ),
            do_not=(
                "Do not call debug_stop_session again while `halt_not_confirmed` is true or `breakpoints_removed_confirmed` "
                "or `detach_resume_guard_confirmed` is false. Over an unconfirmed target state a repeated stop repeats the "
                "first stop's answer and settles nothing.",
                "Do not start a new debug session over it. debug_start_session is refused as `session_already_active` "
                "until this one ends.",
            ),
        ),
        "halt_not_confirmed": ErrorRemedy(
            meaning=(
                "debug_stop_session cleaned up the session's processes and could not confirm that the target was halted "
                "before the session ended (`halt_not_confirmed` true). The session stays `cleanup_required` with "
                "`hardware_state` unknown: the core may be running whatever it ran when the connection went away."
            ),
            remediation=(
                "Call probe_target. The automatic recovery the bench's `recovery.auto_recover` allows runs first: it reaps "
                "any leftover debugger process and reads the target back through the probe, and a confirmed read ends the "
                "incident and the session with it; debug_get_session_status then reports it stopped.",
                "Where `recovery.auto_recover` is `off`, or the probe's `allow_probe` is closed, the incident is the "
                "operator's to end with `agentic-hil recover` after checking the board.",
            ),
            do_not=(
                "Do not call debug_stop_session again for this. A stop after an unconfirmed halt brings no new evidence: "
                "it repeats the answer the first stop gave, and the incident stays where it is.",
                "Do not start a new debug session to get a fresh halt. debug_start_session is refused as "
                "`session_already_active` until this one ends.",
            ),
        ),
        "breakpoints_not_removed": ErrorRemedy(
            meaning=(
                "debug_stop_session confirmed the halt and cleaned up the session's processes, and could not confirm that "
                "this session's breakpoints were taken off the target before the session ended "
                "(`breakpoints_removed_confirmed` false). pyOCD and ST-LINK_gdbserver are ended before GDB detaches, so "
                "GDB's detach cannot carry the removal there: the stop deletes the breakpoints and reads the backend's "
                "list back first, and that delete or read failed, or the list still held some. The session stays "
                "`cleanup_required` with `hardware_state` unknown: a breakpoint left on the target is a hardware "
                "comparator the next opener of the probe can meet."
            ),
            remediation=(
                "Read the session log at `log_path`: `breakpoint_removal` names the stage the removal stopped at, and "
                "`remaining_backend_breakpoints` the numbers GDB still listed.",
                "Call probe_target. The automatic recovery the bench's `recovery.auto_recover` allows runs first: it reaps "
                "any leftover debugger process and reads the target back through the probe, and a confirmed read ends the "
                "incident and the session with it; debug_get_session_status then reports it stopped.",
                "Where `recovery.auto_recover` is `off`, or the probe's `allow_probe` is closed, the incident is the "
                "operator's to end with `agentic-hil recover` after checking the board.",
            ),
            do_not=(
                "Do not call debug_stop_session again for this. A stop after an unconfirmed removal brings no new evidence: "
                "it repeats the answer the first stop gave, and the incident stays where it is.",
                "Do not start a new debug session to clear them. debug_start_session is refused as "
                "`session_already_active` until this one ends.",
            ),
        ),
        "detach_resume_not_confirmed": ErrorRemedy(
            meaning=(
                "debug_stop_session confirmed the halt and cleaned up the session's processes, and could not confirm the "
                "guard that keeps the backend from resuming the target when GDB detaches "
                "(`detach_resume_guard_confirmed` false). The session stays `cleanup_required` with `hardware_state` "
                "unknown: the target may have been resumed as the connection closed."
            ),
            remediation=(
                "Call probe_target. The automatic recovery the bench's `recovery.auto_recover` allows runs first: it reaps "
                "any leftover debugger process and reads the target back through the probe, and a confirmed read ends the "
                "incident and the session with it; debug_get_session_status then reports it stopped.",
                "Where `recovery.auto_recover` is `off`, or the probe's `allow_probe` is closed, the incident is the "
                "operator's to end with `agentic-hil recover` after checking the board.",
            ),
            do_not=(
                "Do not call debug_stop_session again for this. A stop after an unconfirmed detach brings no new evidence: "
                "it repeats the answer the first stop gave, and the incident stays where it is.",
                "Do not start a new debug session to get a fresh halt. debug_start_session is refused as "
                "`session_already_active` until this one ends.",
            ),
        ),

        # The debugger that is not a probe, in the two states it goes missing in
        "gdb_not_found": ErrorRemedy(
            meaning=(
                "The GDB this bench names could not be run. `debug.gdb_executable` holds a path or a program name, and "
                "what it names is not there: no file at that path, or no such program on PATH. A typed debug session is "
                "GDB, and so is the offline symbol read the ST-Link and pyOCD backends answer out of the flashed ELF, so "
                "both refuse here. This is resolved before a debug server is started, so nothing was spawned and nothing "
                "was said to the target: the board is exactly as the last call that did reach it left it."
            ),
            remediation=(
                "Read the value this is about. `project_config_describe` names the authoritative file and reports "
                "`debug.gdb_executable` as it stands; a toolchain that was upgraded, moved or uninstalled is the usual "
                "cause, and the file is still naming where it used to be.",
                "Correct it with one `project_config_set` call behind `allow_config_description_write`. "
                "`debug.gdb_executable` takes an absolute path to a GDB that speaks this target (`arm-none-eabi-gdb` for a "
                "Cortex-M part, `gdb-multiarch` otherwise), or the bare program name when it is on PATH. Which GDB a bench "
                "runs is the operator's, so report the change and get their word before making it.",
                "Restart the MCP server afterwards. The GDB in force was resolved and validated when the server loaded its "
                "configuration, and `debug` is not one of the sections `project_config_reload_description` re-reads, so "
                "the running server keeps the value it started with until it starts again.",
            ),
            do_not=(
                "Do not run `gdb`, `arm-none-eabi-gdb` or `gdb-multiarch` yourself to get the answer anyway. That goes around "
                "the policy this refusal comes from, takes the probe out from under this bench's coordination, and leaves "
                "the operator with no record of what ran.",
                "Do not point the key at a GDB inside the workspace. A configured executable has to live outside it, so a "
                "path within it is refused when the configuration loads and the bench stops starting at all.",
            ),
        ),
        f"gdb_not_found:{GDB_NOT_CONFIGURED_SCOPE}": ErrorRemedy(
            meaning=(
                "This bench has no GDB at all. The authoritative configuration leaves `debug.gdb_executable` unset, and "
                "none of `arm-none-eabi-gdb`, `gdb-multiarch` or `gdb` was on PATH when this server started, so the load "
                "recorded that there is none rather than refusing to start over a toolchain a project may not need. "
                "Nothing here is misconfigured and no path is wrong: there is nothing to run. A typed debug session is "
                "GDB, and so is the offline symbol read the ST-Link and pyOCD backends answer out of the flashed ELF, so "
                "both refuse until one exists. Nothing was spawned and nothing was said to the target."
            ),
            remediation=(
                "Install a GDB that speaks this target: `arm-none-eabi-gdb` for a Cortex-M part, `gdb-multiarch` "
                "otherwise. Either is found on PATH without the file naming it.",
                "If one is installed already but not on PATH, name it. `debug.gdb_executable` takes an absolute path and "
                "is one `project_config_set` call behind `allow_config_description_write`. Which GDB a bench runs is the "
                "operator's, so report what is missing and get their word before writing it.",
                "Restart the MCP server either way. The GDB a server uses is resolved and validated once, when it loads "
                "its configuration, and `debug` is not one of the sections `project_config_reload_description` re-reads, "
                "so a GDB installed or named under a running server reaches it at its next start.",
            ),
            do_not=(
                "Do not go hunting for a wrong path in the configuration. `debug.gdb_executable` names nothing here, and "
                "what the running server carries in its place is the record of that, not a path anybody wrote.",
                "Do not run `gdb`, `arm-none-eabi-gdb` or `gdb-multiarch` yourself to get the answer anyway. That goes around "
                "the policy this refusal comes from and leaves the operator with no record of what ran.",
                "Do not report the bench as unusable. A probe with no GDB behind it still flashes, resets and probes; what "
                "stops here is the typed debug session and the symbol reads, and saying which of them was needed is what "
                "lets the operator decide whether installing one is worth it.",
            ),
        ),
        f"gdb_not_found:{GDB_AUTODETECTED_MISSING_SCOPE}": ErrorRemedy(
            meaning=(
                "This bench named no GDB, and the one it found is gone. The authoritative configuration leaves "
                "`debug.gdb_executable` unset, so this server autodetected `arm-none-eabi-gdb`, `gdb-multiarch` or `gdb` on "
                "PATH when it loaded and pinned the one it found; that file has since been moved or removed, and the pinned "
                "path no longer resolves. `project_config_describe` reports the key unset, because unset is what it is, "
                "nothing in the configuration is wrong and no path in it is stale. A typed debug session is GDB, and so is "
                "the offline symbol read the ST-Link and pyOCD backends answer out of the flashed ELF, so both refuse until "
                "one exists again. Nothing was spawned and nothing was said to the target."
            ),
            remediation=(
                "Reinstall the GDB that went missing, or install another that speaks this target: `arm-none-eabi-gdb` for a "
                "Cortex-M part, `gdb-multiarch` otherwise. Either is found on PATH without the file naming it.",
                "If one is installed already but not on PATH, name it. `debug.gdb_executable` takes an absolute path and is "
                "one `project_config_set` call behind `allow_config_description_write`. Which GDB a bench runs is the "
                "operator's, so report what is missing and get their word before writing it.",
                "Restart the MCP server either way. The GDB a server uses is resolved and validated once, when it loads its "
                "configuration, and `debug` is not one of the sections `project_config_reload_description` re-reads, so a "
                "GDB reinstalled or named under a running server reaches it at its next start.",
            ),
            do_not=(
                "Do not correct a path in the configuration. `debug.gdb_executable` names nothing here; the path that went "
                "missing was autodetected, not written, so there is no wrong value to fix and nothing `project_config_set` "
                "would be repairing.",
                "Do not run `gdb`, `arm-none-eabi-gdb` or `gdb-multiarch` yourself to get the answer anyway. That goes around "
                "the policy this refusal comes from and leaves the operator with no record of what ran.",
                "Do not report the bench as unusable. A probe with no GDB behind it still flashes, resets and probes; what "
                "stops here is the typed debug session and the symbol reads.",
            ),
        ),

        # The one flag whose whole value is that it is never silently degraded

        # CAN interfaces, adapters and sessions
        CAN_INTERFACE_NOT_FOUND_ERROR: ErrorRemedy(
            meaning=(
                "The SocketCAN interface named by `can_buses.<name>.channel` does not exist on this host. The session was "
                "refused where the socket would have been bound, so no CAN controller was addressed and nothing was put on "
                "any bus: this is a refusal about the host's network configuration, not a quarantine. The usual cause is "
                "that the interface was never brought up, or that a USB adapter was re-enumerated and its `canN` name "
                "moved."
            ),
            remediation=(
                "Read `channel` on the result: that is the interface name that was looked for.",
                "List what the host actually has with `ip link show type can`. An adapter that is plugged in but unnamed "
                "there needs its driver loaded; one under a different `canN` number needs that number in the "
                "configuration, which `project_config_set` writes into `can_buses.<name>.channel`.",
                "Bring a real interface up with `sudo ip link set <dev> type can bitrate <bitrate>`, then `sudo ip link "
                "set <dev> up`. For a bench without hardware, `sudo modprobe vcan`, `sudo ip link add dev vcan0 type "
                "vcan`, then `sudo ip link set vcan0 up`.",
                "Retry the session afterwards. The bench was never blocked: `retry_safe` is true and no incident was "
                "opened.",
            ),
            do_not=(
                "Do not run `recover --confirm-safe-state` over this. There is nothing to recover: no lease was "
                "quarantined, and signing for a physical state nobody disturbed teaches the signature to mean nothing.",
                "Do not point the entry at whichever `canN` happens to be up. That is the wrong-bus mistake the channel "
                "name exists to prevent; confirm which interface belongs to this bench first.",
            ),
        ),
        CAN_INTERFACE_DOWN_ERROR: ErrorRemedy(
            meaning=(
                "The SocketCAN interface named by `can_buses.<name>.channel` is on this host and is administratively "
                "down. The kernel lets a raw CAN socket bind a down interface and then answers every receive and every "
                "send on it with ENETDOWN, so a session opened over one would carry nothing in either direction: the "
                "state was read before the socket was opened, so no controller was addressed and nothing was put on any "
                "bus. This is a refusal about the host's network configuration, not a quarantine, and it is deliberately "
                "not the same answer as an interface that is absent: this one is here, under the configured name, and "
                "one command away from carrying frames. The usual cause is that it was created and never brought up, or "
                "that it was taken down out of band and nothing brought it back."
            ),
            remediation=(
                "Bring it up: `sudo ip link set <dev> up`, where `<dev>` is the `channel` on the result. A real CAN "
                "controller needs its bitrate set first, with `sudo ip link set <dev> type can bitrate <bitrate>`; a "
                "`vcan` needs nothing but the one command.",
                "Confirm it is this bench's interface before bringing it up: `ip -details link show dev <dev>` reports "
                "the state and, for a real controller, the bitrate it is configured for, and `can_buses_list` reports "
                "what this bench has configured under which name.",
                "Retry the session afterwards. The bench was never blocked: `retry_safe` is true, no incident was "
                "opened, and the same entry opens on the running server as soon as the link is up, with no restart.",
            ),
            do_not=(
                "Do not run `recover --confirm-safe-state` over this. There is nothing to recover: no lease was "
                "quarantined, and signing for a physical state nobody disturbed teaches the signature to mean nothing.",
                "Do not start the session with `clear_rx_queue: false` to get past it. That is what used to report a "
                "started session over a link that carries nothing, and the receive queue is not what is wrong here.",
                "Do not move the entry to another interface that happens to be up. That is the wrong-bus mistake the "
                "channel name exists to prevent, and the interface this one names is the one this bench is wired to.",
            ),
        ),
        CAN_ADAPTER_LIBRARY_MISSING_ERROR: ErrorRemedy(
            meaning=(
                "The vendor library this CAN adapter is driven through is not installed on this host, so python-can "
                "refused before a driver object existed. Nothing was opened, no frame was sent, no bus state was read, "
                "and no controller ACKed anything: there was nothing for contact to happen through. This is a refusal "
                "about the host's software, in the same class as a missing toolchain, and the bench stays in service. "
                "For a `peak` bus the missing piece is the PCAN-Basic API, which is a separate vendor download from "
                "python-can and is not installed with `agentic-hil[can]`."
            ),
            remediation=(
                "Read `adapter` and `backend_error` on the result: they name which library was looked for and what the "
                "library layer said about it.",
                "For a `peak` bus, install the PCAN-Basic API from PEAK-System: the Windows device-driver setup ships "
                "`PCANBasic.dll`, Linux uses the `libpcanbasic` package, macOS the MacCAN `PCBUSB` library. Install it "
                "yourself as a deliberate host setup step; Agentic HIL names the dependency and never fetches it.",
                "For any other adapter, install the optional dependency that backend needs and confirm python-can can "
                "import it: `python -c \"import can; can.Bus(interface=...)\"` reports the same class of failure.",
                "`can_buses_list` reports every configured bus and its adapter, so which entry needs which library is "
                "readable before a session is started.",
                "Retry the session afterwards. The bench was never blocked: `retry_safe` is true and no incident was "
                "opened.",
            ),
            do_not=(
                "Do not run `recover --confirm-safe-state` over this. There is nothing to recover: no lease was "
                "quarantined, and signing for a physical state nobody disturbed teaches the signature to mean nothing.",
                "Do not switch the entry to another adapter to get past it. The adapter names the hardware that is "
                "attached, and a bus opened through the wrong backend is the wrong-bus mistake in a new spelling.",
            ),
        ),
        CAN_CHANNEL_NOT_AVAILABLE_ERROR: ErrorRemedy(
            meaning=(
                "The PCAN channel named by `can_buses.<name>.channel` is not a channel this driver has. "
                "`PCANBasic.Initialize` answered that the handle is invalid, so no channel was opened, nothing was put "
                "on the bus, and no controller ACKed: a channel the driver does not enumerate is the same provable "
                "innocence as a library that is not installed. The usual cause is that the dongle is unplugged, or that "
                "it re-enumerated onto a different `PCAN_USBBUSn` number than the configuration names."
            ),
            remediation=(
                "Read `channel` on the result: that is the channel name that was looked for. `available_channels`, when "
                "present, is what the driver actually enumerates right now.",
                "Check the adapter is attached and its driver is loaded. On Windows the PEAK tray tool lists attached "
                "channels; everywhere, `python -c \"import can; print(can.detect_available_configs([\'pcan\']))\"` asks "
                "python-can the same question this refusal asked.",
                "If the adapter is attached under a different number, put that number in the configuration: "
                "`project_config_set` writes it into `can_buses.<name>.channel`.",
                "Retry the session afterwards. The bench was never blocked: `retry_safe` is true and no incident was "
                "opened.",
            ),
            do_not=(
                "Do not run `recover --confirm-safe-state` over this. Nothing was quarantined and nothing on the bench "
                "moved; the channel was never opened.",
                "Do not point the entry at whichever channel happens to be attached. That is the wrong-bus mistake the "
                "channel name exists to prevent; confirm which adapter belongs to this bench first.",
            ),
        ),
        CAN_FD_REMOTE_FRAME_ERROR: ErrorRemedy(
            meaning=(
                "A remote frame was asked for on a bus configured `can_buses.<name>.fd: true`. Classic CAN's RTR bit, "
                "the one that marks a frame as a request rather than data, sits at the same position CAN FD's FDF bit "
                "occupies, and FDF is what tells a controller the frame is FD at all. A CAN FD controller therefore has "
                "no remote frame to send: the bit that used to mean one now means something else, and the ISO 11898-1 "
                "FD format carries no remote-frame encoding in its place. The request is refused before a frame is built "
                "out of it, rather than sent as whatever an FD frame with a stale RTR bit would come out as."
            ),
            remediation=(
                "Send this as a data frame instead. A device answering a request answers with data; if what you need is "
                "that answer, `rtr: false` with the expected reply's identifier and a normal `can_send` reads it once "
                "the device has put it on the bus.",
                "If a remote-frame poll is genuinely required against this device, declare a second `can_buses` entry "
                "for the same channel with `fd: false` and send the remote frame there: classic CAN still has RTR, and "
                "two entries keep the FD and classic intentions separately readable.",
                "`can_buses_list` reports `fd` for every configured bus, so which entries can carry a remote frame is "
                "readable before a plan is written.",
            ),
            do_not=(
                "Do not set `fd: false` on this bus just to get one remote frame out. Every frame after it reverts to "
                "classic CAN too, silently, until the entry is changed back.",
            ),
        ),
        CAN_CLASSIC_FRAME_TOO_LARGE_ERROR: ErrorRemedy(
            meaning=(
                "A payload longer than eight bytes was sent on a bus that is not configured `can_buses.<name>.fd: "
                "true`. Classic CAN's data field is eight bytes on every controller that speaks it; that is not a "
                "configured ceiling but the format itself, so `max_frame_data_bytes` being set higher (the schema used "
                "to allow up to 64 on a bus that never declared `fd: true`) could not have made this frame fit in one. "
                "The refusal is at the point a frame is actually built, which holds whatever `max_frame_data_bytes` a "
                "bus was loaded with before this guard existed."
            ),
            remediation=(
                "Send eight bytes or fewer on this bus.",
                "If this data belongs in one frame, set `can_buses.<name>.fd: true` (through `project_config_set`, or "
                "by asking the operator) on a bus whose adapter and controller actually support CAN FD, which turns on "
                "the sixteen lengths up to 64 bytes a single frame can carry.",
                "If the bus genuinely cannot be FD, split the payload across multiple classic frames at whatever "
                "protocol sits above raw CAN on this bus: that framing decision belongs above this server, which moves "
                "exactly the bytes it is given in each `can_send`.",
                "`can_buses_list` reports `fd` for every configured bus, so which entries can carry more than eight "
                "bytes is readable before a plan is written.",
            ),
            do_not=(
                "Do not raise `max_frame_data_bytes` to make this go away on a bus that is not `fd: true`. The schema "
                "holds it to eight there for exactly this reason, and even a hand-edited file that got past it would "
                "not change what a classic controller can put in one frame.",
            ),
        ),
        CAN_FD_FRAME_LENGTH_INVALID_ERROR: ErrorRemedy(
            meaning=(
                "A payload was sent on an `fd: true` bus whose length is not one CAN FD's DLC field can encode. The DLC "
                "nibble has sixteen codes: 0 through 8 count bytes one for one, and the remaining seven jump to 12, 16, "
                "20, 24, 32, 48 and 64, so a length between two of those, nine bytes or thirty for instance, names no "
                "code at all. Nothing here rounds a payload up and pads it to the nearest legal length on a caller's "
                "behalf: padding sent silently is data on the wire the caller never asked for, so a length outside the "
                "set is refused instead of adjusted."
            ),
            remediation=(
                "Send exactly one of the sixteen lengths CAN FD encodes: 0, 1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, "
                "48 or 64 bytes: the result's `allowed_lengths` carries the same list.",
                "If the device accepts padded data, pad the payload to the next allowed length yourself before calling "
                "`can_send`, so the padding is on record in what was asked for rather than an adjustment made for you.",
                "`bytes_requested` on the result is the length that was refused, for checking against whatever produced "
                "it.",
            ),
            do_not=(
                "Do not raise `max_frame_data_bytes` in response to this. A length between two DLC codes is illegal at "
                "any ceiling; the fix is the length sent, not the bound it is checked against.",
            ),
        ),
        LISTEN_ONLY_UNSUPPORTED_ERROR: ErrorRemedy(
            meaning=(
                "`can_buses.<name>.listen_only: true` is configured and this adapter cannot be held to it, so the session "
                "was refused before the bus was touched. The flag is not a preference: it is the claim that observing this "
                "bus sends nothing, and a controller outside listen-only sends dominant ACK bits that decide whether a "
                "sender considers its frame delivered. A downgrade to listening anyway is the defect this refusal exists "
                "to prevent."
            ),
            remediation=(
                "Read `link_state` on the result. It says what was found, not only that something was wrong.",
                "If the bus really must not be disturbed, put the interface into listen-only outside Agentic HIL and start "
                "the session again. On SocketCAN that is `sudo ip link set <dev> down`, then `sudo ip link set <dev> type "
                "can bitrate <bitrate> listen-only on`, then `sudo ip link set <dev> up`.",
                "If the bus may be ACKed (a bench nobody else is driving, a rig where this is the only participant), set "
                "`listen_only: false` on that entry. That is an honest configuration, and the refusal goes away because "
                "nothing is being claimed any more.",
                "`can_buses_list` reports `listen_only` and `listen_only_enforcement` for every configured bus, so which "
                "adapter can back the claim, and on what evidence, is readable before a session is started.",
            ),
            do_not=(
                "Do not treat this as a reason to drop the flag and carry on reading. The reading would be the one the "
                "flag was there to prevent, and nothing downstream would say the bus had been ACKed.",
                "Do not reach past Agentic HIL to `candump` or a python-can script to get the read anyway. The controller "
                "mode is the same for them; what changes is only that no report says so.",
            ),
        ),
        f"{LISTEN_ONLY_UNSUPPORTED_ERROR}:socketcan": ErrorRemedy(
            meaning=(
                "SocketCAN's listen-only is a control mode on the kernel's CAN device, set when the interface is "
                "configured and owned by the netdev, not by the socket this process opens. python-can's SocketCAN backend "
                "accepts a `listen_only` keyword and discards it, so there is nothing here that could apply the mode. It "
                "is read instead, and this interface is not in it, or its control mode could not be read at all, which is "
                "the same refusal, because the flag exists to be a proof."
            ),
            remediation=(
                "Read `link_state` on the result: it separates `up without listen-only` from `could not be read`, and "
                "those have different fixes.",
                "To put a real CAN interface into listen-only: `sudo ip link set <dev> down`, then `sudo ip link set <dev> "
                "type can bitrate <bitrate> listen-only on`, then `sudo ip link set <dev> up`. Confirm with `ip -details "
                "link show dev <dev>`, which prints `<LISTEN-ONLY>`.",
                "If `link_state` says the control mode could not be read, install iproute2. Agentic HIL reads `ip` from "
                "/sbin, /usr/sbin, /bin or /usr/bin and deliberately not from PATH, because a proof read from a "
                "PATH-resolved binary is not a proof.",
                "A `vcan` interface has no CAN controller and therefore no listen-only mode; there is also no physical bus "
                "to disturb. Set `listen_only: false` there, and let the flag mean something only where a real controller "
                "can back it.",
            ),
            do_not=(
                "Do not bring the interface up listen-only from inside a test run. The mode holds for everything on that "
                "netdev, and an interface reconfigured mid-run is itself a change to the bus, which is what was being "
                "avoided.",
            ),
        ),
        LISTEN_ONLY_UNCONFIRMED_ERROR: ErrorRemedy(
            meaning=(
                "`listen_only: true` was requested, the adapter was asked for it, and it did not confirm the mode. The "
                "adapter was closed again, so the exposure is the open rather than a whole session, but it was on the bus "
                "for that long, and this result says so instead of implying otherwise. An unconfirmed listen-only is "
                "treated as no listen-only, because the value of the flag is the proof and not the request."
            ),
            remediation=(
                "Read `driver_state` on the result: it names what came back, which is what has to change.",
                "Check that the adapter has a listen-only mode at all. Not every CAN interface does; one that does not "
                "cannot be made to, and such a bus has to be observed with different hardware.",
                "`can_buses_list` reports `listen_only_enforcement` per adapter: what evidence would back the claim "
                "there.",
                "If the bus may be ACKed, set `listen_only: false` on that entry rather than leaving a claim nothing "
                "supports.",
            ),
            do_not=(
                "Do not retry in the hope of a different answer, and do not read the bus with `listen_only` removed while "
                "still calling the reading passive. The frames would arrive either way; what would be lost is that the "
                "reading ACKed them.",
            ),
        ),
        f"{LISTEN_ONLY_UNCONFIRMED_ERROR}:peak": ErrorRemedy(
            meaning=(
                "PCAN expresses listen-only as `PCAN_LISTEN_ONLY`, which python-can sets through `BusState.PASSIVE` and "
                "not through any `listen_only` argument. Agentic HIL sets it, re-asserts it once the channel is "
                "initialized (python-can applies it before `PCANBasic.Initialize` and discards the `SetValue` return "
                "code, so the constructor's request alone proves nothing), and then reads the parameter back. This channel "
                "did not read back as listen-only, so it was closed."
            ),
            remediation=(
                "Read `driver_state`. `reports PCAN_LISTEN_ONLY off` is the driver answering; anything about the parameter "
                "not being readable means the measurement failed rather than the mode.",
                "Confirm the PCAN hardware supports listen-only. PCAN-USB and PCAN-USB FD do; some OEM and older channels "
                "report the parameter as unsupported, and those cannot observe a bus without ACKing.",
                "Check that the PCANBasic driver and python-can are current (`python -m pip install --upgrade "
                "\"agentic-hil[can]\"`), since both the mode and the read-back go through PCANBasic.",
                "If the bench may be ACKed, set `listen_only: false` on that entry. Nothing else about the session "
                "changes.",
            ),
            do_not=(
                "Do not work around this by dropping `listen_only` and reading anyway on a bus carrying somebody else's "
                "traffic: a vehicle, a rig, hardware that is not yours. That is the exact case the flag is for.",
            ),
        ),
        f"{LISTEN_ONLY_UNCONFIRMED_ERROR}:process": ErrorRemedy(
            meaning=(
                "The CAN process bridge was sent `listen_only: true` in its `open` request and its response did not "
                "confirm the mode. A bridge is code this project did not write, so being told is not evidence: the "
                "confirmation has to come back, or the claim is unbacked and the session is refused."
            ),
            remediation=(
                "Make the bridge answer `\"listen_only\": true` in its `open` result once it has actually put its "
                "controller into listen-only. That field is what turns a forwarded request into a confirmation. The bridge "
                "protocol version does not change, and a bridge that is never asked for the mode is unaffected.",
                "If the bridge cannot provide listen-only on its hardware, it should return an error from `open` rather "
                "than a success without the field: the refusal then names the bridge's own reason instead of this one.",
                "If the bus may be ACKed, set `listen_only: false` on that entry; the request stops carrying the flag and "
                "the bridge is not asked to confirm anything.",
            ),
            do_not=(
                "Do not answer `listen_only: true` unconditionally to clear the refusal. That reintroduces the defect one "
                "process further out, where nothing in this repository can see it.",
            ),
        ),
        LISTEN_ONLY_MODE_ERROR: ErrorRemedy(
            meaning=(
                "A transmit was asked for on a CAN bus configured `can_buses.<name>.listen_only: true`, and was refused "
                "before the frame reached any driver. `listen_only` is a bus-level claim (that observing this bus sends "
                "nothing), and a controller held to it emits no dominant bit, so the frame could not have left it. This is "
                "not a permission: `permissions.allow_write` is never consulted, because a bus is not made "
                "transmit-capable by granting a permission on it. The refusal is the same on every adapter and through "
                "every route (the direct tool, a test plan's `can_send` step, a broker participant) because the flag "
                "describes the medium rather than the caller."
            ),
            remediation=(
                "If this bench really must not be disturbed, the send is the thing that is wrong. Drop it, or read the "
                "bus instead: `can_read` is what a `listen_only` bus is for.",
                "If some traffic must be transmitted and some observed, declare a second `can_buses` entry for the "
                "transmitting side (its own name, `listen_only: false`) and send on that one. Two entries make the two "
                "intentions separately readable, which one entry with a flag flipped mid-run never does.",
                "If the bus may be transmitted on after all, set `listen_only: false` on that entry. That is an honest "
                "configuration and the refusal goes away, because nothing is being claimed any more.",
                "`can_buses_list` reports `listen_only` and `listen_only_enforcement` for every configured bus, so which "
                "buses will refuse a transmit is readable before anything is started.",
            ),
            do_not=(
                "Do not grant `permissions.allow_write` in the hope of clearing this. The mode is settled first and the "
                "permission is never read; adding it only widens what the config allows without changing this answer.",
                "Do not flip `listen_only: false` on a bus carrying somebody else's traffic (a vehicle, a rig, hardware "
                "that is not yours) merely to get one frame out. That is the exact case the flag is for, and the "
                "controller would begin ACKing every frame on the medium, not only the one being sent.",
                "Do not reach past Agentic HIL to a python-can script or `cansend` to transmit anyway. On PEAK, "
                "python-can's `send()` does not consult the bus state at all: it hands the frame to `PCANBasic.Write` and "
                "reports success for queue acceptance, so a script would answer `sent` and tell you nothing about the "
                "wire.",
            ),
        ),
        "bridge_process_reap_failed": ErrorRemedy(
            meaning=(
                "Found under `cleanup_error` of a `can_session_start` refusal, never on its own. A CAN process bridge "
                "failed its open, this server ended the bridge's process tree, and it could not confirm that the process "
                "was gone: ending it raised, or the threads reading its output were still alive afterwards. A bridge that "
                "may still be running may still hold the adapter's channel, so the session stays registered with "
                "`cleanup_required: true` and keeps the bus."
            ),
            remediation=(
                "Read `backend_error` inside `cleanup_error`: it is the error ending the process raised, or the note that "
                "its output threads outlived it. A `close_response` beside it means the bridge did not confirm a safe "
                "state either.",
                "Look on this machine for the process the refusal's `command` started. While it runs it may still have "
                "the channel open, and the bus is not free until it has gone.",
                "The next `can_session_start` on this bus tears the registered session down first and retries the "
                "cleanup, and answers `can_adapter_close_failed` if that teardown fails too. When this refusal reports "
                "`quarantined: true`, that teardown fails on the lease whatever the bridge does, and the way out is the "
                "sign-off described under `resource_quarantined`.",
            ),
            do_not=(
                "Do not end processes by name to clear this. `command` names the bridge this session started, and a "
                "loose match may be another session's bridge or another program.",
                "Do not open the channel from another program while this session is registered: the bridge may still be "
                "driving it.",
            ),
        ),
        "bridge_safe_state_unconfirmed": ErrorRemedy(
            meaning=(
                "Found under `cleanup_error` of a `can_session_start` refusal, and in words as the `backend_error` of "
                "`can_adapter_close_failed`. A CAN process bridge was asked to put its controller in a safe state and "
                "close, never confirmed that it had, and this server then ended its process anyway. Only the bridge can "
                "confirm a safe state, so once its process has ended there is nothing left to confirm it with: the "
                "unconfirmed close is recorded under `cleanup_reasons`, and the bus is given back."
            ),
            remediation=(
                "Read `close_response`, the bridge's answer to the close: `can_adapter_timeout` means it did not answer "
                "in time, `can_adapter_process_exited` that it was already gone, `can_adapter_close_interrupted` that "
                "sending the close raised, and an answer without `safe_state_confirmed: true` that it replied without "
                "confirming.",
                "`safe_state_confirmed` stays false for that session. The `can_session_stop` or `can_session_start` "
                "that met the ended process answers `can_adapter_close_failed` once, ends the session and gives the bus "
                "back; the next `can_session_start` opens a fresh bridge.",
                "Check the bench by hand (the controller off the bus, the target in a known state) before that "
                "`can_session_start` puts the bus back to work.",
            ),
            do_not=(
                "Do not make a bridge answer `safe_state_confirmed: true` without having put its controller in a safe "
                "state. That field is the only evidence this server has about the bus.",
                "Do not take the next session's frames as a continuation of the old one. What the ended bridge last did "
                "on the bus is unknown.",
            ),
        ),
        "can_adapter_close_failed": ErrorRemedy(
            meaning=(
                "A CAN session could not be closed. `can_session_stop` was closing it, or `can_session_start` was "
                "replacing a session still registered on the bus or closing the one a failed receive-queue clear left. "
                "Either the adapter's close raised and the session stays registered on this server for a cleanup retry, "
                "or the adapter closed and the lease on the bus would not release, or a process bridge ended without "
                "confirming its close, which is final: then the summary says so, the session is ended and the bus given "
                "back, and the unconfirmed close is recorded under `cleanup_reasons`."
            ),
            remediation=(
                "Read `backend_error`. Present, it is what the adapter's close raised; absent, the adapter closed and the "
                "lease would not release, which `cleanup_reasons` and `quarantine_id` explain.",
                "On a direct adapter (`socketcan`, `peak`) whose close raised, `can_session_stop` called again runs the "
                "driver's shutdown again, and a shutdown that completes ends the session and frees the bus.",
                "A process bridge that ended without confirming a safe state cannot confirm it afterwards, so this is "
                "answered once: the bus is already given back. Check the bench by hand, then `can_session_start` opens "
                "a fresh bridge.",
                "Whenever the lease is quarantined, `quarantine_id` names the incident and `resource_quarantined` names "
                "the sign-off.",
                "`can_buses_list` shows the session still registered on the bus, with its `adapter_status`.",
            ),
            do_not=(
                "Do not call `can_session_stop` or `can_session_start` over and over while the driver's shutdown keeps "
                "raising. Each call retries the same close; fix what `backend_error` names first.",
                "Do not open the adapter or its channel from another program while the session is registered: an adapter "
                "whose close failed may still have the channel open.",
            ),
        ),
        "can_adapter_close_interrupted": ErrorRemedy(
            meaning=(
                "Found as the `close_response` under a `cleanup_error`, never on its own. Sending the close request to a "
                "CAN process bridge raised or was interrupted before the bridge answered, so whether the bridge put its "
                "controller in a safe state is unknown, and this server went on to end its process."
            ),
            remediation=(
                "Read the `cleanup_error` this sits in. Its type, `bridge_safe_state_unconfirmed` or "
                "`bridge_process_reap_failed`, says what became of the process, and that entry says what to do next.",
                "`stderr_tail`, when present, is the bridge's last output before the interrupt and may show what it was "
                "doing with the controller.",
            ),
            do_not=(
                "Do not take an interrupted close for a close that never started. The request may have reached the "
                "bridge, and the bridge may have acted on part of it.",
            ),
        ),
        "can_adapter_invalid_request": ErrorRemedy(
            meaning=(
                "A request to the CAN process bridge (`open`, `send`, `read` or `close`) could not be serialized or "
                "written to the bridge's stdin. A value that cannot be written as JSON stops it before the write; a write "
                "or flush that fails on the pipe can stop it partway, so the bridge may have received part of the "
                "request."
            ),
            remediation=(
                "Read `stderr_tail`: a bridge that crashed or closed its input usually says why in its last lines, and "
                "that is the cause to fix.",
                "The refusal carries `side_effect_status: unknown` because the write may have stopped partway, and on a "
                "send part of the frame request may have reached the bridge. On a send or read the lease is then "
                "quarantined, so the next call on this bus answers `resource_quarantined`.",
                "`can_session_stop` then answers `can_adapter_close_failed`, because a quarantined lease does not "
                "release; check the bench and follow the sign-off under `resource_quarantined`.",
            ),
            do_not=(
                "Do not resend on the assumption that the bridge received none of it. Part of the request may have "
                "reached it.",
            ),
        ),
        "can_adapter_not_found": ErrorRemedy(
            meaning=(
                "The CAN bus is configured `adapter: process`, and the bridge it names is not a file at the resolved "
                "path: nothing is there, or the path is a directory or a dangling link. No process was started."
            ),
            remediation=(
                "Check `can_buses.<id>.executable`. A relative path is resolved against the workspace root "
                "(`workspace_root`), not against the directory the server was started from.",
                "Fix the path, or put the bridge where it points, then call `can_session_start` again.",
            ),
            do_not=(
                "Do not point `executable` at a program without checking that it is the bridge for this adapter: "
                "whatever it names is started and spoken to as one.",
            ),
        ),
        "can_adapter_open_failed": ErrorRemedy(
            meaning=(
                "The CAN adapter would not open. For a direct adapter the python-can bus constructor raised; for a "
                "process bridge, the bridge answered its `open` with this refusal."
            ),
            remediation=(
                "Read `backend_error`, the driver's or the bridge's own reason: a missing device, a busy channel, a bus "
                "parameter the adapter rejected.",
                "Match it against `likely_causes`. If another program holds the adapter (a vendor tool, another server, a "
                "script), close that program first; most drivers hand out one handle per channel.",
                "Once the cause is fixed, call `can_session_start` again. When the refusal also carries `cleanup_error`, "
                "the bridge would not close either and stays registered, and the entry for that type comes first.",
            ),
            do_not=(
                "Do not open the channel from a python-can script to see whether it works while a start is pending. The "
                "next start then fails on the handle that script holds.",
            ),
        ),
        "can_adapter_process_exited": ErrorRemedy(
            meaning=(
                "The CAN process bridge was not running when this server came to write a request to it, so that request "
                "was not written: the bridge exited or was killed, during its own `open` or after it, or this session "
                "had already ended it. What it last did on the bus before it went is unknown."
            ),
            remediation=(
                "Read `stderr_tail`: the bridge's last output usually says why it exited, an exception, a driver error or "
                "a device that went away.",
                "A bridge that has exited cannot confirm a safe state any more, so `can_session_stop` answers "
                "`can_adapter_close_failed` once, records the unconfirmed close and gives the bus back.",
                "Fix what made it exit and check the bench by hand, then `can_session_start` opens a fresh bridge.",
            ),
            do_not=(
                "Do not start the bridge by hand to take the bus back. Until `can_session_stop` ends the session this "
                "server still holds the bus for it, and a bridge on the channel outside a session is outside every "
                "record.",
            ),
        ),
        "can_adapter_process_start_failed": ErrorRemedy(
            meaning=(
                "The CAN process bridge configured for this bus is a file, and the operating system would not start it. "
                "Nothing ran, so the bus was not touched."
            ),
            remediation=(
                "Read `backend_error`: a permission error means the file may not be executed, an exec-format error that "
                "the system does not know how to run it, and a missing file usually means its interpreter is missing.",
                "A `.py` bridge is run with this server's own Python interpreter and needs no executable bit. Any other "
                "file is run directly, and needs the executable bit and, for a script, an interpreter line.",
                "It is started in its own directory, the one holding `can_buses.<id>.executable`; check that the "
                "directory still exists and this account may enter it.",
            ),
            do_not=(
                "Do not wrap the bridge in a shell command line to get it started. `executable` is one file path, and "
                "nothing in it is handed to a shell.",
            ),
        ),
        "can_adapter_timeout": ErrorRemedy(
            meaning=(
                "The CAN process bridge did not answer a request in the time it was given. The request had been written, "
                "so whether the bridge acted on it is unknown, and on a send whether the frame reached the bus is unknown "
                "too."
            ),
            remediation=(
                "Read `side_effect_status`: `unknown` means the bridge had the request and did not say what it did, so on "
                "a send the frame may be on the bus.",
                "`stderr_tail` holds the bridge's last output, often where it is blocked: its driver, a full transmit "
                "queue, a controller in bus-off.",
                "On a send or read the lease is quarantined, so the next call on this bus answers `resource_quarantined`; "
                "check the bus from the target's side and follow that entry.",
                "If the bridge is only slow to open or to send, raise `can_buses.<id>.timeout_s`, the time those requests "
                "are given; a read is given the shorter of its own wait and that time, plus a second, and a close one second.",
            ),
            do_not=(
                "Do not send the frame again to find out whether the first one went out. A duplicate stimulus on a live "
                "bus is the outcome the unknown status exists to prevent.",
            ),
        ),
        "can_backend_not_available": ErrorRemedy(
            meaning=(
                "python-can could not be imported by the interpreter running this server, so a direct adapter "
                "(`socketcan` or `peak`) cannot be opened. A `process` bridge is a separate program that imports what it "
                "needs itself, so this server needs python-can only for a direct adapter."
            ),
            remediation=(
                "Read `backend_error`: `ModuleNotFoundError` means python-can was removed from that environment after "
                "the install, since every Agentic HIL installation carries it, and any other import error means it is "
                "installed and fails while loading, often on a vendor library.",
                "Reinstall `agentic-hil[can]` into the environment the MCP server runs from, with that environment's own "
                "Python, then call `can_session_start` again; restart the server if the import still fails.",
            ),
            do_not=(
                "Do not install python-can into a different Python than the one the MCP client starts. The install looks "
                "done and the server keeps failing the same way.",
            ),
        ),

        # Shared CAN brokers and participants
        "can_broker_authentication_failed": ErrorRemedy(
            meaning=(
                "The broker for this shared CAN bus refused this client's authentication key. The broker writes its key "
                "beside its descriptor in the lock directory and every participant reads it from there, so a refusal "
                "means the key this client read is not the one the broker holds: the broker was replaced between the "
                "two reads, or the file changed after the broker wrote it."
            ),
            remediation=(
                "Read `backend_error`, the connection library's own reason. `retry_safe` is false, so the attach was not "
                "retried.",
                "Call `can_session_start` once more: it reads the descriptor and the key afresh, which settles a broker "
                "that was replaced between the two reads.",
                "If it repeats, stop every participant on the bus with `can_session_stop` so the broker exits; the next "
                "start begins a broker with a new key.",
            ),
            do_not=(
                "Do not copy, edit or replace the key file to make the two agree. The key is how the broker tells its "
                "participants from any other local process.",
            ),
        ),
        "can_broker_counter_mismatch": ErrorRemedy(
            meaning=(
                "The broker's connection counter had moved on since this client read the broker descriptor: another "
                "participant attached in between. The client retries this a fixed number of times and then until its "
                "start deadline, so reaching the caller means it was already retried until the deadline with attaches "
                "landing all along."
            ),
            remediation=(
                "Compare `broker_counter` with `client_counter`: a gap means attaches landed between this client's read "
                "of the descriptor and its own attach.",
                "`retry_safe` is true, and the attach was already retried until the deadline; call `can_session_start` "
                "again once the other participants' starts have settled.",
            ),
            do_not=(
                "Do not start participants on this bus in a tight loop from several runs at once. Every attach moves the "
                "counter the others are waiting on.",
            ),
        ),
        "can_broker_disconnected": ErrorRemedy(
            meaning=(
                "The connection between this participant and the broker for this shared CAN bus ended in the middle of a "
                "request: the broker process has exited, or it closed this participant's connection. It is a connection "
                "failure and nothing else; no audit record failed, because the trail is not written through that pipe."
            ),
            remediation=(
                "Read `backend_error`, the pipe's own error, and `side_effect_status`: `unknown` on `can_send` means the "
                "request may have reached the broker before it ended, so the frame may be on the bus; `not_started` on "
                "`can_read` means the read put nothing on the bus.",
                "After an unknown send the lease is quarantined, so the next call on this participant answers "
                "`resource_quarantined`; check the bus from the target's side and follow that entry.",
                "This session puts no further request to the broker: until it is stopped, a later `can_send` or "
                "`can_read` on it answers this failure, or `resource_quarantined` after an unknown send. Stop it with "
                "`can_session_stop` and start it again with `can_session_start`, which starts a fresh broker when the old "
                "one has exited.",
            ),
            do_not=(
                "Do not send the frame again to find out whether the first one went out. A duplicate stimulus on a live "
                "bus is the outcome the unknown status exists to prevent.",
            ),
        ),
        "can_broker_invalid_message": ErrorRemedy(
            meaning=(
                "The broker for this shared CAN bus and this client could not read each other: the broker received a "
                "message it cannot parse, or it answered the attach, a send or a read with something that is not an "
                "answer. Both ends are code from this package, so this is a fault in the broker connection rather than "
                "on the bus."
            ),
            remediation=(
                "Read `summary`: it says which end could not read the other.",
                "On `can_send`, `side_effect_status` is `unknown`: the broker had the request, so the frame may be on the "
                "bus, and the lease is quarantined. On `can_read` it is `not_started`. Either way this session puts no "
                "further request to the broker until it is stopped.",
                "The broker keeps running while any participant is attached, so it is replaced only after every "
                "participant has detached and it exits; stop the others with `can_session_stop`, then call "
                "`can_session_start` again.",
            ),
            do_not=(
                "Do not end the broker process by hand while participants are attached. Each of them loses its run with "
                "no incident on record.",
            ),
        ),
        "can_broker_not_bus_owner": ErrorRemedy(
            meaning=(
                "The broker named by the descriptor for this shared CAN bus does not hold the bus lock it claims to own, "
                "so the client would not talk to it. Either the lock is free and the descriptor is left over from a "
                "broker that ended without cleaning up, or the lock is held with no holder record, or it is held by a "
                "different owner than the descriptor names."
            ),
            remediation=(
                "Read `bus_lock_held`: false means the bus lock is free and the descriptor is stale, which a start that "
                "may launch a broker clears away by itself; true means a process holds the lock.",
                "`bus_lock_holder`, when present, names the owner, process and host holding the lock, and "
                "`claimed_broker_pid` the process the descriptor names. The bus lock is the same one a single-owner "
                "`can_session_start` takes, so the holder may be a session opened without a participant, or another "
                "server.",
                "Stop that holder's session with `can_session_stop` where it runs, then call `can_session_start` again. "
                "With the lock held and no holder named, `retry_safe` was true and the attach was already retried until "
                "its deadline, so the holder never identified itself.",
            ),
            do_not=(
                "Do not delete the descriptor, the lock or the holder record by hand. A held lock belongs to a live "
                "process, and taking its files away lets a second owner onto the same bus.",
            ),
        ),
        "can_broker_protocol_mismatch": ErrorRemedy(
            meaning=(
                "The broker running for this shared CAN bus and this client speak a different version of the broker "
                "protocol, so they cannot be attached. Usually one server was upgraded while a broker started by an "
                "older one still serves its participants."
            ),
            remediation=(
                "Compare `broker_protocol_digest` with `client_protocol_digest` and the protocol versions beside them: "
                "the client's are this server's, and the broker was started by a server on another release.",
                "Let the old broker exit: stop the participants attached to it with `can_session_stop` in the servers "
                "that started them, or restart those servers, then call `can_session_start` again so a broker of this "
                "release starts.",
            ),
            do_not=(
                "Do not downgrade this server to match the old broker. The next fresh broker would mismatch the other "
                "way, and both servers would be on a release nobody chose.",
            ),
        ),
        "can_broker_stopping": ErrorRemedy(
            meaning=(
                "The broker for this shared CAN bus was shutting down when the attach reached it, because its last "
                "participant had just detached, and it accepts no new participant. The client retries until its start "
                "deadline, expecting to find the old broker gone and a fresh broker started, so reaching the caller "
                "means the old broker's shutdown outlasted that deadline."
            ),
            remediation=(
                "`retry_safe` is true and the attach was retried until the start deadline: the old broker was still "
                "shutting down for that whole time.",
                "Call `can_session_start` again; once the old broker has exited, a fresh broker is started for the bus.",
            ),
            do_not=(
                "Do not end the stopping broker by hand. It is closing the adapter, and cutting that short leaves the "
                "bus in whatever state the close had reached.",
            ),
        ),
        "can_broker_timeout": ErrorRemedy(
            meaning=(
                "The broker for this shared CAN bus did not answer a request of this participant within the client's "
                "request timeout of 30 seconds. The request had been written, so whether the broker acted on it is "
                "unknown, and on a send whether the frame reached the bus is unknown too. A late answer would be read as "
                "the answer to the next request, so this session puts no further request to the broker."
            ),
            remediation=(
                "Read `side_effect_status`: `unknown` on `can_send` means the frame may be on the bus and the lease is "
                "quarantined, so the next call on this participant answers `resource_quarantined`; `not_started` on "
                "`can_read` means the read put nothing on the bus.",
                "Until the session is stopped, a later `can_send` or `can_read` on it answers this failure, or "
                "`resource_quarantined` after an unknown send. Stop it with `can_session_stop` and start it again with "
                "`can_session_start`.",
                "A read waits in the broker for the shorter of its `wait_timeout_s`, `can_buses.<id>.timeout_s` and 60 "
                "seconds, so a read asked to wait 30 seconds or longer can outlast the client; keep the wait shorter.",
            ),
            do_not=(
                "Do not send the frame again to find out whether the first one went out. A duplicate stimulus on a live "
                "bus is the outcome the unknown status exists to prevent.",
            ),
        ),
        "can_broker_unavailable": ErrorRemedy(
            meaning=(
                "No broker for this shared CAN bus could be reached or started in time. The client retries every outcome "
                "that is safe to retry until its start deadline, so this refusal has already been retried until that "
                "deadline."
            ),
            remediation=(
                "Read `summary`: it says which step failed (an endpoint that could not be reached, no key beside the "
                "descriptor, a handshake that did not finish, or a started broker that never published), and "
                "`backend_error` carries the connection's own error when there was one.",
                "`broker_log`, when the refusal names it, holds every broker ever started for this bus, so only lines "
                "written after this start can belong to this attempt, and there may be none.",
                "When `broker_start_timeout_s` is shorter than `bus_timeout_s`, the broker may still have been opening "
                "its adapter when the client gave up and ended it; a slow adapter open is the usual cause.",
                "Call `can_session_start` again only after something changed; the same attempt already ran to its "
                "deadline.",
            ),
            do_not=(
                "Do not delete the descriptor or the bus lock to force a new broker. A client clears a stale descriptor "
                "itself when the lock behind it is free, and a held lock belongs to a live process.",
            ),
        ),
        "can_broker_wrong_bus": ErrorRemedy(
            meaning=(
                "The broker endpoint this client reached owns a different bus than the one it asked for. A bus is "
                "identified by its adapter and channel, so the descriptor this client read led to a broker for another "
                "bus: the configuration of this bus changed after one side loaded it, or the descriptor is not that "
                "broker's own."
            ),
            remediation=(
                "Compare `broker_bus_key` with `client_bus_key`: the first is the bus the broker serves, the second the "
                "one this server derived from its configuration.",
                "`retry_safe` is false and the attach was not retried. Check that the configuration this server loaded "
                "still names the adapter and channel the bench uses, then call `can_session_start` once more.",
            ),
            do_not=(
                "Do not edit `channel` on an entry only to make the two keys agree. The key follows the physical bus, "
                "and a channel spelled to match is a claim on a medium the entry does not describe.",
            ),
        ),
        "can_bus_gated": ErrorRemedy(
            meaning=(
                "The broker for this shared CAN bus refused the attach because an earlier bus-scoped incident gated the "
                "bus. The gate lasts as long as this broker: it accepts no new participant until every participant has "
                "detached and it exits, and a fresh broker starts ungated."
            ),
            remediation=(
                "Read `incident`: its `reason` and `detail` say what failed on the adapter when the bus was gated.",
                "Check the bench for that cause, then stop every participant still attached to this bus with "
                "`can_session_stop`, in the servers that hold them.",
                "Once the last one has detached the broker exits, and `can_session_start` then starts a fresh broker that "
                "is not gated.",
            ),
            do_not=(
                "Do not keep calling `can_session_start` while participants stay attached. The gate holds for the life of "
                "the broker, and every attach is answered the same.",
            ),
        ),
        "can_bus_incident": ErrorRemedy(
            meaning=(
                "A fault on this shared CAN bus aborted the run of every participant attached to it, and the broker gated "
                "the bus: it accepts no new participant and answers each later call of an aborted participant with this "
                "refusal. The fault was the adapter's send or read raising or failing, or one a participant reported."
            ),
            remediation=(
                "Read `abort`: its `reason` (`can_adapter_send_raised`, `can_adapter_send_failed`, "
                "`can_adapter_read_raised`, `can_adapter_read_failed`, `can_adapter_invalid_response`, or one a "
                "participant reported) and `detail` say what failed on the adapter.",
                "`aborted_participants` lists every run aborted with this one, and `bus_gated` is true: the bus is not "
                "running for anyone until the broker exits.",
                "This server quarantined its lease on the bus, so its next call answers `resource_quarantined` and "
                "`can_session_stop` answers `can_adapter_close_failed` while the quarantine stands. Check the bench, "
                "then follow the sign-off under `resource_quarantined`.",
            ),
            do_not=(
                "Do not start a new participant on this bus to carry on the test. The broker refuses it with "
                "`can_bus_gated` for as long as it runs.",
            ),
        ),
        "can_bus_not_configured": ErrorRemedy(
            meaning=(
                "The `bus_id` is not a key of `can_buses` in the authoritative configuration this server loaded, so "
                "nothing was opened or sent."
            ),
            remediation=(
                "Pick an id from `configured_buses` beside this refusal: those are exactly the buses this server knows.",
                "`can_buses_list` shows each of them with its adapter, channel and shares. A bus that should exist has "
                "to be declared under `can_buses` in the authoritative configuration.",
            ),
            do_not=(
                "Do not pass the adapter's channel name (`can0`, `PCAN_USBBUS1`) as the id. The id is the configuration's "
                "key, and the channel is a field inside it.",
            ),
        ),
        "can_bus_not_shared": ErrorRemedy(
            meaning=(
                "A participant session was asked for on a CAN bus that declares no `shares:`, which makes it a "
                "single-owner bus without participants. When `can_session_start` named a participant this server did "
                "find configured, the refusal comes from the broker, which loads the configuration itself when it "
                "starts: the file was edited after this server loaded it, and the broker read the bus without shares."
            ),
            remediation=(
                "Check the bus in `can_buses_list`: a bus without `shares` is opened by one session, so call "
                "`can_session_start` without `participant`.",
                "If the bus should be shared, compare the configuration file with what `can_buses_list` shows: an entry "
                "changed since the server loaded it is not the one this call was checked against, and restarting the "
                "server brings the two together again.",
            ),
            do_not=(
                "Do not add a `shares:` block only to get past this. Sharing decides who may transmit on the bus, and "
                "is declared for that reason.",
            ),
        ),
        "can_listen_only_conflict": ErrorRemedy(
            meaning=(
                "The broker refused the attach because listen-only belongs to the whole bus: a participant that requires "
                "a silent bus and one that may transmit cannot be attached together, and a participant that may "
                "transmit cannot attach to a bus configured `listen_only: true`."
            ),
            remediation=(
                "Read `conflicting_participants`: empty means the bus itself is `listen_only` and this participant may "
                "transmit; otherwise it lists the attached participants this one conflicts with.",
                "Run the two kinds one after the other: stop the conflicting ones with `can_session_stop` first. A "
                "share's `requires_listen_only` and its `permissions.allow_write` decide which kind it is.",
                "A participant that never transmits does not need `permissions.allow_write`; without it, it attaches "
                "beside participants that require a silent bus.",
            ),
            do_not=(
                "Do not turn off the bus's `listen_only` to let a participant that transmits onto it. A bus configured "
                "silent is a claim about the medium that the bench and the other runs rely on.",
            ),
        ),
        "can_participant_busy": ErrorRemedy(
            meaning=(
                "The broker for this shared CAN bus already has a participant of this name attached, and it seats one "
                "attach per name. The client retried until its start deadline, and the name stayed attached for that "
                "whole time."
            ),
            remediation=(
                "`can_buses_list` shows this server's `active_participants` on the bus; if the name is there, end that "
                "session with `can_session_stop` first.",
                "Otherwise the attach belongs to a session outside this server, or to one that ended without detaching. "
                "`retry_safe` is true and the attach was already retried until the deadline, so call "
                "`can_session_start` again once the broker has let the name go, and check `agentic-hil lease-status` "
                "for who holds the participant if it does not.",
            ),
            do_not=(
                "Do not use one participant name from two runs. A name is one view with one frame budget, and a second "
                "attach is refused for that reason.",
            ),
        ),
        "can_participant_filter_violation": ErrorRemedy(
            meaning=(
                "The frame's identifier is outside this participant's view of the shared CAN bus, so the broker would not "
                "transmit it: it was not sent. A view matches the identifier and its format together, so an extended "
                "identifier falls outside a filter written for the standard identifier with the same number."
            ),
            remediation=(
                "Compare `frame` with `view`: `view` holds the participant's filter, frame budget and permissions, and "
                "`frame` the identifier and format that fell outside it.",
                "Check `extended` on the frame; a filter term matches only frames of its own format.",
                "If the participant should send it, widen the filter in `can_buses.<id>.shares`. A running broker keeps "
                "the configuration it started with, so the change applies to the next broker.",
            ),
            do_not=(
                "Do not send the frame through another participant whose view happens to allow it. The view is what "
                "this test is permitted to put on the bus.",
            ),
        ),
        "can_participant_frame_budget_exhausted": ErrorRemedy(
            meaning=(
                "This participant used the whole frame budget of its share on the shared CAN bus, so the broker aborted "
                "its run. Only this participant is affected: the bus keeps running for the others."
            ),
            remediation=(
                "Compare `max_frames` with `frames_used`; from here every call of this participant answers "
                "`can_participant_incident`.",
                "Stop the participant with `can_session_stop` and attach it again with `can_session_start`: a fresh "
                "attach counts its frames from zero.",
                "If the test needs more frames, raise `max_frames` on the share in `can_buses.<id>.shares`; a broker "
                "reads it when it starts.",
            ),
            do_not=(
                "Do not split one test across several participant names to get more frames. The budget is how much one "
                "test may put on the bus.",
            ),
        ),
        "can_participant_incident": ErrorRemedy(
            meaning=(
                "This participant's run on the shared CAN bus was aborted by an incident scoped to it alone: it used up "
                "its frame budget, its receive queue overflowed, or it reported an incident of its own. Only this "
                "participant was aborted; the bus was not gated and the other participants were not touched."
            ),
            remediation=(
                "Read `abort`: its `reason` is `can_participant_frame_budget_exhausted`, "
                "`can_participant_receive_overflow` or one the participant reported, and `detail` holds the limits it ran "
                "into or what the participant reported.",
                "Stop this participant with `can_session_stop` and attach it again with `can_session_start`; the abort "
                "belongs to this attach, and a fresh one starts clean.",
                "For an overflow, read more often with `can_read`, or narrow the share's `filter` so fewer frames queue "
                "for it.",
            ),
            do_not=(
                "Do not stop the other participants on the bus over this. Their runs were not aborted, and the bus is "
                "still carrying their traffic.",
            ),
        ),
        "can_participant_lock_required": ErrorRemedy(
            meaning=(
                "This server took the lease for a participant and, attaching it, found that its bench mutex does not "
                "hold that participant's lock. The lease and the lock are taken together, so this is the server's own "
                "bookkeeping disagreeing with itself, not another run holding the name."
            ),
            remediation=(
                "`participant_lock` names the lock that was expected and not held. `retry_safe` is true: call "
                "`can_session_start` again, which takes the lease and the lock afresh.",
                "If it repeats, check `agentic-hil lease-status` and restart the MCP server: its bench mutex and its "
                "leases no longer agree, and a fresh server takes both anew.",
            ),
            do_not=(
                "Do not take the participant lock by hand or from a second process to satisfy the check. The lock is "
                "what keeps two runs off one participant name.",
            ),
        ),
        "can_participant_not_configured": ErrorRemedy(
            meaning=(
                "The participant named is not a share of this CAN bus. From this server it means the authoritative "
                "configuration declares no such share; from the broker, that the configuration the broker loaded when it "
                "started declares none, which differs from this server's after an edit."
            ),
            remediation=(
                "Pick a name from `configured_participants`, the shares declared on this bus.",
                "An empty `configured_participants` means the bus declares no `shares:` and has one owner: call the tool "
                "again without `participant`.",
                "If the name should exist, declare it under `can_buses.<id>.shares`. A running broker keeps the "
                "configuration it started with, so a new share is seen once every participant has detached and a fresh "
                "broker starts.",
            ),
            do_not=(
                "Do not borrow another participant's name because it is configured. Its view, budget and permissions "
                "belong to that participant, and two runs cannot share one.",
            ),
        ),
        "can_participant_required": ErrorRemedy(
            meaning=(
                "This CAN bus declares `shares:`, so it is shared through a broker and every call on it has to name the "
                "participant it acts as. The call named none and was refused before anything was opened or sent."
            ),
            remediation=(
                "Pick one of `configured_participants` and pass it as `participant` to `can_session_start`, `can_send`, "
                "`can_read` and `can_session_stop` alike.",
                "`can_buses_list` shows each share's view (its `filter`, `max_frames` and permissions), which tells the "
                "one this test should use.",
            ),
            do_not=(
                "Do not remove `shares:` from the bus to use it without a participant. Other runs sharing the bus would "
                "lose the views that keep their traffic apart.",
            ),
        ),
        "can_queue_clear_failed": ErrorRemedy(
            meaning=(
                "`can_session_start` was clearing the receive queue (`clear_rx_queue: true`, the default) and a read "
                "during the drain failed, answered in a shape that is not a drain, or could not be audited. A session "
                "this call had just opened was closed again; one that was already running stays open."
            ),
            remediation=(
                "Read `backend_result`, the adapter's own answer to the failed read, and `frames_drained`: the frames "
                "already read off the queue were discarded and cannot be read again.",
                "`retry_safe` is true only when nothing was drained; then call `can_session_start` again.",
                "If the drain keeps failing, start with `clear_rx_queue: false` and read what is queued with `can_read`, "
                "which reports a failing read as its own refusal.",
            ),
            do_not=(
                "Do not assume the queue is empty after this refusal. It was not cleared, and frames from before the "
                "start may still be read as if they were new.",
            ),
        ),
        "can_queue_clear_limit": ErrorRemedy(
            meaning=(
                "The receive queue did not become empty within the bounded drain `can_session_start` runs before it "
                "reports a session, a fixed number of reads within about a second: frames arrived as fast as they were "
                "read. The bus is busy, which is a fact about the bus and not a fault."
            ),
            remediation=(
                "`frames_drained` is how many frames were read and discarded before the limit. A session this call had "
                "just opened was closed again.",
                "On a bus that never falls silent, start with `clear_rx_queue: false`, then read with `can_read` and "
                "`until_id` to stop at the frame the test waits for.",
            ),
            do_not=(
                "Do not call `can_session_start` again and again waiting for a quiet moment. A bus with continuous "
                "traffic gives none, and every attempt discards another batch of frames.",
            ),
        ),
        "can_read_failed": ErrorRemedy(
            meaning=(
                "The direct CAN adapter's receive raised during `can_read`. A receive transmits nothing, so nothing was "
                "sent and the read may be repeated; what failed is the adapter or its link."
            ),
            remediation=(
                "Read `backend_error`, the driver's own error: a link that went down, an adapter unplugged or reset, a "
                "controller in bus-off.",
                "When `retry_safe` is true, call `can_read` again once the link is back. A link that stays down fails "
                "every read the same way; `can_session_stop` and then `can_session_start` reopens the adapter.",
            ),
            do_not=(
                "Do not take this refusal as a silent bus. A failed read says nothing about the traffic on it.",
            ),
        ),
        "can_send_failed": ErrorRemedy(
            meaning=(
                "The CAN adapter did not report the frame as sent. Whether it reached the bus depends on where the send "
                "failed, and `side_effect_status` says what is known: the adapter may have handed it to the controller "
                "before failing."
            ),
            remediation=(
                "Read `side_effect_status`. Only when it is `not_started` did nothing reach the bus, and only then is it "
                "safe to send the frame again.",
                "When it is `unknown`, the frame may be on the wire: check the bus from the target before sending "
                "anything else, and expect the lease to be quarantined, so the next call answers `resource_quarantined`.",
                "`backend_error` is the driver's own reason: a link that went down, no other node acknowledging the "
                "frame, a controller in bus-off.",
            ),
            do_not=(
                "Do not resend on the assumption that a failed send transmitted nothing. With `unknown`, a duplicate "
                "stimulus on a live bus is the risk.",
            ),
        ),
        "can_adapter_protocol_unsupported": ErrorRemedy(
            meaning=(
                "A CAN process bridge answered its `open` request with something this protocol does not accept: a "
                "`protocol_version` that is not the one this server speaks, a field outside the response's closed set, or "
                "a `backend`, `summary` or `listen_only` of the wrong type. The bridge is running and did answer, so the "
                "fault is the shape of the answer and not the transport. The session is refused rather than opened on a "
                "response nobody can read."
            ),
            remediation=(
                "Make the bridge's `open` result carry `\"ok\": true` and `\"protocol_version\": 2`, and nothing beyond "
                "`ok`, `protocol_version`, `backend`, `summary` and `listen_only`. `backend` and `summary` are strings "
                "where present and `listen_only` is a boolean.",
                "The set is closed on purpose: an unrecognised field is how a bridge speaking a later or a private "
                "protocol would otherwise pass as one speaking this one. Carry extra detail in `summary`.",
                "A bridge that cannot open the bus should answer `\"ok\": false` with its own `error_type` and `summary`. "
                "That refusal reaches the caller as the bridge's own reason, which is more useful than this one.",
                "`can_buses.<name>.adapter: process` selects this transport; check that the configured command is the "
                "bridge that was meant and not another program that answers on stdout.",
            ),
            do_not=(
                "Do not treat this as a bus or a wiring fault. Nothing was read off the bus and no frame was sent; what "
                "failed is the agreement between this server and the bridge process.",
                "Do not silence it by widening what the bridge sends. A response that is accepted because the check was "
                "relaxed is a response nobody has checked.",
            ),
        ),
        "can_adapter_invalid_response": ErrorRemedy(
            meaning=(
                "The CAN adapter answered a `send`, `read` or `open` request with a payload this server cannot read: a "
                "result outside the closed field set for that method, a wrong type where the protocol fixes one, or frame "
                "data that does not decode. Because the request was delivered before the answer came back, whether the "
                "bridge acted on it is unknown: the result carries `side_effect_status: unknown` and "
                "`cleanup_required: true`, and a frame may or may not have reached the bus."
            ),
            remediation=(
                "Read the bus state from the target itself before sending anything else: the pending frame may have gone "
                "out. The refusal deliberately does not guess.",
                "Close the session with `can_session_stop` and open it again. A bridge that answered one request "
                "unreadably has no state this server can rely on for the next.",
                "Fix the bridge's response shape: `send` answers `ok`, and optionally `backend` and `summary` as strings; "
                "`read` adds `frames` as a list, each frame carrying `id`, `extended`, `rtr`, `data_hex` and a `dlc` that "
                "matches the decoded byte count.",
                "If the adapter is not a bridge, the malformed frames came from the CAN library itself. Check the "
                "adapter's driver and firmware version against what `can_buses_list` reports for that bus.",
            ),
            do_not=(
                "Do not resend the frame on the assumption that it did not go out. Duplicating a stimulus onto a live bus "
                "is the specific outcome the unknown status exists to keep you from choosing blind.",
                "Do not carry on with the open session. Whatever the bridge is doing with its channel, this server no "
                "longer has a reliable account of it.",
            ),
        ),
    }
