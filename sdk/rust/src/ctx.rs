//! What a handler receives: the request's context, and every call back to the host (docs/PROTOCOL.md, version 1:
//! "Provider to host").

use crate::serve::{Cancel, Link};
use crate::{EffectError, Item, Json, Ref};
use std::collections::BTreeMap;
use std::sync::mpsc::{Receiver, RecvTimeoutError};
use std::sync::Arc;
use std::time::Duration;

/// Under whose authority a call to the host is decided (spec/composition.md §4.1).
#[derive(Clone, Debug, Default, PartialEq)]
pub enum Authority {
    /// The calling invocation's authority, unchanged (the default; omitted on the wire).
    #[default]
    Caller,
    /// The provider's own grant for the running operation only (`rt.grant`), never the caller's.
    Provider,
    /// The caller's authority and a restriction (it can only remove): the action matches one of `actions`, every
    /// resource is one of `resources` and lies under one of `under` (each when given).
    Restrict { actions: Option<Vec<String>>, resources: Option<Vec<Ref>>, under: Option<Vec<Ref>> },
}

impl Authority {
    /// The `authority` field of a call (None: the default, omitted).
    pub fn wire(&self) -> Option<Json> {
        match self {
            Authority::Caller => None,
            Authority::Provider => Some(Json::str("provider")),
            Authority::Restrict { actions, resources, under } => {
                let mut g = BTreeMap::new();
                if let Some(a) = actions {
                    g.insert("actions".to_string(), Json::Arr(a.iter().map(|x| Json::str(x)).collect()));
                }
                if let Some(r) = resources {
                    g.insert("resources".to_string(), Json::Arr(r.iter().map(Ref::to_json).collect()));
                }
                if let Some(u) = under {
                    g.insert("under".to_string(), Json::Arr(u.iter().map(Ref::to_json).collect()));
                }
                Some(Json::obj(&[("restrict", Json::Obj(g))]))
            }
        }
    }
}

/// A live stream of the host's, given to this provider (`{"$stream": n}` in arguments, callback results): read or
/// write it with the `Ctx` of any later request of this provider (the host decides whether that request may).
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub struct HostStream(pub u64);

/// A watch of the host's (`{"$watch": n}`): observe it with `Ctx::snapshot` / `Ctx::next`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub struct HostWatch(pub u64);

fn handle(v: &Json, key: &str) -> Result<u64, EffectError> {
    match v {
        Json::Obj(m) if m.len() == 1 => match m.get(key) {
            Some(Json::Num(n)) if *n >= 0.0 && n.fract() == 0.0 => Ok(*n as u64),
            _ => Err(EffectError::new("arg", &format!("expected a host handle {{\"{key}\": n}}"))),
        },
        _ => Err(EffectError::new("arg", &format!("expected a host handle {{\"{key}\": n}}"))),
    }
}

impl HostStream {
    pub fn from_json(v: &Json) -> Result<HostStream, EffectError> {
        handle(v, "$stream").map(HostStream)
    }
    /// `{"$stream": n}`: pass it on (an argument of a nested call), or return it (`Out::Value`).
    pub fn to_json(&self) -> Json {
        Json::obj(&[("$stream", Json::Num(self.0 as f64))])
    }
}

impl HostWatch {
    pub fn from_json(v: &Json) -> Result<HostWatch, EffectError> {
        handle(v, "$watch").map(HostWatch)
    }
    pub fn to_json(&self) -> Json {
        Json::obj(&[("$watch", Json::Num(self.0 as f64))])
    }
}

/// A watch's value and revision (`snapshot`, `next`).
#[derive(Clone, Debug, PartialEq)]
pub struct Revision {
    pub value: Json,
    pub revision: i64,
}

/// An operation bound to a reference by `resolve`: invoke `operation` with `bind` merged into the arguments.
#[derive(Clone, Debug, PartialEq)]
pub struct Bound {
    pub operation: String,
    pub bind: BTreeMap<String, Json>,
}

/// The host's reply to a call: the message (`result`, `item`, `end`, `bytes` or `error`) and the frame after it.
#[derive(Clone, Debug, PartialEq)]
pub struct Reply {
    pub msg: Json,
    pub frame: Option<Vec<u8>>,
}

impl Reply {
    pub fn error(&self) -> Option<EffectError> {
        self.msg.opt("error").map(EffectError::from_wire)
    }
    /// `result` (null when absent), or the reply's error.
    pub fn into_result(self) -> Result<Json, EffectError> {
        if let Some(e) = self.error() {
            return Err(e);
        }
        Ok(self.msg.opt("result").cloned().unwrap_or(Json::Null))
    }
    /// A byte frame as `Item::Bytes`, else `result` as `Item::Value`; or the reply's error.
    pub fn into_item(self) -> Result<Item, EffectError> {
        if let Some(e) = self.error() {
            return Err(e);
        }
        match self.frame {
            Some(b) => Ok(Item::Bytes(b)),
            None => Ok(Item::Value(self.msg.opt("result").cloned().unwrap_or(Json::Null))),
        }
    }
    /// A read's answer: an item (a frame, or `item`: `{"$bytes"}` is binary), None at the end; or the error.
    pub fn into_read(self) -> Result<Option<Item>, EffectError> {
        if let Some(e) = self.error() {
            return Err(e);
        }
        if let Some(b) = self.frame {
            return Ok(Some(Item::Bytes(b)));
        }
        if self.msg.opt("end") == Some(&Json::Bool(true)) {
            return Ok(None);
        }
        match self.msg.get("item") {
            Ok(v) => Item::from_wire(v.clone()).map(Some),
            Err(_) => Err(EffectError::new("failed", "the host answered a read with neither an item nor the end")),
        }
    }
}

/// A call made to the host and not answered yet (`Ctx::call`): wait for its reply, or cancel it.
pub struct Pending {
    k: u64,
    in_id: Json,
    link: Arc<Link>,
    rx: Receiver<Reply>,
}

impl Pending {
    /// The call's number (`k`, unique on the connection).
    pub fn number(&self) -> u64 {
        self.k
    }
    /// Wait for the reply. An error only if the connection ended first (a reply's own error is in the `Reply`).
    pub fn wait(self) -> Result<Reply, EffectError> {
        self.rx.recv().map_err(|_| gone())
    }
    /// Wait at most `d`: None if no reply came meanwhile (the call is still outstanding).
    pub fn wait_timeout(&self, d: Duration) -> Option<Result<Reply, EffectError>> {
        match self.rx.recv_timeout(d) {
            Ok(r) => Some(Ok(r)),
            Err(RecvTimeoutError::Timeout) => None,
            Err(RecvTimeoutError::Disconnected) => Some(Err(gone())),
        }
    }
    /// Ask the host to cancel this call (`{"call": k', "in": n, "method": "cancel", "target": k}`, a call of its own
    /// that has no reply): this call's reply is then an error
    /// `cancelled` (or its answer, if it crossed the cancel). Still wait for it.
    pub fn cancel(&self) {
        self.canceller().cancel()
    }
    /// A handle that cancels this call from another thread.
    pub fn canceller(&self) -> CallCanceller {
        CallCanceller { k: self.k, in_id: self.in_id.clone(), link: self.link.clone() }
    }
}

impl Drop for Pending {
    fn drop(&mut self) {
        self.link.forget_call(self.k);
    }
}

/// Cancels one outstanding call (`Pending::canceller`); `Send`, `Clone`.
#[derive(Clone)]
pub struct CallCanceller {
    k: u64,
    in_id: Json,
    link: Arc<Link>,
}

impl CallCanceller {
    pub fn cancel(&self) {
        let k = self.link.call_number();
        self.link.send(&Json::obj(&[("call", Json::Num(k as f64)), ("in", self.in_id.clone()),
                                    ("method", Json::str("cancel")), ("target", Json::Num(self.k as f64))]), None);
    }
}

fn gone() -> EffectError {
    EffectError::new("failed", "the host closed the connection")
}

/// A live value this provider publishes (`Ctx::cell`, returned as `Out::Cell`). `Send + Sync + Clone`: keep it on
/// any thread and publish whenever the value changes, until `publish` returns false (the host unwatched it, or
/// the connection ended).
#[derive(Clone)]
pub struct Cell {
    pub(crate) n: u64,
    link: Arc<Link>,
}

impl Cell {
    pub fn number(&self) -> u64 {
        self.n
    }
    /// Publish a new value (`{"publish": c, "value": v}`). Before the request returning the cell is answered, the
    /// latest value is kept and published right after the answer. False once the cell is no longer watched.
    pub fn publish(&self, value: Json) -> bool {
        self.link.publish(self.n, value)
    }
    /// Is the cell still watched?
    pub fn watched(&self) -> bool {
        self.link.watched(self.n)
    }
}

/// What a handler receives from the host: the principal, whether the request was cancelled, and the calls back to
/// the host, each made for this request (`"in"`) and decided by the host under its authority (or the one a call
/// names). Every call blocks until the host answers (`call` gives the low-level `Pending`). `Ctx` is `Send + Sync`:
/// threads a handler starts (scoped) may call through it.
pub struct Ctx {
    pub principal: Option<String>,
    id: Json,
    cancel: Cancel,
    link: Arc<Link>,
}

impl Ctx {
    pub(crate) fn new(principal: Option<String>, id: Json, cancel: Cancel, link: Arc<Link>) -> Ctx {
        Ctx { principal, id, cancel, link }
    }

    /// The id of the request being served (the `in` of its calls).
    pub fn request_id(&self) -> &Json {
        &self.id
    }

    /// Has the host cancelled this request (a timeout, a race lost, the execution's end)? A handler that waits
    /// checks it and returns early (with an error, say): its answer is discarded anyway.
    pub fn cancelled(&self) -> bool {
        self.cancel.is_cancelled()
    }

    /// A token for a stream this handler returns: it tells whether the request being served *then* (a later read
    /// of the stream, a write) is cancelled, so an iterator that waits can stop. The SDK drops a stream whose read is
    /// cancelled (aborts a writer whose write is).
    pub fn cancel_token(&self) -> Cancel {
        self.cancel.clone()
    }

    /// Make a call to the host: `{"call": k, "in": <this request>, "method": method, ...fields}`, followed by
    /// `frame` (its length is set as `bytes`). Returns at once; `Pending::wait` gives the reply.
    pub fn call(&self, method: &str, fields: Json, frame: Option<Vec<u8>>) -> Result<Pending, EffectError> {
        let mut m = match fields {
            Json::Obj(m) => m,
            Json::Null => BTreeMap::new(),
            _ => return Err(EffectError::new("arg", "a call's fields are a record")),
        };
        let (k, rx) = self.link.register_call()?;
        m.insert("call".into(), Json::Num(k as f64));
        m.insert("in".into(), self.id.clone());
        m.insert("method".into(), Json::str(method));
        if let Some(b) = &frame {
            m.insert("bytes".into(), Json::Num(b.len() as f64));
        }
        let p = Pending { k, in_id: self.id.clone(), link: self.link.clone(), rx };
        self.link.send(&Json::Obj(m), frame.as_deref());
        Ok(p)
    }

    fn ask(&self, method: &str, fields: Vec<(&str, Json)>) -> Result<Reply, EffectError> {
        let m: BTreeMap<String, Json> = fields.into_iter().map(|(k, v)| (k.to_string(), v)).collect();
        self.call(method, Json::Obj(m), None)?.wait()
    }

    fn with_authority<'a>(mut fields: Vec<(&'a str, Json)>, authority: &Authority) -> Vec<(&'a str, Json)> {
        if let Some(a) = authority.wire() {
            fields.push(("authority", a));
        }
        fields
    }

    /// Would the current execution context allow `action` on this resource? (The host decides, with its policies;
    /// a domain operation uses this to touch only authorized resources.) Takes `&self`, so several closures of one
    /// handler (a walk's "may I list" and "may I open") can all ask. Anything but `true` is false.
    pub fn allows(&self, action: &str, rtype: &str, id: &str) -> bool {
        self.allows_ref(action, &Ref::str(rtype, id), &[], &Authority::Caller)
    }

    /// `allows` for any reference (a structured id), as a secondary access when `via` is not empty (the targets
    /// the operation went through to reach it: an indirection, a converted resource's source), under `authority`.
    pub fn allows_ref(&self, action: &str, r: &Ref, via: &[Ref], authority: &Authority) -> bool {
        let mut f = vec![("action", Json::str(action)), ("ref", r.wire())];
        if !via.is_empty() {
            f.push(("via", Json::Arr(via.iter().map(Ref::to_json).collect())));
        }
        match self.ask("allows", Self::with_authority(f, authority)) {
            Ok(r) => r.into_result().map(|v| v == Json::Bool(true)).unwrap_or(false),
            Err(_) => false,
        }
    }

    /// `allows` for many resources of one type at once, in one exchange with the host (a walk asks for a whole
    /// folder's entries): one answer per id, in order. Anything but a well-formed answer is all false.
    pub fn allows_each(&self, action: &str, rtype: &str, ids: &[String]) -> Vec<bool> {
        let ids: Vec<Json> = ids.iter().map(|i| Json::str(i)).collect();
        self.allows_each_ref(action, rtype, &ids, &[], &Authority::Caller)
    }

    /// `allows_each` with ids in wire form (structured ids), `via` and an authority.
    pub fn allows_each_ref(&self, action: &str, rtype: &str, ids: &[Json], via: &[Ref], authority: &Authority)
        -> Vec<bool> {
        if ids.is_empty() {
            return vec![];
        }
        let mut f = vec![("action", Json::str(action)), ("type", Json::str(rtype)), ("refs", Json::Arr(ids.to_vec()))];
        if !via.is_empty() {
            f.push(("via", Json::Arr(via.iter().map(Ref::to_json).collect())));
        }
        match self.ask("allows_each", Self::with_authority(f, authority)).and_then(Reply::into_result) {
            Ok(Json::Arr(xs)) if xs.len() == ids.len() => xs.iter().map(|x| *x == Json::Bool(true)).collect(),
            _ => vec![false; ids.len()],
        }
    }

    /// Invoke any operation (full name `ns.op`) as a nested invocation of this request: decided by the host (under
    /// `authority`), its result a value (`Item::Value`; a live stream is `{"$stream": h}`: `HostStream::from_json`)
    /// or binary data (`Item::Bytes`). Its fault is the error: what to do with it is the handler's choice.
    pub fn invoke(&self, operation: &str, args: Json, authority: &Authority) -> Result<Item, EffectError> {
        let f = vec![("operation", Json::str(operation)), ("args", args)];
        self.ask("invoke", Self::with_authority(f, authority))?.into_item()
    }

    /// The operations of `interface` bound to `r` (by the implementation for its type): each to invoke with its
    /// `bind` merged into the arguments (`invoke_bound`).
    pub fn resolve(&self, interface: &str, r: &Ref) -> Result<BTreeMap<String, Bound>, EffectError> {
        let v = self.ask("resolve", vec![("interface", Json::str(interface)), ("ref", r.to_json())])?.into_result()?;
        let bad = || EffectError::new("failed", "the host answered resolve with something else than a dictionary");
        let mut out = BTreeMap::new();
        for (name, b) in v.fields().map_err(|_| bad())? {
            let operation = b.get("operation").and_then(Json::as_str).map_err(|_| bad())?.to_string();
            let bind = match b.opt("bind") {
                None => BTreeMap::new(),
                Some(Json::Obj(m)) => m.clone(),
                Some(_) => return Err(bad()),
            };
            out.insert(name.clone(), Bound { operation, bind });
        }
        Ok(out)
    }

    /// Invoke a bound operation: `args` (a record, or null) with its `bind` merged in (the bound arguments win).
    pub fn invoke_bound(&self, b: &Bound, args: Json, authority: &Authority) -> Result<Item, EffectError> {
        let mut m = match args {
            Json::Obj(m) => m,
            Json::Null => BTreeMap::new(),
            _ => return Err(EffectError::new("arg", "arguments are a record")),
        };
        for (k, v) in &b.bind {
            m.insert(k.clone(), v.clone());
        }
        self.invoke(&b.operation, Json::Obj(m), authority)
    }

    /// `resolve` then `invoke_bound` of one of its operations: `ctx.open_interface("cu.content:Openable", "open",
    /// &r, Json::Null, &Authority::Caller)` opens any resource that implements `Openable`, whatever its provider.
    pub fn open_interface(&self, interface: &str, op: &str, r: &Ref, args: Json, authority: &Authority)
        -> Result<Item, EffectError> {
        let d = self.resolve(interface, r)?;
        let b = d.get(op).ok_or_else(|| {
            EffectError::new("no_implementation", &format!("{interface} has no operation {op}"))
        })?;
        self.invoke_bound(b, args, authority)
    }

    /// The implementations of `interface` the host knows that `args` selects: for each, its operations' full names.
    pub fn discover(&self, interface: &str, args: Json) -> Result<Vec<BTreeMap<String, String>>, EffectError> {
        let v = self.ask("discover", vec![("interface", Json::str(interface)), ("args", args)])?.into_result()?;
        let bad = || EffectError::new("failed", "the host answered discover with something else than a list");
        let mut out = vec![];
        for d in v.as_arr().map_err(|_| bad())? {
            let m = d.fields().map_err(|_| bad())?;
            out.push(m.iter().filter_map(|(k, v)| Some((k.clone(), v.as_str().ok()?.to_string()))).collect());
        }
        Ok(out)
    }

    /// Convert a reference to another type (spec/composition.md §1.5): the canonical `ref(to, {of: r})`.
    pub fn convert(&self, r: &Ref, to: &str) -> Result<Ref, EffectError> {
        let v = self.ask("convert", vec![("ref", r.to_json()), ("to", Json::str(to))])?.into_result()?;
        Ref::from_json(&v)
    }

    /// Read a host stream: an item, or None at its end.
    pub fn read(&self, h: &HostStream) -> Result<Option<Item>, EffectError> {
        self.ask("read", vec![("stream", Json::Num(h.0 as f64))])?.into_read()
    }

    /// Write into a host stream: binary data goes as a byte frame after the call line.
    pub fn write(&self, h: &HostStream, item: Item) -> Result<(), EffectError> {
        let f = Json::obj(&[("stream", Json::Num(h.0 as f64))]);
        let p = match item {
            Item::Bytes(b) => self.call("write", f, Some(b))?,
            Item::Value(v) => {
                let mut f = f;
                if let Json::Obj(m) = &mut f {
                    m.insert("item".into(), v);
                }
                self.call("write", f, None)?
            }
        };
        p.wait()?.into_result().map(|_| ())
    }

    /// Close a host stream (a writer's close is its commit, and can fail).
    pub fn close(&self, h: &HostStream) -> Result<(), EffectError> {
        self.ask("close", vec![("stream", Json::Num(h.0 as f64))])?.into_result().map(|_| ())
    }

    /// Abandon a host writer (never committed).
    pub fn abort(&self, h: &HostStream) -> Result<(), EffectError> {
        self.ask("abort", vec![("stream", Json::Num(h.0 as f64))])?.into_result().map(|_| ())
    }

    /// Copy `source` into `sink` on the host's side (the bytes never cross this connection): the count copied.
    pub fn pipe(&self, source: &HostStream, sink: &HostStream) -> Result<i64, EffectError> {
        let v = self.ask("pipe", vec![("source", Json::Num(source.0 as f64)), ("sink", Json::Num(sink.0 as f64))])?
            .into_result()?;
        v.as_i64().map_err(|_| EffectError::new("failed", "the host answered pipe with something else than a count"))
    }

    /// A host watch's current value.
    pub fn snapshot(&self, w: &HostWatch) -> Result<Revision, EffectError> {
        revision(self.ask("snapshot", vec![("watch", Json::Num(w.0 as f64))])?.into_result()?)
    }

    /// A host watch's next value after revision `after` (waits for it).
    pub fn next(&self, w: &HostWatch, after: i64) -> Result<Revision, EffectError> {
        revision(self.ask("next", vec![("watch", Json::Num(w.0 as f64)), ("after", Json::Num(after as f64))])?
            .into_result()?)
    }

    /// A new cell, to return as `Out::Cell(cell, first value)` and publish later values with.
    pub fn cell(&self) -> Cell {
        Cell { n: self.link.new_cell(), link: self.link.clone() }
    }
}

fn revision(v: Json) -> Result<Revision, EffectError> {
    let bad = || EffectError::new("failed", "the host answered with something else than {value, revision}");
    let revision = v.get("revision").and_then(Json::as_i64).map_err(|_| bad())?;
    let value = v.get("value").map_err(|_| bad())?.clone();
    Ok(Revision { value, revision })
}
