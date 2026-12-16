use super::*;
use crate::serve::read_exact;
use std::io::Read;

#[test]
fn json_round_trip() {
    let t = r#"{"a":[1,2.5,"x\né😀"],"b":{"c":null,"d":true}}"#;
    let v = Json::parse(t).unwrap();
    assert_eq!(Json::parse(&v.to_string()).unwrap(), v);
    assert!(Json::parse(r#"{"a":1,"a":2}"#).is_err());
    assert!(Json::parse(&"[".repeat(1000)).is_err());
}

use std::cell::RefCell;
use std::rc::Rc;

#[derive(Clone, Default)]
struct Shared(Arc<std::sync::Mutex<Vec<u8>>>);
impl Write for Shared {
    fn write(&mut self, b: &[u8]) -> io::Result<usize> {
        self.0.lock().unwrap().extend_from_slice(b);
        Ok(b.len())
    }
    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

type Log = Rc<RefCell<Vec<String>>>;

struct Rec {
    log: Log,
    fail_write_on: Option<Vec<u8>>,
    fail_finish: bool,
}
impl Sink for Rec {
    fn write(&mut self, item: Item) -> Result<(), EffectError> {
        if let (Item::Bytes(b), Some(bad)) = (&item, &self.fail_write_on) {
            if b == bad {
                return Err(EffectError::new("io", "disk full"));
            }
        }
        self.log.borrow_mut().push(match item {
            Item::Bytes(b) => format!("bytes {}", String::from_utf8_lossy(&b)),
            Item::Value(v) => format!("value {}", v.to_string()),
        });
        Ok(())
    }
    fn finish(self: Box<Self>) -> Result<(), EffectError> {
        self.log.borrow_mut().push("finish".into());
        if self.fail_finish {
            Err(EffectError::new("conflict", "the target changed"))
        } else {
            Ok(())
        }
    }
    fn abort(self: Box<Self>) {
        self.log.borrow_mut().push("abort".into());
    }
}

/// Run a provider with a sink-making `sink` operation over `input`; the output lines (frames shown as text).
fn run(input: &[u8], fail_write_on: Option<&[u8]>, fail_finish: bool) -> (Vec<Json>, Vec<String>) {
    let log: Log = Rc::new(RefCell::new(vec![]));
    let mut p = Provider::new("t", "t", "1");
    let l = log.clone();
    let bad = fail_write_on.map(|b| b.to_vec());
    p.effect(Effect::new("sink", "{}", "Any"), move |_, _| {
        Ok(Out::Writer(Box::new(Rec { log: l.clone(), fail_write_on: bad.clone(), fail_finish })))
    });
    p.effect(Effect::new("source", "{}", "Any"), |_, _| {
        let items: Vec<Result<Item, EffectError>> =
            vec![Ok(Item::Bytes(b"one".to_vec())), Err(EffectError::new("io", "read error at 3"))];
        Ok(Out::Reader(Box::new(items.into_iter())))
    });
    let out = Shared::default();
    p.serve_io(Box::new(io::Cursor::new(input.to_vec())), Box::new(out.clone()));
    let mut lines = vec![];
    let mut r = io::Cursor::new(out.0.lock().unwrap().clone());
    let mut l = String::new();
    while r.read_line(&mut l).unwrap() > 0 {
        let m = Json::parse(&l).unwrap();
        if let Ok(Json::Num(k)) = m.get("bytes") {
            read_exact(&mut r, *k as usize).unwrap(); // a frame follows its line
        }
        lines.push(m);
        l.clear();
    }
    let got = log.borrow().clone();
    (lines, got)
}

fn ok_null(m: &Json) -> bool {
    m.get("result").map(|r| *r == Json::Null).unwrap_or(false)
}

#[test]
fn writer_gets_json_base64_and_framed_items_then_finishes() {
    let mut input = br#"{"id":1,"method":"invoke","operation":"sink","args":{}}
{"id":2,"method":"write","stream":1,"item":"x"}
{"id":3,"method":"write","stream":1,"item":{"$bytes":"aGk="}}
{"id":4,"method":"write","stream":1,"bytes":5}
"#.to_vec();
    input.extend_from_slice(b"fr\nme");
    input.extend_from_slice(b"{\"id\":5,\"method\":\"close\",\"stream\":1}\n");
    let (out, log) = run(&input, None, false);
    assert_eq!(out[0].get("direction").unwrap(), &Json::str("writer"));
    assert!(out[1..].iter().all(ok_null), "{out:?}");
    assert_eq!(log, vec!["value \"x\"", "bytes hi", "bytes fr\nme", "finish"]);
}

#[test]
fn a_failed_finish_is_the_close_fault() {
    let input = br#"{"id":1,"method":"invoke","operation":"sink","args":{}}
{"id":2,"method":"close","stream":1}
"#;
    let (out, log) = run(input, None, true);
    assert_eq!(out[1].get("error").unwrap().get("code").unwrap(), &Json::str("conflict"));
    assert_eq!(log, vec!["finish"]);
}

#[test]
fn a_failed_write_aborts_and_is_never_finished() {
    let input = br#"{"id":1,"method":"invoke","operation":"sink","args":{}}
{"id":2,"method":"write","stream":1,"item":{"$bytes":"Ym9vbQ=="}}
{"id":3,"method":"write","stream":1,"item":{"$bytes":"aGk="}}
{"id":4,"method":"close","stream":1}
"#;
    let (out, log) = run(input, Some(b"boom"), false);
    for m in &out[1..4] {
        assert_eq!(m.get("error").unwrap().get("code").unwrap(), &Json::str("io"), "{m:?}");
    }
    assert_eq!(log, vec!["abort"]);
}

#[test]
fn abort_and_end_of_input_abandon_writers() {
    let input = br#"{"id":1,"method":"invoke","operation":"sink","args":{}}
{"id":2,"method":"invoke","operation":"sink","args":{}}
{"id":3,"method":"abort","stream":1}
"#;
    let (out, log) = run(input, None, false);
    assert!(ok_null(&out[2]));
    assert_eq!(log, vec!["abort", "abort"]);             // stream 1 aborted, stream 2 at the end of input
}

#[test]
fn a_failed_read_is_a_fault_not_an_end() {
    let input = br#"{"id":1,"method":"invoke","operation":"source","args":{}}
{"id":2,"method":"read","stream":1}
{"id":3,"method":"read","stream":1}
{"id":4,"method":"read","stream":1}
"#;
    let (out, _) = run(input, None, false);
    assert_eq!(out[1].get("bytes").unwrap(), &Json::Num(3.0));
    assert_eq!(out[2].get("error").unwrap().get("code").unwrap(), &Json::str("io"));
    assert_eq!(out[3].get("error").unwrap().get("code").unwrap(), &Json::str("closed"));
}

#[test]
fn allows_each_is_one_exchange_and_fails_closed() {
    let answers: Rc<RefCell<Vec<Vec<bool>>>> = Rc::new(RefCell::new(vec![]));
    let mut p = Provider::new("t", "t", "1");
    let a = answers.clone();
    p.effect(Effect::new("walk", "{}", "Null"), move |ctx, _| {
        let ids: Vec<String> = ["/a", "/b", "/c"].iter().map(|s| s.to_string()).collect();
        a.borrow_mut().push(ctx.allows_each("read", "File", &ids));
        a.borrow_mut().push(ctx.allows_each("read", "File", &ids)); // answered badly: all false
        a.borrow_mut().push(ctx.allows_each("read", "File", &[]));  // nothing asked
        Ok(Out::Value(Json::Null))
    });
    let input = br#"{"id":1,"method":"invoke","operation":"walk","args":{}}
{"reply":1,"result":[true,false,true]}
{"reply":2,"result":[true,true]}
"#;
    let out = Shared::default();
    p.serve_io(Box::new(io::Cursor::new(input.to_vec())), Box::new(out.clone()));
    let text = String::from_utf8(out.0.lock().unwrap().clone()).unwrap();
    let lines: Vec<Json> = text.lines().map(|l| Json::parse(l).unwrap()).collect();
    assert_eq!(lines[0].get("method").unwrap(), &Json::str("allows_each"));
    assert_eq!(lines[0].get("refs").unwrap(), &Json::Arr(vec![Json::str("/a"), Json::str("/b"), Json::str("/c")]));
    assert_eq!(lines.len(), 3); // two calls, one result: the empty ask made no exchange
    assert_eq!(*answers.borrow(), vec![vec![true, false, true], vec![false, false, false], vec![]]);
}

/// Serve `p` on canned input; the answers (frames skipped).
fn serve_lines(p: Provider, input: &[u8]) -> Vec<Json> {
    let out = Shared::default();
    p.serve_io(Box::new(io::Cursor::new(input.to_vec())), Box::new(out.clone()));
    let mut lines = vec![];
    let mut r = io::Cursor::new(out.0.lock().unwrap().clone());
    let mut l = String::new();
    while r.read_line(&mut l).unwrap() > 0 {
        let m = Json::parse(&l).unwrap();
        if let Ok(Json::Num(k)) = m.get("bytes") {
            read_exact(&mut r, *k as usize).unwrap();
        }
        lines.push(m);
        l.clear();
    }
    lines
}

fn code(m: &Json) -> String {
    m.get("error").and_then(|e| e.get("code")).and_then(|c| c.as_str().map(String::from)).unwrap_or_default()
}

/// Waits until the request being served is cancelled (at most 5 s), then says so.
struct UntilCancelled(Cancel);
impl Iterator for UntilCancelled {
    type Item = Result<Item, EffectError>;
    fn next(&mut self) -> Option<Self::Item> {
        for _ in 0..500 {
            if self.0.is_cancelled() {
                return Some(Err(EffectError::new("cancelled", "stopped")));
            }
            std::thread::sleep(std::time::Duration::from_millis(10));
        }
        Some(Ok(Item::Value(Json::str("not cancelled"))))
    }
}

fn waiting_provider() -> Provider {
    let mut p = Provider::new("t", "t", "1");
    p.effect(Effect::new("wait", "{}", "Any"), |ctx, _| {
        for _ in 0..500 {
            if ctx.cancelled() {
                return Err(EffectError::new("cancelled", "stopped"));
            }
            std::thread::sleep(std::time::Duration::from_millis(10));
        }
        Ok(Out::Value(Json::str("not cancelled")))
    });
    p.effect(Effect::new("ticks", "{}", "Any"), |ctx, _| Ok(Out::Reader(Box::new(UntilCancelled(ctx.cancel_token())))));
    p.effect(Effect::new("quick", "{}", "Any"), |_, _| Ok(Out::Value(Json::str("ok"))));
    p
}

#[test]
fn a_cancel_reaches_a_waiting_handler_and_its_answer_is_cancelled() {
    assert!(waiting_provider().manifest().get("cancel").unwrap() == &Json::Bool(true));
    let input = br#"{"id":1,"method":"invoke","operation":"wait","args":{}}
{"cancel":1}
{"id":2,"method":"invoke","operation":"quick","args":{}}
"#;
    let t = std::time::Instant::now();
    let out = serve_lines(waiting_provider(), input);
    assert!(t.elapsed() < std::time::Duration::from_secs(3), "the cancel wasn't seen");
    assert_eq!(code(&out[0]), "cancelled");
    assert_eq!(out[0].get("id").unwrap(), &Json::Num(1.0));
    assert_eq!(out[1].get("result").unwrap(), &Json::str("ok"));
}

#[test]
fn a_stale_cancel_never_uncancels_the_current_request() {
    // cancel 1, then a cancel of an earlier request (crossing its answer, or sent late): 1 stays cancelled
    let input = br#"{"id":1,"method":"invoke","operation":"wait","args":{}}
{"cancel":1}
{"cancel":0}
{"id":2,"method":"invoke","operation":"quick","args":{}}
"#;
    let t = std::time::Instant::now();
    let out = serve_lines(waiting_provider(), input);
    assert!(t.elapsed() < std::time::Duration::from_secs(3), "the stale cancel undid the cancel");
    assert_eq!(code(&out[0]), "cancelled");
    assert_eq!(out[1].get("result").unwrap(), &Json::str("ok"));
}

/// A reader whose drop panics.
struct PanicOnDrop(u32);
impl Iterator for PanicOnDrop {
    type Item = Item;
    fn next(&mut self) -> Option<Item> {
        if self.0 == 0 {
            return None;
        }
        self.0 -= 1;
        Some(Item::Value(Json::Num(1.0)))
    }
}
impl Drop for PanicOnDrop {
    fn drop(&mut self) {
        panic!("boom in a drop")
    }
}

#[test]
fn a_panic_in_a_readers_drop_is_not_the_end_of_the_provider() {
    let mut p = Provider::new("t", "t", "1");
    p.effect(Effect::new("src", "{}", "Any"), |_, _| Ok(Out::Stream(Box::new(PanicOnDrop(1)))));
    p.effect(Effect::new("quick", "{}", "Any"), |_, _| Ok(Out::Value(Json::str("ok"))));
    // read to its end, closed, aborted, and left open when the input ends: each drops the reader
    let input = br#"{"id":1,"method":"invoke","operation":"src","args":{}}
{"id":2,"method":"read","stream":1}
{"id":3,"method":"read","stream":1}
{"id":4,"method":"invoke","operation":"src","args":{}}
{"id":5,"method":"close","stream":2}
{"id":6,"method":"invoke","operation":"src","args":{}}
{"id":7,"method":"abort","stream":3}
{"id":8,"method":"invoke","operation":"src","args":{}}
{"id":9,"method":"invoke","operation":"quick","args":{}}
"#;
    let prev = std::panic::take_hook();
    std::panic::set_hook(Box::new(|_| {}));
    let out = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| serve_lines(p, input)));
    std::panic::set_hook(prev);
    let out = out.expect("a reader's drop panicked out of serve");
    assert_eq!(out.len(), 9, "{out:?}");
    assert_eq!(out[2].get("end").unwrap(), &Json::Bool(true));
    assert_eq!(out[4].get("result").unwrap(), &Json::Null);
    assert_eq!(out[6].get("result").unwrap(), &Json::Null);
    assert_eq!(out[8].get("result").unwrap(), &Json::str("ok"));
}

#[test]
fn a_cancel_of_another_request_is_ignored() {
    let input = br#"{"id":1,"method":"invoke","operation":"quick","args":{}}
{"cancel":7}
{"id":2,"method":"invoke","operation":"quick","args":{}}
"#;
    let out = serve_lines(waiting_provider(), input);
    assert_eq!(out.len(), 2);
    assert!(out.iter().all(|m| m.get("result").ok() == Some(&Json::str("ok"))), "{out:?}");
}

#[test]
fn a_cancelled_read_abandons_the_stream() {
    let input = br#"{"id":1,"method":"invoke","operation":"ticks","args":{}}
{"id":2,"method":"read","stream":1}
{"cancel":2}
{"id":3,"method":"read","stream":1}
"#;
    let out = serve_lines(waiting_provider(), input);
    assert_eq!(code(&out[1]), "cancelled");
    assert_eq!(code(&out[2]), "closed"); // dropped: a later read finds no stream
}

#[test]
fn an_unreadable_line_is_answered_not_skipped() {
    // a host value nested deeper than the parser reads: answered (id null), so the host never waits forever
    let mut input = format!("{{\"id\":1,\"method\":\"invoke\",\"operation\":\"quick\",\"args\":{{\"x\":{}{}}}}}\n",
                            "[".repeat(600), "]".repeat(600)).into_bytes();
    input.extend_from_slice(b"not json\n{\"id\":2,\"method\":\"invoke\",\"operation\":\"quick\",\"args\":{}}\n");
    let out = serve_lines(waiting_provider(), &input);
    assert_eq!(out.len(), 3, "{out:?}");
    for m in &out[..2] {
        assert_eq!(m.get("id").unwrap(), &Json::Null);
        assert_eq!(code(m), "failed");
    }
    assert_eq!(out[2].get("result").unwrap(), &Json::str("ok"));
}

struct PanicSink(Log);
impl Sink for PanicSink {
    fn write(&mut self, _: Item) -> Result<(), EffectError> {
        panic!("boom in write")
    }
    fn finish(self: Box<Self>) -> Result<(), EffectError> {
        self.0.borrow_mut().push("finish".into());
        Ok(())
    }
    fn abort(self: Box<Self>) {
        self.0.borrow_mut().push("abort".into());
    }
}

#[test]
fn a_panic_is_a_failed_request_not_the_end_of_the_provider() {
    let log: Log = Rc::new(RefCell::new(vec![]));
    let mut p = Provider::new("t", "t", "1");
    p.effect(Effect::new("boom", "{}", "Any"), |_, _| panic!("boom in a handler"));
    let l = log.clone();
    p.effect(Effect::new("sink", "{}", "Any"), move |_, _| Ok(Out::Writer(Box::new(PanicSink(l.clone())))));
    p.effect(Effect::new("source", "{}", "Any"), |_, _| {
        Ok(Out::Stream(Box::new((0..3).map(|i| if i == 1 { panic!("boom in a read") } else { Item::Value(Json::Num(i as f64)) }))))
    });
    p.effect(Effect::new("quick", "{}", "Any"), |_, _| Ok(Out::Value(Json::str("ok"))));
    p.resource_type("R", Some(|_: &str| -> Option<String> { panic!("boom in a canonicalizer") }));
    let input = br#"{"id":1,"method":"invoke","operation":"boom","args":{}}
{"id":2,"method":"invoke","operation":"sink","args":{}}
{"id":3,"method":"write","stream":1,"item":"x"}
{"id":4,"method":"close","stream":1}
{"id":5,"method":"invoke","operation":"source","args":{}}
{"id":6,"method":"read","stream":2}
{"id":7,"method":"read","stream":2}
{"id":8,"method":"read","stream":2}
{"id":9,"method":"canonicalize","type":"R","ref":"x"}
{"id":10,"method":"invoke","operation":"quick","args":{}}
"#;
    let prev = std::panic::take_hook();
    std::panic::set_hook(Box::new(|_| {}));
    let mut out = serve_lines(p, input);
    std::panic::set_hook(prev);
    // canonicalize is answered as soon as it is read (version 1), maybe before the requests queued ahead of it
    out.sort_by_key(|m| m.get("id").unwrap().as_i64().unwrap());
    assert_eq!(out.len(), 10, "{out:?}");
    assert_eq!(code(&out[0]), "failed");
    assert_eq!(code(&out[2]), "failed"); // the write panicked: the writer is aborted, its close fails
    assert_eq!(code(&out[3]), "failed");
    assert_eq!(out[5].get("item").unwrap(), &Json::Num(0.0));
    assert_eq!(code(&out[6]), "failed");
    assert_eq!(code(&out[7]), "closed"); // the reader that panicked is gone
    assert_eq!(code(&out[8]), "failed");
    assert_eq!(out[9].get("result").unwrap(), &Json::str("ok"));
    assert_eq!(*log.borrow(), vec!["abort".to_string()]);
}

/// Yields "first", then fails, then would yield "third"; logs its drop.
struct FailingReader(u32, Log);
impl Iterator for FailingReader {
    type Item = Result<Item, EffectError>;
    fn next(&mut self) -> Option<Self::Item> {
        self.0 += 1;
        Some(match self.0 {
            1 => Ok(Item::Value(Json::str("first"))),
            2 => Err(EffectError::new("failed", "crash in read")),
            _ => Ok(Item::Value(Json::str("third"))),
        })
    }
}
impl Drop for FailingReader {
    fn drop(&mut self) {
        self.1.borrow_mut().push("dropped".into());
    }
}

#[test]
fn a_failed_read_drops_the_reader() {
    // the same sequence as tests/test_providers.py ServeStreams.test_a_failed_read_drops_the_reader
    let log: Log = Rc::new(RefCell::new(vec![]));
    let mut p = Provider::new("t", "t", "1");
    let l = log.clone();
    p.effect(Effect::new("src", "{}", "Any"), move |_, _| Ok(Out::Reader(Box::new(FailingReader(0, l.clone())))));
    let input = br#"{"id":1,"method":"invoke","operation":"src","args":{}}
{"id":2,"method":"read","stream":1}
{"id":3,"method":"read","stream":1}
{"id":4,"method":"read","stream":1}
"#;
    let out = serve_lines(p, input);
    assert_eq!(out[1].get("item").unwrap(), &Json::str("first"));
    assert_eq!(code(&out[2]), "failed");
    assert_eq!(code(&out[3]), "closed");
    assert_eq!(*log.borrow(), vec!["dropped".to_string()]);
}

#[test]
fn base64() {
    assert_eq!(base64_decode("").unwrap(), b"");
    assert_eq!(base64_decode("aGk=").unwrap(), b"hi");
    assert_eq!(base64_decode("aGVsbG8gd29ybGQ=").unwrap(), b"hello world");
    assert_eq!(base64_decode("/+8=").unwrap(), [0xff, 0xef]);
    for bad in ["a", "aGk", "a=Gk", "aG=k", "aGk=aGk=", "a===", "aG*k"] {
        assert!(base64_decode(bad).is_none(), "{bad}");
    }
}

// ------------------------------------------------------------------------------------------ version 1: a fake host

use std::sync::mpsc::{channel as chan, Receiver as Rx, RecvTimeoutError, Sender as Tx};
use std::sync::{Condvar, Mutex};
use std::time::{Duration, Instant};

const WAIT: Duration = Duration::from_secs(10);

fn j(s: &str) -> Json {
    Json::parse(s).unwrap_or_else(|e| panic!("bad test JSON {s}: {e}"))
}

/// One end of an in-memory pipe (chunks through a channel).
struct PipeIn {
    rx: Rx<Vec<u8>>,
    buf: Vec<u8>,
    pos: usize,
    /// the host's end: a provider silent this long fails the test (or, draining, is the end)
    timeout: Option<Duration>,
    draining: bool,
}

impl Read for PipeIn {
    fn read(&mut self, out: &mut [u8]) -> io::Result<usize> {
        let n = {
            let b = self.fill_buf()?;
            let n = b.len().min(out.len());
            out[..n].copy_from_slice(&b[..n]);
            n
        };
        self.consume(n);
        Ok(n)
    }
}

impl BufRead for PipeIn {
    fn fill_buf(&mut self) -> io::Result<&[u8]> {
        while self.pos >= self.buf.len() {
            let got = match self.timeout {
                None => self.rx.recv().ok(),
                Some(d) => match self.rx.recv_timeout(if self.draining { Duration::from_millis(200) } else { d }) {
                    Ok(b) => Some(b),
                    Err(RecvTimeoutError::Disconnected) => None,
                    Err(RecvTimeoutError::Timeout) if self.draining => None,
                    Err(RecvTimeoutError::Timeout) => panic!("the provider sent nothing for {d:?}"),
                },
            };
            match got {
                Some(b) => {
                    self.buf = b;
                    self.pos = 0;
                }
                None => return Ok(&[]),
            }
        }
        Ok(&self.buf[self.pos..])
    }
    fn consume(&mut self, n: usize) {
        self.pos += n;
    }
}

struct PipeOut(Tx<Vec<u8>>);
impl Write for PipeOut {
    fn write(&mut self, b: &[u8]) -> io::Result<usize> {
        let _ = self.0.send(b.to_vec());
        Ok(b.len())
    }
    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

/// A scripted host: the provider serves on a thread of its own, the test plays the host.
struct Host {
    to: Option<PipeOut>,
    from: PipeIn,
    done: Rx<()>,
}

impl Host {
    fn start(make: impl FnOnce() -> Provider + Send + 'static) -> Host {
        let (tin, rin) = chan();
        let (tout, rout) = chan();
        let (dtx, drx) = chan();
        std::thread::spawn(move || {
            let p = make();
            p.serve_io(Box::new(PipeIn { rx: rin, buf: vec![], pos: 0, timeout: None, draining: false }),
                       Box::new(PipeOut(tout)));
            let _ = dtx.send(());
        });
        Host { to: Some(PipeOut(tin)), from: PipeIn { rx: rout, buf: vec![], pos: 0, timeout: Some(WAIT), draining: false },
               done: drx }
    }
    fn send(&mut self, line: &str) {
        let mut l = j(line).to_string(); // checked JSON
        l.push('\n');
        self.to.as_mut().unwrap().write_all(l.as_bytes()).unwrap();
    }
    fn send_frame(&mut self, line: &str, b: &[u8]) {
        let mut l = j(line).to_string();
        l.push('\n');
        let mut all = l.into_bytes();
        all.extend_from_slice(b);
        self.to.as_mut().unwrap().write_all(&all).unwrap();
    }
    fn recv(&mut self) -> (Json, Option<Vec<u8>>) {
        let mut l = String::new();
        self.from.read_line(&mut l).unwrap();
        assert!(!l.is_empty(), "the provider's output ended");
        let m = Json::parse(&l).unwrap();
        let frame = match m.opt("bytes") {
            Some(Json::Num(k)) => Some(read_exact(&mut self.from, *k as usize).unwrap()),
            _ => None,
        };
        (m, frame)
    }
    fn msg(&mut self) -> Json {
        self.recv().0
    }
    /// The next message is a call `method` (made for request `in_id`).
    fn call(&mut self, method: &str, in_id: u64) -> (Json, Option<Vec<u8>>) {
        let (m, f) = self.recv();
        assert_eq!(m.get("method").ok(), Some(&Json::str(method)), "{m:?}");
        assert_eq!(m.get("in").ok(), Some(&Json::Num(in_id as f64)), "{m:?}");
        (m, f)
    }
    fn reply(&mut self, call: &Json, fields: &str) {
        let k = call.get("call").unwrap().as_i64().unwrap();
        self.send(&format!("{{\"reply\":{k}{}{fields}}}", if fields.is_empty() { "" } else { "," }));
    }
    fn reply_frame(&mut self, call: &Json, b: &[u8]) {
        let k = call.get("call").unwrap().as_i64().unwrap();
        self.send_frame(&format!("{{\"reply\":{k},\"bytes\":{}}}", b.len()), b);
    }
    /// End the input; serve must return; the messages it sent meanwhile.
    fn close(mut self) -> Vec<Json> {
        drop(self.to.take());
        self.done.recv_timeout(WAIT).expect("serve didn't return at the end of its input");
        self.from.draining = true;
        let mut rest = vec![];
        let mut l = String::new();
        while self.from.read_line(&mut l).unwrap() > 0 {
            rest.push(Json::parse(&l).unwrap());
            l.clear();
        }
        rest
    }
}

fn result(m: &Json) -> &Json {
    m.get("result").unwrap_or_else(|_| panic!("no result: {m:?}"))
}

fn quiet_panics<T>(f: impl FnOnce() -> T) -> T {
    let prev = std::panic::take_hook();
    std::panic::set_hook(Box::new(|_| {}));
    let r = std::panic::catch_unwind(std::panic::AssertUnwindSafe(f));
    std::panic::set_hook(prev);
    r.unwrap_or_else(|p| std::panic::resume_unwind(p))
}

#[test]
fn structured_ids_round_trip() {
    let tar = Ref::str("File", "/srv/a.tar");
    let archive = Ref::new("archive:Archive", Json::obj(&[("of", tar.to_json())]));
    let member = Ref::new("archive:Member", Json::obj(&[("archive", archive.to_json()), ("path", Json::str("docs/x.md"))]));
    let text = member.to_json().to_string();
    assert_eq!(text, r#"{"$ref":{"ref":{"archive":{"$ref":{"ref":{"of":{"$ref":{"ref":"/srv/a.tar","type":"File"}}},"type":"archive:Archive"}},"path":"docs/x.md"},"type":"archive:Member"}}"#);
    let back = Json::parse(&text).unwrap();
    assert_eq!(back.to_ref().unwrap(), member);
    assert_eq!(Ref::from_json(&member.wire()).unwrap(), member); // the bare form a call's fields use
    let nested = back.ref_wire_id().unwrap().fields().unwrap()["archive"].to_ref().unwrap();
    assert_eq!(nested, archive);
    // bytes ids: a non-UTF-8 name, exactly
    let var = Ref::new("Var", Json::bytes(&[0xff, 0x41]));
    let back = Ref::from_json(&Json::parse(&var.to_json().to_string()).unwrap()).unwrap();
    assert_eq!(back.id.as_bytes().unwrap(), vec![0xff, 0x41]);
    // other wire values
    for id in [Json::Num(7.0), Json::Bool(true), Json::Null, j(r#"[1,"a",{"$bytes":"AA=="}]"#)] {
        let r = Ref::new("T", id);
        assert_eq!(Ref::from_json(&Json::parse(&r.to_json().to_string()).unwrap()).unwrap(), r);
    }
    // a record with $ keys is escaped, and read back
    let rec = Json::record(BTreeMap::from([("$ref".to_string(), Json::Num(1.0))]));
    assert_eq!(rec.to_string(), r#"{"$record":{"$ref":1}}"#);
    assert_eq!(rec.fields().unwrap()["$ref"], Json::Num(1.0));
    assert!(Ref::from_json(&rec).is_err());
    assert!(member.to_json().fields().is_err()); // a reference is not a record
    assert_eq!(Ref::str("File", "/x").id_str().unwrap(), "/x");
}

#[test]
fn base64_encode_round_trips() {
    assert_eq!(base64_encode(b""), "");
    assert_eq!(base64_encode(b"hi"), "aGk=");
    assert_eq!(base64_encode(b"hello world"), "aGVsbG8gd29ybGQ=");
    assert_eq!(base64_encode(&[0xff, 0xef]), "/+8=");
    for n in 0..40u8 {
        let b: Vec<u8> = (0..n).map(|i| i.wrapping_mul(37).wrapping_add(n)).collect();
        assert_eq!(base64_decode(&base64_encode(&b)).unwrap(), b);
    }
}

fn member_fields(id: &Json) -> Option<(Ref, String)> {
    let f = id.fields().ok()?;
    Some((f.get("archive")?.to_ref().ok()?, f.get("path")?.as_str().ok()?.to_string()))
}

fn types_provider(released: Arc<Mutex<Vec<String>>>, concurrent: bool) -> Provider {
    let mut p = Provider::new("t", "t", "1");
    if concurrent {
        p.concurrent();
    }
    p.resource(ResourceType::new("Member")
        .canonicalize(|id| {
            let (a, path) = member_fields(id)?;
            let clean: Vec<&str> = path.split('/').filter(|s| !s.is_empty() && *s != ".").collect();
            Some(Json::obj(&[("archive", a.to_json()), ("path", Json::str(&clean.join("/")))]))
        })
        .parent(|id| {
            let (a, path) = member_fields(id)?;
            match path.rsplit_once('/') {
                Some((d, _)) => Some(Ref::new("Member", Json::obj(&[("archive", a.to_json()), ("path", Json::str(d))]))),
                None => Some(a), // a root member's parent is the archive (another type)
            }
        }));
    p.resource(ResourceType::new("Job")
        .canonicalize(|id| matches!(id, Json::Num(_)).then(|| id.clone()))
        .runtime(move |id| released.lock().unwrap().push(id.to_string()))
        .identity(Identity::Object));
    if !concurrent {
        p.resource_type("Note", Some(|s: &str| Some(s.to_lowercase())));
    }
    p.conversion("Member", "cu.content:Openable");
    p
}

#[test]
fn canonicalize_parent_and_release_with_structured_ids() {
    for concurrent in [false, true] {
        let released = Arc::new(Mutex::new(vec![]));
        let r = released.clone();
        let mut h = Host::start(move || types_provider(r, concurrent));
        h.send(r#"{"id":1,"method":"describe"}"#);
        let man = result(&h.msg()).clone();
        assert_eq!(man.get("protocol").unwrap(), &Json::Num(1.0));
        assert_eq!(man.get("concurrent").unwrap(), &Json::Bool(concurrent));
        assert_eq!(man.get("conversions").unwrap(), &j(r#"[{"to":"Member","source":"cu.content:Openable"}]"#));
        let rts = man.get("resource_types").unwrap().as_arr().unwrap();
        assert_eq!(rts[0], j(r#"{"name":"Member","canonicalize":true,"interfaces":[],"parent":true,"runtime":false,
                                 "identity":"location"}"#));
        assert_eq!(rts[1], j(r#"{"name":"Job","canonicalize":true,"interfaces":[],"parent":false,"runtime":true,
                                 "identity":"object"}"#));
        let a = r#"{"$ref":{"type":"Archive","ref":{"of":{"$ref":{"type":"File","ref":"/a.tar"}}}}}"#;
        h.send(&format!(r#"{{"id":2,"method":"canonicalize","type":"Member","ref":{{"archive":{a},"path":"./docs//x.md"}}}}"#));
        assert_eq!(result(&h.msg()), &j(&format!(r#"{{"archive":{a},"path":"docs/x.md"}}"#)));
        h.send(&format!(r#"{{"id":3,"method":"parent","type":"Member","ref":{{"archive":{a},"path":"docs/x.md"}}}}"#));
        assert_eq!(result(&h.msg()), &j(&format!(r#"{{"$ref":{{"type":"Member","ref":{{"archive":{a},"path":"docs"}}}}}}"#)));
        h.send(&format!(r#"{{"id":4,"method":"parent","type":"Member","ref":{{"archive":{a},"path":"docs"}}}}"#));
        assert_eq!(result(&h.msg()), &j(a));
        h.send(r#"{"id":5,"method":"canonicalize","type":"Member","ref":"not structured"}"#);
        assert_eq!(code(&h.msg()), "arg");
        h.send(r#"{"id":6,"method":"release","type":"Job","ref":7}"#);
        assert_eq!(result(&h.msg()), &Json::Null);
        h.send(r#"{"id":7,"method":"release","type":"Nope","ref":7}"#);
        assert_eq!(result(&h.msg()), &Json::Null);
        h.send(r#"{"id":8,"method":"parent","type":"Job","ref":7}"#);
        assert_eq!(code(&h.msg()), "arg");
        h.send(r#"{"id":9,"method":"canonicalize","type":"Job","ref":{"$bytes":"/w=="}}"#);
        assert_eq!(code(&h.msg()), "arg");
        if !concurrent {
            // a version-0 canonicalizer: string ids only
            h.send(r#"{"id":10,"method":"canonicalize","type":"Note","ref":"ABC"}"#);
            assert_eq!(result(&h.msg()), &Json::str("abc"));
            h.send(r#"{"id":11,"method":"canonicalize","type":"Note","ref":["ABC"]}"#);
            assert_eq!(code(&h.msg()), "arg");
        }
        assert!(h.close().is_empty());
        assert_eq!(*released.lock().unwrap(), vec!["7".to_string()]);
    }
}

/// A handler that makes every kind of call, in order; its result lists what it got.
fn compose(ctx: &mut Ctx, args: &Json) -> Result<Out, EffectError> {
    let src = HostStream::from_json(args.get("src")?)?;
    let dst = HostStream::from_json(args.get("dst")?)?;
    let w = HostWatch::from_json(args.get("w")?)?;
    let mut out = vec![];
    out.push(Json::Bool(ctx.allows_ref("content.read", &Ref::str("File", "/t"), &[Ref::str("File", "/link")],
                                       &Authority::Provider)));
    let restrict = Authority::Restrict { actions: Some(vec!["read".into()]), resources: None,
                                         under: Some(vec![Ref::str("File", "/srv")]) };
    let each = ctx.allows_each_ref("read", "Var", &[Json::bytes(&[0xff]), Json::str("x")], &[], &restrict);
    out.push(Json::Arr(each.into_iter().map(Json::Bool).collect()));
    match ctx.invoke("vault.get", j(r#"{"name":"git"}"#), &Authority::Provider)? {
        Item::Value(v) => out.push(v),
        Item::Bytes(_) => panic!("a value was expected"),
    }
    match ctx.invoke("files.read", j(r#"{"of":{"$ref":{"type":"File","ref":"/b"}}}"#), &Authority::Caller)? {
        Item::Bytes(b) => out.push(Json::Str(String::from_utf8(b).unwrap())),
        Item::Value(_) => panic!("bytes were expected"),
    }
    let e = ctx.invoke("files.read", j(r#"{"of":{"$ref":{"type":"File","ref":"/nope"}}}"#), &Authority::Caller)
        .unwrap_err();
    out.push(Json::str(&e.code));
    let d = ctx.resolve("cu.content:Openable", &Ref::str("File", "/a"))?;
    match ctx.invoke_bound(&d["open"], j(r#"{"chunk":4}"#), &Authority::Caller)? {
        Item::Value(v) => out.push(Json::Num(HostStream::from_json(&v)?.0 as f64)),
        Item::Bytes(_) => panic!("a stream was expected"),
    }
    out.push(Json::Num(ctx.discover("cu.tree:Listable", j("{}"))?.len() as f64));
    out.push(ctx.convert(&Ref::str("File", "/a.tar"), "archive:Archive")?.to_json());
    for _ in 0..3 {
        out.push(match ctx.read(&src)? {
            Some(Item::Bytes(b)) => Json::Str(format!("bytes {}", String::from_utf8(b).unwrap())),
            Some(Item::Value(v)) => v,
            None => Json::str("end"),
        });
    }
    ctx.write(&dst, Item::Bytes(b"xyz\n".to_vec()))?;
    ctx.write(&dst, Item::Value(Json::str("v")))?;
    out.push(Json::str(&ctx.close(&dst).unwrap_err().code));
    ctx.abort(&dst)?;
    out.push(Json::Num(ctx.pipe(&src, &dst)? as f64));
    let r = ctx.snapshot(&w)?;
    out.push(ctx.next(&w, r.revision)?.value);
    // cancel one's own call
    let p = ctx.call("invoke", j(r#"{"operation":"slow.op","args":{}}"#), None)?;
    p.cancel();
    out.push(Json::str(&p.wait()?.into_result().unwrap_err().code));
    Ok(Out::Value(Json::Arr(out)))
}

fn play_compose(h: &mut Host, id: u64) {
    let (c, _) = h.call("allows", id);
    assert_eq!(c.get("ref").unwrap(), &j(r#"{"type":"File","ref":"/t"}"#));
    assert_eq!(c.get("via").unwrap(), &j(r#"[{"$ref":{"type":"File","ref":"/link"}}]"#));
    assert_eq!(c.get("authority").unwrap(), &Json::str("provider"));
    assert_eq!(c.get("action").unwrap(), &Json::str("content.read"));
    h.reply(&c, r#""result":true"#);
    let (c, _) = h.call("allows_each", id);
    assert_eq!(c.get("refs").unwrap(), &j(r#"[{"$bytes":"/w=="},"x"]"#));
    assert_eq!(c.get("authority").unwrap(), &j(r#"{"restrict":{"actions":["read"],"under":[{"$ref":{"type":"File","ref":"/srv"}}]}}"#));
    assert!(c.opt("via").is_none());
    h.reply(&c, r#""result":[false,true]"#);
    let (c, _) = h.call("invoke", id);
    assert_eq!(c.get("operation").unwrap(), &Json::str("vault.get"));
    assert_eq!(c.get("args").unwrap(), &j(r#"{"name":"git"}"#));
    assert_eq!(c.get("authority").unwrap(), &Json::str("provider"));
    h.reply(&c, r#""result":"s3cr3t""#);
    let (c, _) = h.call("invoke", id);
    assert!(c.opt("authority").is_none(), "the caller's authority is the default, omitted");
    h.reply_frame(&c, b"file b");
    let (c, _) = h.call("invoke", id);
    h.reply(&c, r#""error":{"code":"not_found","message":"no /nope"}"#);
    let (c, _) = h.call("resolve", id);
    assert_eq!(c.get("interface").unwrap(), &Json::str("cu.content:Openable"));
    assert_eq!(c.get("ref").unwrap(), &j(r#"{"$ref":{"type":"File","ref":"/a"}}"#));
    h.reply(&c, r#""result":{"open":{"operation":"fs.open","bind":{"of":{"$ref":{"type":"File","ref":"/a"}}}}}"#);
    let (c, _) = h.call("invoke", id);
    assert_eq!(c.get("operation").unwrap(), &Json::str("fs.open"));
    assert_eq!(c.get("args").unwrap(), &j(r#"{"chunk":4,"of":{"$ref":{"type":"File","ref":"/a"}}}"#));
    h.reply(&c, r#""result":{"$stream":9}"#);
    let (c, _) = h.call("discover", id);
    h.reply(&c, r#""result":[{"list":"fs.list"},{"list":"git.list"}]"#);
    let (c, _) = h.call("convert", id);
    assert_eq!(c.get("to").unwrap(), &Json::str("archive:Archive"));
    assert_eq!(c.get("ref").unwrap(), &j(r#"{"$ref":{"type":"File","ref":"/a.tar"}}"#));
    h.reply(&c, r#""result":{"$ref":{"type":"archive:Archive","ref":{"of":{"$ref":{"type":"File","ref":"/a.tar"}}}}}"#);
    let (c, _) = h.call("read", id);
    assert_eq!(c.get("stream").unwrap(), &Json::Num(7.0));
    h.reply_frame(&c, b"ab");
    let (c, _) = h.call("read", id);
    h.reply(&c, r#""item":"c""#);
    let (c, _) = h.call("read", id);
    h.reply(&c, r#""end":true"#);
    let (c, f) = h.call("write", id); // a frame sent by the provider, after its call line
    assert_eq!(c.get("stream").unwrap(), &Json::Num(8.0));
    assert_eq!(f.as_deref(), Some(&b"xyz\n"[..]));
    h.reply(&c, r#""result":null"#);
    let (c, f) = h.call("write", id);
    assert_eq!((c.get("item").unwrap(), f), (&Json::str("v"), None));
    h.reply(&c, r#""result":null"#);
    let (c, _) = h.call("close", id);
    h.reply(&c, r#""error":{"code":"conflict","message":"changed"}"#);
    let (c, _) = h.call("abort", id);
    h.reply(&c, r#""result":null"#);
    let (c, _) = h.call("pipe", id);
    assert_eq!((c.get("source").unwrap(), c.get("sink").unwrap()), (&Json::Num(7.0), &Json::Num(8.0)));
    h.reply(&c, r#""result":12"#);
    let (c, _) = h.call("snapshot", id);
    assert_eq!(c.get("watch").unwrap(), &Json::Num(3.0));
    h.reply(&c, r#""result":{"value":"v1","revision":4}"#);
    let (c, _) = h.call("next", id);
    assert_eq!(c.get("after").unwrap(), &Json::Num(4.0));
    h.reply(&c, r#""result":{"value":"v2","revision":5}"#);
    let (c, _) = h.call("invoke", id);
    let k = c.get("call").unwrap().clone();
    let (cancel, _) = h.recv();
    let k2 = Json::Num(k.as_i64().unwrap() as f64 + 1.0); // a call number of its own; the call it cancels is `target`
    assert_eq!(cancel, Json::obj(&[("call", k2), ("in", Json::Num(id as f64)), ("method", Json::str("cancel")),
                                   ("target", k)]));
    h.reply(&c, r#""error":{"code":"cancelled","message":"cancelled"}"#);
    let (a, _) = h.recv();
    assert_eq!(a.get("id").unwrap(), &Json::Num(id as f64));
    assert_eq!(result(&a), &j(r#"[true,[false,true],"s3cr3t","file b","not_found",9,2,
        {"$ref":{"type":"archive:Archive","ref":{"of":{"$ref":{"type":"File","ref":"/a.tar"}}}}},
        "bytes ab","c","end","conflict",12,"v2","cancelled"]"#));
}

#[test]
fn every_callback_kind_with_frames_both_ways() {
    for concurrent in [false, true] {
        let mut h = Host::start(move || {
            let mut p = Provider::new("t", "t", "1");
            if concurrent {
                p.concurrent();
                p.effect_concurrent(Effect::new("compose", "{}", "Any"), compose);
            } else {
                p.effect(Effect::new("compose", "{}", "Any"), compose); // version-0 style handlers get them too
            }
            p
        });
        h.send(r#"{"id":1,"method":"invoke","operation":"compose","args":{"src":{"$stream":7},"dst":{"$stream":8},"w":{"$watch":3}},"principal":"alice"}"#);
        play_compose(&mut h, 1);
        assert!(h.close().is_empty());
    }
}

fn upper(_: &mut Ctx, args: &Json) -> Result<Out, EffectError> {
    let h = HostStream::from_json(args.get("src")?)?;
    Ok(Out::Source(Box::new(move |ctx: &Ctx| {
        Ok(match ctx.read(&h)? {
            Some(Item::Bytes(b)) => Some(Item::Bytes(b.to_ascii_uppercase())),
            other => other,
        })
    })))
}

#[test]
fn a_source_reads_a_host_stream_across_requests() {
    for concurrent in [false, true] {
        let mut h = Host::start(move || {
            let mut p = Provider::new("t", "t", "1");
            if concurrent {
                p.concurrent();
            }
            p.effect_concurrent(Effect::new("upper", "{}", "Any"), upper);
            p
        });
        h.send(r#"{"id":1,"method":"invoke","operation":"upper","args":{"src":{"$stream":7}}}"#);
        assert_eq!(h.msg(), j(r#"{"id":1,"stream":1,"direction":"reader"}"#));
        h.send(r#"{"id":2,"method":"read","stream":1}"#);
        let (c, _) = h.call("read", 2); // the callback is made for the read being served
        assert_eq!(c.get("stream").unwrap(), &Json::Num(7.0));
        h.reply_frame(&c, b"abc");
        let (a, f) = h.recv();
        assert_eq!((a.get("id").unwrap(), f.as_deref()), (&Json::Num(2.0), Some(&b"ABC"[..])));
        h.send(r#"{"id":3,"method":"read","stream":1}"#);
        let (c, _) = h.call("read", 3);
        h.reply(&c, r#""item":"x""#);
        assert_eq!(h.msg(), j(r#"{"id":3,"item":"x"}"#));
        h.send(r#"{"id":4,"method":"read","stream":1}"#);
        let (c, _) = h.call("read", 4);
        h.reply(&c, r#""end":true"#);
        assert_eq!(h.msg(), j(r#"{"id":4,"end":true}"#));
        h.send(r#"{"id":5,"method":"read","stream":1}"#);
        assert_eq!(code(&h.msg()), "closed");
        // a host stream's failed read is the read's fault, and the stream is gone
        h.send(r#"{"id":6,"method":"invoke","operation":"upper","args":{"src":{"$stream":8}}}"#);
        assert_eq!(h.msg(), j(r#"{"id":6,"stream":2,"direction":"reader"}"#));
        h.send(r#"{"id":7,"method":"read","stream":2}"#);
        let (c, _) = h.call("read", 7);
        h.reply(&c, r#""error":{"code":"closed","message":"not yours"}"#);
        assert_eq!(code(&h.msg()), "closed");
        h.send(r#"{"id":8,"method":"read","stream":2}"#);
        assert_eq!(code(&h.msg()), "closed");
        assert!(h.close().is_empty());
    }
}

#[test]
fn a_host_stream_given_is_returned_as_is() {
    let mut h = Host::start(|| {
        let mut p = Provider::new("t", "t", "1");
        p.concurrent();
        p.effect_concurrent(Effect::new("pass", "{}", "Any"), |_, a| {
            Ok(Out::Value(HostStream::from_json(a.get("s")?)?.to_json()))
        });
        p
    });
    h.send(r#"{"id":1,"method":"invoke","operation":"pass","args":{"s":{"$stream":5}}}"#);
    assert_eq!(h.msg(), j(r#"{"id":1,"result":{"$stream":5}}"#));
    h.send(r#"{"id":2,"method":"invoke","operation":"pass","args":{"s":{"$watch":5}}}"#);
    assert_eq!(code(&h.msg()), "arg");
    h.close();
}

type Gate = Arc<(Mutex<bool>, Condvar)>;

fn open_gate(g: &Gate) {
    *g.0.lock().unwrap() = true;
    g.1.notify_all();
}

fn wait_gate(g: &Gate) -> bool {
    let (m, c) = &**g;
    let (open, _) = c.wait_timeout_while(m.lock().unwrap(), WAIT, |open| !*open).unwrap();
    *open
}

#[test]
fn concurrent_requests_are_answered_out_of_order() {
    let mut h = Host::start(|| {
        let gate: Gate = Arc::new((Mutex::new(false), Condvar::new()));
        let mut p = Provider::new("t", "t", "1");
        p.concurrent();
        let g = gate.clone();
        p.effect_concurrent(Effect::new("slow", "{}", "Any"), move |_, _| {
            Ok(Out::Value(Json::str(if wait_gate(&g) { "slow" } else { "the gate never opened" })))
        });
        p.effect_concurrent(Effect::new("fast", "{}", "Any"), move |_, _| {
            open_gate(&gate);
            Ok(Out::Value(Json::str("fast")))
        });
        p
    });
    h.send(r#"{"id":1,"method":"invoke","operation":"slow","args":{}}"#);
    h.send(r#"{"id":2,"method":"invoke","operation":"fast","args":{}}"#);
    assert_eq!(h.msg(), j(r#"{"id":2,"result":"fast"}"#));
    assert_eq!(h.msg(), j(r#"{"id":1,"result":"slow"}"#));
    h.close();
}

fn reentrant(concurrent: bool) -> Provider {
    let mut p = Provider::new("t", "t", "1");
    if concurrent {
        p.concurrent();
    }
    p.effect_concurrent(Effect::new("outer", "{}", "Any"), |ctx, _| {
        match ctx.invoke("t.inner", j(r#"{"x":1}"#), &Authority::Caller)? {
            Item::Value(v) => Ok(Out::Value(Json::obj(&[("got", v)]))),
            Item::Bytes(_) => Err(EffectError::new("type", "bytes")),
        }
    });
    p.effect_concurrent(Effect::new("inner", "{}", "Any"), |_, a| {
        Ok(Out::Value(Json::Num(a.get("x")?.as_i64()? as f64 + 1.0)))
    });
    p
}

#[test]
fn a_nested_call_back_into_a_concurrent_provider_is_served_while_it_waits() {
    let mut h = Host::start(|| reentrant(true));
    h.send(r#"{"id":1,"method":"invoke","operation":"outer","args":{}}"#);
    let (c, _) = h.call("invoke", 1);
    assert_eq!(c.get("operation").unwrap(), &Json::str("t.inner"));
    // the host serves the nested invocation by sending this provider a second request
    h.send(r#"{"id":2,"method":"invoke","operation":"inner","args":{"x":1}}"#);
    assert_eq!(h.msg(), j(r#"{"id":2,"result":2}"#));
    h.reply(&c, r#""result":2"#);
    assert_eq!(h.msg(), j(r#"{"id":1,"result":{"got":2}}"#));
    h.close();
}

#[test]
fn a_non_concurrent_provider_refuses_a_request_while_it_waits_for_a_reply() {
    let mut h = Host::start(|| reentrant(false));
    h.send(r#"{"id":1,"method":"invoke","operation":"outer","args":{}}"#);
    let (c, _) = h.call("invoke", 1);
    h.send(r#"{"id":2,"method":"invoke","operation":"inner","args":{"x":1}}"#);
    let refused = h.msg();
    assert_eq!((refused.get("id").unwrap(), code(&refused).as_str()), (&Json::Num(2.0), "failed"));
    h.reply(&c, r#""error":{"code":"failed","message":"reentrant"}"#);
    let a = h.msg();
    assert_eq!((a.get("id").unwrap(), code(&a).as_str()), (&Json::Num(1.0), "failed"));
    // and it serves the next request as usual
    h.send(r#"{"id":3,"method":"invoke","operation":"inner","args":{"x":5}}"#);
    assert_eq!(h.msg(), j(r#"{"id":3,"result":6}"#));
    h.close();
}

#[test]
fn concurrent_cancels_are_a_set() {
    let mut h = Host::start(|| {
        let mut p = Provider::new("t", "t", "1");
        p.concurrent();
        p.effect_concurrent(Effect::new("wait", "{}", "Any"), |ctx, _| {
            let t = Instant::now();
            while t.elapsed() < WAIT {
                if ctx.cancelled() {
                    return Err(EffectError::new("cancelled", "stopped"));
                }
                std::thread::sleep(Duration::from_millis(5));
            }
            Ok(Out::Value(Json::str("not cancelled")))
        });
        p.effect_concurrent(Effect::new("ticks", "{}", "Any"), |ctx, _| {
            Ok(Out::Reader(Box::new(UntilCancelled(ctx.cancel_token()))))
        });
        p.effect_concurrent(Effect::new("quick", "{}", "Any"), |_, _| Ok(Out::Value(Json::str("ok"))));
        p
    });
    let t = Instant::now();
    h.send(r#"{"id":1,"method":"invoke","operation":"wait","args":{}}"#);
    h.send(r#"{"id":2,"method":"invoke","operation":"wait","args":{}}"#);
    h.send(r#"{"cancel":2}"#);
    let a = h.msg();
    assert_eq!((a.get("id").unwrap(), code(&a).as_str()), (&Json::Num(2.0), "cancelled"));
    // request 1 is still running: a cancel of 2 isn't one of 1 (version 0's highest-id rule would say it is), and a
    // stale cancel (of a request answered) changes nothing
    h.send(r#"{"cancel":2}"#);
    h.send(r#"{"id":3,"method":"invoke","operation":"quick","args":{}}"#);
    assert_eq!(h.msg(), j(r#"{"id":3,"result":"ok"}"#));
    h.send(r#"{"cancel":1}"#);
    let a = h.msg();
    assert_eq!((a.get("id").unwrap(), code(&a).as_str()), (&Json::Num(1.0), "cancelled"));
    // a cancel read before its request still applies to it
    h.send(r#"{"cancel":10}"#);
    h.send(r#"{"id":10,"method":"invoke","operation":"wait","args":{}}"#);
    let a = h.msg();
    assert_eq!((a.get("id").unwrap(), code(&a).as_str()), (&Json::Num(10.0), "cancelled"));
    // a cancelled read abandons the stream (its token sees the read's cancel, on the stream's thread)
    h.send(r#"{"id":11,"method":"invoke","operation":"ticks","args":{}}"#);
    assert_eq!(h.msg(), j(r#"{"id":11,"stream":1,"direction":"reader"}"#));
    h.send(r#"{"id":12,"method":"read","stream":1}"#);
    h.send(r#"{"cancel":12}"#);
    assert_eq!(code(&h.msg()), "cancelled");
    h.send(r#"{"id":13,"method":"read","stream":1}"#);
    assert_eq!(code(&h.msg()), "closed");
    assert!(t.elapsed() < Duration::from_secs(5), "a cancel wasn't seen");
    h.close();
}

#[test]
fn a_cell_publishes_until_unwatched() {
    for concurrent in [false, true] {
        let kept: Arc<Mutex<Option<Cell>>> = Arc::new(Mutex::new(None));
        let k = kept.clone();
        let mut h = Host::start(move || {
            let mut p = Provider::new("t", "t", "1");
            if concurrent {
                p.concurrent();
            }
            p.effect_concurrent(Effect::new("counter", "{}", "Any"), move |ctx, _| {
                let c = ctx.cell();
                assert!(c.publish(Json::Num(1.0))); // before the answer: kept, sent right after it
                *k.lock().unwrap() = Some(c.clone());
                Ok(Out::Cell(c, Json::Num(0.0)))
            });
            p
        });
        h.send(r#"{"id":1,"method":"invoke","operation":"counter","args":{}}"#);
        assert_eq!(h.msg(), j(r#"{"id":1,"cell":1,"value":0}"#));
        assert_eq!(h.msg(), j(r#"{"publish":1,"value":1}"#));
        let cell = kept.lock().unwrap().take().unwrap();
        let publisher = {
            let c = cell.clone();
            std::thread::spawn(move || c.publish(Json::Num(2.0))) // from any thread
        };
        assert!(publisher.join().unwrap());
        assert_eq!(h.msg(), j(r#"{"publish":1,"value":2}"#));
        h.send(r#"{"id":2,"method":"unwatch","cell":1}"#);
        assert_eq!(h.msg(), j(r#"{"id":2,"result":null}"#));
        assert!(!cell.publish(Json::Num(3.0)));
        assert!(!cell.watched());
        h.send(r#"{"id":3,"method":"invoke","operation":"nope","args":{}}"#);
        assert_eq!(code(&h.msg()), "no_command"); // nothing published in between
        assert!(h.close().is_empty());
    }
}

#[test]
fn concurrent_panics_are_failed_requests() {
    quiet_panics(|| {
        let mut h = Host::start(|| {
            let mut p = Provider::new("t", "t", "1");
            p.concurrent();
            p.effect_concurrent(Effect::new("boom", "{}", "Any"), |_, _| panic!("boom in a handler"));
            p.effect_concurrent(Effect::new("source", "{}", "Any"), |_, _| {
                Ok(Out::Stream(Box::new((0..3).map(|i| if i == 1 { panic!("boom in a read") } else { Item::Value(Json::Num(i as f64)) }))))
            });
            p.effect_concurrent(Effect::new("quick", "{}", "Any"), |_, _| Ok(Out::Value(Json::str("ok"))));
            p.resource(ResourceType::new("R").canonicalize(|_| panic!("boom in a canonicalizer"))
                .parent(|_| panic!("boom in a parent")).runtime(|_| panic!("boom in a release")));
            p
        });
        h.send(r#"{"id":1,"method":"invoke","operation":"boom","args":{}}"#);
        assert_eq!(code(&h.msg()), "failed");
        h.send(r#"{"id":2,"method":"invoke","operation":"source","args":{}}"#);
        assert_eq!(h.msg(), j(r#"{"id":2,"stream":1,"direction":"reader"}"#));
        h.send(r#"{"id":3,"method":"read","stream":1}"#);
        assert_eq!(h.msg(), j(r#"{"id":3,"item":0}"#));
        h.send(r#"{"id":4,"method":"read","stream":1}"#);
        assert_eq!(code(&h.msg()), "failed");
        h.send(r#"{"id":5,"method":"read","stream":1}"#);
        assert_eq!(code(&h.msg()), "closed");
        for (id, m) in [(6, "canonicalize"), (7, "parent")] {
            h.send(&format!(r#"{{"id":{id},"method":"{m}","type":"R","ref":"x"}}"#));
            assert_eq!(code(&h.msg()), "failed");
        }
        h.send(r#"{"id":8,"method":"release","type":"R","ref":"x"}"#);
        assert_eq!(h.msg(), j(r#"{"id":8,"result":null}"#));
        h.send(r#"{"id":9,"method":"invoke","operation":"quick","args":{}}"#);
        assert_eq!(h.msg(), j(r#"{"id":9,"result":"ok"}"#));
        h.close();
    });
}

struct LogSink(Arc<Mutex<Vec<String>>>);
impl Sink for LogSink {
    fn write(&mut self, item: Item) -> Result<(), EffectError> {
        self.0.lock().unwrap().push(match item {
            Item::Bytes(b) => format!("bytes {}", String::from_utf8_lossy(&b)),
            Item::Value(v) => format!("value {}", v.to_string()),
        });
        Ok(())
    }
    fn finish(self: Box<Self>) -> Result<(), EffectError> {
        self.0.lock().unwrap().push("finish".into());
        Ok(())
    }
    fn abort(self: Box<Self>) {
        self.0.lock().unwrap().push("abort".into());
    }
}

#[test]
fn concurrent_writers_get_frames_and_are_aborted_at_the_end() {
    let log = Arc::new(Mutex::new(vec![]));
    let l = log.clone();
    let mut h = Host::start(move || {
        let mut p = Provider::new("t", "t", "1");
        p.concurrent();
        p.effect_concurrent(Effect::new("sink", "{}", "Any"), move |_, _| Ok(Out::Writer(Box::new(LogSink(l.clone())))));
        p
    });
    h.send(r#"{"id":1,"method":"invoke","operation":"sink","args":{}}"#);
    assert_eq!(h.msg(), j(r#"{"id":1,"stream":1,"direction":"writer"}"#));
    h.send(r#"{"id":2,"method":"write","stream":1,"item":"x"}"#);
    assert_eq!(h.msg(), j(r#"{"id":2,"result":null}"#));
    h.send_frame(r#"{"id":3,"method":"write","stream":1,"bytes":5}"#, b"fr\nme");
    assert_eq!(h.msg(), j(r#"{"id":3,"result":null}"#));
    h.send(r#"{"id":4,"method":"read","stream":1}"#);
    assert_eq!(code(&h.msg()), "failed");
    h.send(r#"{"id":5,"method":"close","stream":1}"#);
    assert_eq!(h.msg(), j(r#"{"id":5,"result":null}"#));
    h.send(r#"{"id":6,"method":"write","stream":1,"item":"late"}"#);
    assert_eq!(code(&h.msg()), "closed");
    h.send(r#"{"id":7,"method":"invoke","operation":"sink","args":{}}"#);
    assert_eq!(h.msg(), j(r#"{"id":7,"stream":2,"direction":"writer"}"#));
    assert!(h.close().is_empty());
    assert_eq!(*log.lock().unwrap(), vec!["value \"x\"", "bytes fr\nme", "finish", "abort"]);
}

#[test]
#[should_panic(expected = "effect_concurrent")]
fn a_concurrent_provider_refuses_version_0_handlers() {
    let mut p = Provider::new("t", "t", "1");
    p.concurrent();
    p.effect(Effect::new("x", "{}", "Any"), |_, _| Ok(Out::Value(Json::Null)));
    p.serve_io(Box::new(io::Cursor::new(vec![])), Box::new(io::sink()));
}

#[test]
fn version_0_wire_is_unchanged_for_a_version_0_host() {
    // a version-0 host reads `allows` as before (the extra "in" is ignored) and never sends v1 messages
    let input = br#"{"id":1,"method":"invoke","operation":"check","args":{}}
{"reply":1,"result":true}
"#;
    let mut p = Provider::new("t", "t", "1");
    p.effect(Effect::new("check", "{}", "Any"), |ctx, _| Ok(Out::Value(Json::Bool(ctx.allows("read", "File", "/a")))));
    let out = serve_lines(p, input);
    assert_eq!(out[0], j(r#"{"call":1,"in":1,"method":"allows","action":"read","ref":{"type":"File","ref":"/a"}}"#));
    assert_eq!(out[1], j(r#"{"id":1,"result":true}"#));
}

#[test]
fn canonicalize_and_parent_are_answered_at_any_time() {
    for concurrent in [false, true] {
        let mut h = Host::start(move || {
            let mut p = Provider::new("t", "t", "1");
            if concurrent {
                p.concurrent();
            }
            p.resource(ResourceType::new("Dir").canonicalize(|id| Some(id.clone()))
                .parent(|id| id.as_str().ok()?.rsplit_once('/').map(|(d, _)| Ref::str("Dir", d))));
            p.resource_type("Note", Some(|s: &str| Some(s.to_lowercase())));
            p.effect_concurrent(Effect::new("ask", "{}", "Any"), |ctx, _| {
                Ok(Out::Value(Json::Bool(ctx.allows_ref("read", &Ref::str("Dir", "/a/b"), &[], &Authority::Caller))))
            });
            p
        });
        h.send(r#"{"id":1,"method":"invoke","operation":"ask","args":{}}"#);
        let (c, _) = h.call("allows", 1);
        // the host computes the location chain to answer the call: it asks this provider meanwhile
        h.send(r#"{"id":2,"method":"parent","type":"Dir","ref":"/a/b"}"#);
        assert_eq!(h.msg(), j(r#"{"id":2,"result":{"$ref":{"type":"Dir","ref":"/a"}}}"#));
        h.send(r#"{"id":3,"method":"canonicalize","type":"Note","ref":"X"}"#);
        assert_eq!(h.msg(), j(r#"{"id":3,"result":"x"}"#));
        h.send(r#"{"id":4,"method":"parent","type":"Note","ref":"x"}"#);
        assert_eq!(code(&h.msg()), "arg");
        h.reply(&c, r#""result":true"#);
        assert_eq!(h.msg(), j(r#"{"id":1,"result":true}"#));
        assert!(h.close().is_empty());
    }
}

#[test]
fn composites_and_implements_any_in_the_manifest() {
    let mut p = Provider::new("t.search", "search", "1");
    p.composite(Composite::new("find", "x => extension.pure([x.of])").input("{of: Any, query: Str}").readonly()
        .doc("search one resource"));
    p.composite(Composite::new("plain", "x => extension.pure(x)"));
    p.implements_any("std.fs:Listable", "std.search:Searchable", &[("search", "find")]);
    let man = p.manifest();
    assert_eq!(man.get("composites").unwrap(), &j(r#"[
        {"name":"find","source":"x => extension.pure([x.of])","input":"{of: Any, query: Str}","output":null,
         "readonly":true,"action":"t.search/find","doc":"search one resource"},
        {"name":"plain","source":"x => extension.pure(x)","input":null,"output":null,"readonly":false,
         "action":"t.search/plain","doc":""}]"#));
    assert_eq!(man.get("implements_any").unwrap(), &j(r#"[{"source":"std.fs:Listable",
        "interface":"std.search:Searchable","operations":{"search":"find"}}]"#));
    let bare = Provider::new("t.b", "b", "1").manifest();
    assert!(bare.opt("composites").is_none() && bare.opt("implements_any").is_none());
}
