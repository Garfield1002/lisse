//! Reading tar, tar.gz and zip archives into an index of their entries, and opening an entry's bytes as a bounded
//! stream. Std only. Every name is checked (never absolute, never `..`, no control characters or backslashes);
//! every size is capped before anything is allocated or decompressed.

use crate::inflate::{Crc32, GzRead, Inflater};
use std::collections::BTreeMap;
use std::io::{self, Read, Seek, SeekFrom};

pub const ENTRIES_MAX: usize = 200_000; // entries an archive may have
pub const HEADER_MAX: u64 = 1 << 20; // bytes of tar long-name / pax headers before one entry
pub const CD_MAX: u64 = 16 << 20; // bytes of a zip's central directory
pub const MEMBER_MAX: u64 = 1 << 30; // bytes one member may decompress to
pub const TGZ_MAX: u64 = 4 << 30; // bytes a tar.gz may decompress to in all
pub const NAME_BYTES: usize = 4096;
pub const DEPTH_MAX: usize = 128;
pub const DEFLATE_RATIO: u64 = 1032; // deflate can't expand more than this (258 bytes from 2 bits: ~1032:1)

pub trait Src: Read + Seek {}
impl<T: Read + Seek> Src for T {}

/// A relative name made canonical: `.` and empty parts dropped, never absolute or `..`, no NUL, control character
/// or backslash, at most DEPTH_MAX parts and NAME_BYTES bytes. "" is the archive's root.
pub fn inner_name(name: &str) -> Result<String, String> {
    if name.len() > NAME_BYTES {
        return Err("a name longer than 4096 bytes".into());
    }
    if name.chars().any(|c| (c as u32) < 0x20 || c == '\u{7f}' || c == '\\') {
        return Err("a control character or a backslash in its name".into());
    }
    if name.starts_with('/') {
        return Err("an absolute name".into());
    }
    let mut parts = vec![];
    for p in name.split('/') {
        match p {
            "" | "." => {}
            ".." => return Err("a `..` in its name".into()),
            p => parts.push(p),
        }
    }
    if parts.len() > DEPTH_MAX {
        return Err("more than 128 parts in its name".into());
    }
    Ok(parts.join("/"))
}

#[derive(Clone, Debug)]
pub enum Data {
    None,
    Tar { off: u64, size: u64 },
    Zip { lho: u64, csize: u64, usize: u64, method: u16, crc: u32 },
    HardLink(String),
}

#[derive(Clone, Debug)]
pub struct Node {
    pub kind: &'static str, // file dir link other
    pub size: Option<u64>,
    pub mtime: Result<f64, String>,
    pub data: Data,
    pub refused: Option<String>, // listed, but its bytes can't be read (why)
}

#[derive(Clone, Debug)]
pub struct Raw {
    pub name: String,
    pub kind: &'static str,
    pub size: u64,
    pub refused: Option<String>,
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Fmt {
    Tar,
    TarGz,
    Zip,
}

impl Fmt {
    pub fn name(self) -> &'static str {
        match self {
            Fmt::Tar => "tar",
            Fmt::TarGz => "tar.gz",
            Fmt::Zip => "zip",
        }
    }
}

pub struct Index {
    pub fmt: Fmt,
    pub nodes: BTreeMap<String, Node>,
    pub raw: Vec<Raw>,
}

fn dir_node(mtime: Result<f64, String>) -> Node {
    Node { kind: "dir", size: None, mtime, data: Data::None, refused: None }
}

impl Index {
    fn new(fmt: Fmt) -> Index {
        let mut nodes = BTreeMap::new();
        nodes.insert(String::new(), dir_node(Err("the archive's root".into())));
        Index { fmt, nodes, raw: vec![] }
    }

    /// Add an entry (name as found in the archive). A refused name is only recorded in `raw`.
    fn add(&mut self, name: &str, node: Node) -> Result<(), String> {
        if self.raw.len() >= ENTRIES_MAX {
            return Err(format!("more than {ENTRIES_MAX} entries"));
        }
        let mut raw = Raw { name: name.to_string(), kind: node.kind, size: node.size.unwrap_or(0),
                            refused: node.refused.clone() };
        if let Err(why) = self.place(name, node) {
            raw.refused = Some(why);
        }
        self.raw.push(raw);
        Ok(())
    }

    fn place(&mut self, name: &str, node: Node) -> Result<(), String> {
        let path = inner_name(name)?;
        if path.is_empty() {
            return if node.kind == "dir" { Ok(()) } else { Err("an empty name".into()) };
        }
        // every ancestor is a folder (made implicitly when the archive doesn't list it)
        let parts: Vec<&str> = path.split('/').collect();
        for i in 1..parts.len() {
            let anc = parts[..i].join("/");
            match self.nodes.get(&anc) {
                Some(n) if n.kind != "dir" => return Err(format!("below {anc}, which isn't a folder")),
                Some(_) => {}
                None => {
                    self.nodes.insert(anc, dir_node(Err("not recorded in the archive".into())));
                }
            }
        }
        match self.nodes.get(&path) {
            Some(n) if n.kind == "dir" && node.kind != "dir" => Err("a folder of that name is in the archive".into()),
            Some(n) if n.kind != "dir" && node.kind == "dir" => Err("a file of that name is in the archive".into()),
            _ => {
                self.nodes.insert(path, node); // a later entry of the same name replaces an earlier one (tar's rule)
                Ok(())
            }
        }
    }

    /// The direct children of a folder, sorted by name.
    pub fn children(&self, dir: &str) -> Vec<(String, &Node)> {
        let prefix = if dir.is_empty() { String::new() } else { format!("{dir}/") };
        self.nodes
            .range(prefix.clone()..)
            .take_while(|(k, _)| k.starts_with(&prefix))
            .filter(|(k, _)| !k.is_empty() && k.len() > prefix.len() && !k[prefix.len()..].contains('/'))
            .map(|(k, n)| (k[prefix.len()..].to_string(), n))
            .collect()
    }
}

// --------------------------------------------------------------------------------------------------- sniffing

pub fn sniff(src: &mut dyn Src) -> Result<Fmt, String> {
    let mut head = [0u8; 512];
    src.seek(SeekFrom::Start(0)).map_err(|e| e.to_string())?;
    let n = read_full(src, &mut head).map_err(|e| e.to_string())?;
    src.seek(SeekFrom::Start(0)).map_err(|e| e.to_string())?;
    if n >= 4 && (&head[..4] == b"PK\x03\x04" || &head[..4] == b"PK\x05\x06") {
        return Ok(Fmt::Zip);
    }
    if n >= 2 && head[0] == 0x1f && head[1] == 0x8b {
        return Ok(Fmt::TarGz);
    }
    if n == 512 && (tar_checksum_ok(&head) || head.iter().all(|&b| b == 0)) {
        return Ok(Fmt::Tar);
    }
    if n == 0 {
        return Err("an empty file, not an archive".into());
    }
    Err("not an archive this provider reads (tar, tar.gz, zip)".into())
}

fn read_full(r: &mut dyn Read, buf: &mut [u8]) -> io::Result<usize> {
    let mut n = 0;
    while n < buf.len() {
        match r.read(&mut buf[n..]) {
            Ok(0) => break,
            Ok(k) => n += k,
            Err(e) if e.kind() == io::ErrorKind::Interrupted => {}
            Err(e) => return Err(e),
        }
    }
    Ok(n)
}

pub fn index(src: &mut dyn Src) -> Result<Index, String> {
    let fmt = sniff(src)?;
    let len = src.seek(SeekFrom::End(0)).map_err(|e| e.to_string())?;
    src.seek(SeekFrom::Start(0)).map_err(|e| e.to_string())?;
    match fmt {
        Fmt::Tar => {
            let mut idx = Index::new(fmt);
            tar_scan(&mut SeekRead { s: src, pos: 0 }, Some(len), &mut idx)?;
            Ok(idx)
        }
        Fmt::TarGz => {
            let mut idx = Index::new(fmt);
            let mut g = GzRead::new(&mut *src, TGZ_MAX)?;
            {
                let mut r = PlainRead { r: &mut g, pos: 0 };
                tar_scan(&mut r, None, &mut idx)?;
            }
            // the rest of the gzip stream (the tar's padding), so its CRC is checked: a damaged tar.gz is refused
            io::copy(&mut g, &mut io::sink()).map_err(|e| format!("damaged gzip data: {e}"))?;
            Ok(idx)
        }
        Fmt::Zip => zip_index(src, len),
    }
}

// --------------------------------------------------------------------------------------------------------- tar

trait TarIn {
    fn read_exact_n(&mut self, buf: &mut [u8]) -> Result<usize, String>;
    fn skip(&mut self, n: u64) -> Result<(), String>;
    fn pos(&self) -> u64;
}

struct SeekRead<'a> {
    s: &'a mut dyn Src,
    pos: u64,
}

impl TarIn for SeekRead<'_> {
    fn read_exact_n(&mut self, buf: &mut [u8]) -> Result<usize, String> {
        let n = read_full(self.s, buf).map_err(|e| e.to_string())?;
        self.pos += n as u64;
        Ok(n)
    }
    fn skip(&mut self, n: u64) -> Result<(), String> {
        self.pos += n;
        self.s.seek(SeekFrom::Start(self.pos)).map_err(|e| e.to_string())?;
        Ok(())
    }
    fn pos(&self) -> u64 {
        self.pos
    }
}

struct PlainRead<'a> {
    r: &'a mut dyn Read,
    pos: u64,
}

impl TarIn for PlainRead<'_> {
    fn read_exact_n(&mut self, buf: &mut [u8]) -> Result<usize, String> {
        let n = read_full(self.r, buf).map_err(|e| format!("damaged data: {e}"))?;
        self.pos += n as u64;
        Ok(n)
    }
    fn skip(&mut self, n: u64) -> Result<(), String> {
        let k = io::copy(&mut (&mut self.r).take(n), &mut io::sink()).map_err(|e| format!("damaged data: {e}"))?;
        self.pos += k;
        if k < n {
            return Err("the archive ends inside an entry".into());
        }
        Ok(())
    }
    fn pos(&self) -> u64 {
        self.pos
    }
}

fn octal(field: &[u8]) -> Result<u64, String> {
    if field.first().map_or(false, |b| b & 0x80 != 0) {
        // GNU base-256: big-endian, the first byte's top bit a marker (0xff: negative, refused)
        if field[0] == 0xff {
            return Err("a negative number in a tar header".into());
        }
        let mut v: u64 = (field[0] & 0x7f) as u64;
        for &b in &field[1..] {
            v = v.checked_mul(256).and_then(|v| v.checked_add(b as u64)).ok_or("a number too large in a tar header")?;
        }
        return Ok(v);
    }
    let s: Vec<u8> = field.iter().copied().take_while(|&b| b != 0).collect();
    let t = std::str::from_utf8(&s).map_err(|_| "a bad number in a tar header")?.trim();
    if t.is_empty() {
        return Ok(0);
    }
    u64::from_str_radix(t, 8).map_err(|_| "a bad number in a tar header".to_string())
}

fn tar_checksum_ok(h: &[u8]) -> bool {
    let stored = match octal(&h[148..156]) {
        Ok(v) => v,
        Err(_) => return false,
    };
    let sum: u64 = h.iter().enumerate().map(|(i, &b)| if (148..156).contains(&i) { 32 } else { b as u64 }).sum();
    let ssum: i64 =
        h.iter().enumerate().map(|(i, &b)| if (148..156).contains(&i) { 32 } else { b as i8 as i64 }).sum();
    stored == sum || stored as i64 == ssum
}

fn cstr(b: &[u8]) -> &[u8] {
    &b[..b.iter().position(|&c| c == 0).unwrap_or(b.len())]
}

fn utf8(b: &[u8]) -> Result<String, String> {
    String::from_utf8(b.to_vec()).map_err(|_| "a name that isn't UTF-8".to_string())
}

fn shown(b: &[u8]) -> String {
    String::from_utf8_lossy(b).into_owned()
}

fn pax(data: &[u8]) -> Result<Vec<(String, Vec<u8>)>, String> {
    let mut out = vec![];
    let mut i = 0;
    while i < data.len() {
        let sp = data[i..].iter().position(|&b| b == b' ').ok_or("a damaged pax header")? + i;
        let n: usize = std::str::from_utf8(&data[i..sp]).ok().and_then(|s| s.parse().ok()).ok_or("a damaged pax header")?;
        if n == 0 || i + n > data.len() || data[i + n - 1] != b'\n' || sp + 1 >= i + n {
            return Err("a damaged pax header".into());
        }
        let rec = &data[sp + 1..i + n - 1];
        let eq = rec.iter().position(|&b| b == b'=').ok_or("a damaged pax header")?;
        out.push((shown(&rec[..eq]), rec[eq + 1..].to_vec()));
        i += n;
    }
    Ok(out)
}

fn tar_scan(r: &mut dyn TarIn, len: Option<u64>, idx: &mut Index) -> Result<(), String> {
    let mut long_name: Option<Vec<u8>> = None;
    let mut long_link: Option<Vec<u8>> = None;
    let mut pax_kv: Vec<(String, Vec<u8>)> = vec![];
    let mut meta_bytes: u64 = 0;
    let mut h = [0u8; 512];
    loop {
        let at = r.pos();
        let n = r.read_exact_n(&mut h)?;
        if n == 0 {
            return Ok(()); // no end-of-archive blocks: tolerated (as tar itself does)
        }
        if n < 512 {
            return Err("the archive ends inside a header".into());
        }
        if h.iter().all(|&b| b == 0) {
            return Ok(());
        }
        if !tar_checksum_ok(&h) {
            return Err(format!("a damaged tar header at byte {at}"));
        }
        let typ = h[156];
        let mut size = octal(&h[124..136])?;
        let data_off = r.pos();
        if matches!(typ, b'L' | b'K' | b'x' | b'g') {
            meta_bytes += size;
            if meta_bytes > HEADER_MAX {
                return Err("more than 1 MiB of long-name or pax headers for one entry".into());
            }
            let mut buf = vec![0u8; size as usize];
            if r.read_exact_n(&mut buf)? < buf.len() {
                return Err("the archive ends inside a header".into());
            }
            r.skip((512 - size % 512) % 512)?;
            match typ {
                b'L' => long_name = Some(cstr(&buf).to_vec()),
                b'K' => long_link = Some(cstr(&buf).to_vec()),
                b'x' => pax_kv = pax(&buf)?,
                _ => {} // global pax headers: not applied
            }
            continue;
        }
        let ustar = &h[257..263] == b"ustar\0";
        let mut name = cstr(&h[0..100]).to_vec();
        if ustar && h[345] != 0 {
            let mut p = cstr(&h[345..500]).to_vec();
            p.push(b'/');
            p.extend(name);
            name = p;
        }
        let mut link = cstr(&h[157..257]).to_vec();
        let mut mtime: Result<f64, String> = octal(&h[136..148]).map(|v| v as f64);
        if let Some(n) = long_name.take() {
            name = n;
        }
        if let Some(l) = long_link.take() {
            link = l;
        }
        for (k, v) in pax_kv.drain(..) {
            match k.as_str() {
                "path" => name = v,
                "linkpath" => link = v,
                "size" => {
                    size = std::str::from_utf8(&v).ok().and_then(|s| s.parse().ok()).ok_or("a bad pax size")?;
                }
                "mtime" => {
                    mtime = std::str::from_utf8(&v).ok().and_then(|s| s.parse::<f64>().ok())
                        .filter(|f| f.is_finite()).ok_or_else(|| "a bad pax mtime".to_string());
                }
                _ => {}
            }
        }
        meta_bytes = 0;
        let kind = match typ {
            b'0' | 0 | b'7' => "file",
            b'5' => "dir",
            b'1' | b'2' => "link",
            _ => "other",
        };
        let skip = if kind == "dir" || typ == b'1' || typ == b'2' { 0 } else { size };
        if let Some(l) = len {
            if data_off + skip > l {
                return Err("the archive ends inside an entry (truncated)".into());
            }
        }
        let shown_name = shown(&name);
        let node = match utf8(&name) {
            Err(why) => {
                idx.raw.push(Raw { name: shown_name, kind, size, refused: Some(why) });
                r.skip((skip + 511) / 512 * 512)?;
                continue;
            }
            Ok(_) => {
                let (data, refused) = match (kind, typ) {
                    ("file", _) => (Data::Tar { off: data_off, size }, None),
                    (_, b'1') => match utf8(&link).and_then(|l| inner_name(&l)) {
                        Ok(t) => (Data::HardLink(t), None),
                        Err(why) => (Data::None, Some(format!("a hard link to a refused name: {why}"))),
                    },
                    (_, b'2') => (Data::None, Some("a symbolic link: not followed".into())),
                    ("other", _) => (Data::None, Some("not a file, folder or link".into())),
                    _ => (Data::None, None),
                };
                Node { kind, size: if kind == "file" { Some(size) } else { None }, mtime, data, refused }
            }
        };
        idx.add(&shown_name, node)?;
        r.skip((skip + 511) / 512 * 512)?;
    }
}

// --------------------------------------------------------------------------------------------------------- zip

fn u16le(b: &[u8], i: usize) -> u16 {
    u16::from_le_bytes([b[i], b[i + 1]])
}
fn u32le(b: &[u8], i: usize) -> u32 {
    u32::from_le_bytes([b[i], b[i + 1], b[i + 2], b[i + 3]])
}

fn zip_index(src: &mut dyn Src, len: u64) -> Result<Index, String> {
    let tail_len = len.min(22 + 65535);
    let mut tail = vec![0u8; tail_len as usize];
    src.seek(SeekFrom::Start(len - tail_len)).map_err(|e| e.to_string())?;
    read_full(src, &mut tail).map_err(|e| e.to_string())?;
    let e = (0..=tail.len().saturating_sub(22)).rev()
        .find(|&i| &tail[i..i + 4] == b"PK\x05\x06" && i + 22 + u16le(&tail, i + 20) as usize == tail.len())
        .ok_or("no zip end record (damaged, or not a zip)")?;
    let eocd = &tail[e..];
    let eocd_pos = len - tail_len + e as u64;
    let (disk, cd_disk) = (u16le(eocd, 4), u16le(eocd, 6));
    let (n_disk, n_total) = (u16le(eocd, 8), u16le(eocd, 10));
    let (cd_size, cd_off) = (u32le(eocd, 12) as u64, u32le(eocd, 16) as u64);
    if n_total == 0xffff || cd_size == 0xffff_ffff || cd_off == 0xffff_ffff {
        return Err("a zip64 archive (not supported)".into());
    }
    if disk != 0 || cd_disk != 0 || n_disk != n_total {
        return Err("a multi-disk zip (not supported)".into());
    }
    if cd_size > CD_MAX {
        return Err("a zip central directory over 16 MiB".into());
    }
    if cd_off + cd_size > eocd_pos {
        return Err("a damaged zip (its directory overlaps its end record)".into());
    }
    // data before the archive (a self-extracting zip): offsets are shifted by it
    let shift = eocd_pos - (cd_off + cd_size);
    let mut cd = vec![0u8; cd_size as usize];
    src.seek(SeekFrom::Start(cd_off + shift)).map_err(|e| e.to_string())?;
    if read_full(src, &mut cd).map_err(|e| e.to_string())? < cd.len() {
        return Err("a damaged zip (short central directory)".into());
    }
    let mut idx = Index::new(Fmt::Zip);
    let mut spans: Vec<(u64, u64, String)> = vec![]; // (local header, end of its data, name): overlaps refused
    let mut i = 0usize;
    while i < cd.len() {
        if i + 46 > cd.len() || &cd[i..i + 4] != b"PK\x01\x02" {
            return Err("a damaged zip central directory".into());
        }
        let flags = u16le(&cd, i + 8);
        let method = u16le(&cd, i + 10);
        let (dtime, ddate) = (u16le(&cd, i + 12), u16le(&cd, i + 14));
        let crc = u32le(&cd, i + 16);
        let csize = u32le(&cd, i + 20) as u64;
        let usize = u32le(&cd, i + 24) as u64;
        let (nl, xl, cl) = (u16le(&cd, i + 28) as usize, u16le(&cd, i + 30) as usize, u16le(&cd, i + 32) as usize);
        let lho = u32le(&cd, i + 42) as u64 + shift;
        let end = i + 46 + nl + xl + cl;
        if end > cd.len() {
            return Err("a damaged zip central directory".into());
        }
        let name_b = &cd[i + 46..i + 46 + nl];
        let extra = &cd[i + 46 + nl..i + 46 + nl + xl];
        i = end;
        let shown_name = shown(name_b);
        let is_dir = name_b.ends_with(b"/");
        let kind = if is_dir { "dir" } else { "file" };
        let mut mtime: Result<f64, String> = Err(format!(
            "a zip's DOS time has no time zone ({:04}-{:02}-{:02} {:02}:{:02})",
            1980 + (ddate >> 9), (ddate >> 5) & 15, ddate & 31, dtime >> 11, (dtime >> 5) & 63));
        let mut j = 0;
        while j + 4 <= extra.len() {
            let (id, n) = (u16le(extra, j), u16le(extra, j + 2) as usize);
            if id == 0x5455 && n >= 5 && j + 4 + n <= extra.len() && extra[j + 4] & 1 != 0 {
                mtime = Ok(u32le(extra, j + 5) as f64);
            }
            if id == 0x0001 {
                return Err("a zip64 archive (not supported)".into());
            }
            j += 4 + n;
        }
        if utf8(name_b).is_err() {
            idx.raw.push(Raw { name: shown_name, kind, size: usize, refused: Some("a name that isn't UTF-8".into()) });
            continue;
        }
        let refused = if is_dir {
            None
        } else if flags & 1 != 0 {
            Some("encrypted".to_string())
        } else if method != 0 && method != 8 {
            Some(format!("compression method {method} (only stored and deflate are read)"))
        } else if method == 0 && csize != usize {
            Some("stored, but its sizes differ (damaged)".to_string())
        } else if method == 8 && usize > csize.saturating_mul(DEFLATE_RATIO) + 1024 {
            Some(format!("claims {usize} bytes from {csize}: more than deflate can produce"))
        } else if usize > MEMBER_MAX {
            Some(format!("{usize} bytes once decompressed: over the {MEMBER_MAX}-byte limit"))
        } else {
            None
        };
        if !is_dir {
            spans.push((lho, lho + 30 + nl as u64 + csize, shown_name.clone()));
        }
        if lho + 30 + nl as u64 + csize > cd_off + shift {
            return Err(format!("a damaged zip: {shown_name}'s data runs into the directory"));
        }
        let data = if is_dir { Data::None } else { Data::Zip { lho, csize, usize, method, crc } };
        idx.add(&shown_name, Node { kind, size: if is_dir { None } else { Some(usize) }, mtime, data, refused })?;
    }
    // entries whose data overlap (the overlapping-file zip bomb: many entries, one deflate stream) are refused
    spans.sort();
    for w in spans.windows(2) {
        if w[1].0 < w[0].1 {
            return Err(format!("entries {} and {} share data (an overlapping zip: a bomb?)", w[0].2, w[1].2));
        }
    }
    Ok(idx)
}

// ------------------------------------------------------------------------------------------------- open bytes

/// A member's bytes, a chunk at a time. `next()` gives Ok(None) at the end; a failure (damaged data, a size lie)
/// is an Err.
pub enum Opened<S: Src> {
    Plain { src: S, left: u64 },
    Gz { g: GzRead<S>, left: u64 },
    Deflate { inf: Inflater<io::Take<S>>, crc: Crc32, want: u32, usize: u64 },
    Stored { src: io::Take<S>, crc: Crc32, want: u32, left: u64 },
}

pub const CHUNK: usize = 1 << 16;

impl<S: Src> Opened<S> {
    pub fn next(&mut self) -> Result<Option<Vec<u8>>, String> {
        match self {
            Opened::Plain { src, left } => take_chunk(src, left, "the archive ends inside the entry"),
            Opened::Gz { g, left } => take_chunk(g, left, "the archive ends inside the entry"),
            Opened::Stored { src, crc, want, left } => {
                let r = take_chunk(src, left, "the zip ends inside the entry")?;
                match &r {
                    Some(c) => crc.update(c),
                    None if crc.value() != *want => return Err("CRC mismatch: damaged data".into()),
                    None => {}
                }
                Ok(r)
            }
            Opened::Deflate { inf, crc, want, usize } => match inf.chunk(CHUNK)? {
                Some(c) => {
                    crc.update(&c);
                    Ok(Some(c))
                }
                None => {
                    if inf.total() != *usize {
                        return Err(format!("decompressed to {} bytes, its header says {}", inf.total(), usize));
                    }
                    if crc.value() != *want {
                        return Err("CRC mismatch: damaged data".into());
                    }
                    Ok(None)
                }
            },
        }
    }
}

fn take_chunk(r: &mut dyn Read, left: &mut u64, short: &str) -> Result<Option<Vec<u8>>, String> {
    if *left == 0 {
        return Ok(None);
    }
    let n = (*left).min(CHUNK as u64) as usize;
    let mut buf = vec![0u8; n];
    let k = read_full(r, &mut buf).map_err(|e| format!("damaged data: {e}"))?;
    if k < n {
        return Err(short.into());
    }
    *left -= n as u64;
    Ok(Some(buf))
}

/// Open a member's bytes. `fresh` gives a new source positioned anywhere (it is seeked).
pub fn open<S: Src>(idx: &Index, node: &Node, mut src: S) -> Result<Opened<S>, String> {
    if let Some(why) = &node.refused {
        return Err(format!("can't be read: {why}"));
    }
    match (&node.data, idx.fmt) {
        (Data::Tar { off, size }, Fmt::Tar) => {
            src.seek(SeekFrom::Start(*off)).map_err(|e| e.to_string())?;
            Ok(Opened::Plain { src, left: *size })
        }
        (Data::Tar { off, size }, Fmt::TarGz) => {
            src.seek(SeekFrom::Start(0)).map_err(|e| e.to_string())?;
            let mut g = GzRead::new(src, TGZ_MAX)?;
            let k = io::copy(&mut (&mut g).take(*off), &mut io::sink()).map_err(|e| format!("damaged data: {e}"))?;
            if k < *off {
                return Err("the archive ends before the entry".into());
            }
            Ok(Opened::Gz { g, left: *size })
        }
        (Data::Zip { lho, csize, usize, method, crc }, _) => {
            let mut h = [0u8; 30];
            src.seek(SeekFrom::Start(*lho)).map_err(|e| e.to_string())?;
            if read_full(&mut src, &mut h).map_err(|e| e.to_string())? < 30 || &h[..4] != b"PK\x03\x04" {
                return Err("a damaged zip (no local header)".into());
            }
            let skip = 30 + u16le(&h, 26) as u64 + u16le(&h, 28) as u64;
            src.seek(SeekFrom::Start(*lho + skip)).map_err(|e| e.to_string())?;
            let body = src.take(*csize);
            if *method == 0 {
                Ok(Opened::Stored { src: body, crc: Crc32::new(), want: *crc, left: *usize })
            } else {
                Ok(Opened::Deflate { inf: Inflater::new(body, *usize), crc: Crc32::new(), want: *crc, usize: *usize })
            }
        }
        (Data::HardLink(_), _) => Err("a hard link (resolved by the caller)".into()),
        _ => Err("not a file".into()),
    }
}
