//! Reaching resources through the host only (spec/composition.md §3): every call here is a nested invocation of
//! the request being served, decided by the host under the caller's authority. Nothing names a provider or a
//! resource type: a reference is resolved against the catalogue's interfaces (coreutils/lib/interfaces.lis).
//!
//! Every call waits for its reply while watching the request's cancellation: once the host cancels the request, the
//! outstanding call is cancelled too (`Pending::cancel`) and, if no reply comes soon after, given up (the request
//! is answered `cancelled` anyway), so a read of a stream that never ends can't hold a cancelled request.

use lisse_provider::{Bound, Ctx, EffectError, HostStream, Item, Json, Pending, Ref, Reply};
use std::collections::BTreeMap;
use std::time::{Duration, Instant};

pub type R<T> = Result<T, EffectError>;

pub fn err(code: &str, msg: &str) -> EffectError {
    EffectError::new(code, msg)
}

pub fn cancelled() -> EffectError {
    err("cancelled", "cancelled by the host")
}

/// Faults a Lisse `attempt` doesn't catch: the native consumers never swallow them either.
pub fn fatal(e: &EffectError) -> bool {
    matches!(e.code.as_str(), "cancelled" | "effects" | "internal" | "bad_core")
}

pub const READABLE: &str = "std.content:Readable";
pub const OPENABLE: &str = "cu.content:Openable";
pub const WRITABLE: &str = "cu.content:Writable";
pub const STAT: &str = "cu.entry:Stat";
pub const LISTABLE: &str = "cu.tree:Listable";
pub const CREATABLE: &str = "cu.tree:Creatable";
pub const REMOVABLE: &str = "cu.entry:Removable";
pub const STOPPABLE: &str = "cu.proc:Stoppable";
pub const SEARCHABLE: &str = "std.search:Searchable";
pub const HASHABLE: &str = "cu.content:Hashable";
pub const SEEKABLE: &str = "std.stream:Seekable";
pub const JOURNAL: &str = "std.change:Journal";

/// The catalogue by name, as cu.lis's `I.all` (sorted: what `caps` lists).
pub const CATALOGUE: [(&str, &str); 11] = [
    ("Creatable", CREATABLE),
    ("Hashable", HASHABLE),
    ("Journal", JOURNAL),
    ("Listable", LISTABLE),
    ("Openable", OPENABLE),
    ("Readable", READABLE),
    ("Removable", REMOVABLE),
    ("Searchable", SEARCHABLE),
    ("Stat", STAT),
    ("Stoppable", STOPPABLE),
    ("Writable", WRITABLE),
];

const POLL: Duration = Duration::from_millis(20);
const GIVE_UP: Duration = Duration::from_secs(2);

/// Wait for a call's reply; cancel it when the request is cancelled.
pub fn wait(ctx: &Ctx, p: Pending) -> R<Reply> {
    let mut since: Option<Instant> = None;
    loop {
        if let Some(r) = p.wait_timeout(POLL) {
            return r;
        }
        if ctx.cancelled() {
            match since {
                None => {
                    p.cancel();
                    since = Some(Instant::now());
                }
                Some(t) if t.elapsed() > GIVE_UP => return Err(cancelled()),
                _ => {}
            }
        }
    }
}

fn ask(ctx: &Ctx, method: &str, fields: Vec<(&str, Json)>, frame: Option<Vec<u8>>) -> R<Reply> {
    if ctx.cancelled() {
        return Err(cancelled());
    }
    let m: BTreeMap<String, Json> = fields.into_iter().map(|(k, v)| (k.to_string(), v)).collect();
    let p = ctx.call(method, Json::Obj(m), frame)?;
    wait(ctx, p)
}

/// A nested invocation (the caller's authority): its result as a value (a byte frame as `{"$bytes"}`).
pub fn invoke(ctx: &Ctx, op: &str, args: Json) -> R<Json> {
    match ask(ctx, "invoke", vec![("operation", Json::str(op)), ("args", args)], None)?.into_item()? {
        Item::Value(v) => Ok(v),
        Item::Bytes(b) => Ok(Json::bytes(&b)),
    }
}

/// The operations of `iface` bound to `r` (the implementation for r's type, whichever provider has it).
pub fn resolve(ctx: &Ctx, iface: &str, r: &Ref) -> R<BTreeMap<String, Bound>> {
    if ctx.cancelled() {
        return Err(cancelled());
    }
    ctx.resolve(iface, r)
}

/// cu.lis's resolve_opt: None when nothing implements `iface` for r's type; any other fault is raised.
pub fn resolve_opt(ctx: &Ctx, iface: &str, r: &Ref) -> R<Option<BTreeMap<String, Bound>>> {
    match resolve(ctx, iface, r) {
        Ok(d) => Ok(Some(d)),
        Err(e) if e.code == "no_implementation" => Ok(None),
        Err(e) => Err(e),
    }
}

pub fn invoke_bound(ctx: &Ctx, b: &Bound, args: Json) -> R<Json> {
    let mut m = match args {
        Json::Obj(m) => m,
        _ => BTreeMap::new(),
    };
    for (k, v) in &b.bind {
        m.insert(k.clone(), v.clone());
    }
    invoke(ctx, &b.operation, Json::Obj(m))
}

pub fn bound<'a>(d: &'a BTreeMap<String, Bound>, iface: &str, op: &str) -> R<&'a Bound> {
    d.get(op).ok_or_else(|| err("no_implementation", &format!("{iface} has no operation {op}")))
}

/// `interfaces.resolve(iface, r)` then its operation `op` with `args`.
pub fn call(ctx: &Ctx, iface: &str, op: &str, r: &Ref, args: Json) -> R<Json> {
    let d = resolve(ctx, iface, r)?;
    invoke_bound(ctx, bound(&d, iface, op)?, args)
}

pub fn discover(ctx: &Ctx, iface: &str, args: Json) -> R<Vec<BTreeMap<String, String>>> {
    if ctx.cancelled() {
        return Err(cancelled());
    }
    ctx.discover(iface, args)
}

pub fn read(ctx: &Ctx, h: &HostStream) -> R<Option<Item>> {
    ask(ctx, "read", vec![("stream", Json::Num(h.0 as f64))], None)?.into_read()
}

pub fn write(ctx: &Ctx, h: &HostStream, data: Vec<u8>) -> R<()> {
    ask(ctx, "write", vec![("stream", Json::Num(h.0 as f64))], Some(data))?.into_result().map(|_| ())
}

pub fn close(ctx: &Ctx, h: &HostStream) -> R<()> {
    ask(ctx, "close", vec![("stream", Json::Num(h.0 as f64))], None)?.into_result().map(|_| ())
}

pub fn abort(ctx: &Ctx, h: &HostStream) {
    let _ = ask(ctx, "abort", vec![("stream", Json::Num(h.0 as f64))], None);
}

/// Host-side copy (closes both ends): the item count.
pub fn pipe(ctx: &Ctx, src: &HostStream, dst: &HostStream) -> R<i64> {
    let v = ask(ctx, "pipe", vec![("source", Json::Num(src.0 as f64)), ("sink", Json::Num(dst.0 as f64))], None)?
        .into_result()?;
    v.as_i64().map_err(|_| err("failed", "the host answered pipe with something else than a count"))
}

/// A stream result (`{"$stream": h}`), or what else it is.
pub fn as_stream(v: &Json) -> Option<HostStream> {
    HostStream::from_json(v).ok()
}

/// A record's fields (a `$record`-escaped one too).
pub fn fields(v: &Json) -> R<BTreeMap<String, Json>> {
    v.fields().cloned()
}

/// `merge(e, extra)`: a record with fields added (escaped again if a key needs it).
pub fn merge(e: &Json, extra: &[(&str, Json)]) -> R<Json> {
    let mut m = fields(e)?;
    for (k, v) in extra {
        m.insert(k.to_string(), v.clone());
    }
    Ok(Json::record(m))
}

pub fn get<'a>(e: &'a Json, k: &str) -> Option<&'a Json> {
    match e {
        Json::Obj(m) if m.len() == 1 && m.contains_key("$record") => m["$record"].opt(k),
        _ => e.opt(k),
    }
}

pub fn get_str<'a>(e: &'a Json, k: &str) -> &'a str {
    match get(e, k) {
        Some(Json::Str(s)) => s,
        _ => "",
    }
}

/// cu.lis's is_container: the entry's `container` when it has one, else kind "dir".
pub fn is_container(e: &Json) -> bool {
    match get(e, "container") {
        Some(Json::Bool(b)) => *b,
        _ => get_str(e, "kind") == "dir",
    }
}

pub fn entry_ref(e: &Json) -> R<Ref> {
    get(e, "ref").ok_or_else(|| err("type", "a list entry without a ref"))?.to_ref()
}

/// A `Known<Int>`'s value: Some(n) for known(n).
pub fn known_int(v: Option<&Json>) -> Option<i64> {
    let v = v?;
    if v.opt("$tag") == Some(&Json::str("known")) {
        v.opt("value")?.as_i64().ok()
    } else {
        None
    }
}

pub fn ok_or_attempt<T>(r: R<T>) -> R<Result<T, EffectError>> {
    match r {
        Err(e) if fatal(&e) => Err(e),
        x => Ok(x),
    }
}
