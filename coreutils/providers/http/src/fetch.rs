//! One HTTP exchange to one pinned address: http:// over std's TcpStream (HTTP/1.1, written here), https:// by
//! running curl (an argument array, no shell) with the address pinned by --resolve. Either way the answer is a
//! status, headers and a body read incrementally.

use crate::url::Url;
use std::io::{self, BufRead, BufReader, Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::process::{Child, ChildStdout, Command, Stdio};
use std::time::Duration;

pub const HEAD_MAX: usize = 64 << 10;
pub const HEADERS_MAX: usize = 200;
pub const UA: &str = "lisse-cu-http/0.1";

pub struct Config {
    pub timeout: Duration,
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

pub fn exchange(cfg: &Config, url: &Url, addr: SocketAddr, method: &Method) -> Result<Response, String> {
    if url.scheme == "https" {
        curl(cfg, url, addr, method)
    } else {
        plain(cfg, url, addr, method)
    }
}

// ------------------------------------------------------------------------------------------- http:// (std only)

fn plain(cfg: &Config, url: &Url, addr: SocketAddr, method: &Method) -> Result<Response, String> {
    let s = TcpStream::connect_timeout(&addr, cfg.timeout).map_err(|e| format!("connect {addr}: {e}"))?;
    s.set_read_timeout(Some(cfg.timeout)).ok();
    s.set_write_timeout(Some(cfg.timeout)).ok();
    let range = method.range().map(|r| format!("Range: {r}\r\n")).unwrap_or_default();
    let req = format!(
        "{} {} HTTP/1.1\r\nHost: {}\r\nUser-Agent: {UA}\r\nAccept: */*\r\nAccept-Encoding: identity\r\n{range}Connection: close\r\n\r\n",
        method.name(), url.target, url.authority()
    );
    (&s).write_all(req.as_bytes()).map_err(|e| format!("send: {e}"))?;
    let mut r = BufReader::with_capacity(64 << 10, s);
    loop {
        let (status, reason, headers) = read_head(&mut r)?;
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

/// One answer head: the status line and the headers (obsolete line folding refused).
fn read_head(r: &mut impl BufRead) -> Result<(u16, String, Vec<(String, String)>), String> {
    let mut total = 0;
    let mut line = Vec::new();
    let mut next = |r: &mut dyn BufRead, line: &mut Vec<u8>| -> Result<String, String> {
        line.clear();
        let n = r.take((HEAD_MAX - total.min(HEAD_MAX)) as u64 + 1).read_until(b'\n', line)
            .map_err(|e| format!("reading the answer: {e}"))?;
        total += n;
        if n == 0 {
            return Err("the server closed the connection before answering".into());
        }
        if total > HEAD_MAX || !line.ends_with(b"\n") {
            return Err("an answer head over 64 KiB".into());
        }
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
        return Err(format!("not an HTTP answer: {:?}", &l[..l.len().min(60)]));
    }
    let code = it.next().unwrap_or("");
    if code.len() != 3 || !code.bytes().all(|c| c.is_ascii_digit()) {
        return Err("a malformed status code".into());
    }
    Ok((code.parse().unwrap(), it.next().unwrap_or("").to_string()))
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
        return Ok(Box::new(Chunked { r, left: 0, done: false, started: false }));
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
                    // trailers, ignored, up to the empty line
                    if self.line()?.is_empty() {
                        break;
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
/// protocol, the address pinned (--resolve: the connection goes to the address that was authorized).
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
    let mut cmd = Command::new(&cfg.curl);
    cmd.arg("-q")
        .args(["--silent", "--show-error", "--include", "--globoff", "--path-as-is", "--max-redirs", "0"])
        .args(["--proto", "=https", "--noproxy", "*", "--connect-timeout", &secs])
        .args(["--speed-limit", "1", "--speed-time", &secs])
        .args(["--resolve", &format!("{host}:{}:{ip}", url.port)])
        .args(["-H", &format!("User-Agent: {UA}"), "-H", "Accept-Encoding: identity"]);
    if let Some(ca) = &cfg.cacert {
        cmd.args(["--cacert", ca]);
    }
    cmd.env_clear().env("PATH", std::env::var("PATH").unwrap_or_default());
    cmd
}

fn curl(cfg: &Config, url: &Url, addr: SocketAddr, method: &Method) -> Result<Response, String> {
    let mut cmd = curl_command(cfg, url, addr);
    if matches!(method, Method::Head) {
        cmd.arg("--head");
    }
    if let Some(r) = method.range() {
        cmd.args(["-H", &format!("Range: {r}")]);
    }
    cmd.arg("--url").arg(url.text());
    cmd.stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::piped());
    let mut child = cmd.spawn().map_err(|e| format!("running curl: {e}"))?;
    let out = child.stdout.take().unwrap();
    let mut r = BufReader::with_capacity(64 << 10, out);
    let head = loop {
        match read_head(&mut r) {
            Ok((s, _, _)) if (100..200).contains(&s) && s != 101 => continue,
            Ok(h) => break Ok(h),
            Err(e) => break Err(e),
        }
    };
    let (status, reason, headers) = match head {
        Ok(h) => h,
        Err(e) => {
            let msg = finish(&mut child).err().unwrap_or(e);
            return Err(msg);
        }
    };
    Ok(Response { status, reason, headers, body: Box::new(CurlBody { r, child: Some(child) }) })
}

/// curl's exit: Ok, or its own message (stderr) when it failed.
fn finish(child: &mut Child) -> Result<(), String> {
    let st = child.wait().map_err(|e| e.to_string())?;
    if st.success() {
        return Ok(());
    }
    let mut err = String::new();
    if let Some(mut e) = child.stderr.take() {
        let _ = e.read_to_string(&mut err);
    }
    match st.code() {
        Some(7) => Err(format!("connect (curl): {}", err.trim())), // couldn't connect: the next address may do
        c => Err(format!("curl failed ({}): {}", c.unwrap_or(-1), err.trim())),
    }
}

struct CurlBody {
    r: BufReader<ChildStdout>,
    child: Option<Child>,
}

impl Read for CurlBody {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        let n = self.r.read(buf)?;
        if n == 0 {
            if let Some(mut c) = self.child.take() {
                // the end of curl's output is the end of the body only if curl says it went well (exit 18: cut)
                finish(&mut c).map_err(|e| io::Error::new(io::ErrorKind::UnexpectedEof, e))?;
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
    Plain(TcpStream),
    Curl { child: Child, stdin: Option<std::process::ChildStdin>, out: Option<std::thread::JoinHandle<Vec<u8>>> },
}

pub type Head = (u16, String, Vec<(String, String)>);

impl Upload {
    pub fn start(cfg: &Config, url: &Url, addr: SocketAddr) -> Result<Upload, String> {
        if url.scheme == "http" {
            let s = TcpStream::connect_timeout(&addr, cfg.timeout).map_err(|e| format!("connect {addr}: {e}"))?;
            s.set_read_timeout(Some(cfg.timeout)).ok();
            s.set_write_timeout(Some(cfg.timeout)).ok();
            let req = format!(
                "PUT {} HTTP/1.1\r\nHost: {}\r\nUser-Agent: {UA}\r\nAccept: */*\r\nContent-Type: application/octet-stream\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n",
                url.target, url.authority()
            );
            (&s).write_all(req.as_bytes()).map_err(|e| format!("send: {e}"))?;
            return Ok(Upload::Plain(s));
        }
        let mut cmd = curl_command(cfg, url, addr);
        cmd.args(["--upload-file", "-", "-H", "Expect:", "-H", "Content-Type: application/octet-stream"]);
        cmd.arg("--url").arg(url.text());
        cmd.stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped());
        let mut child = cmd.spawn().map_err(|e| format!("running curl: {e}"))?;
        let stdin = child.stdin.take();
        let mut stdout = child.stdout.take().unwrap();
        // drained on a thread: a server that answers before the body is whole must not block curl (and us)
        let out = std::thread::spawn(move || {
            let mut b = Vec::new();
            let _ = (&mut stdout).take(HEAD_MAX as u64 * 4).read_to_end(&mut b);
            let _ = io::copy(&mut stdout, &mut io::sink());
            b
        });
        Ok(Upload::Curl { child, stdin, out: Some(out) })
    }

    pub fn write(&mut self, b: &[u8]) -> Result<(), String> {
        if b.is_empty() {
            return Ok(()); // (a chunk of 0 bytes would end the body)
        }
        match self {
            Upload::Plain(s) => {
                let mut frame = format!("{:X}\r\n", b.len()).into_bytes();
                frame.extend_from_slice(b);
                frame.extend_from_slice(b"\r\n");
                (&*s).write_all(&frame).map_err(|e| format!("sending the body: {e}"))
            }
            Upload::Curl { stdin, .. } => {
                stdin.as_mut().ok_or("closed")?.write_all(b).map_err(|e| format!("sending the body to curl: {e}"))
            }
        }
    }

    /// The body is complete: the server's answer.
    pub fn finish(self) -> Result<Head, String> {
        match self {
            Upload::Plain(s) => {
                (&s).write_all(b"0\r\n\r\n").map_err(|e| format!("sending the body: {e}"))?;
                let mut r = BufReader::new(s);
                loop {
                    let h = read_head(&mut r)?;
                    if !(100..200).contains(&h.0) {
                        return Ok(h);
                    }
                }
            }
            Upload::Curl { mut child, stdin, mut out } => {
                drop(stdin); // the end of the body
                let bytes = out.take().unwrap().join().unwrap_or_default();
                finish(&mut child)?;
                let mut r = io::Cursor::new(bytes);
                loop {
                    let h = read_head(&mut r)?;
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
            Upload::Plain(s) => {
                let _ = s.shutdown(std::net::Shutdown::Both);
            }
            Upload::Curl { mut child, stdin, out } => {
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
