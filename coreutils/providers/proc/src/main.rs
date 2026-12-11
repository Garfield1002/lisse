//! cu-proc: processes as Lisse resources (coreutils/PLAN.md, findings/proc.md). Linux only (/proc).
//!
//! Resource types:
//!
//! * `Process`: a process on this machine, named `PID@START` (START: when it started, /proc's clock ticks since
//!   boot), so a pid the system has given to another process since is never mistaken for it. A bare `PID` is
//!   accepted and canonicalized to the process that has it now (one read of /proc/PID/stat).
//! * `Processes`: the table of every process (only id `all`): Listable, like `ps`.
//! * `Exec`: a program this provider started (`exec`), named `OWNER/N`, OWNER the principal that started it.
//!   Listable (its outputs and, while it runs, its Process), Openable (its stdout), Stat, Stoppable, Removable.
//! * `Output`: one of an Exec's output streams, `OWNER/N/stdout` or `OWNER/N/stderr`: Openable (follows the stream
//!   until the program closes it), Readable, Stat, Seekable, Replayable.
//!
//! Programs run with an argument array, never a shell, in their own process group, stdin from nothing (or `stdin`
//! text). Their output is read as it comes (the program never blocks on a full pipe) and kept in memory, the first
//! OUTPUT_MAX bytes of each stream (more is counted in `dropped`).
//!
//! Every resource an operation reveals beyond its targets (a list's children, the domain operation `ps`) is asked
//! of the host first (`ctx.allows`), before anything about it but its identity is read.

use lisse_provider::{Ctx, Effect, EffectError, Item, Json, Out, Provider};
use std::cell::RefCell;
use std::collections::BTreeMap;
use std::io::{Read, Write};
use std::os::unix::process::{CommandExt, ExitStatusExt};
use std::process::{Command, Stdio};
use std::rc::Rc;
use std::sync::{Arc, Condvar, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

const CHUNK: usize = 64 * 1024; // bytes per stream item
const OUTPUT_MAX: usize = 16 << 20; // bytes of each output stream kept
const ARGV_MAX: usize = 4096;
const WAIT_MAX: f64 = 300.0;
const CMDLINE_MAX: usize = 64 * 1024;

extern "C" {
    fn kill(pid: i32, sig: i32) -> i32;
    fn sysconf(name: i32) -> i64;
    fn syscall(num: i64, ...) -> i64;
}
const SC_CLK_TCK: i32 = 2;
const SC_PAGESIZE: i32 = 30;
const SYS_PIDFD_SEND_SIGNAL: i64 = 424;
const SYS_PIDFD_OPEN: i64 = 434;
const SIGTERM: i32 = 15;
const ESRCH: i32 = 3;
const EPERM: i32 = 1;

fn err(code: &str, msg: &str) -> EffectError {
    EffectError::new(code, msg)
}
fn now() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0)
}
fn num<T: Into<f64>>(x: T) -> Json {
    Json::Num(x.into())
}
fn known(v: Json) -> Json {
    Json::obj(&[("$tag", Json::str("known")), ("value", v)])
}
fn unknown(reason: &str) -> Json {
    Json::obj(&[("$tag", Json::str("unknown")), ("value", Json::str(reason))])
}
fn opt<'a>(args: &'a Json, key: &str) -> Option<&'a Json> {
    match args {
        Json::Obj(m) => m.get(key),
        _ => None,
    }
}
fn stat_record(kind: &str, size: Json, modified: Json, name: &str) -> Json {
    Json::obj(&[("kind", Json::str(kind)), ("size", size), ("modified", modified), ("name", Json::str(name))])
}
fn entry(rtype: &str, id: &str, name: &str, kind: &str) -> Json {
    Json::obj(&[("ref", Json::reference(rtype, id)), ("name", Json::str(name)), ("kind", Json::str(kind))])
}
fn signame(n: i32) -> String {
    match n {
        1 => "HUP", 2 => "INT", 3 => "QUIT", 4 => "ILL", 6 => "ABRT", 7 => "BUS", 8 => "FPE", 9 => "KILL",
        10 => "USR1", 11 => "SEGV", 12 => "USR2", 13 => "PIPE", 14 => "ALRM", 15 => "TERM",
        _ => return n.to_string(),
    }
    .to_string()
}

// ------------------------------------------------------------------------------------------------ HOST: /proc

struct Host {
    hz: f64,
    page: u64,
    btime: Option<f64>,
}

fn host() -> Host {
    let btime = std::fs::read_to_string("/proc/stat").ok().and_then(|s| {
        s.lines().find_map(|l| l.strip_prefix("btime ").and_then(|v| v.trim().parse::<f64>().ok()))
    });
    let hz = unsafe { sysconf(SC_CLK_TCK) };
    let page = unsafe { sysconf(SC_PAGESIZE) };
    Host { hz: if hz > 0 { hz as f64 } else { 100.0 }, page: if page > 0 { page as u64 } else { 4096 }, btime }
}

impl Host {
    fn started(&self, st: &PStat) -> Json {
        match self.btime {
            Some(b) => known(num(b + st.start as f64 / self.hz)),
            None => unknown("the boot time can't be read"),
        }
    }
}

struct PStat {
    name: String,
    state: char,
    ppid: u32,
    start: u64,
    cpu_ticks: u64,
    rss_pages: u64,
}

/// /proc/PID/stat, or None when there's no such process (or it vanished while being read).
fn read_stat(pid: u32) -> Option<PStat> {
    let raw = std::fs::read(format!("/proc/{pid}/stat")).ok()?;
    let i = raw.iter().position(|&b| b == b'(')?;
    let j = raw.iter().rposition(|&b| b == b')')?;
    let name = String::from_utf8_lossy(&raw[i + 1..j]).into_owned();
    let rest = std::str::from_utf8(raw.get(j + 2..)?).ok()?;
    let f: Vec<&str> = rest.split_whitespace().collect();
    let n = |k: usize| f.get(k).and_then(|x| x.parse::<u64>().ok());
    Some(PStat {
        name,
        state: f.first()?.chars().next()?,
        ppid: n(1)? as u32,
        start: n(19)?,
        cpu_ticks: n(11)? + n(12)?,
        rss_pages: n(21)?,
    })
}

fn state_name(c: char) -> &'static str {
    match c {
        'R' => "running",
        'S' => "sleeping",
        'D' => "waiting",
        'Z' => "zombie",
        'T' | 't' => "stopped",
        'I' => "idle",
        _ => "other",
    }
}

fn all_pids() -> Result<Vec<u32>, EffectError> {
    let mut pids: Vec<u32> = std::fs::read_dir("/proc")
        .map_err(|e| err("failed", &format!("/proc can't be listed: {e}")))?
        .filter_map(|e| e.ok()?.file_name().to_str()?.parse::<u32>().ok())
        .collect();
    pids.sort();
    Ok(pids)
}

fn digits(x: &str, max: usize) -> bool {
    !x.is_empty() && x.len() <= max && x.bytes().all(|b| b.is_ascii_digit()) && (x == "0" || !x.starts_with('0'))
}

/// Parse a canonical `PID@START` (no leading zeros, pid > 0).
fn parse_id(id: &str) -> Option<(u32, u64)> {
    let (p, s) = id.split_once('@')?;
    if !digits(p, 10) || !digits(s, 20) {
        return None;
    }
    let pid = p.parse::<u32>().ok().filter(|&p| p > 0 && p < (1 << 22))?;
    Some((pid, s.parse::<u64>().ok()?))
}

/// The canonical id of a process reference: `PID@START` as it is (syntax only), or a bare `PID`, named by the
/// process that has it now (refused when there is none).
fn canon_process(id: &str) -> Option<String> {
    if id.contains('@') {
        return parse_id(id).map(|(p, s)| format!("{p}@{s}"));
    }
    if !digits(id, 10) {
        return None;
    }
    let pid = id.parse::<u32>().ok().filter(|&p| p > 0 && p < (1 << 22))?;
    read_stat(pid).map(|st| format!("{pid}@{}", st.start))
}

/// The process a canonical id names, if it is still that one (same pid, same start).
fn current(id: &str) -> Result<(u32, PStat), EffectError> {
    let (pid, start) = parse_id(id).ok_or_else(|| err("not_found", "not a process id"))?;
    match read_stat(pid) {
        Some(st) if st.start == start => Ok((pid, st)),
        _ => Err(err("not_found", &format!("process {id} has exited (or its pid is another process's now)"))),
    }
}

fn cmdline(pid: u32) -> Json {
    let mut raw = vec![];
    match std::fs::File::open(format!("/proc/{pid}/cmdline")) {
        Ok(f) => {
            if let Err(e) = f.take(CMDLINE_MAX as u64 + 1).read_to_end(&mut raw) {
                return unknown(&format!("its command line can't be read ({e})"));
            }
        }
        Err(e) => return unknown(&format!("its command line can't be read ({e})")),
    }
    let cut = raw.len() > CMDLINE_MAX;
    raw.truncate(CMDLINE_MAX);
    let mut argv: Vec<Json> =
        raw.split(|&b| b == 0).map(|a| Json::Str(String::from_utf8_lossy(a).into_owned())).collect();
    if argv.last() == Some(&Json::str("")) {
        argv.pop();
    }
    if argv.is_empty() {
        return unknown("the system gives no command line for it (a kernel thread, or it has exited)");
    }
    if cut {
        argv.push(Json::str("…(cut)"));
    }
    known(Json::Arr(argv))
}

/// Send `sig` to the process `pid` if it is still the one that started at `start`. Ok(false): it is gone (or the
/// pid is another process's now). With a pidfd, the check and the signal name the same process.
fn signal_process(pid: u32, start: u64, sig: i32) -> Result<bool, EffectError> {
    let fd = unsafe { syscall(SYS_PIDFD_OPEN, pid as i64, 0i64) };
    if fd < 0 && std::io::Error::last_os_error().raw_os_error() == Some(ESRCH) {
        return Ok(false);
    }
    let still = matches!(read_stat(pid), Some(st) if st.start == start);
    let r = if !still {
        0
    } else if fd >= 0 {
        unsafe { syscall(SYS_PIDFD_SEND_SIGNAL, fd, sig as i64, 0i64, 0i64) }
    } else {
        unsafe { kill(pid as i32, sig) as i64 } // no pidfd here: check then kill (a pid reused in between: the race left)
    };
    let e = std::io::Error::last_os_error();
    if fd >= 0 {
        drop(unsafe { <std::os::fd::OwnedFd as std::os::fd::FromRawFd>::from_raw_fd(fd as i32) });
    }
    if !still {
        return Ok(false);
    }
    if r < 0 {
        return match e.raw_os_error() {
            Some(ESRCH) => Ok(false),
            Some(EPERM) => Err(err("failed", &format!("the system won't let this provider signal process {pid}"))),
            _ => Err(err("failed", &format!("signal: {e}"))),
        };
    }
    Ok(true)
}

// ------------------------------------------------------------------------------------------------ jobs (Exec)

struct Buf {
    data: Vec<u8>,
    eof: bool,
    dropped: u64,
    modified: f64,
}
struct Pipe {
    buf: Mutex<Buf>,
    cv: Condvar,
}
impl Pipe {
    fn new(t: f64) -> Arc<Pipe> {
        Arc::new(Pipe { buf: Mutex::new(Buf { data: vec![], eof: false, dropped: 0, modified: t }), cv: Condvar::new() })
    }
}

/// Read a pipe as it comes, keeping the first OUTPUT_MAX bytes (the program never blocks on a full pipe).
fn drain<R: Read + Send + 'static>(mut r: R, pipe: Arc<Pipe>) {
    std::thread::spawn(move || {
        let mut chunk = vec![0u8; CHUNK];
        loop {
            match r.read(&mut chunk) {
                Ok(0) => break,
                Ok(n) => {
                    let mut b = pipe.buf.lock().unwrap();
                    let take = n.min(OUTPUT_MAX - b.data.len());
                    b.data.extend_from_slice(&chunk[..take]);
                    b.dropped += (n - take) as u64;
                    b.modified = now();
                    pipe.cv.notify_all();
                }
                Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
                Err(_) => break,
            }
        }
        let mut b = pipe.buf.lock().unwrap();
        b.eof = true;
        pipe.cv.notify_all();
    });
}

/// A reader of a pipe from an offset: each item waits for data (or the end) when there is none yet. Past what is
/// kept, the read fails (never an early end, which would read as the whole output).
struct PipeReader {
    pipe: Arc<Pipe>,
    off: usize,
}
impl Iterator for PipeReader {
    type Item = Result<Item, EffectError>;
    fn next(&mut self) -> Option<Self::Item> {
        let mut b = self.pipe.buf.lock().unwrap();
        loop {
            if self.off < b.data.len() {
                let end = (self.off + CHUNK).min(b.data.len());
                let v = b.data[self.off..end].to_vec();
                self.off = end;
                return Some(Ok(Item::Bytes(v)));
            }
            if b.dropped > 0 {
                return Some(Err(err("failed", &format!(
                    "the output is longer than the {OUTPUT_MAX} bytes kept ({} more were dropped)", b.dropped))));
            }
            if b.eof {
                return None;
            }
            b = self.pipe.cv.wait(b).unwrap();
        }
    }
}

/// A Retained tail: `{offset, data}` items from `off`; without follow, it ends at what has been output so far
/// (it never waits: a way to watch a running program without holding the provider).
struct TailReader {
    pipe: Arc<Pipe>,
    off: usize,
    follow: bool,
}
impl Iterator for TailReader {
    type Item = Result<Item, EffectError>;
    fn next(&mut self) -> Option<Self::Item> {
        let mut b = self.pipe.buf.lock().unwrap();
        loop {
            if self.off < b.data.len() {
                let end = (self.off + CHUNK).min(b.data.len());
                let item = Json::obj(&[("offset", num(self.off as f64)),
                                       ("data", Json::obj(&[("$bytes", Json::Str(base64(&b.data[self.off..end])))]))]);
                self.off = end;
                return Some(Ok(Item::Value(item)));
            }
            if b.dropped > 0 {
                return Some(Err(err("failed", "the output is longer than what is kept")));
            }
            if b.eof || !self.follow {
                return None;
            }
            b = self.pipe.cv.wait(b).unwrap();
        }
    }
}

/// Standard base64 (the protocol's {"$bytes": ...} inside JSON items; the SDK has no helper for it).
fn base64(data: &[u8]) -> String {
    const A: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(data.len().div_ceil(3) * 4);
    for c in data.chunks(3) {
        let n = (c[0] as u32) << 16 | (*c.get(1).unwrap_or(&0) as u32) << 8 | *c.get(2).unwrap_or(&0) as u32;
        for k in 0..4 {
            out.push(if k <= c.len() { A[(n >> (18 - 6 * k) & 63) as usize] as char } else { '=' });
        }
    }
    out
}

/// The stdin of a job started with `pipe_stdin`: written by the program's writer, closed when it is closed. The
/// bytes go through a thread, so a program that doesn't read its stdin never holds the provider (a full pipe would
/// block it, and with it every request); what waits is capped at OUTPUT_MAX bytes (more fails the write).
struct StdinSink {
    tx: Option<std::sync::mpsc::Sender<Vec<u8>>>,
    pending: Arc<std::sync::atomic::AtomicUsize>,
    failed: Arc<Mutex<Option<String>>>,
}
impl StdinSink {
    fn new(mut w: std::process::ChildStdin) -> StdinSink {
        let (tx, rx) = std::sync::mpsc::channel::<Vec<u8>>();
        let pending = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let failed = Arc::new(Mutex::new(None));
        let (p, f) = (pending.clone(), failed.clone());
        std::thread::spawn(move || {
            for b in rx {
                let n = b.len();
                if let Err(e) = w.write_all(&b) {
                    *f.lock().unwrap() = Some(e.to_string());
                    return; // the program closed its stdin (or exited): later writes fail
                }
                p.fetch_sub(n, std::sync::atomic::Ordering::SeqCst);
            }
        }); // the sender dropped (finish/abort): w drops, the program reads the end
        StdinSink { tx: Some(tx), pending, failed }
    }
    fn check(&self) -> Result<(), EffectError> {
        match &*self.failed.lock().unwrap() {
            Some(e) => Err(err("failed", &format!("the program's stdin: {e}"))),
            None => Ok(()),
        }
    }
}
impl lisse_provider::Sink for StdinSink {
    fn write(&mut self, item: Item) -> Result<(), EffectError> {
        self.check()?;
        let b = match item {
            Item::Bytes(b) => b,
            Item::Value(Json::Str(s)) => s.into_bytes(),
            _ => return Err(err("arg", "a job's stdin takes Bytes (or text)")),
        };
        let n = b.len();
        if self.pending.fetch_add(n, std::sync::atomic::Ordering::SeqCst) + n > OUTPUT_MAX {
            return Err(err("failed", "the program isn't reading its stdin (too much is waiting)"));
        }
        let _ = self.tx.as_ref().unwrap().send(b);
        Ok(())
    }
    fn finish(mut self: Box<Self>) -> Result<(), EffectError> {
        self.tx.take(); // the writer thread ends after what is queued, closing the program's stdin
        self.check()
    }
}

#[derive(Clone, Default)]
struct Exit {
    done: bool,
    code: Option<i32>,
    signal: Option<i32>,
    ended: f64,
}

struct Job {
    argv: Vec<String>,
    pid: u32,
    start: Option<u64>,
    started: f64,
    out: Arc<Pipe>,
    err: Arc<Pipe>,
    exit: Arc<(Mutex<Exit>, Condvar)>,
    signals: Vec<String>,
    stdin: Option<std::process::ChildStdin>,
}

impl Job {
    fn exit(&self) -> Exit {
        self.exit.0.lock().unwrap().clone()
    }
    fn process_id(&self) -> Option<String> {
        self.start.map(|s| format!("{}@{}", self.pid, s))
    }
    fn status(&self) -> Json {
        let x = self.exit();
        let (ob, od) = {
            let b = self.out.buf.lock().unwrap();
            (b.data.len(), b.dropped)
        };
        let (eb, ed) = {
            let b = self.err.buf.lock().unwrap();
            (b.data.len(), b.dropped)
        };
        let (code, signal) = if !x.done {
            (unknown("still running"), unknown("still running"))
        } else if let Some(s) = x.signal {
            (unknown(&format!("ended by signal {}", signame(s))), known(Json::Str(signame(s))))
        } else {
            (known(num(x.code.unwrap_or(-1))), unknown("it exited by itself"))
        };
        Json::obj(&[
            ("argv", Json::Arr(self.argv.iter().map(|a| Json::str(a)).collect())),
            ("pid", num(self.pid)),
            ("state", Json::str(if x.done { "exited" } else { "running" })),
            ("code", code),
            ("signal", signal),
            ("signals_sent", Json::Arr(self.signals.iter().map(|s| Json::str(s)).collect())),
            ("stdout_bytes", num(ob as f64)),
            ("stderr_bytes", num(eb as f64)),
            ("dropped", num((od + ed) as f64)),
            ("started", num(self.started)),
            ("ended", if x.done { known(num(x.ended)) } else { unknown("still running") }),
        ])
    }
}

const STATUS: &str = "{argv: List<Str>, pid: Int, state: Str, code: Known<Int>, signal: Known<Str>, \
                      signals_sent: List<Str>, stdout_bytes: Int, stderr_bytes: Int, dropped: Int, started: Num, \
                      ended: Known<Num>}";
const ENTRIES: &str = "List<{ref: Any, name: Str, kind: Str}>";
const STAT: &str = "{kind: Str, size: Known<Int>, modified: Known<Num>, name: Str}";

fn valid_owner(o: &str) -> bool {
    !o.is_empty() && o.len() <= 64 && o != "." && o != ".."
        && o.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-' || b == b'.')
}

/// `OWNER/N` (syntax only: whether such a job exists is the operation's to say).
fn canon_exec(id: &str) -> Option<String> {
    let (o, n) = id.split_once('/')?;
    if valid_owner(o) && digits(n, 12) && n != "0" { Some(id.to_string()) } else { None }
}

/// `OWNER/N/stdout` or `OWNER/N/stderr`.
fn canon_output(id: &str) -> Option<String> {
    let (job, which) = id.rsplit_once('/')?;
    if which != "stdout" && which != "stderr" {
        return None;
    }
    canon_exec(job).map(|j| format!("{j}/{which}"))
}

type Jobs = Rc<RefCell<BTreeMap<String, Job>>>;

fn with_job<T>(jobs: &Jobs, id: &str, f: impl FnOnce(&mut Job) -> Result<T, EffectError>) -> Result<T, EffectError> {
    let mut j = jobs.borrow_mut();
    let job = j.get_mut(id).ok_or_else(|| err("not_found", &format!("no job {id}")))?;
    f(job)
}

fn output_pipe(jobs: &Jobs, id: &str) -> Result<(Arc<Pipe>, String), EffectError> {
    let (job, which) = id.rsplit_once('/').ok_or_else(|| err("not_found", "not an output"))?;
    with_job(jobs, job, |j| Ok((if which == "stderr" { j.err.clone() } else { j.out.clone() }, which.to_string())))
}

fn read_all(pipe: &Arc<Pipe>) -> Result<String, EffectError> {
    let mut b = pipe.buf.lock().unwrap();
    while !b.eof {
        b = pipe.cv.wait(b).unwrap();
    }
    if b.dropped > 0 {
        return Err(err("failed", &format!("the output is longer than the {OUTPUT_MAX} bytes kept")));
    }
    String::from_utf8(b.data.clone()).map_err(|_| err("failed", "the output isn't UTF-8 text (open it as bytes)"))
}

fn spawn(jobs: &Jobs, next: &Rc<RefCell<u64>>, owner: &str, args: &Json) -> Result<Json, EffectError> {
    let argv: Vec<String> = match args.get("argv")? {
        Json::Arr(xs) => xs.iter().map(|x| x.as_str().map(String::from)).collect::<Result<_, _>>()?,
        _ => return Err(err("arg", "argv is a list of strings")),
    };
    if argv.is_empty() || argv.len() > ARGV_MAX || argv.iter().any(|a| a.contains('\0')) {
        return Err(err("arg", "argv: 1 to 4096 arguments, without NUL characters"));
    }
    let mut cmd = Command::new(&argv[0]);
    cmd.args(&argv[1..]).process_group(0).stdout(Stdio::piped()).stderr(Stdio::piped());
    if let Some(Json::Bool(true)) = opt(args, "clear_env") {
        cmd.env_clear();
    }
    if let Some(env) = opt(args, "env") {
        // a record with a key starting with $ comes escaped as {"$record": {...}} (docs/PROTOCOL.md)
        let env = match env {
            Json::Obj(m) if m.len() == 1 && matches!(m.get("$record"), Some(Json::Obj(_))) => &m["$record"],
            e => e,
        };
        if let Json::Obj(m) = env {
            for (k, v) in m {
                if k.is_empty() || k.contains('=') || k.contains('\0') {
                    return Err(err("arg", &format!("{k:?} is not a variable name")));
                }
                cmd.env(k, v.as_str()?);
            }
        }
    }
    if let Some(cwd) = opt(args, "cwd") {
        cmd.current_dir(cwd.as_str()?);
    }
    let input = match opt(args, "stdin") {
        Some(s) => Some(s.as_str()?.as_bytes().to_vec()),
        None => None,
    };
    let pipe_stdin = matches!(opt(args, "pipe_stdin"), Some(Json::Bool(true)));
    if pipe_stdin && input.is_some() {
        return Err(err("arg", "stdin (text) or pipe_stdin (a writer), not both"));
    }
    cmd.stdin(if input.is_some() || pipe_stdin { Stdio::piped() } else { Stdio::null() });
    let started = now();
    let mut child = cmd.spawn().map_err(|e| {
        if e.kind() == std::io::ErrorKind::NotFound {
            err("not_found", &format!("{}: no such program (or cwd)", argv[0]))
        } else {
            err("failed", &format!("{}: {e}", argv[0]))
        }
    })?;
    let pid = child.id();
    let start = read_stat(pid).map(|s| s.start); // before it can be reaped: the waiter starts below
    let (out, errp) = (Pipe::new(started), Pipe::new(started));
    drain(child.stdout.take().unwrap(), out.clone());
    drain(child.stderr.take().unwrap(), errp.clone());
    let mut piped = None;
    if let Some(data) = input {
        let mut w = child.stdin.take().unwrap();
        std::thread::spawn(move || {
            let _ = w.write_all(&data);
        });
    } else if pipe_stdin {
        piped = child.stdin.take();
    }
    let exit = Arc::new((Mutex::new(Exit::default()), Condvar::new()));
    let ex = exit.clone();
    std::thread::spawn(move || {
        let st = child.wait();
        let mut x = ex.0.lock().unwrap();
        x.done = true;
        x.ended = now();
        if let Ok(st) = st {
            x.code = st.code();
            x.signal = st.signal();
        }
        ex.1.notify_all();
    });
    let n = {
        let mut n = next.borrow_mut();
        *n += 1;
        *n
    };
    let id = format!("{owner}/{n}");
    let job = Job { argv, pid, start, started, out, err: errp, exit, signals: vec![], stdin: piped };
    let process = match job.process_id() {
        Some(p) => known(Json::reference("Process", &p)),
        None => unknown("it exited before its start time could be read"),
    };
    jobs.borrow_mut().insert(id.clone(), job);
    Ok(Json::obj(&[
        ("exec", Json::reference("Exec", &id)),
        ("process", process),
        ("stdout", Json::reference("Output", &format!("{id}/stdout"))),
        ("stderr", Json::reference("Output", &format!("{id}/stderr"))),
    ]))
}

fn wait_exit(job: &Job, seconds: f64) {
    let deadline = Instant::now() + Duration::from_secs_f64(seconds.clamp(0.0, WAIT_MAX));
    let mut x = job.exit.0.lock().unwrap();
    while !x.done {
        let left = deadline.saturating_duration_since(Instant::now());
        if left.is_zero() {
            break;
        }
        x = job.exit.1.wait_timeout(x, left).unwrap().0;
    }
}

// ------------------------------------------------------------------------------------------------ listing

/// Every process the context may see (asked before anything but its identity is read), as list entries sorted by
/// name (the catalogue's convention: lexical, so "10" comes before "9").
fn visible(ctx: &mut Ctx, only_children_of: Option<u32>) -> Result<Vec<Json>, EffectError> {
    let mut out: Vec<(String, Json)> = vec![];
    for pid in all_pids()? {
        // the start time is part of its identity: it must be read to name the process at all
        let st = match read_stat(pid) {
            Some(st) => st,
            None => continue,
        };
        if only_children_of.is_some_and(|parent| st.ppid != parent) {
            continue;
        }
        let id = format!("{pid}@{}", st.start);
        if !ctx.allows("proc.entry.read", "Process", &id) {
            continue; // never revealed: not named, not counted
        }
        out.push((pid.to_string(), entry("Process", &id, &pid.to_string(), "other")));
    }
    out.sort_by(|a, b| a.0.cmp(&b.0));
    Ok(out.into_iter().map(|(_, e)| e).collect())
}

fn main() {
    let mut p = Provider::new("org.lisse.coreutils.proc", "proc", "0.1");
    p.resource_type("Process", Some(canon_process));
    p.resource_type("Processes", Some(|id: &str| if id == "all" { Some(id.to_string()) } else { None }));
    p.resource_type("Exec", Some(canon_exec));
    p.resource_type("Output", Some(canon_output));
    let h = Rc::new(host());
    let jobs: Jobs = Rc::new(RefCell::new(BTreeMap::new()));
    let next = Rc::new(RefCell::new(0u64));

    // ---- processes
    p.effect(
        Effect::new("ps", "{}", ENTRIES).action("proc.tree.read").domain()
            .doc("Every process this context may see (each asked as proc.entry.read before it is revealed)."),
        |ctx, _| Ok(Out::Value(Json::Arr(visible(ctx, None)?))),
    );
    p.effect(
        Effect::new("table_list", "{of: Ref<Processes>}", ENTRIES).action("proc.tree.read").target("of")
            .doc("The process table as a container: every process this context may see."),
        |ctx, _| Ok(Out::Value(Json::Arr(visible(ctx, None)?))),
    );
    p.effect(
        Effect::new("table_stat", "{of: Ref<Processes>}", STAT).action("proc.entry.read").target("of"),
        |_, _| {
            Ok(Out::Value(stat_record("dir", unknown("a table has no content"), unknown("the table has no time"),
                                      "processes")))
        },
    );
    p.effect(
        Effect::new("children", "{of: Ref<Process>}", ENTRIES).action("proc.tree.read").target("of")
            .doc("A process's children that this context may see."),
        |ctx, args| {
            let (pid, _) = current(args.get("of")?.ref_id()?)?;
            Ok(Out::Value(Json::Arr(visible(ctx, Some(pid))?)))
        },
    );
    let hh = h.clone();
    p.effect(
        Effect::new("stat", "{of: Ref<Process>}", STAT).action("proc.entry.read").target("of")
            .doc("kind other, size unknown, modified: when it started, name: its program's name."),
        move |_, args| {
            let (_, st) = current(args.get("of")?.ref_id()?)?;
            Ok(Out::Value(stat_record("other", unknown("a process has no content of its own"), hh.started(&st),
                                      &st.name)))
        },
    );
    let hh = h.clone();
    p.effect(
        Effect::new("info", "{of: Ref<Process>}",
                    "{pid: Int, parent: Int, name: Str, state: Str, started: Known<Num>, cpu: Num, rss: Int}")
            .action("proc.entry.read").target("of")
            .doc("pid, parent pid, program name, state, start time (epoch seconds), cpu seconds used, rss bytes."),
        move |_, args| {
            let (pid, st) = current(args.get("of")?.ref_id()?)?;
            Ok(Out::Value(Json::obj(&[
                ("pid", num(pid)),
                ("parent", num(st.ppid)),
                ("name", Json::Str(st.name.clone())),
                ("state", Json::str(state_name(st.state))),
                ("started", hh.started(&st)),
                ("cpu", num(st.cpu_ticks as f64 / hh.hz)),
                ("rss", num((st.rss_pages * hh.page) as f64)),
            ])))
        },
    );
    p.effect(
        Effect::new("argv", "{of: Ref<Process>}", "Known<List<Str>>").action("proc.argv.read").target("of")
            .doc("Its command line (may hold secrets: its own action, so a policy can show ps without it)."),
        |_, args| {
            let (pid, _) = current(args.get("of")?.ref_id()?)?;
            Ok(Out::Value(cmdline(pid)))
        },
    );
    p.effect(
        Effect::new("stop", "{of: Ref<Process>}", "Null").action("proc.stop").target("of")
            .doc("SIGTERM, if the pid still names the process that started at START (a pidfd: no reuse race)."),
        |_, args| {
            let id = args.get("of")?.ref_id()?;
            let (pid, start) = parse_id(id).ok_or_else(|| err("not_found", "not a process id"))?;
            if signal_process(pid, start, SIGTERM)? {
                Ok(Out::Value(Json::Null))
            } else {
                Err(err("not_found", &format!("process {id} has exited (or its pid is another process's now)")))
            }
        },
    );

    p.effect(
        Effect::new("search", "{query: Str}", "List<{ref: Any, title: Str}>").action("proc.search").domain()
            .doc("Processes whose program name contains the query (like pgrep), among those this context may see; \
                  their command lines too where it may read them (proc.argv.read, asked first)."),
        |ctx, args| {
            let q = args.get("query")?.as_str()?.to_string();
            let mut out = vec![];
            for pid in all_pids()? {
                let st = match read_stat(pid) {
                    Some(st) => st,
                    None => continue,
                };
                let id = format!("{pid}@{}", st.start);
                if !ctx.allows("proc.entry.read", "Process", &id) {
                    continue;
                }
                let mut hit = st.name.contains(&q);
                if !hit && ctx.allows("proc.argv.read", "Process", &id) {
                    if let Json::Obj(m) = cmdline(pid) {
                        if let Some(Json::Arr(xs)) = m.get("value") {
                            hit = xs.iter().any(|a| matches!(a, Json::Str(a) if a.contains(&q)));
                        }
                    }
                }
                if hit {
                    out.push(Json::obj(&[("ref", Json::reference("Process", &id)),
                                         ("title", Json::Str(format!("{pid} {}", st.name)))]));
                }
            }
            Ok(Out::Value(Json::Arr(out)))
        },
    );

    // ---- jobs
    let (j, n) = (jobs.clone(), next.clone());
    p.effect(
        Effect::new("exec", "{argv: List<Str>, cwd?: Str, env?: Map<Str>, clear_env?: Bool, stdin?: Str, pipe_stdin?: Bool}",
                    "{exec: Ref<Exec>, process: Known<Ref<Process>>, stdout: Ref<Output>, stderr: Ref<Output>}")
            .action("proc.exec")
            .doc("Start argv[0] (on PATH, or a path) with these arguments: never through a shell. Its own process \
                  group; env is added to (or, with clear_env, replaces) this provider's environment."),
        move |ctx, args| {
            let owner = ctx.principal.clone().unwrap_or_else(|| "_".into());
            if !valid_owner(&owner) {
                return Err(err("failed", "this principal's name can't name a job's owner ([A-Za-z0-9_.-], 64 max)"));
            }
            Ok(Out::Value(spawn(&j, &n, &owner, args)?))
        },
    );
    let j = jobs.clone();
    p.effect(
        Effect::new("status", "{of: Ref<Exec>}", STATUS).action("proc.entry.read").target("of"),
        move |_, args| with_job(&j, args.get("of")?.ref_id()?, |job| Ok(Out::Value(job.status()))),
    );
    let j = jobs.clone();
    p.effect(
        Effect::new("wait", "{of: Ref<Exec>, seconds: Num}", STATUS).action("proc.entry.read").target("of")
            .doc("Wait for it to exit, at most `seconds` (300 max), then its status (state says whether it did). \
                  The provider answers nothing else meanwhile."),
        move |_, args| {
            let secs = match args.get("seconds")? {
                Json::Num(s) => *s,
                _ => return Err(err("arg", "seconds is a number")),
            };
            with_job(&j, args.get("of")?.ref_id()?, |job| {
                wait_exit(job, secs);
                Ok(Out::Value(job.status()))
            })
        },
    );
    let j = jobs.clone();
    p.effect(
        Effect::new("exec_stat", "{of: Ref<Exec>}", STAT).action("proc.entry.read").target("of")
            .doc("kind dir (its outputs are its children), modified: when it ended (or started), name: N."),
        move |_, args| {
            let id = args.get("of")?.ref_id()?.to_string();
            with_job(&j, &id, |job| {
                let x = job.exit();
                let name = id.rsplit('/').next().unwrap_or("");
                Ok(Out::Value(stat_record("dir", unknown("a job's content is its outputs"),
                                          known(num(if x.done { x.ended } else { job.started })), name)))
            })
        },
    );
    let j = jobs.clone();
    p.effect(
        Effect::new("exec_list", "{of: Ref<Exec>}", ENTRIES).action("proc.tree.read").target("of")
            .doc("process (while it runs, if this context may see it), stderr, stdout."),
        move |ctx, args| {
            let id = args.get("of")?.ref_id()?.to_string();
            let (running, proc_id) = with_job(&j, &id, |job| Ok((!job.exit().done, job.process_id())))?;
            let mut out = vec![];
            if let (true, Some(pid)) = (running, proc_id) {
                if ctx.allows("proc.entry.read", "Process", &pid) {
                    out.push(entry("Process", &pid, "process", "other"));
                }
            }
            out.push(entry("Output", &format!("{id}/stderr"), "stderr", "file"));
            out.push(entry("Output", &format!("{id}/stdout"), "stdout", "file"));
            Ok(Out::Value(Json::Arr(out)))
        },
    );
    let j = jobs.clone();
    p.effect(
        Effect::new("exec_open", "{of: Ref<Exec>}", "Any").action("proc.content.read").target("of")
            .doc("Its stdout, as a byte stream (the same as opening OWNER/N/stdout)."),
        move |_, args| {
            let pipe = with_job(&j, args.get("of")?.ref_id()?, |job| Ok(job.out.clone()))?;
            Ok(Out::Reader(Box::new(PipeReader { pipe, off: 0 })))
        },
    );
    let j = jobs.clone();
    p.effect(
        Effect::new("exec_get", "{of: Ref<Exec>}", "Str").action("proc.content.read").target("of")
            .doc("Its stdout as text, once it has ended."),
        move |_, args| {
            let pipe = with_job(&j, args.get("of")?.ref_id()?, |job| Ok(job.out.clone()))?;
            Ok(Out::Value(Json::Str(read_all(&pipe)?)))
        },
    );
    let j = jobs.clone();
    p.effect(
        Effect::new("exec_stop", "{of: Ref<Exec>}", "Null").action("proc.stop").target("of")
            .doc("SIGTERM to its process group (nothing if it has exited)."),
        move |_, args| {
            with_job(&j, args.get("of")?.ref_id()?, |job| {
                if !job.exit().done {
                    // the group leader isn't reaped yet (its waiter marks it done first), so the pgid is still ours
                    if unsafe { kill(-(job.pid as i32), SIGTERM) } == 0 {
                        job.signals.push("TERM".into());
                    }
                }
                Ok(Out::Value(Json::Null))
            })
        },
    );
    let j = jobs.clone();
    p.effect(
        Effect::new("exec_remove", "{of: Ref<Exec>}", "Null").action("proc.entry.remove").target("of")
            .doc("Forget a job that has ended, with its output (stop it first)."),
        move |_, args| {
            let id = args.get("of")?.ref_id()?.to_string();
            with_job(&j, &id, |job| {
                if job.exit().done {
                    Ok(())
                } else {
                    Err(err("failed", &format!("job {id} is still running: stop it first")))
                }
            })?;
            j.borrow_mut().remove(&id);
            Ok(Out::Value(Json::Null))
        },
    );

    // ---- outputs
    let j = jobs.clone();
    p.effect(
        Effect::new("out_open", "{of: Ref<Output>}", "Any").action("proc.content.read").target("of")
            .doc("The stream from its start, following it until the program closes it."),
        move |_, args| {
            let (pipe, _) = output_pipe(&j, args.get("of")?.ref_id()?)?;
            Ok(Out::Reader(Box::new(PipeReader { pipe, off: 0 })))
        },
    );
    let j = jobs.clone();
    p.effect(
        Effect::new("out_open_at", "{of: Ref<Output>, offset: Int}", "Any").action("proc.content.read").target("of")
            .doc("The stream from byte `offset`."),
        move |_, args| {
            let (pipe, _) = output_pipe(&j, args.get("of")?.ref_id()?)?;
            let off = match args.get("offset")? {
                Json::Num(o) if *o >= 0.0 => *o as usize,
                _ => return Err(err("arg", "offset is a non-negative Int")),
            };
            Ok(Out::Reader(Box::new(PipeReader { pipe, off })))
        },
    );
    let j = jobs.clone();
    p.effect(
        Effect::new("out_get", "{of: Ref<Output>}", "Str").action("proc.content.read").target("of")
            .doc("The whole stream as text, once the program has closed it."),
        move |_, args| {
            let (pipe, _) = output_pipe(&j, args.get("of")?.ref_id()?)?;
            Ok(Out::Value(Json::Str(read_all(&pipe)?)))
        },
    );
    let j = jobs.clone();
    p.effect(
        Effect::new("out_stat", "{of: Ref<Output>}", STAT).action("proc.entry.read").target("of")
            .doc("kind file; size: the bytes so far (it grows while the program runs); modified: the last output."),
        move |_, args| {
            let (pipe, which) = output_pipe(&j, args.get("of")?.ref_id()?)?;
            let b = pipe.buf.lock().unwrap();
            let size = if b.dropped > 0 { unknown("longer than what is kept") } else { known(num(b.data.len() as f64)) };
            Ok(Out::Value(stat_record("file", size, known(num(b.modified)), &which)))
        },
    );

    let j = jobs.clone();
    p.effect(
        Effect::new("exec_create", "{of: Ref<Exec>}", "Any").action("proc.content.write").target("of")
            .doc("A writer into its stdin (a job started with pipe_stdin; once): closing it closes the program's stdin."),
        move |_, args| {
            let id = args.get("of")?.ref_id()?.to_string();
            let w = with_job(&j, &id, |job| job.stdin.take().ok_or_else(|| err("failed", &format!(
                "job {id} has no stdin to write (start it with pipe_stdin; it can be opened once)"))))?;
            Ok(Out::Writer(Box::new(StdinSink::new(w))))
        },
    );
    let j = jobs.clone();
    p.effect(
        Effect::new("out_bounds", "{of: Ref<Output>}", "{start: Int, end: Int}").action("proc.content.read")
            .target("of").doc("Retained: start 0 (nothing before is dropped), end: the bytes output so far."),
        move |_, args| {
            let (pipe, _) = output_pipe(&j, args.get("of")?.ref_id()?)?;
            let b = pipe.buf.lock().unwrap();
            Ok(Out::Value(Json::obj(&[("start", num(0.0)), ("end", num(b.data.len() as f64))])))
        },
    );
    let j = jobs.clone();
    p.effect(
        Effect::new("out_tail", "{of: Ref<Output>, offset: Int, follow: Bool}", "Any").action("proc.content.read")
            .target("of")
            .doc("Retained: {offset, data} items from offset; without follow, up to what is there now (no wait)."),
        move |_, args| {
            let (pipe, _) = output_pipe(&j, args.get("of")?.ref_id()?)?;
            let off = args.get("offset")?.as_i64()?.max(0) as usize;
            let follow = args.get("follow")?.as_bool()?;
            Ok(Out::Reader(Box::new(TailReader { pipe, off, follow })))
        },
    );

    for (t, i, ops) in [
        ("Processes", "cu.tree:Listable", ("list", "table_list")),
        ("Processes", "cu.entry:Stat", ("stat", "table_stat")),
        ("Process", "cu.tree:Listable", ("list", "children")),
        ("Process", "cu.entry:Stat", ("stat", "stat")),
        ("Process", "cu.proc:Stoppable", ("stop", "stop")),
        ("Process", "std.search:Searchable", ("search", "search")),
        ("Exec", "cu.tree:Listable", ("list", "exec_list")),
        ("Exec", "cu.entry:Stat", ("stat", "exec_stat")),
        ("Exec", "cu.content:Openable", ("open", "exec_open")),
        ("Exec", "std.content:Readable", ("get", "exec_get")),
        ("Exec", "cu.proc:Stoppable", ("stop", "exec_stop")),
        ("Exec", "cu.entry:Removable", ("remove", "exec_remove")),
        ("Output", "cu.content:Openable", ("open", "out_open")),
        ("Output", "std.stream:Replayable", ("open", "out_open")),
        ("Output", "std.stream:Seekable", ("open_at", "out_open_at")),
        ("Exec", "cu.content:Writable", ("create", "exec_create")),
        ("Output", "std.content:Readable", ("get", "out_get")),
        ("Output", "cu.entry:Stat", ("stat", "out_stat")),
    ] {
        p.implements(t, i, &[ops]);
    }
    p.implements("Output", "std.stream:Retained", &[("bounds", "out_bounds"), ("tail", "out_tail")]);
    p.serve();
    // the host is gone (stdin closed): what it started here, still running, goes with it
    for job in jobs.borrow().values() {
        if !job.exit().done {
            unsafe { kill(-(job.pid as i32), SIGTERM) };
        }
    }
}
