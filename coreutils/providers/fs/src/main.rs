//! cu-fs: the file system as Lisse resources (coreutils/PLAN.md). Resource type `File`: an absolute path,
//! canonicalized lexically (no `..`, no I/O). A symbolic link is an indirection (spec/composition.md §1.4) the
//! provider follows itself, as a secondary access: when a path meets a link (an intermediate component, or the last
//! one for operations on content or children: get, open, open_at, create, list, hash, head, tail, du, find, grep,
//! mkdir_in's folder), it reads the link, computes the new path lexically (a relative target against the link's
//! folder, `..` dropping the part before it), and asks the host `allows(<the operation's action>, File(new path),
//! via: [the named target, each link followed in order])` before touching anything there; refused: fault `denied`
//! (saying a link led outside what is allowed, nothing about the target). More than 40 links: fault `limit`.
//! Operations on an entry itself (stat, info, readlink, remove, rename, chmod, ln, mkdir) act on a last component
//! that is a link, never its target. The path so decided is then opened one component at a time with O_NOFOLLOW
//! from the root (`walk`), so what an operation touches is exactly a path the policy decided on: a link swapped in
//! after the check is refused (fault `conflict`), never followed unchecked. Walks that reveal children (list, du,
//! find, grep, search) list a link as an entry of its own (kind "link"), never followed.
//!
//! Usage: `cu-fs [ROOT...]`: the roots `fs.search` (std.search:Searchable, a domain operation) looks under.
//! Every file whose content it opens, every folder it lists and every file it creates is logged on stderr ("open
//! PATH", "list PATH", "create PATH"), so a host can check what was touched.
//!
//! Linux only: it reaches entries through `/proc/self/fd/N/NAME` (the std library has no openat), and the O_*
//! flags below are Linux's.

use lisse_provider::{Authority, Ctx, Effect, EffectError, Item, Json, Out, Provider, Ref, ResourceType, Sink};
use std::fs::{self, File, OpenOptions};
use std::io::{self, BufRead, BufReader, Read, Seek, SeekFrom, Write};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt};
use std::os::unix::io::AsRawFd;
use std::time::UNIX_EPOCH;

mod sha256;

#[cfg(not(target_os = "linux"))]
compile_error!("cu-fs is Linux-only (/proc/self/fd and Linux's O_* flags)");

#[cfg(any(target_arch = "aarch64", target_arch = "arm"))]
mod flags {
    pub const O_DIRECTORY: i32 = 0o40000;
    pub const O_NOFOLLOW: i32 = 0o100000;
}
#[cfg(not(any(target_arch = "aarch64", target_arch = "arm")))]
mod flags {
    pub const O_DIRECTORY: i32 = 0o200000;
    pub const O_NOFOLLOW: i32 = 0o400000;
}
use flags::*;
const O_PATH: i32 = 0o10000000;
const O_NONBLOCK: i32 = 0o4000;

const CHUNK: usize = 64 << 10; // bytes per stream item
const TEXT_MAX: u64 = 16 << 20; // bytes `get`, `head` and `tail` give as text at most
const ENTRIES_MAX: usize = 100_000; // entries one listing gives (more: too_large, never a silent cut)
const VISIT_MAX: usize = 1_000_000; // entries a walk (find, du, grep, search) visits at most
const DEPTH_MAX: usize = 64; // folders deep a walk goes (each holds a descriptor)
const RESULTS_MAX: usize = 10_000; // matches find/grep give at most (more: complete is false)
const SEARCH_MAX: usize = 200; // results fs.search gives at most
const SNIFF: usize = 8000; // bytes looked at for a NUL: a file with one is binary (grep and search skip it)
const LINE_MAX: usize = 64 << 10; // bytes of a line grep looks at (the rest of a longer line is read, not kept)
const SEARCH_SCAN: u64 = 8 << 20; // bytes of a file fs.search reads for the query at most
const LINKS_MAX: usize = 40; // symbolic links one path follows at most (more: fault limit, as ELOOP)

// ------------------------------------------------------------------------------------------------------- paths

/// The canonical form of a File id: absolute, `.` and empty parts dropped, no `..` (refused: lexically it would
/// guess through links). Pure: no I/O. None refuses it.
fn canon(id: &str) -> Option<String> {
    if !id.starts_with('/') || id.len() > 4096 || id.contains('\0') {
        return None;
    }
    let mut parts = vec![];
    for p in id.split('/') {
        match p {
            "" | "." => {}
            ".." => return None,
            p if p.len() > 255 => return None,
            p => parts.push(p),
        }
    }
    Some(format!("/{}", parts.join("/")))
}

/// The folder holding canonical `path` (None for `/`).
fn file_parent(path: &str) -> Option<String> {
    let i = path.rfind('/')?;
    match (path, i) {
        ("/", _) => None,
        (_, 0) => Some("/".into()),
        _ => Some(path[..i].to_string()),
    }
}

fn err(code: &str, msg: &str) -> EffectError {
    EffectError::new(code, msg)
}

/// An OS error as a fault: missing → not_found, a link met with O_NOFOLLOW → conflict, the wrong kind → invalid,
/// anything else failed (saying which). Never a guess at what is there.
fn os_err(path: &str, e: &io::Error) -> EffectError {
    match e.raw_os_error() {
        Some(2) => err("not_found", &format!("{path}: no such file or folder")),
        Some(40) => err("conflict", &format!("{path}: a symbolic link: not followed")),
        Some(20) => err("invalid", &format!("{path}: a part of it is not a folder")),
        Some(21) => err("invalid", &format!("{path}: a folder")),
        Some(13) | Some(1) => err("failed", &format!("{path}: permission denied by the system")),
        _ => err("failed", &format!("{path}: {e}")),
    }
}

/// An open folder: an O_PATH descriptor reached without following any link, and its canonical path.
struct Dir {
    f: File,
    path: String,
}

impl Dir {
    /// The path of entry `name` inside this very folder (through its descriptor: a folder renamed or swapped for a
    /// link since it was opened changes nothing).
    fn at(&self, name: &str) -> String {
        format!("/proc/self/fd/{}/{}", self.f.as_raw_fd(), name)
    }
    fn me(&self) -> String {
        format!("/proc/self/fd/{}", self.f.as_raw_fd())
    }
    fn child(&self, name: &str) -> String {
        if self.path == "/" { format!("/{name}") } else { format!("{}/{name}", self.path) }
    }
    fn open(&self, name: &str) -> io::Result<Dir> {
        let f = OpenOptions::new().read(true).custom_flags(O_PATH | O_DIRECTORY | O_NOFOLLOW).open(self.at(name))?;
        Ok(Dir { f, path: self.child(name) })
    }
}

fn root() -> Result<Dir, EffectError> {
    let f = OpenOptions::new().read(true).custom_flags(O_PATH | O_DIRECTORY).open("/").map_err(|e| os_err("/", &e))?;
    Ok(Dir { f, path: "/".into() })
}

/// Why folder `comp` of `d` couldn't be opened (O_NOFOLLOW|O_DIRECTORY on a link is ELOOP or ENOTDIR: say which).
fn open_err(path: &str, d: &Dir, comp: &str, e: &io::Error) -> EffectError {
    let here = d.child(comp);
    match fs::symlink_metadata(d.at(comp)) {
        Ok(m) if m.file_type().is_symlink() => {
            err("conflict", &format!("{path}: {here} is a symbolic link: not followed"))
        }
        Ok(_) if e.raw_os_error() == Some(20) => err("invalid", &format!("{path}: {here} is not a folder")),
        _ => os_err(&here, e),
    }
}

/// Open canonical folder `path`, one component at a time, never following a link (a link on the way: conflict).
fn walk(path: &str) -> Result<Dir, EffectError> {
    let mut d = root()?;
    for comp in path.split('/').filter(|c| !c.is_empty()) {
        d = d.open(comp).map_err(|e| open_err(path, &d, comp, &e))?;
    }
    Ok(d)
}

/// Whether an operation follows a link that is its path's last component (it acts on what the path names: content,
/// children) or acts on that entry itself (stat, readlink, remove, rename...). Links on the way are always followed.
#[derive(Clone, Copy, PartialEq)]
enum Last {
    Follow,
    Entry,
}

/// `target` (a link's content) read from folder `base` (canonical), then the components `rest`, as a canonical path,
/// lexically: a relative target starts at `base`, `.` and empty parts are dropped, `..` drops the part before it
/// (never above `/`). None: too long to be a File id.
fn lexical(base: &str, target: &str, rest: &[&str]) -> Option<String> {
    let mut parts: Vec<&str> =
        if target.starts_with('/') { vec![] } else { base.split('/').filter(|c| !c.is_empty()).collect() };
    for c in target.split('/').chain(rest.iter().copied()) {
        match c {
            "" | "." => {}
            ".." => {
                parts.pop();
            }
            c => parts.push(c),
        }
    }
    canon(&format!("/{}", parts.join("/")))
}

/// The path an operation on `named` (canonical) acts on, the symbolic links on it followed (spec/composition.md
/// §1.4): each link met (on the way, or last with `Last::Follow`) is read, the path rewritten lexically, and the
/// host asked `allows(action, File(new path), via: [named, each link followed so far])` before anything there is
/// touched (refused: `denied`, saying nothing of the target). Each hop is asked, not only the last, so a link into
/// a refused place is never walked into (a `not_found` there would tell what exists). A missing entry ends the
/// resolution (the operation says not_found, or creates it). The path given is then opened by the operation with
/// O_NOFOLLOW at every step: a link swapped in after the check is a `conflict`, never followed unchecked.
fn resolve(ctx: &Ctx, action: &str, named: &str, last: Last) -> Result<String, EffectError> {
    let mut path = named.to_string();
    let mut via = vec![Ref::str("File", named)];
    'hop: loop {
        let comps: Vec<&str> = path.split('/').filter(|c| !c.is_empty()).collect();
        let mut d = root()?;
        for (i, comp) in comps.iter().enumerate() {
            let is_last = i + 1 == comps.len();
            if !is_last {
                match d.open(comp) {
                    Ok(next) => {
                        d = next;
                        continue;
                    }
                    Err(e) => match fs::symlink_metadata(d.at(comp)) {
                        Ok(m) if m.file_type().is_symlink() => {}
                        _ => return Err(open_err(&path, &d, comp, &e)),
                    },
                }
            } else if last == Last::Entry {
                break;
            } else {
                match fs::symlink_metadata(d.at(comp)) {
                    Ok(m) if m.file_type().is_symlink() => {}
                    Ok(_) => break,
                    Err(e) if e.raw_os_error() == Some(2) => break,
                    Err(e) => return Err(os_err(&d.child(comp), &e)),
                }
            }
            // a link: follow it, asking first
            let link = d.child(comp);
            if via.len() > LINKS_MAX {
                return Err(err("limit", &format!("{named}: more than {LINKS_MAX} symbolic links on its way (a loop?)")));
            }
            let target = match fs::read_link(d.at(comp)).map(|t| t.into_os_string().into_string()) {
                Ok(Ok(t)) => t,
                Ok(Err(_)) => return Err(err("unrepresentable", &format!("{link}: a link to a name that isn't UTF-8"))),
                Err(e) => return Err(os_err(&link, &e)),
            };
            let next = lexical(&d.path, &target, &comps[i + 1..])
                .ok_or_else(|| err("invalid", &format!("{named}: a symbolic link on it leads to a path too long")))?;
            via.push(Ref::str("File", &link));
            if !ctx.allows_ref(action, &Ref::str("File", &next), &via, &Authority::Caller) {
                return Err(err("denied", &format!("{named}: a symbolic link on it leads outside what is allowed \
                                                   ({action})")));
            }
            path = next;
            continue 'hop;
        }
        return Ok(path);
    }
}

/// (the folder holding canonical `path`, opened, and its last part). `/` has none.
fn parent(path: &str) -> Result<(Dir, String), EffectError> {
    let i = path.rfind('/').unwrap_or(0);
    let name = &path[i + 1..];
    if name.is_empty() {
        return Err(err("invalid", "/ is not an entry of a folder"));
    }
    let dir = if i == 0 { "/" } else { &path[..i] };
    Ok((walk(dir)?, name.to_string()))
}

fn lstat(d: &Dir, name: &str, path: &str) -> Result<fs::Metadata, EffectError> {
    fs::symlink_metadata(d.at(name)).map_err(|e| os_err(path, &e))
}

/// The entry `path` itself (lstat), `/` included.
fn lstat_path(path: &str) -> Result<fs::Metadata, EffectError> {
    if path == "/" {
        return root()?.f.metadata().map_err(|e| os_err("/", &e));
    }
    let (d, name) = parent(path)?;
    lstat(&d, &name, path)
}

fn kind(ft: fs::FileType) -> &'static str {
    if ft.is_dir() {
        "dir"
    } else if ft.is_file() {
        "file"
    } else if ft.is_symlink() {
        "link"
    } else {
        "other"
    }
}

fn mtime(m: &fs::Metadata) -> f64 {
    m.modified().ok().and_then(|t| t.duration_since(UNIX_EPOCH).ok()).map(|d| d.as_secs_f64()).unwrap_or(0.0)
}

/// The File reference an argument names, canonical (the host canonicalized it; checked again, cheaply).
fn file_arg(args: &Json, key: &str) -> Result<String, EffectError> {
    let r = args.get(key)?;
    if r.ref_type()? != "File" {
        return Err(err("arg", &format!("{key} is a File")));
    }
    canon(r.ref_id()?).ok_or_else(|| err("arg", "not a canonical path"))
}

/// The path of `name` in folder `dir`: name is one component (not empty, no "/", not "." or "..", no NUL).
fn child_path(dir: &str, name: &str) -> Result<String, EffectError> {
    if name.is_empty() || name == "." || name == ".." || name.contains('/') || name.contains('\0') || name.len() > 255 {
        return Err(err("arg", &format!("{name:?}: not a name (one component)")));
    }
    canon(&format!("{dir}/{name}")).ok_or_else(|| err("arg", "not a canonical path"))
}

fn log(what: &str, path: &str) {
    eprintln!("{what} {path}");
}

/// Regular file `path`, opened for reading: never through a link, never a fifo or a device (lstat'ed first, then
/// the descriptor checked to be that same file).
fn open_file(path: &str) -> Result<File, EffectError> {
    if path == "/" {
        return Err(err("invalid", "/: a folder"));
    }
    let (d, name) = parent(path)?;
    let m = lstat(&d, &name, path)?;
    if !m.file_type().is_file() {
        return Err(err("invalid", &format!("{path}: not a regular file (a {})", kind(m.file_type()))));
    }
    let f = OpenOptions::new().read(true).custom_flags(O_NOFOLLOW | O_NONBLOCK).open(d.at(&name))
        .map_err(|e| os_err(path, &e))?;
    let ft = f.metadata().map_err(|e| os_err(path, &e))?;
    if (ft.dev(), ft.ino()) != (m.dev(), m.ino()) || !ft.file_type().is_file() {
        return Err(err("conflict", &format!("{path}: changed while being opened: call it again")));
    }
    log("open", path);
    Ok(f)
}

/// An open folder's entries: (name, kind) in name order. A name that isn't UTF-8 can't be a File id: the listing
/// refuses (fault `unrepresentable`) rather than leave it out.
fn entries(d: &Dir) -> Result<Vec<(String, &'static str)>, EffectError> {
    log("list", &d.path);
    let mut out = vec![];
    for e in fs::read_dir(d.me()).map_err(|e| os_err(&d.path, &e))? {
        let e = e.map_err(|e| os_err(&d.path, &e))?;
        let name = e.file_name().into_string().map_err(|n| {
            err("unrepresentable", &format!("{}: holds a name that isn't UTF-8 ({}), which no File id can name",
                                             d.path, n.to_string_lossy()))
        })?;
        let ft = e.file_type().map_err(|e| os_err(&d.child(&name), &e))?;
        out.push((name, kind(ft)));
        if out.len() > ENTRIES_MAX {
            return Err(err("too_large", &format!("{}: more than {ENTRIES_MAX} entries", d.path)));
        }
    }
    out.sort();
    Ok(out)
}

fn text(data: Vec<u8>, path: &str) -> Result<Json, EffectError> {
    String::from_utf8(data).map(Json::Str)
        .map_err(|_| err("invalid", &format!("{path}: not UTF-8 text (open it as a stream of Bytes)")))
}

fn umask() -> u32 {
    fs::read_to_string("/proc/self/status").ok()
        .and_then(|s| s.lines().find(|l| l.starts_with("Umask:")).map(|l| l[6..].trim().to_string()))
        .and_then(|m| u32::from_str_radix(&m, 8).ok())
        .unwrap_or(0o022)
}

fn skip(path: &str, why: &str) -> Json {
    Json::obj(&[("ref", Json::reference("File", path)), ("why", Json::str(why))])
}

// --------------------------------------------------------------------------------------------------- streams

/// A file's bytes, CHUNK at a time; a read error is that read's fault (never an early end).
struct Chunks {
    f: File,
    path: String,
}

impl Iterator for Chunks {
    type Item = Result<Item, EffectError>;
    fn next(&mut self) -> Option<Self::Item> {
        let mut buf = vec![0u8; CHUNK];
        loop {
            match self.f.read(&mut buf) {
                Ok(0) => return None,
                Ok(n) => {
                    buf.truncate(n);
                    return Some(Ok(Item::Bytes(buf)));
                }
                Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
                Err(e) => return Some(Err(os_err(&self.path, &e))),
            }
        }
    }
}

/// A file being written: into a private temporary file of the same folder (reached through the folder's
/// descriptor), given the old file's permissions and renamed in place when the program closes the stream, so
/// readers see all of it or none of it. Abandoned (aborted, dropped, a write failed): the temporary file goes.
struct Replace {
    dir: Dir,
    name: String,
    path: String,
    tmp: Option<String>,
    file: Option<File>,
    mode: u32,
    existed: bool, // a file was there: the journal says "changed", else "created"
}

impl Sink for Replace {
    fn write(&mut self, item: Item) -> Result<(), EffectError> {
        let data = match item {
            Item::Bytes(b) => b,
            Item::Value(Json::Str(s)) => s.into_bytes(),
            Item::Value(_) => return Err(err("type", "a file is written as Bytes or Str items")),
        };
        self.file.as_mut().unwrap().write_all(&data).map_err(|e| os_err(&self.path, &e))
    }
    fn finish(mut self: Box<Self>) -> Result<(), EffectError> {
        let f = self.file.take().unwrap();
        let tmp = self.tmp.clone().unwrap();
        f.set_permissions(fs::Permissions::from_mode(self.mode)).map_err(|e| os_err(&self.path, &e))?;
        keep_user_xattrs(&self.dir.at(&self.name), &f);
        f.sync_all().map_err(|e| os_err(&self.path, &e))?;
        drop(f);
        // what is there now: a folder or a link put there since create is a conflict, never replaced (a link
        // swapped in after this check is replaced as a name, never written through: rename doesn't follow)
        match fs::symlink_metadata(self.dir.at(&self.name)) {
            Ok(m) if !m.file_type().is_file() => {
                return Err(err("conflict", &format!("{}: is now a {}: not replaced", self.path, kind(m.file_type()))))
            }
            _ => {}
        }
        fs::rename(self.dir.at(&tmp), self.dir.at(&self.name)).map_err(|e| os_err(&self.path, &e))?;
        self.tmp = None;
        journal::record(if self.existed { "changed" } else { "created" }, &self.path, None);
        Ok(())
    }
}

/// The old file's extended attributes in the `user.` namespace (tags, ratings, comments: what desktop file managers
/// keep there, e.g. `user.xdg.tags`), copied onto its replacement, so replacing a file's content keeps them as
/// writing in place would. Best effort: an old file that isn't a regular file, or a file system without xattrs, keeps
/// nothing; other namespaces (security., trusted., system.) are not the user's to carry over.
#[cfg(target_os = "linux")]
fn keep_user_xattrs(old: &str, new: &File) {
    use std::os::raw::{c_char, c_int, c_void};
    extern "C" {
        fn flistxattr(fd: c_int, list: *mut c_char, size: usize) -> isize;
        fn fgetxattr(fd: c_int, name: *const c_char, value: *mut c_void, size: usize) -> isize;
        fn fsetxattr(fd: c_int, name: *const c_char, value: *const c_void, size: usize, flags: c_int) -> c_int;
    }
    let src = match OpenOptions::new().read(true).custom_flags(O_NOFOLLOW).open(old) {
        Ok(f) if f.metadata().map(|m| m.file_type().is_file()).unwrap_or(false) => f,
        _ => return,
    };
    let (sfd, dfd) = (src.as_raw_fd(), new.as_raw_fd());
    let mut names = vec![0u8; 65536];
    let n = unsafe { flistxattr(sfd, names.as_mut_ptr() as *mut c_char, names.len()) };
    if n <= 0 {
        return;
    }
    let mut value = vec![0u8; 65536];
    for name in names[..n as usize].split(|&b| b == 0).filter(|x| x.starts_with(b"user.")) {
        let mut cname = name.to_vec();
        cname.push(0);
        let len = unsafe { fgetxattr(sfd, cname.as_ptr() as *const c_char, value.as_mut_ptr() as *mut c_void, value.len()) };
        if len >= 0 {
            unsafe { fsetxattr(dfd, cname.as_ptr() as *const c_char, value.as_ptr() as *const c_void, len as usize, 0) };
        }
    }
}
#[cfg(not(target_os = "linux"))]
fn keep_user_xattrs(_old: &str, _new: &File) {}

impl Drop for Replace {
    fn drop(&mut self) {
        if let Some(t) = self.tmp.take() {
            let _ = fs::remove_file(self.dir.at(&t));
        }
    }
}

fn create(path: &str) -> Result<Replace, EffectError> {
    let (dir, name) = parent(path)?;
    let mut existed = false;
    let mode = match fs::symlink_metadata(dir.at(&name)) {
        // the old file's permissions, but never its setuid/setgid bits: new content isn't what they were given to
        Ok(m) if m.file_type().is_file() => {
            existed = true;
            m.permissions().mode() & 0o1777
        }
        Ok(m) => {
            return Err(err("conflict", &format!("{path}: a {} is there: not replaced (a link is never written \
                                                 through: remove it first)", kind(m.file_type()))))
        }
        Err(e) if e.raw_os_error() == Some(2) => 0o666 & !umask(),
        Err(e) => return Err(os_err(path, &e)),
    };
    use std::sync::atomic::{AtomicU64, Ordering};
    static N: AtomicU64 = AtomicU64::new(0);
    let nanos = std::time::SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.subsec_nanos()).unwrap_or(0);
    let tmp = format!(".cu-fs-{}-{}-{nanos:x}.tmp", std::process::id(), N.fetch_add(1, Ordering::Relaxed));
    let file = OpenOptions::new().write(true).create_new(true).mode(0o600).custom_flags(O_NOFOLLOW)
        .open(dir.at(&tmp)).map_err(|e| os_err(path, &e))?;
    log("create", path);
    Ok(Replace { dir, name, path: path.to_string(), tmp: Some(tmp), file: Some(file), mode, existed })
}

// ------------------------------------------------------------------------------------------------------ walks

/// A depth-first walk under folder `top` (which the caller may list), in name order, that asks before it touches.
/// When a folder is listed, the context is asked at once, in one exchange each (`allows_each`), whether it allows
/// `entry_action` on its entries (if given: `visit` is told, and does nothing with a refused one) and `tree.read` on
/// its subfolders (a refused one is never listed: it is in `skipped`). `visit(dir, name, path, kind, allowed)` then
/// says: Go on (into it, for a folder), Skip it, or Stop the walk. Links are entries, never followed. Bounded by
/// VISIT_MAX entries and DEPTH_MAX levels: what it didn't look at is in `skipped`, never silently.
struct Walk {
    skipped: Vec<Json>,
    stopped: bool,
}

enum Step {
    Go,
    Skip,
    Stop,
}

type Visit<'a> = dyn FnMut(&Dir, &str, &str, &'static str, bool) -> Result<Step, EffectError> + 'a;

struct Entry {
    name: String,
    kind: &'static str,
    allowed: bool,  // entry_action on it
    listable: bool, // tree.read on it (a folder)
}

/// A listed folder's entries, with the context's answers (two exchanges at most, whatever their number).
fn admitted(ctx: &Ctx, d: &Dir, entry_action: Option<&str>, descend: bool) -> Result<Vec<Entry>, EffectError> {
    let es = entries(d)?;
    let paths: Vec<String> = es.iter().map(|(n, _)| d.child(n)).collect();
    let allowed = match entry_action {
        Some(a) => ctx.allows_each(a, "File", &paths),
        None => vec![true; es.len()],
    };
    let dirs: Vec<String> = if descend {
        es.iter().filter(|(_, k)| *k == "dir").map(|(n, _)| d.child(n)).collect()
    } else {
        vec![]
    };
    let mut listable = ctx.allows_each("tree.read", "File", &dirs).into_iter();
    Ok(es.into_iter().zip(allowed).map(|((name, kind), allowed)| {
        let listable = descend && kind == "dir" && listable.next().unwrap_or(false);
        Entry { name, kind, allowed, listable }
    }).collect())
}

fn walk_tree(ctx: &Ctx, top: &str, max_depth: usize, entry_action: Option<&str>, visit: &mut Visit)
    -> Result<Walk, EffectError> {
    let mut w = Walk { skipped: vec![], stopped: false };
    let d = walk(top)?;
    let es = admitted(ctx, &d, entry_action, max_depth > 1)?;
    let mut stack: Vec<(Dir, Vec<Entry>, usize)> = vec![(d, es, 0)];
    let mut visited = 0usize;
    while let Some((_, es, i)) = stack.last_mut() {
        if *i >= es.len() {
            stack.pop();
            continue;
        }
        let e = &es[*i];
        let (name, k, allowed, listable) = (e.name.clone(), e.kind, e.allowed, e.listable);
        *i += 1;
        let depth = stack.len(); // the depth of this entry below top (1: top's own entries)
        let d = &stack.last().unwrap().0;
        let p = d.child(&name);
        visited += 1;
        if visited > VISIT_MAX {
            w.skipped.push(skip(&p, &format!("stopped: more than {VISIT_MAX} entries visited")));
            w.stopped = true;
            break;
        }
        match visit(d, &name, &p, k, allowed)? {
            Step::Go => {}
            Step::Skip => continue,
            Step::Stop => {
                w.stopped = true;
                break;
            }
        }
        if k != "dir" || depth >= max_depth {
            continue;
        }
        if depth >= DEPTH_MAX {
            w.skipped.push(skip(&p, "too deep"));
            continue;
        }
        if !listable {
            w.skipped.push(skip(&p, "refused by the policy"));
            continue;
        }
        let sub = match d.open(&name) {
            Ok(s) => s,
            Err(e) => {
                w.skipped.push(skip(&p, &os_err(&p, &e).message));
                continue;
            }
        };
        match admitted(ctx, &sub, entry_action, depth + 1 < max_depth) {
            Ok(es) => stack.push((sub, es, 0)),
            Err(e) => w.skipped.push(skip(&p, &e.message)),
        }
    }
    Ok(w)
}

/// `*` and `?` over a name (the classic two-pointer match: linear-ish, no backtracking blow-up).
fn glob(pat: &str, name: &str) -> bool {
    let (p, n): (Vec<char>, Vec<char>) = (pat.chars().collect(), name.chars().collect());
    let (mut i, mut j, mut star, mut mark) = (0, 0, None, 0);
    while j < n.len() {
        if i < p.len() && (p[i] == '?' || p[i] == n[j]) {
            i += 1;
            j += 1;
        } else if i < p.len() && p[i] == '*' {
            star = Some(i);
            mark = j;
            i += 1;
        } else if let Some(s) = star {
            i = s + 1;
            mark += 1;
            j = mark;
        } else {
            return false;
        }
    }
    p[i..].iter().all(|&c| c == '*')
}

/// What grep found in one file.
struct Grepped {
    lines: Vec<(usize, String)>, // (line number, line)
    long: bool,                  // a line over LINE_MAX: only its first LINE_MAX bytes were looked at
    cut: bool,                   // stopped after `scan` bytes
}

/// Lines of regular file `path` holding `needle` (literal), at most `want`, reading at most `scan` bytes (None:
/// all). None for a binary file (a NUL in its first SNIFF bytes). Memory is bounded: a line is kept up to LINE_MAX
/// bytes, the rest of it read and dropped (a match past that is missed: `long` says so).
fn grep_file(path: &str, needle: &str, want: usize, scan: Option<u64>) -> Result<Option<Grepped>, EffectError> {
    let f = open_file(path)?;
    let mut r = BufReader::with_capacity(CHUNK, f);
    let head = r.fill_buf().map_err(|e| os_err(path, &e))?;
    if head[..head.len().min(SNIFF)].contains(&0) {
        return Ok(None);
    }
    let mut g = Grepped { lines: vec![], long: false, cut: false };
    let (mut line, mut rest) = (vec![], vec![]);
    let (mut no, mut read) = (0usize, 0u64);
    while g.lines.len() < want {
        if scan.map_or(false, |s| read >= s) {
            g.cut = true;
            break;
        }
        line.clear();
        let n = (&mut r).take(LINE_MAX as u64).read_until(b'\n', &mut line).map_err(|e| os_err(path, &e))?;
        if n == 0 {
            break;
        }
        read += n as u64;
        if n == LINE_MAX && !line.ends_with(b"\n") {
            // an over-long line: the rest of it read a chunk at a time, never kept
            loop {
                rest.clear();
                let k = (&mut r).take(CHUNK as u64).read_until(b'\n', &mut rest).map_err(|e| os_err(path, &e))?;
                read += k as u64;
                if k == 0 || rest.ends_with(b"\n") || scan.map_or(false, |s| read >= s) {
                    break;
                }
            }
            g.long = true;
        }
        no += 1;
        let l = String::from_utf8_lossy(&line);
        if l.contains(needle) {
            g.lines.push((no, l.trim_end_matches(['\n', '\r']).chars().take(500).collect()));
        }
    }
    Ok(Some(g))
}

fn known_num(n: f64) -> Json {
    Json::tagged("known", Some(Json::Num(n)))
}

fn unknown(why: &str) -> Json {
    Json::tagged("unknown", Some(Json::str(why)))
}

// -------------------------------------------------------------------------------------------------- operations

/// Make this process not dumpable (Linux, best effort): its /proc/PID/environ, mem, maps... become readable by root
/// only, so a program of the same user (one cu-proc runs, a file cu-fs reads) can't read this provider's environment
/// (findings/env.md 2). Reset by execve: the programs a provider starts are dumpable again. Also: no core dumps, no
/// ptrace attach (gdb, strace -p) without CAP_SYS_PTRACE.
#[cfg(target_os = "linux")]
fn not_dumpable() {
    extern "C" {
        fn prctl(option: i32, ...) -> i32;
    }
    const PR_SET_DUMPABLE: i32 = 4;
    unsafe { prctl(PR_SET_DUMPABLE, 0u64, 0u64, 0u64, 0u64) };
}
#[cfg(not(target_os = "linux"))]
fn not_dumpable() {}

/// std.change:Journal (coreutils/lib/interfaces.lis): the changes this process made, in a bounded ring kept in memory,
/// read with a cursor "<epoch>:<n>" (n: events recorded since the start; epoch: a name for this run, so a cursor of an
/// earlier run is answered complete false). Recorded after each change succeeded, with the path changed (a link
/// followed by create: its target, the path actually written). Changes made by other programs are not seen.
mod journal {
    use super::{file_parent, Dir, Json};
    use std::collections::VecDeque;
    use std::sync::{Mutex, OnceLock};

    pub const KEPT: usize = 10_000; // events kept (older cursors: complete false)
    const DESCENDANTS_MAX: usize = 10_000; // a moved folder's entries listed for their own events (more: lose())

    struct Journal {
        epoch: String,
        events: VecDeque<Json>,
        n: u64,    // events ever recorded
        lost: u64, // cursors before this can't be answered (a move too big to list)
    }

    fn get() -> &'static Mutex<Journal> {
        static J: OnceLock<Mutex<Journal>> = OnceLock::new();
        J.get_or_init(|| {
            let nanos = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_nanos()).unwrap_or(0);
            Mutex::new(Journal { epoch: format!("{:x}-{:x}", nanos, std::process::id()), events: VecDeque::new(),
                                 n: 0, lost: 0 })
        })
    }

    fn file(path: &str) -> Json {
        Json::reference("File", path)
    }

    fn push(e: Json) {
        let mut j = get().lock().unwrap();
        if j.events.len() == KEPT {
            j.events.pop_front();
        }
        j.events.push_back(e);
        j.n += 1;
    }

    /// One change: kind created | changed | deleted (to: None) or moved (path -> to).
    pub fn record(kind: &str, path: &str, to: Option<&str>) {
        let mut e = vec![("kind", Json::str(kind)), ("ref", file(path))];
        if let Some(p) = file_parent(path) {
            e.push(("parent", file(&p)));
        }
        if let Some(t) = to {
            e.push(("to", file(t)));
            if let Some(p) = file_parent(t) {
                e.push(("to_parent", file(&p)));
            }
        }
        push(Json::obj(&e));
    }

    /// `from` was renamed `to`: its event, then one per entry inside a folder (listed where it is now, silently:
    /// nothing is logged or given to the caller, the events go to observers). Too many to list: the journal is
    /// marked lossy instead (observers resync).
    pub fn moved(from: &str, to: &str, is_dir: bool) {
        record("moved", from, Some(to));
        if !is_dir {
            return;
        }
        let mut rels = vec![];
        let ok = match super::walk(to) {
            Ok(d) => inside(&d, "", &mut rels, 0),
            Err(_) => false,
        };
        if !ok {
            let mut j = get().lock().unwrap();
            j.lost = j.n;
            return;
        }
        for rel in rels {
            record("moved", &format!("{from}{rel}"), Some(&format!("{to}{rel}")));
        }
    }

    /// The entries under folder d as "/a", "/a/b"... (parents first); false when there are too many or a folder
    /// can't be read.
    fn inside(d: &Dir, rel: &str, out: &mut Vec<String>, depth: usize) -> bool {
        if depth > super::DEPTH_MAX {
            return false;
        }
        let rd = match std::fs::read_dir(d.me()) {
            Ok(r) => r,
            Err(_) => return false,
        };
        let mut names = vec![];
        for e in rd {
            let Ok(e) = e else { return false };
            let Ok(name) = e.file_name().into_string() else { return false };
            let dir = e.file_type().map(|t| t.is_dir()).unwrap_or(false);
            names.push((name, dir));
        }
        names.sort();
        for (name, dir) in names {
            let r = format!("{rel}/{name}");
            out.push(r.clone());
            if out.len() > DESCENDANTS_MAX {
                return false;
            }
            if dir {
                match d.open(&name) {
                    Ok(sub) => {
                        if !inside(&sub, &r, out, depth + 1) {
                            return false;
                        }
                    }
                    Err(_) => return false,
                }
            }
        }
        true
    }

    /// changes({since}): the events after `since` and the current cursor ("" starts following).
    pub fn changes(since: &str) -> Json {
        let j = get().lock().unwrap();
        let now = format!("{}:{}", j.epoch, j.n);
        let answer = |complete: bool, events: Vec<Json>| {
            Json::obj(&[("journal", Json::str("org.lisse.coreutils.fs")), ("cursor", Json::Str(now.clone())),
                        ("complete", Json::Bool(complete)), ("events", Json::Arr(events))])
        };
        if since.is_empty() {
            return answer(true, vec![]);
        }
        let k = match since.rsplit_once(':') {
            Some((e, n)) if e == j.epoch => n.parse::<u64>().ok(),
            _ => None,
        };
        let oldest = j.n - j.events.len() as u64;
        match k {
            Some(k) if k <= j.n && k >= oldest && k >= j.lost => {
                answer(true, j.events.iter().skip((k - oldest) as usize).cloned().collect())
            }
            _ => answer(false, vec![]),
        }
    }
}

fn main() {
    not_dumpable();
    let roots: Vec<String> = std::env::args().skip(1)
        .map(|r| canon(&r).unwrap_or_else(|| panic!("{r}: a root is an absolute path, without ..")))
        .collect();
    let mut p = Provider::new("org.lisse.coreutils.fs", "fs", "0.1");
    // the parent of a path is its folder (pure, lexical: spec/composition.md §1.3), so `auth.under(ref("File",
    // "/x"))` decides everything under /x, a link's target included
    p.resource(ResourceType::new("File")
        .canonicalize(|id: &Json| canon(id.as_str().ok()?).map(Json::Str))
        .parent(|id: &Json| file_parent(id.as_str().ok()?).map(|d| Ref::str("File", &d))));

    p.effect(
        Effect::new("stat", "{of: Ref<File>}", "{kind: Str, size: Known<Int>, modified: Known<Num>, name: Str}")
            .action("entry.read").readonly().target("of").doc("What the entry is (cu.entry:Stat; a link is a link, never followed)."),
        |ctx, a| {
            let path = resolve(ctx, "entry.read", &file_arg(a, "of")?, Last::Entry)?;
            let m = lstat_path(&path)?;
            let k = kind(m.file_type());
            let size = match k {
                "file" | "link" => known_num(m.len() as f64),
                "dir" => unknown("a folder's size is its entries' (fs.du)"),
                _ => unknown("not a file"),
            };
            let name = path.rsplit('/').next().filter(|n| !n.is_empty()).unwrap_or("/");
            Ok(Out::Value(Json::obj(&[
                ("kind", Json::str(k)),
                ("size", size),
                ("modified", known_num(mtime(&m))),
                ("name", Json::str(name)),
            ])))
        },
    );

    p.effect(
        Effect::new("info", "{of: Ref<File>}",
                    "{kind: Str, size: Int, modified: Num, mode: Int, links: Int, inode: Int, target: Option<Str>}")
            .action("entry.read").readonly().target("of").doc("An entry's lstat, with a link's target as written."),
        |ctx, a| {
            let path = resolve(ctx, "entry.read", &file_arg(a, "of")?, Last::Entry)?;
            let m = lstat_path(&path)?;
            let target = if m.file_type().is_symlink() {
                let (d, name) = parent(&path)?;
                match fs::read_link(d.at(&name)).map(|t| t.into_os_string().into_string()) {
                    Ok(Ok(t)) => Json::tagged("some", Some(Json::Str(t))),
                    Ok(Err(_)) => return Err(err("unrepresentable", &format!("{path}: a link to a name that isn't UTF-8"))),
                    Err(e) => return Err(os_err(&path, &e)),
                }
            } else {
                Json::tagged("none", None)
            };
            Ok(Out::Value(Json::obj(&[
                ("kind", Json::str(kind(m.file_type()))),
                ("size", Json::Num(m.len() as f64)),
                ("modified", Json::Num(mtime(&m))),
                ("mode", Json::Num((m.mode() & 0o7777) as f64)),
                ("links", Json::Num(m.nlink() as f64)),
                ("inode", Json::Num(m.ino() as f64)),
                ("target", target),
            ])))
        },
    );

    p.effect(
        Effect::new("list", "{of: Ref<File>}", "List<{ref: Ref<File>, name: Str, kind: Str}>")
            .action("tree.read").readonly().target("of").doc("A folder's entries, in name order (cu.tree:Listable; links as links). Through a link, the \
                  entries are named where they are."),
        |ctx, a| {
            let path = resolve(ctx, "tree.read", &file_arg(a, "of")?, Last::Follow)?;
            let d = walk(&path)?;
            let out = entries(&d)?.into_iter().map(|(n, k)| {
                Json::obj(&[("ref", Json::reference("File", &d.child(&n))), ("name", Json::str(&n)),
                            ("kind", Json::str(k))])
            });
            Ok(Out::Value(Json::Arr(out.collect())))
        },
    );

    p.effect(
        Effect::new("get", "{of: Ref<File>}", "Str").action("content.read").readonly().target("of")
            .doc("A regular file's content as text (std.content:Readable; UTF-8, at most 16 MiB)."),
        |ctx, a| {
            let path = resolve(ctx, "content.read", &file_arg(a, "of")?, Last::Follow)?;
            let f = open_file(&path)?;
            let mut data = vec![];
            f.take(TEXT_MAX + 1).read_to_end(&mut data).map_err(|e| os_err(&path, &e))?;
            if data.len() as u64 > TEXT_MAX {
                return Err(err("too_large", &format!("{path}: more than {TEXT_MAX} bytes: open it as a stream")));
            }
            Ok(Out::Value(text(data, &path)?))
        },
    );

    p.effect(
        Effect::new("open", "{of: Ref<File>}", "Any").action("content.read").readonly().target("of")
            .doc("A regular file's bytes, as a stream of Bytes chunks read on demand (cu.content:Openable)."),
        |ctx, a| {
            let path = resolve(ctx, "content.read", &file_arg(a, "of")?, Last::Follow)?;
            let f = open_file(&path)?;
            Ok(Out::Reader(Box::new(Chunks { f, path })))
        },
    );

    p.effect(
        Effect::new("open_at", "{of: Ref<File>, offset: Int}", "Any").action("content.read").readonly().target("of")
            .doc("A regular file's bytes from offset (std.stream:Seekable); past the end, a stream that ends at once."),
        |ctx, a| {
            let path = resolve(ctx, "content.read", &file_arg(a, "of")?, Last::Follow)?;
            let off = a.get("offset")?.as_i64()?;
            if off < 0 {
                return Err(err("arg", "offset is not negative"));
            }
            let mut f = open_file(&path)?;
            f.seek(SeekFrom::Start(off as u64)).map_err(|e| os_err(&path, &e))?;
            Ok(Out::Reader(Box::new(Chunks { f, path })))
        },
    );

    p.effect(
        Effect::new("create", "{of: Ref<File>}", "Any").action("content.write").target("of")
            .doc("Replace a file's content (or create it) from a stream of Bytes or Str (cu.content:Writable): \
                  written aside, renamed in place when the stream is closed. Through a link, its target is \
                  written (asked first); a folder there is a conflict."),
        |ctx, a| Ok(Out::Writer(Box::new(create(&resolve(ctx, "content.write", &file_arg(a, "of")?, Last::Follow)?)?))),
    );

    p.effect(
        Effect::new("remove", "{of: Ref<File>}", "Null").action("entry.remove").target("of")
            .doc("Remove a file, a link (itself, never its target) or an empty folder (cu.entry:Removable)."),
        |ctx, a| {
            let path = resolve(ctx, "entry.remove", &file_arg(a, "of")?, Last::Entry)?;
            let (d, name) = parent(&path)?;
            let m = lstat(&d, &name, &path)?;
            let r = if m.file_type().is_dir() { fs::remove_dir(d.at(&name)) } else { fs::remove_file(d.at(&name)) };
            r.map_err(|e| match e.raw_os_error() {
                Some(39) => err("conflict", &format!("{path}: a folder that isn't empty")),
                Some(16) => err("conflict", &format!("{path}: in use (a mount point?)")),
                _ => os_err(&path, &e),
            })?;
            journal::record("deleted", &path, None);
            Ok(Out::Value(Json::Null))
        },
    );

    p.effect(
        Effect::new("rename", "{of: Ref<File>, to: Ref<File>}", "Null").action("entry.rename").target("of").target("to")
            .doc("Rename an entry (a link itself), on one file system, never replacing what is at `to`."),
        |ctx, a| {
            let from = resolve(ctx, "entry.rename", &file_arg(a, "of")?, Last::Entry)?;
            let to = resolve(ctx, "entry.rename", &file_arg(a, "to")?, Last::Entry)?;
            if to == from || to.starts_with(&format!("{from}/")) {
                return Err(err("invalid", &format!("{to}: is {from} or inside it")));
            }
            let (sd, sn) = parent(&from)?;
            let (dd, dn) = parent(&to)?;
            let is_dir = lstat(&sd, &sn, &from)?.file_type().is_dir();
            rename_noreplace(&sd.at(&sn), &dd.at(&dn), is_dir).map_err(|e| match e.raw_os_error() {
                Some(17) | Some(39) => err("exists", &format!("{to}: already exists")),
                Some(18) => err("conflict", &format!("{from} and {to} are on different file systems (copy, then remove)")),
                _ => os_err(&from, &e),
            })?;
            journal::moved(&from, &to, is_dir);
            Ok(Out::Value(Json::Null))
        },
    );

    p.effect(
        Effect::new("mkdir", "{of: Ref<File>}", "Null").action("entry.create").target("of")
            .doc("Make a folder (its parent must exist)."),
        |ctx, a| {
            let path = resolve(ctx, "entry.create", &file_arg(a, "of")?, Last::Entry)?;
            let (d, name) = parent(&path)?;
            fs::create_dir(d.at(&name)).map_err(|e| match e.raw_os_error() {
                Some(17) => err("exists", &format!("{path}: already exists")),
                _ => os_err(&path, &e),
            })?;
            journal::record("created", &path, None);
            Ok(Out::Value(Json::Null))
        },
    );

    // cu.tree:Creatable: a child's reference from a folder and a name, so a generic consumer (cu.cp_r) makes children
    // without knowing that a File id is a path
    p.effect(
        Effect::new("child", "{of: Ref<File>, name: Str}", "Ref<File>").action("tree.read").readonly().target("of")
            .doc("The File named `name` in this folder (nothing is created or checked; one component: no /, not . \
                  or ..)."),
        |_, a| {
            let path = file_arg(a, "of")?;
            Ok(Out::Value(Json::reference("File", &child_path(&path, a.get("name")?.as_str()?)?)))
        },
    );
    p.effect(
        Effect::new("mkdir_in", "{of: Ref<File>, name: Str}", "Ref<File>").action("entry.create").target("of")
            .doc("Make the folder `name` in this folder (cu.tree:Creatable). Decided twice: entry.create on this \
                  folder (the request), then on the new folder's own path (ctx.allows), as mkdir would be."),
        |ctx, a| {
            let path = child_path(&file_arg(a, "of")?, a.get("name")?.as_str()?)?;
            if !ctx.allows("entry.create", "File", &path) {
                return Err(err("denied", &format!("{path}: entry.create is not allowed")));
            }
            // a link on the way (the folder itself, or above it) is followed as mkdir would follow it
            let real = resolve(ctx, "entry.create", &path, Last::Entry)?;
            let (d, name) = parent(&real)?;
            fs::create_dir(d.at(&name)).map_err(|e| match e.raw_os_error() {
                Some(17) => err("exists", &format!("{path}: already exists")),
                _ => os_err(&path, &e),
            })?;
            journal::record("created", &real, None);
            Ok(Out::Value(Json::reference("File", &path)))
        },
    );

    p.effect(
        Effect::new("chmod", "{of: Ref<File>, mode: Int}", "Null").action("entry.write").target("of")
            .doc("Set a file's or folder's permission bits (0 to 0o1777: never setuid/setgid; a link: refused)."),
        |ctx, a| {
            let path = resolve(ctx, "entry.write", &file_arg(a, "of")?, Last::Entry)?;
            let mode = a.get("mode")?.as_i64()?;
            if !(0..=0o1777).contains(&mode) {
                return Err(err("arg", "mode is 0 to 0o1777 (setuid and setgid are refused)"));
            }
            let (d, name) = parent(&path)?;
            // the entry itself (O_PATH|O_NOFOLLOW: a link opens as the link), then chmod through its descriptor
            let f = OpenOptions::new().read(true).custom_flags(O_PATH | O_NOFOLLOW).open(d.at(&name))
                .map_err(|e| os_err(&path, &e))?;
            let m = f.metadata().map_err(|e| os_err(&path, &e))?;
            if m.file_type().is_symlink() {
                return Err(err("conflict", &format!("{path}: a symbolic link (its target isn't changed through it)")));
            }
            fs::set_permissions(format!("/proc/self/fd/{}", f.as_raw_fd()), fs::Permissions::from_mode(mode as u32))
                .map_err(|e| os_err(&path, &e))?;
            journal::record("changed", &path, None);
            Ok(Out::Value(Json::Null))
        },
    );

    p.effect(
        Effect::new("ln", "{of: Ref<File>, target: Str}", "Null").action("entry.create").target("of")
            .doc("Make a symbolic link at `of` holding `target` as written (never replacing what is there)."),
        |ctx, a| {
            let path = resolve(ctx, "entry.create", &file_arg(a, "of")?, Last::Entry)?;
            let target = a.get("target")?.as_str()?;
            if target.is_empty() || target.len() > 4096 || target.contains('\0') {
                return Err(err("arg", "a link target is 1 to 4096 bytes, no NUL"));
            }
            let (d, name) = parent(&path)?;
            std::os::unix::fs::symlink(target, d.at(&name)).map_err(|e| match e.raw_os_error() {
                Some(17) => err("exists", &format!("{path}: already exists")),
                _ => os_err(&path, &e),
            })?;
            journal::record("created", &path, None);
            Ok(Out::Value(Json::Null))
        },
    );

    p.effect(
        Effect::new("readlink", "{of: Ref<File>}", "Str").action("entry.read").readonly().target("of")
            .doc("A link's target, as written."),
        |ctx, a| {
            let path = resolve(ctx, "entry.read", &file_arg(a, "of")?, Last::Entry)?;
            let (d, name) = parent(&path)?;
            let t = fs::read_link(d.at(&name)).map_err(|e| match e.raw_os_error() {
                Some(22) => err("invalid", &format!("{path}: not a symbolic link")),
                _ => os_err(&path, &e),
            })?;
            t.into_os_string().into_string().map(|s| Out::Value(Json::Str(s)))
                .map_err(|_| err("unrepresentable", &format!("{path}: a target that isn't UTF-8")))
        },
    );

    p.effect(
        Effect::new("hash", "{of: Ref<File>, algorithm: Str}", "Str").action("content.read").readonly().target("of")
            .doc("A regular file's digest, lowercase hex (algorithm: \"sha256\")."),
        |ctx, a| {
            let path = resolve(ctx, "content.read", &file_arg(a, "of")?, Last::Follow)?;
            if a.get("algorithm")?.as_str()? != "sha256" {
                return Err(err("arg", "algorithm: only \"sha256\""));
            }
            let mut f = open_file(&path)?;
            let mut h = sha256::Sha256::new();
            let mut buf = vec![0u8; CHUNK];
            loop {
                match f.read(&mut buf) {
                    Ok(0) => break,
                    Ok(n) => h.update(&buf[..n]),
                    Err(e) if e.kind() == io::ErrorKind::Interrupted => {}
                    Err(e) => return Err(os_err(&path, &e)),
                }
            }
            Ok(Out::Value(Json::Str(sha256::hex(&h.finish()))))
        },
    );

    p.effect(
        Effect::new("head", "{of: Ref<File>, lines?: Int}", "Str").action("content.read").readonly().target("of")
            .doc("A text file's first lines (10 by default; UTF-8; at most 16 MiB of them)."),
        |ctx, a| {
            let path = resolve(ctx, "content.read", &file_arg(a, "of")?, Last::Follow)?;
            let n = a.opt("lines").map(|n| n.as_i64()).transpose()?.unwrap_or(10).max(0) as usize;
            let f = open_file(&path)?;
            let mut r = BufReader::new(f.take(TEXT_MAX + 1));
            let mut out = vec![];
            for _ in 0..n {
                if r.read_until(b'\n', &mut out).map_err(|e| os_err(&path, &e))? == 0 {
                    break;
                }
            }
            if out.len() as u64 > TEXT_MAX {
                return Err(err("too_large", &format!("{path}: more than {TEXT_MAX} bytes of lines")));
            }
            Ok(Out::Value(text(out, &path)?))
        },
    );

    p.effect(
        Effect::new("tail", "{of: Ref<File>, lines?: Int}", "Str").action("content.read").readonly().target("of")
            .doc("A text file's last lines (10 by default), read backwards from its end (UTF-8; at most 16 MiB of them)."),
        |ctx, a| {
            let path = resolve(ctx, "content.read", &file_arg(a, "of")?, Last::Follow)?;
            let n = a.opt("lines").map(|n| n.as_i64()).transpose()?.unwrap_or(10).max(0) as u64;
            let mut f = open_file(&path)?;
            let size = f.metadata().map_err(|e| os_err(&path, &e))?.len();
            if n == 0 {
                return Ok(Out::Value(Json::str("")));
            }
            // newlines that start a line (one ending the file ends its last line instead), counted backwards
            let (mut end, mut buf, mut seen, mut start) = (size, Vec::<u8>::new(), 0u64, 0u64);
            'back: while end > 0 {
                let at = end.saturating_sub(CHUNK as u64);
                let mut chunk = vec![0u8; (end - at) as usize];
                f.seek(SeekFrom::Start(at)).map_err(|e| os_err(&path, &e))?;
                f.read_exact(&mut chunk).map_err(|e| os_err(&path, &e))?;
                chunk.extend_from_slice(&buf);
                buf = chunk;
                for i in (0..(end - at) as usize).rev() {
                    if buf[i] == b'\n' && at + i as u64 + 1 != size {
                        seen += 1;
                        if seen == n {
                            start = at + i as u64 + 1;
                            end = at;
                            break 'back;
                        }
                    }
                }
                end = at;
                if buf.len() as u64 > TEXT_MAX {
                    return Err(err("too_large", &format!("{path}: more than {TEXT_MAX} bytes of lines")));
                }
            }
            let skip = (start.max(end) - end) as usize;
            Ok(Out::Value(text(buf[skip..].to_vec(), &path)?))
        },
    );

    p.effect(
        Effect::new("du", "{of: Ref<File>}",
                    "{bytes: Int, files: Int, dirs: Int, skipped: List<{ref: Ref<File>, why: Str}>}")
            .action("tree.read").readonly().target("of")
            .doc("Bytes used by the entries under a folder (lstat sizes; a link counts as itself). A folder below is \
                  listed only if the context allows tree.read on it, an entry counted only if it allows entry.read; the \
                  others are in skipped."),
        |ctx, a| {
            let ctx: &Ctx = ctx;
            let path = resolve(ctx, "tree.read", &file_arg(a, "of")?, Last::Follow)?;
            let (mut bytes, mut files, mut dirs, mut skipped) = (0u64, 0u64, 0u64, vec![]);
            let w = walk_tree(ctx, &path, usize::MAX, Some("entry.read"), &mut |d, name, p, k, allowed| {
                if !allowed {
                    skipped.push(skip(p, "refused by the policy"));
                    return Ok(Step::Skip);
                } else if k == "dir" {
                    dirs += 1;
                } else {
                    files += 1;
                    match fs::symlink_metadata(d.at(name)) {
                        Ok(m) => bytes += m.len(),
                        Err(e) => skipped.push(skip(p, &os_err(p, &e).message)),
                    }
                }
                Ok(Step::Go)
            })?;
            skipped.extend(w.skipped);
            Ok(Out::Value(Json::obj(&[("bytes", Json::Num(bytes as f64)), ("files", Json::Num(files as f64)),
                                      ("dirs", Json::Num(dirs as f64)), ("skipped", Json::Arr(skipped))])))
        },
    );

    p.effect(
        Effect::new("find", "{of: Ref<File>, name: Str, max_depth?: Int}",
                    "{items: List<{ref: Ref<File>, kind: Str}>, skipped: List<{ref: Ref<File>, why: Str}>, complete: Bool}")
            .action("tree.read").readonly().target("of")
            .doc("Entries under a folder whose name matches a glob (* and ?), depth first in name order, max_depth \
                  levels down (1: the folder's own entries; by default, all). A folder below is listed only if the context allows \
                  tree.read on it (else in skipped)."),
        |ctx, a| {
            let path = resolve(ctx, "tree.read", &file_arg(a, "of")?, Last::Follow)?;
            let pat = a.get("name")?.as_str()?.to_string();
            let depth = a.opt("max_depth").map(|n| n.as_i64()).transpose()?.map(|n| n.max(0) as usize)
                .unwrap_or(usize::MAX);
            let ctx: &Ctx = ctx;
            let mut items = vec![];
            let w = walk_tree(ctx, &path, depth, None, &mut |_, name, p, k, _| {
                if glob(&pat, name) {
                    if items.len() >= RESULTS_MAX {
                        return Ok(Step::Stop);
                    }
                    items.push(Json::obj(&[("ref", Json::reference("File", p)), ("kind", Json::str(k))]));
                }
                Ok(Step::Go)
            })?;
            Ok(Out::Value(Json::obj(&[("items", Json::Arr(items)), ("skipped", Json::Arr(w.skipped)),
                                      ("complete", Json::Bool(!w.stopped))])))
        },
    );

    p.effect(
        Effect::new("grep", "{of: Ref<File>, text: Str}",
                    "{matches: List<{ref: Ref<File>, line: Int, text: Str}>, skipped: List<{ref: Ref<File>, why: Str}>, \
                     complete: Bool}")
            .action("content.read").readonly().target("of")
            .doc("Lines holding `text` (literal) in a file, or in the files under a folder: a folder only if the \
                  context also allows tree.read on it (else denied), each file opened only if it allows content.read on \
                  it, each folder below listed only if it allows tree.read. Binary files are skipped (said). Lines are \
                  shown as UTF-8 (odd bytes replaced), at most 500 characters; only a line's first 64 KiB is searched \
                  (said in skipped)."),
        |ctx, a| {
            let path = resolve(ctx, "content.read", &file_arg(a, "of")?, Last::Follow)?;
            let needle = a.get("text")?.as_str()?.to_string();
            if needle.is_empty() {
                return Err(err("arg", "text is not empty"));
            }
            let ctx: &Ctx = ctx;
            let (mut matches, mut skipped, mut stopped) = (vec![], vec![], false);
            let one = |p: &str, matches: &mut Vec<Json>, skipped: &mut Vec<Json>| -> Result<(), EffectError> {
                match grep_file(p, &needle, RESULTS_MAX - matches.len(), None)? {
                    Some(g) => {
                        if g.long {
                            skipped.push(skip(p, &format!("lines over {} KiB: only their start searched",
                                                          LINE_MAX >> 10)));
                        }
                        matches.extend(g.lines.into_iter().map(|(no, t)| {
                            Json::obj(&[("ref", Json::reference("File", p)), ("line", Json::Num(no as f64)),
                                        ("text", Json::Str(t))])
                        }))
                    }
                    None => skipped.push(skip(p, "binary")),
                }
                Ok(())
            };
            if !lstat_path(&path)?.file_type().is_dir() {
                one(&path, &mut matches, &mut skipped)?; // the target itself, which the policy allowed
            } else {
                // content.read on a folder is no leave to list it: its names are what list would give, so the
                // walk needs tree.read on it as du and find do (their target's action). Below it, a refused entry
                // is named in skipped only because its folder may be listed: never a name list wouldn't show.
                if !ctx.allows("tree.read", "File", &path) {
                    return Err(err("denied", &format!("{path}: grep in a folder needs tree.read on it")));
                }
                let w = walk_tree(ctx, &path, usize::MAX, Some("content.read"), &mut |_, _, p, k, allowed| {
                    if k != "file" {
                        return Ok(Step::Go);
                    }
                    if !allowed {
                        skipped.push(skip(p, "refused by the policy"));
                        return Ok(Step::Go);
                    }
                    if let Err(e) = one(p, &mut matches, &mut skipped) {
                        skipped.push(skip(p, &e.message));
                    }
                    Ok(if matches.len() < RESULTS_MAX { Step::Go } else { Step::Stop })
                })?;
                stopped = w.stopped;
                skipped.extend(w.skipped);
            }
            let complete = !stopped && matches.len() < RESULTS_MAX;
            Ok(Out::Value(Json::obj(&[("matches", Json::Arr(matches)), ("skipped", Json::Arr(skipped)),
                                      ("complete", Json::Bool(complete))])))
        },
    );

    p.effect(
        Effect::new("search", "{query: Str}", "List<{ref: Any, title: Str}>").action("search").readonly().domain()
            .doc("Files under the provider's roots whose name (case-insensitive) or text (literal, in its first 8 \
                  MiB) holds the query, among those this context may read (std.search:Searchable): a folder is listed \
                  only if the context allows tree.read on it, a file named or opened only if it allows content.read. \
                  At most 200."),
        move |ctx, a| {
            let q = a.get("query")?.as_str()?.to_string();
            let ctx: &Ctx = ctx;
            let mut out = vec![];
            if q.is_empty() {
                return Ok(Out::Value(Json::Arr(out)));
            }
            let ql = q.to_lowercase();
            for r in &roots {
                if out.len() >= SEARCH_MAX || !ctx.allows("tree.read", "File", r) {
                    continue;
                }
                let res = walk_tree(ctx, r, usize::MAX, Some("content.read"), &mut |_, name, p, k, allowed| {
                    if k != "file" || !allowed {
                        return Ok(Step::Go);
                    }
                    let hit = name.to_lowercase().contains(&ql)
                        || matches!(grep_file(p, &q, 1, Some(SEARCH_SCAN)), Ok(Some(g)) if !g.lines.is_empty());
                    if hit {
                        out.push(Json::obj(&[("ref", Json::reference("File", p)), ("title", Json::str(p))]));
                    }
                    Ok(if out.len() < SEARCH_MAX { Step::Go } else { Step::Stop })
                });
                match res {
                    Ok(_) => {}
                    Err(e) if e.code == "not_found" => {}
                    Err(e) => return Err(e),
                }
            }
            Ok(Out::Value(Json::Arr(out)))
        },
    );

    p.effect(
        Effect::new("changes", "{of: Ref<File>, since: Str}", "{journal: Str, cursor: Str, complete: Bool, \
                     events: List<{kind: Str, ref: Any, parent?: Any, to?: Any, to_parent?: Any}>}")
            .action("change.observe").readonly().target("of")
            .doc("std.change:Journal: the changes this provider made itself since the cursor, on every File (not only \
                  under of): created, changed (content or permissions), deleted, moved (and each thing inside a \
                  moved folder). Kept in memory, the last 10000; complete false when the cursor is older, from \
                  another run of cu-fs, or malformed. Changes made by other programs are not there."),
        |_, a| Ok(Out::Value(journal::changes(a.get("since")?.as_str()?))),
    );

    p.implements("File", "std.content:Readable", &[("get", "get")]);
    p.implements("File", "cu.content:Openable", &[("open", "open")]);
    p.implements("File", "cu.content:Writable", &[("create", "create")]);
    p.implements("File", "cu.entry:Stat", &[("stat", "stat")]);
    p.implements("File", "cu.tree:Listable", &[("list", "list")]);
    p.implements("File", "cu.entry:Removable", &[("remove", "remove")]);
    p.implements("File", "std.stream:Seekable", &[("open_at", "open_at")]);
    p.implements("File", "std.search:Searchable", &[("search", "search")]);
    p.implements("File", "cu.content:Hashable", &[("digest", "hash")]);
    p.implements("File", "cu.tree:Creatable", &[("child", "child"), ("mkdir", "mkdir_in")]);
    p.implements("File", "std.change:Journal", &[("changes", "changes")]);
    p.serve();
}

/// rename without replacing: renameat2(RENAME_NOREPLACE) (atomic); where the file system can't, a file or link is
/// hard-linked to its new name (atomic, EEXIST) then unlinked, and a folder checked then renamed (a racing creator
/// can lose only an empty folder: rename never replaces a non-empty one).
fn rename_noreplace(from: &str, to: &str, is_dir: bool) -> io::Result<()> {
    use std::ffi::CString;
    use std::os::raw::{c_char, c_int, c_uint};
    extern "C" {
        fn renameat2(olddirfd: c_int, oldpath: *const c_char, newdirfd: c_int, newpath: *const c_char,
                     flags: c_uint) -> c_int;
    }
    const AT_FDCWD: c_int = -100;
    const RENAME_NOREPLACE: c_uint = 1;
    let (a, b) = (CString::new(from)?, CString::new(to)?);
    // SAFETY: two valid NUL-terminated paths, read by renameat2 and nothing else.
    if unsafe { renameat2(AT_FDCWD, a.as_ptr(), AT_FDCWD, b.as_ptr(), RENAME_NOREPLACE) } == 0 {
        return Ok(());
    }
    let e = io::Error::last_os_error();
    if !matches!(e.raw_os_error(), Some(22) | Some(38) | Some(95)) {
        return Err(e);
    }
    if !is_dir {
        match fs::hard_link(from, to) {
            Ok(()) => return fs::remove_file(from),
            Err(e) if !matches!(e.raw_os_error(), Some(1) | Some(31) | Some(95)) => return Err(e),
            Err(_) => {}
        }
    }
    match fs::symlink_metadata(to) {
        Err(e) if e.raw_os_error() == Some(2) => fs::rename(from, to),
        Err(e) => Err(e),
        Ok(_) => Err(io::Error::from_raw_os_error(17)),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn canonical_paths() {
        assert_eq!(canon("/a//b/./c/").as_deref(), Some("/a/b/c"));
        assert_eq!(canon("/").as_deref(), Some("/"));
        assert_eq!(canon("///").as_deref(), Some("/"));
        for bad in ["", "a/b", "/a/../b", "/..", "/a/\0", "~/x"] {
            assert_eq!(canon(bad), None, "{bad:?}");
        }
        assert_eq!(canon(&format!("/{}", "x".repeat(256))), None);
    }

    #[test]
    fn parents() {
        assert_eq!(file_parent("/a/b").as_deref(), Some("/a"));
        assert_eq!(file_parent("/a").as_deref(), Some("/"));
        assert_eq!(file_parent("/"), None);
    }

    #[test]
    fn link_targets_are_joined_lexically() {
        assert_eq!(lexical("/a/b", "c", &["d"]).as_deref(), Some("/a/b/c/d"));
        assert_eq!(lexical("/a/b", "../c", &[]).as_deref(), Some("/a/c"));
        assert_eq!(lexical("/a/b", "/x/./y/", &["z"]).as_deref(), Some("/x/y/z"));
        assert_eq!(lexical("/a", "../../..", &["e"]).as_deref(), Some("/e")); // never above /
        assert_eq!(lexical("/", ".", &[]).as_deref(), Some("/"));
        assert_eq!(lexical("/a", &"x/".repeat(3000), &[]), None);
    }

    #[test]
    fn globs() {
        assert!(glob("*.rs", "main.rs"));
        assert!(glob("m?in.*", "main.rs"));
        assert!(!glob("*.rs", "main.rsx"));
        assert!(glob("*", ""));
        assert!(!glob(&"*a".repeat(30), &"a".repeat(29))); // no blow-up
    }
}
