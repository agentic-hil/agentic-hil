# Docker registration gates

Run from the repository with a Linux Docker engine:

```console
python tools/test_agent_registration.py
```

Both mandatory stages use the real Codex and Claude Code CLIs from the existing
npm lock, ordinary container users, fresh homes, no credentials, no host mounts
and no hardware. Docker builds have network access. Runtime networking differs
between the two stages:

- **Script installation (network enabled):** the container starts without
  Agentic HIL, uv, pipx, prepared wheels or a package cache. It runs the current
  checkout's unmodified `install.sh`, which bootstraps uv and downloads the
  published Agentic HIL package and its default `[can]` extra from PyPI. Four
  cases cover `sh install.sh --agent codex`, `sh install.sh --agent claude-code`
  and automatic agent detection without `--agent`, checked for both clients.
  The harness then checks what the script registered; it never invokes
  `agent-install` or `setup` to repair a missing script registration. The report
  records the installed release and the exact installer SHA-256 and rejects a
  script that differs from the checkout. The installed release must reach the
  script's `RELEASE` once PyPI serves it; on a release commit, before the
  publish, it must reach the newest release PyPI serves instead.
  Network/download failures fail the gate.
- **Current wheel (network disabled):** an image builds the **current working
  tree**, including uncommitted changes, into a wheel. Each case installs it
  through pipx from the prepared wheel directory, then checks the current
  implementation. This stage covers changes not yet available from PyPI.

Both stages must pass: **20 cases total**, with no switch to omit either stage.
The wheel stage requires all eight cases for each agent:

| Case | Required evidence |
| --- | --- |
| Fresh installation | `agent-install` succeeds; actual CLI `mcp get` and `mcp list` find the entry in two projects |
| Existing settings and repeat | Other settings and MCP entries survive; running the installer twice changes no registered files |
| First project setup | `setup` succeeds without attached hardware and retains the user integration |
| Refused project configuration | `setup` fails, reports separate scope results, and keeps the working user integration |
| Invalid client configuration | Nonzero exit, exact refusal, unchanged original bytes, no partial skill |
| Operator-owned conflicting entry | Nonzero exit, unchanged operator entry and complete rollback |
| Missing registration control | After a successful install, removing the entry makes verification fail |
| Broken launcher control | A still-present launcher that exits zero without serving MCP makes verification fail |

Positive cases verify the installed skill against the distribution's bundled
contents and check the user-level configuration. Development packages may carry
the last released skill version; the installed skill must still match the
distribution exactly.
Codex must report an enabled entry; Claude must report a **connected user-scope**
entry. The exact registered command must also answer an MCP initialization,
a tool list, and a `project_config_describe` call. A configured server hides
the tools its configuration cannot use, so the configured project's server must
list a non-empty subset of the shipped contract, with no name outside it and
every tool annotated. A second, unconfigured project must expose MCP, list the
complete tool contract with annotations, and answer `config_file_not_found`,
proving registration is independent of project setup. The wheel stage uses the committed `tools.list.expected`; the
script stage checks against the installed published distribution's declaration
and requires the core configuration, debugger and flashing tools. A future
development tool therefore need not already exist on PyPI for the script to pass.

Docker absence, build/startup failures, timeouts, missing/duplicate reports,
missing cases and skipped cases all fail. `report.json`, `script-build.log`,
`script-container.log`, `wheel-build.log` and `wheel-container.log` are written
under `evals/install/artifacts/registration-gate/` (override with `--output`). The
script log includes install.sh's actual transcript. A failed rerun replaces any
old passing report.

The **Agent registration (Docker)** job runs on every CI push/PR without a path
filter and feeds **Required CI**. Skipped, cancelled and failed registration jobs
make that aggregate fail. Repository branch protection must require **Required
CI** to prevent merges; workflow code alone cannot enable branch protection.

This gate tests Linux CLI integration without model calls. It does not prove
that an already running desktop session reloads its configuration, that a model
chooses a tool, or that Windows-specific paths behave identically. The existing
model-driven installation evaluation covers agent behavior separately.

## Plugin install gate

Run from the repository with a Linux Docker or Podman engine:

```console
python tools/test_plugin_install.py --engine docker --output evals/install/artifacts/plugin-gate
```

`--engine` takes a path or a name on PATH. Only a Docker engine is asked for its OS. The
`plugin-gate` target of `evals/install/container/Dockerfile` builds the current tree into
one Agentic HIL wheel for the user-level case, and `evals/install/plugin_gate.py build`
writes the wheelhouse of the hash-locked dependencies named in the marketplace copy's
`server/requirements.txt`. No uv or other registry launcher is in the image. The
build has network access. The run is offline (`--network none`), as an ordinary user with
a fresh home, with no credentials, host mounts or hardware. The locked Claude Code CLI
from the same npm lock as the registration gate runs the marketplace commands.

| Case | Required evidence |
| --- | --- |
| First install | With no Agentic HIL on the machine, the marketplace installs the plugin. From a firmware project directory, Claude Code reports `plugin:agentic-hil:agentic-hil` as connected, its tools match `evals/install/tools.list.expected`, and `project_config_describe` answers `config_file_not_found` with that project as `workspace_root` |
| Over a user installation | With a user-level installation registered by `agent-install` first, the plugin is installed. Only the user-level `agentic-hil` server is connected, no plugin tool is listed, and that server answers `project_config_describe` with `config_file_not_found` and the project as `workspace_root` |

A missing engine, a failed build or run, a timeout and a report without both cases all exit
nonzero. The report records the versions of the Claude Code CLI and python3, and the launch
entry the marketplace copy's `.mcp.json` states.

The first-install case places import sentinels in the firmware project, separate
from the installed plugin. Each sentinel writes a marker when Python imports
it. An unisolated Python control runs a script outside the project with the
project on `PYTHONPATH` and must produce every marker. The gate clears those
markers, then starts the real Claude Code session with the same `PYTHONPATH`.
The case fails if a marker reappears. The report records the imports observed
in the control and during the installed plugin's startup.

Every case runs Claude Code with `MCP_CONNECTION_NONBLOCKING=0` and
`MCP_CONNECT_TIMEOUT_MS=120000` (`evals/install/plugin_gate.py`). These settings make
Claude Code wait at startup for the bundled server to connect, so that the server's first
start, which creates its private environment and installs the hash-checked wheels,
finishes before the init event the gate reads. The gate therefore does not show that a
first session connects under Claude Code's default startup wait.

The gate covers dependency installation from an offline wheelhouse and startup
through the Linux CLI. Live downloads from files.pythonhosted.org, desktop
configuration reloads, model tool selection and startup on Windows and macOS
are outside this gate's coverage.

For changes addressing the launch findings in #1054, attach the Docker report
and logs and the post-change Claude Directory results to the pull request for
the exact tested revision. Record the outcome for both
`COMMAND_SCRIPT_NOT_FOLLOWED` and `INTERPRETER_OPTIONS_BEFORE_FILE`. If a
finding persists, provide the startup trace from
`plugins/agentic-hil/README.md` and explain why isolated mode must take effect
before the launcher's first import. Record the Directory reviewer's explicit
disposition for each persistent finding. Both findings must clear or receive
explicit reviewer acceptance before delivery. Record publisher verification
separately.
