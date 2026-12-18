# Measured upstream changes

These are changes to open-source firmware projects that were measured on a
real board with Agentic Hardware-in-the-Loop (Agentic HIL) and then reviewed
and merged by the project's maintainers. Each entry links the merged pull
request and the report with the firmware, the test plans and the run logs, so
you can check every result and repeat the runs on your own board.

In each case, coding agents wrote the patch, the test firmware and the
analysis, and Agentic HIL flashed the board, reset it and recorded its serial
output. The pull request text says so and links the report or carries the
test plan and the run logs itself.

## Zephyr: the STM32 SPI driver releases the power lock after an asynchronous transfer

- Merged: [zephyrproject-rtos/zephyr#129327](https://github.com/zephyrproject-rtos/zephyr/pull/129327)
  on 2026-12-16, closing
  [zephyrproject-rtos/zephyr#129226](https://github.com/zephyrproject-rtos/zephyr/issues/129226).
- Change: the STM32 SPI driver releases the power management policy lock when
  an asynchronous transfer ends. Before, the lock stayed held and kept the
  chip out of STOP mode until a later synchronous transfer on the same bus.
- Board: NUCLEO-F446RE, SPI1 as an interrupt-driven controller, no added
  wiring.
- Measured: eight asynchronous transfers per run, three runs per image. On
  `main` the lock was still held after all eight and the chip did not enter
  STOP in the following 250 ms sleep. With the change the lock was free after
  each transfer and the chip entered STOP. The same runs were repeated with
  device runtime power management.
- Report: in the pull request text, with the firmware source, the test plans
  and the console output.

## Zephyr: NUCLEO-F446RE gains ADC, internal sensors, watchdog and DAC support

- Merged: [zephyrproject-rtos/zephyr#129328](https://github.com/zephyrproject-rtos/zephyr/pull/129328)
  on 2026-12-18.
- Change: the `nucleo_f446re` board enables ADC1, the die-temperature, VREF
  and VBAT sensors and the independent watchdog, and adds the aliases that
  Zephyr's tests look up. DAC1 stays disabled by default because its pin PA4
  is shared with SPI1; a test overlay enables it.
- Board: NUCLEO-F446RE, flashed and read through the on-board ST-LINK, no
  added wiring.
- Measured: six tests before and after the change. On `main` four of them
  did not build and two built with the peripheral disabled. With the change
  the ADC, DAC and RTC API tests passed, the three internal sensors returned
  readings, and the watchdog was fed 30 times over three seconds and then
  reset the chip with the watchdog reset cause set. ADC accuracy and DAC
  output voltage were not measured.
- Report: in the pull request text, with the test plans, the console output
  and the source of the two test applications.

## Embassy: independent main and complementary PWM outputs

- Merged: [embassy-rs/embassy#7239](https://github.com/embassy-rs/embassy/pull/7239)
  on 2026-10-12, closing
  [embassy-rs/embassy#3710](https://github.com/embassy-rs/embassy/issues/3710).
- Change: `embassy-stm32` `ComplementaryPwm` gains methods that switch a
  channel's main output (`CCxE`) and complementary output (`CCxNE`) on their
  own and read them back.
- Board: NUCLEO-F446RE, TIM1 CH1 on PA8 and CH1N on PA7, no added wiring.
- Measured: every switching step 100 times under pull-down and pull-up, with
  the pins sampled inside the chip and `CCER` and `BDTR` read back after each
  call, against the unmodified crate as the control.
- Report: [examples/nucleo-f446re_demo/embassy-3710](https://github.com/agentic-hil/agentic-hil/blob/8b0686d667e1a9dd57fc070c8615140be98fe1bc/examples/nucleo-f446re_demo/embassy-3710/README.md)

## Embassy: the SPI clock never exceeds the requested frequency

- Merged: [embassy-rs/embassy#7384](https://github.com/embassy-rs/embassy/pull/7384)
  on 2026-11-02.
- Change: `embassy-stm32` picks the SPI clock divider so that SCK stays at or
  below `spi::Config::frequency` and returns `FrequencyTooLow` instead of
  running faster than requested.
- Board: NUCLEO-F446RE, SPI2 with a 4 MHz kernel clock, SCK on PB10 wired to
  the timer capture input PC7.
- Measured: 121 request and configuration rows before and after the patch,
  each from 20 frames sent through the driver's own `blocking_write`.
- Report: [examples/nucleo-f446re_demo/embassy-spi-clock](https://github.com/agentic-hil/agentic-hil/blob/6ec21977651a21507e01df3e0736707f5a264f80/examples/nucleo-f446re_demo/embassy-spi-clock/README.md)

## Start with your own firmware

The same loop works on your project: one test question, the board you already
have and its serial console. See
[Begin in your existing firmware project](develop-on-your-board.md#begin-in-your-existing-firmware-project).
