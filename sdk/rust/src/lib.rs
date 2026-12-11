//! Expose a Rust library's operations to a Lisse host over the provider protocol (docs/PROTOCOL.md): JSON lines on
//! stdin/stdout, raw byte frames for bulk data. No Lisse interpreter is needed: the host checks the Lisse contracts
//! declared here, decides authorization, and only then asks this process to run an operation.
//!
//! ```ignore
//! let mut p = Provider::new("org.example.notes", "notes", "1.0");
//! p.resource_type("Note", true);
//! p.effect(Effect::new("read", "{of: Ref<Note>}", "Str").action("content.read").target("of"),
//!          |ctx, args| Ok(Out::Value(Json::Str(load(args.get("of")?.ref_id()?)?))));
//! p.implements("Note", "std.content:Readable", &[("get", "read")]);
//! p.serve();
//! ```

use std::collections::BTreeMap;
use std::io::{self, BufRead, Read, Write};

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

// ------------------------------------------------------------------------------------------------ providers

/// A failure an operation reports: a fault code (a Lisse fault the computation may catch with attempt) and a
/// message.
#[derive(Debug, Clone)]
pub struct EffectError {
    pub code: String,
    pub message: String,
}

impl EffectError {
    pub fn new(code: &str, message: &str) -> EffectError {
        EffectError { code: code.to_string(), message: message.to_string() }
    }
}

/// What an operation gives back.
pub enum Out {
    /// A JSON result, read by the host against the operation's output contract.
    Value(Json),
    /// Binary data, sent as one byte frame.
    Bytes(Vec<u8>),
    /// A readable stream: each item produced only when the host reads it (demand-driven). Its reads can't fail:
    /// for a source that can (a file), use `Reader`.
    Stream(Box<dyn Iterator<Item = Item>>),
    /// A readable stream whose reads can fail: an `Err` is that read's fault for the program (never an early end,
    /// which would read as a complete stream), and the stream is gone afterwards.
    Reader(Box<dyn Iterator<Item = Result<Item, EffectError>>>),
    /// A writable stream: the host writes items into it and closes it (`Sink::finish`, whose failure the program
    /// sees as the close's fault), or abandons it (`Sink::abort`).
    Writer(Box<dyn Sink>),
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
pub trait Sink {
    fn write(&mut self, item: Item) -> Result<(), EffectError>;
    fn finish(self: Box<Self>) -> Result<(), EffectError>;
    fn abort(self: Box<Self>) {}
}

enum Live {
    Reader(Box<dyn Iterator<Item = Result<Item, EffectError>>>),
    Writer(Box<dyn Sink>),
    /// a writer whose write failed: aborted, its failure kept for the close
    Failed(EffectError),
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
    doc: String,
}

impl Effect {
    pub fn new(name: &str, input: &str, output: &str) -> Effect {
        Effect { name: name.into(), input: input.into(), output: output.into(), action: None, targets: vec![],
                 domain: false, doc: String::new() }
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
    pub fn doc(mut self, d: &str) -> Effect {
        self.doc = d.into();
        self
    }
}

type Handler = Box<dyn FnMut(&mut Ctx, &Json) -> Result<Out, EffectError>>;
type Canon = Box<dyn FnMut(&str) -> Option<String>>;

/// What a handler receives from the host: the principal, and `allows` (asked of the host, which decides).
pub struct Ctx<'a> {
    pub principal: Option<String>,
    conn: std::cell::RefCell<&'a mut Conn>,
}

impl<'a> Ctx<'a> {
    /// Would the current execution context allow `action` on this resource? (The host decides, with its policies;
    /// a domain operation uses this to touch only authorized resources.) Takes `&self`, so several closures of one
    /// handler (a walk's "may I list" and "may I open") can all ask.
    pub fn allows(&self, action: &str, rtype: &str, id: &str) -> bool {
        let r = self.conn.borrow_mut().ask(Json::obj(&[
            ("method", Json::str("allows")),
            ("action", Json::str(action)),
            ("ref", Json::obj(&[("type", Json::str(rtype)), ("ref", Json::str(id))])),
        ]));
        r == Json::Bool(true)
    }

    /// `allows` for many resources of one type at once, in one exchange with the host (a walk asks for a whole
    /// folder's entries): one answer per id, in order. Anything but a well-formed answer is all false.
    pub fn allows_each(&self, action: &str, rtype: &str, ids: &[String]) -> Vec<bool> {
        if ids.is_empty() {
            return vec![];
        }
        let r = self.conn.borrow_mut().ask(Json::obj(&[
            ("method", Json::str("allows_each")),
            ("action", Json::str(action)),
            ("type", Json::str(rtype)),
            ("refs", Json::Arr(ids.iter().map(|i| Json::str(i)).collect())),
        ]));
        match r {
            Json::Arr(xs) if xs.len() == ids.len() => xs.iter().map(|x| *x == Json::Bool(true)).collect(),
            _ => vec![false; ids.len()],
        }
    }
}

pub struct Provider {
    id: String,
    namespace: String,
    version: String,
    effects: Vec<(Effect, Handler)>,
    rtypes: Vec<(String, Option<Canon>)>,
    implements: Vec<(String, String, Vec<(String, String)>)>,
}

impl Provider {
    pub fn new(id: &str, namespace: &str, version: &str) -> Provider {
        Provider { id: id.into(), namespace: namespace.into(), version: version.into(), effects: vec![],
                   rtypes: vec![], implements: vec![] }
    }

    pub fn effect<F>(&mut self, e: Effect, f: F)
    where
        F: FnMut(&mut Ctx, &Json) -> Result<Out, EffectError> + 'static,
    {
        self.effects.push((e, Box::new(f)));
    }

    /// A resource type this provider defines; canonicalize(id) gives its canonical identity (None refuses it).
    pub fn resource_type<F>(&mut self, name: &str, canonicalize: Option<F>)
    where
        F: FnMut(&str) -> Option<String> + 'static,
    {
        self.rtypes.push((name.into(), canonicalize.map(|f| Box::new(f) as Canon)));
    }

    /// Implement an interface (by its stable id) for a resource type, possibly another provider's.
    pub fn implements(&mut self, rtype: &str, interface: &str, ops: &[(&str, &str)]) {
        self.implements.push((rtype.into(), interface.into(),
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
                ("doc", Json::str(&e.doc)),
            ])
        });
        let rts = self.rtypes.iter().map(|(n, c)| {
            Json::obj(&[("name", Json::str(n)), ("canonicalize", Json::Bool(c.is_some())),
                        ("interfaces", Json::Arr(vec![]))])
        });
        let ims = self.implements.iter().map(|(r, i, ops)| {
            Json::obj(&[
                ("resource_type", Json::str(r)),
                ("interface", Json::str(i)),
                ("operations", Json::Obj(ops.iter().map(|(a, b)| (a.clone(), Json::str(b))).collect())),
            ])
        });
        Json::obj(&[
            ("id", Json::str(&self.id)),
            ("namespace", Json::str(&self.namespace)),
            ("version", Json::str(&self.version)),
            ("operations", Json::Arr(ops.collect())),
            ("resource_types", Json::Arr(rts.collect())),
            ("implements", Json::Arr(ims.collect())),
            ("write_frames", Json::Bool(true)),
        ])
    }

    /// Serve the protocol on stdin/stdout until stdin closes. Writers still open then are aborted.
    pub fn serve(self) {
        let stdin = io::stdin();
        let conn = Conn { input: Box::new(stdin.lock()), output: Box::new(io::stdout()), calls: 0 };
        self.serve_on(conn);
    }

    /// Serve the protocol on any input and output (tests, other transports).
    pub fn serve_io(self, input: Box<dyn BufRead>, output: Box<dyn Write>) {
        self.serve_on(Conn { input, output, calls: 0 });
    }

    fn serve_on(mut self, mut conn: Conn) {
        let mut streams: BTreeMap<u64, Live> = BTreeMap::new();
        let mut next_stream = 0u64;
        loop {
            let line = match conn.read_line() {
                Some(l) => l,
                None => break,
            };
            let msg = match Json::parse(&line) {
                Ok(m) => m,
                Err(_) => continue,
            };
            let id = msg.get("id").cloned().unwrap_or(Json::Null);
            let method = msg.get("method").ok().and_then(|m| m.as_str().ok()).unwrap_or("").to_string();
            let reply = |extra: &[(&str, Json)]| {
                let mut pairs = vec![("id", id.clone())];
                pairs.extend(extra.iter().cloned());
                Json::obj(&pairs)
            };
            let fail = |e: &EffectError| {
                reply(&[("error", Json::obj(&[("code", Json::str(&e.code)), ("message", Json::str(&e.message))]))])
            };
            match method.as_str() {
                "describe" => conn.send(&reply(&[("result", self.manifest())]), None),
                "invoke" => {
                    let op = msg.get("operation").ok().and_then(|o| o.as_str().ok()).unwrap_or("").to_string();
                    let args = msg.get("args").cloned().unwrap_or(Json::Obj(BTreeMap::new()));
                    let principal = msg.get("principal").ok().and_then(|p| p.as_str().ok()).map(String::from);
                    let out = match self.effects.iter_mut().find(|(e, _)| e.name == op) {
                        None => Err(EffectError::new("no_command", &format!("no operation {op}"))),
                        Some((_, h)) => {
                            let mut ctx = Ctx { principal, conn: std::cell::RefCell::new(&mut conn) };
                            h(&mut ctx, &args)
                        }
                    };
                    let (live, direction) = match out {
                        Ok(Out::Value(v)) => {
                            conn.send(&reply(&[("result", v)]), None);
                            continue;
                        }
                        Ok(Out::Bytes(b)) => {
                            conn.send(&reply(&[("bytes", Json::Num(b.len() as f64))]), Some(&b));
                            continue;
                        }
                        Err(e) => {
                            conn.send(&fail(&e), None);
                            continue;
                        }
                        Ok(Out::Stream(s)) => (Live::Reader(Box::new(s.map(Ok))), "reader"),
                        Ok(Out::Reader(s)) => (Live::Reader(s), "reader"),
                        Ok(Out::Writer(w)) => (Live::Writer(w), "writer"),
                    };
                    next_stream += 1;
                    streams.insert(next_stream, live);
                    conn.send(&reply(&[("stream", Json::Num(next_stream as f64)), ("direction", Json::str(direction))]),
                              None)
                }
                "canonicalize" => {
                    let t = msg.get("type").ok().and_then(|t| t.as_str().ok()).unwrap_or("").to_string();
                    let r = msg.get("ref").ok().and_then(|t| t.as_str().ok()).unwrap_or("").to_string();
                    let out = self.rtypes.iter_mut().find(|(n, _)| *n == t).and_then(|(_, c)| c.as_mut())
                        .and_then(|c| c(&r));
                    match out {
                        Some(c) => conn.send(&reply(&[("result", Json::Str(c))]), None),
                        None => conn.send(&fail(&EffectError::new("arg", "not a valid id")), None),
                    }
                }
                "read" | "write" | "close" | "abort" => {
                    let sid = match msg.get("stream") {
                        Ok(Json::Num(n)) => *n as u64,
                        _ => 0,
                    };
                    // a write's item: a byte frame (raw bytes after the line), else JSON ({"$bytes"} is binary)
                    let item = if method != "write" {
                        None
                    } else if let Ok(Json::Num(k)) = msg.get("bytes") {
                        if *k < 0.0 || k.fract() != 0.0 {
                            break; // a frame of no length: out of step, nothing after it can be trusted
                        }
                        match read_exact(&mut conn.input, *k as usize) {
                            Ok(b) => Some(Ok(Item::Bytes(b))),
                            Err(_) => break,
                        }
                    } else {
                        Some(Item::from_wire(msg.get("item").cloned().unwrap_or(Json::Null)))
                    };
                    let answer = stream_step(&mut streams, sid, &method, item);
                    match answer {
                        Ok(None) => conn.send(&reply(&[("result", Json::Null)]), None),
                        Ok(Some(None)) => conn.send(&reply(&[("end", Json::Bool(true))]), None),
                        Ok(Some(Some(Item::Value(v)))) => conn.send(&reply(&[("item", v)]), None),
                        Ok(Some(Some(Item::Bytes(b)))) => {
                            conn.send(&reply(&[("bytes", Json::Num(b.len() as f64))]), Some(&b))
                        }
                        Err(e) => conn.send(&fail(&e), None),
                    }
                }
                _ => conn.send(&fail(&EffectError::new("no_command", "unknown method")), None),
            }
        }
        for (_, s) in streams {
            if let Live::Writer(w) = s {
                w.abort();
            }
        }
    }
}

/// One stream request: Ok(None) for a write/close/abort done, Ok(Some(item or end)) for a read.
#[allow(clippy::type_complexity)]
fn stream_step(streams: &mut BTreeMap<u64, Live>, sid: u64, method: &str, item: Option<Result<Item, EffectError>>)
    -> Result<Option<Option<Item>>, EffectError> {
    let closed = || EffectError::new("closed", "no such stream");
    match method {
        "read" => match streams.get_mut(&sid) {
            Some(Live::Reader(r)) => match r.next() {
                None => {
                    streams.remove(&sid);
                    Ok(Some(None))
                }
                Some(Ok(x)) => Ok(Some(Some(x))),
                Some(Err(e)) => {
                    streams.remove(&sid);
                    Err(e)
                }
            },
            Some(_) => Err(EffectError::new("failed", "this stream is a writer: it can't be read")),
            None => Err(closed()),
        },
        "write" => {
            let item = item.unwrap_or_else(|| Err(EffectError::new("arg", "no item")));
            match streams.remove(&sid) {
                Some(Live::Writer(mut w)) => {
                    let r = item.and_then(|x| w.write(x));
                    match r {
                        Ok(()) => {
                            streams.insert(sid, Live::Writer(w));
                            Ok(None)
                        }
                        Err(e) => {
                            w.abort();
                            streams.insert(sid, Live::Failed(e.clone()));
                            Err(e)
                        }
                    }
                }
                Some(Live::Failed(e)) => {
                    let err = EffectError::new(&e.code, &format!("an earlier write failed: {}", e.message));
                    streams.insert(sid, Live::Failed(e));
                    Err(err)
                }
                Some(r) => {
                    streams.insert(sid, r);
                    Err(EffectError::new("failed", "this stream is a reader: it can't be written"))
                }
                None => Err(closed()),
            }
        }
        "close" => match streams.remove(&sid) {
            Some(Live::Writer(w)) => w.finish().map(|_| None),
            Some(Live::Failed(e)) => {
                Err(EffectError::new(&e.code, &format!("not written: an earlier write failed: {}", e.message)))
            }
            Some(Live::Reader(_)) | None => Ok(None),
        },
        _ => {
            // abort: abandon without finishing (a reader is just dropped)
            if let Some(Live::Writer(w)) = streams.remove(&sid) {
                w.abort();
            }
            Ok(None)
        }
    }
}

struct Conn {
    input: Box<dyn BufRead>,
    output: Box<dyn Write>,
    calls: u64,
}

impl Conn {
    fn read_line(&mut self) -> Option<String> {
        let mut s = String::new();
        match self.input.read_line(&mut s) {
            Ok(0) | Err(_) => None,
            Ok(_) => Some(s),
        }
    }
    fn send(&mut self, msg: &Json, raw: Option<&[u8]>) {
        let mut line = msg.to_string();
        line.push('\n');
        let _ = self.output.write_all(line.as_bytes());
        if let Some(b) = raw {
            let _ = self.output.write_all(b);
        }
        let _ = self.output.flush();
    }
    /// Call the host back while serving a request (allows), and wait for its reply.
    fn ask(&mut self, mut msg: Json) -> Json {
        self.calls += 1;
        if let Json::Obj(m) = &mut msg {
            m.insert("call".into(), Json::Num(self.calls as f64));
        }
        self.send(&msg, None);
        match self.read_line().and_then(|l| Json::parse(&l).ok()) {
            Some(Json::Obj(m)) if m.get("reply") == Some(&Json::Num(self.calls as f64)) => {
                m.get("result").cloned().unwrap_or(Json::Null)
            }
            _ => Json::Null,
        }
    }
}

fn read_exact(r: &mut dyn BufRead, n: usize) -> io::Result<Vec<u8>> {
    let mut b = Vec::new();
    // (not vec![0; n] first: a hostile length must not allocate before the bytes arrive)
    let got = r.take(n as u64).read_to_end(&mut b)?;
    if got != n {
        return Err(io::Error::new(io::ErrorKind::UnexpectedEof, "a byte frame was cut short"));
    }
    Ok(b)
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
mod tests {
    use super::*;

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
    struct Shared(Rc<RefCell<Vec<u8>>>);
    impl Write for Shared {
        fn write(&mut self, b: &[u8]) -> io::Result<usize> {
            self.0.borrow_mut().extend_from_slice(b);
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
        let mut r = io::Cursor::new(out.0.borrow().clone());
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
        let text = String::from_utf8(out.0.borrow().clone()).unwrap();
        let lines: Vec<Json> = text.lines().map(|l| Json::parse(l).unwrap()).collect();
        assert_eq!(lines[0].get("method").unwrap(), &Json::str("allows_each"));
        assert_eq!(lines[0].get("refs").unwrap(), &Json::Arr(vec![Json::str("/a"), Json::str("/b"), Json::str("/c")]));
        assert_eq!(lines.len(), 3); // two calls, one result: the empty ask made no exchange
        assert_eq!(*answers.borrow(), vec![vec![true, false, true], vec![false, false, false], vec![]]);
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
}
