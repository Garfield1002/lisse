//! One HTTP exchange to one pinned address: http:// over std's TcpStream (HTTP/1.1, written here), https:// by
//! running curl (an argument array, no shell) with the address pinned by --resolve. Either way the answer is a
//! status, headers and a body read incrementally.
//!
//! Every wait observes the host's cancel (`Cancel`, the connection's token: it says whether the request being
//! served *then* is cancelled, so a stream's later read sees its own cancel): socket reads and writes wait in slices
//! of POLL, curl's output is read through a channel, and the lookup and the connection run on a thread that is
//! abandoned when the request is cancelled (it ends by its own bound). A cancelled request ends within ~POLL, so the
//! host never has to stop the provider (cancel_grace, docs/PROTOCOL.md).

use crate::url::Url;
use lisse_provider::Cancel;
use std::io::{self, BufRead, BufReader, Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::process::{Child, ChildStdout, Command, Stdio};
use std::sync::mpsc;
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

/// The bytes of an answer's heads, interim (1xx) ones included: one budget for the whole exchange.
pub const HEAD_MAX: usize = 64 << 10;
/// The bytes of a chunked body's trailers (read and ignored).
pub const TRAILERS_MAX: usize = 64 << 10;
/// The bytes of curl's stderr kept for a message (the rest is read and dropped).
const CURL_ERR_MAX: u64 = 8 << 10;
const EOF_BEFORE_ANSWER: &str = "the server closed the connection before answering";
pub const HEADERS_MAX: usize = 200;
pub const UA: &str = "lisse-cu-http/0.1";
/// How often a waiting read, write, lookup or connection looks at the host's cancel.
pub const POLL: Duration = Duration::from_millis(20);
/// The message of everything that stopped because the host cancelled the request.
pub const CANCELLED: &str = "cancelled by the host";

fn cancelled_io() -> io::Error {
    io::Error::other(CANCELLED) // (not Interrupted: read_until and the Body iterator would retry it)
}

/// `f` run on a thread of its own while the request isn't cancelled: its result, or None when the host cancelled
/// first (the thread is abandoned; `f` must be bounded on its own: a lookup, a connection with a timeout).
pub fn unless_cancelled<T: Send + 'static>(cancel: &Cancel, f: impl FnOnce() -> T + Send + 'static) -> Option<T> {
    let (tx, rx) = mpsc::sync_channel(1);
    std::thread::spawn(move || {
        let _ = tx.send(f());
    });
    loop {
        match rx.recv_timeout(POLL) {
            Ok(v) => return Some(v),
            Err(mpsc::RecvTimeoutError::Timeout) if !cancel.is_cancelled() => continue,
            Err(mpsc::RecvTimeoutError::Timeout) => return None,
            Err(mpsc::RecvTimeoutError::Disconnected) => panic!("the waiting thread panicked"),
        }
    }
}

pub struct Config {
    /// the longest wait for any one read or write (and for the connection)
    pub timeout: Duration,
    /// the longest a whole exchange may take, from the connection to the body's last byte (--max-time)
    pub max_time: Duration,
    pub curl: String,
    pub cacert: Option<String>,
}

pub struct Response {
    pub status: u16,
    pub reason: String,
    pub headers: Vec<(String, String)>, // names lower-cased
    pub body: Box<dyn Read>,
}

impl Response {
    pub fn header(&self, name: &str) -> Option<&str> {
        self.headers.iter().find(|(n, _)| n == name).map(|(_, v)| v.as_str())
    }
}

/// What a request asks for (PUT is `Upload`).
pub enum Method {
    Get,
    /// GET from a byte offset on (Range: bytes=N-)
    GetFrom(u64),
    Head,
}

impl Method {
    fn name(&self) -> &'static str {
        match self {
            Method::Get | Method::GetFrom(_) => "GET",
            Method::Head => "HEAD",
        }
    }
    fn range(&self) -> Option<String> {
        match self {
            Method::GetFrom(n) => Some(format!("bytes={n}-")),
            _ => None,
        }
    }
}

pub fn exchange(cfg: &Config, url: &Url, addr: SocketAddr, method: &Method, cancel: &Cancel)
                -> Result<Response, String> {
    if url.scheme == "https" {
        curl(cfg, url, addr, method, cancel)
    } else {
        plain(cfg, url, addr, method, cancel)
    }
}

// ------------------------------------------------------------------------------------------- http:// (std only)

/// A server's text quoted in a message or a value: control characters (a terminal's escape sequences, line breaks
/// that would forge a log line) shown as `?`, at most `max` bytes.
pub fn printable(s: &str, max: usize) -> String {
    clip(s, max).chars().map(|c| if c.is_control() { '?' } else { c }).collect()
}

/// At most `max` bytes of `s`, cut on a character boundary (for untrusted text quoted in a message).
const REASON_MAX: usize = 120; // bytes of a status line's reason phrase kept

pub fn clip(s: &str, max: usize) -> &str {
    let mut i = s.len().min(max);
    while !s.is_char_boundary(i) {
        i -= 1;
    }
    &s[..i]
}

/// How long the next slice of a wait may be: Err when the request is cancelled, the exchange is past `deadline`
/// (--max-time) or nothing came for `idle` (--timeout) since `since`.
fn slice(cancel: &Cancel, since: Instant, idle: Duration, deadline: Instant) -> io::Result<Duration> {
    if cancel.is_cancelled() {
        return Err(cancelled_io());
    }
    let now = Instant::now();
    let left = deadline.saturating_duration_since(now);
    if left.is_zero() {
        return Err(io::Error::new(io::ErrorKind::TimedOut, "the exchange took longer than --max-time"));
    }
    let idle_left = idle.saturating_sub(now - since);
    if idle_left.is_zero() {
        return Err(io::Error::new(io::ErrorKind::TimedOut, "nothing came for --timeout"));
    }
    Ok(POLL.min(left).min(idle_left))
}

fn would_block(e: &io::Error) -> bool {
    matches!(e.kind(), io::ErrorKind::WouldBlock | io::ErrorKind::TimedOut)
}

/// A connection read under three bounds: no read waits more than `idle` (--timeout), nothing is read past
/// `deadline` (--max-time, for the whole exchange), and a read stops when the host cancels the request. Every
/// reader above it (heads, Content-Length, chunked, until close) is bounded by it, so a server dripping a byte a
/// second can't hold the provider, and a cancelled request ends at once.
struct Timed {
    s: TcpStream,
    idle: Duration,
    deadline: Instant,
    cancel: Cancel,
}

impl Read for Timed {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        let since = Instant::now();
        loop {
            self.s.set_read_timeout(Some(slice(&self.cancel, since, self.idle, self.deadline)?))?;
            match (&self.s).read(buf) {
                Err(e) if would_block(&e) => continue,
                r => return r,
            }
        }
    }
}

/// All of `b` sent, under the same bounds as `Timed` (each write waits at most `idle`; cancel seen within POLL).
fn send_all(s: &TcpStream, mut b: &[u8], idle: Duration, deadline: Instant, cancel: &Cancel) -> io::Result<()> {
    let mut since = Instant::now();
    while !b.is_empty() {
        s.set_write_timeout(Some(slice(cancel, since, idle, deadline)?))?;
        match (&*s).write(b) {
            Ok(0) => return Err(io::ErrorKind::WriteZero.into()),
            Ok(n) => {
                b = &b[n..];
                since = Instant::now();
            }
            Err(e) if would_block(&e) || e.kind() == io::ErrorKind::Interrupted => continue,
            Err(e) => return Err(e),
        }
    }
    Ok(())
}

fn connect(cfg: &Config, addr: SocketAddr, cancel: &Cancel) -> Result<TcpStream, String> {
    let t = cfg.timeout;
    let s = unless_cancelled(cancel, move || TcpStream::connect_timeout(&addr, t))
        .ok_or(CANCELLED)?
        .map_err(|e| format!("connect {addr}: {e}"))?;
    Ok(s)
}

fn plain(cfg: &Config, url: &Url, addr: SocketAddr, method: &Method, cancel: &Cancel) -> Result<Response, String> {
    let deadline = Instant::now() + cfg.max_time;
    let s = connect(cfg, addr, cancel)?;
    let range = method.range().map(|r| format!("Range: {r}\r\n")).unwrap_or_default();
    let req = format!(
        "{} {} HTTP/1.1\r\nHost: {}\r\nUser-Agent: {UA}\r\nAccept: */*\r\nAccept-Encoding: identity\r\n{range}Connection: close\r\n\r\n",
        method.name(), url.target, url.authority()
    );
    send_all(&s, req.as_bytes(), cfg.timeout, deadline, cancel).map_err(|e| format!("send: {e}"))?;
    let mut r = BufReader::with_capacity(64 << 10, Timed { s, idle: cfg.timeout, deadline, cancel: cancel.clone() });
    let mut budget = HEAD_MAX; // shared by every head of the exchange: endless 1xx answers run out of it
    loop {
        let (status, reason, headers) = read_head(&mut r, &mut budget, deadline)?;
        if (100..200).contains(&status) {
            if status == 101 {
                return Err("the server switched protocols".into());
            }
            continue; // an interim answer: the real one follows
        }
        let no_body = matches!(method, Method::Head) || status == 204 || status == 304;
        let body: Box<dyn Read> = if no_body {
            Box::new(io::empty())
        } else {
            framed(r, &headers)?
        };
        return Ok(Response { status, reason, headers, body });
    }
}

/// One answer head: the status line and the headers (obsolete line folding refused). `budget`: the head bytes the
/// exchange has left (taken from by every head, interim ones too); `deadline`: checked before every line (the
/// reader below bounds each read too, for http://; curl is bounded by its own --max-time).
fn read_head(r: &mut impl BufRead, budget: &mut usize, deadline: Instant)
             -> Result<(u16, String, Vec<(String, String)>), String> {
    let mut line = Vec::new();
    let mut next = |r: &mut dyn BufRead, line: &mut Vec<u8>| -> Result<String, String> {
        if Instant::now() >= deadline {
            return Err("the answer took longer than --max-time".into());
        }
        line.clear();
        let n = r.take(*budget as u64 + 1).read_until(b'\n', line)
            .map_err(|e| format!("reading the answer: {e}"))?;
        if n == 0 {
            return Err(EOF_BEFORE_ANSWER.into());
        }
        if n > *budget || !line.ends_with(b"\n") {
            return Err("answer heads over 64 KiB".into());
        }
        *budget -= n;
        let s = String::from_utf8_lossy(line).trim_end_matches(['\r', '\n']).to_string();
        Ok(s)
    };
    let first = next(r, &mut line)?;
    let (status, reason) = status_line(&first)?;
    let mut headers = vec![];
    loop {
        let l = next(r, &mut line)?;
        if l.is_empty() {
            break;
        }
        if l.starts_with(' ') || l.starts_with('\t') {
            return Err("a folded header line".into());
        }
        let (n, v) = l.split_once(':').ok_or("a header line without a colon")?;
        if n.is_empty() || !n.bytes().all(|c| c.is_ascii_graphic()) {
            return Err("a malformed header name".into());
        }
        headers.push((n.to_ascii_lowercase(), v.trim().to_string()));
        if headers.len() > HEADERS_MAX {
            return Err("over 200 headers".into());
        }
    }
    Ok((status, reason, headers))
}

fn status_line(l: &str) -> Result<(u16, String), String> {
    let mut it = l.splitn(3, ' ');
    let v = it.next().unwrap_or("");
    if !v.starts_with("HTTP/") {
        return Err(format!("not an HTTP answer: {:?}", clip(l, 60)));
    }
    let code = it.next().unwrap_or("");
    if code.len() != 3 || !code.bytes().all(|c| c.is_ascii_digit()) {
        return Err("a malformed status code".into());
    }
    Ok((code.parse().unwrap(), printable(it.next().unwrap_or(""), REASON_MAX)))
}

/// The body as its framing says: chunked, Content-Length, or until the connection closes. Anything ambiguous
/// (both, several different lengths, another transfer coding) is refused.
fn framed<R: BufRead + 'static>(r: R, headers: &[(String, String)]) -> Result<Box<dyn Read>, String> {
    let te: Vec<&str> = headers.iter().filter(|(n, _)| n == "transfer-encoding").map(|(_, v)| v.as_str()).collect();
    let cl = content_length(headers)?;
    if !te.is_empty() {
        if te.len() != 1 || !te[0].eq_ignore_ascii_case("chunked") {
            return Err(format!("a transfer coding other than chunked: {:?}", te.join(", ")));
        }
        if cl.is_some() {
            return Err("both Transfer-Encoding and Content-Length".into());
        }
        return Ok(Box::new(Chunked { r, left: 0, done: false, started: false, trailers: 0 }));
    }
    match cl {
        Some(n) => Ok(Box::new(Exact { r, left: n })),
        None => Ok(Box::new(r)),
    }
}

pub fn content_length(headers: &[(String, String)]) -> Result<Option<u64>, String> {
    let mut found: Option<u64> = None;
    for (n, v) in headers {
        if n != "content-length" {
            continue;
        }
        for part in v.split(',') {
            let p = part.trim();
            if p.is_empty() || p.len() > 18 || !p.bytes().all(|c| c.is_ascii_digit()) {
                return Err(format!("a malformed Content-Length {v:?}"));
            }
            let x: u64 = p.parse().unwrap();
            if found.is_some_and(|f| f != x) {
                return Err("different Content-Length values".into());
            }
            found = Some(x);
        }
    }
    Ok(found)
}

struct Exact<R> {
    r: R,
    left: u64,
}

impl<R: Read> Read for Exact<R> {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        if self.left == 0 {
            return Ok(0);
        }
        let n = buf.len().min(self.left.min(usize::MAX as u64) as usize);
        let got = self.r.read(&mut buf[..n])?;
        if got == 0 {
            return Err(io::Error::new(io::ErrorKind::UnexpectedEof,
                                      format!("the body was cut: {} bytes missing", self.left)));
        }
        self.left -= got as u64;
        Ok(got)
    }
}

struct Chunked<R> {
    r: R,
    left: u64,
    done: bool,
    started: bool,
    trailers: usize,
}

impl<R: BufRead> Chunked<R> {
    fn line(&mut self) -> io::Result<String> {
        let mut l = Vec::new();
        let n = (&mut self.r).take(4097).read_until(b'\n', &mut l)?;
        if n == 0 || !l.ends_with(b"\n") {
            return Err(io::Error::new(io::ErrorKind::UnexpectedEof, "the chunked body was cut"));
        }
        Ok(String::from_utf8_lossy(&l).trim_end_matches(['\r', '\n']).to_string())
    }
}

impl<R: BufRead> Read for Chunked<R> {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        if self.done {
            return Ok(0);
        }
        if self.left == 0 {
            if self.started {
                let l = self.line()?; // the CRLF after a chunk's data
                if !l.is_empty() {
                    return Err(io::Error::new(io::ErrorKind::InvalidData, "a chunk longer than it said"));
                }
            }
            self.started = true;
            let l = self.line()?;
            let size = l.split(';').next().unwrap_or("").trim();
            if size.is_empty() || size.len() > 15 || !size.bytes().all(|c| c.is_ascii_hexdigit()) {
                return Err(io::Error::new(io::ErrorKind::InvalidData, "a malformed chunk size"));
            }
            self.left = u64::from_str_radix(size, 16).unwrap();
            if self.left == 0 {
                loop {
                    // trailers, ignored, up to the empty line (TRAILERS_MAX bytes: an endless list is refused)
                    let l = self.line()?;
                    if l.is_empty() {
                        break;
                    }
                    self.trailers += l.len() + 2;
                    if self.trailers > TRAILERS_MAX {
                        return Err(io::Error::new(io::ErrorKind::InvalidData, "trailers over 64 KiB"));
                    }
                }
                self.done = true;
                return Ok(0);
            }
        }
        let n = buf.len().min(self.left.min(usize::MAX as u64) as usize);
        let got = self.r.read(&mut buf[..n])?;
        if got == 0 {
            return Err(io::Error::new(io::ErrorKind::UnexpectedEof, "the chunked body was cut"));
        }
        self.left -= got as u64;
        Ok(got)
    }
}

// --------------------------------------------------------------------------------------------- https:// (curl)

/// curl's own behaviour switched off: no config file (-q, first), no redirects (each hop is authorized here), no
/// proxy (the environment is cleared too), no globbing, the path as given (it's already canonical), no other
/// protocol, the address pinned (--resolve: the connection goes to the address that was authorized), no decoding of
/// the body's transfer coding (HTTP/1.1, --raw: the body is framed here, as over http://).
fn curl_command(cfg: &Config, url: &Url, addr: SocketAddr) -> Command {
    let host = match &url.host {
        crate::url::Host::Name(n) => n.clone(),
        _ => url.host_text(),
    };
    let ip = match addr {
        SocketAddr::V4(a) => a.ip().to_string(),
        SocketAddr::V6(a) => format!("[{}]", a.ip()),
    };
    let secs = cfg.timeout.as_secs().max(1).to_string();
    // the whole transfer (a server dripping a byte a second passes --speed-limit 1, not --max-time)
    let max = format!("{:.3}", cfg.max_time.as_secs_f64().max(0.001));
    let mut cmd = Command::new(&cfg.curl);
    cmd.arg("-q")
        .args(["--silent", "--show-error", "--include", "--globoff", "--path-as-is", "--max-redirs", "0"])
        // the body as the server framed it, read as http:// reads it (`framed`): with --include, curl would write a
        // chunked answer's trailers into its output after the body, and would accept an ambiguous framing
        .args(["--http1.1", "--raw"])
        .args(["--proto", "=https", "--noproxy", "*", "--connect-timeout", &secs])
        .args(["--speed-limit", "1", "--speed-time", &secs, "--max-time", &max])
        .args(["--resolve", &format!("{host}:{}:{ip}", url.port)])
        .args(["-H", &format!("User-Agent: {UA}"), "-H", "Accept-Encoding: identity"]);
    if let Some(ca) = &cfg.cacert {
        cmd.args(["--cacert", ca]);
    }
    cmd.env_clear().env("PATH", std::env::var("PATH").unwrap_or_default());
    cmd
}

/// curl started: its stderr drained on a thread from the start (a curl writing much to it never blocks, and
/// waiting for its exit never deadlocks on it), the first CURL_ERR_MAX bytes kept for the message.
fn spawn_curl(cmd: &mut Command) -> Result<(Child, JoinHandle<String>), String> {
    let mut child = cmd.spawn().map_err(|e| format!("running curl: {e}"))?;
    let mut e = child.stderr.take().unwrap();
    let err = std::thread::spawn(move || {
        let mut b = Vec::new();
        let _ = (&mut e).take(CURL_ERR_MAX).read_to_end(&mut b);
        let _ = io::copy(&mut e, &mut io::sink());
        String::from_utf8_lossy(&b).into_owned()
    });
    Ok((child, err))
}

/// curl's output, read on a thread of its own into a small channel, so that a read waits in slices and sees the
/// host's cancel (a pipe has no read timeout in std). Dropped: the thread's next send fails and it ends (curl is
/// killed by whoever holds it).
struct Pumped {
    rx: mpsc::Receiver<io::Result<Vec<u8>>>,
    buf: Vec<u8>,
    pos: usize,
    cancel: Cancel,
}

impl Pumped {
    fn new(mut out: ChildStdout, cancel: Cancel) -> Pumped {
        let (tx, rx) = mpsc::sync_channel(4);
        std::thread::spawn(move || loop {
            let mut b = vec![0u8; 64 << 10];
            match out.read(&mut b) {
                Ok(0) => return,
                Ok(n) => {
                    b.truncate(n);
                    if tx.send(Ok(b)).is_err() {
                        return;
                    }
                }
                Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
                Err(e) => {
                    let _ = tx.send(Err(e));
                    return;
                }
            }
        });
        Pumped { rx, buf: vec![], pos: 0, cancel }
    }
}

impl Read for Pumped {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        while self.pos == self.buf.len() {
            match self.rx.recv_timeout(POLL) {
                Ok(Ok(b)) => {
                    self.buf = b;
                    self.pos = 0;
                }
                Ok(Err(e)) => return Err(e),
                Err(mpsc::RecvTimeoutError::Timeout) if self.cancel.is_cancelled() => return Err(cancelled_io()),
                Err(mpsc::RecvTimeoutError::Timeout) => continue, // (curl bounds its own waits: --max-time)
                Err(mpsc::RecvTimeoutError::Disconnected) => return Ok(0),
            }
        }
        let n = buf.len().min(self.buf.len() - self.pos);
        buf[..n].copy_from_slice(&self.buf[self.pos..self.pos + n]);
        self.pos += n;
        Ok(n)
    }
}

fn curl(cfg: &Config, url: &Url, addr: SocketAddr, method: &Method, cancel: &Cancel) -> Result<Response, String> {
    let deadline = Instant::now() + cfg.max_time;
    let mut cmd = curl_command(cfg, url, addr);
    if matches!(method, Method::Head) {
        cmd.arg("--head");
    }
    if let Some(r) = method.range() {
        cmd.args(["-H", &format!("Range: {r}")]);
    }
    cmd.arg("--url").arg(url.text());
    cmd.stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::piped());
    let (mut child, err) = spawn_curl(&mut cmd)?;
    let out = child.stdout.take().unwrap();
    let mut r = BufReader::with_capacity(64 << 10, Pumped::new(out, cancel.clone()));
    let mut budget = HEAD_MAX;
    let head = loop {
        match read_head(&mut r, &mut budget, deadline) {
            Ok((s, _, _)) if (100..200).contains(&s) && s != 101 => continue,
            Ok(h) => break Ok(h),
            Err(e) => break Err(e),
        }
    };
    let (status, reason, headers) = match head {
        Ok(h) => h,
        Err(e) => {
            // Refused here while curl may still be sending (a head too big, then a body), or cancelled: curl is
            // stopped and its output dropped before it is waited for (waiting first, with the pipe full, would never
            // end). Only when curl itself ended the output (it failed: couldn't connect, TLS...) is its own message
            // the news.
            drop(r);
            let ended_by_curl = e == EOF_BEFORE_ANSWER;
            if !ended_by_curl {
                let _ = child.kill();
            }
            return Err(finish(&mut child, Some(err)).err().filter(|_| ended_by_curl).unwrap_or(e));
        }
    };
    let no_body = matches!(method, Method::Head) || status == 204 || status == 304;
    let body: Box<dyn Read> = if no_body {
        Box::new(io::empty())
    } else {
        match framed(r, &headers) {
            Ok(b) => b,
            Err(e) => {
                let _ = child.kill();
                let _ = finish(&mut child, None);
                return Err(e);
            }
        }
    };
    Ok(Response { status, reason, headers, body: Box::new(CurlBody { r: body, child: Some(child), err: Some(err) }) })
}

/// curl's exit: Ok, or its own message (stderr) when it failed.
fn finish(child: &mut Child, err: Option<JoinHandle<String>>) -> Result<(), String> {
    let st = child.wait().map_err(|e| e.to_string())?;
    if st.success() {
        return Ok(());
    }
    let err = err.and_then(|h| h.join().ok()).unwrap_or_default();
    match st.code() {
        Some(7) => Err(format!("connect (curl): {}", err.trim())), // couldn't connect: the next address may do
        Some(28) => Err(format!("curl: over --max-time or --timeout: {}", err.trim())),
        c => Err(format!("curl failed ({}): {}", c.unwrap_or(-1), err.trim())),
    }
}

struct CurlBody {
    r: Box<dyn Read>, // curl's output after the head, framed
    child: Option<Child>,
    err: Option<JoinHandle<String>>,
}

impl Read for CurlBody {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        let n = self.r.read(buf)?;
        if n == 0 {
            if let Some(mut c) = self.child.take() {
                // the end of curl's output is the end of the body only if curl says it went well (exit 18: cut)
                finish(&mut c, self.err.take()).map_err(|e| io::Error::new(io::ErrorKind::UnexpectedEof, e))?;
            }
        }
        Ok(n)
    }
}

impl Drop for CurlBody {
    fn drop(&mut self) {
        if let Some(mut c) = self.child.take() {
            let _ = c.kill(); // closed before the end: stop the transfer
            let _ = c.wait();
        }
    }
}

// ------------------------------------------------------------------------------------------------- PUT (upload)

/// A PUT whose body is written as the program writes it: chunked over http://, curl's stdin over https://. The
/// answer is read once the body is complete (`finish`).
pub enum Upload {
    Plain { s: TcpStream, idle: Duration, deadline: Instant, cancel: Cancel },
    Curl {
        child: Child,
        stdin: Option<std::process::ChildStdin>,
        out: Option<JoinHandle<Vec<u8>>>,
        err: Option<JoinHandle<String>>,
        cancel: Cancel,
    },
}

pub type Head = (u16, String, Vec<(String, String)>);

impl Upload {
    pub fn start(cfg: &Config, url: &Url, addr: SocketAddr, cancel: &Cancel) -> Result<Upload, String> {
        let deadline = Instant::now() + cfg.max_time;
        let cancel = cancel.clone();
        if url.scheme == "http" {
            let s = connect(cfg, addr, &cancel)?;
            let req = format!(
                "PUT {} HTTP/1.1\r\nHost: {}\r\nUser-Agent: {UA}\r\nAccept: */*\r\nContent-Type: application/octet-stream\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n",
                url.target, url.authority()
            );
            send_all(&s, req.as_bytes(), cfg.timeout, deadline, &cancel).map_err(|e| format!("send: {e}"))?;
            return Ok(Upload::Plain { s, idle: cfg.timeout, deadline, cancel });
        }
        let mut cmd = curl_command(cfg, url, addr);
        cmd.args(["--upload-file", "-", "-H", "Expect:", "-H", "Content-Type: application/octet-stream"]);
        cmd.arg("--url").arg(url.text());
        cmd.stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped());
        let (mut child, err) = spawn_curl(&mut cmd)?;
        let stdin = child.stdin.take();
        let mut stdout = child.stdout.take().unwrap();
        // drained on a thread: a server that answers before the body is whole must not block curl (and us)
        let out = std::thread::spawn(move || {
            let mut b = Vec::new();
            let _ = (&mut stdout).take(HEAD_MAX as u64 * 4).read_to_end(&mut b);
            let _ = io::copy(&mut stdout, &mut io::sink());
            b
        });
        Ok(Upload::Curl { child, stdin, out: Some(out), err: Some(err), cancel })
    }

    pub fn write(&mut self, b: &[u8]) -> Result<(), String> {
        if b.is_empty() {
            return Ok(()); // (a chunk of 0 bytes would end the body)
        }
        match self {
            Upload::Plain { s, idle, deadline, cancel } => {
                let mut frame = format!("{:X}\r\n", b.len()).into_bytes();
                frame.extend_from_slice(b);
                frame.extend_from_slice(b"\r\n");
                send_all(s, &frame, *idle, *deadline, cancel).map_err(|e| format!("sending the body: {e}"))
            }
            // (a blocking pipe: a write waits while curl doesn't read, which curl bounds by --timeout through
            // --speed-time; the host's cancel isn't seen meanwhile)
            Upload::Curl { stdin, .. } => {
                stdin.as_mut().ok_or("closed")?.write_all(b).map_err(|e| format!("sending the body to curl: {e}"))
            }
        }
    }

    /// The body is complete: the server's answer.
    pub fn finish(self) -> Result<Head, String> {
        match self {
            Upload::Plain { s, idle, deadline, cancel } => {
                send_all(&s, b"0\r\n\r\n", idle, deadline, &cancel).map_err(|e| format!("sending the body: {e}"))?;
                let mut r = BufReader::new(Timed { s, idle, deadline, cancel });
                let mut budget = HEAD_MAX;
                loop {
                    let h = read_head(&mut r, &mut budget, deadline)?;
                    if !(100..200).contains(&h.0) {
                        return Ok(h);
                    }
                }
            }
            Upload::Curl { mut child, stdin, mut out, err, cancel } => {
                drop(stdin); // the end of the body
                let o = out.take().unwrap();
                while !o.is_finished() {
                    if cancel.is_cancelled() {
                        let _ = child.kill(); // (its output ends: the thread draining it too)
                        let _ = child.wait();
                        let _ = o.join();
                        return Err(CANCELLED.into());
                    }
                    std::thread::sleep(POLL);
                }
                let bytes = o.join().unwrap_or_default();
                finish(&mut child, err)?;
                let mut r = io::Cursor::new(bytes);
                let mut budget = HEAD_MAX;
                let far = Instant::now() + Duration::from_secs(3600); // (in memory already: no wait)
                loop {
                    let h = read_head(&mut r, &mut budget, far)?;
                    if !(100..200).contains(&h.0) {
                        return Ok(h);
                    }
                }
            }
        }
    }

    /// Abandoned: the connection is dropped before the last chunk, so the server never sees a complete body.
    pub fn abort(self) {
        match self {
            Upload::Plain { s, .. } => {
                let _ = s.shutdown(std::net::Shutdown::Both);
            }
            Upload::Curl { mut child, stdin, out, .. } => {
                let _ = child.kill();
                drop(stdin);
                let _ = child.wait();
                if let Some(o) = out {
                    let _ = o.join();
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn clip_cuts_on_a_character_boundary() {
        let l = format!("{}é rest", "x".repeat(59)); // 'é' is bytes 59..61: byte 60 is inside it
        assert_eq!(clip(&l, 60), "x".repeat(59));
        assert_eq!(clip("abc", 60), "abc");
        assert_eq!(clip("éé", 1), "");
        assert!(status_line(&l).is_err()); // (it used to panic slicing at 60)
    }

    #[test]
    fn interim_heads_share_one_budget() {
        let mut flood = b"HTTP/1.1 100 Continue\r\n\r\n".repeat(5000);
        flood.extend_from_slice(b"HTTP/1.1 200 OK\r\n\r\n");
        let mut r = io::Cursor::new(flood);
        let mut budget = HEAD_MAX;
        let far = Instant::now() + Duration::from_secs(60);
        let err = loop {
            match read_head(&mut r, &mut budget, far) {
                Ok((100, _, _)) => continue,
                Ok(h) => panic!("got through: {}", h.0),
                Err(e) => break e,
            }
        };
        assert!(err.contains("64 KiB"), "{err}");
    }
}
