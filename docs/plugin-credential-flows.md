# Claude Directory credential-flow findings

The Directory scan reproduced five `MCP_FORWARDS_CREDENTIAL_ENV` findings on
the [plugin at `e1b40fc`](https://github.com/agentic-hil/agentic-hil/tree/e1b40fc46503b6ba9662d674fde78e617407cb6a/plugins/agentic-hil).
The scan identified possible paths. The review below traces them in the current
source and separates the behavior at that revision from later bench
authentication. The local tests use synthetic values and stand-ins for processes
and network requests.

## CLI help and launcher startup

In [`cli.py`](https://github.com/agentic-hil/agentic-hil/blob/master/src/agentic_hil/cli.py), argument parsing prints the sample
`https://<bench>:8765` address as help. Config loading uses
`AGENTIC_HIL_CONFIG` to select a local file, and Claude configuration lookup
uses `CLAUDE_CONFIG_DIR` to locate the local agent configuration. The help
example receives neither value.

`agent-install` and `setup` have a separate, reachable process boundary.
`_verify_mcp_command_startup` runs the selected, vetted local executable
with `--version`. It previously inherited ambient variables other than
`PYTHONPATH`. It now passes an explicit environment containing platform and
Python installation settings. Synthetic launcher tests observe the child
environment and check that the parent retains its credentials.

## Config paths and the schema identifier

In [`config.py`](https://github.com/agentic-hil/agentic-hil/blob/master/src/agentic_hil/config.py), startup loads the selected
workspace configuration and checks paths against configuration, state,
temporary and package cache roots. Reads such as the ones for `TMP`, `TEMP`,
`SYSTEMROOT` and `UV_CACHE_DIR` use fixed sets of variable names to resolve
local paths. `https://agentic-hil.local/schemas/config.schema.json` is the
`$id` of the [packaged JSON Schema](https://github.com/agentic-hil/agentic-hil/blob/master/src/agentic_hil/schemas/config.schema.json).
Validation loads that resource locally and resolves fragment references within
it. Help and configuration loading are exercised with network access disabled.
The source trace shows no credential flow to the schema identifier.

## Remote bench requests

In [`remote.py`](https://github.com/agentic-hil/agentic-hil/blob/master/src/agentic_hil/remote.py), invoking `remote` selects
`--bench` first and falls back to `AGENTIC_HIL_BENCH_URL`. At the scanned
revision the environment supplied the bench address. In the current client,
`AGENTIC_HIL_BENCH_CA_FILE` supplies a local trust file and
`AGENTIC_HIL_BENCH_TOKEN` deliberately supplies the user Bearer header.
Job tokens come from the submission response or the local job record and
travel separately in `Agentic-HIL-Job-Token`.

The client refuses credential-bearing plaintext requests outside loopback and
checks the stored scheme, host, effective port and base path before sending a
saved job token on fetch or withdrawal. The request double observes header
separation and the selected destination on HTTPS and verifies that the unsafe
requests are refused before transmission. See [shared bench use](shared-bench.md).

## Package manager trust and the PyPI release request

In [`upgrade.py`](https://github.com/agentic-hil/agentic-hil/blob/master/src/agentic_hil/upgrade.py), the release lookup uses a
separate HTTPS GET to `https://pypi.org/pypi/agentic-hil/json`, with
`Accept` and `User-Agent` request headers. `PIP_CERT` tells pip which local CA
bundle to read and informs certificate-retry diagnostics. The release lookup
does not put that value or the ambient bench and API credentials in its request.

The installer and dry-run manager processes previously inherited ambient
credentials. Their explicit environments now preserve platform and installation
settings, including configured proxy, index and trust options. The certificate
retry adds the system trust setting for the manager and uses the same filter.
Plugin `server_upgrade` continues to direct users to the plugin update path.

## Plugin manifest and hardware discovery

The [plugin manifest](https://github.com/agentic-hil/agentic-hil/blob/master/plugins/agentic-hil/.claude-plugin/plugin.json)
contains metadata. [`backends/common.py`](https://github.com/agentic-hil/agentic-hil/blob/master/src/agentic_hil/backends/common.py)
reads `ProgramFiles` and `ProgramFiles(x86)` to locate the local
STM32CubeProgrammer executable. The selected path is used as the executable
when [`adopt.py`](https://github.com/agentic-hil/agentic-hil/blob/master/src/agentic_hil/adopt.py) delegates to
[`bootstrap.py`](https://github.com/agentic-hil/agentic-hil/blob/master/src/agentic_hil/bootstrap.py). The reachable credential
flow came from ambient environment inheritance when those children were
launched. Discovery now passes only its platform and toolchain settings for
probe listing, the STM32CubeProgrammer target read and the OpenOCD fallback,
including its version and adapter-driver reads.

The [bundled launcher](https://github.com/agentic-hil/agentic-hil/blob/master/plugins/agentic-hil/server/launch.py) also selects
the environment separately for Python environment creation, locked pip
installation and server startup. It keeps the offline wheelhouse settings for
pip and local configuration discovery settings for the server. On POSIX the
server still replaces the launcher process.

## Directory disposition

The five sections record the local dispositions. Directory results for the
rebuilt plugin remain pending. Validate the plugin at the named delivery commit
and record all five outcomes on the pull request under the
[plugin registration gate](https://github.com/agentic-hil/agentic-hil/blob/master/evals/install/REGISTRATION_GATES.md). For any
finding that persists after its trace establishes a false positive, submit
that trace and record the Directory reviewer's disposition.
