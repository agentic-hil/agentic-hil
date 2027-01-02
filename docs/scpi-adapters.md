# SCPI adapters

An SCPI adapter drives a signal source that stimulates an input of the board under test. It can set a voltage or a current, run a ramp, simulate a broken wire and read back what is at the terminal. SCPI is the text command language of IEEE 488.2 instruments.

Agentic HIL speaks it to a local program that it starts itself, one command per line on stdin and one answer per query on stdout. The program comes from the instrument's vendor or from you. It needs no network port, and this package carries no driver for it. [What an adapter program has to support](#what-an-adapter-program-has-to-support) lists the commands.

## Configuration

The owner of the bench declares each adapter by hand in the [authoritative configuration](configuration.md#scpi-adapters), from `version: 2` on:

```yaml
adapters:
  source:
    executable: /opt/vendor/scpi-source   # absolute path, outside the workspace
    args: ["--unit", "1"]                 # fixed, used unchanged
    resource_id: bench-source             # the lock's name, never the serial
    identity:                             # the first three fields of the *IDN? answer
      manufacturer: "ACME"
      model: "SIG-1"
      serial_number: "<the serial the instrument reports>"
    limits:                               # a quantity without limits is not available
      voltage: {min: 0, max: 3.3}         # volts
      current: {min: 0, max: 0.02}        # amperes
    ranges: [LOW, HIGH]                   # the range names a call may select
    faults: [OPEN]                        # the fault names a call may inject
    permissions:
      allow_drive: false                  # the default; reading needs no grant
    start_timeout_s: 10                   # 0.1 to 60, for the first answer
    reply_timeout_s: 5                    # 0.1 to 60, for every later answer
    shutdown_timeout_s: 5                 # 0.1 to 30, then the program is killed
    self_test_timeout_s: 30               # 0.1 to 600, for the answer to *TST?
```

`executable`, `resource_id`, `identity` and `limits` are required. The timeouts shown are the defaults.

- **One file, one name.** `executable` has to be a file with a single hard link, and a program that is installed under several hard links is refused. A symbolic link is followed to its target.
- **Nothing from a tool call reaches the command line.** The program is started with `args` as they stand in the file.
- **Another unit is refused.** `*IDN?` is the first command sent. When the manufacturer, the model or the serial number differs, the call fails and no other command follows. Two entries with the same identity are refused at load.
- **Limits are checked before anything is sent**, for both ends of a ramp too. The refusal names the requested value and the limit it breaks.
- **Only listed names are sent.** A range, a fault or a quantity the entry does not list is refused as `not_supported` with `status: unsupported`, without contact.

`agentic-hil grant adapters.source.allow_drive` opens the grant. A running server adopts it, like every other change to this section, when it restarts.

## The tools

Every tool takes `adapter_id`, the name of the entry. None of them takes SCPI text.

| Tool | Further arguments | Grant | Sends |
|---|---|---|---|
| `adapter_status` | none | none | `*IDN?`, `OUTP?` |
| `adapter_measure` | `quantity` | none | `MEAS:VOLT?` or `MEAS:CURR?` |
| `adapter_select_range` | `range` | `allow_drive` | `SOUR:RANG <name>` |
| `adapter_output` | `on`, `release` | `allow_drive`, none with `release` | `OUTP ON` or `OUTP OFF`, then `OUTP?` |
| `adapter_set_value` | `quantity`, `value` | `allow_drive` | `SOUR:VOLT <V>` or `SOUR:CURR <A>` |
| `adapter_ramp` | `quantity`, `start`, `target`, `duration_ms` | `allow_drive` | `SOUR:RAMP <VOLT or CURR>,<start>,<target>,<duration_ms>` |
| `adapter_inject_fault` | `fault` | `allow_drive` | `SOUR:FAULT <NAME>` |
| `adapter_clear_fault` | none | `allow_drive` | `SOUR:FAULT:CLE` |
| `adapter_intermittent` | `period_ms`, `duty`, `seed` | `allow_drive` | `SOUR:FAULT:INT <period_ms>,<duty>,<seed>` |
| `adapter_self_test` | none | `allow_drive` | `OUTP?`, then `*TST?` |

- `quantity` is `voltage` or `current`. Values are in volts and amperes and are sent as written, never rounded.
- `duration_ms` and `period_ms` are 1 to 600000. `duty` is 0 to 1, and the instrument's documentation says what it is a share of. `seed` has no default, so a result always says which pattern ran.
- After every command the error queue is read with `SYST:ERR?` until it answers code 0. Any entry fails the call as `adapter_instrument_error`, with the instrument's codes and texts in `instrument_errors`.
- A query the instrument refuses fails the same way, with the query in `refused_query`. It carries no reading, and `output_on` is null when the output state was asked for.
- A measurement the instrument cannot give fails as `adapter_no_measurement` and has no `value`. `reason` is `not_a_number`, `overflow` or `negative_overflow`.
- `adapter_output` reads the state back, and a state other than the one asked for fails the call.
- `adapter_output` with `on: true` needs a successful `adapter_set_value` or `adapter_ramp` in the same session, after the last `adapter_select_range`. Otherwise it is refused as `adapter_value_not_set` without contact, because the instrument could still hold a value from before that was never held to the limits.
- `adapter_self_test` is refused as `adapter_output_on` while the output reads on.
- Before the first change in a session, `OUTP?` is asked. When the output is on and this session did not switch it on, the call fails as `adapter_output_on` and changes nothing. `adapter_output` with `on: false` clears that.

## One session per adapter

The first call on an adapter starts its program. The program then serves every later call, so the instrument keeps its range, its values and its faults between them. The adapter is locked as long as the session lasts.

A session ends:

- on `adapter_output` with `on: false` and `release: true`;
- with `bench_run_stop`, when the run declared the adapter as `{"kind": "adapter", "id": "source"}`;
- at the end of a test plan, of `agentic-hil adapter` and of each pytest test;
- when the server stops;
- after a failure that leaves the program's answers unusable. The table below names them.

A session that may drive the instrument ends in this order: `OUTP OFF`, the error queue, `OUTP?`, the error queue again, end of stdin. The program then has `shutdown_timeout_s` to exit before it is killed. A kill is told in the summary and does not fail an ending whose output was confirmed off. The result carries `output_off_confirmed`, `exit_code` and `killed`. Without `allow_drive` the session cannot have switched anything, so the output is left alone and `output_off_confirmed` is null.

Only the answer to `OUTP?` confirms that the output is off, and only when every line up to the end of the session matched its question. A line too many, or an entry on the error queue behind that answer, leaves it unconfirmed. The result then fails with `adapter_output_unconfirmed` and the adapter is quarantined: inside a run it refuses further use until that run ends, outside one the incident ends with the call, as for a [power supply](power-supplies.md#when-a-write-does-not-hold). Check the instrument itself before you touch the wiring.

The end of the incident proves nothing about the output. The next session asks the instrument before it changes anything, and while the output is still on every change is refused as `adapter_output_on`. This also holds for a server or a command started later.

`bench_run_stop` fails when the ending of an adapter session failed, with the `error_type` of that ending and every ending in `adapter_endings`. The run is over and its devices are free all the same.

**A server that is killed cannot switch anything off.** That covers a server ended by SIGTERM and a job the shared bench ends after its grace period. The program then only sees its stdin close, which is why it has to switch the output off by itself at that point.

## Failures

| Error type | When | Session |
|---|---|---|
| `adapter_limit_exceeded` | A value lies outside the limits. Nothing was sent. | unchanged |
| `adapter_value_not_set` | The output was to go on without a value set in this session since the last range. Nothing was sent. | unchanged |
| `adapter_output_on` | The output is on before a self-test, or before the first change of a session. Nothing was changed. | stays |
| `adapter_no_measurement` | The instrument has no measurement to give. | stays |
| `adapter_start_failed` | The program could not be started. | none |
| `adapter_identity_mismatch` | `*IDN?` names another unit. | ends |
| `adapter_process_exited` | The program exited or closed its stdout. | ends |
| `adapter_timeout` | No answer came in time. | ends |
| `adapter_reply_oversized` | An answer is longer than 4096 bytes. | ends |
| `adapter_reply_malformed` | An answer is not ASCII, has the wrong form or came without a question, or a query got neither an answer nor an error. | ends |
| `adapter_output_unconfirmed` | The output does not read back as asked. | stays after `on: true`, ends otherwise |
| `adapter_instrument_error` | The error queue had an entry, or a query was refused. | stays, ends after 32 entries |
| `adapter_self_test_failed` | `*TST?` answered a code other than 0. | stays |
| `adapter_stderr_output` | The program wrote to stderr. | stays |

- When one call meets several failures, `error_type` names one and `further_errors` lists the others.
- Text on stderr fails the call even beside a valid answer. It never cuts the exchange short and is never read as an answer. Up to 4096 bytes of it are in `stderr`. Text that arrives after a call is reported by the next one.
- After a late, oversized or malformed answer, later lines can no longer be matched to questions. The ending still sends `OUTP OFF`, but takes no answer as proof, so the output counts as unconfirmed.

## The same calls everywhere

- **Command line.** `agentic-hil adapter` makes one or more calls on one adapter, stops at the first that fails, and always ends the session:

    ```bash
    agentic-hil adapter \
      --call adapter_set_value '{"adapter_id": "source", "quantity": "voltage", "value": 1.2}' \
      --call adapter_output '{"adapter_id": "source", "on": true}' \
      --call adapter_measure '{"adapter_id": "source", "quantity": "voltage"}'
    ```

- **pytest.** `agentic_hil.call("adapter_measure", {"adapter_id": "source", "quantity": "voltage"})`, as for every other tool.
- **Test plans.** Each tool is an action of the same name from `version: 9` on, with the adapter in `device:` or `adapter_id:`. A plan with a step outside the limits, the lists or the grant starts nothing. However the plan ends, its cleanup switches the output off, and a plan whose ending fails has failed.
- **Shared bench.** A job uses an adapter through the steps of its plan.

## A complete example

[`examples/scpi_adapter_demo`](https://github.com/agentic-hil/agentic-hil/tree/master/examples/scpi_adapter_demo) has a whole bench configuration with one adapter and this plan for it:

```yaml
version: 9
name: scpi-adapter-demo
steps:
  - {device: source, action: adapter_status}
  - {device: source, action: adapter_select_range, range: LOW}
  - {device: source, action: adapter_set_value, quantity: voltage, value: 0.5}
  - {device: source, action: adapter_output, "on": true}
  - {device: source, action: adapter_measure, quantity: voltage}
  - {device: source, action: adapter_ramp, quantity: voltage, start: 0.5, target: 2.5, duration_ms: 500}
  - {device: source, action: delay, duration_ms: 500}
  - {device: source, action: adapter_inject_fault, fault: OPEN}
  - {device: source, action: adapter_clear_fault}
```

The key `"on"` needs its quotes: YAML reads a bare `on` as a boolean and the plan is refused. The `delay` is there because a program may answer at the start of a ramp. On your own bench, the steps that read the board, such as `uart_read` with a `comparator`, go between these.

Copy `config.example.yaml` to the authoritative configuration's location, fill in your instrument, set `allow_drive: true`, and run the plan:

```bash
agentic-hil test-reactor --test-config testconfig.yaml
```

## What an adapter program has to support

The program reads one command per line from stdin, ended by a line feed. Only the commands that end in `?` are answered, each with one line of ASCII on stdout. Nothing else is written there, also not at the end of stdin.

| Command | What it does | Answer |
|---|---|---|
| `*IDN?` | names the instrument | manufacturer, model, serial number and firmware, separated by commas |
| `*TST?` | runs the self-test | an integer, 0 for passed |
| `SYST:ERR?` | takes the oldest entry from the error queue | `<code>,"<text>"`, with code 0 when the queue is empty |
| `OUTP ON`, `OUTP OFF` | switches the output | none |
| `OUTP?` | reads the output state | `0` or `1` |
| `SOUR:RANG <name>` | selects a range | none |
| `SOUR:VOLT <V>`, `SOUR:CURR <A>` | sets the value | none |
| `SOUR:RAMP <VOLT or CURR>,<start>,<target>,<duration_ms>` | runs a ramp | none |
| `SOUR:FAULT <NAME>` | injects a fault | none |
| `SOUR:FAULT:CLE` | ends the fault | none |
| `SOUR:FAULT:INT <period_ms>,<duty>,<seed>` | lets the fault come and go | none |
| `MEAS:VOLT?`, `MEAS:CURR?` | measures at the terminal | a number in volts or amperes, or `9.91E+37` without a measurement |

- Numbers arrive as plain decimals, never with an exponent.
- A command the program rejects puts an entry on the error queue. That is the only way Agentic HIL learns of it.
- A query it refuses puts an entry on the queue too and gets no answer line, as IEEE 488.2 has it. A query with neither an answer nor an entry ends the session.
- `SYST:ERR?` follows every query at once, before the answer has been read. The program works through its lines in order and throws none away: first the answer, then the error queue. Only the first `*IDN?` of a session is sent alone, so that another unit gets no second command, and a program that refuses it runs into `start_timeout_s`.
- An entry has the form `<integer>,"<text>"`, with the quotes and with a quote inside the text doubled. No answer to another query may have that form.
- A measurement the program cannot give is answered with the SCPI number for "not a number", `9.91E+37` in any notation or `NAN`, and an entry on the error queue that says why. `9.9E+37` and `-9.9E+37` stand for values above and below the range. None of them, and nothing larger, is ever passed on as a value.
- The answer to `*TST?` may take `self_test_timeout_s`.
- `SYST:ERR?` after a ramp may be answered at the start or at the end of the ramp. The wait is `reply_timeout_s` plus the duration.
- Every answer leaves the program at once. A program that buffers its stdout has to flush after each line.
- stderr is for problems only, because any text there fails a call.
- At the end of stdin, the program switches the output off and exits.

An adapter that never uses a command, such as the fault commands with no `faults` listed, needs no support for it.

## Serials

The instrument's serial number stands in clear in the authoritative configuration only. The configured one, and any other a unit reports in its `*IDN?` answer, is masked in every result, report, lock record and log ([Safety model](safety-model.md#scpi-adapter-serials)).
