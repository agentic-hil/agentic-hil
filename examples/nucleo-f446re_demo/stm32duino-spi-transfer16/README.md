# STM32duino SPI.transfer16() on NUCLEO-F446RE

The [patch](firmware/core/stm32duino.patch) targets STM32duino
`3ceb5e212ca8048055f5cb9d09cef19c0633184b`. The unmodified implementation
produced 16 clocks with the frame-width bit set for 8-bit frames. The byte
boundary had the same observed clock period as the rest of each transfer.
The patched image used 16-bit framing in both bit orders and preserved the
observed byte controls.

## Setup

[Agentic Hardware-in-the-Loop (Agentic HIL)](https://github.com/agentic-hil/agentic-hil)
flashed the board through ST-LINK/OpenOCD, read UART through the onboard
USART2 virtual COM port at 115200 baud, and recorded register samples at
breakpoints. SPI2 exercises the shared transfer implementation on the
available SCK wiring. PB10 (SPI2 SCK, CN10-25) connects to PC7 (TIM8_CH2,
CN10-19). PB15 supplies MOSI pad samples and PB14 (MISO) is unconnected.
The sketch verifies the jumper electrically before capturing.

One pass records both SCK polarities with timer/DMA and samples MOSI on
rising edges. Separate transfers record `CR1.DFF` while SPI2 is busy.
For receive measurements, the sketch verifies the PB14 pad level with
each internal pull and reads the actual `transfer16()` return value.
This tests uniform-word reception. The asymmetric words on MOSI check
transmit bit order separately.

## Build and reproduce

- [Build matrix](firmware/build.json) and [build receipt](evidence/build-manifest.json)
  identify the pristine and patched F446 images and patched H533RE compile
  smoke test. The toolchain is Arduino CLI 1.6.0 with the STM32duino 3.1.0
  Boards Manager toolchain. The build receipt records the core revision,
  patch SHA-256 and ELF SHA-256 values.
- [Baseline plan](plans/spi-baseline.yaml) records the acquisition without
  requiring 16-bit framing. [Candidate plan](plans/spi-candidate.yaml)
  requires both 16-bit framing samples, both MOSI checks, the byte controls,
  all four receive values and safe cleanup.
- [Passing gate readings](evidence/passing-gate.json) record the six successful
  checks, both F446 bench results and cleanup, and the patched H533RE build.
  The archive contains the full [baseline UART](evidence/pristine-f446.uart.txt)
  and a [candidate UART excerpt](evidence/candidate-gate.partial.uart.txt).
  The retained candidate output omits UART steps 5, 7 and 9.
- The [complete patched diagnostic UART](evidence/candidate-diagnostic.uart.txt)
  comes from a separate execution. The [pristine gap-proof readings](evidence/pristine-gap.json)
  came from the candidate-named pristine image and stopped at the expected
  DFF mismatch.

Recompute the timing summaries and transmitted words from the two
complete UART captures:

```console
python3 analyze.py evidence/pristine-f446.uart.txt evidence/candidate-diagnostic.uart.txt
```

## Results

The [passing gate](evidence/passing-gate.json) observed active DFF=0 on the
pristine F446 and DFF=1 in both bit orders on the patched F446. Both patched
wire checks and the four 8-bit controls passed. Both bit-order settings
returned `0xFFFF` with the pull-up and `0x0000` with the pull-down.
Both plans released their debugger and UART leases.

The table combines timing from the complete baseline and patched
diagnostic UART captures with the gate's DFF readings. The capture timer
ran at 45 MHz. Both word transfers had 32 captured transitions on each
image. The rising intervals were all 256 ticks, about 5.69 µs. The retained
patched LSB-first gate capture also measures 256 ticks at the boundary.

| Image | Transfer | MOSI | Bit 8–9 (ticks) | Active DFF |
|---|---|---|---:|---:|
| Pristine | MSB-first | `0xA639` | 256 | 0 |
| Pristine | LSB-first | `0xC653` | 256 | — |
| Patched | MSB-first | `0xA639` | 256 | 1 |
| Patched | LSB-first | `0xC653` | 256 | 1 |

The four 8-bit controls produced 16 transitions each, with matching
MOSI bytes `96`, `69`, `D2` and `2D` in the complete UART captures.

## Licensing

The sketches, plans, analyze.py and the result files are Apache-2.0, like
agentic-hil/agentic-hil. The patch changes STM32duino files that are offered
under GPL-2.0 or LGPL-2.1, and it is offered under the same terms. Building the
images pulls in the STM32duino core and its tools, each under its own terms;
none of them is included here.
