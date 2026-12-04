# Agentic Hardware-in-the-Loop

Develop firmware on the real board, not in a simulator. With this plugin your agent flashes the firmware, resets the board and reads its UART or CAN output through a debug probe on your bench. The agent checks its result on the real board and can correct the firmware from what it measured.

Every hardware action passes a policy gate. The bench owner decides which boards, ports and actions an agent may use. Agentic HIL leases a board to one session at a time, records each step and leaves the board in a safe state at the end.

## What the plugin contains

- The `agentic-hil` skill. It tells the agent how to plan a hardware test, run it on the bench and read the evidence.
- The Agentic HIL MCP server provides the hardware tools. Install it once with the installer below.

## Install

Add the marketplace and install the plugin in Claude Code:

```text
/plugin marketplace add agentic-hil/agentic-hil
/plugin install agentic-hil@agentic-hil
```

Install the Agentic HIL command and MCP server for your user. No admin rights are needed.

Linux and macOS:

```bash
curl -LsSf https://agentic-hil.github.io/install.sh | sh
```

Windows, in PowerShell:

```powershell
irm https://agentic-hil.github.io/install.ps1 | iex
```

Restart Claude Code after the installation so that it loads the server.

## Requirements

Python 3.10 or newer on Linux, macOS or Windows, and a board behind a supported debug probe, for example a NUCLEO board with ST-LINK. See the [installation guide](https://github.com/agentic-hil/agentic-hil/blob/master/docs/installation.md) for backends and platforms.

## More information

- Project and documentation: <https://github.com/agentic-hil/agentic-hil>
- Issues: <https://github.com/agentic-hil/agentic-hil/issues>

## License

Apache-2.0. See [LICENSE](https://github.com/agentic-hil/agentic-hil/blob/master/LICENSE).
