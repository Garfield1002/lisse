//! Expose a Rust library's operations to a Lisse host over the provider protocol (docs/PROTOCOL.md, version 1):
//! JSON lines on stdin/stdout, raw byte frames for bulk data. No Lisse interpreter is needed: the host checks the
//! Lisse contracts declared here, decides authorization, and only then asks this process to run an operation.
//!
//! ```ignore
//! let mut p = Provider::new("org.example.notes", "notes", "1.0");
//! p.resource_type("Note", Some(valid_name));
//! p.effect(Effect::new("read", "{of: Ref<Note>}", "Str").action("content.read").target("of"),
//!          |ctx, args| Ok(Out::Value(Json::Str(load(args.get("of")?.ref_id()?)?))));
//! p.implements("Note", "std.content:Readable", &[("get", "read")]);
//! p.serve();
//! ```
//!
//! A handler may use the host as a Lisse program does (version 1, spec/composition.md §3), through its `Ctx`:
//! `invoke`, `resolve` / `open_interface`, `discover`, `convert`, `allows_ref` (with `via` and an `Authority`), the
//! host streams and watches it was given (`HostStream`, `HostWatch`: `read`, `write`, `close`, `abort`, `pipe`,
//! `snapshot`, `next`), and return live values (`Out::Cell`). `Provider::concurrent` serves requests on a thread
//! each (handlers registered with `effect_concurrent`).

mod ctx;
mod serve;

pub use ctx::{Authority, Bound, CallCanceller, Cell, Ctx, HostStream, HostWatch, Pending, Reply, Revision};
pub use serve::Cancel;

use std::collections::BTreeMap;
use std::io::{self, BufRead, Write};
use std::sync::Arc;

// ------------------------------------------------------------------------------------------------------ JSON

/// A JSON value. Objects keep their keys sorted.
#[derive(Clone, Debug, PartialEq)]
pub enum Json {
    Null,
    Bool(bool),
    Num(f64),
    Str(String),
    Arr(Vec<Json>),
    Obj(BTreeMap<String, Json>),
}

impl Json {
    pub fn obj(pairs: &[(&str, Json)]) -> Json {
        Json::Obj(pairs.iter().map(|(k, v)| (k.to_string(), v.clone())).collect())
    }
    pub fn str(s: &str) -> Json {
        Json::Str(s.to_string())
    }
    /// A resource reference, as the protocol writes it.
    pub fn reference(rtype: &str, id: &str) -> Json {
        Json::obj(&[("$ref", Json::obj(&[("type", Json::str(rtype)), ("ref", Json::str(id))]))])
    }
    pub fn get(&self, key: &str) -> Result<&Json, EffectError> {
        match self {
            Json::Obj(m) => m.get(key).ok_or_else(|| EffectError::new("arg", &format!("missing argument {key}"))),
            _ => Err(EffectError::new("arg", "expected a record")),
        }
    }
    /// An optional field (`{depth?: Int}`): None when absent (or null), like a record type's optional field.
    pub fn opt(&self, key: &str) -> Option<&Json> {
        match self {
            Json::Obj(m) => m.get(key).filter(|v| **v != Json::Null),
            _ => None,
        }
    }
    pub fn as_str(&self) -> Result<&str, EffectError> {
        match self {
            Json::Str(s) => Ok(s),
            _ => Err(EffectError::new("arg", "expected a string")),
        }
    }
    /// The id of a reference ({"$ref": {"type", "ref"}}).
    pub fn ref_id(&self) -> Result<&str, EffectError> {
        self.get("$ref")?.get("ref")?.as_str()
    }
    pub fn ref_type(&self) -> Result<&str, EffectError> {
        self.get("$ref")?.get("type")?.as_str()
    }
    /// An integer (a JSON number with no fraction, within ±2^53).
    pub fn as_i64(&self) -> Result<i64, EffectError> {
        match self {
            Json::Num(n) if n.fract() == 0.0 && n.abs() <= 9007199254740992.0 => Ok(*n as i64),
            _ => Err(EffectError::new("arg", "expected an Int")),
        }
    }
    pub fn as_bool(&self) -> Result<bool, EffectError> {
        match self {
            Json::Bool(b) => Ok(*b),
            _ => Err(EffectError::new("arg", "expected a Bool")),
        }
    }
    /// A tagged value as the protocol writes it: `#name(value)`, or `#name` with no value
    /// (`Json::tagged("known", Some(Json::Num(3.0)))` is a `Known<Int>`, `Json::tagged("none", None)` an empty Option).
    pub fn tagged(tag: &str, value: Option<Json>) -> Json {
        match value {
            Some(v) => Json::obj(&[("$tag", Json::str(tag)), ("value", v)]),
            None => Json::obj(&[("$tag", Json::str(tag))]),
        }
    }

    /// A reference whose id is any wire value (a structured id: a record, a list, bytes, a nested reference).
    pub fn reference_to(rtype: &str, id: Json) -> Json {
        Ref::new(rtype, id).to_json()
    }
    /// The (structured) id of a reference, in wire form.
    pub fn ref_wire_id(&self) -> Result<&Json, EffectError> {
        self.get("$ref")?.get("ref")
    }
    /// A reference (`{"$ref": ...}`, or the bare `{"type", "ref"}`).
    pub fn to_ref(&self) -> Result<Ref, EffectError> {
        Ref::from_json(self)
    }
    /// Binary data as JSON: `{"$bytes": base64}` (a bytes id, a Bytes argument or result).
    pub fn bytes(b: &[u8]) -> Json {
        Json::obj(&[("$bytes", Json::Str(base64_encode(b)))])
    }
    /// The bytes of `{"$bytes": base64}`.
    pub fn as_bytes(&self) -> Result<Vec<u8>, EffectError> {
        match self {
            Json::Obj(m) if m.len() == 1 => match m.get("$bytes") {
                Some(Json::Str(s)) => base64_decode(s).ok_or_else(|| EffectError::new("arg", "malformed base64")),
                _ => Err(EffectError::new("arg", "expected Bytes")),
            },
            _ => Err(EffectError::new("arg", "expected Bytes")),
        }
    }
    /// A record as the protocol writes it: escaped as `{"$record": {...}}` when a key starts with `$` (so it can't
    /// be read as a reference, bytes or a tag).
    pub fn record(fields: BTreeMap<String, Json>) -> Json {
        if fields.keys().any(|k| k.starts_with('$')) {
            Json::Obj(BTreeMap::from([("$record".to_string(), Json::Obj(fields))]))
        } else {
            Json::Obj(fields)
        }
    }
    /// A record's fields, `$record` escaping undone (an error for anything else: a reference, bytes, a tag...).
    pub fn fields(&self) -> Result<&BTreeMap<String, Json>, EffectError> {
        match self {
            Json::Obj(m) => {
                if m.len() == 1 {
                    if let Some(Json::Obj(inner)) = m.get("$record") {
                        return Ok(inner);
                    }
                }
                if m.keys().any(|k| k.starts_with('$')) {
                    Err(EffectError::new("arg", "expected a record"))
                } else {
                    Ok(m)
                }
            }
            _ => Err(EffectError::new("arg", "expected a record")),
        }
    }
    pub fn as_arr(&self) -> Result<&[Json], EffectError> {
        match self {
            Json::Arr(xs) => Ok(xs),
            _ => Err(EffectError::new("arg", "expected a list")),
        }
    }

    pub fn write(&self, out: &mut String) {
        match self {
            Json::Null => out.push_str("null"),
            Json::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
            Json::Num(n) => {
                if n.is_finite() && n.fract() == 0.0 && n.abs() < 1e15 {
                    out.push_str(&format!("{}", *n as i64))
                } else if n.is_finite() {
                    out.push_str(&format!("{}", n))
                } else {
                    out.push_str("null")
                }
            }
            Json::Str(s) => write_str(s, out),
            Json::Arr(xs) => {
                out.push('[');
                for (i, x) in xs.iter().enumerate() {
                    if i > 0 {
                        out.push(',');
                    }
                    x.write(out);
                }
                out.push(']');
            }
            Json::Obj(m) => {
                out.push('{');
                for (i, (k, v)) in m.iter().enumerate() {
                    if i > 0 {
                        out.push(',');
                    }
                    write_str(k, out);
                    out.push(':');
                    v.write(out);
                }
                out.push('}');
            }
        }
    }

    pub fn to_string(&self) -> String {
        let mut s = String::new();
        self.write(&mut s);
        s
    }

    /// Parse one JSON text (the whole input). Nesting is limited to 512 levels.
    pub fn parse(text: &str) -> Result<Json, String> {
        let mut p = Parser { b: text.as_bytes(), i: 0, depth: 0 };
        let v = p.value()?;
        p.ws();
        if p.i != p.b.len() {
            return Err(format!("trailing data at {}", p.i));
        }
        Ok(v)
    }
}

fn write_str(s: &str, out: &mut String) {
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out.push('"');
}

struct Parser<'a> {
    b: &'a [u8],
    i: usize,
    depth: usize,
}

impl<'a> Parser<'a> {
    fn ws(&mut self) {
        while self.i < self.b.len() && matches!(self.b[self.i], b' ' | b'\t' | b'\n' | b'\r') {
            self.i += 1;
        }
    }
    fn eat(&mut self, lit: &str) -> Result<(), String> {
        if self.b[self.i..].starts_with(lit.as_bytes()) {
            self.i += lit.len();
            Ok(())
        } else {
            Err(format!("expected {lit} at {}", self.i))
        }
    }
    fn value(&mut self) -> Result<Json, String> {
        self.ws();
        if self.i >= self.b.len() {
            return Err("unexpected end".into());
        }
        match self.b[self.i] {
            b'n' => self.eat("null").map(|_| Json::Null),
            b't' => self.eat("true").map(|_| Json::Bool(true)),
            b'f' => self.eat("false").map(|_| Json::Bool(false)),
            b'"' => self.string().map(Json::Str),
            b'[' => {
                self.nest()?;
                self.i += 1;
                let mut xs = Vec::new();
                self.ws();
                if self.i < self.b.len() && self.b[self.i] == b']' {
                    self.i += 1;
                } else {
                    loop {
                        xs.push(self.value()?);
                        self.ws();
                        match self.b.get(self.i) {
                            Some(b',') => self.i += 1,
                            Some(b']') => {
                                self.i += 1;
                                break;
                            }
                            _ => return Err(format!("expected , or ] at {}", self.i)),
                        }
                    }
                }
                self.depth -= 1;
                Ok(Json::Arr(xs))
            }
            b'{' => {
                self.nest()?;
                self.i += 1;
                let mut m = BTreeMap::new();
                self.ws();
                if self.i < self.b.len() && self.b[self.i] == b'}' {
                    self.i += 1;
                } else {
                    loop {
                        self.ws();
                        let k = self.string()?;
                        self.ws();
                        self.eat(":")?;
                        let v = self.value()?;
                        if m.insert(k, v).is_some() {
                            return Err("duplicate key".into());
                        }
                        self.ws();
                        match self.b.get(self.i) {
                            Some(b',') => self.i += 1,
                            Some(b'}') => {
                                self.i += 1;
                                break;
                            }
                            _ => return Err(format!("expected , or }} at {}", self.i)),
                        }
                    }
                }
                self.depth -= 1;
                Ok(Json::Obj(m))
            }
            _ => self.number(),
        }
    }
    fn nest(&mut self) -> Result<(), String> {
        self.depth += 1;
        if self.depth > 512 {
            Err("nested too deeply".into())
        } else {
            Ok(())
        }
    }
    fn number(&mut self) -> Result<Json, String> {
        let start = self.i;
        while self.i < self.b.len() && matches!(self.b[self.i], b'-' | b'+' | b'.' | b'e' | b'E' | b'0'..=b'9') {
            self.i += 1;
        }
        let s = std::str::from_utf8(&self.b[start..self.i]).map_err(|e| e.to_string())?;
        s.parse::<f64>().map(Json::Num).map_err(|_| format!("bad number at {start}"))
    }
    fn hex4(&mut self) -> Result<u32, String> {
        let s = self.b.get(self.i..self.i + 4).ok_or("short \\u escape")?;
        self.i += 4;
        u32::from_str_radix(std::str::from_utf8(s).map_err(|e| e.to_string())?, 16).map_err(|e| e.to_string())
    }
    fn string(&mut self) -> Result<String, String> {
        if self.b.get(self.i) != Some(&b'"') {
            return Err(format!("expected a string at {}", self.i));
        }
        self.i += 1;
        let mut out = String::new();
        loop {
            let start = self.i;
            while self.i < self.b.len() && self.b[self.i] != b'"' && self.b[self.i] != b'\\' {
                if self.b[self.i] < 0x20 {
                    return Err("control character in a string".into());
                }
                self.i += 1;
            }
            out.push_str(std::str::from_utf8(&self.b[start..self.i]).map_err(|e| e.to_string())?);
            match self.b.get(self.i) {
                Some(b'"') => {
                    self.i += 1;
                    return Ok(out);
                }
                Some(b'\\') => {
                    self.i += 1;
                    let c = *self.b.get(self.i).ok_or("unterminated escape")?;
                    self.i += 1;
                    match c {
                        b'"' => out.push('"'),
                        b'\\' => out.push('\\'),
                        b'/' => out.push('/'),
                        b'b' => out.push('\u{8}'),
                        b'f' => out.push('\u{c}'),
                        b'n' => out.push('\n'),
                        b'r' => out.push('\r'),
                        b't' => out.push('\t'),
                        b'u' => {
                            let mut u = self.hex4()?;
                            if (0xd800..0xdc00).contains(&u) && self.b[self.i..].starts_with(b"\\u") {
                                self.i += 2;
                                let lo = self.hex4()?;
                                if (0xdc00..0xe000).contains(&lo) {
                                    u = 0x10000 + ((u - 0xd800) << 10) + (lo - 0xdc00);
                                } else {
                                    out.push('\u{fffd}');
                                    u = lo;
                                }
                            }
                            out.push(char::from_u32(u).unwrap_or('\u{fffd}'));
                        }
                        _ => return Err("bad escape".into()),
                    }
                }
                _ => return Err("unterminated string".into()),
            }
        }
    }
}

// ------------------------------------------------------------------------------------- references and bytes

/// A resource reference: a type and an id. The id is any wire value (docs/PROTOCOL.md, version 1): a string (the
/// common case), a number, a boolean, null, a list, a record, bytes (`{"$bytes": b64}`, `Json::bytes`) or another
/// reference (`Ref::to_json`), nested as deeply as needed.
///
/// A reference crosses in two forms: inside values (arguments, results, stream items, ids) it is
/// `{"$ref": {"type": T, "ref": W}}` (`to_json`), and so it is in a call's fields (`via`, `resolve`'s and `convert`'s
/// `ref`, a restriction's `resources` and `under`) but one: `allows`' `ref` is the bare `{"type": T, "ref": W}`
/// (`wire`), as version 0 wrote it. `from_json` reads both.
#[derive(Clone, Debug, PartialEq)]
pub struct Ref {
    pub rtype: String,
    pub id: Json,
}

impl Ref {
    pub fn new(rtype: &str, id: Json) -> Ref {
        Ref { rtype: rtype.into(), id }
    }
    /// A reference with a string id.
    pub fn str(rtype: &str, id: &str) -> Ref {
        Ref::new(rtype, Json::str(id))
    }
    /// The reference as a value: `{"$ref": {"type": T, "ref": W}}`.
    pub fn to_json(&self) -> Json {
        Json::obj(&[("$ref", self.wire())])
    }
    /// The bare form a call's fields use: `{"type": T, "ref": W}`.
    pub fn wire(&self) -> Json {
        Json::obj(&[("type", Json::str(&self.rtype)), ("ref", self.id.clone())])
    }
    /// Read a reference: `{"$ref": {...}}`, or the bare `{"type", "ref"}`.
    pub fn from_json(v: &Json) -> Result<Ref, EffectError> {
        let bad = || EffectError::new("arg", "expected a reference");
        let inner = match v {
            Json::Obj(m) if m.len() == 1 && m.contains_key("$ref") => &m["$ref"],
            Json::Obj(m) if m.len() == 2 && m.contains_key("type") && m.contains_key("ref") => v,
            _ => return Err(bad()),
        };
        match (inner.get("type"), inner.get("ref")) {
            (Ok(Json::Str(t)), Ok(id)) => Ok(Ref::new(t, id.clone())),
            _ => Err(bad()),
        }
    }
    /// The id, when it is a string.
    pub fn id_str(&self) -> Result<&str, EffectError> {
        self.id.as_str()
    }
}

/// What a resource type's id promises (spec/composition.md §1.2).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Identity {
    /// The id names a place: what is there may change (the default).
    Location,
    /// The id names one object for its lifetime.
    Object,
    /// The id determines the content.
    Content,
}

impl Identity {
    pub fn as_str(&self) -> &'static str {
        match self {
            Identity::Location => "location",
            Identity::Object => "object",
            Identity::Content => "content",
        }
    }
}

/// Standard base64 with padding.
pub fn base64_encode(b: &[u8]) -> String {
    const A: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(b.len().div_ceil(3) * 4);
    for c in b.chunks(3) {
        let n = (c[0] as u32) << 16 | (*c.get(1).unwrap_or(&0) as u32) << 8 | *c.get(2).unwrap_or(&0) as u32;
        out.push(A[(n >> 18) as usize & 63] as char);
        out.push(A[(n >> 12) as usize & 63] as char);
        out.push(if c.len() > 1 { A[(n >> 6) as usize & 63] as char } else { '=' });
        out.push(if c.len() > 2 { A[n as usize & 63] as char } else { '=' });
    }
    out
}

// ------------------------------------------------------------------------------------------------ providers

/// A failure an operation reports: a fault code (a Lisse fault the computation may catch with attempt) and a
/// message.
#[derive(Debug, Clone, PartialEq)]
pub struct EffectError {
    pub code: String,
    pub message: String,
}

impl EffectError {
    pub fn new(code: &str, message: &str) -> EffectError {
        EffectError { code: code.to_string(), message: message.to_string() }
    }
    /// An error as the host writes it (`{"code", "message"}`); no usable code is `failed`.
    pub fn from_wire(e: &Json) -> EffectError {
        let code = match e.opt("code") {
            Some(Json::Str(c)) if !c.is_empty() => c.as_str(),
            _ => "failed",
        };
        let message = match e.opt("message") {
            Some(Json::Str(m)) => m.as_str(),
            _ => "",
        };
        EffectError::new(code, message)
    }
}

impl std::fmt::Display for EffectError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}: {}", self.code, self.message)
    }
}

/// A stream source that is given the context of the request reading it (`Out::Source`).
pub type Source = Box<dyn FnMut(&Ctx) -> Result<Option<Item>, EffectError>>;

/// What an operation gives back.
pub enum Out {
    /// A JSON result, read by the host against the operation's output contract. A host stream the provider was
    /// given may be returned as is (`Out::Value(h.to_json())`, `{"$stream": h}`): the caller gets that stream.
    Value(Json),
    /// Binary data, sent as one byte frame.
    Bytes(Vec<u8>),
    /// A readable stream: each item produced only when the host reads it (demand-driven). Its reads can't fail:
    /// for a source that can (a file), use `Reader`.
    Stream(Box<dyn Iterator<Item = Item>>),
    /// A readable stream whose reads can fail: an `Err` is that read's fault for the program (never an early end,
    /// which would read as a complete stream), and the stream is gone afterwards.
    Reader(Box<dyn Iterator<Item = Result<Item, EffectError>>>),
    /// A readable stream whose every read is given the context of the `read` request being served: it may call
    /// the host back for that request (read a host stream it captured, `allows`, `invoke`...). `Ok(None)` is the
    /// end, an `Err` that read's fault (the stream is gone afterwards).
    Source(Source),
    /// A writable stream: the host writes items into it and closes it (`Sink::finish`, whose failure the program
    /// sees as the close's fault), or abandons it (`Sink::abort`).
    Writer(Box<dyn Sink>),
    /// A live value (the program gets a Watch): `Ctx::cell` made the cell, this is its first value; the cell
    /// publishes later ones (`Cell::publish`) until the host unwatches it.
    Cell(Cell, Json),
}

/// One stream item.
#[derive(Clone, Debug, PartialEq)]
pub enum Item {
    Value(Json),
    Bytes(Vec<u8>),
}

/// The receiving end of a writable stream (`Out::Writer`).
///
/// * `write` gets each item the program writes, in order (binary data as `Item::Bytes`). A failed write is that
///   write's fault for the program, and the SDK then **aborts** the sink: a later close reports the failure again
///   and never finishes it (so a half-written result is never committed).
/// * `finish` runs when the program closes the stream: commit (rename a temporary file in place, flush, ...). Its
///   error is the close's fault.
/// * `abort` runs when the stream is abandoned instead: the host aborted it, a write failed, or the connection
///   ended (stdin closed) with the stream still open. Undo whatever `write` did. It can't fail.
/// * `write_in` / `finish_in` are what the SDK calls: they get the context of the `write` / `close` request being
///   served (to call the host back: write into a host stream, say), and default to `write` / `finish`.
pub trait Sink {
    fn write(&mut self, item: Item) -> Result<(), EffectError>;
    fn finish(self: Box<Self>) -> Result<(), EffectError>;
    fn abort(self: Box<Self>) {}
    fn write_in(&mut self, _ctx: &Ctx, item: Item) -> Result<(), EffectError> {
        self.write(item)
    }
    fn finish_in(self: Box<Self>, _ctx: &Ctx) -> Result<(), EffectError> {
        self.finish()
    }
}

/// An operation's declaration: Lisse contracts (source text: the host parses and checks them), authorization
/// (the action, and which arguments name the resources it targets) and documentation.
pub struct Effect {
    name: String,
    input: String,
    output: String,
    action: Option<String>,
    targets: Vec<String>,
    domain: bool,
    readonly: bool,
    doc: String,
}

impl Effect {
    pub fn new(name: &str, input: &str, output: &str) -> Effect {
        Effect { name: name.into(), input: input.into(), output: output.into(), action: None, targets: vec![],
                 domain: false, readonly: false, doc: String::new() }
    }
    pub fn action(mut self, a: &str) -> Effect {
        self.action = Some(a.into());
        self
    }
    /// An argument naming a resource this operation acts on (a Ref: validated by the host before any policy).
    pub fn target(mut self, arg: &str) -> Effect {
        self.targets.push(arg.into());
        self
    }
    /// A domain operation: it processes what is available, and must restrict itself with `ctx.allows`.
    pub fn domain(mut self) -> Effect {
        self.domain = true;
        self
    }
    /// A read-only operation: it changes nothing (policies see `readonly: true`; experiences read only these).
    pub fn readonly(mut self) -> Effect {
        self.readonly = true;
        self
    }
    pub fn doc(mut self, d: &str) -> Effect {
        self.doc = d.into();
        self
    }
}

/// A composite operation (spec/extension.md §4.2, docs/PROTOCOL.md "Composites"): Lisse source the host runs
/// itself, in its own environment, as an operation of this provider (a function of one record; implementing an
/// interface method, it receives `{of, ...args}` as a native operation would). The provider never sees its calls.
pub struct Composite {
    name: String,
    source: String,
    input: Option<String>,
    output: Option<String>,
    readonly: bool,
    action: Option<String>,
    doc: String,
}

impl Composite {
    pub fn new(name: &str, source: &str) -> Composite {
        Composite { name: name.into(), source: source.into(), input: None, output: None, readonly: false,
                    action: None, doc: String::new() }
    }
    /// Its input, a Lisse record type checked against the record it is given.
    pub fn input(mut self, t: &str) -> Composite {
        self.input = Some(t.into());
        self
    }
    /// The type of the result of the Extension it returns.
    pub fn output(mut self, t: &str) -> Composite {
        self.output = Some(t.into());
        self
    }
    /// It changes nothing (a promise, as for an effect: a restriction sees it when the composite has a grant).
    pub fn readonly(mut self) -> Composite {
        self.readonly = true;
        self
    }
    pub fn action(mut self, a: &str) -> Composite {
        self.action = Some(a.into());
        self
    }
    pub fn doc(mut self, d: &str) -> Composite {
        self.doc = d.into();
        self
    }
}

type LocalHandler = Box<dyn FnMut(&mut Ctx, &Json) -> Result<Out, EffectError>>;
pub(crate) type SharedHandler = Arc<dyn Fn(&mut Ctx, &Json) -> Result<Out, EffectError> + Send + Sync>;
pub(crate) enum Handler {
    /// `Provider::effect`: run on the serving thread only (non-concurrent providers)
    Local(LocalHandler),
    /// `Provider::effect_concurrent`: may run on any thread, several at once
    Shared(SharedHandler),
}

type LocalCanon = Box<dyn FnMut(&str) -> Option<String> + Send>;
pub(crate) type SharedCanon = Arc<dyn Fn(&Json) -> Option<Json> + Send + Sync>;
pub(crate) type ParentFn = Arc<dyn Fn(&Json) -> Option<Ref> + Send + Sync>;
pub(crate) type ReleaseFn = Arc<dyn Fn(&Json) + Send + Sync>;
pub(crate) enum Canon {
    /// a version-0 canonicalizer (string ids), behind a lock of its own
    Local(std::sync::Mutex<LocalCanon>),
    Shared(SharedCanon),
}

/// A resource type, with the version-1 metadata (`Provider::resource`):
///
/// ```ignore
/// p.resource(ResourceType::new("Member")
///     .canonicalize(|id: &Json| member_canonical(id))              // structured id -> canonical id (None refuses)
///     .parent(|id: &Json| Some(member_parent(id)))                 // pure: a function of the id, no I/O
///     .identity(Identity::Location));
/// p.resource(ResourceType::new("Job").canonicalize(job_id).runtime(|id: &Json| free_job(id)));
/// ```
///
/// Its functions are `Fn + Send + Sync`: `canonicalize` and `parent` are answered at any time (the input's thread
/// runs them as soon as the host asks, even while a request is being served or waits for a reply), and a concurrent
/// provider runs `release` on any thread. Like every provider callback, a panic in one fails that request, never the
/// provider.
pub struct ResourceType {
    name: String,
    canon: Option<Canon>,
    parent: Option<ParentFn>,
    release: Option<ReleaseFn>,
    identity: Identity,
}

impl ResourceType {
    pub fn new(name: &str) -> ResourceType {
        ResourceType { name: name.into(), canon: None, parent: None, release: None, identity: Identity::Location }
    }
    /// The canonical form of an id (any wire value; its nested references are already canonical); `None` refuses
    /// it. Pure and cheap: it runs before any policy decides.
    pub fn canonicalize<F>(mut self, f: F) -> ResourceType
    where
        F: Fn(&Json) -> Option<Json> + Send + Sync + 'static,
    {
        self.canon = Some(Canon::Shared(Arc::new(f)));
        self
    }
    /// The parent of a canonical id (`None`: a root). Pure: a function of the id, never I/O.
    pub fn parent<F>(mut self, f: F) -> ResourceType
    where
        F: Fn(&Json) -> Option<Ref> + Send + Sync + 'static,
    {
        self.parent = Some(Arc::new(f));
        self
    }
    /// A runtime resource type: its references are valid only while the host's handle table has them; `release`
    /// runs when one's lifetime ends (free what the id names). It can't fail.
    pub fn runtime<F>(mut self, release: F) -> ResourceType
    where
        F: Fn(&Json) + Send + Sync + 'static,
    {
        self.release = Some(Arc::new(release));
        self
    }
    pub fn identity(mut self, identity: Identity) -> ResourceType {
        self.identity = identity;
        self
    }
}

pub struct Provider {
    id: String,
    namespace: String,
    version: String,
    pub(crate) effects: Vec<(Effect, Handler)>,
    pub(crate) rtypes: Vec<ResourceType>,
    implements: Vec<(String, String, Vec<(String, String)>)>,
    conversions: Vec<(String, String)>,
    composites: Vec<Composite>,
    implements_any: Vec<(String, String, Vec<(String, String)>)>,
    pub(crate) concurrent: bool,
}

impl Provider {
    pub fn new(id: &str, namespace: &str, version: &str) -> Provider {
        Provider { id: id.into(), namespace: namespace.into(), version: version.into(), effects: vec![],
                   rtypes: vec![], implements: vec![], conversions: vec![], composites: vec![],
                   implements_any: vec![], concurrent: false }
    }

    /// An operation, served on the serving thread (one request at a time). Not allowed in a concurrent provider.
    pub fn effect<F>(&mut self, e: Effect, f: F)
    where
        F: FnMut(&mut Ctx, &Json) -> Result<Out, EffectError> + 'static,
    {
        self.effects.push((e, Handler::Local(Box::new(f))));
    }

    /// An operation whose handler may run on any thread, several at once (`Send + Sync`): what a concurrent
    /// provider (`Provider::concurrent`) registers. A non-concurrent provider may use it too.
    pub fn effect_concurrent<F>(&mut self, e: Effect, f: F)
    where
        F: Fn(&mut Ctx, &Json) -> Result<Out, EffectError> + Send + Sync + 'static,
    {
        self.effects.push((e, Handler::Shared(Arc::new(f))));
    }

    /// Serve requests concurrently (`"concurrent": true`): a thread per request, so the host may send several at
    /// once, and a nested call back into this provider (reentrancy) is served while its caller waits. Every
    /// operation must then be registered with `effect_concurrent` (`serve` panics otherwise). The streams a handler returns need not be `Send`: each lives on the thread
    /// that made it, which serves its reads and writes (one at a time).
    pub fn concurrent(&mut self) {
        self.concurrent = true;
    }

    /// A resource type this provider defines, with string ids; canonicalize(id) gives its canonical identity (None
    /// refuses it). A structured id (not a string) is refused. `Send`: it runs on the input's thread, answered at
    /// any time (version 1), one call at a time.
    pub fn resource_type<F>(&mut self, name: &str, canonicalize: Option<F>)
    where
        F: FnMut(&str) -> Option<String> + Send + 'static,
    {
        let mut t = ResourceType::new(name);
        t.canon = canonicalize.map(|f| Canon::Local(std::sync::Mutex::new(Box::new(f) as LocalCanon)));
        self.rtypes.push(t);
    }

    /// A resource type with structured ids, a parent function, a runtime lifetime or an identity (`ResourceType`).
    pub fn resource(&mut self, t: ResourceType) {
        self.rtypes.push(t);
    }

    /// Implement an interface (by its stable id) for a resource type, possibly another provider's.
    pub fn implements(&mut self, rtype: &str, interface: &str, ops: &[(&str, &str)]) {
        self.implements.push((rtype.into(), interface.into(),
                              ops.iter().map(|(a, b)| (a.to_string(), b.to_string())).collect()));
    }

    /// A conversion (spec/composition.md §1.5): any reference whose type is or implements `source` (an interface
    /// id or a resource type) converts to `ref(to, {of: r})`, `to` one of this provider's types.
    pub fn conversion(&mut self, to: &str, source: &str) {
        self.conversions.push((to.into(), source.into()));
    }

    /// A composite operation, written in Lisse, run by the host (`Composite`).
    pub fn composite(&mut self, c: Composite) {
        self.composites.push(c);
    }

    /// Implement an interface for every resource type whose domain includes the interface `source` (whoever
    /// provides it); an explicit implementation for a type takes precedence (spec/extension.md §4.1).
    pub fn implements_any(&mut self, source: &str, interface: &str, ops: &[(&str, &str)]) {
        self.implements_any.push((source.into(), interface.into(),
                                  ops.iter().map(|(a, b)| (a.to_string(), b.to_string())).collect()));
    }

    pub fn manifest(&self) -> Json {
        let ops = self.effects.iter().map(|(e, _)| {
            Json::obj(&[
                ("name", Json::str(&e.name)),
                ("kind", Json::str("effect")),
                ("input", Json::str(&e.input)),
                ("output", Json::str(&e.output)),
                ("action", Json::str(e.action.as_deref().unwrap_or(&format!("{}/{}", self.id, e.name)))),
                ("targets", Json::Arr(e.targets.iter().map(|t| Json::str(t)).collect())),
                ("domain", Json::Bool(e.domain)),
                ("readonly", Json::Bool(e.readonly)),
                ("doc", Json::str(&e.doc)),
            ])
        });
        let rts = self.rtypes.iter().map(|t| {
            Json::obj(&[("name", Json::str(&t.name)), ("canonicalize", Json::Bool(t.canon.is_some())),
                        ("interfaces", Json::Arr(vec![])), ("parent", Json::Bool(t.parent.is_some())),
                        ("runtime", Json::Bool(t.release.is_some())),
                        ("identity", Json::str(t.identity.as_str()))])
        });
        let ims = self.implements.iter().map(|(r, i, ops)| {
            Json::obj(&[
                ("resource_type", Json::str(r)),
                ("interface", Json::str(i)),
                ("operations", Json::Obj(ops.iter().map(|(a, b)| (a.clone(), Json::str(b))).collect())),
            ])
        });
        let convs = self.conversions.iter().map(|(to, source)| {
            Json::obj(&[("to", Json::str(to)), ("source", Json::str(source))])
        });
        let opt = |o: &Option<String>| o.as_deref().map(Json::str).unwrap_or(Json::Null);
        let comps = self.composites.iter().map(|c| {
            Json::obj(&[
                ("name", Json::str(&c.name)),
                ("source", Json::str(&c.source)),
                ("input", opt(&c.input)),
                ("output", opt(&c.output)),
                ("readonly", Json::Bool(c.readonly)),
                ("action", Json::str(c.action.as_deref().unwrap_or(&format!("{}/{}", self.id, c.name)))),
                ("doc", Json::str(&c.doc)),
            ])
        });
        let anys = self.implements_any.iter().map(|(s, i, ops)| {
            Json::obj(&[
                ("source", Json::str(s)),
                ("interface", Json::str(i)),
                ("operations", Json::Obj(ops.iter().map(|(a, b)| (a.clone(), Json::str(b))).collect())),
            ])
        });
        let mut man = Json::obj(&[
            ("id", Json::str(&self.id)),
            ("namespace", Json::str(&self.namespace)),
            ("version", Json::str(&self.version)),
            ("protocol", Json::Num(1.0)),
            ("concurrent", Json::Bool(self.concurrent)),
            ("operations", Json::Arr(ops.collect())),
            ("resource_types", Json::Arr(rts.collect())),
            ("implements", Json::Arr(ims.collect())),
            ("conversions", Json::Arr(convs.collect())),
            ("write_frames", Json::Bool(true)),
            ("cancel", Json::Bool(true)),
        ]);
        if let Json::Obj(m) = &mut man {
            // only when declared, as the Python SDK does (a version-0 host ignores fields it doesn't know)
            if !self.composites.is_empty() {
                m.insert("composites".into(), Json::Arr(comps.collect()));
            }
            if !self.implements_any.is_empty() {
                m.insert("implements_any".into(), Json::Arr(anys.collect()));
            }
        }
        man
    }

    /// Serve the protocol on stdin/stdout until stdin closes. Writers still open then are aborted.
    pub fn serve(self) {
        self.serve_io(Box::new(io::BufReader::new(io::stdin())), Box::new(io::stdout()));
    }

    /// Serve the protocol on any input and output (tests, other transports). The input is read on a thread of its
    /// own (so a cancel, or the reply to a call, is seen while a handler runs); the output is shared by the threads
    /// that answer (a cell publishes from any thread), one whole message (line and frame) at a time.
    pub fn serve_io(self, input: Box<dyn BufRead + Send>, output: Box<dyn Write + Send>) {
        serve::serve(self, input, output);
    }
}

impl Item {
    /// An item as the host wrote it in JSON: `{"$bytes": base64}` is binary data, anything else a value.
    pub fn from_wire(v: Json) -> Result<Item, EffectError> {
        if let Json::Obj(m) = &v {
            if m.len() == 1 {
                if let Some(Json::Str(b)) = m.get("$bytes") {
                    return base64_decode(b).map(Item::Bytes)
                        .ok_or_else(|| EffectError::new("contract", "the host sent malformed base64"));
                }
            }
        }
        Ok(Item::Value(v))
    }
}

/// Standard base64 (with padding), strict: None for anything else.
pub fn base64_decode(s: &str) -> Option<Vec<u8>> {
    let b = s.as_bytes();
    if b.len() % 4 != 0 {
        return None;
    }
    let val = |c: u8| -> Option<u32> {
        Some(match c {
            b'A'..=b'Z' => c - b'A',
            b'a'..=b'z' => c - b'a' + 26,
            b'0'..=b'9' => c - b'0' + 52,
            b'+' => 62,
            b'/' => 63,
            _ => return None,
        } as u32)
    };
    let mut out = Vec::with_capacity(b.len() / 4 * 3);
    for (i, q) in b.chunks(4).enumerate() {
        let last = i == b.len() / 4 - 1;
        let pad = q.iter().rev().take_while(|&&c| c == b'=').count();
        if pad > 2 || (pad > 0 && !last) {
            return None;
        }
        let mut n = 0u32;
        for &c in &q[..4 - pad] {
            n = (n << 6) | val(c)?;
        }
        n <<= 6 * pad as u32;
        let bytes = [(n >> 16) as u8, (n >> 8) as u8, n as u8];
        out.extend_from_slice(&bytes[..3 - pad]);
    }
    Some(out)
}

#[cfg(test)]
mod tests;
