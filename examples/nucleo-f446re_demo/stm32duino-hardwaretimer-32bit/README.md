# STM32duino HardwareTimer: 32-bit wrap on a NUCLEO-F446RE

A hardware report on [stm32duino/Arduino_Core_STM32#2071](https://github.com/stm32duino/Arduino_Core_STM32/issues/2071),
"HardwareTimer: support 32 bit timers". TIM2 and TIM5 of the STM32F446RE
have 32-bit counters, but the HardwareTimer API cannot set the full period of
2³² ticks (ARR = `0xFFFFFFFF`): `setOverflow()` takes a `uint32_t` and writes
ARR = value − 1. This report measures captures on both sides of the counter
wrap with the unmodified core and with a proposed change, applied as a patch
to the same pinned revision.

The runs are driven by [Agentic Hardware-in-the-Loop (Agentic HIL)](https://github.com/agentic-hil/agentic-hil):
it flashed each image, ran the plan in [plans/](plans/), stopped the board at
a breakpoint, read the verdict symbols and carried every byte from the
board's serial port into the records in [evidence/](evidence/). Apart from
one jumper wire fitted by hand before the runs, nothing reached the board any
other way.

## Results

| Image | Case | Capture timer ARR | Pairs (2 boots) | Expected ticks | Delta mod ARR + 1 | Delta mod counter width |
|---|---|---|---|---|---|---|
| pristine | `limit` (largest request the API accepts) | `0xfffffffe` | 40 | 20000 | 20000 | 20001 (all 40) |
| pristine | `ref` (ARR written directly, reference) | `0xffffffff` | 40 | 20000 | 20000 | 20000 |
| pristine | `tim3` (16-bit control) | `0xffff` | 40 | 20000 | 20000 | 20000 |
| candidate | `full` (2³² ticks through the public API) | `0xffffffff` | 40 | 20000 | 20000 | 20000 |
| candidate | `limit` | `0xfffffffe` | 40 | 20000 | 20000 | 20001 (all 40) |
| candidate | `ref` | `0xffffffff` | 40 | 20000 | 20000 | 20000 |
| candidate | `tim3` | `0xffff` | 40 | 20000 | 20000 | 20000 |

Timer clock 90 MHz for source and capture, PSC = 0 throughout. With the
unmodified core the public API can reach ARR = `0xfffffffe` at most, so a
free-running 32-bit capture differs from the modulo-2³² arithmetic by one
tick per wrap. With the patch, `setOverflow(0x100000000)` sets ARR =
`0xffffffff`, `getOverflow()` returns `0x100000000`, and every `full` pair
matches the register-level reference. The 16-bit TIM3 control is unchanged.
All 280 pairs are in [evidence/diagnostic-measurements.csv](evidence/diagnostic-measurements.csv).

## Pins

| What | Value |
|---|---|
| Board, chip | NUCLEO-F446RE, STM32F446RET6 |
| Backend | Agentic HIL 0.29.0, OpenOCD 0.12.0 over the on-board ST-LINK/V2-1 (SWD) |
| STM32duino core | [`3ceb5e212ca8048055f5cb9d09cef19c0633184b`](https://github.com/stm32duino/Arduino_Core_STM32/commit/3ceb5e212ca8048055f5cb9d09cef19c0633184b) |
| STM32Examples | [`a64fb0e234ff4f7184eeb0d85e5d0ae53b0f72b0`](https://github.com/stm32duino/STM32Examples/tree/a64fb0e234ff4f7184eeb0d85e5d0ae53b0f72b0) |
| Toolchain | Arduino CLI 1.6.0, STM32duino Boards Manager package 3.1.0 |
| Core patch | [firmware/core/stm32duino.patch](firmware/core/stm32duino.patch), SHA-256 `ab466b6730ef41f04ccbe775a748095302892088d4bcda333cea8431c4ea3749` |
| Image `pristine-f446` | SHA-256 of the ELF `053c97f2c64be1785ba9809488c21972fa391fc036278817b1e3629904b0c8fa` |
| Image `candidate-f446` | SHA-256 of the ELF `2346632e3ead7c0ca726fa178d05180e324afc614fa54ff09ecbe6673ba43d55` |
| Image `candidate-g474` (build only, not on the bench) | SHA-256 of the ELF `98b5d4ce8d7d06f52f7be8a03b297dc08a845b72b0e6950ab465cb8ec382dbf0` |
| Wiring | one jumper CN10-25 (PB10) to CN10-19 (PC7) |
| Console | USART2 through the ST-LINK virtual COM port, 115200 baud |

## Sources

The core diff is [stm32duino.patch](firmware/core/stm32duino.patch). GitHub
reported STM32duino `refs/heads/main` at
`3ceb5e212ca8048055f5cb9d09cef19c0633184b` at 08:33:52 UTC on 2026-12-04,
matching the bound build. The source copies matched Git blob IDs `504bc350fb221ef8d962713886948078642c0761`
for the implementation and `356e5c62c90ba9696b0483d36c919f9f05fbfa88` for the
header. The build uses Arduino CLI 1.6.0 and the toolchain from STM32duino
Boards Manager package 3.1.0.
[Ref observation](evidence/upstream-main.json) · [Core revision](https://github.com/stm32duino/Arduino_Core_STM32/commit/3ceb5e212ca8048055f5cb9d09cef19c0633184b)

The two affected capture sketches live in STM32Examples.
[stm32examples.patch](stm32examples.patch) targets
`a64fb0e234ff4f7184eeb0d85e5d0ae53b0f72b0` in that repository. The other four
HardwareTimer examples use representable period values or do not compute
capture deltas. The companion diff applies independently of the core diff.
[Pinned examples](https://github.com/stm32duino/STM32Examples/tree/a64fb0e234ff4f7184eeb0d85e5d0ae53b0f72b0/examples/Peripherals/HardwareTimer)

## Assumptions in the pinned core

The implementation moved to `cores/arduino/stm32/HardwareTimer.cpp`. Line
numbers below refer to the unmodified pins.

| Location | Assumption |
|---|---|
| `cores/arduino/stm32/HardwareTimer.cpp:34,138,173` | One 16-bit reload constant sets the initial period in both HAL paths and also serves as a hardware-width limit in compare setup. |
| `cores/arduino/stm32/HardwareTimer.cpp:597–608` | PSC stores factor minus one. Its 16-bit width limits the factor to 65536 independently of counter width. The setter writes caller input without enforcing that limit. |
| `cores/arduino/stm32/HardwareTimer.cpp:611–628` | Tick readback adds one to ARR in 32 bits. Microsecond and hertz readback also multiply period and prescale factor in 32 bits, before any conversion to floating point. |
| `cores/arduino/stm32/HardwareTimer.cpp:632–667` | The argument and intermediate period are 32-bit. Microsecond conversion truncates the timer clock to whole MHz before multiplying. The time and hertz formats choose a prescaler against a fixed 16-bit period and hertz divides by the caller's value. |
| `cores/arduino/stm32/HardwareTimer.cpp:670–709` | CNT tick values already fit in 32 bits. The time and hertz conversions can overflow before division or narrow before the register write. |
| `cores/arduino/stm32/HardwareTimer.cpp:984–1042,1051–1118` | Raw CCR values already fit in 32 bits. Time, hertz and duty conversions use narrow products. Percent and resolution scaling use `ARR + 1` in 32 bits, with a special case tied to the 16-bit limit. |
| `libraries/SrcWrapper/inc/HardwareTimer.h:242–263` | The public API cannot accept or return a period of 2³² ticks. |
| `docs/HardwareTimer-library.md:20–22,36–37,177,186,202,394–396` | The width description, API listing, period recommendation, compare range and PWM restriction assume a uniform 16-bit policy. |
| STM32Examples `InputCapture.ino:30–36,69–77` and `Frequency_Dutycycle_measurement.ino:36–45,74–81,118–126` | Both configure a fixed 65536-tick period and assume it in their wrap arithmetic. |

## Reproduce the measurement

The board uses its ST-LINK through OpenOCD and the USART2 virtual COM port
at 115200 baud. Jumper CN10-25 (PB10) to CN10-19 (PC7). The fixture tests
the jumper electrically before capturing and releases each driver before
reversing direction. TIM3_CH2 drives PC7 for TIM2_CH3 capture on PB10. The
TIM3 control drives PB10 from TIM2_CH3 and captures on PC7. SWD and USART2
pins are separate from the jumper.

[build.json](firmware/build.json) builds the pristine and candidate F446
images from one sketch. The candidate G474RE build compiles a portable sketch
and stays off the bench. [timer-wrap.yaml](plans/timer-wrap.yaml) records
two boots per F446 image, with 20 crossing pairs per case per boot. For each
pair the hardware latches CCR before and after the wrap. ARR, PSC and the
shared clock derive the expected interval. The results describe elapsed
timer ticks relative to that clock.

The `limit` case uses the largest request the pristine API accepts.
`ref` writes ARR directly to qualify the hardware. `full` uses the public
API to request 2³² ticks, and `tim3` is the 16-bit control. The plan reads
the live API result at steps 8 and 16 and the full candidate verdict at
steps 9 and 17.

## 16-bit compatibility

The 16-bit microsecond conversion and prescale bands follow the pinned
implementation for representable requests. At 90 MHz, the source
calculation for 32768 µs and 100% PWM yields PSC = 45, ARR = 64110 and
CCR = 64111, as on the pinned core. CCR stays above ARR, so PWM mode 1
remains active for the whole period.

## Measurement evidence

The revised patch's F446 diagnostic completed with confirmed cleanup and
all four UART captures. At the reported 90 MHz timer clock, each pristine `limit` run
produced a native-width delta of 20001 ticks versus the expected 20000.
The direct-register reference and TIM3 control each produced 20000. The
candidate read ARR as `0xffffffff` and its getter returned `0x100000000`
on both boots. All 20 `full` pairs per boot had a delta of 20000 ticks.
The [before/after CSV](evidence/diagnostic-measurements.csv) contains all
280 pairs. The [build manifest](evidence/build-manifest.json) records the
revised patch and both target builds.

The [bench receipt](evidence/diagnostic-report.json) retains the diagnostic
plan steps, comparator readings and UART data. The four original console
captures are [pristine boot 1](evidence/pristine-1.uart.txt),
[pristine boot 2](evidence/pristine-2.uart.txt),
[candidate boot 1](evidence/candidate-1.uart.txt), and
[candidate boot 2](evidence/candidate-2.uart.txt).
The two boots of each image printed identical consoles.
To reproduce the diagnostic table from this directory, run

```sh
python3 analyze.py evidence/diagnostic-report.json
```

The analyzer checks the comparators and cleanup, validates the four UART
captures and reconstructs both raw timestamps. It reports the expected
interval and both measured deltas, modulo ARR + 1 and modulo counter width.

### Example sketches on the board

Both capture sketches from [stm32examples.patch](stm32examples.patch) also ran on this F446 (jobs `job-486ca2795e0168e0` and `job-89174b70ba197bf1`, both `ok`). A TIM3_CH2 source on PC7 drove the PB10 capture input at 2 kHz and at 1 Hz, both with 25 % duty. With the unmodified core the sketches print 2000 Hz / 25 % at 2 kHz and 0 at 1 Hz. With the patched core they print 1 Hz / 25 % in 110 of 110 lines across two TIM2 wraps. For the test, only the input pin (D2 to PB10) and the signal source were changed; [test-harness.diff](evidence/examples-bench/test-harness.diff) shows the difference to the submitted examples. Details: [evidence/examples-bench/results.md](evidence/examples-bench/results.md).

## The product-gate run

After the diagnostic run (job `job-82c3a6629987f573`, run
`run-96031376ae365b47`, 2026-12-04 08:35 UTC) the same plan ran once more as
the frozen product gate: job `job-0a882127aabd77d7`, run
`run-a2ad61af922a5003`, 2026-12-04 08:39 UTC, kept in
[evidence/gate-job-0a882127aabd77d7/](evidence/gate-job-0a882127aabd77d7/).
Both runs used the plan as instantiated with SHA-256
`b91ae90479d41611d17b250cdfd8a48c95b514f20931c52295ded18702570dca` and
flashed the two F446 images whose hashes are listed above and in the
[build manifest](evidence/build-manifest.json). The gate report says
`ok`, `cleanup_ok` and `audit_ok`, and every comparator held. The analyzer
gives the published CSV byte for byte from either report:

```sh
python3 analyze.py evidence/gate-job-0a882127aabd77d7/report.json | cmp - evidence/diagnostic-measurements.csv
```

`report.json` holds the readings and the full step report,
`bench-log.json` the request and response that fetched it from the bench, and
`evidence.zip` the job summary, the run summary and the raw OpenOCD, GDB and
COM port logs.

The plan's `image_path` entries (`validation/hq-727/firmware/out/...`) name
the images in the layout of the private record they were built in; the plan
is kept byte for byte (SHA-256
`2b1dcb1a78daf325189922e4e2aaaf2321ae20530ffabfb039c61048dab53d60`).

## Redactions

The two job reports in `evidence/examples-bench/` are redacted the same way (local paths and the probe serial).

The three files in `evidence/gate-job-0a882127aabd77d7/` are redacted copies.
Local paths of the bench host were replaced by `<runner-state>`,
`<config-dir>`, `<bench-host>` and `<home>`, and the serial number of the
ST-LINK by `<probe-serial>`; nothing else changed, and `evidence.zip` was
repacked with the same entry names and timestamps. Measurement data,
timestamps, image hashes and digests are unchanged. The originals are in the
private record:

| File | SHA-256 of the original |
|---|---|
| `report.json` | `9d5cbe8f53d9d78eaf3478c61f855297ed2446509252929266d6e6ae8719085b` |
| `bench-log.json` | `2cacb450842ebe81b99808e479612ad3432457cf9d7304cc48a8bb18d8bef147` |
| `evidence.zip` | `1e5873ab626d864a42de24762c7372ca0fa5307ed3fefd118a1e2df1e97a52c1` |

All other files are byte-identical to the private record.

## Where things are

| Path | What it is |
|---|---|
| [firmware/core/stm32duino.patch](firmware/core/stm32duino.patch) | the core patch, as the candidate images were built with it |
| [stm32examples.patch](stm32examples.patch) | the companion change to the two affected STM32Examples sketches |
| [firmware/build.json](firmware/build.json) | the three builds: sketch, core variant, FQBN |
| [firmware/sketches/](firmware/sketches/) | `timer_wrap` (the bench firmware) and `compile_smoke` (G474RE build check) |
| [plans/timer-wrap.yaml](plans/timer-wrap.yaml) | the Agentic HIL plan |
| [analyze.py](analyze.py) | the analyzer |
| [evidence/diagnostic-measurements.csv](evidence/diagnostic-measurements.csv) | the before/after table, 280 pairs |
| [evidence/diagnostic-report.json](evidence/diagnostic-report.json) | the diagnostic run's report |
| [evidence/gate-job-0a882127aabd77d7/](evidence/gate-job-0a882127aabd77d7/) | the product-gate run (redacted, see above) |
| [evidence/examples-bench/](evidence/examples-bench/) | the STM32Examples sketches on the board (reports redacted) |
| `evidence/*.uart.txt` | the four console captures |
| [evidence/build-manifest.json](evidence/build-manifest.json) | upstream pin, Arduino CLI, patch and image hashes |
| [evidence/upstream-main.json](evidence/upstream-main.json) | the observation of upstream `main` and the verified file blobs |

## How this was made

This report is part of the Agentic HIL project's upstream work, and we
maintain Agentic HIL. AI coding agents in our development pipeline wrote the
patch, the firmware, the analyzer, the plan and this text, and the pipeline
built the images. Agentic HIL carried out every step on the board; the one
jumper wire was fitted by hand. At the time of this commit no person has
reviewed the patch, the firmware, the analyzer or the analysis.

## Licensing

The firmware, the plan, analyze.py and the result files are Apache-2.0, like
this repository. The two patches are changes to STM32duino projects and are
offered under the terms of the files they change. Building the images pulls
in the STM32duino core and its toolchain, each under its own terms; none of
them is included here.
