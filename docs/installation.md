# Installing and Running Agentic HIL

Everything installs user-local, **no admin rights required, ever** (whether an
agent does it or you do). [AI_AGENT_QUICKSTART.md](https://github.com/agentic-hil/agentic-hil/blob/master/AI_AGENT_QUICKSTART.md) is
the agent's copy of this and carries the complete fallback chain;
[TROUBLESHOOTING.md](https://github.com/agentic-hil/agentic-hil/blob/master/TROUBLESHOOTING.md) covers what to do when something
does not start.

## One line

Linux and macOS, in any shell:

```bash
curl -LsSf https://agentic-hil.github.io/install.sh | sh
```

Windows, in PowerShell:

```powershell
irm https://agentic-hil.github.io/install.ps1 | iex
```

Windows, from `cmd.exe` or the Run box, where the line has to start the
interpreter it needs first:

```cmd
powershell -c "irm https://agentic-hil.github.io/install.ps1|iex"
```

No execution policy stands in the way of either spelling: a policy governs
script *files*, and a command read from a pipe is not one.

That host serves nothing but these two scripts, mirrored from this repository's
default branch by a workflow that copies them and commits only what changed, so
what it serves is byte for byte what is here. The section below takes the
canonical copy straight from the repository and checks it.

The script installs the package user-local (`uv tool install` where `uv` exists,
`python -m pip install --user` where instead there is a Python 3.10 or newer that
can run pip, and it fetches one pinned release of Astral's uv installer where
there is neither, which includes the pip-less `python3` a Debian or Ubuntu server
ships) and then runs
`agentic-hil agent-install` for every agent CLI it finds on `PATH`. That is the
machine half and nothing else: it writes no project configuration, asks for no
admin rights, and in each startup file your shell reads it writes one line, and
only where the directory the command landed in is not on your `PATH` already.
That is one file for every shell but bash on Linux, which reads `~/.bashrc` in
a new terminal window and its login file (the first of `~/.bash_profile`,
`~/.bash_login` and `~/.profile` that exists, or a new `~/.profile`) in the
login shell an ssh session or a console starts, so the line goes in both. The
transcript names each file, a second run finds the line and adds nothing, and a
run over an earlier install that put the line in `~/.bashrc` alone adds it to
the login file even from a shell that already has the directory. Step 3
also prints the line for a shell that is already open, which read its files
before the line was there, and the full path to call the command by in a
non-interactive shell, such as `ssh host 'agentic-hil doctor'`, a cron job or a
CI step, which may read none of them. Every fish reads its file, an ssh
command's included, so under fish that leaves cron and CI, which run a POSIX
shell. On Windows the edit is to your own `Path` value instead, read
and written with the kind it already had so that a `%USERPROFILE%` in it stays
written that way. `--no-path` keeps the edit for you and prints the exact line
in its place. After one restart of your agent,
the agent itself creates this project's configuration over MCP at the first
hardware question, which is the same file `init` would have written.

Through uv, the package goes onto a Python version it supports, 3.10 or newer:
uv takes such an interpreter from the machine or downloads one. A `UV_PYTHON`
you set yourself, or the interpreter `uv tool install --python` recorded for
an earlier installation, takes precedence. Both scripts, and `agentic-hil
upgrade` after them, build PyYAML without its optional C extension
(`PYYAML_FORCE_LIBYAML=0`), which the package does not use, so on a Python
PyYAML publishes no wheel for yet, PyYAML needs no compiler.

Its flags are the same in both scripts: `--agent <claude-code|codex|opencode>`
registers one agent instead of every one it finds, `--no-agent-install` stops
after the package, `--version <x.y.z>` installs exactly that release (later
upgrades go through `agentic-hil upgrade`, not through a second run with a new
pin), `--no-can` is still accepted and leaves nothing out, because python-can
comes with every installation, `--no-path`
leaves your shell's startup files and your `Path` alone, and `--help` prints all of
them. Piped, `sh` takes them after `-s --`:

```bash
curl -LsSf https://raw.githubusercontent.com/agentic-hil/agentic-hil/master/install.sh | sh -s -- --agent claude-code
```

A PowerShell script read from a pipe takes no arguments at all, so on Windows a
run that needs a flag downloads the file first and passes it there. PowerShell
also spells the same flags `-Agent`, `-NoAgentInstall`, `-Version`, `-Can`,
`-NoCan` and `-Help`; both spellings bind to the same options:

```powershell
irm https://raw.githubusercontent.com/agentic-hil/agentic-hil/master/install.ps1 -OutFile install.ps1
powershell -NoProfile -File .\install.ps1 --agent claude-code
```

### Reading the script before you run it

PyPI is the trust anchor for the package itself: everything the script installs
comes from the index under the `agentic-hil` name. The uv installer it may fetch
is Astral's own, and it is taken from a versioned URL naming one uv release,
checked against a SHA-256 the script carries as a constant, and executed only if
those bytes match; a mismatch prints both digests and stops the install rather
than running what arrived. Astral's POSIX installer then verifies the uv archive
it downloads against its own published checksums, which is the layer below ours
and the one covering the binary rather than the script. Their PowerShell
installer does not, so on Windows the pin in `install.ps1` is the only check
between `astral.sh` and an executed script. Refreshing that pin is a release
chore, described in [Release Strategy](release-strategy.md). For the script
itself, each release carries `install.sh` and `install.ps1` themselves as release
assets beside their `install.sh.sha256` and `install.ps1.sha256`, so the
verify-first variant takes both halves from the same release, checks one against
the other, and runs the file it checked:

```bash
curl -LsSfO https://github.com/agentic-hil/agentic-hil/releases/latest/download/install.sh
curl -LsSfO https://github.com/agentic-hil/agentic-hil/releases/latest/download/install.sh.sha256
sha256sum -c install.sh.sha256 && sh install.sh
```

```powershell
irm https://github.com/agentic-hil/agentic-hil/releases/latest/download/install.ps1 -OutFile install.ps1
irm https://github.com/agentic-hil/agentic-hil/releases/latest/download/install.ps1.sha256 -OutFile install.ps1.sha256
(Get-FileHash install.ps1 -Algorithm SHA256).Hash -eq (Get-Content install.ps1.sha256).Split()[0]
```

Both halves come from the release on purpose. The one-line form installs the
default branch, where a fix lands first and where the script can therefore have
moved since the last release; a checksum published with a release can only speak
for the file published with it, and pairing the two across that gap is a check
that fails for a reason that is not an attack. The default branch is also what
[the short host](https://agentic-hil.github.io) mirrors, so the two convenient
routes agree with each other and this one is the one that is verifiable.

The raw file on the default branch stays readable at
`https://raw.githubusercontent.com/agentic-hil/agentic-hil/master/install.sh`
and `.../install.ps1` for anyone who wants to read what the one-liner runs
before running it.

## The two commands

Driving it by hand is two commands: install the package user-locally, then set
up the project from its root.

```bash
pip install --user agentic-hil
agentic-hil setup                 # add --agent codex or --agent opencode for those
```

`setup` installs the agent skill, registers the MCP server with a verified
absolute executable path, creates the policy file outside the repository, and
runs `doctor`. The bench works from that file as written, flashing included:
every permission in it is granted except `allow_raw_debugger_commands` and
`allow_mass_erase`, which are false because either one being true refuses
flashing. It prints where the file landed: review it, and take back whatever this
bench should not have. [The authoritative configuration](configuration.md) is
what that file says and how to change it.

Your agent's host will ask you to approve `agentic-hil setup`, because it writes
the agent's own skill file and MCP registration. That prompt is expected:
approve it once, or add a standing rule for the command prefix
(`Bash(agentic-hil setup:*)` in Claude Code). Nothing asks when you install by
hand in your own terminal.

## The two halves

Those are two scopes, and `setup` composes the commands that own them:

```bash
agentic-hil agent-install --agent <agent>   # skill + user-level MCP registration; once per user and agent
agentic-hil init --agent <agent>            # this project's policy + doctor; once per project, from its root
```

`agent-install` writes only under the invoking user's home (user-wide, per user
and per machine, not shared with other OS users) and needs no project and no
configuration. Each half rolls back only its own writes, so a project that will
not configure still leaves a working agent, and the next repository for this
user needs `init` alone.

## When `pip` is not the way

If `pip` is missing, Python is externally managed, or `agentic-hil` does not end
up on `PATH`, install it persistently with a tool installer instead and rerun
`setup`:

```bash
uv tool install agentic-hil       # or: pipx install agentic-hil
```

Never use `pip install --break-system-packages`. Never persist a `uvx`
invocation, a workspace virtual environment, or a bare `PATH` name as the MCP
launcher, except the Claude Code plugin's own launch: its `.mcp.json` runs `python3`
on the launcher bundled in the plugin's folder, which starts the server copy bundled
beside it, and that server stands down while a user-level registration serves the
tools. [The MCP host guide](mcp-hosts.md) describes it. A persisted `uvx` launch resolves
anew later, so the program behind the hardware gate could change without anyone
editing anything. A workspace virtual environment sits inside the project the
agent can edit, so the agent could replace the program behind the hardware gate.
A bare `PATH` name is looked up afresh on `PATH` each time the host starts the
server, so whichever `agentic-hil` comes first there runs, not the reviewed
absolute path.

To check a version without installing anything, `uvx --from agentic-hil
agentic-hil --version` is a diagnostic only.

## Optional extras

CAN needs no extra: python-can, which direct PEAK and SocketCAN adapters run
through, is a dependency of the package itself, so no install or upgrade line
leaves CAN support out. `agentic-hil[can]` is still accepted and adds nothing
beyond it; a python-can removed from the environment after the install makes
the CAN tools refuse by name with `can_backend_not_available`. The pyOCD backend needs `agentic-hil[pyocd]`, and an ESP32 through
esptool needs `agentic-hil[esptool]`. Those two are optional because they
carry platform-specific drivers or tools that flashing an ARM target and UART do
not need; without them those tools refuse by name rather than failing at
import: a pyOCD probe with `debugger_not_found` carrying
`backend_error_type: pyocd_not_found`, and an esptool entry with the same
error carrying `esptool_not_found`. esptool is
GPLv2+ and runs only as a subprocess, so the extra adds a program beside
Agentic HIL rather than code inside it.

Adding one of them to an installation that already exists means rewriting that
environment, so stop the agent host first (it runs the MCP server out of that
environment) and name every extra you want on the command line, because `uv`
records the requirement literally and drops the extras it is not told about.
[TROUBLESHOOTING.md](https://github.com/agentic-hil/agentic-hil/blob/master/TROUBLESHOOTING.md) has the sequence and the way to add
an extra without stopping the host.

## Upgrading

To upgrade later, run `agentic-hil upgrade`: it upgrades through the manager
that owns the installation running it, keeps the extras, and reports success
only when the version actually moved, naming both numbers when it did.

An installation that is already at the newest release exits 0 and carries
`already_current`, and so does one the package manager holds at a pin at the
release it is already running: nothing was withheld, so neither is a refusal.
A pin that does hold a newer release back is the one refusal here, exit 1 with
`upgrade_blocked_by_pin` and the line that reinstalls the installation whole.
Installing without an exact pin, as the lines above do, keeps that case from
arising at all. The Claude Code plugin runs the server copy bundled in its own
folder, which an upgrade of this installation does not change; that copy changes only
when the plugin itself is updated.

`restart_required` is true whenever an MCP server started out of this
installation is still running, on an upgrade that moved and on one that found
nothing to move alike. That process is running the code that was on disk when
it started, so it keeps answering with it until it is restarted once.

## Uninstalling

Removal is two lines, and the first one has to come first. `agentic-hil
uninstall` takes back the user-wide half while there is still a command left to
run it with: the agent skill files it wrote, the user-level MCP registrations it
made, the Claude Code write refusals `init --agent` added, and the lock sidecars
it left in those agents' directories, for every agent it set up or for the one
`--agent` names. Each is taken back only where it is recognisably Agentic HIL's
own, by the same checks that refuse to overwrite an operator's file, so an entry
somebody else wrote is named on the result and left where it is. Then run the
line the result ends on, which removes the package through the manager that owns
this installation. It has to be a line rather than a step, because a process
cannot delete the files it is executing out of.

Doing it the other way round leaves everything above standing with no command
left to clear it, which is what makes a leftover MCP registration point at a
launcher that is gone.

Two trees are left alone, and there is no flag that purges them. A state root
holds the audit trail of every hardware action and any incident still standing
over a board, which removing a package does not put back. A project
configuration is operator policy, and its permissions only ever narrow, so
deleting it would put every one of them back to the template's on the next
install. Both are named with their paths on the result, so `rm -rf` at your own
shell is one copy away once you have read what is in them.

## Platforms and debugger backends

Install the native probe-rs 0.32.x executable separately for `type: probe-rs`.
Put it on PATH or set `debuggers.<name>.executable` to its absolute path.

Install native picotool separately for RP2040 and RP2350 USB flashing,
reboot and probing. Put it on `PATH` or set `debuggers.<name>.executable`.
Recognized releases are 2.0.0, 2.1.0, 2.1.1, 2.2.0, 2.2.0-a4, 2.3.0 and 2.3.1.
Picotool 2.0.0 cannot identify the chip family of a running board. With
picotool below 2.3.0 on Windows, use `reset_target` in `halt` mode to enter
BOOTSEL before flashing a running RP2040.
See [the Pico configuration](configuration.md#an-rp2040-or-rp2350-board-through-picotool)
for WinUSB and udev setup.

Linux, macOS, and Windows (CI-tested on Python 3.10 to 3.15, and on the newest Python release). Debugger backends: OpenOCD (debug sessions need 0.11.0 or newer; flashing, reset and memory reads need no particular release), pyOCD (`agentic-hil[pyocd]`: covers most ARM Cortex-M targets via CMSIS packs and the in-circuit debuggers or programmers pyOCD itself supports, set `debuggers.<name>.target_type`; debug sessions run through `pyocd gdbserver` from the same install), and STM32CubeProgrammer CLI (auto-discovered on Windows; debug sessions run through the ST-LINK_gdbserver STM32CubeCLT installs, found beside the CLI of the same STM32CubeCLT or named as `debuggers.<name>.gdb_server_executable`), and esptool (`agentic-hil[esptool]`: ESP32-family chips through the USB-UART bridge on the board, esptool 5.x only; flashing, reset and probing, no debug sessions). An esptool entry remembers that it left the chip in its ROM bootloader, after `reset_target` mode `halt` or a flash without a reset, only for the life of the server process: a server started fresh resets the chip into its application on its first `probe_target`. Direct CAN requires `agentic-hil[can]` (python-can); CAN also supports a configured `process` bridge backend.

Installing pyOCD is not enough to reach an STM32 part. Most vendor target types, the whole STM32F4 family included, come from a CMSIS device-family pack rather than pyOCD's built-in list, so they need a second, deliberate step:

```bash
pyocd pack find stm32f446         # what packs offer this part
pyocd pack install stm32f446retx  # downloads it from the vendor index
```

`agentic-hil doctor` reports this as `debuggers.<name>.target_support` before anything is flashed, and separates "this host cannot resolve that target type" (red, with the install command) from "this host cannot answer the question" (green, with the reason). Agentic HIL never installs a pack itself: `pyocd pack install` fetches over the network, and that is a step a person takes knowingly. Details: `agentic-hil://reference/target-support`.

Off Windows `doctor` also asks whether this account may open each bound serial port, and opens none of them to find out: the kernel answers for the node's mode, group and ACL. On Linux it asks the same of the probe's USB device; that half is Linux-only, because it finds the node through `/sys/bus/usb/devices`, which macOS does not have. It reports the answer as `debuggers.<name>.device_access` and `com_ports.<name>.device_access`, following a `/dev/serial/by-id` link to the tty it names. A node this account may not open fails the run with `device_access_denied`, naming the node, the group that owns it and whether logging in again is the whole fix; `init` keeps the file it wrote and repeats those sentences as warnings, and `setup` shows them in its `doctor` step. A probe that is not on USB on this machine gets no such entry, and neither does a debugger entry that pins no `probe_id` and whose backend does not open an ST-Link, since that is the one probe identity this check recognises. [TROUBLESHOOTING.md](https://github.com/agentic-hil/agentic-hil/blob/master/TROUBLESHOOTING.md) section 6 has the udev rule and the group step.

## Command reference

```text
agentic-hil setup --agent <claude-code|codex|opencode>         # both halves, first run
agentic-hil agent-install --agent <claude-code|codex|opencode> # user-wide half
agentic-hil init [--agent <agent>]                             # project half
agentic-hil upgrade [--agent <agent>]                          # upgrade the installation and refresh what it wrote
agentic-hil uninstall [--agent <agent>]                        # take the user-wide half back, then run the removal line it names
agentic-hil adopt-hardware [--dry-run]                         # board plugged in after init: fill in what is unset
agentic-hil doctor
agentic-hil config-reload                                      # what a running server's description reload would take from this file
agentic-hil debugger-probes
agentic-hil com-ports
agentic-hil mcp-config --output .mcp.json
agentic-hil mcp-stdio
agentic-hil test-reactor --test-config .agentic-hil/testconfig.yaml
agentic-hil com-stdio --port dut_uart
agentic-hil adapter --call adapter_status '{"adapter_id": "source"}'
agentic-hil schema --output agentic-hil-config.schema.json
agentic-hil test-schema --output testconfig.schema.json
agentic-hil skill-install --agent opencode
```

Every one of them takes `--json`, before or after the subcommand.

## What a command prints

Each command answers with one result document, and by default you get it
rendered for a person: the summary as prose, the steps and warnings as lines,
permission changes named, and the next step at the end. A refusal renders its
`error_type`, what happened, and the numbered remediation the tool already
carries for that error. That is what a pipe, a redirect and a terminal all get,
because a wrapper that captures this command and then shows somebody what came
back is what almost every caller is.

`--json` prints the document itself instead, unchanged and field for field. Every
caller that parses this command asks for it, and that is the whole of the
machine contract:

```bash
agentic-hil doctor                  # the health report, for a person
agentic-hil doctor | less           # the same report, through a pipe
agentic-hil doctor --json           # the document, for something that parses it
agentic-hil doctor --json > out.json
```

`mcp-stdio` and `com-stdio` are untouched by any of this: their stdout carries a
protocol, not a result. So is every `--output` file, which is written the same
either way.

`agentic-hil grant` and `agentic-hil revoke` move one named permission in the
authoritative configuration and are described with it, in
[the authoritative configuration](configuration.md#opening-one-again-agentic-hil-grant).
