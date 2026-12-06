//! HQ #726 test firmware: does the channel order of an Embassy ADC DMA measurement survive a
//! stop and a restart (embassy-rs/embassy#4122)? SEQ = [IN17 VREFINT (class H), IN18 temperature
//! (class L)] on ADC1, internal channels only: no pin is wired to the converter. The console is
//! USART2 on PA2/PA3 (the ST-LINK virtual COM port, 115200 baud); no other pin is touched.
//!
//! Selector: after reset the firmware prints `HQ726 R img=<img> image=<IMAGE>` once per second for
//! up to 20 s, polling the receiver the whole time. On `RUN <cell>` LF it prints `HQ726 A cell=<cell>`
//! and measures the cell without output. Then the record part follows: the framed banner (seq=0)
//! and the cell's raw data, one framed line at a time: after each record line the firmware waits for
//! `NEXT` LF before it sends the next one. After the last record line's `NEXT` it prints the verdict
//! part and the framed `HQ726 E ... bytes=<n>` line, and idles. No command, or an unknown one, prints
//! `HQ726 X ... reason=<no_command|unknown_command>` and idles; a default cell is never run.
#![no_std]
#![no_main]
#![allow(dead_code)]

mod build_info {
    include!(concat!(env!("OUT_DIR"), "/build_info.rs"));
}
mod adc_path;
mod cells;
mod load;
mod record;
mod rev;

use embassy_stm32::pac;
use embassy_stm32::rcc::*;
use embassy_stm32::usart::{Config as UartConfig, Uart};
use embassy_stm32::Config;

use crate::adc_path::AdcPath;
use crate::record::LineBuf;

pub const SEED: u32 = 173001;
pub const CPU_HZ: u32 = 168_000_000;
const BAUD: u32 = 115_200;
/// Seconds the selector prints its ready line (once per second) and waits for `RUN <cell>`.
const COMMAND_WAIT_S: u32 = 20;
/// Seconds the record part waits for `NEXT` before the verdict part is printed.
const NEXT_WAIT_S: u32 = 120;
/// The capture budget the host holds every console to.
const BUDGET: u32 = 40_000;

#[panic_handler]
fn panic(_info: &core::panic::PanicInfo) -> ! {
    cortex_m::interrupt::disable();
    loop {
        cortex_m::asm::nop();
    }
}

fn cyccnt() -> u32 {
    unsafe { core::ptr::read_volatile(0xE000_1004 as *const u32) }
}

fn spin(cycles: u32) {
    let start = cyccnt();
    while cyccnt().wrapping_sub(start) < cycles {}
}

/// The console on USART2, driven through its registers after the blocking driver set it up.
/// Every byte sent also drains the receiver, so a command that arrives while a line is still
/// going out is not lost to an overrun. `count` is the number of bytes sent since `reset_count`.
pub struct Console {
    rx: [u8; 64],
    rx_len: usize,
    count: u32,
}

impl Console {
    fn poll_rx(&mut self) {
        let sr = pac::USART2.sr().read();
        if sr.rxne() || sr.ore() {
            let byte = pac::USART2.dr().read().dr() as u8;
            if self.rx_len < self.rx.len() {
                self.rx[self.rx_len] = byte;
                self.rx_len += 1;
            }
        }
    }

    pub fn put(&mut self, data: &[u8]) {
        for &byte in data {
            while !pac::USART2.sr().read().txe() {
                self.poll_rx();
            }
            pac::USART2.dr().write(|w| w.set_dr(byte as u16));
            self.poll_rx();
        }
        self.count = self.count.wrapping_add(data.len() as u32);
    }

    fn reset_count(&mut self) {
        self.count = 0;
    }

    /// One record line, then a wait for the host's `NEXT`: only one line is ever in flight, so
    /// the host reads each line before the next one is sent.
    pub fn send_record(&mut self, data: &[u8]) {
        self.put(data);
        wait_next(self);
    }

    /// Remove the first LF-terminated line from the receive buffer and return its bytes without
    /// CR/LF.
    fn take_line(&mut self) -> Option<([u8; 64], usize)> {
        let end = self.rx[..self.rx_len].iter().position(|&b| b == b'\n')?;
        let mut out = [0u8; 64];
        let mut n = end;
        if n > 0 && self.rx[n - 1] == b'\r' {
            n -= 1;
        }
        out[..n].copy_from_slice(&self.rx[..n]);
        self.rx.copy_within(end + 1..self.rx_len, 0);
        self.rx_len -= end + 1;
        Some((out, n))
    }

    /// Poll the receiver for up to `ms` milliseconds; returns as soon as one line is complete.
    fn wait_line(&mut self, ms: u32) -> Option<([u8; 64], usize)> {
        for _ in 0..ms {
            let start = cyccnt();
            while cyccnt().wrapping_sub(start) < CPU_HZ / 1000 {
                self.poll_rx();
            }
            if let Some(line) = self.take_line() {
                return Some(line);
            }
        }
        None
    }
}

fn img() -> &'static str {
    &build_info::TREE_SHA256[..8]
}

fn revision(line: &mut LineBuf) {
    line.key("revision");
    line.text(rev::REVISION);
    if !rev::PATCH_SHA256.is_empty() {
        line.text("+patch.");
        line.text(&rev::PATCH_SHA256[..16]);
    }
}

fn banner(console: &mut Console, line: &mut LineBuf, seq: &mut u32, cell: usize) {
    let (r, l1) = cells::cell_params(cell);
    line.begin(b'I', *seq, img());
    line.kv("fmt", 1);
    line.kv_str("image", rev::IMAGE);
    revision(line);
    line.kv_str("variant", rev::VARIANT);
    line.kv_str("lock_sha256", build_info::LOCK_SHA256);
    line.kv_str("tree_sha256", build_info::TREE_SHA256);
    line.kv("cpu_hz", CPU_HZ);
    line.kv("seed", SEED);
    line.kv_str("order", "17,18");
    line.kv("smp", adc_path::SAMPLE_CYCLES);
    line.kv_str("cell", cells::CELLS[cell]);
    line.kv("r", r as u32);
    if cell != 0 {
        line.kv_str("load", if l1 { "L1" } else { "L0" });
    }
    line.kv("attempts", cells::ATTEMPTS as u32);
    line.kv("budget", BUDGET);
    line.kv("adc_mapped", adc_path::MAPPED as u32);
    line.kv("synthetic", 0);
    console.send_record(line.finish());
    *seq += 1;
}

fn idle() -> ! {
    loop {
        cortex_m::asm::nop();
    }
}

fn refuse(console: &mut Console, reason: &str) -> ! {
    console.put(b"HQ726 X image=");
    console.put(rev::IMAGE.as_bytes());
    console.put(b" reason=");
    console.put(reason.as_bytes());
    console.put(b"\n");
    idle()
}

enum Selection {
    Cell(usize),
    Unknown,
    Silent,
}

fn cell_index(name: &[u8]) -> Option<usize> {
    cells::CELLS.iter().position(|cell| cell.as_bytes() == name)
}

/// Print the ready line once per second for COMMAND_WAIT_S seconds; the first received line
/// decides.
fn select(console: &mut Console) -> Selection {
    for _ in 0..COMMAND_WAIT_S {
        console.put(b"HQ726 R img=");
        console.put(img().as_bytes());
        console.put(b" image=");
        console.put(rev::IMAGE.as_bytes());
        console.put(b"\n");
        if let Some((text, n)) = console.wait_line(1000) {
            return match text[..n].strip_prefix(b"RUN ").and_then(cell_index) {
                Some(cell) => Selection::Cell(cell),
                None => Selection::Unknown,
            };
        }
    }
    Selection::Silent
}

/// Wait for a line that reads `NEXT`; other lines are discarded. After NEXT_WAIT_S the verdict
/// part is printed anyway, so a host that never sends NEXT still gets the verdict lines.
fn wait_next(console: &mut Console) {
    for _ in 0..NEXT_WAIT_S {
        if let Some((text, n)) = console.wait_line(1000) {
            if &text[..n] == b"NEXT" {
                return;
            }
        }
    }
}

#[cortex_m_rt::entry]
fn main() -> ! {
    let mut config = Config::default();
    config.rcc.hsi = true;
    config.rcc.pll_src = PllSource::Hsi;
    config.rcc.pll = Some(Pll {
        prediv: PllPreDiv::Div8,
        mul: PllMul::Mul168,
        divp: Some(PllPDiv::Div2),
        divq: None,
        divr: None,
    });
    config.rcc.ahb_pre = AHBPrescaler::Div1;
    config.rcc.apb1_pre = APBPrescaler::Div4;
    config.rcc.apb2_pre = APBPrescaler::Div2;
    config.rcc.sys = Sysclk::Pll1P;
    let p = embassy_stm32::init(config);

    pac::FLASH.acr().modify(|w| {
        w.set_prften(true);
        w.set_icen(true);
        w.set_dcen(true);
    });
    cortex_m::asm::dsb();
    cortex_m::asm::isb();

    let mut core = cortex_m::Peripherals::take().unwrap();
    core.DCB.enable_trace();
    core.DWT.enable_cycle_counter();

    let mut console_config = UartConfig::default();
    console_config.baudrate = BAUD;
    let uart = Uart::new_blocking(p.USART2, p.PA2, p.PA3, console_config).unwrap();
    // The driver only sets the port up; Console drives its registers from here on.
    core::mem::forget(uart);
    let mut console = Console { rx: [0; 64], rx_len: 0, count: 0 };
    let mut line = LineBuf::new();

    let cell = match select(&mut console) {
        Selection::Cell(cell) => cell,
        Selection::Unknown => refuse(&mut console, "unknown_command"),
        Selection::Silent => refuse(&mut console, "no_command"),
    };
    console.put(b"HQ726 A cell=");
    console.put(cells::CELLS[cell].as_bytes());
    console.put(b"\n");
    if !adc_path::MAPPED {
        refuse(&mut console, "adc_path_unmapped");
    }

    let mut adc = AdcPath::new(p.ADC1, p.DMA2_CH0);
    spin(CPU_HZ);
    let (r, l1) = cells::cell_params(cell);
    let v = unsafe { &mut *core::ptr::addr_of_mut!(cells::V) };
    cells::measure_v(&mut adc, v);
    let group = unsafe { &mut *core::ptr::addr_of_mut!(cells::GROUP) };
    if cell != 0 {
        group.l1 = l1;
        load::start(l1);
        let bands = v.bands;
        cells::measure_group(&mut adc, group, r, &bands);
        group.irqs = load::stop();
    }

    // Record part: the banner (seq=0), the raw data of the cell.
    console.reset_count();
    let mut seq = 0u32;
    banner(&mut console, &mut line, &mut seq, cell);
    cells::emit_v(&mut console, &mut line, &mut seq, img(), v);
    if cell != 0 {
        cells::emit_group_record(&mut console, &mut line, &mut seq, img(), group);
    }

    // Verdict part: printed after the NEXT that followed the last record line.
    if cell != 0 {
        cells::emit_group_verdict(&mut console, &mut line, &mut seq, img(), group);
    }
    let bytes = console.count;
    line.begin(b'E', seq, img());
    line.kv("bytes", bytes);
    console.put(line.finish());
    idle()
}
