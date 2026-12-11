//! cu-archive: tar, tar.gz and zip archives as a Lisse provider (coreutils/PLAN.md). Std only.
//!
//! Resource type `Member`: `<archive path>!<inner path>`, both canonical (the archive path absolute and lexical, no
//! `..`, no `!`; the inner path relative, no `..`, `.` and empty parts dropped; `<path>!` is the archive's root).
//! Listable, Openable, Readable, Stat. Every member actually read is logged on stderr (`open <id>`), so a host can
//! check what was touched.
//!
//! The composability experiments (findings/archive.md):
//! * `decode_list({data})` / `decode_open({data, path})`: an archive given as Bytes (a whole archive collected
//!   from another provider's stream by a Lisse adapter), no resource involved.
//! * `decode_stream({source})`: a Reader as an argument (the protocol can't carry one).
//! * Staging: `Member` `@NAME!` is an archive held in this process's memory, written through
//!   `cu.content:Writable` (`create({of: @NAME!})`), so `cp(any Openable, ref("Member", "@x!"))` brings an archive
//!   from any provider here, and every consumer then works on `@x!...` (findings/archive.md).
//! * `--files`: also implements `cu.tree:Listable` for fs's `File` type (an archive file
//!   listed as a folder), the open-world route.

mod formats;
mod inflate;

use formats::{Data, Index, Node, Src};
use lisse_provider::{Ctx, Effect, EffectError, Item, Json, Out, Provider, Sink};
use std::cell::RefCell;
use std::collections::HashMap;
use std::fs::File;
use std::io::Cursor;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::rc::Rc;

const GET_MAX: u64 = 1 << 20; // Readable.get: small things only
const BYTES_MAX: usize = 64 << 20; // decode_*: an archive given as Bytes
const CACHE: usize = 8; // archives whose index is kept

#[cfg(any(target_arch = "aarch64", target_arch = "arm"))]
const O_NOFOLLOW: i32 = 0o100000;
#[cfg(not(any(target_arch = "aarch64", target_arch = "arm")))]
const O_NOFOLLOW: i32 = 0o400000;
const O_NONBLOCK: i32 = 0o4000;

fn err(code: &str, m: &str) -> EffectError {
    EffectError::new(code, m)
}

/// The canonical archive path: absolute, `.` and empty parts dropped, never `..`, `!`, NUL or a control character.
fn archive_path(p: &str) -> Option<String> {
    if let Some(n) = p.strip_prefix('@') {
        let b = n.as_bytes();
        let ok = !b.is_empty() && b.len() <= 64 && b[0].is_ascii_alphanumeric()
            && b.iter().all(|&c| c.is_ascii_alphanumeric() || b"._-".contains(&c));
        return if ok { Some(p.to_string()) } else { None };
    }
    if !p.starts_with('/') || p.len() > 4096 || p.chars().any(|c| (c as u32) < 0x20 || c == '!' || c == '\u{7f}') {
        return None;
    }
    let mut parts = vec![];
    for x in p.split('/') {
        match x {
            "" | "." => {}
            ".." => return None,
            x => parts.push(x),
        }
    }
    if parts.is_empty() {
        return None;
    }
    Some(format!("/{}", parts.join("/")))
}

fn canon_member(id: &str) -> Option<String> {
    let (a, inner) = id.split_once('!')?;
    Some(format!("{}!{}", archive_path(a)?, formats::inner_name(inner).ok()?))
}

fn split(id: &str) -> Result<(String, String), EffectError> {
    let c = canon_member(id).ok_or_else(|| err("arg", "not a member reference"))?;
    let (a, i) = c.split_once('!').unwrap();
    Ok((a.to_string(), i.to_string()))
}

fn known(v: Json) -> Json {
    Json::obj(&[("$tag", Json::str("known")), ("value", v)])
}
fn unknown(why: &str) -> Json {
    Json::obj(&[("$tag", Json::str("unknown")), ("value", Json::str(why))])
}

type Key = (u64, u64, u64, i64, i64, i64);

const STAGED_MAX: usize = 64 << 20; // bytes one staged archive may hold
const STAGED_TOTAL: usize = 256 << 20; // bytes all staged archives may hold
const STAGED_COUNT: usize = 16;

/// Where an archive's bytes are: a local file (reopened through /proc/self/fd: same inode, its own offset), or a
/// staged archive in memory.
#[derive(Clone)]
enum Backing {
    File(Rc<File>),
    Mem(Shared),
}

impl Backing {
    fn fresh(&self) -> Result<Box<dyn Src>, EffectError> {
        match self {
            Backing::File(f) => {
                use std::os::unix::io::AsRawFd;
                let g = File::open(format!("/proc/self/fd/{}", f.as_raw_fd()))
                    .map_err(|e| err("failed", &format!("reopening the archive: {e}")))?;
                Ok(Box::new(g))
            }
            Backing::Mem(m) => Ok(Box::new(Cursor::new(m.clone()))),
        }
    }
}

#[derive(Default)]
struct Archives {
    cache: HashMap<String, (Key, Rc<Index>)>,
    staged: HashMap<String, (Shared, Option<Rc<Index>>)>,
}

impl Archives {
    /// An archive's bytes and index. A file: a regular file, its last component never a link, its index cached while
    /// its identity, size and times are unchanged. `@NAME`: a staged archive.
    fn open(&mut self, path: &str) -> Result<(Backing, Rc<Index>, Option<f64>), EffectError> {
        if path.starts_with('@') {
            let (data, idx) = self.staged.get_mut(path)
                .ok_or_else(|| err("not_found", &format!("{path}: nothing staged under that name")))?;
            if idx.is_none() {
                let i = formats::index(&mut Cursor::new(data.clone())).map_err(|e| err("failed", &format!("{path}: {e}")))?;
                *idx = Some(Rc::new(i));
            }
            return Ok((Backing::Mem(data.clone()), idx.clone().unwrap(), None));
        }
        let lst = std::fs::symlink_metadata(path).map_err(|e| match e.kind() {
            std::io::ErrorKind::NotFound => err("not_found", &format!("{path}: no such archive")),
            _ => err("failed", &format!("{path}: {e}")),
        })?;
        if !lst.file_type().is_file() {
            return Err(err("failed", &format!("{path}: not a regular file (a link is not followed)")));
        }
        let f = std::fs::OpenOptions::new().read(true).custom_flags(O_NOFOLLOW | O_NONBLOCK).open(path)
            .map_err(|e| err("failed", &format!("{path}: {e}")))?;
        let m = f.metadata().map_err(|e| err("failed", &e.to_string()))?;
        if m.dev() != lst.dev() || m.ino() != lst.ino() || !m.file_type().is_file() {
            return Err(err("failed", &format!("{path}: changed while opened")));
        }
        let key: Key = (m.dev(), m.ino(), m.size(), m.mtime(), m.mtime_nsec(), m.ctime_nsec());
        let mtime = m.mtime() as f64 + m.mtime_nsec() as f64 / 1e9;
        let f = Rc::new(f);
        if let Some((k, idx)) = self.cache.get(path) {
            if *k == key {
                return Ok((Backing::File(f), idx.clone(), Some(mtime)));
            }
        }
        let idx = Rc::new(formats::index(&mut &*f).map_err(|e| err("failed", &format!("{path}: {e}")))?);
        if self.cache.len() >= CACHE {
            self.cache.clear();
        }
        self.cache.insert(path.to_string(), (key, idx.clone()));
        Ok((Backing::File(f), idx, Some(mtime)))
    }
}

/// A writer into the staging area: the bytes are kept here until close, then replace `@NAME` whole.
struct Stage {
    name: String,
    buf: Vec<u8>,
    st: Rc<RefCell<Archives>>,
}

impl Sink for Stage {
    fn write(&mut self, item: Item) -> Result<(), EffectError> {
        match item {
            Item::Bytes(b) => {
                if self.buf.len() + b.len() > STAGED_MAX {
                    return Err(err("failed", &format!("{}: over {STAGED_MAX} bytes", self.name)));
                }
                self.buf.extend_from_slice(&b);
                Ok(())
            }
            Item::Value(_) => Err(err("arg", "an archive is written as Bytes")),
        }
    }
    fn finish(self: Box<Self>) -> Result<(), EffectError> {
        let mut st = self.st.borrow_mut();
        st.staged.remove(&self.name);
        let total: usize = st.staged.values().map(|(d, _)| d.0.len()).sum();
        if total + self.buf.len() > STAGED_TOTAL || st.staged.len() >= STAGED_COUNT {
            return Err(err("failed", "the staging area is full"));
        }
        eprintln!("staged {} ({} bytes)", self.name, self.buf.len());
        st.staged.insert(self.name.clone(), (Shared(Rc::new(self.buf)), None));
        Ok(())
    }
}

/// The node at `inner` (hard links resolved to the file they name, within the archive).
fn node<'a>(idx: &'a Index, inner: &str, what: &str) -> Result<&'a Node, EffectError> {
    let mut n = idx.nodes.get(inner).ok_or_else(|| err("not_found", &format!("{what}: no such member")))?;
    for _ in 0..8 {
        match &n.data {
            Data::HardLink(t) => {
                n = idx.nodes.get(t).filter(|t| t.kind == "file")
                    .ok_or_else(|| err("failed", &format!("{what}: a hard link to a missing file")))?;
            }
            _ => return Ok(n),
        }
    }
    Err(err("failed", &format!("{what}: a chain of hard links")))
}

fn stat_json(n: &Node, name: &str, root_mtime: Option<f64>) -> Json {
    let size = match n.size {
        Some(s) => known(Json::Num(s as f64)),
        None => unknown(if n.kind == "dir" { "a folder" } else { "not a file" }),
    };
    let modified = match (&n.mtime, root_mtime) {
        (_, Some(t)) => known(Json::Num(t)),
        (Ok(t), _) => known(Json::Num(*t)),
        (Err(why), _) => unknown(why),
    };
    Json::obj(&[("kind", Json::str(n.kind)), ("size", size), ("modified", modified), ("name", Json::str(name))])
}

fn children(idx: &Index, archive: &str, inner: &str, what: &str) -> Result<Json, EffectError> {
    let n = idx.nodes.get(inner).ok_or_else(|| err("not_found", &format!("{what}: no such member")))?;
    if n.kind != "dir" {
        return Err(err("failed", &format!("{what}: not a folder")));
    }
    let out = idx.children(inner).into_iter().map(|(name, c)| {
        let full = if inner.is_empty() { name.clone() } else { format!("{inner}/{name}") };
        Json::obj(&[("ref", Json::reference("Member", &format!("{archive}!{full}"))), ("name", Json::Str(name)),
                    ("kind", Json::str(c.kind))])
    });
    Ok(Json::Arr(out.collect()))
}

/// A member's bytes as a provider stream. A failure found while reading (damaged data, a zip member whose size or
/// CRC is wrong: found at its end) is that read's fault.
fn stream(idx: &Index, n: &Node, src: Box<dyn Src>, what: &str) -> Result<Out, EffectError> {
    let mut o = formats::open(idx, n, src).map_err(|e| err("failed", &format!("{what}: {e}")))?;
    let what = what.to_string();
    let mut done = false;
    Ok(Out::Reader(Box::new(std::iter::from_fn(move || {
        if done {
            return None;
        }
        match o.next() {
            Ok(Some(c)) => Some(Ok(Item::Bytes(c))),
            Ok(None) => {
                done = true;
                None
            }
            Err(e) => {
                done = true;
                Some(Err(err("failed", &format!("{what}: {e}"))))
            }
        }
    }))))
}

fn read_all<S: Src>(idx: &Index, n: &Node, src: S, max: u64, what: &str) -> Result<Vec<u8>, EffectError> {
    if n.size.map_or(false, |s| s > max) {
        return Err(err("failed", &format!("{what}: over {max} bytes (open it as a stream)")));
    }
    let mut o = formats::open(idx, n, src).map_err(|e| err("failed", &format!("{what}: {e}")))?;
    let mut out = vec![];
    while let Some(c) = o.next().map_err(|e| err("failed", &format!("{what}: {e}")))? {
        out.extend(c);
        if out.len() as u64 > max {
            return Err(err("failed", &format!("{what}: over {max} bytes")));
        }
    }
    Ok(out)
}

/// An argument that is Bytes (`{"$bytes": base64}` on the wire: the Rust SDK has no Bytes value).
fn bytes_arg(args: &Json, key: &str) -> Result<Vec<u8>, EffectError> {
    let s = args.get(key)?.get("$bytes").and_then(|b| b.as_str())
        .map_err(|_| err("arg", &format!("{key} is Bytes")))?;
    if s.len() / 4 * 3 > BYTES_MAX {
        return Err(err("failed", &format!("{key}: over {BYTES_MAX} bytes")));
    }
    lisse_provider::base64_decode(s).ok_or_else(|| err("arg", &format!("{key}: malformed base64")))
}

#[derive(Clone)]
struct Shared(Rc<Vec<u8>>);
impl AsRef<[u8]> for Shared {
    fn as_ref(&self) -> &[u8] {
        &self.0
    }
}

fn entries_json(idx: &Index) -> Json {
    let es = idx.raw.iter().map(|r| {
        Json::obj(&[("name", Json::Str(r.name.clone())), ("kind", Json::str(r.kind)), ("size", Json::Num(r.size as f64)),
                    ("refused", match &r.refused {
                        Some(w) => Json::obj(&[("$tag", Json::str("some")), ("value", Json::Str(w.clone()))]),
                        None => Json::obj(&[("$tag", Json::str("none"))]),
                    })])
    });
    Json::obj(&[("format", Json::str(idx.fmt.name())), ("entries", Json::Arr(es.collect()))])
}

fn main() {
    let files = std::env::args().any(|a| a == "--files");
    let mut p = Provider::new("org.lisse.coreutils.archive", "archive", "0.1");
    p.resource_type("Member", Some(canon_member));
    let st = Rc::new(RefCell::new(Archives::default()));

    let s = st.clone();
    p.effect(
        Effect::new("list", "{of: Ref<Member>}", "List<{ref: Any, name: Str, kind: Str}>").action("tree.read")
            .target("of").doc("A folder's members (the archive's root: `PATH!`), sorted by name."),
        move |_ctx, args| {
            let id = args.get("of")?.ref_id()?.to_string();
            let (a, inner) = split(&id)?;
            let (_, idx, _) = s.borrow_mut().open(&a)?;
            eprintln!("list {id}");
            Ok(Out::Value(children(&idx, &a, &inner, &id)?))
        },
    );

    let s = st.clone();
    p.effect(
        Effect::new("stat", "{of: Ref<Member>}", "{kind: Str, size: Known<Int>, modified: Known<Num>, name: Str}")
            .action("entry.read").target("of").doc("What a member is (size: as the archive records it)."),
        move |_ctx, args| {
            let id = args.get("of")?.ref_id()?.to_string();
            let (a, inner) = split(&id)?;
            let (_, idx, mtime) = s.borrow_mut().open(&a)?;
            let mtime = if inner.is_empty() { mtime } else { None };
            let n = idx.nodes.get(&inner).ok_or_else(|| err("not_found", &format!("{id}: no such member")))?;
            let name = if inner.is_empty() { a.rsplit('/').next().unwrap_or("") } else { inner.rsplit('/').next().unwrap() };
            Ok(Out::Value(stat_json(n, name, mtime)))
        },
    );

    let s = st.clone();
    p.effect(
        Effect::new("open", "{of: Ref<Member>}", "Any").action("content.read").target("of")
            .doc("A file member's bytes, as a stream of Bytes chunks (checked: size, CRC)."),
        move |_ctx, args| {
            let id = args.get("of")?.ref_id()?.to_string();
            let (a, inner) = split(&id)?;
            let (b, idx, _) = s.borrow_mut().open(&a)?;
            let n = node(&idx, &inner, &id)?.clone();
            eprintln!("open {id}");
            stream(&idx, &n, b.fresh()?, &id)
        },
    );

    let s = st.clone();
    p.effect(
        Effect::new("get", "{of: Ref<Member>}", "Str").action("content.read").target("of")
            .doc("A small file member's text (UTF-8, at most 1 MiB)."),
        move |_ctx, args| {
            let id = args.get("of")?.ref_id()?.to_string();
            let (a, inner) = split(&id)?;
            let (b, idx, _) = s.borrow_mut().open(&a)?;
            let n = node(&idx, &inner, &id)?.clone();
            eprintln!("open {id}");
            let data = read_all(&idx, &n, b.fresh()?, GET_MAX, &id)?;
            String::from_utf8(data).map(|t| Out::Value(Json::Str(t)))
                .map_err(|_| err("failed", &format!("{id}: not UTF-8 text")))
        },
    );

    let s = st.clone();
    p.effect(
        Effect::new("entries", "{of: Ref<Member>}",
                    "{format: Str, entries: List<{name: Str, kind: Str, size: Int, refused: Option<Str>}>}")
            .action("tree.read").target("of")
            .doc("Every entry as the archive records it (of: its root), with why a refused one isn't a member."),
        move |_ctx, args| {
            let id = args.get("of")?.ref_id()?.to_string();
            let (a, inner) = split(&id)?;
            if !inner.is_empty() {
                return Err(err("arg", "entries: of is an archive's root (PATH!)"));
            }
            let (_, idx, _) = s.borrow_mut().open(&a)?;
            Ok(Out::Value(entries_json(&idx)))
        },
    );

    let s = st.clone();
    p.effect(
        Effect::new("create", "{of: Ref<Member>}", "Any").action("content.write").target("of")
            .doc("Stage an archive: a writer of its bytes (of: `@NAME!`, at most 64 MiB), kept in this process's \
                  memory until it exits; replaced whole when the writer is closed. Archive files are read-only."),
        move |_ctx, args| {
            let id = args.get("of")?.ref_id()?.to_string();
            let (a, inner) = split(&id)?;
            if !a.starts_with('@') || !inner.is_empty() {
                return Err(err("failed", &format!("{id}: only a staged archive's root (@NAME!) can be written")));
            }
            Ok(Out::Writer(Box::new(Stage { name: a, buf: vec![], st: s.clone() })))
        },
    );

    // ---- experiment 1: an archive given as Bytes (collected from any Openable by a Lisse adapter)
    p.effect(
        Effect::new("decode_list", "{data: Any}", "{format: Str, entries: List<{name: Str, kind: Str, size: Int, \
                     refused: Option<Str>}>}")
            .action("archive.decode.read").doc("The entries of an archive given as Bytes (at most 64 MiB)."),
        move |_ctx, args| {
            let data = bytes_arg(args, "data")?;
            let idx = formats::index(&mut Cursor::new(&data)).map_err(|e| err("failed", &e))?;
            Ok(Out::Value(entries_json(&idx)))
        },
    );
    p.effect(
        Effect::new("decode_open", "{data: Any, path: Str}", "Any").action("archive.decode.read")
            .doc("A file's bytes in an archive given as Bytes, as a stream of chunks."),
        move |_ctx, args| {
            let data = Shared(Rc::new(bytes_arg(args, "data")?));
            let path = args.get("path")?.as_str()?.to_string();
            let inner = formats::inner_name(&path).map_err(|e| err("arg", &e))?;
            let idx = formats::index(&mut Cursor::new(data.clone())).map_err(|e| err("failed", &e))?;
            let n = node(&idx, &inner, &path)?.clone();
            stream(&idx, &n, Box::new(Cursor::new(data)), &path)
        },
    );
    // ---- experiment 2: a stream as an argument (what does the host do with a Reader in the arguments?)
    p.effect(
        Effect::new("decode_stream", "{source: Any}", "Any").action("archive.decode.read")
            .doc("Experiment: an archive given as a Reader. The protocol can't carry one."),
        move |_ctx, args| {
            eprintln!("decode_stream got {}", args.to_string());
            Err(err("failed", "a stream can't be an argument to a process provider (received it as JSON)"))
        },
    );

    // ---- experiment 3: the open world: implement interfaces for fs's File type
    if files {
        let s = st.clone();
        p.effect(
            Effect::new("members", "{of: Ref<File>}", "List<{ref: Any, name: Str, kind: Str}>").action("tree.read")
                .target("of").doc("An archive file's top-level members (fs's File, read here directly)."),
            move |_ctx: &mut Ctx, args: &Json| {
                let id = args.get("of")?.ref_id()?.to_string();
                // fs canonicalized it; its rules aren't ours (a `!` is a legal file name): check again
                let a = archive_path(&id).filter(|c| *c == id)
                    .ok_or_else(|| err("failed", &format!("{id}: a path this provider can't name members under")))?;
                let (_, idx, _) = s.borrow_mut().open(&a)?;
                eprintln!("list {a}!");
                Ok(Out::Value(children(&idx, &a, "", &id)?))
            },
        );
        p.implements("File", "cu.tree:Listable", &[("list", "members")]);
    }

    p.implements("Member", "cu.tree:Listable", &[("list", "list")]);
    p.implements("Member", "cu.entry:Stat", &[("stat", "stat")]);
    p.implements("Member", "cu.content:Openable", &[("open", "open")]);
    p.implements("Member", "std.content:Readable", &[("get", "get")]);
    p.implements("Member", "cu.content:Writable", &[("create", "create")]);
    p.serve();
}
