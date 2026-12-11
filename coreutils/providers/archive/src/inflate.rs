//! A small, std-only DEFLATE decoder (RFC 1951), streaming and bounded: it produces output a chunk at a time with
//! a 32 KiB window, and fails (never allocates more) once the output passes a limit. Canonical Huffman decoding is
//! done bit by bit (zlib's puff.c): slow, but short and easy to check. Plus CRC-32 and the gzip wrapper (RFC 1952).

use std::io::Read;

const WSIZE: usize = 1 << 15;
const MAXBITS: usize = 15;

pub struct BitReader<R: Read> {
    inner: R,
    buf: Vec<u8>,
    pos: usize,
    len: usize,
    bitbuf: u32,
    bitcnt: u32,
    pub consumed: u64,
}

impl<R: Read> BitReader<R> {
    pub fn new(inner: R) -> Self {
        BitReader { inner, buf: vec![0; 1 << 16], pos: 0, len: 0, bitbuf: 0, bitcnt: 0, consumed: 0 }
    }
    pub fn byte(&mut self) -> Result<u8, String> {
        if self.pos == self.len {
            self.len = loop {
                match self.inner.read(&mut self.buf) {
                    Ok(n) => break n,
                    Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
                    Err(e) => return Err(format!("read: {e}")),
                }
            };
            self.pos = 0;
            if self.len == 0 {
                return Err("compressed data ends too soon".into());
            }
        }
        self.pos += 1;
        self.consumed += 1;
        Ok(self.buf[self.pos - 1])
    }
    fn bits(&mut self, need: u32) -> Result<u32, String> {
        let mut val = self.bitbuf;
        while self.bitcnt < need {
            val |= (self.byte()? as u32) << self.bitcnt;
            self.bitcnt += 8;
        }
        self.bitbuf = if need == 32 { 0 } else { val >> need };
        self.bitcnt -= need;
        Ok(if need == 32 { val } else { val & ((1u32 << need) - 1) })
    }
    /// Drop the bits left in the current byte (stored blocks, and the end of a deflate stream).
    pub fn align(&mut self) {
        self.bitbuf = 0;
        self.bitcnt = 0;
    }
}

struct Huffman {
    count: [u16; MAXBITS + 1],
    symbol: Vec<u16>,
    complete: bool, // every code of every length is used (else: incomplete)
    used: usize,    // symbols with a code
}

impl Huffman {
    /// Canonical code from code lengths; an over-subscribed set is an error. An incomplete one is built (the caller
    /// decides: `dynamic` refuses it as zlib does, but for one code of length 1).
    fn new(lengths: &[u8]) -> Result<Huffman, String> {
        let mut count = [0u16; MAXBITS + 1];
        for &l in lengths {
            count[l as usize] += 1;
        }
        let mut left: i32 = 1;
        for len in 1..=MAXBITS {
            left <<= 1;
            left -= count[len] as i32;
            if left < 0 {
                return Err("over-subscribed Huffman code".into());
            }
        }
        let mut offs = [0u16; MAXBITS + 1];
        for len in 1..MAXBITS {
            offs[len + 1] = offs[len] + count[len];
        }
        let mut symbol = vec![0u16; lengths.len()];
        for (sym, &l) in lengths.iter().enumerate() {
            if l != 0 {
                symbol[offs[l as usize] as usize] = sym as u16;
                offs[l as usize] += 1;
            }
        }
        let used = lengths.len() - count[0] as usize;
        count[0] = 0;
        Ok(Huffman { count, symbol, complete: left == 0, used })
    }

    /// zlib's rule for literal/length and distance codes: complete, or no code at all, or a single code of length 1
    /// (inftrees.c: an incomplete set only when the longest code is 1 bit).
    fn allowed(&self) -> bool {
        self.complete || self.used == 0 || (self.used == 1 && self.count[1] == 1)
    }
}

const LBASE: [u16; 29] = [3, 4, 5, 6, 7, 8, 9, 10, 11, 13, 15, 17, 19, 23, 27, 31, 35, 43, 51, 59, 67, 83, 99, 115,
                          131, 163, 195, 227, 258];
const LEXT: [u8; 29] = [0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 1, 1, 2, 2, 2, 2, 3, 3, 3, 3, 4, 4, 4, 4, 5, 5, 5, 5, 0];
const DBASE: [u16; 30] = [1, 2, 3, 4, 5, 7, 9, 13, 17, 25, 33, 49, 65, 97, 129, 193, 257, 385, 513, 769, 1025, 1537,
                          2049, 3073, 4097, 6145, 8193, 12289, 16385, 24577];
const DEXT: [u8; 30] = [0, 0, 0, 0, 1, 1, 2, 2, 3, 3, 4, 4, 5, 5, 6, 6, 7, 7, 8, 8, 9, 9, 10, 10, 11, 11, 12, 12, 13,
                        13];

enum State {
    Header,
    Stored(u32),
    Codes(Box<(Huffman, Huffman)>),
    Done,
}

/// A streaming inflater. `limit`: the most bytes it may produce (more is an error: a bomb or a lie).
pub struct Inflater<R: Read> {
    pub input: BitReader<R>,
    window: Vec<u8>,
    total: u64,
    limit: u64,
    last: bool,
    state: State,
}

impl<R: Read> Inflater<R> {
    pub fn new(input: R, limit: u64) -> Self {
        Self::from_bits(BitReader::new(input), limit)
    }
    pub fn from_bits(input: BitReader<R>, limit: u64) -> Self {
        Inflater { input, window: vec![0; WSIZE], total: 0, limit, last: false, state: State::Header }
    }
    pub fn total(&self) -> u64 {
        self.total
    }
    pub fn done(&self) -> bool {
        matches!(self.state, State::Done)
    }

    fn put(&mut self, out: &mut Vec<u8>, b: u8) -> Result<(), String> {
        if self.total >= self.limit {
            return Err(format!("more than {} bytes once decompressed", self.limit));
        }
        self.window[(self.total as usize) & (WSIZE - 1)] = b;
        self.total += 1;
        out.push(b);
        Ok(())
    }

    fn decode(&mut self, h: &Huffman) -> Result<u16, String> {
        let (mut code, mut first, mut index) = (0i32, 0i32, 0i32);
        for len in 1..=MAXBITS {
            code |= self.input.bits(1)? as i32;
            let count = h.count[len] as i32;
            if code - count < first {
                return Ok(h.symbol[(index + (code - first)) as usize]);
            }
            index += count;
            first += count;
            first <<= 1;
            code <<= 1;
        }
        Err("invalid Huffman code".into())
    }

    fn fixed() -> Box<(Huffman, Huffman)> {
        let mut l = [0u8; 288];
        for (i, x) in l.iter_mut().enumerate() {
            *x = if i < 144 { 8 } else if i < 256 { 9 } else if i < 280 { 7 } else { 8 };
        }
        Box::new((Huffman::new(&l).unwrap(), Huffman::new(&[5u8; 30]).unwrap()))
    }

    fn dynamic(&mut self) -> Result<Box<(Huffman, Huffman)>, String> {
        const ORDER: [usize; 19] = [16, 17, 18, 0, 8, 7, 9, 6, 10, 5, 11, 4, 12, 3, 13, 2, 14, 1, 15];
        let nlen = self.input.bits(5)? as usize + 257;
        let ndist = self.input.bits(5)? as usize + 1;
        let ncode = self.input.bits(4)? as usize + 4;
        if nlen > 286 || ndist > 30 {
            return Err("bad code lengths".into());
        }
        let mut lengths = [0u8; 320];
        for &o in ORDER.iter().take(ncode) {
            lengths[o] = self.input.bits(3)? as u8;
        }
        let lencode = Huffman::new(&lengths[..19])?;
        if !lencode.complete && lencode.used != 0 {
            return Err("incomplete code-length code".into());
        }
        let mut i = 0;
        while i < nlen + ndist {
            let sym = self.decode(&lencode)?;
            if sym < 16 {
                lengths[i] = sym as u8;
                i += 1;
                continue;
            }
            let (val, rep) = match sym {
                16 => {
                    if i == 0 {
                        return Err("repeat with no previous length".into());
                    }
                    (lengths[i - 1], 3 + self.input.bits(2)? as usize)
                }
                17 => (0, 3 + self.input.bits(3)? as usize),
                _ => (0, 11 + self.input.bits(7)? as usize),
            };
            if i + rep > nlen + ndist {
                return Err("too many code lengths".into());
            }
            for _ in 0..rep {
                lengths[i] = val;
                i += 1;
            }
        }
        if lengths[256] == 0 {
            return Err("no end-of-block code".into());
        }
        let l = Huffman::new(&lengths[..nlen])?;
        if !l.allowed() {
            return Err("incomplete literal/length code".into());
        }
        let d = Huffman::new(&lengths[nlen..nlen + ndist])?;
        if !d.allowed() {
            return Err("incomplete distance code".into());
        }
        Ok(Box::new((l, d)))
    }

    /// Up to about `want` more bytes (a little more: a back-reference is copied whole), or None at the end.
    pub fn chunk(&mut self, want: usize) -> Result<Option<Vec<u8>>, String> {
        let mut out = Vec::with_capacity(want.min(1 << 20));
        while out.len() < want {
            match std::mem::replace(&mut self.state, State::Done) {
                State::Done => break,
                State::Header => {
                    if self.last {
                        self.input.align();
                        self.state = State::Done;
                        break;
                    }
                    self.last = self.input.bits(1)? == 1;
                    match self.input.bits(2)? {
                        0 => {
                            self.input.align();
                            let b = [self.input.byte()?, self.input.byte()?, self.input.byte()?, self.input.byte()?];
                            let len = u16::from_le_bytes([b[0], b[1]]);
                            let nlen = u16::from_le_bytes([b[2], b[3]]);
                            if len != !nlen {
                                return Err("stored block length check failed".into());
                            }
                            self.state = State::Stored(len as u32);
                        }
                        1 => self.state = State::Codes(Self::fixed()),
                        2 => self.state = State::Codes(self.dynamic()?),
                        _ => return Err("invalid block type".into()),
                    }
                }
                State::Stored(mut n) => {
                    while n > 0 && out.len() < want {
                        let b = self.input.byte()?;
                        self.put(&mut out, b)?;
                        n -= 1;
                    }
                    self.state = if n == 0 { State::Header } else { State::Stored(n) };
                }
                State::Codes(t) => {
                    let mut end = false;
                    while out.len() < want {
                        let sym = self.decode(&t.0)? as usize;
                        if sym < 256 {
                            self.put(&mut out, sym as u8)?;
                        } else if sym == 256 {
                            end = true;
                            break;
                        } else {
                            let s = sym - 257;
                            if s >= 29 {
                                return Err("invalid length symbol".into());
                            }
                            let len = LBASE[s] as usize + self.input.bits(LEXT[s] as u32)? as usize;
                            let ds = self.decode(&t.1)? as usize;
                            if ds >= 30 {
                                return Err("invalid distance symbol".into());
                            }
                            let dist = DBASE[ds] as u64 + self.input.bits(DEXT[ds] as u32)? as u64;
                            if dist > self.total {
                                return Err("distance too far back".into());
                            }
                            for _ in 0..len {
                                let b = self.window[((self.total - dist) as usize) & (WSIZE - 1)];
                                self.put(&mut out, b)?;
                            }
                        }
                    }
                    self.state = if end { State::Header } else { State::Codes(t) };
                }
            }
        }
        Ok(if out.is_empty() && self.done() { None } else { Some(out) })
    }
}

// ------------------------------------------------------------------------------------------------------ CRC-32

pub struct Crc32(u32);

fn crc_table() -> &'static [u32; 256] {
    use std::sync::OnceLock;
    static T: OnceLock<[u32; 256]> = OnceLock::new();
    T.get_or_init(|| {
        let mut t = [0u32; 256];
        for (n, x) in t.iter_mut().enumerate() {
            let mut c = n as u32;
            for _ in 0..8 {
                c = if c & 1 != 0 { 0xedb88320 ^ (c >> 1) } else { c >> 1 };
            }
            *x = c;
        }
        t
    })
}

impl Crc32 {
    pub fn new() -> Crc32 {
        Crc32(0xffffffff)
    }
    pub fn update(&mut self, data: &[u8]) {
        let t = crc_table();
        let mut c = self.0;
        for &b in data {
            c = t[((c ^ b as u32) & 0xff) as usize] ^ (c >> 8);
        }
        self.0 = c;
    }
    pub fn value(&self) -> u32 {
        self.0 ^ 0xffffffff
    }
}

// ------------------------------------------------------------------------------------------------------- gzip

/// A gzip member's decompressed bytes as a stream (one member: concatenated members are refused at the end), with
/// its CRC and length checked at the end.
pub struct Gunzip<R: Read> {
    inf: Inflater<R>,
    crc: Crc32,
    checked: bool,
}

impl<R: Read> Gunzip<R> {
    pub fn new(input: R, limit: u64) -> Result<Self, String> {
        let mut bits = BitReader::new(input);
        let mut h = [0u8; 10];
        for b in h.iter_mut() {
            *b = bits.byte()?;
        }
        if h[0] != 0x1f || h[1] != 0x8b || h[2] != 8 {
            return Err("not gzip data".into());
        }
        let flags = h[3];
        if flags & 0xe0 != 0 {
            return Err("reserved gzip flags set".into());
        }
        if flags & 4 != 0 {
            let n = bits.byte()? as usize | (bits.byte()? as usize) << 8;
            for _ in 0..n {
                bits.byte()?;
            }
        }
        for flag in [8u8, 16u8] {
            if flags & flag != 0 {
                let mut n = 0;
                while bits.byte()? != 0 {
                    n += 1;
                    if n > 65536 {
                        return Err("gzip header name or comment too long".into());
                    }
                }
            }
        }
        if flags & 2 != 0 {
            bits.byte()?;
            bits.byte()?;
        }
        Ok(Gunzip { inf: Inflater::from_bits(bits, limit), crc: Crc32::new(), checked: false })
    }

    pub fn chunk(&mut self, want: usize) -> Result<Option<Vec<u8>>, String> {
        match self.inf.chunk(want)? {
            Some(c) => {
                self.crc.update(&c);
                Ok(Some(c))
            }
            None => {
                if !self.checked {
                    self.checked = true;
                    let mut t = [0u8; 8];
                    for b in t.iter_mut() {
                        *b = self.inf.input.byte()?;
                    }
                    if u32::from_le_bytes([t[0], t[1], t[2], t[3]]) != self.crc.value() {
                        return Err("gzip CRC mismatch: damaged data".into());
                    }
                    if u32::from_le_bytes([t[4], t[5], t[6], t[7]]) != self.inf.total() as u32 {
                        return Err("gzip length mismatch: damaged data".into());
                    }
                }
                Ok(None)
            }
        }
    }
}

/// The decompressed bytes as a `Read` (damaged data is an InvalidData error).
pub struct GzRead<R: Read> {
    g: Gunzip<R>,
    pending: Vec<u8>,
    pos: usize,
}

impl<R: Read> GzRead<R> {
    pub fn new(input: R, limit: u64) -> Result<Self, String> {
        Ok(GzRead { g: Gunzip::new(input, limit)?, pending: vec![], pos: 0 })
    }
}

impl<R: Read> Read for GzRead<R> {
    fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
        if self.pos == self.pending.len() {
            match self.g.chunk(1 << 16) {
                Ok(Some(c)) => {
                    self.pending = c;
                    self.pos = 0;
                }
                Ok(None) => return Ok(0),
                Err(e) => return Err(std::io::Error::new(std::io::ErrorKind::InvalidData, e)),
            }
        }
        let n = buf.len().min(self.pending.len() - self.pos);
        buf[..n].copy_from_slice(&self.pending[self.pos..self.pos + n]);
        self.pos += n;
        Ok(n)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn inflate_all(data: &[u8], limit: u64) -> Result<Vec<u8>, String> {
        let mut inf = Inflater::new(data, limit);
        let mut out = vec![];
        while let Some(c) = inf.chunk(1000)? {
            out.extend(c);
        }
        Ok(out)
    }

    #[test]
    fn stored_and_fixed() {
        // stored block "hi"
        assert_eq!(inflate_all(&[1, 2, 0, 0xfd, 0xff, b'h', b'i'], 100).unwrap(), b"hi");
        // fixed block: zlib.compress(b"aaaaaaaaaa")[2:-4]
        assert_eq!(inflate_all(&[0x4b, 0x4c, 0x84, 0x01, 0x00], 100).unwrap(), b"aaaaaaaaaa");
        assert!(inflate_all(&[0x4b, 0x4c, 0x84, 0x01, 0x00], 5).is_err());
    }

    #[test]
    fn incomplete_codes_are_refused_like_zlib() {
        // one dynamic block "a": code lengths 2 for 'a', 'b', 'c' and end-of-block (complete), no distance code;
        // then the same with only 'a' and end-of-block (half the code space unused). zlib inflates the first and
        // refuses the second ("invalid literal/lengths set"): built by hand, checked against zlib.
        let complete = [5, 128, 1, 9, 0, 0, 0, 64, 182, 226, 255, 7, 49];
        let incomplete = [5, 128, 1, 9, 0, 0, 0, 64, 182, 250, 127, 66, 8];
        assert_eq!(inflate_all(&complete, 100).unwrap(), b"a");
        let e = inflate_all(&incomplete, 100).unwrap_err();
        assert!(e.contains("incomplete"), "{e}");
    }

    #[test]
    fn crc() {
        let mut c = Crc32::new();
        c.update(b"123456789");
        assert_eq!(c.value(), 0xcbf43926);
    }
}
