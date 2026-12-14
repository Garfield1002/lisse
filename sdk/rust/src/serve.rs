//! Serving the protocol: one dispatcher thread reads the input (requests, replies to calls, cancels); requests are
//! served on the serving thread one at a time (a non-concurrent provider) or on a thread each (`concurrent`).
//! Every message goes out through one lock (a line and its frame together), so answers, calls and a cell's
//! publications from any thread never interleave.

use crate::ctx::{Cell, Ctx, Reply};
use crate::{Canon, EffectError, Handler, Item, Json, Out, Provider, ResourceType, SharedHandler, Sink, Source};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::io::{self, BufRead, Read, Write};
use std::sync::atomic::{AtomicBool, AtomicI64, AtomicU64, AtomicUsize, Ordering};
use std::sync::mpsc::{channel, Receiver, Sender};
use std::sync::{Arc, Condvar, Mutex, MutexGuard};

fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    // a panic is contained per request: a lock it held is still usable
    m.lock().unwrap_or_else(|e| e.into_inner())
}

// --------------------------------------------------------------------------------------------- cancellation

/// The cancels the host sent. A non-concurrent provider keeps the highest id cancelled (version 0: a stale cancel
/// never un-cancels the request being served); a concurrent one the set of cancelled ids among those it serves (or
/// has not read yet).
pub(crate) enum CancelState {
    Highest(AtomicI64),
    Set(Mutex<CancelSet>),
}

pub(crate) struct CancelSet {
    cancelled: HashSet<i64>,
    serving: HashSet<i64>,
    /// the highest request id read: a cancel of a higher one is kept for when it arrives
    highest: i64,
}

/// At most this many cancels of requests not read yet are kept (a host can't make the provider grow forever).
const EARLY_MAX: usize = 4096;

impl CancelState {
    fn new(concurrent: bool) -> CancelState {
        if concurrent {
            CancelState::Set(Mutex::new(CancelSet { cancelled: HashSet::new(), serving: HashSet::new(), highest: -1 }))
        } else {
            CancelState::Highest(AtomicI64::new(-2))
        }
    }
    fn cancel(&self, k: i64) {
        match self {
            CancelState::Highest(a) => {
                a.fetch_max(k, Ordering::SeqCst);
            }
            CancelState::Set(m) => {
                let mut s = lock(m);
                if s.serving.contains(&k) || (k > s.highest && s.cancelled.len() < EARLY_MAX) {
                    s.cancelled.insert(k);
                }
            }
        }
    }
    /// Request n was read (concurrent mode: cancels of it apply from now on until it is answered).
    fn begin(&self, n: i64) {
        if let (CancelState::Set(m), true) = (self, n >= 0) {
            let mut s = lock(m);
            s.highest = s.highest.max(n);
            s.serving.insert(n);
        }
    }
    /// Request n was answered: a later cancel of it is stale.
    fn end(&self, n: i64) {
        if let CancelState::Set(m) = self {
            let mut s = lock(m);
            s.serving.remove(&n);
            s.cancelled.remove(&n);
        }
    }
    fn is(&self, n: i64) -> bool {
        match self {
            CancelState::Highest(a) => a.load(Ordering::SeqCst) == n,
            CancelState::Set(m) => lock(m).cancelled.contains(&n),
        }
    }
}

/// Whether the host cancelled the request being served now. Cheap to clone and `Send`: a stream's iterator keeps
/// one (from `Ctx::cancel_token`) and checks it while it waits, since each read is a request of its own.
#[derive(Clone)]
pub struct Cancel {
    pub(crate) serving: Arc<AtomicI64>,
    pub(crate) state: Arc<CancelState>,
}

impl Cancel {
    /// A token that is never cancelled (to build a stream outside a request, in tests).
    pub fn never() -> Cancel {
        Cancel { serving: Arc::new(AtomicI64::new(-1)), state: Arc::new(CancelState::new(false)) }
    }
    /// The host cancelled the request being served: stop as soon as possible and return anything (an error, say);
    /// the answer is discarded, and a stream the request made or read is dropped (a writer aborted).
    pub fn is_cancelled(&self) -> bool {
        let s = self.serving.load(Ordering::SeqCst);
        s >= 0 && self.state.is(s)
    }
}

/// A request id as the cancel bookkeeping keeps it (-1: not one the host can cancel).
fn wire_id(id: &Json) -> i64 {
    match id {
        Json::Num(n) if *n >= 0.0 && n.fract() == 0.0 && *n <= 9007199254740992.0 => *n as i64,
        _ => -1,
    }
}

// ------------------------------------------------------------------------------------------------ the link

enum CellState {
    /// returned by a request not answered yet: the latest value published meanwhile
    Pending(Option<Json>),
    Live,
}

struct Calls {
    waiting: HashMap<u64, Sender<Reply>>,
    /// replies read before their call was made (only a scripted host does that): kept for it
    early: HashMap<u64, Reply>,
    closed: bool,
}

/// The connection's shared state: the output, the calls waiting for a reply, the cells, the cancels.
pub(crate) struct Link {
    out: Mutex<Box<dyn Write + Send>>,
    calls: Mutex<Calls>,
    last_call: AtomicU64,
    /// calls made and not settled (a non-concurrent provider refuses a request meanwhile: it would deadlock)
    outstanding: AtomicUsize,
    cells: Mutex<HashMap<u64, CellState>>,
    last_cell: AtomicU64,
    closed: AtomicBool,
    pub(crate) cancels: Arc<CancelState>,
}

fn write_line(w: &mut dyn Write, msg: &Json, frame: Option<&[u8]>) {
    let mut line = msg.to_string();
    line.push('\n');
    let _ = w.write_all(line.as_bytes());
    if let Some(b) = frame {
        let _ = w.write_all(b);
    }
}

impl Link {
    fn new(out: Box<dyn Write + Send>, concurrent: bool) -> Link {
        Link {
            out: Mutex::new(out),
            calls: Mutex::new(Calls { waiting: HashMap::new(), early: HashMap::new(), closed: false }),
            last_call: AtomicU64::new(0),
            outstanding: AtomicUsize::new(0),
            cells: Mutex::new(HashMap::new()),
            last_cell: AtomicU64::new(0),
            closed: AtomicBool::new(false),
            cancels: Arc::new(CancelState::new(concurrent)),
        }
    }

    /// One message (and the frame after it), whole.
    pub(crate) fn send(&self, msg: &Json, frame: Option<&[u8]>) {
        let mut w = lock(&self.out);
        write_line(&mut **w, msg, frame);
        let _ = w.flush();
    }

    /// A request's answer; when it gives a cell, the cell is live from now on (a value published before is sent
    /// right after the answer).
    fn answer(&self, msg: &Json, frame: Option<&[u8]>, cell: Option<u64>) {
        let mut w = lock(&self.out);
        write_line(&mut **w, msg, frame);
        if let Some(c) = cell {
            let mut cells = lock(&self.cells);
            if let Some(st) = cells.get_mut(&c) {
                if let CellState::Pending(Some(v)) = std::mem::replace(st, CellState::Live) {
                    write_line(&mut **w, &publish_msg(c, v), None);
                }
            }
        }
        let _ = w.flush();
    }

    pub(crate) fn register_call(&self) -> Result<(u64, Receiver<Reply>), EffectError> {
        let (tx, rx) = channel();
        let mut calls = lock(&self.calls);
        let k = self.last_call.fetch_add(1, Ordering::SeqCst) + 1;
        if let Some(r) = calls.early.remove(&k) {
            let _ = tx.send(r);
        } else if calls.closed {
            return Err(EffectError::new("failed", "the host closed the connection"));
        } else {
            calls.waiting.insert(k, tx);
        }
        self.outstanding.fetch_add(1, Ordering::SeqCst);
        Ok((k, rx))
    }

    /// A call number for a call that has no reply (a `cancel`).
    pub(crate) fn call_number(&self) -> u64 {
        self.last_call.fetch_add(1, Ordering::SeqCst) + 1
    }

    pub(crate) fn forget_call(&self, k: u64) {
        lock(&self.calls).waiting.remove(&k);
        self.outstanding.fetch_sub(1, Ordering::SeqCst);
    }

    fn route_reply(&self, k: u64, r: Reply) {
        let mut calls = lock(&self.calls);
        if let Some(tx) = calls.waiting.remove(&k) {
            let _ = tx.send(r);
        } else if k > self.last_call.load(Ordering::SeqCst) && calls.early.len() < EARLY_MAX {
            calls.early.insert(k, r);
        } // else: a call already settled (abandoned): dropped
    }

    /// The input ended: calls waiting fail, cells stop.
    fn close(&self) {
        self.closed.store(true, Ordering::SeqCst);
        let mut calls = lock(&self.calls);
        calls.closed = true;
        calls.waiting.clear();
        drop(calls);
        lock(&self.cells).clear();
    }

    pub(crate) fn new_cell(&self) -> u64 {
        let c = self.last_cell.fetch_add(1, Ordering::SeqCst) + 1;
        lock(&self.cells).insert(c, CellState::Pending(None));
        c
    }

    pub(crate) fn publish(&self, c: u64, v: Json) -> bool {
        if self.closed.load(Ordering::SeqCst) {
            return false;
        }
        let mut w = lock(&self.out);
        let mut cells = lock(&self.cells);
        match cells.get_mut(&c) {
            None => false,
            Some(CellState::Pending(slot)) => {
                *slot = Some(v);
                true
            }
            Some(CellState::Live) => {
                write_line(&mut **w, &publish_msg(c, v), None);
                let _ = w.flush();
                true
            }
        }
    }

    pub(crate) fn watched(&self, c: u64) -> bool {
        !self.closed.load(Ordering::SeqCst) && lock(&self.cells).contains_key(&c)
    }

    fn unwatch(&self, c: u64) {
        lock(&self.cells).remove(&c);
    }
}

fn publish_msg(c: u64, v: Json) -> Json {
    Json::obj(&[("publish", Json::Num(c as f64)), ("value", v)])
}

// ------------------------------------------------------------------------------------------------ the input

enum Incoming {
    /// a request, and the byte frame that followed it
    Msg(Json, Option<Vec<u8>>),
    /// a line that isn't a JSON object (or is nested too deeply to read)
    Unreadable,
}

enum Route {
    Main(Sender<Incoming>),
    Concurrent(Arc<Server>),
}

fn unreadable_answer() -> Json {
    // answered, never skipped: a host waiting for an answer would wait forever (it reads id null as the
    // connection being out of step)
    let e = EffectError::new("failed", "an unreadable message (not JSON, or nested too deeply)");
    Json::obj(&[("id", Json::Null), ("error", error_json(&e))])
}

/// The dispatcher: requests to their server, replies to the call waiting for them, cancels recorded at once.
/// Returns at the end of the input (or when it can't be trusted: a frame of no length, a frame cut short).
///
/// `canonicalize` and `parent` are answered here, at once, whatever is being served (version 1: the host may need
/// them to answer this provider's own call, e.g. a location chain for an `allows`).
fn read_input(mut input: Box<dyn BufRead + Send>, link: &Arc<Link>, route: &Route, types: &[ResourceType]) {
    loop {
        let mut line = Vec::new();
        match input.read_until(b'\n', &mut line) {
            Ok(0) | Err(_) => return,
            Ok(_) => {}
        }
        let msg = match std::str::from_utf8(&line).ok().and_then(|s| Json::parse(s).ok()) {
            Some(m @ Json::Obj(_)) => m,
            _ => {
                match route {
                    Route::Main(tx) => {
                        if tx.send(Incoming::Unreadable).is_err() {
                            return;
                        }
                    }
                    Route::Concurrent(_) => link.send(&unreadable_answer(), None),
                }
                continue;
            }
        };
        let method = match msg.opt("method") {
            Some(Json::Str(m)) => Some(m.clone()),
            Some(_) => Some(String::new()),
            None => None,
        };
        if method.is_none() {
            if let Some(k) = msg.opt("reply") {
                let k = wire_id(k);
                let frame = match frame_of(&mut *input, &msg) {
                    Ok(f) => f,
                    Err(()) => return, // out of step: nothing after it can be trusted
                };
                if k > 0 {
                    link.route_reply(k as u64, Reply { msg, frame });
                }
                continue;
            }
            if let Some(k) = msg.opt("cancel") {
                let k = wire_id(k);
                if k >= 0 {
                    link.cancels.cancel(k);
                }
                continue;
            }
        }
        let frame = if method.as_deref() == Some("write") {
            match frame_of(&mut *input, &msg) {
                Ok(f) => f,
                Err(()) => return,
            }
        } else {
            None
        };
        if matches!(method.as_deref(), Some("canonicalize" | "parent")) {
            let mut a = type_answer(types, method.as_deref().unwrap_or(""), &msg);
            if let Json::Obj(m) = &mut a {
                m.insert("id".into(), msg.get("id").cloned().unwrap_or(Json::Null));
            }
            link.send(&a, None);
            continue;
        }
        match route {
            Route::Main(tx) => {
                if link.outstanding.load(Ordering::SeqCst) > 0 {
                    // the serving thread waits for the host's answer to a call: this request would wait for it,
                    // and the call's answer may wait for this request (reentrancy): refused
                    let e = EffectError::new("failed", "this provider is not concurrent: a request while it \
                                                        waits for the host's answer to a call is refused");
                    let id = msg.get("id").cloned().unwrap_or(Json::Null);
                    link.send(&Json::obj(&[("id", id), ("error", error_json(&e))]), None);
                    continue;
                }
                if tx.send(Incoming::Msg(msg, frame)).is_err() {
                    return;
                }
            }
            Route::Concurrent(s) => s.dispatch(msg, frame),
        }
    }
}

/// The frame announced by a message's `bytes`, if any (Err: a length that isn't one, or the frame cut short).
fn frame_of(input: &mut dyn BufRead, msg: &Json) -> Result<Option<Vec<u8>>, ()> {
    match msg.opt("bytes") {
        None => Ok(None),
        Some(Json::Num(k)) if *k >= 0.0 && k.fract() == 0.0 => read_exact(input, *k as usize).map(Some).map_err(|_| ()),
        Some(_) => Err(()),
    }
}

pub(crate) fn read_exact(r: &mut dyn BufRead, n: usize) -> io::Result<Vec<u8>> {
    let mut b = Vec::new();
    // (not vec![0; n] first: a hostile length must not allocate before the bytes arrive)
    let got = r.take(n as u64).read_to_end(&mut b)?;
    if got != n {
        return Err(io::Error::new(io::ErrorKind::UnexpectedEof, "a byte frame was cut short"));
    }
    Ok(b)
}

// ---------------------------------------------------------------------------------------- requests, streams

pub(crate) fn serve(mut p: Provider, input: Box<dyn BufRead + Send>, output: Box<dyn Write + Send>) {
    let link = Arc::new(Link::new(output, p.concurrent));
    let manifest = p.manifest();
    let types: Arc<Vec<ResourceType>> = Arc::new(std::mem::take(&mut p.rtypes));
    if p.concurrent {
        let server = Arc::new(Server::new(p, manifest, types.clone(), link.clone()));
        read_input(input, &link, &Route::Concurrent(server.clone()), &types);
        link.close();
        server.shutdown();
        server.workers.wait_idle();
    } else {
        let (tx, rx) = channel();
        let l = link.clone();
        let t = types.clone();
        let reader = std::thread::spawn(move || {
            let route = Route::Main(tx);
            read_input(input, &l, &route, &t);
            l.close();
            drop(route); // after close: the serving thread sees the end of the input with every call settled
        });
        serve_main(p, manifest, &types, &link, rx);
        let _ = reader.join();
    }
}

enum Live {
    Reader(Source),
    Writer(Box<dyn Sink>),
    /// a writer whose write failed: aborted, its failure kept for the close
    Failed(EffectError),
}

/// What an `invoke` gives: an answer, a stream to keep, or a cell.
enum Outcome {
    Answer(Json, Option<Vec<u8>>),
    Stream(Live, &'static str),
    Cell(Cell, Json),
}

fn outcome(out: Result<Out, EffectError>) -> Outcome {
    match out {
        Ok(Out::Value(v)) => Outcome::Answer(Json::obj(&[("result", v)]), None),
        Ok(Out::Bytes(b)) => Outcome::Answer(Json::obj(&[("bytes", Json::Num(b.len() as f64))]), Some(b)),
        Err(e) => Outcome::Answer(Json::obj(&[("error", error_json(&e))]), None),
        Ok(Out::Stream(mut s)) => Outcome::Stream(Live::Reader(Box::new(move |_: &Ctx| Ok(s.next()))), "reader"),
        Ok(Out::Reader(mut s)) => Outcome::Stream(Live::Reader(Box::new(move |_: &Ctx| s.next().transpose())), "reader"),
        Ok(Out::Source(s)) => Outcome::Stream(Live::Reader(s), "reader"),
        Ok(Out::Writer(w)) => Outcome::Stream(Live::Writer(w), "writer"),
        Ok(Out::Cell(c, v)) => Outcome::Cell(c, v),
    }
}

fn cell_answer(c: &Cell, v: Json) -> Json {
    Json::obj(&[("cell", Json::Num(c.n as f64)), ("value", v)])
}

fn stream_answer(sid: u64, direction: &str) -> Json {
    Json::obj(&[("stream", Json::Num(sid as f64)), ("direction", Json::str(direction))])
}

fn cancelled_answer() -> Json {
    Json::obj(&[("error", error_json(&EffectError::new("cancelled", "cancelled by the host")))])
}

pub(crate) fn error_json(e: &EffectError) -> Json {
    Json::obj(&[("code", Json::str(&e.code)), ("message", Json::str(&e.message))])
}

fn principal_of(msg: &Json) -> Option<String> {
    msg.get("principal").ok().and_then(|p| p.as_str().ok()).map(String::from)
}

fn str_field(msg: &Json, k: &str) -> String {
    msg.get(k).ok().and_then(|o| o.as_str().ok()).unwrap_or("").to_string()
}

fn number_field(msg: &Json, k: &str) -> u64 {
    match msg.get(k) {
        Ok(Json::Num(n)) if *n >= 0.0 => *n as u64,
        _ => 0,
    }
}

fn is_stream_method(m: &str) -> bool {
    matches!(m, "read" | "write" | "close" | "abort")
}

/// A write's item: a byte frame (raw bytes after the line), else JSON (`{"$bytes"}` is binary).
fn write_item(method: &str, msg: &Json, frame: Option<Vec<u8>>) -> Option<Result<Item, EffectError>> {
    if method != "write" {
        None
    } else if let Some(b) = frame {
        Some(Ok(Item::Bytes(b)))
    } else {
        Some(Item::from_wire(msg.get("item").cloned().unwrap_or(Json::Null)))
    }
}

/// Run provider code: a panic is the request's `failed` error, never the end of the provider (which every context
/// shares).
pub(crate) fn guard<T>(what: &str, f: impl FnOnce() -> Result<T, EffectError>) -> Result<T, EffectError> {
    match std::panic::catch_unwind(std::panic::AssertUnwindSafe(f)) {
        Ok(r) => r,
        Err(p) => {
            let why = p.downcast_ref::<&str>().map(|s| s.to_string())
                .or_else(|| p.downcast_ref::<String>().cloned())
                .unwrap_or_else(|| "a panic".into());
            Err(EffectError::new("failed", &format!("{what}: the provider failed ({why})")))
        }
    }
}

/// Abandon a stream end: a writer aborted (never finished), a reader dropped. Every drop of a stream end goes through
/// here: a panic in its `abort` or its `Drop` is caught, never the end of the provider (with `panic = "abort"` no
/// panic can be caught: such a provider isn't covered).
fn release(s: Live) {
    let _ = guard("release", || {
        match s {
            Live::Writer(w) => w.abort(),
            other => drop(other),
        }
        Ok(())
    });
}

/// One stream request on the stream in `slot` (None: no such stream; left None when the stream is gone):
/// Ok(None) for a write/close/abort done, Ok(Some(item or end)) for a read.
#[allow(clippy::type_complexity)]
fn stream_step(slot: &mut Option<Live>, method: &str, item: Option<Result<Item, EffectError>>, ctx: &Ctx)
    -> Result<Option<Option<Item>>, EffectError> {
    let closed = || EffectError::new("closed", "no such stream");
    match method {
        "read" => {
            let r = match slot.as_mut() {
                Some(Live::Reader(f)) => guard("read", || f(ctx)),
                Some(_) => return Err(EffectError::new("failed", "this stream is a writer: it can't be read")),
                None => return Err(closed()),
            };
            match r {
                Ok(Some(x)) => Ok(Some(Some(x))),
                Ok(None) => {
                    if let Some(s) = slot.take() {
                        release(s);
                    }
                    Ok(Some(None))
                }
                Err(e) => {
                    if let Some(s) = slot.take() {
                        release(s);
                    }
                    Err(e)
                }
            }
        }
        "write" => match slot.take() {
            Some(Live::Writer(mut w)) => {
                let item = item.unwrap_or_else(|| Err(EffectError::new("arg", "no item")));
                match item.and_then(|x| guard("write", || w.write_in(ctx, x))) {
                    Ok(()) => {
                        *slot = Some(Live::Writer(w));
                        Ok(None)
                    }
                    Err(e) => {
                        release(Live::Writer(w));
                        *slot = Some(Live::Failed(e.clone()));
                        Err(e)
                    }
                }
            }
            Some(Live::Failed(e)) => {
                let err = EffectError::new(&e.code, &format!("an earlier write failed: {}", e.message));
                *slot = Some(Live::Failed(e));
                Err(err)
            }
            Some(r) => {
                *slot = Some(r);
                Err(EffectError::new("failed", "this stream is a reader: it can't be written"))
            }
            None => Err(closed()),
        },
        "close" => match slot.take() {
            Some(Live::Writer(w)) => guard("close", || w.finish_in(ctx)).map(|_| None),
            Some(Live::Failed(e)) => {
                Err(EffectError::new(&e.code, &format!("not written: an earlier write failed: {}", e.message)))
            }
            Some(r) => {
                release(r);
                Ok(None)
            }
            None => Ok(None),
        },
        _ => {
            // abort: abandon without finishing (a reader is just dropped)
            if let Some(s) = slot.take() {
                release(s);
            }
            Ok(None)
        }
    }
}

#[allow(clippy::type_complexity)]
fn step_answer(r: Result<Option<Option<Item>>, EffectError>) -> (Json, Option<Vec<u8>>) {
    match r {
        Ok(None) => (Json::obj(&[("result", Json::Null)]), None),
        Ok(Some(None)) => (Json::obj(&[("end", Json::Bool(true))]), None),
        Ok(Some(Some(Item::Value(v)))) => (Json::obj(&[("item", v)]), None),
        Ok(Some(Some(Item::Bytes(b)))) => (Json::obj(&[("bytes", Json::Num(b.len() as f64))]), Some(b)),
        Err(e) => (Json::obj(&[("error", error_json(&e))]), None),
    }
}

/// `canonicalize`, `parent` or `release` of a resource type.
fn type_answer(types: &[ResourceType], method: &str, msg: &Json) -> Json {
    let t = str_field(msg, "type");
    let rt = types.iter().find(|r| r.name == t);
    let id = msg.get("ref").cloned().unwrap_or(Json::Null);
    let fail = |e: EffectError| Json::obj(&[("error", error_json(&e))]);
    let ok = |v: Json| Json::obj(&[("result", v)]);
    match method {
        "canonicalize" => {
            let r = match rt.and_then(|t| t.canon.as_ref()) {
                None => Ok(None),
                // a version-0 canonicalizer reads string ids only: anything else is refused
                Some(Canon::Local(c)) => match &id {
                    Json::Str(s) => guard("canonicalize", || Ok(lock(c)(s).map(Json::Str))),
                    _ => Ok(None),
                },
                Some(Canon::Shared(c)) => guard("canonicalize", || Ok(c(&id))),
            };
            match r {
                Ok(Some(v)) => ok(v),
                Ok(None) => fail(EffectError::new("arg", "not a valid id")),
                Err(e) => fail(e),
            }
        }
        "parent" => match rt.and_then(|t| t.parent.as_ref()) {
            None => fail(EffectError::new("arg", "this resource type has no parent function")),
            Some(f) => match guard("parent", || Ok(f(&id))) {
                Ok(Some(r)) => ok(r.to_json()),
                Ok(None) => ok(Json::Null),
                Err(e) => fail(e),
            },
        },
        _ => {
            // release: answered null whatever happens (an unknown id, a type that isn't runtime)
            if let Some(f) = rt.and_then(|t| t.release.as_ref()) {
                let _ = guard("release", || {
                    f(&id);
                    Ok(())
                });
            }
            ok(Json::Null)
        }
    }
}

/// The answer to a request that is neither an invocation nor a stream's.
fn other_request(manifest: &Json, link: &Link, method: &str, msg: &Json, types: &[ResourceType]) -> Json {
    match method {
        "describe" => Json::obj(&[("result", manifest.clone())]),
        "canonicalize" | "parent" | "release" => type_answer(types, method, msg),
        "unwatch" => {
            link.unwatch(number_field(msg, "cell"));
            Json::obj(&[("result", Json::Null)])
        }
        _ => Json::obj(&[("error", error_json(&EffectError::new("no_command", "unknown method")))]),
    }
}

// ------------------------------------------------------------------------------- non-concurrent: one thread

fn serve_main(mut p: Provider, manifest: Json, types: &[ResourceType], link: &Arc<Link>, rx: Receiver<Incoming>) {
    let slot = Arc::new(AtomicI64::new(-1));
    let cancel = crate::Cancel { serving: slot.clone(), state: link.cancels.clone() };
    let mut streams: BTreeMap<u64, Live> = BTreeMap::new();
    let mut next_stream = 0u64;
    while let Ok(incoming) = rx.recv() {
        let (msg, frame) = match incoming {
            Incoming::Msg(m, f) => (m, f),
            Incoming::Unreadable => {
                link.send(&unreadable_answer(), None);
                continue;
            }
        };
        let id = msg.get("id").cloned().unwrap_or(Json::Null);
        let method = str_field(&msg, "method");
        slot.store(wire_id(&id), Ordering::SeqCst);
        let mut ctx = Ctx::new(None, id.clone(), cancel.clone(), link.clone());
        let mut cell = None;
        let mut made = None;
        let mut used = None;
        let (mut answer, mut raw) = match method.as_str() {
            "invoke" => {
                let op = str_field(&msg, "operation");
                let args = msg.get("args").cloned().unwrap_or(Json::Obj(BTreeMap::new()));
                ctx.principal = principal_of(&msg);
                let out = match p.effects.iter_mut().find(|(e, _)| e.name == op) {
                    None => Err(EffectError::new("no_command", &format!("no operation {op}"))),
                    Some((_, Handler::Local(h))) => guard(&op, || h(&mut ctx, &args)),
                    Some((_, Handler::Shared(h))) => guard(&op, || h(&mut ctx, &args)),
                };
                match outcome(out) {
                    Outcome::Answer(a, r) => (a, r),
                    Outcome::Cell(c, v) => {
                        let a = cell_answer(&c, v);
                        cell = Some(c);
                        (a, None)
                    }
                    Outcome::Stream(live, direction) => {
                        next_stream += 1;
                        streams.insert(next_stream, live);
                        made = Some(next_stream);
                        (stream_answer(next_stream, direction), None)
                    }
                }
            }
            m if is_stream_method(m) => {
                let sid = number_field(&msg, "stream");
                used = Some(sid);
                let mut s = streams.remove(&sid);
                let item = write_item(m, &msg, frame);
                let r = stream_step(&mut s, m, item, &ctx);
                if let Some(s) = s {
                    streams.insert(sid, s);
                }
                step_answer(r)
            }
            m => (other_request(&manifest, link, m, &msg, types), None),
        };
        if ctx.cancelled() {
            // the host gave up on this request: a stream it made is released, a stream it used abandoned
            for sid in [made, used].into_iter().flatten() {
                if let Some(s) = streams.remove(&sid) {
                    release(s);
                }
            }
            if let Some(c) = cell.take() {
                link.unwatch(c.n);
            }
            answer = cancelled_answer();
            raw = None;
        }
        slot.store(-1, Ordering::SeqCst);
        if let Json::Obj(m) = &mut answer {
            m.insert("id".into(), id);
        }
        link.answer(&answer, raw.as_deref(), cell.map(|c| c.n));
    }
    for (_, s) in streams {
        release(s);
    }
}

// ------------------------------------------------------------------------------- concurrent: thread per request

struct Job {
    id: Json,
    method: String,
    msg: Json,
    frame: Option<Vec<u8>>,
}

/// The threads serving requests (and streams): `serve` returns once they are all done.
struct Workers {
    n: Mutex<usize>,
    idle: Condvar,
}

impl Workers {
    /// Run `f` on a thread of its own: false (and `f` dropped, never run) if no thread can be had.
    fn spawn(self: &Arc<Self>, f: impl FnOnce() + Send + 'static) -> bool {
        *lock(&self.n) += 1;
        struct Done(Arc<Workers>);
        impl Drop for Done {
            fn drop(&mut self) {
                *lock(&self.0.n) -= 1;
                self.0.idle.notify_all();
            }
        }
        let done = Done(self.clone());
        let spawned = std::thread::Builder::new().stack_size(8 << 20).spawn(move || {
            let _done = done;
            f()
        });
        // no thread to be had: never run here, on the reader's thread (a request waiting for one of its calls'
        // replies would wait for the reader: a deadlock). The `Done` went with the closure.
        spawned.is_ok()
    }
    fn wait_idle(&self) {
        let mut n = lock(&self.n);
        while *n > 0 {
            n = self.idle.wait(n).unwrap_or_else(|e| e.into_inner());
        }
    }
}

struct Server {
    link: Arc<Link>,
    manifest: Json,
    effects: HashMap<String, SharedHandler>,
    types: Arc<Vec<ResourceType>>,
    /// each live stream's thread (the one that made it); None once the input ended
    streams: Mutex<Option<HashMap<u64, Sender<Job>>>>,
    next_stream: AtomicU64,
    workers: Arc<Workers>,
}

impl Server {
    fn new(p: Provider, manifest: Json, types: Arc<Vec<ResourceType>>, link: Arc<Link>) -> Server {
        let mut effects = HashMap::new();
        for (e, h) in p.effects {
            match h {
                Handler::Shared(h) => {
                    effects.entry(e.name).or_insert(h);
                }
                Handler::Local(_) => panic!("lisse_provider: a concurrent provider's operations are registered with \
                                             effect_concurrent (Send + Sync); {} isn't", e.name),
            }
        }
        Server { link, manifest, effects, types, streams: Mutex::new(Some(HashMap::new())),
                 next_stream: AtomicU64::new(0), workers: Arc::new(Workers { n: Mutex::new(0), idle: Condvar::new() }) }
    }

    fn dispatch(self: &Arc<Self>, msg: Json, frame: Option<Vec<u8>>) {
        let id = msg.get("id").cloned().unwrap_or(Json::Null);
        let method = str_field(&msg, "method");
        self.link.cancels.begin(wire_id(&id));
        let job = Job { id, method, msg, frame };
        if is_stream_method(&job.method) {
            // to the stream's thread (sent under the lock: a stream retiring drains every job sent to it)
            let sid = number_field(&job.msg, "stream");
            let job = {
                let streams = lock(&self.streams);
                match streams.as_ref().and_then(|m| m.get(&sid)) {
                    Some(tx) => match tx.send(job) {
                        Ok(()) => return,
                        Err(e) => e.0,
                    },
                    None => job,
                }
            };
            self.no_stream(job);
            return;
        }
        let slot = Arc::new(Mutex::new(Some(job)));
        let (s, j) = (self.clone(), slot.clone());
        let spawned = self.workers.spawn(move || {
            let job = lock(&j).take();
            if let Some(job) = job {
                s.work(job)
            }
        });
        if !spawned {
            let job = lock(&slot).take();
            if let Some(job) = job {
                // answered, never left waiting: the host sees a failed request, the provider goes on
                let ctx = self.ctx(&job, None, &Arc::new(AtomicI64::new(-1)));
                let e = EffectError::new("failed", "the provider couldn't start a thread to serve the request");
                self.finish(&ctx, Json::obj(&[("error", error_json(&e))]), None, None);
            }
        }
    }

    fn ctx(&self, job: &Job, principal: Option<String>, slot: &Arc<AtomicI64>) -> Ctx {
        slot.store(wire_id(&job.id), Ordering::SeqCst);
        Ctx::new(principal, job.id.clone(), crate::Cancel { serving: slot.clone(), state: self.link.cancels.clone() },
                 self.link.clone())
    }

    /// Answer a request (an error `cancelled` instead if the host cancelled it): true if it wasn't cancelled.
    fn finish(&self, ctx: &Ctx, answer: Json, raw: Option<Vec<u8>>, cell: Option<&Cell>) -> bool {
        let cancelled = ctx.cancelled();
        let (mut answer, raw) = if cancelled { (cancelled_answer(), None) } else { (answer, raw) };
        if let Json::Obj(m) = &mut answer {
            m.insert("id".into(), ctx.request_id().clone());
        }
        if cancelled {
            if let Some(c) = cell {
                self.link.unwatch(c.n);
            }
        }
        self.link.answer(&answer, raw.as_deref(), if cancelled { None } else { cell.map(|c| c.n) });
        self.link.cancels.end(wire_id(ctx.request_id()));
        !cancelled
    }

    /// A stream request for a stream that isn't there (anymore).
    fn no_stream(&self, job: Job) {
        let ctx = self.ctx(&job, None, &Arc::new(AtomicI64::new(-1)));
        let (a, raw) = step_answer(stream_step(&mut None, &job.method, None, &ctx));
        self.finish(&ctx, a, raw, None);
    }

    fn work(&self, job: Job) {
        let slot = Arc::new(AtomicI64::new(-1));
        if job.method != "invoke" {
            let ctx = self.ctx(&job, None, &slot);
            let a = other_request(&self.manifest, &self.link, &job.method, &job.msg, &self.types);
            self.finish(&ctx, a, None, None);
            return;
        }
        let principal = principal_of(&job.msg);
        let mut ctx = self.ctx(&job, principal, &slot);
        let op = str_field(&job.msg, "operation");
        let args = job.msg.get("args").cloned().unwrap_or(Json::Obj(BTreeMap::new()));
        let out = match self.effects.get(&op) {
            None => Err(EffectError::new("no_command", &format!("no operation {op}"))),
            Some(h) => guard(&op, || h(&mut ctx, &args)),
        };
        match outcome(out) {
            Outcome::Answer(a, raw) => {
                self.finish(&ctx, a, raw, None);
            }
            Outcome::Cell(c, v) => {
                let a = cell_answer(&c, v);
                self.finish(&ctx, a, None, Some(&c));
            }
            Outcome::Stream(live, direction) => {
                let sid = self.next_stream.fetch_add(1, Ordering::SeqCst) + 1;
                let (tx, rx) = channel();
                let registered = match lock(&self.streams).as_mut() {
                    Some(m) => {
                        m.insert(sid, tx);
                        true
                    }
                    None => false,
                };
                if !registered {
                    release(live);
                    let e = EffectError::new("failed", "the connection ended");
                    self.finish(&ctx, Json::obj(&[("error", error_json(&e))]), None, None);
                    return;
                }
                if self.finish(&ctx, stream_answer(sid, direction), None, None) {
                    self.own_stream(sid, Some(live), rx, &slot);
                } else {
                    // cancelled: the stream it made is released
                    release(live);
                    self.retire(sid, &rx);
                }
            }
        }
    }

    /// Serve a stream's requests, one at a time, on the thread that made it, until it is gone.
    fn own_stream(&self, sid: u64, mut cur: Option<Live>, rx: Receiver<Job>, slot: &Arc<AtomicI64>) {
        while let Ok(job) = rx.recv() {
            let ctx = self.ctx(&job, None, slot);
            let item = write_item(&job.method, &job.msg, job.frame);
            let (a, raw) = step_answer(stream_step(&mut cur, &job.method, item, &ctx));
            if ctx.cancelled() {
                // a stream used by a cancelled request is abandoned
                if let Some(s) = cur.take() {
                    release(s);
                }
            }
            self.finish(&ctx, a, raw, None);
            slot.store(-1, Ordering::SeqCst);
            if cur.is_none() {
                break;
            }
        }
        self.retire(sid, &rx);
        if let Some(s) = cur {
            release(s); // the input ended with the stream open
        }
    }

    /// The stream is gone: no new request reaches it, and those already sent are answered as for no stream.
    fn retire(&self, sid: u64, rx: &Receiver<Job>) {
        if let Some(m) = lock(&self.streams).as_mut() {
            m.remove(&sid);
        }
        while let Ok(job) = rx.try_recv() {
            self.no_stream(job);
        }
    }

    /// The input ended: every stream's thread releases its stream.
    fn shutdown(&self) {
        *lock(&self.streams) = None;
    }
}

#[allow(dead_code)]
fn _assert_send_sync() {
    fn ss<T: Send + Sync>() {}
    ss::<Ctx>();
    ss::<Cell>();
    ss::<crate::Cancel>();
    ss::<ResourceType>();
}
