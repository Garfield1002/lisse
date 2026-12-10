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
    /// A readable stream: each item produced only when the host reads it (demand-driven).
    Stream(Box<dyn Iterator<Item = Item>>),
}

/// One stream item.
pub enum Item {
    Value(Json),
    Bytes(Vec<u8>),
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
    conn: &'a mut Conn,
}

impl<'a> Ctx<'a> {
    /// Would the current execution context allow `action` on this resource? (The host decides, with its policies;
    /// a domain operation uses this to touch only authorized resources.)
    pub fn allows(&mut self, action: &str, rtype: &str, id: &str) -> bool {
        let r = self.conn.ask(Json::obj(&[
            ("method", Json::str("allows")),
            ("action", Json::str(action)),
            ("ref", Json::obj(&[("type", Json::str(rtype)), ("ref", Json::str(id))])),
        ]));
        r == Json::Bool(true)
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
        ])
    }

    /// Serve the protocol on stdin/stdout until stdin closes.
    pub fn serve(mut self) {
        let stdin = io::stdin();
        let mut conn = Conn { input: Box::new(stdin.lock()), output: Box::new(io::stdout()), calls: 0 };
        let mut streams: BTreeMap<u64, Box<dyn Iterator<Item = Item>>> = BTreeMap::new();
        let mut next_stream = 0u64;
        loop {
            let line = match conn.read_line() {
                Some(l) => l,
                None => return,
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
            match method.as_str() {
                "describe" => conn.send(&reply(&[("result", self.manifest())]), None),
                "invoke" => {
                    let op = msg.get("operation").ok().and_then(|o| o.as_str().ok()).unwrap_or("").to_string();
                    let args = msg.get("args").cloned().unwrap_or(Json::Obj(BTreeMap::new()));
                    let principal = msg.get("principal").ok().and_then(|p| p.as_str().ok()).map(String::from);
                    let out = match self.effects.iter_mut().find(|(e, _)| e.name == op) {
                        None => Err(EffectError::new("no_command", &format!("no operation {op}"))),
                        Some((_, h)) => {
                            let mut ctx = Ctx { principal, conn: &mut conn };
                            h(&mut ctx, &args)
                        }
                    };
                    match out {
                        Ok(Out::Value(v)) => conn.send(&reply(&[("result", v)]), None),
                        Ok(Out::Bytes(b)) => conn.send(&reply(&[("bytes", Json::Num(b.len() as f64))]), Some(&b)),
                        Ok(Out::Stream(s)) => {
                            next_stream += 1;
                            streams.insert(next_stream, s);
                            conn.send(&reply(&[("stream", Json::Num(next_stream as f64)), ("direction", Json::str("reader"))]), None)
                        }
                        Err(e) => conn.send(&reply(&[("error", Json::obj(&[("code", Json::str(&e.code)),
                                                                          ("message", Json::str(&e.message))]))]),
                                            None),
                    }
                }
                "canonicalize" => {
                    let t = msg.get("type").ok().and_then(|t| t.as_str().ok()).unwrap_or("").to_string();
                    let r = msg.get("ref").ok().and_then(|t| t.as_str().ok()).unwrap_or("").to_string();
                    let out = self.rtypes.iter_mut().find(|(n, _)| *n == t).and_then(|(_, c)| c.as_mut())
                        .and_then(|c| c(&r));
                    match out {
                        Some(c) => conn.send(&reply(&[("result", Json::Str(c))]), None),
                        None => conn.send(&reply(&[("error", Json::obj(&[("code", Json::str("arg")),
                                                                         ("message", Json::str("not a valid id"))]))]),
                                          None),
                    }
                }
                "read" | "close" => {
                    let sid = match msg.get("stream") {
                        Ok(Json::Num(n)) => *n as u64,
                        _ => 0,
                    };
                    if method == "close" {
                        streams.remove(&sid);
                        conn.send(&reply(&[("result", Json::Null)]), None);
                        continue;
                    }
                    match streams.get_mut(&sid).map(|s| s.next()) {
                        None => conn.send(&reply(&[("error", Json::obj(&[("code", Json::str("closed")),
                                                                         ("message", Json::str("no such stream"))]))]),
                                          None),
                        Some(None) => {
                            streams.remove(&sid);
                            conn.send(&reply(&[("end", Json::Bool(true))]), None)
                        }
                        Some(Some(Item::Value(v))) => conn.send(&reply(&[("item", v)]), None),
                        Some(Some(Item::Bytes(b))) => {
                            conn.send(&reply(&[("bytes", Json::Num(b.len() as f64))]), Some(&b))
                        }
                    }
                }
                _ => conn.send(&reply(&[("error", Json::obj(&[("code", Json::str("no_command")),
                                                              ("message", Json::str("unknown method"))]))]),
                               None),
            }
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

#[allow(dead_code)]
fn read_exact(r: &mut dyn Read, n: usize) -> io::Result<Vec<u8>> {
    let mut b = vec![0; n];
    r.read_exact(&mut b)?;
    Ok(b)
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
}
