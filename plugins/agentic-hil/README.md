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

The plugin starts the MCP server with this command, from its `.mcp.json`:

```text
uvx --from "agentic-hil==0.29.0" agentic-hil mcp-stdio
```

`uvx` runs Agentic HIL release 0.29.0 from PyPI. The first start downloads it into uv's cache, and later starts reuse that copy. The server needs `uv` on your `PATH` and network access to PyPI on the first start. If you also have Agentic HIL registered for your user account, the plugin's server stands down and that registration serves the tools.

## Requirements

Python 3.10 or newer on Linux, macOS or Windows, and a board behind a supported debug probe, for example a NUCLEO board with ST-LINK. See the [installation guide](https://github.com/agentic-hil/agentic-hil/blob/master/docs/installation.md) for backends and platforms.

## More information

- Project and documentation: <https://github.com/agentic-hil/agentic-hil>
- Issues: <https://github.com/agentic-hil/agentic-hil/issues>

## License

Apache-2.0. See [LICENSE](https://github.com/agentic-hil/agentic-hil/blob/master/LICENSE).
