//! Line framing of the console (wire contract of README "Console format"):
//! `HQ726 <K> seq=<n> img=<img8> <key>=<value> ... crc32=<8 lowercase hex>` and LF, at most
//! 1024 bytes. The crc32 covers the line bytes before " crc32=". Text values outside
//! [A-Za-z0-9_.,+-] are percent-encoded; binary values are base64; samples are packed 12-bit.

pub const LINE_MAX: usize = 1024;
/// Room kept for " crc32=xxxxxxxx\n".
const TAIL: usize = 16;

pub struct LineBuf {
    buf: [u8; LINE_MAX],
    len: usize,
}

impl LineBuf {
    pub const fn new() -> LineBuf {
        LineBuf { buf: [0; LINE_MAX], len: 0 }
    }

    fn push(&mut self, byte: u8) {
        if self.len < LINE_MAX - TAIL {
            self.buf[self.len] = byte;
            self.len += 1;
        }
    }

    pub fn raw(&mut self, text: &[u8]) {
        for &byte in text {
            self.push(byte);
        }
    }

    fn dec(&mut self, value: u32) {
        let mut digits = [0u8; 10];
        let mut n = value;
        let mut count = 0;
        loop {
            digits[count] = b'0' + (n % 10) as u8;
            count += 1;
            n /= 10;
            if n == 0 {
                break;
            }
        }
        while count > 0 {
            count -= 1;
            self.push(digits[count]);
        }
    }

    pub fn begin(&mut self, kind: u8, seq: u32, img: &str) {
        self.len = 0;
        self.raw(b"HQ726 ");
        self.push(kind);
        self.raw(b" seq=");
        self.dec(seq);
        self.raw(b" img=");
        self.raw(img.as_bytes());
    }

    pub fn key(&mut self, key: &str) {
        self.push(b' ');
        self.raw(key.as_bytes());
        self.push(b'=');
    }

    pub fn kv(&mut self, key: &str, value: u32) {
        self.key(key);
        self.dec(value);
    }

    /// Text appended to the current value, percent-encoded outside [A-Za-z0-9_.,+-].
    pub fn text(&mut self, text: &str) {
        const HEX: &[u8; 16] = b"0123456789ABCDEF";
        for &byte in text.as_bytes() {
            if byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'.' | b',' | b'+' | b'-') {
                self.push(byte);
            } else {
                self.push(b'%');
                self.push(HEX[(byte >> 4) as usize]);
                self.push(HEX[(byte & 0x0F) as usize]);
            }
        }
    }

    pub fn kv_str(&mut self, key: &str, value: &str) {
        self.key(key);
        self.text(value);
    }

    pub fn kv_b64(&mut self, key: &str, data: &[u8]) {
        const ALPHABET: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
        self.key(key);
        for chunk in data.chunks(3) {
            let b0 = chunk[0] as u32;
            let b1 = if chunk.len() > 1 { chunk[1] as u32 } else { 0 };
            let b2 = if chunk.len() > 2 { chunk[2] as u32 } else { 0 };
            let n = (b0 << 16) | (b1 << 8) | b2;
            self.push(ALPHABET[((n >> 18) & 63) as usize]);
            self.push(ALPHABET[((n >> 12) & 63) as usize]);
            self.push(if chunk.len() > 1 { ALPHABET[((n >> 6) & 63) as usize] } else { b'=' });
            self.push(if chunk.len() > 2 { ALPHABET[(n & 63) as usize] } else { b'=' });
        }
    }

    /// Append the crc32 and the LF and return the whole line.
    pub fn finish(&mut self) -> &[u8] {
        const HEX: &[u8; 16] = b"0123456789abcdef";
        let crc = crc32(&self.buf[..self.len]);
        let mut tail = [0u8; TAIL];
        tail[..7].copy_from_slice(b" crc32=");
        for i in 0..8 {
            tail[7 + i] = HEX[((crc >> (28 - 4 * i)) & 0x0F) as usize];
        }
        tail[15] = b'\n';
        self.buf[self.len..self.len + TAIL].copy_from_slice(&tail);
        self.len += TAIL;
        &self.buf[..self.len]
    }
}

/// zlib crc32 (reflected polynomial 0xEDB88320), bitwise.
pub fn crc32(data: &[u8]) -> u32 {
    let mut crc = 0xFFFF_FFFFu32;
    for &byte in data {
        crc ^= byte as u32;
        for _ in 0..8 {
            crc = if crc & 1 != 0 { (crc >> 1) ^ 0xEDB8_8320 } else { crc >> 1 };
        }
    }
    !crc
}

/// Pack an even number of 12-bit samples, two per 3 bytes: b0 = s0 & 0xFF,
/// b1 = (s0 >> 8) | ((s1 & 0xF) << 4), b2 = s1 >> 4. Returns the number of bytes written.
pub fn pack12(samples: &[u16], out: &mut [u8]) -> usize {
    let mut n = 0;
    for pair in samples.chunks(2) {
        let s0 = pair[0] & 0x0FFF;
        let s1 = if pair.len() > 1 { pair[1] & 0x0FFF } else { 0 };
        out[n] = (s0 & 0xFF) as u8;
        out[n + 1] = ((s0 >> 8) | ((s1 & 0x0F) << 4)) as u8;
        out[n + 2] = (s1 >> 4) as u8;
        n += 3;
    }
    n
}
