//! The measurement cells. V: 256 blocking single-channel reads per channel. A group G-R<r>-L<l>
//! runs a control block (one start, 1000 consecutive reads of r samples, one stop) and a restart
//! block (1000 Start/Read/Stop cycles, gaps from the seeded xorshift PRNG). Every buffer is judged
//! here, position by position, against SEQ_CHANNELS = [17 (H), 18 (L)]: nothing is printed while a
//! block measures and no buffer is ever re-sorted.
//!
//! Console order (after RUN): the record part, which carries the raw data (V: I, V, W x4; group:
//! I, V, W x4, Q x4, F x36, T x40, L), then the verdict part after NEXT (V: E; group: C, S, E).
//! The F lines are fixed slots: 20 control slots, then 16 restart slots. A slot that holds no
//! buffer is printed as ABSENT, so the host reads the record part with a fixed number of steps.
//! Each record line is sent with `Console::send_record`, which waits for the host's NEXT after it.

use crate::adc_path::{AdcPath, Diag, Fault};
use crate::record::{pack12, LineBuf};
use crate::Console;

pub const ATTEMPTS: usize = 1000;
pub const V_SAMPLES: usize = 256;
pub const R_MAX: usize = 64;
const HEAD: usize = 4;
const F_CONTROL_HEAD: usize = 4;
const F_MAX: usize = 16;
/// Fixed F slots of the control block (its head and its first non-OK buffers).
const F_CONTROL_SLOTS: usize = F_CONTROL_HEAD + F_MAX;
/// Fixed F slots of the restart block (its first non-OK buffers).
const F_RESTART_SLOTS: usize = F_MAX;
const RECORD_LEN: usize = 12;
const GAP_MAX: u32 = 4096;
const BAND_MARGIN: u16 = 32;
const SEPARATION: u16 = 64;

pub const OK: u8 = 0;
pub const SHIFTED: u8 = 1;
pub const MIXED: u8 = 2;
pub const UNCLASSIFIED: u8 = 3;
pub const ERROR: u8 = 4;
const NAMES: [&str; 5] = ["OK", "SHIFTED", "MIXED", "UNCLASSIFIED", "ERROR"];
const FLAG_OVERRUN: u8 = 0x08;
const FLAG_TIMEOUT: u8 = 0x10;
const FLAG_ERROR: u8 = 0x20;

pub const CELLS: [&str; 7] = ["V", "G-R4-L0", "G-R4-L1", "G-R16-L0", "G-R16-L1", "G-R64-L0", "G-R64-L1"];

/// (r, l1) of a cell index; r = 0 for V.
pub fn cell_params(cell: usize) -> (usize, bool) {
    match cell {
        1 => (4, false),
        2 => (4, true),
        3 => (16, false),
        4 => (16, true),
        5 => (64, false),
        6 => (64, true),
        _ => (0, false),
    }
}

fn cyccnt() -> u32 {
    unsafe { core::ptr::read_volatile(0xE000_1004 as *const u32) }
}

fn spin(cycles: u32) {
    let start = cyccnt();
    while cyccnt().wrapping_sub(start) < cycles {}
}

#[derive(Clone, Copy)]
pub struct Bands {
    h: (u16, u16),
    l: (u16, u16),
    pub separated: bool,
}

#[derive(Clone, Copy)]
pub struct Judged {
    pub verdict: u8,
    pub mismatches: u32,
    pub unclassified: u32,
}

/// 0 for H, 1 for L, 2 for neither (or both).
fn classify(sample: u16, bands: &Bands) -> u8 {
    let in_h = bands.h.0 <= sample && sample <= bands.h.1;
    let in_l = bands.l.0 <= sample && sample <= bands.l.1;
    match (in_h, in_l) {
        (true, false) => 0,
        (false, true) => 1,
        _ => 2,
    }
}

/// The same rule as evaluate.py judge_buffer: position i is expected to be class i % 2.
pub fn judge(samples: &[u16], bands: &Bands) -> Judged {
    let mut mismatches = 0;
    let mut unclassified = 0;
    let mut rotated = true;
    for (i, &sample) in samples.iter().enumerate() {
        let class = classify(sample, bands);
        if class == 2 {
            unclassified += 1;
        }
        if class != (i % 2) as u8 {
            mismatches += 1;
        }
        if class != ((i + 1) % 2) as u8 {
            rotated = false;
        }
    }
    let verdict = if unclassified > 0 {
        UNCLASSIFIED
    } else if mismatches == 0 {
        OK
    } else if rotated {
        SHIFTED
    } else {
        MIXED
    };
    Judged { verdict, mismatches, unclassified }
}

fn fault_flags(fault: Fault) -> u8 {
    match fault {
        Fault::Overrun => FLAG_OVERRUN,
        Fault::Timeout => FLAG_TIMEOUT,
        Fault::Unmapped | Fault::Stale | Fault::Error => FLAG_ERROR,
    }
}

// ---------------------------------------------------------------- V

pub struct VBlock {
    h: [u16; V_SAMPLES],
    l: [u16; V_SAMPLES],
    pub bands: Bands,
    pub failed: u32,
}

pub static mut V: VBlock = VBlock {
    h: [0; V_SAMPLES],
    l: [0; V_SAMPLES],
    bands: Bands { h: (0, 0), l: (0, 0), separated: false },
    failed: 0,
};

fn min_max(values: &[u16]) -> (u16, u16) {
    let mut lo = u16::MAX;
    let mut hi = 0;
    for &value in values {
        lo = lo.min(value);
        hi = hi.max(value);
    }
    (lo, hi)
}

pub fn measure_v(adc: &mut AdcPath, v: &mut VBlock) {
    v.failed = 0;
    for (index, &channel) in crate::adc_path::SEQ_CHANNELS.iter().enumerate() {
        for i in 0..V_SAMPLES {
            let sample = match adc.single(channel) {
                Ok(sample) => sample,
                Err(_) => {
                    v.failed += 1;
                    0
                }
            };
            if index == 0 {
                v.h[i] = sample;
            } else {
                v.l[i] = sample;
            }
        }
    }
    let (h_min, h_max) = min_max(&v.h);
    let (l_min, l_max) = min_max(&v.l);
    v.bands = Bands {
        h: (h_min.saturating_sub(BAND_MARGIN), h_max + BAND_MARGIN),
        l: (l_min.saturating_sub(BAND_MARGIN), l_max + BAND_MARGIN),
        separated: (l_max as u32) + (SEPARATION as u32) < h_min as u32,
    };
}

/// The V line and the four W lines (the record part of a V cell, after the banner).
pub fn emit_v(console: &mut Console, line: &mut LineBuf, seq: &mut u32, img: &str, v: &VBlock) {
    let (h_min, h_max) = min_max(&v.h);
    let (l_min, l_max) = min_max(&v.l);
    line.begin(b'V', *seq, img);
    line.kv("n", V_SAMPLES as u32);
    line.kv("h_min", h_min as u32);
    line.kv("h_max", h_max as u32);
    line.kv("l_min", l_min as u32);
    line.kv("l_max", l_max as u32);
    line.kv("separated", v.bands.separated as u32);
    line.kv("failed", v.failed);
    console.send_record(line.finish());
    *seq += 1;
    let mut packed = [0u8; 192];
    for part in 0..4 {
        let (channel, raw) = if part < 2 { (17, &v.h) } else { (18, &v.l) };
        let start = (part % 2) * 128;
        let n = pack12(&raw[start..start + 128], &mut packed);
        line.begin(b'W', *seq, img);
        line.kv("ch", channel);
        line.kv("part", part as u32);
        line.kv_b64("data", &packed[..n]);
        console.send_record(line.finish());
        *seq += 1;
    }
}

// ---------------------------------------------------------------- groups

#[derive(Clone, Copy)]
struct Full {
    idx: u16,
    verdict: u8,
    mismatches: u8,
    samples: [u16; R_MAX],
}

const EMPTY_FULL: Full = Full { idx: 0, verdict: 0, mismatches: 0, samples: [0; R_MAX] };

pub struct Group {
    r: usize,
    control: [u8; ATTEMPTS],
    control_full: [Full; F_CONTROL_HEAD + F_MAX],
    control_full_n: usize,
    control_non_ok: usize,
    records: [u8; ATTEMPTS * RECORD_LEN],
    restart_full: [Full; F_MAX],
    restart_full_n: usize,
    control_diag: Diag,
    restart_diag: Diag,
    pub irqs: u32,
    pub l1: bool,
}

const NO_DIAG: Diag = Diag { adon_off: 0, stale: 0, timeouts: 0, overruns: 0 };

pub static mut GROUP: Group = Group {
    r: 0,
    control: [0; ATTEMPTS],
    control_full: [EMPTY_FULL; F_CONTROL_HEAD + F_MAX],
    control_full_n: 0,
    control_non_ok: 0,
    records: [0; ATTEMPTS * RECORD_LEN],
    restart_full: [EMPTY_FULL; F_MAX],
    restart_full_n: 0,
    control_diag: NO_DIAG,
    restart_diag: NO_DIAG,
    irqs: 0,
    l1: false,
};

fn full(idx: usize, judged: &Judged, samples: &[u16]) -> Full {
    let mut entry = EMPTY_FULL;
    entry.idx = idx as u16;
    entry.verdict = judged.verdict;
    entry.mismatches = judged.mismatches.min(255) as u8;
    entry.samples[..samples.len()].copy_from_slice(samples);
    entry
}

/// xorshift32, seeded with SEED for every cell.
struct Rng(u32);

impl Rng {
    fn next(&mut self) -> u32 {
        let mut x = self.0;
        x ^= x << 13;
        x ^= x >> 17;
        x ^= x << 5;
        self.0 = x;
        x
    }
}

const ERROR_JUDGED: Judged = Judged { verdict: ERROR, mismatches: 0, unclassified: 0 };

pub fn measure_group(adc: &mut AdcPath, g: &mut Group, r: usize, bands: &Bands) {
    g.r = r;
    g.control_full_n = 0;
    g.control_non_ok = 0;
    g.restart_full_n = 0;
    let mut buf = [0u16; R_MAX];
    adc.take_diag();

    // Control: one start, ATTEMPTS consecutive reads, one stop. A failed start or read is an ERROR
    // discard; the measurement is then started again so that the block keeps its attempt count.
    let mut running = adc.start(r).is_ok();
    for idx in 0..ATTEMPTS {
        let outcome = if running { adc.read(&mut buf[..r]) } else { Err(Fault::Error) };
        let judged = match outcome {
            Ok(()) => judge(&buf[..r], bands),
            Err(_) => {
                buf[..r].fill(0);
                adc.stop();
                running = adc.start(r).is_ok();
                ERROR_JUDGED
            }
        };
        g.control[idx] = judged.verdict | ((judged.mismatches.min(31) as u8) << 3);
        let non_ok = judged.verdict != OK;
        let keep = idx < F_CONTROL_HEAD || (non_ok && g.control_non_ok < F_MAX);
        if non_ok {
            g.control_non_ok += 1;
        }
        if keep && g.control_full_n < F_CONTROL_HEAD + F_MAX {
            g.control_full[g.control_full_n] = full(idx, &judged, &buf[..r]);
            g.control_full_n += 1;
        }
    }
    adc.stop();
    g.control_diag = adc.take_diag();

    // Restart: ATTEMPTS Start/Read/Stop cycles. Latency is start to read complete, in DWT cycles.
    let mut rng = Rng(crate::SEED);
    for idx in 0..ATTEMPTS {
        spin(rng.next() % (GAP_MAX + 1));
        let gap = rng.next() % (GAP_MAX + 1);
        let t0 = cyccnt();
        let outcome = adc.start(r).and_then(|()| {
            spin(gap);
            adc.read(&mut buf[..r])
        });
        let latency = cyccnt().wrapping_sub(t0);
        adc.stop();
        let (judged, flags) = match outcome {
            Ok(()) => (judge(&buf[..r], bands), 0),
            Err(fault) => {
                buf[..r].fill(0);
                (ERROR_JUDGED, fault_flags(fault))
            }
        };
        let record = &mut g.records[idx * RECORD_LEN..(idx + 1) * RECORD_LEN];
        pack12(&buf[..HEAD], &mut record[0..6]);
        record[6] = judged.mismatches.min(255) as u8;
        record[7] = judged.unclassified.min(255) as u8;
        record[8] = judged.verdict | flags;
        let units = (latency / 16).min(0xFFFF) as u16;
        record[9..11].copy_from_slice(&units.to_le_bytes());
        record[11] = 0;
        if judged.verdict != OK && g.restart_full_n < F_MAX {
            g.restart_full[g.restart_full_n] = full(idx, &judged, &buf[..r]);
            g.restart_full_n += 1;
        }
    }
    g.restart_diag = adc.take_diag();
}

/// What adc_path observed in a block (x_ keys are diagnostics; the host does not judge them).
fn diag_line(line: &mut LineBuf, diag: &Diag) {
    line.kv("x_adon_off", diag.adon_off);
    line.kv("x_stale", diag.stale);
    line.kv("x_timeout", diag.timeouts);
    line.kv("x_overrun", diag.overruns);
}

fn tally(codes: impl Iterator<Item = u8>) -> [u32; 5] {
    let mut counts = [0u32; 5];
    for code in codes {
        counts[(code as usize).min(4)] += 1;
    }
    counts
}

fn counts_line(line: &mut LineBuf, counts: &[u32; 5]) {
    line.kv("attempts", counts.iter().sum());
    line.kv("ok", counts[OK as usize]);
    line.kv("shifted", counts[SHIFTED as usize]);
    line.kv("mixed", counts[MIXED as usize]);
    line.kv("unclassified", counts[UNCLASSIFIED as usize]);
    line.kv("error", counts[ERROR as usize]);
}

fn emit_full(console: &mut Console, line: &mut LineBuf, seq: &mut u32, img: &str, block: &str, slot: usize,
             entry: &Full, r: usize) {
    let mut data = [0u8; 4 + R_MAX * 3 / 2];
    data[0..2].copy_from_slice(&entry.idx.to_le_bytes());
    data[2] = entry.verdict;
    data[3] = entry.mismatches;
    let n = pack12(&entry.samples[..r], &mut data[4..]);
    line.begin(b'F', *seq, img);
    line.kv_str("blk", block);
    line.kv("slot", slot as u32);
    line.kv("idx", entry.idx as u32);
    line.kv_str("verdict", NAMES[entry.verdict as usize]);
    line.kv_b64("data", &data[..4 + n]);
    console.send_record(line.finish());
    *seq += 1;
}

/// An F slot that holds no buffer: the block, the slot and the word ABSENT, no data.
fn emit_absent(console: &mut Console, line: &mut LineBuf, seq: &mut u32, img: &str, block: &str, slot: usize) {
    line.begin(b'F', *seq, img);
    line.kv_str("blk", block);
    line.kv("slot", slot as u32);
    line.kv_str("verdict", "ABSENT");
    console.send_record(line.finish());
    *seq += 1;
}

/// The record part of a group cell: Q x4, F x36 (fixed slots), T x40, L.
pub fn emit_group_record(console: &mut Console, line: &mut LineBuf, seq: &mut u32, img: &str, g: &Group) {
    let r = g.r;
    for part in 0..4 {
        line.begin(b'Q', *seq, img);
        line.kv("part", part as u32);
        line.kv_b64("data", &g.control[part * 250..(part + 1) * 250]);
        console.send_record(line.finish());
        *seq += 1;
    }
    for slot in 0..F_CONTROL_SLOTS {
        if slot < g.control_full_n {
            let entry = g.control_full[slot];
            emit_full(console, line, seq, img, "control", slot, &entry, r);
        } else {
            emit_absent(console, line, seq, img, "control", slot);
        }
    }
    for slot in 0..F_RESTART_SLOTS {
        if slot < g.restart_full_n {
            let entry = g.restart_full[slot];
            emit_full(console, line, seq, img, "restart", slot, &entry, r);
        } else {
            emit_absent(console, line, seq, img, "restart", slot);
        }
    }
    for part in 0..ATTEMPTS / 25 {
        line.begin(b'T', *seq, img);
        line.kv("part", part as u32);
        line.kv_b64("data", &g.records[part * 25 * RECORD_LEN..(part + 1) * 25 * RECORD_LEN]);
        console.send_record(line.finish());
        *seq += 1;
    }
    line.begin(b'L', *seq, img);
    line.kv_str("load", if g.l1 { "L1" } else { "L0" });
    line.kv("irq_hz", if g.l1 { crate::load::L1_IRQ_HZ } else { 0 });
    line.kv("body_cycles", if g.l1 { crate::load::L1_BODY_CYCLES } else { 0 });
    line.kv("irqs", g.irqs);
    console.send_record(line.finish());
    *seq += 1;
}

/// The verdict part of a group cell: C (control counts) and S (restart counts and latencies).
pub fn emit_group_verdict(console: &mut Console, line: &mut LineBuf, seq: &mut u32, img: &str, g: &Group) {
    line.begin(b'C', *seq, img);
    counts_line(line, &tally(g.control.iter().map(|byte| byte & 0x07)));
    diag_line(line, &g.control_diag);
    console.put(line.finish());
    *seq += 1;

    // Latencies as the records hold them (units of 16 cycles), sorted in a copy.
    let mut lat = [0u16; ATTEMPTS];
    for (idx, slot) in lat.iter_mut().enumerate() {
        let at = idx * RECORD_LEN + 9;
        *slot = u16::from_le_bytes([g.records[at], g.records[at + 1]]);
    }
    lat.sort_unstable();
    line.begin(b'S', *seq, img);
    counts_line(line, &tally((0..ATTEMPTS).map(|idx| g.records[idx * RECORD_LEN + 8] & 0x07)));
    line.kv("lat_p50", lat[ATTEMPTS / 2] as u32 * 16);
    line.kv("lat_max", lat[ATTEMPTS - 1] as u32 * 16);
    diag_line(line, &g.restart_diag);
    console.put(line.finish());
    *seq += 1;
}
