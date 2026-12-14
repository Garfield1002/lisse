//! cu-http: URLs as resources (coreutils/PLAN.md). `Url` is an http(s) URL in one canonical form (url.rs);
//! `Address` is where a connection goes, `CLASS/IP:PORT` (net.rs). GET is cu.content:Openable (a byte stream,
//! read as the host reads it) and std.content:Readable (text, capped); HEAD is cu.entry:Stat; a streamed GET is
//! hashed for cu.content:Hashable; PUT is cu.content:Writable (a writer, streamed).
//!
//! Authorization: the host decides the URL the program named (it is the operation's target). What the provider
//! then does on its own is asked of the host with `ctx.allows`, under the operation's own action:
//! * every address it is about to connect to (after the name lookup, before the connection; the connection goes to
//!   that address and no other), as an `Address`;
//! * every redirect, as the `Url` it leads to (a resource the policy never saw).
//! Refused: the fault `denied`, and nothing was sent there.
//!
//! Usage: cu-http [--timeout SECONDS] [--max-time SECONDS] [--cacert FILE] [--curl PATH] [--text-max BYTES]
//!                [--digest-max BYTES] [--skip-max BYTES]
//! * --timeout (30): the longest wait for one read, one write or the connection;
//! * --max-time (300): the longest one exchange may take, connection to last byte, streamed bodies and uploads
//!   included. The provider answers one request at a time: an operation that reads a whole body before answering
//!   (get, digest, open_at's skip, stat's head) holds every other client up to this long;
//! * --digest-max (1 GiB): the most `digest` hashes (too_large past it); --skip-max (16 MiB): the most open_at
//!   reads and drops when the server ignores Range (failed past it); --text-max (1 MiB): get's cap.
//! Every connection is logged on stderr: "connect ADDRESS URL".

mod fetch;
mod net;
mod url;
mod util;

use fetch::{Config, Method, Response};
use lisse_provider::{Authority, Ctx, Effect, EffectError, Item, Json, Out, Provider, Ref, Sink};
use std::io::Read;
use std::rc::Rc;
use std::time::Duration;

const MAX_REDIRECTS: usize = 5;
const CHUNK: usize = 64 << 10;
const REDIRECT: [u16; 5] = [301, 302, 303, 307, 308];

fn fail(msg: impl Into<String>) -> EffectError {
    EffectError::new("failed", &msg.into())
}

fn tag(name: &str, v: Json) -> Json {
    Json::tagged(name, Some(v))
}

struct Opened {
    url: url::Url,
    resp: Response,
}

fn cancelled() -> EffectError {
    EffectError::new("cancelled", fetch::CANCELLED)
}

/// The addresses of u's host the policy allows connecting to, in the lookup's order (the lookup is done here,
/// after the policy allowed the URL, never in the canonicalizer; on a thread, so a cancel is seen while it waits).
/// None allowed: denied, and nothing was sent.
fn authorized_addresses(ctx: &mut Ctx, action: &str, u: &url::Url, via: &[Ref])
                        -> Result<Vec<std::net::SocketAddr>, EffectError> {
    let mut refused = vec![];
    let mut ok = vec![];
    let (host, port) = (u.host.clone(), u.port);
    let found = fetch::unless_cancelled(&ctx.cancel_token(), move || net::resolve(&host, port)).ok_or_else(cancelled)?;
    for a in found.map_err(fail)? {
        // every class it is checked as must be allowed (its own, and loopback for this machine's addresses)
        let ts: Vec<String> = net::classes_connect(a.ip()).into_iter().map(|c| net::addr_text(c, a)).collect();
        let ids: Vec<Json> = ts.iter().map(|t| Json::str(t)).collect();
        let yes = ctx.allows_each_ref(action, "Address", &ids, via, &Authority::Caller);
        if yes.len() == ts.len() && yes.iter().all(|y| *y) {
            ok.push(a);
        } else {
            refused.push(ts.join("+"));
        }
    }
    if ok.is_empty() {
        // (the addresses go to the administrator's log, not to the program: a program refused the connection
        // shouldn't learn what an internal name resolves to)
        eprintln!("refused {} for {}", refused.join(" "), u.text());
        return Err(EffectError::new("denied", &format!("the policy refuses connecting to the address of {}",
                                                       u.host_text())));
    }
    Ok(ok)
}

/// One exchange, trying the allowed addresses in turn while they can't be connected to.
fn exchange(cfg: &Config, ctx: &mut Ctx, action: &str, u: &url::Url, method: &Method, via: &[Ref])
            -> Result<Response, EffectError> {
    let mut last = String::new();
    for addr in authorized_addresses(ctx, action, u, via)? {
        eprintln!("connect {addr} {}", u.text());
        match fetch::exchange(cfg, u, addr, method, &ctx.cancel_token()) {
            Ok(r) => return Ok(r),
            Err(_) if ctx.cancelled() => return Err(cancelled()),
            Err(e) if e.starts_with("connect ") => last = e,
            Err(e) => return Err(fail(e)),
        }
    }
    Err(fail(last))
}

/// GET or HEAD `of`, following redirects, every hop's URL and address authorized first. A 2xx answer, or a fault.
fn open(cfg: &Config, ctx: &mut Ctx, action: &str, of: &Json, method: Method) -> Result<Opened, EffectError> {
    let mut u = url::canon(of.ref_id()?).map_err(|e| EffectError::new("arg", &e))?;
    // the URLs that led to this hop: a redirect's target, and the addresses it is reached at, are a secondary
    // access through them (`via`), so a policy can tell a URL the program named from one a server chose
    let mut via: Vec<Ref> = vec![];
    for hop in 0..=MAX_REDIRECTS {
        if hop > 0 && !ctx.allows_ref(action, &Ref::str("Url", &u.text()), &via, &Authority::Caller) {
            return Err(EffectError::new("denied", &format!("the redirect to {} is refused by the policy", u.text())));
        }
        let resp = exchange(cfg, ctx, action, &u, &method, &via)?;
        if REDIRECT.contains(&resp.status) {
            if let Some(loc) = resp.header("location") {
                if hop == MAX_REDIRECTS {
                    return Err(fail(format!("over {MAX_REDIRECTS} redirects")));
                }
                let next = url::join(&u, loc).map_err(|e| fail(format!("a redirect to an invalid URL ({e})")))?;
                via.push(Ref::str("Url", &u.text()));
                u = next;
                continue;
            }
        }
        return match resp.status {
            200..=299 => Ok(Opened { url: u, resp }),
            416 if matches!(method, Method::GetFrom(_)) => Ok(Opened { url: u, resp }),
            404 | 410 => Err(EffectError::new("not_found", &format!("{}: {} {}", u.text(), resp.status, resp.reason))),
            s => Err(fail(format!("{}: {s} {}", u.text(), resp.reason))),
        };
    }
    unreachable!()
}

/// A body as a stream of Bytes chunks, read from the connection only when the host reads the stream. A body cut
/// short (the connection closed before Content-Length or the last chunk, curl failing) is that read's fault.
struct Body {
    r: Box<dyn Read>,
    done: bool,
}

impl Iterator for Body {
    type Item = Result<Item, EffectError>;
    fn next(&mut self) -> Option<Self::Item> {
        if self.done {
            return None;
        }
        let mut buf = vec![0u8; CHUNK];
        loop {
            match self.r.read(&mut buf) {
                Ok(0) => {
                    self.done = true;
                    return None;
                }
                Ok(n) => {
                    buf.truncate(n);
                    return Some(Ok(Item::Bytes(buf)));
                }
                Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
                Err(e) => {
                    self.done = true;
                    eprintln!("body cut: {e}");
                    return Some(Err(fail(format!("reading the body: {e}"))));
                }
            }
        }
    }
}

/// PUT's body, as the program writes it; the answer is checked when the program closes the writer.
struct Put {
    up: fetch::Upload,
    url: String,
}

impl Sink for Put {
    fn write(&mut self, item: Item) -> Result<(), EffectError> {
        match item {
            Item::Bytes(b) => self.up.write(&b).map_err(fail),
            Item::Value(Json::Str(s)) => self.up.write(s.as_bytes()).map_err(fail),
            Item::Value(_) => Err(EffectError::new("type", "a body is written as Bytes (or Str)")),
        }
    }
    fn finish(self: Box<Self>) -> Result<(), EffectError> {
        let (status, reason, headers) = self.up.finish().map_err(fail)?;
        eprintln!("put {} {status}", self.url);
        match status {
            200..=299 => Ok(()),
            300..=399 => {
                let loc = headers.iter().find(|(n, _)| n == "location").map(|(_, v)| fetch::printable(v, 200))
                    .unwrap_or_else(|| "?".into());
                Err(fail(format!("{}: {status} {reason}: the server redirects to {loc}; not followed (the body was \
                                  streamed, it can't be sent again)", self.url)))
            }
            404 | 410 => Err(EffectError::new("not_found", &format!("{}: {status} {reason}", self.url))),
            _ => Err(fail(format!("{}: {status} {reason}", self.url))),
        }
    }
    fn abort(self: Box<Self>) {
        eprintln!("put {} aborted", self.url);
        self.up.abort();
    }
}

fn read_capped(r: &mut dyn Read, max: usize) -> Result<Vec<u8>, EffectError> {
    let mut out = vec![];
    r.take(max as u64 + 1).read_to_end(&mut out).map_err(|e| fail(format!("the body was cut: {e}")))?;
    if out.len() > max {
        return Err(EffectError::new("too_large", &format!("over {max} bytes: open it as a stream")));
    }
    Ok(out)
}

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

fn main() {
    not_dumpable();
    let mut cfg = Config { timeout: Duration::from_secs(30), max_time: Duration::from_secs(300), curl: "curl".into(),
                           cacert: None };
    let mut text_max: usize = 1 << 20;
    let mut digest_max: u64 = 1 << 30;
    let mut skip_max: u64 = 16 << 20;
    let secs = |v: &str, what: &str| -> Duration {
        match v.parse::<f64>() {
            Ok(s) if s > 0.0 && s < 1e9 => Duration::from_secs_f64(s),
            _ => panic!("{what} SECONDS (a positive number)"),
        }
    };
    let args: Vec<String> = std::env::args().skip(1).collect();
    let mut i = 0;
    while i < args.len() {
        let v = args.get(i + 1).cloned().unwrap_or_default();
        match args[i].as_str() {
            "--timeout" => cfg.timeout = secs(&v, "--timeout"),
            "--max-time" => cfg.max_time = secs(&v, "--max-time"),
            "--digest-max" => digest_max = v.parse().expect("--digest-max BYTES"),
            "--skip-max" => skip_max = v.parse().expect("--skip-max BYTES"),
            "--cacert" => cfg.cacert = Some(v),
            "--curl" => cfg.curl = v,
            "--text-max" => text_max = v.parse().expect("--text-max BYTES"),
            a => panic!("unknown argument {a}"),
        }
        i += 2;
    }
    let cfg = Rc::new(cfg);

    let mut p = Provider::new("org.lisse.coreutils.http", "http", "0.1");
    p.resource_type("Url", Some(|id: &str| url::canon(id).ok().map(|u| u.text())));
    p.resource_type("Address", Some(net::canon_address));

    let c = cfg.clone();
    p.effect(
        Effect::new("open", "{of: Ref<Url>}", "Any").action("content.read").target("of")
            .doc("GET: the body as a stream of Bytes, read from the network as it is read. Redirects are followed \
                  when the policy allows where they lead; 404 and 410 are not_found."),
        move |ctx, args| {
            let o = open(&c, ctx, "content.read", args.get("of")?, Method::Get)?;
            Ok(Out::Reader(Box::new(Body { r: o.resp.body, done: false })))
        },
    );

    let c = cfg.clone();
    p.effect(
        Effect::new("get", "{of: Ref<Url>}", "Str").action("content.read").target("of")
            .doc("GET: the body as text (UTF-8, at most --text-max bytes: too_large past it)."),
        move |ctx, args| {
            let mut o = open(&c, ctx, "content.read", args.get("of")?, Method::Get)?;
            let b = read_capped(&mut o.resp.body, text_max)?;
            String::from_utf8(b).map(|s| Out::Value(Json::Str(s)))
                .map_err(|_| EffectError::new("not_text", "the body isn't UTF-8 text: open it as a stream"))
        },
    );

    let c = cfg.clone();
    p.effect(
        Effect::new("stat", "{of: Ref<Url>}",
                    "{kind: Str, size: Known<Int>, modified: Known<Num>, name: Str}")
            .action("entry.read").target("of")
            .doc("HEAD: size from Content-Length, modified from Last-Modified (unknown when the server doesn't \
                  say), name the last path segment of the URL (after redirects)."),
        move |ctx, args| {
            let o = open(&c, ctx, "entry.read", args.get("of")?, Method::Head)?;
            let size = match fetch::content_length(&o.resp.headers) {
                Ok(Some(n)) => tag("known", Json::Num(n as f64)),
                _ => tag("unknown", Json::str("the server gave no Content-Length")),
            };
            let modified = match o.resp.header("last-modified").and_then(util::http_date) {
                Some(t) => tag("known", Json::Num(t as f64)),
                None => tag("unknown", Json::str("the server gave no (IMF-fixdate) Last-Modified")),
            };
            Ok(Out::Value(Json::obj(&[("kind", Json::str("file")), ("size", size), ("modified", modified),
                                      ("name", Json::Str(o.url.name()))])))
        },
    );

    let c = cfg.clone();
    p.effect(
        Effect::new("digest", "{of: Ref<Url>, algorithm: Str}", "Str").action("content.read").target("of")
            .doc("GET, the body hashed as it comes (sha256), never kept: lower-case hex. At most --digest-max bytes \
                  (too_large past it)."),
        move |ctx, args| {
            if args.get("algorithm")?.as_str()? != "sha256" {
                return Err(EffectError::new("arg", "algorithm: only sha256"));
            }
            let mut o = open(&c, ctx, "content.read", args.get("of")?, Method::Get)?;
            let mut h = util::Sha256::new();
            let mut buf = vec![0u8; CHUNK];
            let mut total: u64 = 0;
            loop {
                match o.resp.body.read(&mut buf) {
                    Ok(0) => break,
                    Ok(n) => {
                        total += n as u64;
                        if total > digest_max {
                            return Err(EffectError::new("too_large", &format!(
                                "over {digest_max} bytes (--digest-max): hash it as a stream")));
                        }
                        h.update(&buf[..n])
                    }
                    Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
                    Err(e) => return Err(fail(format!("the body was cut: {e}"))),
                }
            }
            Ok(Out::Value(Json::Str(h.hex())))
        },
    );

    let c = cfg.clone();
    p.effect(
        Effect::new("create", "{of: Ref<Url>}", "Any").action("content.write").target("of")
            .doc("PUT: a writer of the body (Bytes), sent as it is written (chunked); the server's answer is the \
                  close's outcome (2xx, else a fault). Redirects aren't followed. Abandoned: the connection is \
                  dropped before the body's end."),
        move |ctx, args| {
            let u = url::canon(args.get("of")?.ref_id()?).map_err(|e| EffectError::new("arg", &e))?;
            let addr = authorized_addresses(ctx, "content.write", &u, &[])?[0];
            eprintln!("connect {addr} {}", u.text());
            let up = fetch::Upload::start(&c, &u, addr, &ctx.cancel_token()).map_err(fail)?;
            Ok(Out::Writer(Box::new(Put { up, url: u.text() })))
        },
    );

    let c = cfg.clone();
    p.effect(
        Effect::new("open_at", "{of: Ref<Url>, offset: Int}", "Any").action("content.read").target("of")
            .doc("GET from a byte offset (Range: bytes=N-): a stream of the rest. A server that ignores Range (200) \
                  has the first N bytes read and dropped here (at most --skip-max: failed past it); past the end \
                  (416): a stream that ends at once."),
        move |ctx, args| {
            let off = args.get("offset")?.as_i64()?;
            if off < 0 {
                return Err(EffectError::new("arg", "offset: a non-negative Int"));
            }
            let mut o = open(&c, ctx, "content.read", args.get("of")?, Method::GetFrom(off as u64))?;
            let body: Box<dyn Read> = match o.resp.status {
                416 => Box::new(std::io::empty()),
                206 => {
                    let cr = o.resp.header("content-range").unwrap_or("");
                    if !cr.starts_with(&format!("bytes {off}-")) {
                        return Err(fail(format!("the server answered another range ({cr:?})")));
                    }
                    o.resp.body
                }
                _ => {
                    if off as u64 > skip_max {
                        return Err(fail(format!("the server ignores Range: skipping {off} bytes is over --skip-max \
                                                 ({skip_max})")));
                    }
                    eprintln!("range ignored: skipping {off} bytes");
                    let skipped = std::io::copy(&mut (&mut o.resp.body).take(off as u64), &mut std::io::sink())
                        .map_err(|e| fail(format!("the body was cut: {e}")))?;
                    if skipped < off as u64 {
                        Box::new(std::io::empty())
                    } else {
                        o.resp.body
                    }
                }
            };
            Ok(Out::Reader(Box::new(Body { r: body, done: false })))
        },
    );

    p.implements("Url", "std.content:Readable", &[("get", "get")]);
    p.implements("Url", "cu.content:Openable", &[("open", "open")]);
    p.implements("Url", "cu.entry:Stat", &[("stat", "stat")]);
    p.implements("Url", "cu.content:Hashable", &[("digest", "digest")]);
    p.implements("Url", "cu.content:Writable", &[("create", "create")]);
    p.implements("Url", "std.stream:Seekable", &[("open_at", "open_at")]);
    p.serve();
}
