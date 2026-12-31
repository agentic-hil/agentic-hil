# Troubleshooting

This page covers the most common Agentic Hardware-in-the-Loop (Agentic HIL) setup and hardware-loop failures. Start with the supported first path from the README: STM32 Nucleo-F446RE, ST-Link, OpenOCD, and Python 3.10 or newer.

Names: the Python distribution/install target, CLI command, repository URL, and MCP server name use `agentic-hil`. Python imports, pytest plugin names, fixtures, and Python examples use `agentic_hil`.

Always inspect the structured result first. The most useful fields are `ok`, `error_type`, `backend_error_type`, `summary`, `likely_causes`, `report_path`, and `log_path`.

Every result on this page is one document, and `agentic-hil` renders it for a person unless something says otherwise: a refusal opens with `Refused: <error_type>`, followed by its summary, the details it carries and its numbered remediation, and `doctor` comes back as a section-by-section report rather than as a document. A refusal that ran something brings back what came back: the nested object under the key that ran it is rendered under that key, and a captured `stdout` or `stderr` is printed the way the tool wrote it, line for line, so the sentence that says why is on the screen without a second command. A pipe and a redirect are rendered the same way, because a wrapper that captures this command and then shows somebody what came back is what almost every caller is. `--json` prints the document itself, unchanged and field for field, and every subcommand takes it: that is the spelling for reading one field with `jq`, for pasting the whole thing into an issue, and for anything that parses this command at all.

## Windows Quick Notes

- If OpenOCD is installed but not on `PATH`, set `debuggers.<name>.executable` explicitly, for example `C:/Program Files/OpenOCD/bin/openocd.exe`.
- Use forward slashes in YAML paths to avoid accidental escape sequences.
- Run `agentic-hil com-ports` after reconnecting USB serial hardware.
- Configure Windows COM devices such as `COM5` under named `com_ports` ids, then use those ids from MCP COM tools.
- Configure PEAK CAN devices under named `can_buses` ids, for example `adapter: "peak"` and `channel: "PCAN_USBBUS1"` on Windows.

## 1. `agentic-hil` Command Not Found

Symptom: the shell or MCP client cannot start Agentic HIL.

Likely cause: Agentic HIL is not installed, `~/.local/bin` is not on `PATH`, or the MCP client starts with a minimal environment.

Fix: all user-local, never with admin rights. Start with the PyPI/pip package:

```bash
python -m pip install --user --upgrade "agentic-hil>=0.30.0"
agentic-hil --version
agentic-hil setup --help
```

The one-line installer is that same fix in one command, and it repairs in place: an installation already on the machine always goes through the package manager again, so when `agentic-hil upgrade` itself fails, or the installation is current but broken, running `curl -LsSf https://agentic-hil.github.io/install.sh | sh` (PowerShell: `irm https://agentic-hil.github.io/install.ps1 | iex`) reinstalls it and re-registers the agent halves out of the fresh copy. It says which it is doing, `upgrading` or `refreshing this current installation`, and an editable development checkout is the one thing it keeps rather than replaces.

If that fails, use `uv` or `pipx` instead:

```bash
uvx --from "agentic-hil>=0.30.0" agentic-hil --version                           # transient diagnostic only
uvx --from git+https://github.com/agentic-hil/agentic-hil@v0.30.0 agentic-hil --version # transient repository check
uv tool install --upgrade "agentic-hil>=0.30.0"                                  # persistent user-local install
```

`pipx run --spec "agentic-hil>=0.30.0" agentic-hil --version` is also only a transient diagnostic; use `pipx install "agentic-hil>=0.30.0"` for a persistent installation. If `agentic-hil` is installed but not found, add the user-level executable directory to `PATH` with `uv tool update-shell` or `pipx ensurepath` and open a fresh shell. If neither `uv` nor `pipx` exists, install `uv` user-locally first (`curl -LsSf https://astral.sh/uv/install.sh | sh`). Never use `sudo pip` or `pip install --break-system-packages`.

Three Linux failures leave no installation behind and are not a broken machine. `error: externally-managed-environment` is PEP 668: Debian and Ubuntu mark the system Python as owned by the distribution and `pip` refuses it, `--user` included, so the pip block above does not apply on those hosts; `uv` and `pipx` install into environments of their own and need no exception. `/usr/bin/python3: No module named pip` is that same block not applying for a plainer reason: Debian and Ubuntu servers, and most minimal container images, ship `python3` without the pip module unless `python3-pip` is installed, so there is no `pip` on that interpreter to run at all, while `uv` and `pipx` bring their own. `invalid peer certificate: UnknownIssuer` from `uv`, or `self-signed certificate in certificate chain`, is a TLS-intercepting proxy: `uv` validates against roots bundled in its binary, while `curl` and `apt` on the same host read the system trust store and keep working, which is what makes the difference recognisable. `uv tool install --system-certs` (older releases: `--native-tls`) points `uv` at that same store. The one-line installers need to be told none of this: an install that fails with one of those messages is retried once against this machine's own store by itself, and says so while it does it. `--system-certs` (PowerShell `-SystemCerts`) skips the first attempt for a host known to sit behind such a proxy, and `--no-system-certs` refuses the retry for an operator who wants that decision made by nobody but themselves. Either way the installer exports `UV_SYSTEM_CERTS` for the whole run and, on Linux and macOS, points `pip` at the system bundle file it finds and names. Prefer `UV_SYSTEM_CERTS=1` in the operator's environment over the flag on a single command line: `agentic-hil upgrade` recognises the same signatures and retries the manager once against this machine's own store by itself (section 14 below), and an export is what spares every later upgrade that second attempt rather than paying for it each time. If `--system-certs` does not help, the proxy's CA is missing from the system trust store itself; installing it there is the fix, and `--allow-insecure-host` or any other switch that disables verification is not a fallback.

Do not store `uvx`, a workspace virtual environment, or a bare PATH command in `.mcp.json` or a user-level MCP registration. Run `agentic-hil agent-install --agent <agent>` for Claude Code, Codex, or OpenCode; it verifies the persistent executable and stores its absolute user-bin path. It is user-wide and needs no project, so it answers this symptom even where the project configuration cannot be written yet; `agentic-hil setup --agent <agent>` runs it first, then binds the project. For another host, review that same persistent executable and configure its absolute path as described in [MCP host configuration](docs/mcp-hosts.md). That verification wants an executable owned by you or by root and writable by nobody else, and it reads group write as another writer only when the group is not your own user-private group (its name is your account's, its gid is your primary gid, and it has no other member), so a `drwxrwxr-x` / `-rwxrwxr-x` layout under a default Debian or Ubuntu `umask 0002` needs no `chmod`; where it does refuse, `agentic-hil doctor` names under `rejected_candidates` which of world write, a foreign group, or ownership by another account it was, and on which path.

The MCP host must start in the firmware project root so Agentic HIL can discover its external authoritative config. If an operator-controlled registration or parent environment sets `AGENTIC_HIL_CONFIG`, it must be an absolute path; do not commit its machine-specific value in repository-controlled `.mcp.json`.

## 1a. The One-Line Installer Stopped Before It Finished

Symptom: `install.sh` or `install.ps1` printed one of its five steps and stopped, or finished without the `agentic-hil` command being reachable.

Every step names itself, so the line it stopped on says which of these it is. Four failures account for almost all of them.

**No Python 3.10 or newer, and Astral's uv installer cannot be reached.** Step 2 says `no uv and no Python 3.10 or newer here` and then fails on the fetch. The script has no third route by design: it will not install a system package manager's Python and it never runs `sudo`. Install `uv` or `pipx` yourself, user-local, or install a Python 3.10 or newer, then run the one-liner again. It is idempotent: a second run re-probes and picks up from where the machine now is.

**`error: externally-managed-environment` (PEP 668), or a Python that has no pip.** The script prints `this Python is externally managed (PEP 668), so pip cannot own it; falling back to uv` and continues into the uv branch by itself, which is the correct resolution: `uv` installs into an environment of its own and needs no exception. A `python3` carrying no pip module at all, which is what Debian and Ubuntu servers and most minimal container images ship unless `python3-pip` is installed, takes that same branch before an install is attempted with it: step 2 says `python3 has no pip module, so pip cannot install with it; falling back to uv`, fetches `uv` when the machine has none, and installs with that. A pip that is there and then fails for some other reason is a real failure and still stops the run with `pip could not install`. If the uv fallback also fails, install `uv` or `pipx` by hand and run the one-liner again. Never reach for `pip install --break-system-packages`; neither script offers it, and it makes the distribution's own Python the thing that breaks next.

**Step 3 says the command does not resolve on `PATH`.** The package is installed and its console script landed in a directory your shell does not look in, so step 3 adds that directory: one line in each startup file your shell reads, each named in the transcript, or on Windows the directory in front of your own `Path` value, with the kind that value already had kept so nothing else in it is rewritten. Bash on Linux reads two, `~/.bashrc` in a new terminal window and its login file in the login shell an ssh session or a console starts, so the line goes in both; if a new terminal window finds the command and a login shell does not, the line is in `~/.bashrc` alone, which is where an earlier installer put it, and running the installer again adds it to the login file. Open a fresh shell and check with `agentic-hil --version`; on Linux and macOS a shell that is already open, the one you ran the installer from included, read its files before the line was there, and running the line step 3 prints in it does the same. A non-interactive shell, such as `ssh host 'agentic-hil doctor'`, a cron job or a CI step, may read none of those files, and cron and CI run a POSIX shell even when yours is fish: call the command there by the full path step 3 prints, or put its directory on that shell's `PATH` first. Run the installer with `--no-path` (`-NoPath` in PowerShell) to keep that edit for yourself: step 3 then prints the exact line and writes nothing, which is also what it does for a file or the value it cannot write. If step 3 printed no directory at all, section 1 above has the wider fix.

**`invalid peer certificate: UnknownIssuer`, or a `curl` or `Invoke-RestMethod` TLS error.** A TLS-intercepting proxy sits between this machine and `astral.sh` or PyPI. The `--system-certs` paragraph in section 1 above is the fix, including why `UV_SYSTEM_CERTS=1` in the operator's environment beats the flag on a single command line, and why disabling verification is not a fallback. On Windows PowerShell 5.1 the script raises TLS 1.2 before it fetches anything, so a TLS failure there is the proxy and not the protocol.

Two things the one-liner never does, so they are never the cause: it writes no project configuration, and it runs nothing with elevated rights. If a step failed after `agent-install` had already run, the package and that agent's registration are in place, and the one line left is `agentic-hil agent-install --agent <claude-code|codex|opencode>` for whichever agent was missed.

## 2. `config_file_not_found` / `config_invalid` / `config_unreadable`

Symptom: `agentic-hil doctor` refuses with one of these `error_type` values, named on the first line at a terminal and under `error_type` in the document.

Likely cause: the automatically discovered config is missing, or `AGENTIC_HIL_CONFIG` is relative, points to a missing file, or selects invalid YAML.

Fix: run `agentic-hil init`, review the file it writes outside the repository (every permission in it is granted except `allow_raw_debugger_commands` and `allow_mass_erase`, which are false so that flashing works), then run `agentic-hil doctor` again. Run `agentic-hil setup --agent <claude-code|codex|opencode>` instead when the agent on this machine is yours to register as well: it installs that agent's skill and registers the MCP server, then does this same project half. Those two are what the refusal itself names first at a terminal; the same refusal read as a document names `project_config_create`, which is the agent's route to the same file. Set `AGENTIC_HIL_CONFIG` only if an explicit absolute-path override is required. Use structured fields such as `field`, `rejected_fields`, `allowed_fields`, `allowed_values`, and `expected_type` to fix schema errors. A refusal that also carries `written_by_release` is not a file to correct: a newer Agentic HIL wrote those keys, and `agentic-hil upgrade` is the fix.

`init` is the project half of `setup`. After a `setup` that failed here, read the user half first: at a terminal it is the `user (agent-install)` line under `Halves`, and in the document it is `scopes.user.ok`. An `ok` user half means the agent skill and the user-level MCP registration are installed and stay installed, so only `init` is left. A configuration refusal never undoes them, and `agent-install` need not run again for this user.

If the refusal is `unsafe_configured_path` on the location rather than the file contents, a component of the path is not what the path claims: a symlink where a real directory is needed, or a file where a directory belongs. `path` names the path and `component` the part of the chain that stopped the walk. Replace it, or move the configuration as `agentic-hil://reference/platform-paths` describes and point `AGENTIC_HIL_CONFIG` at the new absolute path.

**A path is no longer refused for who else could write it.** Until 0.8.0 a Windows ACL walk and a POSIX ownership/mode walk went over every ancestor and refused a path some other principal could write, delete or re-permission. Both were removed: the guarantee they were reaching for (that no *other account on the same machine* can rewrite the policy) was never a requirement of this project, and no ACL could have held it anyway, because the operator owns these files and every ordinary process of that user can rewrite them. `windows_path_trust` went with the check; a configuration that still carries the key is refused by name, and the refusal says what replaced it.

What replaced it is detection rather than prevention. `config_status`, on every tool result, compares the SHA-256 of the configuration this server loaded against the bytes on disk, so an unexpected change is announced instead of prevented; the audit trail records the digest each hardware action ran under; and the file-level deny rules `agentic-hil setup` writes into the agent's own configuration still keep the agent's file tools off the authoritative file. If a refusal on `%APPDATA%` or `%LOCALAPPDATA%` is what sent you here from an older release, upgrade: those folders are no longer inspected at all.

`AGENTIC_HIL_CONFIG` and a chosen `state_root` are the supported way to bind a project to another location, not a workaround. Nothing about a project is second class for using them: a configuration selected by `AGENTIC_HIL_CONFIG` is read exactly like a discovered one (same schema, same validation, same permissions), and `state_root` may be any absolute directory that does not overlap `workspace_root`.

```text
AGENTIC_HIL_CONFIG=C:\Users\<user>\.agentic-hil\projects\<name>-<digest>\config.yaml
state_root:        C:\Users\<user>\.agentic-hil\state
```

Set `AGENTIC_HIL_CONFIG` in the host's user-level, managed, or parent-process environment. Never in a repository-controlled file, because an agent that can edit the file selecting the configuration can select a configuration it wrote.

## 3. `config_invalid` / Workspace Binding Failure

Symptom: `mcp-stdio` exits before serving tools with one of these `error_type` values.

Likely cause: the MCP host started from the wrong project directory, `workspace_root` does not match the project root, or the config authorizes a debugger/process-bridge executable inside the workspace.

Fix: stop and ask the human operator. The operator reviews the external config created by `agentic-hil init`, configures the MCP host's project working directory, and restarts the MCP process. If an absolute-path override is needed, set `AGENTIC_HIL_CONFIG` outside repository configuration. Never replace it with a repository path.

## 4. `debugger_not_found`

For `type: probe-rs`, install native probe-rs 0.32.x and add it to `PATH` or
set the debugger's `executable`. Check that the installation directory has no
`.probe-rs.*` files. For an absent or inaccessible probe, compare `probe_id`
with `debugger_probes_list`, check Linux udev rules or the Windows WinUSB driver,
and close any other session holding the probe. For a wrong chip, set
`target_type` to the chip's built-in probe-rs registry name.

For `type: picotool`, install native picotool and add it to `PATH` or set
`debuggers.<name>.executable`. Recognized releases are 2.0.0, 2.1.0, 2.1.1,
2.2.0, 2.2.0-a4, 2.3.0 and 2.3.1. `picotool_not_found` means it could not be started.
`picotool_version_unsupported` means it did not report a readable 2.x version.

Symptom: `agentic-hil doctor` fails, and the debugger's `check` names `error_type: "debugger_not_found"`. At a terminal that is the `check  FAILED` line under the entry in the `Debuggers` section.

Likely cause: OpenOCD (or pyOCD for `type: "pyocd"`, or STM32CubeProgrammer CLI for `type: "stlink"`) is not installed, not on `PATH`, or the configured `debuggers.<name>.executable` could not be pinned.

Fix: install the debugger tool (`pyocd` comes with the `agentic-hil[pyocd]` extra), then have the operator set `debuggers.<name>.executable` in the authoritative config to an existing host-owned executable outside the workspace. For pyOCD targets beyond the built-ins the CMSIS pack is a second, separate step; see 5a below.

On `type: "esptool"`, `backend_error_type` says which half is missing. `esptool_not_found` means there is no `esptool` console script beside the Python the server runs on and none on `PATH`, or `executable` names nothing that exists: install the `agentic-hil[esptool]` extra into the installation the server runs from (section 14 below), which puts esptool where the entry finds it by itself. `esptool_version_unsupported` means the esptool found is not 5.x: `version` on the result is the version it reported. esptool 4 spells its commands and its success lines differently, and a 6.x prints lines nobody here has read yet, so both are refused before a port is opened rather than read against markers they do not print.

The same `error_type` out of `agentic-hil init`, `agentic-hil adopt-hardware`, or `agentic-hil debugger-probes` on a project that has no configuration yet, is about bootstrap discovery rather than a configured entry, and there it means neither toolchain is on the host: discovery uses STM32CubeProgrammer's CLI where it is installed, and otherwise enumerates the ST-Link out of this host's USB serial inventory and drives it with the `openocd` on `PATH`. Installing OpenOCD alone is enough, and is the smaller of the two. That refusal carries `tools_searched`, which says which binaries were looked for and where each resolved, and `discovered_by`, which says which of the two enumerations answered. A `debugger_not_found` from a configured entry is the paragraph above and carries neither: it is about the one executable that entry resolves to.

On that OpenOCD path the USB serial inventory is what enumerates the probes, and it is a real reading rather than an authoritative count: it reaches an ST-Link only through the virtual COM port a V2-1 or a V3 publishes, so a standalone ST-LINK/V2, or any probe with no VCP, can be attached and never appear in it. One visible ST-Link is bound anyway, because that is what lets `agentic-hil init` from the project root reach a working bench on a host with OpenOCD and nothing from ST, and the blind spot is named on the result rather than turned into a refusal: the discovery answer and the generated `debuggers.<name>` entry both carry `discovered_by: usb_serial_inventory`, `probe_inventory: incomplete` and the sentence saying which serial was bound and what that reading cannot see, and `agentic-hil init` and `project_config_create` repeat it in a step of their own. Where a probe the inventory cannot see is attached beside the visible one, name the intended board with `agentic-hil adopt-hardware --probe-id <serial>`; where an authoritative count is what matters, install STM32CubeProgrammer, whose own listing reads the serial off the probe itself. Two or more visible probes are `ambiguous_hardware` as on either enumeration, and a reading with no ST-Link in it at all is `probe_inventory_incomplete`: there is nothing to bind and nothing to conclude, so `agentic-hil init` writes an unbound placeholder and does not tell you to attach a bench that may be plugged in already.

Once the project has a configuration, `agentic-hil debugger-probes` answers through the configured backend, and on `type: openocd` it lists the attached ST-Link probes from the same USB serial inventory bootstrap reads, with `discovered_by: usb_serial_inventory` on the result. OpenOCD has no probe listing of its own and this one names an ST-Link and nothing else, so an entry whose `interface_cfg` names another adapter is refused `not_supported` and says so, rather than answered with an empty list that would read as no probe attached. An inventory that could not be read at all is `probe_discovery_failed` for the same reason. Nothing here says a word to a board: the ids come from the USB descriptors the probes published to the host, which is the same string OpenOCD selects the probe by.

## 5. `debugger_config_not_found`

Symptom: `backend_error_type` is `interface_config_not_found`, `target_config_not_found`, or `config_file_not_found`.

Likely cause: OpenOCD cannot find `interface/stlink.cfg` or `target/stm32f4x.cfg`, or the target config does not match the installed OpenOCD layout.

Fix: verify OpenOCD's script directory. `interface/stlink.cfg` and `target/stm32f4x.cfg` are search names that OpenOCD resolves itself, so the configuration accepts them without a file here and this failure means the installed OpenOCD found no script tree where it looks. Install the scripts, point `OPENOCD_SCRIPTS` at them, or name the files in the authoritative config by absolute path, outside the workspace. Do not write scripts under the system temporary directory and point the config there: that path is refused at load, because it stops describing the bench at the next reboot.

## 5a. `target_type_invalid` (pyOCD): the CMSIS pack is missing

Symptom: a pyOCD call returns `error_type: "target_type_invalid"`, or `agentic-hil doctor` reports `debuggers.<name>.target_support.status: "unsupported"` (at a terminal, the `target_support  unsupported` line under that entry in the `Debuggers` section). pyOCD's own message is `Target type <name> not recognized`.

Likely cause: the configured `target_type` comes from a CMSIS device-family pack that is not installed on this host. Most vendor parts, including the whole STM32F4 family, are not built into pyOCD; `pyocd list --targets` shows `pack` in its Source column for them.

Fix: run the commands the result carries in `install_commands`, as a deliberate host setup step:

```bash
pyocd pack find stm32f446         # GLOB; shorten it to widen the search
pyocd pack install stm32f446retx  # downloads the pack from the vendor index
pyocd pack show                   # what is installed now
```

Agentic HIL never runs these. `pyocd pack install` fetches over the network, and a background download nobody asked for is precisely what this documentation gap once caused. Do not reconstruct a pack from hand-downloaded `.pdsc` files.

Installed packs live in `cmsis-pack-manager`'s data directory (`%LOCALAPPDATA%\cmsis-pack-manager\cmsis-pack-manager` on Windows, `~/.local/share/cmsis-pack-manager` on Linux). `CMSIS_PACK_ROOT` is a different thing (pyOCD reads it only for CMSIS-Toolbox `cbuild-run` projects) and does not relocate that cache.

`doctor` distinguishes three answers, and only one is a failure: `unsupported` means the backend enumerated its target types and this one is absent; `undetermined` means this host could not answer at all (no toolchain, or the enumeration failed) and stays green with `undetermined_reason` saying why. Full detail: `agentic-hil://reference/target-support`.

## 5b. The board was plugged in after `setup` ran

Symptom: the configuration holds `probe_id: null`, `executable: null`, `target.controller: "unknown-controller"` and no `com_ports` entry. `agentic-hil doctor` skips the debugger check, reports the bench as unbound under `Bench binding` and exits non-zero.

That exit code is what it says it is: no test plan can run against this file yet, and a green `doctor` over it used to send a newcomer straight into a refusal from the first plan they wrote. The document carries the same fact in fields a script reads: `bench_binding.ok` is `false`, `bench_binding.unbound` names each device the file declares and does not identify (the `debuggers` section with no toolchain behind it, and each `com_ports` entry with no `device`), `bench_binding.next_step` carries the command, and `unhealthy` lists which checks decided the verdict. A `target.controller` still at the placeholder is reported under `bench_binding.placeholders` and decides nothing: nothing routes through that key, so it refuses no call.

`agentic-hil setup` and `agentic-hil init` run this same check and keep the configuration anyway. Writing that file with nothing attached is what they are for, and rolling it back over the state it was asked to produce would be the worse of the two answers; they report the absent bench in their own headline instead. They read a probe or a serial port this account may not open (`device_access`, section 6) and a standing incident on this bench the same way: the file stays, and the finding is reported. Every other `doctor` finding rolls the file back.

Likely cause: `setup` discovers hardware once. It ran while nothing was attached, so `init` wrote the skeleton with placeholders. That is the ordinary case, because installing the tool and connecting the board are two separate moments. `init` now looks whatever else is in the workspace (it used to look only when the project shipped an `agentic-hil.config.example.yaml`, so on a fresh installation these placeholders could also mean nothing had been looked for), and its result names what discovery answered under `hardware_discovery`. Check that first, because a probe that was attached and refused reads differently from one that was not there.

Fix: attach the board and carry it in. Do not retype the values, and do not reach for `init --force`, which discards whatever a person has set since (every narrowed permission included, which it then lists in its result).

```bash
agentic-hil adopt-hardware --dry-run   # what it would fill in
agentic-hil adopt-hardware
agentic-hil doctor
```

Three commands, three rules, and that is the whole model:

```text
adopt-hardware   refresh the hardware, everything else stays
grant / revoke   move one permission, everything else stays
init --force     start over, everything goes
```

It fills in the probe serial, the backend's executable, the detected controller and the COM device the probe exposes, but only where the file has nothing there. A key that already holds a value comes back under `kept` with what the hardware says beside it, never overwritten, and no permission is touched. With more than one probe attached it refuses and lists the serials; name one with `--probe-id`. With more than one debugger or COM port configured, `--debugger` and `--com-port` say which entry this is about.

Three things it will not do. `debuggers.<name>.type` decides which program drives the board, so a discovered ST-Link toolchain is not written into an entry whose type is `openocd`; the result says so and names the entry. That one line is the only edit the workflow above can need, and it is the one field that is not a board's identity. A `com_ports` entry it creates arrives with every permission `false`: writing to a port stays yours to grant. And an entry that already names a probe is never repointed at a different attached one: that answers `hardware_mismatch` and writes nothing, because the controller, the COM device and the toolchain path all describe the attached board and carrying them beside another board's serial would give you a configuration pointing at two boards at once.

It reads the probe the way every other command here reaches hardware, so `device_busy` means a board an MCP server, a `test-reactor` run or another terminal is holding: close that first rather than retrying. `resource_quarantined` means this bench has unresolved cleanup: `agentic-hil recover`, once you know the bench is in a safe state.

An agent does the same over MCP with `project_config_adopt_hardware`, which needs `permissions.allow_config_description_write`. Without it the call is refused and still returns the exact keys and values, so what you get is one command to run rather than a serial to transcribe.

A running MCP server does not see the change yet: it parsed the file at startup. It no longer has to be restarted for this. Ask the agent to call `project_config_reload_description` (no arguments), and it re-reads `target`, `debuggers`, `com_ports` and `can_buses` from the file. It re-reads **no permission at all**, so a device that server has never seen arrives with none: it can be probed and read, and flashing, reset, mass erase and COM/CAN writes on it wait for a restart. `agentic-hil config-reload` shows what that call would take from this file and refuses the same way if the file no longer loads. A permission you changed, and anything outside those four sections, still needs the server restarted.

## 6. `adapter_not_found`

Symptom: OpenOCD starts but Agentic HIL reports `error_type: "adapter_not_found"`.

Likely cause: the debug probe is not connected, the USB cable is charge-only, a driver/udev rule is missing, or another process owns the probe.

Fix: reconnect with a data-capable USB cable, close other debugger sessions, check OS drivers or udev rules, then run `agentic-hil doctor` and probe again.

With `backend_error_type: "adapter_access_denied"` the probe is attached and this user may not open it: OpenOCD printed `LIBUSB_ERROR_ACCESS`. On Linux, add the user to the group the probe's udev rule gives its USB device to (`plugdev` on Debian and Ubuntu), or install that rule, and log in again. `ls -l` on the probe's node under `/dev/bus/usb` shows the group it needs.

`agentic-hil doctor` asks this before any hardware call does. On Linux it finds the configured probe's USB device node the way discovery does (the probe's USB identity under `/sys/bus/usb/devices`, narrowed by `probe_id`), asks the kernel whether this account may open it for reading and writing, and opens nothing. The probe half is Linux-only, because that sysfs tree is where the node comes from and macOS has no equivalent of it; the serial port half below answers everywhere off Windows. An entry that pins no `probe_id` is answered only where its backend opens an ST-Link (`type: stlink`, or `type: openocd` with an `interface_cfg` from the `stlink` family), because that is the one probe identity this check recognises and the sole attached ST-Link is not a pyOCD or CMSIS-DAP entry's probe. A node it may not open fails `debuggers.<name>.device_access` with `error_type: "device_access_denied"` and exits non-zero. The check names the node, its owner, group and mode, and where this account stands: `account_in_group: true` with `login_in_group: false` means the account joined the group after this login began, and logging in again (a new SSH session or desktop login) is the whole fix. A node owned by `root:root` is one no udev rule applies to, so joining a group changes nothing until the rule is installed and the probe replugged. Do not `chmod` the node or run as root: udev recreates the node on the next plug, and a run as root leaves files in the state root this account cannot change. `agentic-hil init` runs the same check after it binds a probe and a port, keeps the file it wrote, and repeats the check's sentences as warnings. A probe that is not on USB on this machine gets no check, and `doctor` says of it what it said before.

## 7. `target_not_detected`

On RP2040 and RP2350 through picotool, check `probe_id` against the port's
USB serial in `com_ports_list` while the application runs with USB stdio.
Enter BOOTSEL manually when the firmware lacks the `pico_stdio_usb` reset
interface. For RP2040 on Windows, check the WinUSB binding to **RP2 Boot
(Interface 1)** in Zadig. On Linux, check picotool's udev rules. Close other
picotool invocations or IDE extensions holding the USB interface.

Picotool 2.0.0 leaves the chip family unknown while the board is running. If
`target_type` is configured, use `reset_target` in `halt` mode to enter BOOTSEL
before flashing, or use picotool 2.1.0 or newer. With picotool below 2.3.0 on
Windows, enter BOOTSEL with `reset_target` in `halt` mode before flashing a
running RP2040.

Symptom: `probe_target` returns `ok: false` with `error_type: "target_not_detected"`.

Likely cause: target power is missing, SWD is disabled by firmware, jumpers are wrong, the board is held in reset, or the config is for the wrong target family.

Fix: confirm board power, keep `target/stm32f4x.cfg` for Nucleo-F446RE, disconnect other debug tools, power-cycle the board, and probe again before flashing.

On an ESP32 through esptool it means esptool opened the serial port and the chip's ROM bootloader never answered. esptool reaches that bootloader by pulling the chip's EN and IO0 pins through the bridge's RTS and DTR lines, so check, in this order: that `com_ports.<name>.device` is still the ESP32 board's bridge (`agentic-hil com-ports`), that nothing else holds the port, that the board is powered from a supply that carries the flash write (a camera module on a thin USB cable often is not), and that the board has the auto-reset circuit at all. A board without it, or one whose circuit does not pull IO0 low in time, is put into its bootloader by hand: hold BOOT (IO0) while pressing RESET (EN), release both, and probe again. Do not run esptool without `--port` to find the board: its port scan resets every board it reaches.

Not the same as `target_state_unconfirmed`, which is what a toolchain that exited without confirming what it did produces. `operation_result` in that result names which confirmation lines arrived and which did not. This one is the backend's own report that it reached the adapter and nothing answered, so it refuses retry-safe and the bench stays in service; that one places the abort point nowhere, quarantines, and is settled by the physical check in its `quarantine_guidance` rather than by another probe.

## 8. `permission_denied`

Symptom: an MCP tool returns `error_type: "permission_denied"`.

Likely cause: the authoritative config disables that action or does not name the resource.

Fix: stop and ask the human operator to review the authoritative config. Do not work around the result with raw OpenOCD, direct COM-port tools, direct CAN access, or shell commands.

## 8a. A Permission Is `false` And The Agent Cannot Reopen It

Symptom: a permission in the configuration is `false` (`can_buses.<name>.allow_write`, `debuggers.<name>.allow_flash`, `permissions.allow_config_permissions_write`), and the only route out that an agent can reach is shut. `project_config_set` refuses with `permission_widening_denied`, because it writes `false` into a permission and no other value.

Likely cause: the configuration was generated before permissions became open by default, or somebody narrowed it since. `agentic-hil init --force` does clear it (it regenerates the whole file with every permission granted), but it is a reset rather than a repair, and it takes the baudrate, the `resource_id`, the `state_root` and every artifact root with it. It names every permission it reopened this way in its own result, so a `--force` run for some unrelated reason cannot reopen a narrowed bench silently.

Fix, in your own terminal in the project root:

```bash
agentic-hil grant can_buses.dut.allow_write
```

That opens the one permission it names and touches nothing else in the file: the baudrate, the `resource_id`, the `state_root`, the artifact roots and every other setting stay as they were. `agentic-hil revoke <key>` closes one again. Several keys may be named in one command and are applied together or not at all.

Three commands, three rules, and that is the whole model:

```text
adopt-hardware   refresh the hardware, everything else stays
grant / revoke   move one permission, everything else stays
init --force     start over, everything goes
```

* **Do not delete the configuration to get an open one back.** It works, and it costs you every setting in the file, the same bill `init --force` comes with. Removing that trap is what this command is for.
* **Which key?** Name anything that is not a permission and the refusal prints every permission key your configuration actually has, entry names included. Both `can_buses.dut.allow_write` and the long `can_buses.dut.permissions.allow_write` are accepted.
* **Restart the MCP server afterwards.** A running server parses permissions once, at startup, and `project_config_reload_description` re-reads devices and deliberately no permission. Until that restart the agent keeps being refused with the old value; the command's own result says so.
* **`permission_change_in_open_run`** means something on this machine is holding the bench: a run, a COM or CAN session, another terminal. Permissions do not move under an active hold. `agentic-hil lease-status` names the holder; wait or ask for it to be closed, then repeat the command. `agentic-hil init --force` answers `config_write_in_open_run` under the same rule and for the same reason (a regeneration replaces every permission, baudrate and device binding those holds were taken under), and it refuses before reading the board, so nothing on the bench is touched to reach the answer.
* **It is a command, not a tool.** An agent cannot run it and will not find it in any tool list. When an agent reports that a permission is missing, it is asking you for this line.

## 9. Artifact Not Found Or Fails Validation

Symptom: `flash_firmware` returns `artifact_not_found` or `artifact_validation_failed` with fields such as `allowed_root: false`, `allowed_extension: false`, `elf_header: false`, `hex_parseable: false`, or `bin_size_plausible: false`.

Likely cause: the firmware was not built, the path is wrong, the artifact is outside configured `artifacts.allowed_roots`, the extension is not allowed, or the file is not a valid firmware artifact.

Fix: build first and flash `.elf`, `.hex`, or `.bin` from an allowed root. On `allowed_root: false`, read what the configuration lists: a generated one says `["."]` and permits the whole workspace recursively, while a configuration written before 0.8.0, or one that omits the key, permits `build` alone, which no CLion, PlatformIO, or Zephyr tree builds into. Setting `allowed_roots: ["."]` is the one edit that covers every build layout; it is not a permission and it does not reach outside `workspace_root`. Only extend `allowed_extensions` if the project intentionally produces that format.

A refusal with `allowed_root: true` and `within_workspace: false` is a different fault: the build directory is a symlink or junction pointing outside `workspace_root`, so the path only looks contained. Build inside the workspace, or move `workspace_root` to where the build really lands. No configuration key relaxes containment, so widening `allowed_roots` will not help here.

## 10. `flash_failed`, `verify_failed`, `reset_failed`, Or `timeout`

Symptom: probe works, but flashing, verification, reset, or a debugger action times out.

Likely cause: the image does not match the target memory layout, flash is locked, the target is unstable, reset wiring is wrong, the wrong OpenOCD target config is used, or `debuggers.<name>.timeout_s` is too low.

Fix: inspect `log_path`, confirm the artifact matches the target, power-cycle the board, then retry probe before retrying flash. Increase `debuggers.<name>.timeout_s` only when the operation is valid but consistently slow.

An ST-Link `flash_failed` can describe either a first hot-plug download failure after erase messages or an image outside the part's memory range. Both recorded cases can end with `Error: failed to download  Sector[0]` and `Error: failed to download the File`, so those words alone cannot distinguish them. Inspect `programmer_output` and follow the result's own `remediation`; treat the board as holding an indeterminate image until programming and verification succeed.

Not this: `error_type: "debugger_command_rejected"`, which carries `target_contacted: false` and the `rejected_commands` OpenOCD would not run. OpenOCD stopped inside its own interpreter, before it opened the probe, so the board was never driven and there is nothing on it to inspect, power-cycle or recover. The named commands are either unknown to the installed OpenOCD or belong to its run stage and were reached before `init`; check the version `debugger_info` reports, and the scripts named by `interface_cfg` and `target_cfg`.

Not this either: `error_type: "flash_erase_failed"`, which is section 10a.

On an OpenOCD bench, an `Error:` line in the log is not by itself the reason a step was refused. A run that exits 0 and prints the success marker this server `echo`es after the operation (`AGENTIC_HIL_RESULT:<tool>:ok`) is a success: OpenOCD stops evaluating its command string at the first command that fails, so the marker after `reset run`, `program ... verify` or `targets` is OpenOCD saying that command returned success. Lines like `Error: Error setting register pc`, which the Ubuntu 24.04 build of OpenOCD 0.12 writes on `reset run` over hla_swd once the core has already restarted, arrive on the successful result as `backend_warnings` (verbatim, with the summary saying how many) instead of turning it into `reset_failed`. So a `reset_failed` here is a run whose marker is missing or whose exit code was not 0, and it is worth reading the log for which of the two it was. A successful reset that carries `backend_warnings` every time is worth reporting against the OpenOCD build, not against the reset line.

## 10a. The First Flash After Power-Up Is Refused At The Erase

Symptom: `flash_firmware` on an ST-Link fails with `error_type: "flash_erase_failed"`, and `programmer_output` in the result ends:

```
Erasing memory corresponding to segment 0:
Erasing internal memory sectors [0 5]
Error: failed to erase memory
```

The part was identified, the voltage and SWD frequency in the same transcript are normal, and an immediate second attempt programs and verifies in a couple of seconds. The pattern repeats every session, and the failures take about the same time as each other.

What it means: the device refused to erase the sectors this image covers. It is not a reset failure and not a probe failure. The measured case is a core still executing from flash when STM32CubeProgrammer connects in hot-plug mode: a hot-plug connect leaves the target running, so the firmware already on the board is still fetching instructions out of the memory the erase is clearing, and it interferes with it, which is why it hits the first flash after power-up and not the retry a second later. Halting the target first does not help here: STM32CubeProgrammer reboots the target on every invocation of the CLI, so a halt from an earlier call has not survived into the flash call. The other cause worth checking is protection over those sectors: read-out protection, write protection or PCROP.

What it says about the board: a refused erase does not prove the board was left untouched, so `flash_firmware` treats the flash as unconfirmed and opens a `debugger_result_unconfirmed` incident whichever reading applies. `erase_abort_point` is a diagnostic reading of the transcript, taken rather than from the exit code, with `evidence_line` naming the line it was read from. `erase_refused_effect_unconfirmed` means the refusal is there and no line reports a write completing, but the transcript does not establish that no sector was erased before the refusal, STM32CubeProgrammer's progress and download lines are not guaranteed across versions, quiet or piped output and abort paths, and `failed to erase memory` also covers a protection refusal that can strike after unprotected sectors in the same range have already been erased. `flash_change_underway` means a line says a phase had started, so flash is neither the old image nor the new one; `abort_point_unreadable` means the transcript does not place the failure at all. This is an ordinary `debugger_result_unconfirmed` incident that owes no gate. A bare `flash_firmware` call is its own implicit single-action run, so its incident ends the moment the call ends, in one of two ways the result names. Where the run's reset into halt and re-probe confirm, its recovery settles the incident and the result carries `recovery.incident_resolved: true`; where the bench's policy or the probe's grants withhold that reset (section 13), or the reset or the re-probe does not confirm, the incident is stood down and the result carries `incident_stood_down`. Both endings return `quarantined: false`, and the bench is handed back automatically. A call made inside a declared run (`bench_run_start` … `bench_run_stop`) is different, the run owns the hold, so the failed result stays `quarantined: true` with no `incident_stood_down` and the declared run keeps the probe until `bench_run_stop`, whose run teardown ends the incident in one of the same two ways and names which in its own result. Either way the incident owes nobody a signature, because it does not stand: `lease-status` and `hardware_lease_status` report `incident_stands: false`, including inside a declared run whose results still say `quarantined: true`, and both recovery routes ask that first, so `hardware_recover` and section 13's `recover --confirm-safe-state` both answer `nothing_to_recover: true`, and the next flash is accepted without any recovery step. The signature is owed only for an incident that stands: a broken audit. What does not change is that the board holds an indeterminate image until a retry programs and verifies it, so a retry taken as proof that nothing was erased is the one reading to avoid.

Durable fix: set `debuggers.<name>.connect_mode: under_reset` on that probe, which makes the flash connect with STM32CubeProgrammer's `mode=UR` and holds the target in reset while the probe attaches, so the core never runs during the erase. It needs the probe's reset line wired to the target's NRST, which an on-board ST-Link on a Nucleo has. The key is read by `flash_firmware` alone (a probe stays hot plug because it is the least intrusive call and erases nothing), it is read only by `type: stlink` (OpenOCD takes the same effect from the scripts named by `interface_cfg` and `target_cfg`, and this server sets nothing of the kind for pyOCD, so both refuse the value at load instead of ignoring it), and a running server picks it up the way it picks up any other device description, through `project_config_reload_description` or a restart. Full description: [The Authoritative Configuration](docs/configuration.md#connecting-under-reset).

If the refusal repeats even under reset, read the option bytes yourself (`STM32_Programmer_CLI -c port=SWD -ob displ`) and look at the protection over the sectors the image covers, rather than at the reset line.

Workaround until the configuration change reaches the bench: flash again immediately. There is nothing to recover first and the retry is simply accepted, a bare call's incident has already ended with its call, and a retry made inside a declared run is one the bench lets through while the run keeps the hold until `bench_run_stop`. The retry is what has always worked on this pattern, and it works for the same reason the fix does, one attempt later. The refused erase leaves the flash unconfirmed rather than provably untouched, so read the retry as writing over an unknown image, not as a free retry on a board you have proved is clean. Until then it belongs in the plan rather than in somebody's memory.

Not this: raising `debuggers.<name>.timeout_s`, or a new artifact. A failure whose duration is the same every time is not a slow operation running out of time, and the identical image that failed goes on to flash successfully seconds later.

On OpenOCD and pyOCD: the same `error_type` means the same thing, read off the tool's own words rather than off STM32CubeProgrammer's. OpenOCD reports `Error: failed erasing sectors <first> to <last>` and pyOCD `C flash erase sector failure (address <address>; result code <code>)`, and until those phrases were read the failure landed in the broad `flash_failed` bucket, or, when the transcript happened to carry an ordinary line about a reset that worked, was reported as a failed reset. The device-side reading above holds unchanged: the flash contents are unconfirmed, protection over the sectors is the cause worth checking, and the reset line is not. The remedy differs, and the shipped entry each result carries says how: neither backend has the hot-plug retry or `connect_mode`, which are ST-Link's, and each has a sector map of its own to check, OpenOCD's flash bank from the script named by `debuggers.<name>.target_cfg` and pyOCD's from the CMSIS pack behind `debuggers.<name>.target_type`, which `agentic-hil doctor` reports on.

Do not grant `allow_mass_erase` to force it through. That permission makes this service refuse flashing outright, and a mass erase answers a protection refusal by erasing the whole device.

## 10b. `not_supported`: A Debug Tool Is Refused On This Backend

Symptom: a `debug_*` call comes back `ok: false` with `error_type: not_supported` and a summary that begins "Typed debug sessions on the stlink backend run on a GDB server, and this debugger has none configured or found".

First, check which half you actually need. On `type: stlink` and on `type: pyocd` the three symbol tools work without a session: `debug_symbol_info` says where an allowed symbol is and how large it is (it opens no probe at all, resolving out of the ELF a confirmed `flash_firmware` put on the board), and `debug_symbol_value` and `debug_dump_symbol_ihex` read those bytes off the target with the backend's own memory read, STM32CubeProgrammer's `-r` or pyOCD's `savemem`. If the step wanted a value out of RAM, a coverage buffer or a counter, that is the tool, and nothing about the bench has to change. Flash the ELF through `flash_firmware` first, keep the symbol in `debug.allowed_symbols`, and have `debug.gdb_executable` name a GDB that reads that image, because the resolution both backends run first is a GDB against the file.

Those reads connect with the least intrusive connect each tool documents, because a read that reset the target would destroy the RAM it was asked for: `mode=HOTPLUG` on STM32CubeProgrammer, which attaches to the running core rather than resetting it, and `--connect attach` on pyOCD, which is the one of its four connect modes (halt, pre-reset, under-reset, attach) that its own documentation describes as connecting to a running target without halting cores. On pyOCD the read also disables the target pack's DebugCoreStart sequence (`-O pack.debug_sequences.disabled_sequences=DebugCoreStart`): that sequence enables core debug with a write that clears the halt request, so a core `reset_target` had halted used to run again at the next read, and two reads after a reset into halt returned different values while the reset reported the halt confirmed. A halted core now stays halted across the reads, and a running one keeps running. Neither reads `debuggers.<name>.connect_mode`: on `type: stlink` that key belongs to the flash, and on `type: pyocd` it reaches nothing at all, which is why `under_reset` is refused there when the file is loaded.

The session half is breakpoints, continue, halt, stop reasons, and the session lifecycle around them. Those are GDB operations, and STM32CubeProgrammer's CLI is not a GDB server, so on `type: stlink` they run on ST-LINK_gdbserver, the GDB server STM32CubeCLT installs beside the CLI. The refusal means this debugger has none: `debuggers.<name>.gdb_server_executable` is not set, and none was found beside the configured STM32_Programmer_CLI or elsewhere on the host when the configuration loaded. `type: pyocd` always serves that half, through `pyocd gdbserver`. On either backend, a session answers the same tools with the same payloads as on OpenOCD, and while it is open the three symbol tools read through it rather than through the sessionless read.

The same split decides what a test plan may carry, and a plan is answered before its first step rather than by a step that fails halfway: `dump_memory` and `read_symbol` need no `debug_start` before them on a backend that serves those reads with no session, and a plan carrying a step this bench serves neither way is refused at preflight, naming the backend, the step and its number, which reads that backend does serve, and the same changes described next.

Fix, when a session is what the step needs: the probe is not the problem, and there are two ways to a session on it. The smaller keeps `type: stlink`: install STM32CubeCLT, whose ST-LINK_gdbserver is found by itself beside its own STM32_Programmer_CLI, or name the server as `debuggers.<name>.gdb_server_executable`. Sessions then run with the GDB `debug.gdb_executable` names, and flashing, probing and reading are unchanged. The other changes the stack: the probe STM32CubeProgrammer drives is one OpenOCD drives too. Change `debuggers.<name>.type` to `openocd` and give it the interface script for that probe (`interface/stlink.cfg`) and the `target_cfg` for the part, such as `target/stm32f4x.cfg`.

Either is one `project_config_set` call behind `allow_config_description_write`: `debuggers.<name>.gdb_server_executable`, or `debuggers.<name>.type` together with the fields the new backend requires, landing whole or refused naming what is missing. Which stack a bench runs is the operator's decision, so an agent reports the change and gets the word before making it. A running server picks the change up through `project_config_reload_description` or a restart.

What the move to OpenOCD costs, before you make it: OpenOCD has to be installed and reachable, by PATH or `debuggers.<name>.executable`. A typed debug session is GDB, so `debug.gdb_executable` has to name one that speaks this target, such as `arm-none-eabi-gdb`. A `connect_mode: under_reset` on that debugger has to go, because OpenOCD refuses the value at load with `config_invalid` and takes the same effect from a `reset_config` line in the scripts instead. And the part stops identifying itself: STM32CubeProgrammer reports the device name on every connect, while OpenOCD is told what the part is by `target_cfg`, so a wrong script fails to detect the target rather than adapting.

Not this: swapping the probe, or reaching for `openocd`, `gdb`, `ST-LINK_gdbserver`, `pyocd commander` or `st-util` directly to get a breakpoint anyway. The probe already on the bench is the one the way out uses, and a raw debugger command takes it out from under this service's coordination and leaves no record of what ran.

On `type: esptool` every tool in this group is refused, the symbol reads included, and there is no setting that changes it: esptool reaches an ESP32 through its ROM bootloader over the serial line, which is not a debug interface to the CPU, and it flashes binary images, so there is never an ELF on file to resolve a symbol from. What the bench does serve is flashing, `reset_target` mode `run`, mode `halt` (which holds the chip in its ROM bootloader with the application stopped), `probe_target`, and the board's console through the COM tools. A step that needs a breakpoint or a memory read on an ESP32 needs a JTAG adapter and a debugger backend for it, which this release does not have; report the step as unavailable on this bench rather than running `esptool`, `idf.py monitor`, `openocd` or a GDB yourself.

## 11. COM Port Does Not Work

Symptom: COM tools cannot start a session, return permission errors, or read no expected serial text.

Likely cause: the port is not configured under `com_ports`, the device name is wrong, the baud rate is wrong, another program owns the port, or serial access permissions are missing.

Fix: run `agentic-hil com-ports`, have the operator add only the approved project port to the authoritative config, close other serial monitors, and use MCP COM tools with the configured `port_id`.

Linux permission note: if opening the device fails with a permission error, the user typically needs membership in the `dialout` (Debian/Ubuntu) or `uucp` (Arch) group, or a udev rule for the adapter. This is the one setup step that may genuinely need an administrator once; Agentic HIL itself never needs admin rights. `agentic-hil doctor` checks it without opening the port: off Windows it asks the kernel whether this account may open each bound port for reading and writing, at the tty a `/dev/serial/by-id` link names, and fails `com_ports.<name>.device_access` with the node, its group and whether logging in again is the fix, as section 6 describes for the probe.

`com_port_not_bound` is the separate case: the port is configured, and its `device` is empty because `agentic-hil init` wrote the project profile's ports without a bench attached. The plan or the call is right and the file is not filled in. The refusal names the exact command for this bench under `next_step`: `agentic-hil adopt-hardware` writes the device together with the adapter's serial number and USB ids. Because adoption selects a debugger before it reads the board, that command names one with `--debugger <name>` where the bench declares several, and on a bench that declares no debugger at all it sends you to fill `com_ports.<name>.device` by hand instead, since adoption cannot run there. Do not delete the entry; that turns a precise refusal back into `com_port_not_configured`.

## 11a. The COM Port Moved To Another Board

Symptom: `com_session_start` refuses with `error_type: "com_port_identity_mismatch"`, usually right after a second adapter was attached, after a replug, or after a reboot with both boards in.

What it means: the entry is fine and the *name* is not. `/dev/ttyACM0` and `COM7` are an enumeration order (which device the host saw first), so attaching a second ST-Link can move a board from `ttyACM0` to `ttyACM1` and give the vacated name to the other one. The refusal says `expected_serial_number` (what the configuration names, and `expected_from` says where), and `found_serial_number` (the adapter actually behind that name now). Nothing was opened and nothing was written to either board.

The refusal is the good outcome. Without it an unchanged configuration keeps working against a board nobody meant, and a flash, a reset or a `com_write` goes there with nothing in the result saying so.

Fix: read `expected_device`. When it is present, the board this entry names is still attached under that name and the entry's `device` is simply out of date: set `com_ports.<id>.device` to `expected_device` (an agent does it with `project_config_set`, the refusal's `next_step` names the key and the value), then call `project_config_reload_description`. `agentic-hil adopt-hardware` does not repair this: it fills only keys that are unset, and keeps a `device` that is set. When it is absent, the named board is not attached at all: plug it in, or work on the board that is there by naming its own entry.

Do not point `serial_number` at the serial that was found, and do not delete the key. That turns the one check that noticed into agreement with whatever happens to be plugged in.

Preventing it: name ports so the name cannot move.

- On Linux, set `device` to the udev symlink: `/dev/serial/by-id/usb-STMicroelectronics_STM32_STLink_<serial>-if02`. It is built from the vendor, the product and the device's own serial, so it follows the board. `agentic-hil com-ports` lists it as `stable_device` next to each port, and `adopt-hardware` writes it.
- On both platforms, set `serial_number` to the adapter's USB serial (on a Nucleo the same serial `probe_id` carries). This is what makes the machine-wide lock follow the board rather than the name, and it is what the check at open time compares. Windows has no openable stable device name, so there `device` stays `COM5` and this key carries the identity by itself.
- `agentic-hil doctor` names every port that has neither, under `warnings`, and every `com_ports` entry reports its `identity_source`. Under `version: 1` and `version: 2` such an entry keeps working exactly as before; it is simply identified by something the host can reassign.
- From `version: 3` on the warning is a property of the file instead. An entry there must carry a `serial_number`, a `resource_id` or a `/dev/serial/by-id/...` device name, or else declare what identifies it with `identity_source`: `vid_pid` (or `vid`/`pid`) for an adapter that publishes USB ids but no serial number, `device` for one that publishes neither. An entry with none of those refuses the file at load rather than being warned about.

An entry that names no hardware is not checked at all, and neither is one whose port the host does not enumerate (a pseudo-terminal, a URL handler) or one whose adapter reports no serial. Those say so in the result's `identity` block rather than guessing.

### `config_invalid` on a `com_ports` entry under `version: 3`

Symptom: a configuration that loaded yesterday refuses to load after `version:` was raised to `3`, naming a `com_ports` entry and `agentic-hil adopt-hardware`.

What it means: that entry is identified by its device name alone (`COM7`, `/dev/ttyACM0`), which is an enumeration order rather than a board. Version 3 is the version under which that is not enough. The loader cannot ask the machine whether this particular adapter has a serial number to write down, because a configuration is read on hosts with nothing attached, so the file has to carry the answer.

Fix, in this order, because `adopt-hardware` loads this configuration and therefore needs it to load:

1. Put `version:` back to `2`.
2. Attach the boards and run `agentic-hil adopt-hardware` (add `--com-port <id>` on a bench with several ports). It writes `serial_number`, `vid` and `pid` from each adapter, and writes `identity_source` where the adapter turns out to publish no serial of its own.
3. Set `version: 3`.

By hand instead: add `serial_number` with the adapter's USB serial, or `identity_source: vid_pid` beside `vid` and `pid`, or `identity_source: device` to state deliberately that a kernel name is all this port has. A declaration that disagrees with the entry's own keys (`identity_source: serial_number` on an entry carrying no serial) is refused too: it records which key carries the identity and does not create one.

Staying at `version: 2` is also an answer. Nothing about that bench changes, and `doctor` goes on reporting the identity as a warning.

## 12. CAN Bus Does Not Work

Symptom: CAN tools cannot start a session, return `can_bus_not_configured`, `can_backend_not_available`, `config_invalid`, permission errors, or read no expected frames.

Likely cause: the bus is not configured under `can_buses`, the wrong `bus_id` is used, sending is refused because `permissions.allow_write` is disabled (reading needs no permission, and on a version 1 file, one with no `version:` key, it still needs `permissions.allow_read`), `python-can` is not installed or cannot be imported (`can_backend_not_available`; read its `backend_error` -> install `agentic-hil[can]` or repair the installation that line names), another program owns the adapter, or the `channel` value is for a different backend.

Fix: have the operator add only the approved project bus to the authoritative config and use MCP CAN tools with the configured `bus_id`. On Windows with PEAK, use `adapter: "peak"` and `channel: "PCAN_USBBUS1"`. On Linux SocketCAN, use `adapter: "socketcan"` and an interface such as `can0`; `PCAN_USBBUS*` values are Windows PCANBasic channels, not SocketCAN interface names.

### A `process` bridge that fails its own `open`

Symptom: a `process` bridge answers `ok: false` to `open`, and the session start reports `side_effect_committed: false`, `side_effect_status: not_started`, `retry_safe: true`.

That is the right answer for the usual cause (a channel name the bridge could not use, refused before the bridge opened anything), and it is the default for every bridge. Fix the `channel` value and call again; nothing was touched and no incident was raised.

It is the wrong answer for one case the bridge alone can recognise: the bridge opened its channel and then failed at a later step of its own initialization. It is on the bus, ACKing, at the moment it reports the failure, so "the session never started" is not true of it. Protocol v2 is one request and one response, and the error type names what went wrong rather than when, so a bridge in that position has to say so: put `"channel_open": true` on its error response. The session start then withholds the marker and reports `side_effect_status: unknown` instead, the treatment a direct adapter's post-contact failure gets. The bridge protocol version does not change, only a literal `true` counts, and a bridge that never sets the field keeps the answer above.

### `can_listen_only_unsupported` / `can_listen_only_unconfirmed`

Symptom: a bus with `listen_only: true` refuses `can_session_start` with one of these two, instead of starting.

This is the flag working. `listen_only: true` is the claim that observing this bus sends nothing: a controller outside listen-only sends dominant ACK bits, and on a bus with one other participant that ACK decides whether the sender considers its frame delivered. So the mode is enforced per adapter rather than assumed, and where it cannot be backed the session is refused rather than silently downgraded to listening anyway.

| adapter | how the mode is obtained | what backs the claim |
|---|---|---|
| `peak` | set through PCAN's `BusState.PASSIVE`, re-asserted once the channel is initialized | `PCAN_LISTEN_ONLY` is read back from the driver |
| `socketcan` | not obtainable from this process: the mode belongs to the kernel's CAN device, and only `ip link` sets it | the control mode is read before the socket is created |
| `process` | sent to the bridge in its `open` request | the bridge's `open` result must answer `listen_only: true` |

`can_listen_only_unsupported` is settled before the bus is touched, so it carries `retry_safe: true` and quarantines nothing. On SocketCAN it means the interface is not in listen-only, or its control mode could not be read; `link_state` on the result says which. Put a real interface into the mode outside Agentic HIL:

```bash
sudo ip link set can0 down
sudo ip link set can0 type can bitrate 500000 listen-only on
sudo ip link set can0 up
ip -details link show dev can0     # prints <LISTEN-ONLY> when it took
```

A `vcan` interface has no CAN controller and therefore no listen-only mode, and no physical bus to disturb. Set `listen_only: false` on a virtual bus. If `link_state` says the control mode could not be read, install iproute2: `ip` is read from `/sbin`, `/usr/sbin`, `/bin` or `/usr/bin` and deliberately not from `PATH`, because a proof read from a PATH-resolved binary is not a proof.

`can_listen_only_unconfirmed` is settled after the adapter was opened: it was asked for the mode, it did not confirm, and it was closed again. The exposure is the open rather than the session, and the result says so instead of implying otherwise. `driver_state` names what came back. On PEAK, check that the channel supports listen-only at all and that PCANBasic and python-can are current. On a `process` bridge, make the bridge answer `"listen_only": true` from `open` once it has actually put its controller into the mode; the bridge protocol version does not change, and a bridge that is never asked for the mode is unaffected.

If the bus may be ACKed (a bench nobody else is driving, a rig where this is the only participant), set `listen_only: false` on that entry. That is an honest configuration and the refusal goes away, because nothing is being claimed any more. Do not instead drop the flag and keep calling the reading passive.

None of this proves what the silicon does; it reaches as far as the driver's or the kernel's own report of its mode. The bench proof stays with the operator: a single sender with no other participant reports its frame unacknowledged.

## 13. `device_busy`, `resource_busy` Or Quarantined Hardware

Symptom: a call returns `device_busy` and names a `holder`, or tools return `resource_busy`, `cleanup_required`, or `quarantined` with a `quarantine_id`.

`device_busy` is not a fault. Another run holds that physical device for its whole duration, which is the exclusivity that replaced the read permission. The refusal carries `holder` (pid, host, frontend, and the run label when there is one) and `held_since`; nothing was touched. Wait for that run, or ask its owner to finish. A refusal that carries no `holder` is the same hold by an owner whose record does not name it yet: wait for it the same way. If waiting is right, ask for it explicitly and bounded: `agentic-hil test-reactor --wait-s <seconds>`. If the holder is a test run you want to end early, end it in an orderly way rather than by killing it: `agentic-hil test-reactor-status` lists the runs this bench knows, and `agentic-hil test-reactor-stop --run <handle>` asks one to finish the step it is in, close its devices and write its report. Never delete a lock file under `~/.agentic-hil/device-locks`: the hold belongs to a live process, and removing it lets two runs drive one board.

Two accounts on one machine keep their device lock files in their own home directories. On Windows that needs nothing more: each hold is also a named pipe that every account and session of the machine sees, a service in session 0 included, with no setup, so another account's run is refused with `device_busy` naming the holder's pid as the kernel reports it, and the pipe is gone the moment its holder releases or dies. Both sides need a version that takes the pipe; an older one sees only the files of its own account, where the file still refuses it. A process whose `USERPROFILE` moves its home away from its account's profile shares its holds with no other account. Elsewhere two accounts do not see each other's hold. On Linux an administrator makes the locks one per machine for every account in a group, once:

```sh
sudo groupadd agentic-hil
sudo install -d -m 0755 /var/lib/agentic-hil
sudo install -d -o root -g agentic-hil -m 2770 /var/lib/agentic-hil/device-locks
sudo usermod -aG agentic-hil <account>
```

Create it while no run holds a device, and log in again after `usermod`. `agentic-hil doctor` names which directory the locks are taken in under `device_locks`. A call refused with `device_lock_root_unusable` names that directory and what is wrong with it, most often an account that is not in the group yet or has not logged in again since; every device lock is refused until it is fixed, and no lock is taken in the home directory instead.

A CAN bus that several runs share is brokered by one process, which publishes its descriptor, its owner-only key and its log in the device-lock directory itself, beside the bus lock it holds. On a machine set up as above that is `/var/lib/agentic-hil/device-locks`, and the broker needs nothing else under `/var/lib/agentic-hil` to be writable, so no step beyond the setup above is needed. Without the machine directory the same files go in `~/.agentic-hil/device-locks`. An account that finds a shared bus held by another account is refused with `device_busy`, `held_by_another_account` set to `true`, and the holder named; wait for that account's run to finish, as for any other `device_busy`.

A holder reported with `holder_heartbeat_stale: true` is hung rather than busy; stop that process. A crashed one needs nothing at all: the operating system drops the lock when the process dies, and the next run reports what it reclaimed.

`undeclared_device` is separate: a run reached for a device its test plan does not name. Add the device to the plan and rerun; the plan is what the mutex locks before the first step, so a device it does not name was never locked.

Likely cause: another live process owns the project or resource lease, or a previous owner crashed / left an unknown hardware effect, which quarantines the resource instead of silently releasing it.

Fix: inspect ownership with `agentic-hil lease-status`. If a live owner exists, wait or stop it.

First check whether the failure quarantined at all. A failure that proves it never reached the hardware does not: a missing toolchain executable, an OpenOCD script or adapter that failed before `init` completed, a pyOCD probe or `target_type` refused before any connect, an absent ST-Link, a COM port that could not be opened (handle verifiably closed), a SocketCAN adapter that never initialized, and a read (`probe_target` / `debugger_probes_list`) whose backend reports that no target answered all refuse with a named `error_type`, `target_contacted: false` and `retry_safe: true`, write no quarantine record, and need no recovery: fix the named cause and retry. If such a result also said `quarantined: true`, that is a bug worth reporting; releases before 0.8.0 quarantined several of these.

What decides it is the backend's claim, not that the call was a read. A read names no abort point when it was killed at its deadline (`timeout`), or when a toolchain exited without a complete confirmation (`target_state_unconfirmed`). The result names which markers were expected and which arrived, and a partial set still names no safe abort point. Such a read quarantines as `debugger_readonly_target_state_unconfirmed`: an SWD attach halts the core, a killed process never ran the `shutdown` in its own command string, and a re-read that finds the probe again does not resume a halted core. `target_state_unconfirmed` is its own `error_type` for that reason: `target_not_detected` beside it is the backend's positive report that it reached the adapter and nothing answered, which is why that one refuses and this one does not. That reason is settled by a verified reset-into-halt or by an operator, never by the read-only predicate. A PCAN `CanInitializationError` likewise quarantines, because python-can raises it from `SetValue` calls that run after `PCANBasic.Initialize` has already put the channel on the bus. Two PCAN failures do prove the adapter never joined and refuse instead: `can_adapter_library_missing`, when the PCAN-Basic API is not installed and so no driver object existed, and `can_channel_not_available`, when `Initialize` answered that the handle is invalid or the driver enumerates channels and this is not one of them.

For a quarantine, read `cleanup_reasons`, `quarantine_guidance`, `incident_stands`, and `auto_recoverable` from `lease-status` before doing anything physical. `cleanup_reasons` and `quarantine_guidance` name what is actually unresolved. `incident_stands` says whether an operator is needed at all: only an incident that stands, the broken audit, waits for a signature. `auto_recoverable` says how the next hardware call ends an incident:

- `auto_recoverable: true` means the running owner clears this incident itself on the next hardware tool call, then runs it. It reaps this owner's leftover debugger processes, verifies the safe state, records the attestation as `recovery: machine_attested`, and proceeds. No operator step. If verification fails, the incident stands down at the end of that call and the call proceeds, answering for itself with a `recovery` block that says `outcome: failed` and which action failed (`failed_action`). What stands is a recovery whose own report could not be written: that is `machine_recovery_audit_broken`, the call returns `resource_quarantined` with `auto_recovery_attempted: true`, and the quarantine is now the operator's. A `resource_quarantined` refusal without that field attempted nothing, because the incident was never machine-recoverable. After `recovery.max_attempts` failures for the same incident it stops retrying.
- `auto_recoverable: false` means no recovery action this bench allows can settle every reason: a broken audit (`*_audit_broken`), which no reset rewrites, or an unconfirmed physical effect on a bench whose policy does not allow the stronger predicate. Only the broken audit needs a person, and it is the one incident `incident_stands` reports as standing. On an incident that does not stand (`incident_stands: false`) nothing runs to confirm the board: the next hardware call proceeds, and at its end the incident is stood down, unconfirmed, with a `no_standing_state` line in the recovery ledger naming every reason. Nothing needs signing, `recover` answers `nothing_to_recover`, and `quarantine_guidance` still says what nobody confirmed, for anyone who wants to look at the board. An incident adopted from an owner that died is not in this list any more: what that owner left unconfirmed is exactly what a reset-into-halt erases, so a `reset_halt` bench settles it itself.

Which reasons are machine-recoverable is the bench's `recovery.auto_recover` policy, reported as `auto_recover_policy`:

| Policy | Verification it may run | Settles |
| --- | --- | --- |
| `off` | none | nothing: an incident that does not stand is stood down, unconfirmed, at the end of the next hardware call, and the broken audit waits for an operator |
| `readonly` | reap this owner's debugger processes, re-read the probe (connects without resetting) | toolchain faults: `debug_session_cleanup_unconfirmed`, `debug_target_state_unconfirmed`, `debugger_readonly_result_unconfirmed`, … |
| `reset_halt` (default) | the above, plus a reset-into-halt that establishes a defined state and a read-back of it | every reason except the audit-broken families: an unconfirmed flash or reset, a read that named no abort point, an unconfirmed session start, an unconfirmed CAN or COM open, and an incident inherited from an owner that died |

`reset_halt` drives the board. Set `recovery.auto_recover: "readonly"` if anything on the bench reacts to a target reset. The weakest predicate that can settle the open reason is the one that runs, so a toolchain fault never triggers a reset. Recovery halts the target and never runs it, so control is not handed back to a partially written image. `reset_halt` also degrades to `readonly` when the bound probe lacks `allow_reset`, and a config that never names `recovery.auto_recover` gets the default plus a one-time warning in the report the first time recovery resets the target.

The recovery a failed run aborts into tries its reset into halt again only while OpenOCD answers `Error: mode (transport) not supported by device` or `Error: init mode failed (unable to connect to the target)`: the in-circuit debugger is still re-enumerating, as it is for a moment after a flash was killed mid-write, and the adapter driver refused before any target was addressed. Those attempts run on a backoff of about ten seconds in all, and nothing that writes flash is ever tried again. The `recovery` block says how many attempts the reset took (`reset_halt_attempts`) and which lines were tried again (`reset_halt_retried_on`). A reset that still fails, or fails on any other line, is `outcome: failed` with `failed_action: reset_halt`, and carries the backend's own line in `backend_error_line` and in its summary.

On OpenOCD, the recovery's reset into halt runs one more reset into halt ahead of it and ignores how that one ends. A killed flash can leave the in-circuit debugger answering USB while its connection to the target fails (`Warn : ... examination failed`, every access refused) until the adapter resets the target, and a reset into halt sent into that state loses its halt request and times out with `Error: timed out while waiting for target halted`. The reset ahead brings the connection back, so the reset into halt that follows halts; on a healthy connection both simply halt. It uses the reset the configuration already does and needs no reset line. The `reset_target` tool itself is unchanged.

For the operator case, `lease-status` carries a `quarantine_guidance` entry per reason: `attempted` (what was being done when confirmation was lost), `confirmed` (what still holds), `unknown` (the gap that makes a machine answer impossible), and `physical_check` (what to verify on the physical board). Perform the named check, confirm the bench matches, then release it with `agentic-hil recover --confirm-safe-state --quarantine-id <id>` using the current `quarantine_id` (an old incident ID cannot release a newer quarantine). The signature attests exactly that check. An incident recorded by a different Agentic HIL version gets an explicit fallback entry pointing at its own records. If the authoritative config changed since the incident was recorded, recovery refuses with `config_changed` showing both hashes; after verifying the config delta, rerun with the explicit `--accept-config-change` override. The MCP tool takes the same override as `accept_config_change: true`, and both write `config_change_accepted` to the recovery ledger beside both digests.

Two cases stop `recover` itself: a coordination record that is corrupted, from another Agentic HIL version or inconsistent (`coordination_state_invalid`), and a marker that names a different incident than the project record (`quarantine_changed` on the same id again). After checking the board, run `agentic-hil recover --confirm-safe-state --retire-records`, adding `--quarantine-id <id>` when `lease-status` still names one. It writes a `records_retired` line to the recovery ledger first, naming each record with its digest, then keeps each record's bytes under `coordination/records/retired/` and frees the bench. Only this project's records are touched; another project's incident stays for its own workspace. A record the operating system refused to read is answered with that refusal instead, since a permission or a full disk is fixed where it is.

## 13a. `test_config_invalid`: The Plan Was Refused Before Any Step Ran

Symptom: `agentic-hil test-reactor` or `test_reactor_run` answers `Refused: test_config_invalid` and names one step, for example `Test step references a COM port that is not in the authoritative config`. Nothing was locked, opened or driven.

A plan is one document and the authoritative configuration is another, and this refusal is always the two disagreeing. Read `validation_error` first; it says which of them is wrong.

| What `validation_error` carries | Which document is wrong | What to do |
|---|---|---|
| A `field` naming a plan key (`steps[2].action`, `version`), with `allowed_values` or a schema `validator` | The plan | Correct that key. `agentic-hil://reference/test-plan` is the format the plan was validated against, and it is generated out of the shipped schema rather than describing it |
| A `field` naming a route key (`steps[2].port_id`, `steps[1].debugger`) and a `configured_com_ports`, `configured_can_buses` or `configured_debuggers` list with names in it | The plan | The step names a device this bench does not have. Correct `device:` on the step to one of the listed names |
| The same, and that `configured_*` list is empty | The configuration | This project declares no such section at all. Attach the board and run `agentic-hil init --force` from the project root |
| `error_type: com_port_not_bound` and an `unbound_key` | The configuration | The port is declared and its `device` is empty. Section 11 has this case |

Every one of those carries `next_step`, which is the same answer written for the case in front of you, with the name of the key and the command in it. The result also carries the catalogue's `remediation` and `do_not`, the same text `agentic-hil://reference/errors/test_config_invalid` serves.

`init --force` is a reset rather than a repair: it regenerates the whole file from the project profile and the attached hardware, and it takes every narrowed permission, baudrate, `resource_id` and artifact root with it. It names what it reopened in its own result. On a bench whose sections are already there and simply not filled in, `agentic-hil adopt-hardware` is the smaller move and keeps everything else; name the entry it should fill with `--debugger <name>` or `--com-port <name>` when the bench declares more than one.

Not this: adding a `com_ports`, `can_buses` or `debuggers` entry so that a plan loads. A plan naming a device this bench does not have was written for another bench, and an entry invented to satisfy it points a stimulus at whatever hardware answers to that name. Correct the plan, or bind the bench the plan is for.

Not this either: raising the plan's `version:` to reach a step it refuses. The version says what the plan was written against, and a step that is too new for it is named here rather than failing on an older install with nothing said about why.

## 14. Upgrading, And Adding `[pyocd]` Or `[esptool]` Later

Use `agentic-hil upgrade` to move an existing installation forward. It upgrades through the manager that owns the interpreter running it (`uv tool`, `pipx`, `uv pip`, or `pip`) instead of whichever `agentic-hil` `PATH` resolves first, so a second copy is never upgraded by mistake. Restart the agent hosts afterwards; they load the MCP server at startup and keep running the old one until they do.

An upgrade that moved the version also rewrites what it had written outside the package: the agent skill file and the user-level MCP registration, for every agent that already has one of the two, out of the new release and never for an agent that was never set up. `refreshed` on the result reports both halves per agent, a refresh that failed carries the line that finishes it by hand and does not fail the upgrade, and an agent whose registration was rewritten is named in the summary because that is the one its host has to be restarted to pick up. `--agent` narrows that set and never widens it.

**Read the version, not the exit code.** The result distinguishes these outcomes, because the package manager does not: `uv tool upgrade` exits 0 for "upgraded" and for "nothing to do" alike, and reading that code alone once made every no-op report success and send the operator to a restart that reloaded the same release.

| Result | What happened | What to do |
|---|---|---|
| `ok: true`, `upgraded_on_disk: true` | `previous_version` and `version` differ; the summary names both | Restart what `restart_required` says needs it. `restart_required_by` names the processes still running the previous release, by pid, the directory each was started in and when it started, and the summary names the agent hosts that have this server registered |
| `ok: true`, `already_current: true` | Nothing newer to install, both version fields are the same number, and `newest_release` is the index's own answer, asked before the claim was made. The summary says whether this build is level with that release or a build ahead of it | Nothing, unless `restart_required` is true. It is when a server started out of this installation is still up: nothing was replaced here, so that process answers with whatever was on disk when it started, and only its restart makes that this release. A host that publishes no process table carries no `restart_required` at all and says so in the summary |
| `ok: true`, no `already_current` and no `newest_release` | The index did not answer, so which release is the newest is not something this result can say. Nothing was installed | Nothing, unless a newer release was expected. Then check this machine's route to the index and run it again |
| `ok: true`, no `already_current`, with `newest_release` | The index publishes something newer and this installation stayed where it is, with nothing recorded that explains it: a private index, a release this interpreter cannot take, or a recorded floor, which moves with the index and holds nothing back. `held_back_by` appears here only on an installation pinned to the release it is already on whose receipt also records an option, which is the one thing that check has not cleared | Nothing is wrong and nothing was withheld, so this exits 0. Check the route to the index, or run the line in `reinstall_command` where the result carries one |
| `ok: false`, `error_type: upgrade_blocked_by_pin` | The manager records an exact version pin, so the upgrade could not move it | Run the line in `reinstall_command`, with the host stopped |
| `ok: false`, `error_type: upgrade_blocked_by_recorded_option` | The manager had nothing to install while the index publishes something newer, and `held_back_by` names what this installation's own receipt records and what is demonstrably keeping it below that release: an `exclude-newer`, or an exact `==` requirement the manager did not name in words. A `>=` or `~=` floor is never one of them, because a floor resolves to whatever the index offers above it. No `uv tool` command clears either | Run the line in `reinstall_command`. It records the installation again without the option and keeps the extras, the `--with` packages and the interpreter it has, and names under `with_packages_not_replayed` anything the receipt records that a `--with` cannot spell |
| `ok: false`, `error_type: upgrade_failed`, `installation_intact: true` | The manager failed and the installation it was replacing still works; `version` is what it still runs | Fix what the manager reported and run it again, or run the install line from section 1: it repairs in place. Nothing was lost. `restart_required` reads as on every other outcome: this run replaced nothing, so `restart_required_by` names the servers started out of this installation that may predate its last upgrade |
| `ok: false`, `error_type: installation_changed_after_failed_upgrade` | The manager failed but had already replaced files: the disk now loads a different version (`version`) from the one still running (`previous_version`) | Run the line in `reinstall_command`, with the host stopped. Do not restart onto the half-changed tree. The servers still running out of the installation are named in the summary as a notice, never as a restart request, and `restart_required` stays false |
| `ok: false`, `error_type: installation_broken` | The manager stopped part way and the package did not survive it: `agentic-hil` still starts and dies with a `ModuleNotFoundError` | Run the line in `reinstall_command`, with the host stopped. It carries the extras and the scope this installation had. The install line from section 1 is the same repair without the extras spelled by hand. The running servers are named the same way as on the half-changed tree |

Only the pinned case, the recorded-option case and the two failures are refusals, and only they exit non-zero. A machine that is already at the newest release has nothing wrong with it, and neither has one whose recorded requirement is a `>=` or `~=` floor, so a provisioning script may run `agentic-hil upgrade` unconditionally on a current installation and on a floored one. What exits non-zero on an installation that is not behind anything is an exact `==` requirement or a recorded option that is holding an older release in place, which is a decision somebody made and has to unmake. Read `restart_required` rather than assuming one: it is true when a server started out of this installation is still running, false when the process table was read and held none, and absent, with a sentence saying so, on a host that could not read its process table at all. On a run that moved the version, `agentic-hil upgrade` also raises it for an agent host that has this server registered; a run that replaced nothing never looks at the registrations, because there is nothing new for a restart to pick up.

**Already current installs nothing.** On the `pip` and `uv pip` routes the upgrade command is a plain `install --upgrade`, which decides whether there is anything to do while it is already replacing files. So the resolver is asked first, as that same install with `--dry-run`, and an installation already at the newest release answers `already_current` with `install_skipped: true` before any command that could remove a file has run. `uv tool upgrade` and `pipx upgrade` answer that question inside the manager and are not asked twice.

**A failed upgrade says whether it left an installation.** After the manager stops, `agentic-hil upgrade` runs the same import the console script runs, through the same interpreter, and the version it loads is what tells the three failure rows above apart, measured rather than assumed: the same number still running is intact and unreplaced, a *different* one is a tree the failed run changed on disk before it stopped, and nothing loadable is a broken installation. The half-changed case names both numbers and refuses `restart_required`, because the version a failed run left on disk is not one to adopt by restarting onto it; `reinstall_command` restores a whole known installation instead, and the processes still running out of the installation are named as a notice only. The intact failure carries them the way the upgraded outcome does, read before the manager ran: `restart_required: true` with `restart_required_by` where any is running, false where the table was read and held none, and absent, with the sentence, where it could not be read. A `/proc` that lists no entry for the process reading it, which is what a chroot and a minimal container image carry, is a table that could not be read and not an empty one. On a per-user `pip` installation the upgrade also passes `--user`, which keeps the replacement in the same directory the old copy was in; without it pip uninstalls from the per-user site and installs into the interpreter's default site, and a failure between those two steps is what leaves a console script with no package under it.

**What the manager said comes back with it.** Every one of those failures carries `install`, with the code the manager exited with and the output it wrote, and the rendering prints it under `Details`, indented and line for line, so "fix what the manager reported" is something to read on the screen rather than a reason to run the command again with `--json`. A `verification` beside it is the import that decided which of the three rows this is. Enormous captures are cut in the middle and say how many lines they cut, so the first and the last of them, which is where a manager puts the reason, are both there.

**An upgrade behind a TLS-intercepting proxy retries itself once.** A manager that came back with `invalid peer certificate`, `certificate verify failed` or one of the other signatures the one-line installers recognise is run a second time against this machine's own certificate store (`UV_SYSTEM_CERTS=1` for `uv`, the discovered bundle as `PIP_CERT` for `pip` and `pipx`), in the child process's environment only and with verification on in both attempts. `certificates` on the result says what was tried whichever way it ends: a success names the store that made it work, and a refusal names the cause, carries both attempts' output under `install`, and points at exporting that variable so the next upgrade needs no second attempt. A variable the operator has already exported is never overridden, and there is then nothing new to try, so no second attempt is made and the result says that instead; the same applies on a host where no bundle file is found for `pip`, which is every Windows host.

### Package-manager settings for private indexes and proxies

Export the settings for the manager that runs the upgrade. Agentic HIL forwards
the same settings to that manager's resolution queries and certificate retry.
Timeouts and retry counts apply to the manager's network requests. The upgrade
command has its own process deadline.

For `pip` and `pipx`, use `PIP_INDEX_URL` and `PIP_EXTRA_INDEX_URL` for index
addresses, `PIP_CLIENT_CERT` and `PIP_KEYRING_PROVIDER` for authentication, and
`PIP_TIMEOUT`, `PIP_DEFAULT_TIMEOUT`, `PIP_RETRIES` and `PIP_RESUME_RETRIES` for
network requests. The installer also forwards `PIP_CERT`, `PIP_PROXY`,
`PIP_CONFIG_FILE`, `PIP_CACHE_DIR`, `PIP_NO_INDEX`, `PIP_FIND_LINKS`,
`PIP_CONSTRAINT` and `PIP_BUILD_CONSTRAINT`. Upgrades also preserve `PIP_USER`,
and `pipx upgrade` preserves `PIPX_HOME`, `PIPX_BIN_DIR` and `PIPX_DEFAULT_PYTHON`.

For `uv tool` and `uv pip`, the installer forwards `UV_INDEX`, `UV_DEFAULT_INDEX`,
`UV_INDEX_URL`, `UV_EXTRA_INDEX_URL`, `UV_KEYRING_PROVIDER`,
`UV_INDEX_<NAME>_USERNAME` and `UV_INDEX_<NAME>_PASSWORD`, along with
`UV_HTTP_TIMEOUT`, `UV_HTTP_CONNECT_TIMEOUT` and `UV_HTTP_RETRIES`. Use the
uppercase normalized index name in place of `<NAME>`. For an index named
`company-mirror`, use `UV_INDEX_COMPANY_MIRROR_USERNAME` and
`UV_INDEX_COMPANY_MIRROR_PASSWORD`. The installer also forwards `UV_SYSTEM_CERTS`,
`UV_NATIVE_TLS`, `UV_CONFIG_FILE`, `UV_CACHE_DIR`, `UV_TOOL_DIR`, `UV_TOOL_BIN_DIR`,
`UV_PYTHON`, `UV_PYTHON_INSTALL_DIR`, `UV_NO_INDEX`, `UV_FIND_LINKS` and `UV_OFFLINE`.

All package-manager routes preserve `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`,
`NO_PROXY`, `SSL_CERT_FILE`, `SSL_CERT_DIR`, `REQUESTS_CA_BUNDLE` and
`CURL_CA_BUNDLE`. Each option takes effect when the installed package manager
supports it.

The Claude Code plugin passes the pip installer settings to its locked
dependency installation only. Its virtual environment creation and server
startup use separate environments, without package-index authentication.
Set the appropriate pip trust settings before the plugin's first start.

Unrelated credentials such as bench tokens and API keys are excluded from these
child environments. Version verification and agent refresh also run without
package-index credentials.

### Installation pins and running servers

An exact pin comes from the requirement the installation was created with: `uv tool install "agentic-hil==X.Y.Z"` records `==X.Y.Z`, and every later `uv tool upgrade` honours it and reports `hint: agentic-hil is pinned to ... (installed with an exact version pin)` on stderr. The Claude Code plugin's skill installs that way on purpose (it ships guidance for one release and says so), so a bench set up from the plugin is the case this refusal names. `reinstall_command` is the fix, and it carries the extras `installed_extras` found on the installation; `uv`'s own hint suggests `agentic-hil@latest`, which re-resolves the bare distribution and uninstalls whatever `[pyocd]` or `[esptool]` brought in. Stop the agent host before running it: it reinstalls the environment, which means deleting it first, and none of `uv tool install`'s forms moves the launcher on PATH out of the way the way `agentic-hil upgrade` does. Agentic HIL never runs that reinstall for you: which version a machine runs is the operator's decision, and a pin can be deliberate.

**An upgrade you type is never refused because your bench is working.** The agent host starts the Agentic HIL MCP server itself, so that server runs for as long as the host does, and a working setup used to be exactly the state `agentic-hil upgrade` refused in. It does not any more. It runs the manager, and the result names every process that was started out of this installation under `restart_required_by`, with pid and image: each of them keeps the files it has mapped and goes on answering with the previous release until the host that started it restarts, which is the whole of what is left to do.

On Windows the one file that genuinely could not be replaced is the launcher on PATH, because every live session was started through it and a file mapped as a running image cannot be overwritten:

```text
Caused by: Failed to install entrypoint
Caused by: failed to copy file from ...\uv\tools\agentic-hil\Scripts\agentic-hil.exe to ...\.local\bin\agentic-hil.exe: Der Prozess kann nicht auf die Datei zugreifen, da sie von einem anderen Prozess verwendet wird. (os error 32)
```

Windows does not refuse to *rename* that file, so `agentic-hil upgrade` renames it aside (`agentic-hil.exe.superseded`, beside the original) before the manager runs, and the manager's copy lands on the free name. Running launchers keep the old image, new sessions start on the new one, and a later upgrade deletes the renamed leftovers once nothing maps them; one that is still mapped is left alone and is not an error. The same is done for every entry point the installed extras brought. Nothing is renamed on Linux or macOS: there the old file is unlinked and the process running it keeps reading its own copy.

Running `uv tool install --upgrade` or `uv tool install --force` by hand has none of this. Those remove the environment before they rebuild it, which on Windows fails against a mapped image and leaves neither the old installation nor the new one:

```text
error: failed to remove directory ...\uv\tools\agentic-hil\Scripts: Zugriff verweigert (os error 5)
Failed find package agentic-hil in tool environment
ModuleNotFoundError: No module named 'agentic_hil'
```

Close the agent host before a reinstall you type yourself, and use `agentic-hil upgrade` when what you want is the newest release.

If an upgrade already destroyed the installation, nothing is recoverable in place; reinstall it, naming the extras. When the destruction happened under `agentic-hil upgrade` itself, that result is `installation_broken` and `reinstall_command` on it is already the exact line for this machine, extras included. When it happened under a manager run by hand, take the environment name from the error message:

```bash
uv tool install --force "agentic-hil[pyocd]"     # or pipx install --force "agentic-hil[pyocd]"
```

Adding an extra is a different operation from upgrading, and there are two ways to do it:

- **Permanently, with the host stopped.** Close the agent host, then `uv tool install --upgrade "agentic-hil[pyocd]"` (or `pipx install --force "agentic-hil[pyocd]"`), then start the host. Name every extra you want on that command line: `uv` records the requirement literally, so `uv tool install --upgrade agentic-hil` on an installation made with `agentic-hil[pyocd]` re-resolves without the extra and uninstalls pyOCD. CAN support is not at stake there: python-can is a dependency of the package itself and survives any install line. `agentic-hil upgrade` does not have this problem: `uv tool upgrade` and `pipx upgrade` both reinstall from the requirement the manager already recorded, extras included.
- **Without stopping the host, `uv` only.** This adds the extra's dependencies to the existing environment and removes nothing, so no locked file is in the way:

  ```bash
  uv pip install --python "$(uv tool dir)/agentic-hil/Scripts/python.exe" "agentic-hil[pyocd]"   # bin/python3 on Linux and macOS
  ```

  The MCP server picks the new packages up when the host restarts. This does not update `uv`'s record of the tool, so name the extra again the next time the tool itself is reinstalled or upgraded.

`[esptool]` is added the same way, and needs nothing on `PATH`: an esptool entry finds the `esptool` console script beside the Python the server runs on before it looks anywhere else, which is where installing the extra into the tool's own environment puts it.
