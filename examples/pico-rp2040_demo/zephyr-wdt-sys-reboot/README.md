# HQ #741: does the RP2040 watchdog still reset after sys_reboot()?

## Feasibility

Question: on a Raspberry Pi Pico H (RP2040, `rpi_pico`), does a watchdog armed before
`sys_reboot()` still reset the chip after the reboot, and does Zephyr PR #128135 change
that? The campaign has six variants, each run for ten reboots, and the bench
(Agentic Hardware-in-the-Loop (Agentic HIL)) reads the outcome of every run from the
firmware's own state. The verdict of a variant comes only from `evaluate.py` applied to the
gate readings, never from a development job.

The firmware builds for the main tree (see Build and reproduce). The PR tree and the six
variant builds are checked by the gate. The results are in Results: one row per variant,
derived from the gate readings by the evaluator's rules.

## Setup

- Board: Raspberry Pi Pico H, RP2040, `rpi_pico`.
- Console: UART0 of the board, the Zephyr console at 115200 baud. The bench reads it as
  `pico_h_uart`.
- Debugger: a Raspberry Pi Debug Probe, driven through pyocd as `pico_h`. The plans flash,
  reset and attach through it and never write to the UART.
- Probe identity: the serial number of the probe and its device path are not published.
  They appear as `<probe-serial>` and `<redacted>`.

## Build and reproduce

The two trees:

- `main`: Zephyr at commit `5f4d3f634aaa90ad54f2f53be2f8789acfed3b00`
  (https://github.com/zephyrproject-rtos/zephyr/commit/5f4d3f634aaa90ad54f2f53be2f8789acfed3b00).
  The bundle builds on this base. The main branch has moved on since; its head observed on
  2026-12-07 was `fd3e8135dc0a70df86397f514b91455da911a3c2`, which is 98 commits ahead of
  the base.
- `pr128135`: the same base with the two changed files of PR #128135 applied. The PR head is
  https://github.com/zephyrproject-rtos/zephyr/commit/73c44492893b7e70280f2d21e13f658b8e030487,
  one commit whose own parent is `df7ac29b3886d29eacd0975e16e9c84187534c20`. The bundle does
  not build on that parent but on the base above.

Each variant is one build of `firmware/` with the bound build tool. The argument lists
are the ones of the gate's build checks:

| Variant | Build command arguments |
|---|---|
| main | `--tree main --app validation/hq-741/firmware --build-dir validation/hq-741/build/main` |
| main-disable | `... --build-dir validation/hq-741/build/main-disable -- -DCONFIG_HQ741_DISABLE_IN_NEW_BOOT=y` |
| pr-n | `--tree pr128135 ... --build-dir validation/hq-741/build/pr-n -- -DCONFIG_WDT_DISABLE_AT_BOOT=n` |
| pr-n-disable | `--tree pr128135 ... --build-dir validation/hq-741/build/pr-n-disable -- -DCONFIG_WDT_DISABLE_AT_BOOT=n -DCONFIG_HQ741_DISABLE_IN_NEW_BOOT=y` |
| pr-y | `--tree pr128135 ... --build-dir validation/hq-741/build/pr-y -- -DCONFIG_WDT_DISABLE_AT_BOOT=y` |
| pr-y-disable | `--tree pr128135 ... --build-dir validation/hq-741/build/pr-y-disable -- -DCONFIG_WDT_DISABLE_AT_BOOT=y -DCONFIG_HQ741_DISABLE_IN_NEW_BOOT=y` |

The toolchain of the gate's builds is Zephyr SDK 1.0.1 with GCC 14.3.0 and Zephyr 4.5.99,
with the modules hal_rpi_pico (2e9dbf14fa) and cmsis_6 (1c1840af7a). The file
`evidence/build-manifest.json` records the trees, the toolchain, the modules and the ELF
SHA-256 of each variant, as the flash steps of the frozen gate reported them. A bench flash
receipt of a development job, run on each variant's worktree ELF, reports the same digest; the
manifest names those jobs (see How this was made).

Print the result table from the gate readings with the evaluator (standard library only):

    python3 validation/hq-741/evaluate.py validation/hq-741/evidence/gate-readings.json

## Firmware records and symbols

The campaign prints one record per line on UART0:

- `HQ741 B variant=<code> cause=0x<8 hex> reason=0x<8 hex> chip_reset=0x<8 hex> ctrl0=0x<8 hex> ctrl1=0x<8 hex>`:
  banner of every boot. It holds the reset causes and the watchdog registers the boot read;
  `ctrl1` is read 100 ms after `ctrl0`.
- `HQ741 S variant=<code> runs=10`: campaign start.
- `HQ741 A run=<k>`: run `k` is armed; a 3000 ms watchdog with a SoC reset, then `sys_reboot()`.
- `HQ741 D run=<k> rc=<rc>`: result of `wdt_disable()` in the boot after the reboot. Only
  the variants with `CONFIG_HQ741_DISABLE_IN_NEW_BOOT=y` print it.
- `HQ741 O run=<k>`: the 8 s observation ended without a reset.
- `HQ741 E run=<k> outcome=<watchdog_reset|other_reset|no_reset> word=0x<8 hex digits>`:
  run `k` is closed with its outcome and run word.
- `HQ741 Z done runs=10 ok=<0|1>`: campaign done; the watchdog is stopped and the device idles.
- `HQ741 F <step> rc=<rc>` (or `HQ741 F watchdog device not ready`): a firmware step failed;
  the campaign reports `ok=0`.

The state of the campaign lives in `.noinit` and survives the reboots. The bench reads 16
symbols after the campaign (plan steps 9 to 24): `hq741_variant`, `hq741_runs_done`,
`hq741_campaign_ok`, `hq741_run0` to `hq741_run9` (the run words), `hq741_time_delta_min`,
`hq741_time_delta_max` and `hq741_end_ctrl`. The time deltas are the measured lengths of the
100 ms window in milliseconds; `hq741_end_ctrl` is the watchdog control register after the
campaign's disarm.

Run word bits (`FLAG_NAMES` in `evaluate.py`): 0 recorded; 1 reboot cause watchdog from
hwinfo; 2 reboot cause software from hwinfo; 3 `WATCHDOG.REASON` timer; 4 reboot reason
force; 5 chip reset had POR; 6 had RUN; 7 had PSM restart; 8 `CTRL.ENABLE` read first in the
observing boot; 9 `CTRL.ENABLE` read after the optional `wdt_disable()`; 10 `time_decreased`
(the second `CTRL.TIME` read, 100 ms after the first, is lower than the first); 11
`disable_called`; 12 `disable_failed`; 13 observed reset; 14 observed reset by the watchdog;
15 observation complete.

Known limits of these measurements:

- `WATCHDOG.REASON` stays set after the first watchdog reset of a campaign, also in the
  boots that follow a `sys_reboot()`. Bit 3 therefore does not tell one reset from the
  next. Bit 14 is set only when the reset has a watchdog cause (bit 1 or bit 3) and the
  watchdog was still enabled in the observing boot (bit 9).
- The firmware does not write the chip reset flags any more: a clear write was observed not
  to clear them. Bits 5 to 7 therefore show the sticky state, and in the development dry run
  `chip_reset` showed the power-on flag in every boot.
- Bit 10 reports only whether `CTRL.TIME` went down within 100 ms. It does not say whether
  the countdown runs or stops. In the development dry run the two reads were equal in every
  boot, so bit 10 was clear in every run. The reset outcome carries the verdict.
- In the development dry run the hwinfo bits 1 and 2 stayed clear in every boot, including
  the boots after a watchdog reset. The verdict does not use them; it uses the outcome.
- In the development dry run, the boot after a watchdog reset still read `CTRL.ENABLE` set
  and `CTRL.TIME` at its load value. The outcome of such a reset is therefore not visible in
  the control register; the run word records it through the reset flags of the next boot.

## Test plans

`plans/<variant>.yaml` is the bench plan of each variant: flash the image of the variant,
reset it, read the `B` and `S` records of the boot and the ten `A`/`E` pairs of the UART, read
the `Z` line, then attach the debugger and read the 16 symbols. The plans for the six variants
are `plans/main.yaml`, `plans/main-disable.yaml`, `plans/pr-n.yaml`, `plans/pr-n-disable.yaml`,
`plans/pr-y.yaml` and `plans/pr-y-disable.yaml`. They never write to the UART.

## Results

The table is authored Markdown, one row per variant, and each variant ran ten reboots. It is the
table that `evaluate.py` prints for the gate readings:

```
python3 validation/hq-741/evaluate.py validation/hq-741/evidence/gate-readings.json
```

| Variant | Tree | CONFIG_WDT_DISABLE_AT_BOOT | wdt_disable() in new boot | Runs | WDT enabled after sys_reboot | CTRL.TIME lower after 100 ms | Watchdog reset | Other reset | No reset | Verdict |
|---|---|---|---|---|---|---|---|---|---|---|
| main | main | n/a | no | 10 | 10/10 | 0/10 | 10 | 0 | 0 | watchdog_fires |
| main-disable | main | n/a | yes | 10 | 10/10 | 0/10 | 10 | 0 | 0 | watchdog_fires |
| pr-n | pr128135 | n | no | 10 | 10/10 | 0/10 | 10 | 0 | 0 | watchdog_fires |
| pr-n-disable | pr128135 | n | yes | 10 | 10/10 | 0/10 | 0 | 0 | 10 | no_reset |
| pr-y | pr128135 | y | no | 10 | 0/10 | 0/10 | 0 | 0 | 10 | no_reset |
| pr-y-disable | pr128135 | y | yes | 10 | 0/10 | 0/10 | 0 | 0 | 10 | no_reset |

The reset columns count the outcomes of the ten runs. `WDT enabled after sys_reboot` counts the
runs whose first `CTRL.ENABLE` read in the observing boot was set (bit 8). The column
`CTRL.TIME lower after 100 ms` is the register comparison only: it counts bit 10 and does not
enter the verdict. In every observing boot of every variant, CTRL read the same value before and
after the 100 ms window. The value was 0x405b8d80 where the watchdog was enabled: ENABLE set, and
TIME = 6000000, the loaded 3000 ms at two counts per microsecond (RP2040-E1). This held also in
the boots that later ended in a watchdog reset. The banner records (`HQ741 B ... ctrl0= ctrl1=`)
in the console logs below show these raw values. Why TIME did not change in the window was not
investigated. The verdict is `watchdog_fires` when every run is a watchdog reset, `no_reset`
when no run is a reset, and `mixed` otherwise.

Provenance. The readings are the values of the six plan checks of the frozen gate in execution
3d229b78 (gate checks 10 to 15, one per plan: `plans/main.yaml`, `plans/main-disable.yaml`,
`plans/pr-n.yaml`, `plans/pr-n-disable.yaml`, `plans/pr-y.yaml`, `plans/pr-y-disable.yaml`).
Execution a5f61cd8 read the same values. The implementing agent had no shell: it derived each cell
from `evidence/gate-readings.json` by the decode rules of `evaluate.py` and did not run the script.
The acceptance test runs `verify_campaign` on the readings and compares every cell of this table
with its result. The table is not written to any file; `evidence/results.json` is not part of the
bundle.

The PR tree is the base `5f4d3f634aaa90ad54f2f53be2f8789acfed3b00` with the two changed files of
PR #128135 applied. It is not the PR's parent `df7ac29b3886d29eacd0975e16e9c84187534c20`, and the
PR head `73c44492893b7e70280f2d21e13f658b8e030487` itself was not built.

Reading: in the main tree the watchdog resets the chip in all ten runs, with and without
`wdt_disable()` in the new boot. In the PR tree with `CONFIG_WDT_DISABLE_AT_BOOT=n`, the reset
happens without the call and does not happen with it. With `CONFIG_WDT_DISABLE_AT_BOOT=y`, no run
has a reset.

## Diagnostic reports and console logs

`evidence/diagnostic/<variant>/` holds `report.json` and `console.txt` for each variant. They
come from the passing plan runs of gate execution 3d229b78, the source of
`evidence/gate-readings.json`. `report.json` is the bench's canonical plan report.
`console.txt` holds the text of every `uart_read` match in step order: step 4, then
`5.<iteration>.1` for the ten runs, then step 6. The image SHA-256 is the digest the flash step
reported. It equals `flash_artifact_sha256` in `evidence/gate-readings.json`. The operator
copied and redacted these files after delivery (#746).

| Variant | Plan | Bench job | Run | Image SHA-256 |
|---|---|---|---|---|
| main | `plans/main.yaml` | job-7443192860d0441b | run-b60ab49f320a343b | `8fcf7b21bc1ea751b009507c582a367a0add009806bbb29e18253e2473065204` |
| main-disable | `plans/main-disable.yaml` | job-09cbe7bd68cd1496 | run-4580cd8fc4ad706c | `7c4643a214c1785675cc70d4c2d7376c701d46a49d6f75bd13346cbb0abbbb0d` |
| pr-n | `plans/pr-n.yaml` | job-f42bcde6f62cf85f | run-20a41dc4bfcca159 | `e27c80533e045081cafc0b567270b7871b6d37f96f49d798a2f61d4e700cc76e` |
| pr-n-disable | `plans/pr-n-disable.yaml` | job-c13387237cf0ce34 | run-ee3fdf1fca253f4d | `2688d0e0f4f8fdc63acb72c9c4aab04ca857486e897c722bbd44d0338a693c0c` |
| pr-y | `plans/pr-y.yaml` | job-03dd4e6fb3fe6141 | run-2b6168cfdaf10d33 | `de02cf52cf7c454232da5788f6b29dd54b71b609506a8053982bbde3b38bae7b` |
| pr-y-disable | `plans/pr-y-disable.yaml` | job-414bb31a2a707524 | run-08ec5a92bba4d68d | `6d1a3d68f617a275fd7d3df31b014921f6bd2a837377692bbdf08868a59de7fe` |

## Report redactions

The bench reports keep the probe identity redacted: `expected_serial_number`,
`found_serial_number`, `device` and `stable_device` read `<redacted>`, and probe and COM
resources end in `<probe-serial>`. In `evidence/diagnostic/`, local paths keep only their last two
components after `<host>/`, and the serial device names read `<redacted>`. The bundle contains
no local path and no e-mail address.

## How this was made

The firmware, the evaluator, the tests and this bundle were produced by AI coding agents running
in Claude Code, in the development-runner roles: issue reading, research, architecture, quality
gates, control and implementation. The roles did not all run on one model. The run's configuration put the
controller roles (issue reading, research, architecture, quality gates, control) and the
supervisor on claude-opus-5-5, the reviewer and optimizer roles on claude-opus-5-5, and the
implementation and test implementation roles on claude-haiku-5-5. The session transcripts of the
run show exactly these two models. The operator session that steered the run, and that copied
the diagnostic files after delivery, also ran Claude Code on claude-opus-5-5. A person reviews the
work before anything is published. The campaign runs on the Agentic Hardware-in-the-Loop
(Agentic HIL) bench. The bench plans are fixed and were not changed to fit the firmware.

Earlier development runs on the bench found two defects: a record that followed a matched
record within one read was lost, and a stray-watchdog guard read the sticky `REASON` and idled
the device. Both are fixed in the firmware. One development dry run of the main variant with
the authoring image ran on the bench after the last firmware change. It is diagnostic, not gate
evidence, and its report is not published.

Bench receipts of this stage. Six development jobs flashed the worktree ELF of each variant
without a reset (plans in `build/diagnostic/`, git-ignored). The artifact digest each receipt
reports equals the gate's `elf_sha256` for that variant; the job ids are in
`evidence/build-manifest.json`. One development job ran the full `main` campaign plan
(`job-1617acae4de5fc8f`) and ran to its end. Its report was larger than the bench bridge returns
inline, so it could not be copied here. These jobs are development diagnostics, not gate
evidence. The per-variant files in `evidence/diagnostic/` come from the gate runs instead (see
Diagnostic reports and console logs).

The readings in `evidence/gate-readings.json` were copied from the plan checks of the frozen gate
by the implementing agent, which had no shell. The table in Results was derived from them by hand
under the decode rules of `evaluate.py`; the implementing agent did not run the script. The
acceptance test runs `verify_campaign` on the readings and compares every cell of the table.
`evidence/results.json` is not part of the bundle.

## Licensing

The firmware, the evaluator, the plans, the tests, the evidence and this README are
Apache-2.0, following the convention of `validation/hq-726` and `validation/hq-740`.
Zephyr is Apache-2.0 as well
([LICENSE at the pinned commit](https://github.com/zephyrproject-rtos/zephyr/blob/5f4d3f634aaa90ad54f2f53be2f8789acfed3b00/LICENSE)).
The changes of PR #128135 are Zephyr code under that license. The bundle contains no copy of
Zephyr's files; it refers to them by commit link.
