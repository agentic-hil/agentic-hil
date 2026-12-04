# STM32Examples capture sketches on the NUCLEO-F446RE

Both sketches from [stm32examples.patch](../../stm32examples.patch) ran on the
shared Agentic HIL bench on 2026-12-04 (debugger `f446re`, UART `f446re_vcp`,
ST-LINK VCP = USART2, 115200 baud). Each was built with the submitted core
patch (SHA-256 `2f85970f…`) and with the unmodified core `3ceb5e2`.

## Test adaptation

The examples measure an external signal on `D2` (PA10) and generate none.
The board has one jumper, CN10-25 (PB10) to CN10-19 (PC7). The test copies
in [sketches/](sketches/) differ from the patched examples only as shown in
[test-harness.diff](test-harness.diff):

- `#define pin D2` became `#define pin PB10`. The sketch looks up the timer
  from the pin, so it captures on TIM2_CH3 (TIM2 is 32-bit). The duty-cycle
  sketch pairs it with CH4 as usual.
- At the end of `setup()` a second `HardwareTimer` on TIM3 drives PWM1 on
  PC7 (TIM3_CH2) with fixed tick values, so the expected values do not
  depend on the core's hertz conversion. TIM2 and TIM3 share the APB1 timer
  clock (90 MHz).

The measurement code, wrap arithmetic and output format are unchanged.

| Source | TIM3 prescale × period | High time | Expected |
|---|---|---|---|
| 2 kHz | 1 × 45000 ticks | 1 × 11250 ticks | 2000 Hz, 25 % |
| 1 Hz | 1500 × 60000 ticks | 1500 × 15000 ticks | 1 Hz, 25 % |

2 kHz (45000 ticks) fits the old 16-bit period. 1 Hz (90 000 000 ticks)
needs the 32-bit period: with 0x10000 the examples' documented lower limit
is 90 MHz / 65536 ≈ 1373 Hz.

## Plans and jobs

Each plan flashes the four images in turn (`reset_after_flash`), opens the
UART with a cleared buffer, resets the board and reads the console. The
2 kHz images and the pristine 1 Hz image are read for 13 s each. The
patched 1 Hz image is read for 113 s, past both TIM2 wraps at
2³² / 90 MHz ≈ 47.7 s and 95.4 s after start. The last read of each image
has a comparator for the expected line. The `image_path` values are
relative to the directory the plan was submitted from (`out/` held the
build output).

| Plan | Job | Result |
|---|---|---|
| [inputcapture.yaml](plans/inputcapture.yaml) | `job-486ca2795e0168e0` | ok, cleanup ok ([report](inputcapture-job-486ca2795e0168e0.report.json)) |
| [frequency-dutycycle.yaml](plans/frequency-dutycycle.yaml) | `job-89174b70ba197bf1` | ok, cleanup ok ([report](frequency-dutycycle-job-89174b70ba197bf1.report.json)) |

ELF SHA-256 values are in [build-manifest.json](build-manifest.json) and
match the `flash` steps in the reports. Each flash verified.

## Results

The first one to three lines after boot print 0 until two edges have been
captured; the counts below exclude them (none for the unmodified 1 Hz runs,
where every line is counted).

| Image | Expected | Printed (steady lines) | UART |
|---|---|---|---|
| InputCapture 2 kHz, unmodified core | 2000 | `Frequency = 2000` (10/10) | [txt](uart/ic-2khz-pristine.uart.txt) |
| InputCapture 2 kHz, patched core | 2000 | `Frequency = 2000` (10/10) | [txt](uart/ic-2khz-patched.uart.txt) |
| InputCapture 1 Hz, unmodified core | 0 (below limit) | `Frequency = 0` (11/11) | [txt](uart/ic-1hz-pristine.uart.txt) |
| InputCapture 1 Hz, patched core | 1 | `Frequency = 1` (110/110) | [txt](uart/ic-1hz-patched.uart.txt) |
| Frequency_Dutycycle 2 kHz, unmodified core | 2000, 25 | `Frequency = 2000    Dutycycle = 25` (10/10) | [txt](uart/fd-2khz-pristine.uart.txt) |
| Frequency_Dutycycle 2 kHz, patched core | 2000, 25 | `Frequency = 2000    Dutycycle = 25` (10/10) | [txt](uart/fd-2khz-patched.uart.txt) |
| Frequency_Dutycycle 1 Hz, unmodified core | 0, 0 (below limit) | `Frequency = 0    Dutycycle = 0` (11/11) | [txt](uart/fd-1hz-pristine.uart.txt) |
| Frequency_Dutycycle 1 Hz, patched core | 1, 25 | `Frequency = 1    Dutycycle = 25` (110/110) | [txt](uart/fd-1hz-patched.uart.txt) |

Every steady line matches the expected value exactly; the sketches print
integers, so the tolerance is the integer rounding of
`timer clock / ticks`. The patched 1 Hz runs crossed two TIM2 wraps without
a deviating line. At 1 Hz each wrap-spanning capture stays in effect for
about one print interval, so a wrong wrap term (for example 0x10000
instead of 2³²) would have printed 0 or a large value. With the unmodified
core the sketches keep the 0x10000 period and behave as before: correct at
2 kHz, 0 below their documented lower limit.

The integer output cannot show an error of a few ticks at 1 Hz. The core's
tick-exact wrap behaviour is measured separately in the diagnostic
([README](../../README.md#example-sketches-on-the-board)).

## Reproduce

Put `build.json`, `sketches/` and `core/stm32duino.patch` under
`<root>/hq-727/firmware/`, run the run's offline build script
(`build-firmware.py`) from `<root>`, copy `hq-727/firmware/out/` next to the
plans as `out/`, and submit each plan with its four ELFs as multipart parts
named by their `image_path` (`POST /v1/jobs`).
