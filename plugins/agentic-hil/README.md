# Agentic Hardware-in-the-Loop

Develop firmware on the real board, not in a simulator. With this plugin your agent flashes the firmware, resets the board and reads its UART or CAN output through a debug probe on your bench. The agent checks its result on the real board and can correct the firmware from what it measured.

Every hardware action passes a policy gate. The bench owner decides which boards, ports and actions an agent may use. Agentic HIL leases a board to one session at a time, records each step and leaves the board in a safe state at the end.

## What the plugin contains

- The `agentic-hil` skill. It tells the agent how to plan a hardware test, run it on the bench and read the evidence.
- The Agentic HIL MCP server, which the plugin starts itself. It provides the hardware tools.

## Install

Add the marketplace and install the plugin in Claude Code:

```text
/plugin marketplace add agentic-hil/agentic-hil
/plugin install agentic-hil@agentic-hil
```

Follow the [installation guide](https://github.com/agentic-hil/agentic-hil/blob/master/docs/installation.md) to install the Agentic HIL command for your user account on Linux, macOS or Windows, if you want a persistent install. No admin rights are needed. The plugin does not need this step to start the server.

Restart Claude Code after the installation so that it starts the server.

## What the plugin runs and fetches

The plugin starts the MCP server from its own folder, with this command from its `.mcp.json`:

```text
python3 -I "${CLAUDE_PLUGIN_ROOT}/server/launch.py" mcp-stdio --claude-code-plugin
```

The plugin bundles the server source in `server/agentic_hil` and the dependency list in `server/requirements.txt`, so you can read the exact code that runs. That copy changes only when the plugin itself is updated. The launcher needs Python 3.10 or newer, started as `python3`, on your `PATH`. On the first start it creates a private virtual environment and installs the dependencies named in `server/requirements.txt` from the PyPI package index at pypi.org, which lists the files, and from files.pythonhosted.org, which serves them. Each package is checked against the SHA-256 hash listed for it in that file, and only prebuilt wheels are installed. The environment is stored in the plugin's data directory, or in `~/.cache/agentic-hil/plugin` when Claude Code names none, and later starts reuse it. The first start therefore needs network access to pypi.org and files.pythonhosted.org. On Debian and Ubuntu it also needs the `python3-venv` package.

To review the startup path, follow `.mcp.json` into `server/launch.py`. The
`-I` option puts Python in isolated mode before the first import. It ignores
`PYTHONPATH` and excludes the user site-packages directory. The launcher
explicitly adds its own bundled `server` directory to `sys.path`, while
Python keeps the firmware project off the import path.

Once the private environment is ready, its interpreter re-enters
`server/launch.py` in isolated mode and calls the bundled MCP entry point in
`server/agentic_hil/cli.py`. The launch preserves Claude Code's working
directory, so the server binds to the firmware project. On POSIX, the launcher
uses `execve` to replace itself with the server process, so a `SIGTERM` to the
launcher also ends the server. On Windows, the launcher runs the server as a
child process and returns its exit status.

By default Claude Code starts the session without waiting for the server. So in the first session the server can be listed as pending while the first start creates the environment and installs the dependencies, and its hardware tools are not available yet. To check that it has connected, run `/mcp` in Claude Code. Once `plugin:agentic-hil:agentic-hil` shows as connected, its tools are available.

If you also have Agentic HIL registered for your user account, the plugin's server stands down and that registration serves the tools. The plugin's server looks for that registration where Claude Code keeps it: in `.claude.json` in the directory `CLAUDE_CONFIG_DIR` names, or in `~/.claude.json` in your home directory when that variable is not set. If the registered `agentic-hil` command no longer exists, for example after you removed that installation, the plugin's server answers instead.

## Requirements

Python 3.10 or newer on Linux, macOS or Windows, and a board behind a supported debug probe, for example a NUCLEO board with ST-LINK. See the [installation guide](https://github.com/agentic-hil/agentic-hil/blob/master/docs/installation.md) for backends and platforms.

## More information

- Project and documentation: <https://github.com/agentic-hil/agentic-hil>
- Issues: <https://github.com/agentic-hil/agentic-hil/issues>

## License

Apache-2.0. See [LICENSE](https://github.com/agentic-hil/agentic-hil/blob/master/LICENSE).
