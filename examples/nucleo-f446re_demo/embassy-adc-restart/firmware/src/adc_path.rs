//! The only file of this firmware that may touch the Embassy ADC API (`embassy_stm32::adc::`).
//! Every other file reaches the converter only through the interface below, so the code under
//! test is exactly what this file calls, at the Embassy revision of the image.
//!
//! Sequence: SEQ_CHANNELS in this order, ADC1 only. IN17 is VREFINT (class H), IN18 the temperature
//! sensor (class L); both are enabled by ADC_CCR.TSVREFE alone. Sample time 480 cycles. The DMA
//! stream is DMA2 stream 0 (ADC1); its interrupt runs at Priority::P2, below the TIM2 load
//! interrupt (load.rs, Priority::P1).
//!
//! Mapping: `Adc::new_blocking`, `enable_vrefint`, `enable_temperature`, `blocking_read` for the V
//! block; `Adc::into_ring_buffered` once, `RingBufferedAdc::start`, `clear`, `read` and `stop` for
//! the group cells.
//!
//! Observation only: after each start this file reads CR2.ADON and counts the starts after which
//! it was clear (`adon_off`). A read that completes with SR.STRT clear is counted as stale and
//! reported as Fault::Stale, never as a measurement.

use core::future::Future;
use core::pin::pin;
use core::task::{Context, Poll, Waker};

use embassy_stm32::adc::{Adc, AdcChannel, BasicInstance, RingBufferedAdc, SampleTime, Temperature, VrefInt};
use embassy_stm32::interrupt::{InterruptExt, Priority};
use embassy_stm32::mode::Blocking;
use embassy_stm32::{bind_interrupts, dma, pac, peripherals, Peri};

pub const SEQ_CHANNELS: [u8; 2] = [17, 18];
pub const SAMPLE_CYCLES: u32 = 480;
/// True once the operations below call the mapped Embassy driver.
pub const MAPPED: bool = true;
/// The largest read length the cells use (R = 64); the DMA ring holds two reads.
pub const LEN_MAX: usize = 64;
/// 20 ms at 168 MHz. One read of 64 samples takes about 1.5 ms (492 ADC cycles at 21 MHz each).
const READ_TIMEOUT_CYCLES: u32 = 3_360_000;

bind_interrupts!(struct Irqs {
    DMA2_STREAM0 => dma::InterruptHandler<peripherals::DMA2_CH0>;
});

type Regs = <peripherals::ADC1 as BasicInstance>::Regs;

static mut DMA_BUF: [u16; 2 * LEN_MAX] = [0; 2 * LEN_MAX];

#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Fault {
    /// The driver call is not written yet. Kept for the unmapped probe images.
    Unmapped,
    /// The ring buffer reported an overrun.
    Overrun,
    /// The read did not complete within READ_TIMEOUT_CYCLES.
    Timeout,
    /// The read completed, but no regular conversion started since the last start.
    Stale,
    /// Any other failure (a start without a measurement to start).
    Error,
}

/// What this file observed, counted since the last `take_diag`.
#[derive(Clone, Copy, Default)]
pub struct Diag {
    /// Starts after which CR2.ADON read 0 (the converter was off).
    pub adon_off: u32,
    /// Reads that completed with SR.STRT = 0.
    pub stale: u32,
    pub timeouts: u32,
    pub overruns: u32,
}

pub struct AdcPath {
    adc: Option<Adc<'static, peripherals::ADC1, Blocking>>,
    dma: Option<Peri<'static, peripherals::DMA2_CH0>>,
    ring: Option<RingBufferedAdc<'static, Regs>>,
    vrefint: VrefInt,
    temperature: Temperature,
    len: usize,
    diag: Diag,
}

fn cyccnt() -> u32 {
    unsafe { core::ptr::read_volatile(0xE000_1004 as *const u32) }
}

/// Poll a future with a no-op waker until it completes or `cycles` pass.
fn poll_until<F: Future>(future: F, cycles: u32) -> Option<F::Output> {
    let mut future = pin!(future);
    let mut cx = Context::from_waker(Waker::noop());
    let start = cyccnt();
    loop {
        if let Poll::Ready(value) = future.as_mut().poll(&mut cx) {
            return Some(value);
        }
        if cyccnt().wrapping_sub(start) > cycles {
            return None;
        }
    }
}

impl AdcPath {
    /// Takes ADC1 and its DMA stream (DMA2 stream 0) and switches on VREFINT and the temperature
    /// sensor (TSVREFE).
    pub fn new(adc: Peri<'static, peripherals::ADC1>, dma: Peri<'static, peripherals::DMA2_CH0>) -> AdcPath {
        let mut adc = Adc::new_blocking(adc, Default::default());
        let vrefint = adc.enable_vrefint();
        let temperature = adc.enable_temperature();
        AdcPath {
            adc: Some(adc),
            dma: Some(dma),
            ring: None,
            vrefint,
            temperature,
            len: 0,
            diag: Diag::default(),
        }
    }

    /// One blocking single-channel conversion of channel 17 or 18 (the V block).
    pub fn single(&mut self, channel: u8) -> Result<u16, Fault> {
        let Some(adc) = self.adc.as_mut() else { return Err(Fault::Error) };
        Ok(match channel {
            17 => adc.blocking_read(&mut self.vrefint, SampleTime::Cycles480),
            18 => adc.blocking_read(&mut self.temperature, SampleTime::Cycles480),
            _ => return Err(Fault::Error),
        })
    }

    /// Start a DMA measurement of SEQ_CHANNELS, `len` samples per read. The ring buffer is created
    /// on the first call (one length per start of the board).
    pub fn start(&mut self, len: usize) -> Result<(), Fault> {
        if self.ring.is_none() {
            if len == 0 || len > LEN_MAX || len % 2 != 0 {
                return Err(Fault::Error);
            }
            let (Some(adc), Some(dma)) = (self.adc.take(), self.dma.take()) else { return Err(Fault::Error) };
            let all: &'static mut [u16; 2 * LEN_MAX] = unsafe { &mut *core::ptr::addr_of_mut!(DMA_BUF) };
            let buf = &mut all[..2 * len];
            let sequence = [
                (self.vrefint.reborrow_adc(), SampleTime::Cycles480),
                (self.temperature.reborrow_adc(), SampleTime::Cycles480),
            ];
            self.ring = Some(adc.into_ring_buffered(dma, buf, Irqs, sequence.into_iter(), None));
            self.len = len;
            pac::Interrupt::DMA2_STREAM0.set_priority(Priority::P2);
        }
        if len != self.len {
            return Err(Fault::Error);
        }
        let Some(ring) = self.ring.as_mut() else { return Err(Fault::Error) };
        ring.start();
        ring.clear();
        if !pac::ADC1.cr2().read().adon() {
            self.diag.adon_off += 1;
        }
        Ok(())
    }

    /// Read the next `buf.len()` samples of the running measurement, in conversion order.
    pub fn read(&mut self, buf: &mut [u16]) -> Result<(), Fault> {
        let Some(ring) = self.ring.as_mut() else { return Err(Fault::Error) };
        match poll_until(ring.read(buf), READ_TIMEOUT_CYCLES) {
            None => {
                self.diag.timeouts += 1;
                Err(Fault::Timeout)
            }
            Some(Err(_)) => {
                self.diag.overruns += 1;
                Err(Fault::Overrun)
            }
            Some(Ok(_)) => {
                if pac::ADC1.sr().read().strt() {
                    Ok(())
                } else {
                    self.diag.stale += 1;
                    Err(Fault::Stale)
                }
            }
        }
    }

    /// Stop the running measurement.
    pub fn stop(&mut self) {
        if let Some(ring) = self.ring.as_mut() {
            ring.stop();
        }
    }

    /// The observations since the last call, then zero.
    pub fn take_diag(&mut self) -> Diag {
        core::mem::take(&mut self.diag)
    }
}
