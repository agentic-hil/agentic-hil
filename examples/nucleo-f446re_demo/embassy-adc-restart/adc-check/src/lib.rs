//! Compile check of the Embassy ring-buffered ADC path on a second ADC version: adc_v3 on the
//! STM32L476RG, whose ADC differs from the STM32F446 (adc_v1). It is a library only; the
//! check is `cargo check` for thumbv7em-none-eabihf.
#![no_std]

use embassy_stm32::adc::{BasicInstance, RingBufferedAdc};
use embassy_stm32::peripherals;

pub type RingAdc1 = RingBufferedAdc<'static, <peripherals::ADC1 as BasicInstance>::Regs>;

/// The restart sequence of the measurement: start, clear, stop, start again.
pub fn restart(ring: &mut RingAdc1) {
    ring.start();
    ring.clear();
    ring.stop();
    ring.start();
}
