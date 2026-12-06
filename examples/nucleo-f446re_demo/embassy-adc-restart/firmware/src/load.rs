//! The defined task load L1: the TIM2 update interrupt at 20 kHz with a fixed body of 2000 core
//! cycles, at Priority::P1 (above the ADC DMA interrupt). TIM2 drives no pin. L0 is no load.
//! TIM2 is set up with plain register writes (RM0390 memory map: RCC 0x4002_3800, TIM2
//! 0x4000_0000), so this file depends on no driver API that differs between the pinned revisions.

use core::ptr::{read_volatile, write_volatile};
use core::sync::atomic::{AtomicBool, AtomicU32, Ordering};

use embassy_stm32::interrupt::{InterruptExt, Priority};
use embassy_stm32::pac;

pub const L1_IRQ_HZ: u32 = 20_000;
pub const L1_BODY_CYCLES: u32 = 2_000;
/// TIM2 runs from APB1 x 2 = 84 MHz (APB1 = 168 MHz / 4).
const TIM2_CLOCK_HZ: u32 = 84_000_000;

const RCC_APB1ENR: *mut u32 = 0x4002_3840 as *mut u32;
const TIM2_CR1: *mut u32 = 0x4000_0000 as *mut u32;
const TIM2_DIER: *mut u32 = 0x4000_000C as *mut u32;
const TIM2_SR: *mut u32 = 0x4000_0010 as *mut u32;
const TIM2_EGR: *mut u32 = 0x4000_0014 as *mut u32;
const TIM2_CNT: *mut u32 = 0x4000_0024 as *mut u32;
const TIM2_PSC: *mut u32 = 0x4000_0028 as *mut u32;
const TIM2_ARR: *mut u32 = 0x4000_002C as *mut u32;

static IRQS: AtomicU32 = AtomicU32::new(0);
static RUNNING: AtomicBool = AtomicBool::new(false);

fn cyccnt() -> u32 {
    unsafe { read_volatile(0xE000_1004 as *const u32) }
}

/// Start the load for `on` (L1); with L0 only the counter is reset.
pub fn start(on: bool) {
    IRQS.store(0, Ordering::SeqCst);
    if !on {
        return;
    }
    unsafe {
        write_volatile(RCC_APB1ENR, read_volatile(RCC_APB1ENR) | 1);
        let _ = read_volatile(RCC_APB1ENR);
        write_volatile(TIM2_CR1, 0);
        write_volatile(TIM2_PSC, 0);
        write_volatile(TIM2_ARR, TIM2_CLOCK_HZ / L1_IRQ_HZ - 1);
        write_volatile(TIM2_CNT, 0);
        write_volatile(TIM2_EGR, 1);
        write_volatile(TIM2_SR, 0);
        write_volatile(TIM2_DIER, 1);
    }
    let irq = pac::Interrupt::TIM2;
    irq.set_priority(Priority::P1);
    RUNNING.store(true, Ordering::SeqCst);
    unsafe {
        irq.enable();
        write_volatile(TIM2_CR1, 1);
    }
}

/// Stop the load and return the number of interrupts it ran.
pub fn stop() -> u32 {
    if RUNNING.swap(false, Ordering::SeqCst) {
        unsafe {
            write_volatile(TIM2_CR1, 0);
            write_volatile(TIM2_DIER, 0);
            write_volatile(TIM2_SR, 0);
        }
        pac::Interrupt::TIM2.disable();
    }
    IRQS.load(Ordering::SeqCst)
}

#[no_mangle]
pub extern "C" fn TIM2() {
    unsafe { write_volatile(TIM2_SR, 0) };
    let start = cyccnt();
    while cyccnt().wrapping_sub(start) < L1_BODY_CYCLES {}
    IRQS.fetch_add(1, Ordering::Relaxed);
}
