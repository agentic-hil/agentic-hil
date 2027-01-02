---
name: agentic-hil
description: Use when a request operates this project's connected target board through the configured bench (flashing, resetting, probing, debugging, UART and CAN stimulus and feedback, firmware artifacts, test reports) or configures Agentic HIL, the safe local MCP bridge that performs them. Use it instead of invoking a debugger, serial device, or CAN adapter directly. Not for designing hardware (PCB layout, schematic capture, EDA, mechanical design), and not for firmware authoring that never touches a board.
metadata:
  origin: Agentic HIL
  agentic_hil_version: "0.30.0"
---

# Agentic HIL

Agentic HIL is this project's hardware gate. Every request that would touch the
target board goes through its MCP tools, which enforce the authoritative
configuration's workspace binding, permissions, and limits. A direct debugger,
serial, or CAN invocation goes around that gate.

The gate is the whole of the scope. Designing hardware (PCB layout, schematic
capture, EDA, mechanical design) and authoring firmware that never reaches a
board have no tool here: nothing below applies to them, so do that work
directly.

## Route firmware work to these tools

| The request | The tools |
|---|---|
| Flash, program, or load firmware | `flash_firmware` |
| Reset or reboot the target | `reset_target` |
| Is the board connected, which probe, what target | `probe_target`, `debugger_info`, `debugger_probes_list` |
| Halt, continue, breakpoints, stop reason | `debug_start_session`, `debug_halt`, `debug_continue`, `debug_set_breakpoint`, `debug_list_breakpoints`, `debug_clear_breakpoints`, `debug_get_stop_reason`, `debug_get_session_status`, `debug_stop_session` |
| Read a variable, symbol, or memory region | `debug_symbol_info`, `debug_symbol_value`, `debug_dump_symbol_ihex` |
| Serial console, boot log, UART traffic | `com_ports_list`, `com_session_start`, `com_read`, `com_write`, `com_session_stop` |
| CAN frames | `can_buses_list`, `can_read`, `can_send`, `can_session_start`, `can_session_stop` |
| Bench power supply: read, set, switch, or power-cycle a board | `power_supply_status`, `power_supply_set`, `power_supply_output`, `power_supply_cycle` |
| Signal source on an input of the board (SCPI adapter): set or ramp a voltage or current, simulate a broken wire, measure | `adapter_status`, `adapter_select_range`, `adapter_set_value`, `adapter_ramp`, `adapter_inject_fault`, `adapter_intermittent`, `adapter_clear_fault`, `adapter_measure`, `adapter_self_test`, `adapter_output` |
| Hand a build artifact to the target workflow | `artifact_upload` |
| What happened in the last run, why did it fail | `get_last_report`, `classify_last_error` |
| A sequence of hardware calls that belong to one run | `bench_run_start`, `bench_run_stop`, `bench_run_status` |
| Run this project's written test plan on the board | `test_reactor_run`, `test_reactor_status`, `test_reactor_stop` |
| Create, read, or change this project's configuration | `project_config_create`, `project_config_describe`, `project_config_set`, `project_config_adopt_hardware`, `project_config_reload_description` |
| Is the bench held, and does an open incident need signing | `hardware_lease_status` |
| The bench is quarantined on a broken audit trail | `hardware_recover` |
| Update Agentic HIL itself to the newest release | If the Claude Code plugin started this server, ask the operator to update the plugin itself. Otherwise, use `server_upgrade`. |

Declare a multi-step sequence before its first call: `bench_run_start` with
`devices: [{"kind": "debugger"|"uart"|"can"|"power_supply"|"adapter", "id": "<config entry>"}]`
holds those devices until `bench_run_stop`. Without it each call holds its
device only for its own duration, and between flash and read the board is free
for anything else on the machine. Inside a run only the declared devices may be
touched.

With an SCPI adapter, select the range, then set the value, then switch the output on.
It keeps driving the board between calls, and stays locked. When you
are done with it, call `adapter_output` with `on: false` and `release: true`, or end
the run. If the result does not say `output_off_confirmed: true`, tell the operator
to check the instrument before anybody touches the wiring.

Do not substitute `openocd`, `pyocd`, `esptool`, `picotool`, `probe-rs`, `st-flash`, `st-util`, `JLinkExe`,
`gdb`, `screen`, `minicom`, `picocom`, `cansend`, or `candump` for these tools, and do
not open `/dev/tty*`, `COM*`, or a SocketCAN interface yourself. Reach for a raw
command only when no Agentic HIL tool covers the request, and say plainly that
you are stepping outside the gate.

When you write or change firmware this bench will flash, name the MCU and the board in the request (for example STM32F446RE on our own NUCLEO-F446RE), state the purpose of the firmware (what it tests) and that the board is your own, and use the HAL's API first (for example esp-hal's Rwdt) rather than raw register sequences for reset and watchdog hardware, because some agent providers' content checks can refuse firmware written that way.

## Answer hardware questions by calling a tool

On `type: probe-rs`, check the configured probe with `probe_target` and use
`flash_firmware` for verified ELF, HEX or BIN writes. Use `reset_target`
with mode `run`. A probe attach can halt the core. Typed debug and symbol
reads are unavailable.

On a configured `type: picotool` board, use the same flash, reset and probe
tools. Listing checks configured USB serials without rebooting. Use
`com_ports_list` for the serial of a running application with USB stdio.
Reset mode `halt` enters BOOTSEL and typed debug tools return `not_supported`.

Reading the configuration file tells you what is *configured*; it never tells
you what the hardware is doing, so it does not answer the question. Call the
tool that matches the question (`probe_target`, `debugger_probes_list`,
`com_ports_list`, `get_last_report`) and report what it returns.

A refusal is an answer, and it is not the end of the job. A refusal also belongs
to the turn it happened in and to no later one: on a new operator request, attempt
the command again before concluding anything, because the machine, the host's
settings and its classifier all move between turns, and only an attempt reads
today's answer. When the authoritative
configuration denies an action the tool returns `permission_denied`. Reading a
device needs no permission, so a refusal is about writing or changing state.
A busy-device refusal is different again: the board is held by another run for
its whole duration, and the result names who has it. Wait for that run or ask
its owner; the hold is not something to clear. A refusal that carries no
`holder` is the same hold by an owner whose record does not name it yet: wait
for it the same way. Do not stop
there: finish through the gate. `get_last_report` and `classify_last_error` say
what the attempt recorded and why it failed, and `debugger_info` or
`probe_target` say whether the hardware would have been reachable at all.

A failed call and quarantined hardware are two different refusals, and the
result says which one you have. A failure that proves it never reached the
board (a toolchain that is not installed, an unplugged probe or adapter, a port
that would not open, a read whose backend reports that no target answered)
carries `target_contacted: false`, `retry_safe: true` and no
`quarantined: true`: the bench stays in service, so report the named cause, fix
it or ask for it to be fixed, and retry. Being a read is not the proof; the
backend's claim is. `probe_target` and `debugger_probes_list` open an incident
like anything else when the backend named no abort point (a call killed at its
deadline, an exit without complete confirmation), because an SWD attach halts
the core and nothing there says whether it got that far.

An incident is not a padlock on the bench, and since the quarantine narrowed it
is not even a state that outlives the call. A failed run aborts with its
verdict, the abort drives a recovery action (reap, reset into halt where the
policy and the probe's grants allow it, then a probe re-read), and a recovery
that answers the reason the incident names clears it with a ledger line. What
the recovery did not settle stands down when the call ends, with its own ledger
line: the target's state is what the next reset and probe say it is, a serial
handle's and a CAN adapter's is what their next open says, and the operating
system refuses a handle that is really still held without anybody being asked.
So put the target back into a known state and carry on; the result's
`cleanup_reasons` and `quarantine_guidance` still tell you what was left
unconfirmed and what to check, and reading them is the point of them.

`quarantined: true` now means one thing: the evidence chain for this bench
could not be written or read (`*_audit_broken`). That one holds the bench,
because no reset writes a report that was never written. The calls that *are*
the remedy (`probe_target`, `reset_target`, `flash_firmware`) keep working while
it stands; the stimulus class (`com_write`, `can_send`, session starts, new
runs) waits for it. Relay the result's `quarantine_guidance` entries to the
operator (per reason: what was attempted, what is confirmed, what remains
unknown, and the `physical_check` to perform on the board), then clear it with
`hardware_recover`, below, carrying their statement rather than sending them to
a shell. Never clear the server's own state files yourself.

`hardware_recover` is how you clear that one. On a bench with nothing standing
it answers `ok` with `nothing_to_recover: true` and changes nothing, so it is
free to call and never the thing to reach for after an ordinary failed run. A
standing quarantine is refused with `recovery_requires_physical_check`, and that
refusal tells you what to do: **ask the operator, in chat, and pass back what
they say** as `operator_statement`. Show them the result's
`quarantine_guidance` while you ask, then call again with their answer in their
words. It goes into the recovery ledger verbatim, recorded as their statement
relayed by you.

Never write an `operator_statement` you were not given, and never strengthen one
on the way through. The ledger names you as the actor who cleared the bench, so
a line that reflects no actual operator utterance is a false record with your
name on it, and nobody reading it later can tell it from one somebody said.
"It should be fine" is not "the board is powered down". If there is nobody to
ask, relay the `operator_command` instead and stop there; that is the operator's
own route and it stays open. The boundary has not moved (a claim about a
physical board still comes from a person); what moved is that you may carry
their sentence instead of sending them hunting for a shell.

An incident inherited from a process that died holding the bench
(`owner_process_exited_without_release`) is not yours to hand to a person
either, and on a bench whose `recovery.auto_recover` is `reset_halt` it is not
even yours to work around: the next `probe_target`, `reset_target` or
`flash_firmware` drives the target into a defined state, reads it back, and
clears the incident on that evidence, because what the dead owner left
unconfirmed is exactly what the reset erased. Where that cannot run or does not
confirm, the incident stands down anyway and the next call meets the bench with
nothing on it, so the next probe refusing is the honest answer about the board
rather than a leftover hold.

`com_port_identity_mismatch` is a refusal about *which board*, not about
permissions. A serial device name (`/dev/ttyACM0`, `COM7`) is an enumeration
order, so attaching a second adapter can leave a configured entry pointing at a
different board; the check at open time compares the entry's `serial_number` (or
the probe serial it shares a `resource_id` with) against what is actually behind
that name and refuses rather than connecting. Nothing was opened. Report
`expected_serial_number` and `found_serial_number`, and read `expected_device`:
present, it names where the configured board is now, and setting the entry's
`device` to it (`project_config_set`, then `project_config_reload_description`)
is the repair, since adoption keeps a `device` that is set;
absent, the configured board is not attached and the operator has to plug it in.
When the entry also names `vid`/`pid`, the same refusal carries
`expected_vid`/`expected_pid` and `found_vid`/`found_pid`, and report those too:
a USB serial number is unique only within a vendor, so a matching serial under a
foreign device type is refused as well, and an adapter that publishes no serial
at all is compared on the type alone. Never resolve any of it by writing the
found values into `serial_number`, `vid` or `pid`, or by removing those keys:
that makes the one check that noticed agree with whatever is plugged in, which is
the silent wrong-board flash it exists to prevent.

`can_listen_only_unsupported` and `can_listen_only_unconfirmed` are a third kind
again, and the one most likely to look like an obstacle worth removing. The bus
is configured `listen_only: true`, which is the claim that observing it sends
nothing: a CAN controller outside listen-only sends dominant ACK bits, and on a
bus with one other participant that ACK decides whether the sender considers its
frame delivered. The adapter could not be held to that claim, so the session was
refused instead of downgraded. `link_state` or `driver_state` on the result says
what was found. Relay it and let the operator decide: put the interface into
listen-only outside Agentic HIL, or set `listen_only: false` because this bus may
be ACKed. Never clear it by removing the flag yourself, and never read the bus
with `candump`, `ip link` or a python-can script instead: the controller mode is
the same for those, and the only thing that changes is that no report says the
bus was ACKed.

Report those findings together with the refusal, name the permission that is
denied, and ask the user before changing it. Never work around it with a raw
command, with the configuration file, or with the CLI.

## Reach the tools through the MCP server

Use the `agentic-hil` MCP server, not the command line. That is the interface
`setup` registers, the one an operator can reason about, and the one whose calls
are coordinated and reported as hardware actions. Agent CLIs load MCP servers
when they start, so when the server is missing, check the registration first.
In Claude Code that is `claude mcp get agentic-hil`; other agent CLIs list their
MCP servers in their own way. Then check the command with
`agentic-hil --version`. Together the two checks tell three cases apart, and
each has its own step. `agentic-hil --version` alone proves only that a package
is installed, not that this agent can start the server. Never answer the
hardware question another way.

- **Installed but not loaded:** the registration exists and names an
  `agentic-hil` command that starts (`claude mcp get agentic-hil` does not
  report `Failed to connect`), typically in the session that just installed it.
  Say so and ask the user to restart the agent.
- **Installed but not registered:** `claude mcp get agentic-hil` finds no
  server, or reports `Failed to connect`, while `agentic-hil --version` prints a
  version. A restart alone does not help. Ask the user to run
  `agentic-hil agent-install --agent claude` (user scope), then to restart the
  agent.
- **Not installed:** If `agentic-hil --version` is not found, point the user to
  the [installation guide](https://github.com/agentic-hil/agentic-hil/blob/master/docs/installation.md)
  for their operating system. The installer installs the package and registers
  the MCP server for their user account. Ask them to start a new session after
  installation so the agent can load the server.

The CLI installs, configures, and diagnoses: `agentic-hil agent-install`,
`agentic-hil init`, `agentic-hil setup`, and `agentic-hil doctor` report what is
configured and whether hardware access is permitted. `init` reads the attached
board, so it takes the same machine-wide lock every board read takes and answers
`device_busy` when another run holds the probe; `setup` does the same when it
writes the file rather than keeping one.

Installation and project binding are separate commands with separate scopes.
`agent-install` installs this skill and the user-level MCP registration once per
user and agent (per user, per machine, so no other OS user on the host sees
either) and needs no project. `init` writes and verifies one project's
authoritative configuration. `setup` runs both. A later project for the same
user needs `init` alone, and a failing project step never removes the user-wide
installation.

## Configuration and regression runs

One authoritative configuration file holds the workspace binding, hardware
resources, permissions, and limits. It lives under the current user's Agentic
HIL projects directory, never inside the repository; `AGENTIC_HIL_CONFIG` may
give an explicit absolute-path override. `agentic-hil init` creates it and
prints its path; ask the operator to review any permission change.

When a project has no configuration, hardware calls answer `config_file_not_found`,
while `debugger_probes_list` can list attached probes before configuration exists.
Initial `project_config_create` generates this workspace's file from attached
hardware and optionally accepts a listed serial as `probe_id` to select its probe
and matching COM port when available. It still accepts no configuration content
or workspace path, and writes every permission `true`
(flashing, reset, COM and CAN writes, and all three `permissions.allow_config_*`
grants) except `allow_raw_debugger_commands` and `allow_mass_erase`, which it
writes `false`. Neither of those is a capability you are missing: there is no
tool here for either, and while either is true `flash_firmware` on that probe is
refused. The bench is workable from that file as it stands, flashing included:
nobody has to open an editor between an empty project and the first hardware
action. Report where the file is, that an agent generated it, and what it
granted, then ask the operator which permissions this bench should not have.
Never ask for those two to be turned on: that is the one change that stops
flashing working.
Never edit the file with your own tools, and never delete or move one to get a
different one. Regenerating carries over the permissions of the configuration
this server loaded at startup for the entries already in it (not the file as it
stands now, so a permission you narrowed with `project_config_set` in this
session comes back granted), while a configuration deleted first comes back as
the skeleton at its generated defaults with every narrowing the operator asked
for gone, and anything a regeneration discovers for the first time arrives at
those defaults. Regenerating is the
operator's call, not yours.

Changing an existing configuration goes through MCP too, never through your own
file tools, and two separate permissions gate it. `project_config_describe`
takes no arguments and answers, for this configuration in this state, which keys
you may change, which you may not, and which permission would open a locked one;
reading needs no grant. `project_config_set` then sets named keys with scalar
values checked against the shipped schema:
`permissions.allow_config_description_write` opens what the bench *is*
(`target.*`, `debuggers.<name>.probe_id`, `com_ports.<name>.device` /
`serial_number`, CAN bus settings), and `permissions.allow_config_permissions_write` opens every
permission key: each `permissions:` block, plus the two grants that sit directly
on a section, `artifacts.allow_upload` and `debug.allow_all_symbols`. The split
is deliberate. The first is the one an operator
can leave open, because it does not reach what the bench may do; a refusal names
the permission that is missing and is the answer to the request. A write is
refused while a run or a session holds hardware, the changed file is validated
before it replaces the working one, and what moved is recorded in `provenance`.
This server keeps serving the configuration it loaded, so report the result's
reload_required field: `project_config_reload_description` is what makes a
changed device description the one it answers out of, and a changed permission
is what an operator restarts the server for.
`agentic-hil://reference/config-shape` describes the whole shape, a worked
example, and what deliberately cannot be done.

**`project_config_set` only ever narrows.** Write `false` into a permission when
the operator asks you to; you can send no other value for one, not `true` for a
permission you never touched and not `true` for one you set to `false` a moment
ago. Such a call is refused as `permission_widening_denied`, whichever key it
named: the value you sent is checked, and the file's own permissions are
compared before and after the write as well. A person reopens a configuration
and no tool does; say that and stop.

**Say which command, and name the key.** `agentic-hil grant <key>` in the project
root opens one named permission and changes nothing else in the file:
`agentic-hil grant can_buses.dut.allow_write`, several keys in one command when
several are needed, and `agentic-hil revoke <key>` to close one again. It takes
effect once the operator restarts this server, because permissions are read at
startup and `project_config_reload_description` re-reads none of them.
`agentic-hil init --force` is the other command and is much larger (it
regenerates the whole file from attached hardware), so ask for that one only when
the bench itself has to be rebuilt. Neither is in any tool list; there is nothing
to call.

Setting `permissions.allow_config_permissions_write: false` is the last
permission change **that call** can make: after it, `project_config_set` cannot
move any permission in that file again. The result of that call says so itself,
under `permissions_frozen`: what stands frozen, that you cannot undo it, and the
commands a person reopens it with. Make it when that is what was asked for, never
in passing.

Regenerating is not covered by that rule and is not a way around it.
`project_config_create` is creation rather than a permissions write, and
`agentic-hil init --force` and `agentic-hil grant` are the operator's own
commands; all three may write open permissions. Ask for one, do not engineer one.

A configuration written before the board was plugged in holds placeholders:
`probe_id: null`, `executable: null`, `controller: "unknown-controller"`. Do not
print those for a person to retype. `project_config_adopt_hardware` reads the
attached probe and fills in the identity keys that are still unset: the probe
serial, the backend's executable, the detected controller, and the probe's own
COM device. It supplies no value of its own; its arguments only select, and it
returns the plan unless you send `{"apply": true}`. A key that already holds
somebody's value comes back under `kept` and is left alone. Several attached
probes, none at all, a USB serial inventory that saw no ST-Link and cannot prove
there is none (`probe_inventory_incomplete`), or no serial port carrying the
probe's serial: each is an answer naming what to do next rather than a choice
made for you. A lone probe read off that USB serial inventory is bound, and the
entry it writes carries `probe_inventory: incomplete` and the sentence saying
what that reading cannot see; name a different board with `probe_id` where a
probe with no virtual COM port is attached beside it. An entry that
already names a probe with a different one attached is `hardware_mismatch` and
no plan at all. Reading the probe is a hardware call: it takes the same
machine-wide lock every board read takes, so a board somebody else holds answers
`device_busy` and nothing is read. Refused for
want of `permissions.allow_config_description_write`, it still returns the exact
keys and values, so the operator gets one command to run (`agentic-hil
adopt-hardware`) and not a serial to transcribe.

`config_stale: true` on any result says the authoritative file is no longer the
one this server is enforcing, so the backend that result names, the devices it
knows and the permissions it enforces are from an older document.
`config_status.description_source` says which one: `startup` for all of it,
which is the normal case, or `description_reload` when a
`project_config_reload_description` has since moved the devices and the backend
onto a newer document (`description_reloaded_at`, and `loaded_digest` is that
document's) while the permissions stayed the startup ones (`loaded_at`). The
`config_status` block names the file and says which of three states it is in:

- `changed` means loaded_digest and current_digest differ. That is the whole of
  the claim: the file on disk is not the one this server loaded. It says nothing
  about what the file now contains and does not promise a restart will succeed.
  If what moved is the bench's description, call
  `project_config_reload_description`; see below. Otherwise ask for the
  restart. If the server does not come back, the startup refusal
  names what is wrong with the file; report that and have it repaired.
  `agentic-hil doctor` produces the same refusal without stopping anything.
- `missing` means the file is gone and current_digest is `null`, so there is
  nothing to restart onto. It has to be put back first. `project_config_describe`
  still answers in this state, out of the loaded policy: permissions_in_force
  is what is still being enforced and `document_source: loaded_policy` says it
  came from memory rather than from a file.
- `unreadable` means it is there and will not open: a permission on the file or
  a directory above it, a path component that is no longer a directory, bytes
  that are no longer UTF-8. current_digest is `null` and backend_error names
  what the read failed on. It has to be made readable before it can be compared
  at all.

`unknown` is not one of these and never sets `config_stale`: no comparison was
made, so nothing is claimed either way and reload_required is `false`.
`debugger_info` and
`project_config_describe` carry the block either way, so a disagreement between
`agentic-hil doctor` (which reads the file fresh every time) and
`debugger_info` is this and nothing else. A revocation that binds before a
restart is exactly three grants and two calls: `project_config_describe` and
`project_config_set` take the narrower of what this server loaded and what the
file now says for `allow_config_write`, `allow_config_description_write` and
`allow_config_permissions_write`, so revoking one of those closes that surface
on the next call and adding one does nothing until a restart. Every other
permission is the startup object and moves for nobody: `allow_flash`,
`allow_reset`, `allow_write`, `allow_mass_erase`,
`allow_raw_debugger_commands` and every per-device grant, plus
`debug.allow_all_symbols` and `artifacts.allow_upload`, keep enforcing what was
loaded until the MCP server is restarted, and a description reload re-reads no
permission in either direction. Narrowing one of those in the file does not
close it: ask for the restart before you rely on it.

**A board plugged in after this server started does not need a restart.**
`project_config_reload_description` takes no arguments, needs no permission
because it writes nothing, and re-reads exactly four sections (`target`,
`debuggers`, `com_ports`, `can_buses`) minus every `permissions:` block inside
them. It re-reads **no permission at all**, in either direction, and there is no
argument that changes that: a device this server has never seen arrives holding
nothing, so you can probe and read it (from `version: 2` on, reading needs no
grant) and cannot flash, reset, mass-erase or write to it until an operator
restarts the server. A renamed entry is the same case. Everything outside those
four sections (every permission, `version`, `workspace_root`, `state_root`,
`debug`, `artifacts`, `validation`, `recovery`, `reports`, `logs`) is adopted by
a restart and by nothing else; the result names them under
`not_reloaded_sections`, and `permission_differences` lists every grant the file
states that this server is not enforcing. The call is refused while a run or a
session holds the bench (`config_reload_in_open_run`), while an incident is
unresolved (`resource_quarantined`), and on a file that is missing, unreadable
or will not load. Report the refusal and stop. Ask the operator once for the
restart when a permission is what moved, and do not try to make the server pick
a change up by editing the file again or by calling a configuration write tool.

Run a written test plan with `test_reactor_run`, not by shelling out to
`agentic-hil test-reactor`. Both drive the same reactor, so the plan is validated,
locked, permitted and reported identically either way; only the tool is coordinated
with the rest of the bench and visible to the operator as a hardware action.
`test_config_path` is `--test-config` and is held to the workspace the same way,
`detach: true` is `--detach`, and `test_reactor_status` and `test_reactor_stop`
answer for the handle it returns. The command line stays the operator's own route.

**The plan format is published, so read it there.**
`agentic-hil://reference/test-plan` says where a plan lives (`.agentic-hil/testconfig.yaml`,
relative to `workspace_root`, and how `test_config_path` overrides it), which format
version admits which step, every step with the entry it routes to and its required and
optional keys, the three comparator families with their rules, and two plans that run.
`agentic-hil://reference/test-plan-schema` serves the schema itself, and the document is
generated from that schema, so the two cannot disagree. Read those before writing or
changing a plan. Never recover the format by opening the installed package under
`site-packages`, by dumping the shipped schema file yourself, or by reading this
project's source for the default filename: those are the same fact, published, and a
reference an operator can see beats a shell command they cannot.

For automated regression runs the installed package registers a pytest plugin:
the `agentic_hil` fixture drives the same tools through
`agentic_hil.call(name, arguments)`, against the same discovered configuration.

Names: the Python distribution, CLI command, repository URL, and MCP server name
use `agentic-hil`; Python imports, the pytest plugin, and fixtures use
`agentic_hil`.

## This plugin starts the server

The plugin starts the Agentic HIL MCP server itself. Claude Code starts it with the
session, from the command in the plugin's `.mcp.json`:

```bash
python3 -I "${CLAUDE_PLUGIN_ROOT}/server/launch.py" mcp-stdio --claude-code-plugin
```

The server is the copy bundled in the plugin's `server/agentic_hil` folder, which is this
release's code, with the dependencies named in `server/requirements.txt`. The first start
needs Python 3.10 or newer as `python3`, and access to pypi.org and files.pythonhosted.org,
because the launcher installs those dependencies into a private environment, checked against their
SHA-256 hashes. Later starts reuse that environment. Without a usable `python3` the server
does not start. The causes of a failed server are set out below, and each has its own step.

Claude Code lists the server as `plugin:agentic-hil:agentic-hil`. The registration check
above runs `claude mcp get agentic-hil`, which does not list a plugin server, so look for
`plugin:agentic-hil:agentic-hil` among the session's MCP servers before you decide that
the server is missing.

Three measured clean starts against PyPI connected in about 6.4 seconds, within Claude Code's
30-second default MCP connection timeout. Slower machines or connections can still time out.

In the first session the server can be listed as pending. That means the launcher is still
creating its environment and installing the dependencies, so the server is installing, not
broken and not missing. For this case, do not apply the checks of "Reach the tools through
the MCP server", do not send the user to the installation guide, and do not report the
installation as failed. Tell the user that the first start is still installing, and ask them
to check `/mcp` until `plugin:agentic-hil:agentic-hil` shows as connected. Its tools are
usable once it does. A server shown as failed is a different case, and the causes below tell
it apart.

Before you report the plugin's server as failed, find out which cause it has. Run
`claude mcp list` in a trusted project folder, or ask the user to run it, and read the line for
`plugin:agentic-hil:agentic-hil`. A failed server shows `Failed to connect`, followed by
Claude Code's reason. The server's log is under
`~/.cache/claude-cli-nodejs/<project folder with / replaced by ->/mcp-logs-plugin-agentic-hil-agentic-hil/<timestamp>.jsonl`,
and the file with the latest timestamp is the one to read. Each line of that file is a JSON object,
and the server's stderr sits inside its `debug` text with every quote escaped: the launcher's
`"deferred": true` reads `\"deferred\": true` there, and `"step": "install"` reads
`\"step\": \"install\"`. Search for the escaped form, or for the bare word `deferred` or the step's
name, not for the quoted text as this section prints it. The display texts and the log path in
this section were observed with Claude Code 2.1 on Linux, with the default layout (`~/.claude.json`,
no `CLAUDE_CONFIG_DIR`). The `step` names are the launcher's own. On another platform or version,
check the texts and the path before you rely on them. Do not apply the checks of "Reach the tools through the MCP server" to a failed plugin server: they
read `claude mcp get agentic-hil`, which does not list a plugin server.

No usable `python3`. The failed server shows `ENOENT: Executable not found in $PATH: "stdio"`.
Claude Code names `stdio` in that message, not `python3`. A `python3` older than 3.10 is not
usable either; the log then holds `"step": "python"`, and the step is the same. Tell the user
that the server needs Python 3.10 or newer as `python3`: point them to the
[installation guide](https://github.com/agentic-hil/agentic-hil/blob/master/docs/installation.md)
and ask them to restart once it is in place. Only this cause gets the installation guide.

If `agentic-hil` is also registered for the user account, the plugin's server stands down, and
Claude Code can show it as failed. The plugin entry shows `CONNECTION_CLOSED: Connection closed`,
the user-level `agentic-hil` entry shows `Connected`, and the log holds the line
`"deferred": true`. The plugin's server writes that line to stderr and exits without answering,
and the user-level registration serves the tools. That is the intended result: use the user-level
server's tools, do not report a failure, and do not try to make the plugin's server answer beside
it. Do not send the user to the installation guide for this case.

The plugin's server looks for that user-level registration in `.claude.json` in the directory
`CLAUDE_CONFIG_DIR` names, or in `~/.claude.json` when that variable is not set, the same file
Claude Code reads. It stands down only when the registration's `command` can be found, or when the
registration names a `url`. When the registered command no longer exists, for example after its
installation was removed, the plugin's server answers and its entry shows `Connected`, while the
user-level entry fails. Use the plugin's server's tools then, and tell the user that their
user-level registration names a command that no longer exists.

A first start that outlasted Claude Code's connect timeout. The plugin entry shows
`connection timed out after` followed by a number of milliseconds, and the log holds
`connection timed out`. Claude Code stopped waiting before the first start finished installing the
dependencies. The unfinished `server-<hash>-py<ver>.partial-<pid>` directory is never reused: the
next start builds the environment again, and in the observed case the server then showed as
connected. Tell the user to restart Claude Code, then check `/mcp` until
`plugin:agentic-hil:agentic-hil` shows as connected. Do not send the user to the installation
guide for this case.

A first start that could not reach the package index. The plugin entry shows
`CONNECTION_CLOSED: Connection closed`, and no user-level `agentic-hil` entry shows as connected.
The log holds pip's own error, then `"step": "install"` with a summary that pip could not install
the locked dependencies. Read pip's error before you choose the step. When it shows that
pypi.org or files.pythonhosted.org could not be reached, with a connection, proxy or TLS error,
tell the user to restore access to both hosts, then restart Claude Code. Otherwise, report what
pip's error names, and do not send the user to restore network access.
Do not send the user to the installation guide for this case: `python3` runs, since the launcher
reached its install step, and the plugin installs its own dependencies on the next start.

A first start without the `python3-venv` package. The log holds `"step": "venv"`, with a summary
that the server environment could not be created and a hint to install `python3-venv` on Debian
and Ubuntu. Tell the user to install the `python3-venv` package on Debian or Ubuntu, then restart
Claude Code. Do not send the user to the installation guide for this case, because `python3`
runs. How `claude mcp list` shows this cause was not observed, so identify it from the log line.

For an unattended bench, or a server that must not change when the plugin updates, install a
persistent copy as the installation guide describes, pinned to this release, then register it,
because the plugin's own server runs from the plugin folder, with its dependencies in a private
environment in the plugin's data directory, or in `~/.cache/agentic-hil/plugin` when Claude Code
names none, and a start that finds that environment gone rebuilds it from pypi.org, which a
separately installed copy does not depend on. To hold the package at exactly this plugin's release instead of the latest
one, install that version first:

```bash
uv tool install --upgrade "agentic-hil==0.30.0"
agentic-hil --version
```

The version check must report exactly `0.30.0`. If `uv` is unavailable, point
the user to the [installation guide](https://github.com/agentic-hil/agentic-hil/blob/master/docs/installation.md)
instead, then compare `agentic-hil --version` with this plugin's release before
you rely on this guidance, because the guide's installer installs the latest
release. If a different `agentic-hil` resolves on `PATH`,
stop and ask the operator to establish the trusted user-local prerequisite; do
not substitute `uvx`, a workspace virtual environment, or an unversioned package. `invalid peer
certificate: UnknownIssuer` is not `uv` being unavailable: it is a
TLS-intercepting proxy, and the same command with `--system-certs` reads the
operating system's trust store instead of uv's bundled roots.

**Why `==` here, and what it costs.** The plugin runs this release's bundled server, and this file *is* the plugin's copy of the
guidance for it: a package a release ahead of the plugin answers
differently from what you are reading. The cost is that `uv` records that exact
pin, and `uv tool upgrade` (what `agentic-hil upgrade` runs underneath) cannot
move an installation off one. It exits successfully and prints the reason
instead of upgrading, so `agentic-hil upgrade` reports it as
`upgrade_blocked_by_pin`, changes nothing, and asks for no restart. **Move to a
newer release by rerunning the line above from the newer plugin**, not by
expecting `agentic-hil upgrade` to reach past the pin; that reinstall replaces
the recorded requirement. Name any extras on that line as well
(`uv tool install --upgrade "agentic-hil[can]==<that version>"`), because `uv`
records the requirement literally and uninstalls what it was not told about. An
installation the operator wants upgraded on its own from now on takes the
unpinned `uv tool install --upgrade agentic-hil` instead, at the price of the
plugin and the package drifting apart. Then, from the firmware project
directory:

```bash
agentic-hil setup --agent claude
```

`setup` installs the packaged copy of this skill, registers the MCP server with
the verified absolute persistent console-script path, and creates the project
configuration, with every permission granted except the two flashing is
interlocked against. The first two are available alone as
`agentic-hil agent-install --agent claude` (user scope), the last as
`agentic-hil init` (project scope). The registration `setup` writes is the one the
plugin's server stands down for.

Writing the agent's own skill directory and MCP registration is what a host's
permission system is built to stop, so expect it to ask before `setup` runs.
Say so before you call it, then call it in the same turn: the prompt is the
operator's chance to approve and it never appears until something asks for it,
a standing rule for the command prefix, `Bash(agentic-hil setup:*)`, is the
other way to grant it, and a refusal is what tells you to run `agentic-hil init`
and hand over `agentic-hil agent-install --agent claude`. Never end a turn with
the question asked and nothing attempted. That refusal is the host's, not
Agentic HIL's: it carries no `permission_denied` result and no report, and it
stands until the operator lifts it. Never route around it with another shell or
a permission-skipping flag, and never write the rule into the host's settings
yourself.
