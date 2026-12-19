# Use case: check a Zephyr change on the real board

**The problem.** A change to a Zephyr board file or driver builds, and the
build says nothing about the chip. Whether the watchdog really resets the
board, or whether an ADC returns samples, shows only on the hardware. A coding
agent that edits the devicetree needs that answer before it reports the change
as done.

**What Agentic Hardware-in-the-Loop (Agentic HIL) does.** Zephyr's build stays
as it is: `west build` writes `zephyr.elf`. A test plan names that file,
flashes it through the debug probe, resets the board and compares the console
output with the lines the plan expects. The agent runs the plan over MCP and
reads the result. Agentic HIL does not install Zephyr, its SDK or `west`.

The two runs below are from
[zephyrproject-rtos/zephyr#129328](https://github.com/zephyrproject-rtos/zephyr/pull/129328),
which Zephyr merged on 2026-12-18. The board is a NUCLEO-F446RE on its
on-board ST-LINK, without added wiring. The pull request text carries all six
plans, their console output and the source of the test applications.

## A Zephyr test suite on the board

Zephyr's own test suites print their verdict on the console. A plan that
flashes the suite and waits for that verdict runs it on the real chip. This is
the plan for Zephyr's ADC API test, built into `build/adc-api`:

```yaml
{
  "version": 7,
  "name": "adc-api",
  "steps": [
    {"action": "flash", "debugger": "f446re", "image_path": "build/adc-api/zephyr/zephyr.elf", "reset_after_flash": false},
    {"action": "uart_open", "port_id": "f446re_vcp", "clear_buffer": true},
    {"action": "reset", "debugger": "f446re", "mode": "run"},
    {"action": "uart_expect", "port_id": "f446re_vcp", "pattern": "PROJECT EXECUTION SUCCESSFUL\\r?\\n", "timeout_s": 35},
    {"action": "uart_close", "port_id": "f446re_vcp"}
  ]
}
```

`f446re` and `f446re_vcp` are the names of the debug probe and of the serial
port in the bench configuration ([Configuration](../configuration.md)). The
board answered:

```text
SUITE PASS - 100.00% [adc_basic]: pass = 8, fail = 0, skip = 1, total = 9 duration = 0.610 seconds
...
PROJECT EXECUTION SUCCESSFUL
```

On Zephyr `main` before the change, the same test did not build for this
board.

## A reset that only the chip can show

The second plan checks the independent watchdog. The test application feeds
the watchdog 30 times, stops feeding it and prints the reset cause after each
boot. The plan passes only if the board comes back with the watchdog flag set:

```yaml
{
  "version": 7,
  "name": "watchdog",
  "steps": [
    {"action": "flash", "debugger": "f446re", "image_path": "build/watchdog/zephyr/zephyr.elf", "reset_after_flash": false},
    {"action": "uart_open", "port_id": "f446re_vcp", "clear_buffer": true},
    {"action": "reset", "debugger": "f446re", "mode": "run"},
    {"action": "uart_expect", "port_id": "f446re_vcp", "pattern": "HQ774 WDT boot watchdog=[01] cause=0x[0-9a-f]+\\r?\\n", "timeout_s": 12},
    {"action": "uart_expect", "port_id": "f446re_vcp", "pattern": "HQ774 WDT fed n=30 ok=30 ms=(?:[3-9][0-9]{3}|[1-9][0-9]{4,})\\r?\\n", "timeout_s": 10},
    {"action": "uart_expect", "port_id": "f446re_vcp", "pattern": "HQ774 WDT stop\\r?\\n", "timeout_s": 4},
    {"action": "uart_expect", "port_id": "f446re_vcp", "pattern": "HQ774 WDT boot watchdog=1 cause=0x[0-9a-f]+\\r?\\n", "timeout_s": 5},
    {"action": "uart_close", "port_id": "f446re_vcp"}
  ]
}
```

```text
*** Booting Zephyr OS build 4.5.99 ***
HQ774 WDT boot watchdog=0 cause=0x3
HQ774 WDT fed n=30 ok=30 ms=3003
HQ774 WDT stop
*** Booting Zephyr OS build 4.5.99 ***
HQ774 WDT boot watchdog=1 cause=0x11
```

These are the first six lines of the recorded output. The first boot follows the reset from the plan. The second boot is the
watchdog's own reset, about half a second after the last feed.

## In your Zephyr workspace

Install Agentic HIL as described in
[Begin in your existing firmware project](develop-on-your-board.md#begin-in-your-existing-firmware-project),
restart your agent, open the workspace and give it a concrete task, for
example:

> Set up the board attached to this computer for this Zephyr workspace.
> Build `samples/hello_world` for my board with `west build`, flash it and
> check that the console prints `Hello World!`. Keep the test plan and the run
> evidence.

Replace the sample and the expected line with the application and the console
line of your change. The image must lie inside the workspace that the bench
configuration names, so build into a directory below it.

## What these runs do not show

- They cover one board, the NUCLEO-F446RE, with ST-LINK. Whether your board
  works depends on its probe and backend:
  [Check your probe and backend](develop-on-your-board.md#check-your-probe-and-backend).
- Twister was not used. Each plan flashes one image that `west build`
  produced.
- A plan compares console output. ADC accuracy and the DAC output voltage were
  not measured in these runs.

[Measured upstream changes](upstream-changes.md) lists this change and the
other merged changes with their reports.
