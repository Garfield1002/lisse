//! cu-utils: the coreutils consumers as native code (spec/composition.md §6). A protocol-version-1, concurrent
//! provider, namespace `utils`, whose operations take **any** reference and reach it only through the host: the
//! catalogue's interfaces (coreutils/lib/interfaces.lis) resolved for the reference, nested invocations under the
//! caller's authority, host streams read through `read` calls or copied by the host (`pipe`). It names no provider
//! and no resource type: a provider installed after it works with it unchanged.
//!
//! Each operation is the consumer of the same name in coreutils/lib/cu.lis (the reference implementation), with the
//! same result for the same resources: the algorithms run here (line splitting, regular expressions, sha256 / crc32
//! / adler32, Myers' diff), the bytes come through the host. Where they differ, it is said at the operation.
//!
//! Authorization: an operation of its own touches nothing, so it has no target; its action is `utils.<op>.read` for
//! the ones that only read (a read-only policy allows them, lib/interfaces.lis's convention) and `utils.<op>` for
//! the ones that change something (cp, cp_r, rm, stop). What it does to resources is decided call by call: every
//! nested invocation is decided for the caller, with `utils.<op>` in its provenance.
//!
//! Not ported: `follow` (a Retained stream's tagged gap items; it waits on a live stream) and cu.lis's `via` option
//! of the walks (a Lisse function: it can't cross the protocol). lib/cun.lis falls back to cu.lis for them.

mod content;
mod diff;
mod host;
mod regex;
mod sha256;

use content::{fold_lines, lossy, Content, Source};
use host::{err, fatal, get, get_str, is_container, merge, R};
use lisse_provider::{Ctx, Effect, EffectError, Item, Json, Out, Provider, Ref};
use std::collections::VecDeque;

// ------------------------------------------------------------------------------------------------- arguments

fn of(a: &Json) -> R<Ref> {
    a.get("of")?.to_ref()
}

fn opt_int(a: &Json, k: &str, default: i64) -> R<i64> {
    match a.opt(k) {
        None => Ok(default),
        Some(v) => v.as_i64(),
    }
}

fn opt_bool(a: &Json, k: &str) -> R<bool> {
    match a.opt(k) {
        None => Ok(false),
        Some(v) => v.as_bool(),
    }
}

fn opt_str<'a>(a: &'a Json, k: &str, default: &'a str) -> R<&'a str> {
    match a.opt(k) {
        None => Ok(default),
        Some(v) => v.as_str(),
    }
}

fn num(n: i64) -> Json {
    Json::Num(n as f64)
}

fn strs(xs: Vec<String>) -> Json {
    Json::Arr(xs.into_iter().map(Json::Str).collect())
}

// ------------------------------------------------------------------------------------------------- content

fn cat_bytes(ctx: &Ctx, r: &Ref) -> R<Vec<u8>> {
    content::open(ctx, r)?.all()
}

fn cat_text(ctx: &Ctx, r: &Ref) -> R<String> {
    Ok(lossy(&cat_bytes(ctx, r)?).into_owned())
}

fn head(ctx: &Ctx, r: &Ref, n: i64) -> R<Vec<String>> {
    let mut out = vec![];
    if n <= 0 {
        return Ok(out);
    }
    let mut c = content::open(ctx, r)?;
    fold_lines(&mut c, |l| {
        out.push(lossy(l.raw).into_owned());
        Ok((out.len() as i64) < n)
    })?;
    Ok(out)
}

/// complete lines of b, and what follows the last "\n" when it isn't empty (cu.lis's cut_lines + rest)
fn all_lines(b: &[u8]) -> Vec<&[u8]> {
    let mut ls: Vec<&[u8]> = b.split(|&x| x == b'\n').collect();
    if ls.last().is_some_and(|l| l.is_empty()) {
        ls.pop();
    }
    ls
}

fn tail(ctx: &Ctx, r: &Ref, n: i64) -> R<Vec<String>> {
    if n <= 0 {
        return Ok(vec![]);
    }
    // as cu.lis: with Seekable and a known size, a window at the end, doubled until it holds n lines
    let sk = host::resolve_opt(ctx, host::SEEKABLE, r)?;
    let st = host::resolve_opt(ctx, host::STAT, r)?;
    let info = match &st {
        Some(d) => Some(host::invoke_bound(ctx, host::bound(d, host::STAT, "stat")?, Json::Null)?),
        None => None,
    };
    if let (Some(sk), Some(info)) = (sk, info) {
        if let Some(size) = host::known_int(get(&info, "size")) {
            let open_at = host::bound(&sk, host::SEEKABLE, "open_at")?;
            let mut w = 256i64.saturating_mul(n);
            loop {
                let off = if size > w { size - w } else { 0 };
                let v = host::invoke_bound(ctx, open_at, Json::obj(&[("offset", num(off))]))?;
                let data = Content::of_value(ctx, v)?.all()?;
                let ls = all_lines(&data);
                if size > w && (ls.len() as i64) <= n {
                    w = w.saturating_mul(2);
                    continue;
                }
                let skip = (ls.len() as i64 - n).max(0) as usize;
                return Ok(ls[skip..].iter().map(|l| lossy(l).into_owned()).collect());
            }
        }
    }
    let mut window: VecDeque<String> = VecDeque::new();
    let mut c = content::open(ctx, r)?;
    fold_lines(&mut c, |l| {
        window.push_back(lossy(l.raw).into_owned());
        if window.len() as i64 > n {
            window.pop_front();
        }
        Ok(true)
    })?;
    Ok(window.into_iter().collect())
}

/// cu.lis's words: tabs, carriage returns and form feeds count as spaces; nothing else does
fn words(s: &str) -> i64 {
    s.split([' ', '\t', '\r', '\x0c']).filter(|w| !w.is_empty()).count() as i64
}

fn wc(ctx: &Ctx, r: &Ref) -> R<Json> {
    let (mut lines, mut ws, mut chars, mut bytes) = (0i64, 0i64, 0i64, 0i64);
    let mut c = content::open(ctx, r)?;
    fold_lines(&mut c, |l| {
        let text = lossy(l.raw);
        let eol = l.eol as i64;
        lines += eol;
        ws += words(&text);
        chars += text.chars().count() as i64 + eol;
        bytes += l.raw.len() as i64 + eol;
        Ok(true)
    })?;
    Ok(Json::obj(&[("lines", num(lines)), ("words", num(ws)), ("chars", num(chars)), ("bytes", num(bytes))]))
}

enum Pattern {
    Fixed(String),
    Regex(regex::Regex),
}

impl Pattern {
    fn new(p: &str, fixed: bool) -> R<Pattern> {
        if fixed {
            return Ok(Pattern::Fixed(p.to_string()));
        }
        regex::Regex::new(p).map(Pattern::Regex).map_err(|e| err("arg", &format!("pattern: {}", e.0)))
    }
    fn test(&self, s: &str) -> bool {
        match self {
            Pattern::Fixed(p) => s.contains(p.as_str()),
            Pattern::Regex(r) => r.test(s),
        }
    }
}

/// [{n, text}] of the lines matching (or, invert, not matching); content with a NUL byte is binary: [{n: 0, text:
/// "", binary: true}], and reading stops at the first chunk with one (cu.lis's grep).
fn grep(ctx: &Ctx, r: &Ref, p: &Pattern, invert: bool) -> R<Vec<Json>> {
    let mut hits = vec![];
    let mut binary = false;
    let mut c = content::open(ctx, r)?;
    fold_lines(&mut c, |l| {
        if l.binary {
            binary = true;
            return Ok(false);
        }
        let text = lossy(l.raw);
        if p.test(&text) != invert {
            hits.push(Json::obj(&[("n", num(l.n)), ("text", Json::str(&text))]));
        }
        Ok(true)
    })?;
    if binary {
        return Ok(vec![Json::obj(&[("n", num(0)), ("text", Json::str("")), ("binary", Json::Bool(true))])]);
    }
    Ok(hits)
}

// ------------------------------------------------------------------------------------------------- hashing

fn crc32_table() -> [u32; 256] {
    let mut t = [0u32; 256];
    for (i, e) in t.iter_mut().enumerate() {
        let mut c = i as u32;
        for _ in 0..8 {
            c = if c & 1 != 0 { 0xEDB88320 ^ (c >> 1) } else { c >> 1 };
        }
        *e = c;
    }
    t
}

fn native_digest(ctx: &Ctx, r: &Ref, algorithm: &str) -> R<String> {
    let mut c = content::open(ctx, r)?;
    match algorithm {
        "sha256" => {
            let mut h = sha256::Sha256::new();
            while let Some(b) = c.next()? {
                h.update(&b);
            }
            Ok(sha256::hex(&h.finish()))
        }
        "crc32" => {
            let t = crc32_table();
            let mut crc = 0xFFFFFFFFu32;
            while let Some(b) = c.next()? {
                for x in b {
                    crc = t[((crc ^ x as u32) & 0xFF) as usize] ^ (crc >> 8);
                }
            }
            Ok(format!("{:08x}", crc ^ 0xFFFFFFFF))
        }
        "adler32" => {
            let (mut a, mut s) = (1u32, 0u32);
            while let Some(b) = c.next()? {
                for chunk in b.chunks(4096) {
                    for &x in chunk {
                        a += x as u32;
                        s += a;
                    }
                    a %= 65521;
                    s %= 65521;
                }
            }
            Ok(format!("{:08x}", (s << 16) | a))
        }
        _ => Err(err("arg", "algorithm: sha256, crc32 or adler32")),
    }
}

const NATIVE_DIGESTS: [&str; 3] = ["sha256", "crc32", "adler32"];

/// {algorithm, digest, where}: the resource's own cu.content:Hashable when it has one that knows the algorithm
/// (where: "provider"), else computed here from its bytes (where: "native") for sha256, crc32 and adler32.
/// Deviation from cu.lis: cu.lis computes only adler32 itself (where: "lisse", even where the provider could hash)
/// and fails sha256 without Hashable; here sha256 works on anything with content.
fn hash(ctx: &Ctx, r: &Ref, algorithm: &str) -> R<Json> {
    let native = NATIVE_DIGESTS.contains(&algorithm);
    let rec = |d: String, w: &str| {
        Json::obj(&[("algorithm", Json::str(algorithm)), ("digest", Json::Str(d)), ("where", Json::str(w))])
    };
    match host::resolve_opt(ctx, host::HASHABLE, r)? {
        Some(d) => {
            let b = host::bound(&d, host::HASHABLE, "digest")?;
            match host::invoke_bound(ctx, b, Json::obj(&[("algorithm", Json::str(algorithm))])) {
                Ok(Json::Str(h)) => Ok(rec(h, "provider")),
                Ok(_) => Err(err("type", "cu.content:Hashable's digest gave something else than a Str")),
                Err(e) if e.code == "arg" && native => Ok(rec(native_digest(ctx, r, algorithm)?, "native")),
                Err(e) => Err(e),
            }
        }
        None if native => Ok(rec(native_digest(ctx, r, algorithm)?, "native")),
        None => {
            host::resolve(ctx, host::HASHABLE, r)?; // the host's no_implementation
            Err(err("no_implementation", "cu.content:Hashable"))
        }
    }
}

// ------------------------------------------------------------------------------------------------- diff

fn diff(ctx: &Ctx, a: &Ref, b: &Ref, cost: i64) -> R<Json> {
    let x = cat_text(ctx, a)?;
    let y = cat_text(ctx, b)?;
    // the recursion is as deep as the script splits: a thread with room for it
    let d = std::thread::scope(|s| {
        std::thread::Builder::new().stack_size(512 << 20).spawn_scoped(s, || diff::diff_text(&x, &y, cost))
            .map_err(|e| err("failed", &format!("diff: {e}")))?.join()
            .map_err(|_| err("failed", "diff: the computation failed"))
    })?;
    let hunks = d.hunks.into_iter().map(|h| {
        Json::obj(&[("a", num(h.a)), ("a_len", num(h.a_len)), ("b", num(h.b)), ("b_len", num(h.b_len)),
                    ("lines", strs(h.lines))])
    }).collect();
    Ok(Json::obj(&[("same", Json::Bool(d.same)), ("minimal", Json::Bool(d.minimal)), ("lines", strs(d.lines)),
                   ("hunks", Json::Arr(hunks))]))
}

// ------------------------------------------------------------------------------------------------- entries

fn stat(ctx: &Ctx, r: &Ref) -> R<Json> {
    host::call(ctx, host::STAT, "stat", r, Json::Null)
}

fn ls(ctx: &Ctx, r: &Ref) -> R<Vec<Json>> {
    match host::call(ctx, host::LISTABLE, "list", r, Json::Null)? {
        Json::Arr(xs) => Ok(xs),
        _ => Err(err("type", "cu.tree:Listable's list gave something else than a List")),
    }
}

fn error_entry(r: &Ref, name: &str, depth: i64, code: &str) -> Json {
    Json::obj(&[("ref", r.to_json()), ("name", Json::str(name)), ("kind", Json::str("error")),
                ("depth", num(depth)), ("error", Json::str(code))])
}

/// cu.lis's walk: every entry under r, depth first, as the list entry with its depth; a container that can't be
/// listed (or is at max_depth) adds an error entry after it. A fault when r itself can't be listed.
fn walk(ctx: &Ctx, r: &Ref, depth: i64, max_depth: i64, out: &mut Vec<Json>) -> R<()> {
    let kids = ls(ctx, r)?;
    for k in kids {
        out.push(merge(&k, &[("depth", num(depth))])?);
        if !is_container(&k) {
            continue;
        }
        let x = host::entry_ref(&k)?;
        let name = get_str(&k, "name").to_string();
        if depth + 1 < max_depth {
            let mut sub = vec![];
            match walk(ctx, &x, depth + 1, max_depth, &mut sub) {
                Ok(()) => out.extend(sub),
                Err(e) if fatal(&e) => return Err(e),
                Err(e) => out.push(error_entry(&x, &name, depth + 1, &e.code)),
            }
        } else {
            out.push(error_entry(&x, &name, depth + 1, "max_depth"));
        }
    }
    Ok(())
}

fn walked(ctx: &Ctx, a: &Json) -> R<Vec<Json>> {
    let mut out = vec![];
    walk(ctx, &of(a)?, 0, opt_int(a, "max_depth", 64)?, &mut out)?;
    Ok(out)
}

fn find(ctx: &Ctx, a: &Json) -> R<Json> {
    let name = opt_str(a, "name", "")?;
    let es = walked(ctx, a)?;
    Ok(Json::Arr(es.into_iter().filter(|e| get_str(e, "kind") != "error" && get_str(e, "name").contains(name))
        .collect()))
}

fn tree(ctx: &Ctx, a: &Json) -> R<Json> {
    let es = walked(ctx, a)?;
    Ok(strs(es.iter().map(|e| {
        let depth = get(e, "depth").and_then(|d| d.as_i64().ok()).unwrap_or(0).max(0) as usize;
        let what = if get_str(e, "kind") == "error" {
            format!("[{}]", get_str(e, "error"))
        } else {
            format!("{}{}", get_str(e, "name"), if is_container(e) { "/" } else { "" })
        };
        "  ".repeat(depth) + &what
    }).collect()))
}

fn attempt<T>(r: R<T>) -> R<Result<T, EffectError>> {
    host::ok_or_attempt(r)
}

fn du(ctx: &Ctx, r: &Ref) -> R<Json> {
    let s = stat(ctx, r)?;
    let es = if is_container(&s) {
        let mut out = vec![];
        walk(ctx, r, 0, 64, &mut out)?;
        out
    } else {
        vec![Json::obj(&[("ref", r.to_json()), ("kind", Json::str(get_str(&s, "kind")))])]
    };
    let (mut bytes, mut files) = (0i64, 0i64);
    let mut unknown = es.iter().filter(|e| get_str(e, "kind") == "error").count() as i64;
    for e in es.iter().filter(|e| get_str(e, "kind") == "file") {
        files += 1;
        let x = host::entry_ref(e)?;
        match attempt(stat(ctx, &x))? {
            Ok(y) => match host::known_int(get(&y, "size")) {
                Some(n) => bytes += n,
                None => unknown += 1,
            },
            Err(_) => unknown += 1,
        }
    }
    Ok(Json::obj(&[("bytes", num(bytes)), ("files", num(files)), ("unknown", num(unknown))]))
}

fn ls_long(ctx: &Ctx, r: &Ref) -> R<Json> {
    let mut out = vec![];
    for k in ls(ctx, r)? {
        let x = host::entry_ref(&k)?;
        out.push(match attempt(stat(ctx, &x))? {
            Ok(s) => merge(&k, &[("size", get(&s, "size").cloned().unwrap_or(Json::Null)),
                                 ("modified", get(&s, "modified").cloned().unwrap_or(Json::Null))])?,
            Err(e) => merge(&k, &[("error", Json::Str(e.code))])?,
        });
    }
    Ok(Json::Arr(out))
}

fn grep_tree(ctx: &Ctx, a: &Json, p: &Pattern) -> R<Json> {
    let mut out = vec![];
    for e in walked(ctx, a)?.iter().filter(|e| get_str(e, "kind") == "file") {
        let x = host::entry_ref(e)?;
        match attempt(grep(ctx, &x, p, false))? {
            Ok(ms) => {
                for m in ms {
                    out.push(merge(&m, &[("ref", x.to_json())])?);
                }
            }
            Err(f) => out.push(Json::obj(&[("ref", x.to_json()), ("n", num(0)), ("text", Json::str("")),
                                           ("error", Json::Str(f.code))])),
        }
    }
    Ok(Json::Arr(out))
}

fn rm(ctx: &Ctx, r: &Ref, recursive: bool) -> R<()> {
    let kids = if recursive { attempt(ls(ctx, r))?.unwrap_or_default() } else { vec![] };
    for k in kids {
        rm(ctx, &host::entry_ref(&k)?, is_container(&k))?;
    }
    host::call(ctx, host::REMOVABLE, "remove", r, Json::Null)?;
    Ok(())
}

fn caps(ctx: &Ctx, r: &Ref) -> R<Json> {
    let mut out = vec![];
    for (name, id) in host::CATALOGUE {
        if host::resolve_opt(ctx, id, r)?.is_some() {
            out.push(name.to_string());
        }
    }
    Ok(strs(out))
}

fn search(ctx: &Ctx, query: &str) -> R<Json> {
    let mut out = vec![];
    let args = Json::obj(&[("query", Json::str(query))]);
    for d in host::discover(ctx, host::SEARCHABLE, args.clone())? {
        let op = d.get("search").ok_or_else(|| err("no_implementation", "std.search:Searchable has no search"))?;
        match host::invoke(ctx, op, args.clone())? {
            Json::Arr(xs) => out.extend(xs),
            _ => return Err(err("type", "a search gave something else than a List")),
        }
    }
    Ok(Json::Arr(out))
}

// ------------------------------------------------------------------------------------------------- copying

/// cu.lis's cp: the destination's writer first (a refused write never opens the source), then the source's bytes
/// copied by the host (`pipe`: they never cross this process) or, for a Readable's text, written as one chunk.
/// The number of chunks copied.
fn cp(ctx: &Ctx, src: &Ref, dst: &Ref) -> R<i64> {
    let w = host::call(ctx, host::WRITABLE, "create", dst, Json::Null)?;
    let out = host::as_stream(&w).ok_or_else(|| err("type", "cu.content:Writable's create gave no stream"))?;
    let c = match content::open(ctx, src) {
        Ok(c) => c,
        Err(e) => {
            host::abort(ctx, &out);
            return Err(e);
        }
    };
    match c.keep() {
        Source::Host(h) => host::pipe(ctx, &h, &out),
        Source::Once(b) => {
            if let Err(e) = host::write(ctx, &out, b.unwrap_or_default()) {
                host::abort(ctx, &out);
                return Err(e);
            }
            host::close(ctx, &out)?;
            Ok(1)
        }
    }
}

struct Acc {
    files: i64,
    dirs: i64,
    skipped: Vec<Json>,
    errors: Vec<Json>,
    made: Vec<Json>,
}

impl Acc {
    fn nothing(made: Vec<Json>) -> Acc {
        Acc { files: 0, dirs: 0, skipped: vec![], errors: vec![], made }
    }
    fn failed(r: &Json, code: &str, message: &str, made: Vec<Json>) -> Acc {
        let mut a = Acc::nothing(made);
        a.errors.push(Json::obj(&[("ref", r.clone()), ("code", Json::str(code)), ("message", Json::str(message))]));
        a
    }
    fn add(mut self, x: Acc) -> Acc {
        self.files += x.files;
        self.dirs += x.dirs;
        self.skipped.extend(x.skipped);
        self.errors.extend(x.errors);
        self.made = x.made;
        self
    }
}

/// a reference's id as cu.lis's messages show it (`dst.ref + ...`: a Str id as is)
fn id_text(r: &Ref) -> String {
    match &r.id {
        Json::Str(s) => s.clone(),
        other => other.to_string(),
    }
}

/// cu.lis's cp_r (see there): copy src into the container `into` as `name`, recursively, carrying on past what
/// fails and reporting it. {files, dirs, skipped, errors}.
fn cp_r(ctx: &Ctx, src: &Ref, into: &Ref, name: &str, overwrite: bool) -> R<Json> {
    // what is at dst: ("absent" | "file" | "container" | "unknown", code)
    let existing = |dst: &Ref| -> R<(&'static str, String)> {
        match host::resolve_opt(ctx, host::STAT, dst)? {
            None => Ok(("unknown", "no_implementation".into())),
            Some(d) => match attempt(host::invoke_bound(ctx, host::bound(&d, host::STAT, "stat")?, Json::Null))? {
                Ok(st) => Ok((if is_container(&st) { "container" } else { "file" }, String::new())),
                Err(e) if e.code == "not_found" => Ok(("absent", String::new())),
                Err(e) => Ok(("unknown", e.code)),
            },
        }
    };
    let refusal = |src: &Ref, dst: &Ref, ex: &(&str, String), want: &str, made: &Vec<Json>| -> Option<Acc> {
        if ex.0 == "absent" || (overwrite && (ex.0 == want || ex.0 == "unknown")) {
            return None;
        }
        if ex.0 == "unknown" {
            return Some(Acc::failed(&src.to_json(), &ex.1, &format!("{}: can't tell whether it exists, so it isn't \
                replaced ({{overwrite: true}} copies anyway)", id_text(dst)), made.clone()));
        }
        let what = if ex.0 == "file" { "file" } else { "folder" };
        let tail = if overwrite {
            format!(" (not replaced by a {})", if want == "file" { "file" } else { "folder" })
        } else {
            " (not replaced: {overwrite: true} replaces files and merges folders)".to_string()
        };
        Some(Acc::failed(&src.to_json(), "exists", &format!("{}: a {what} is there{tail}", id_text(dst)), made.clone()))
    };
    fn one(ctx: &Ctx, src: &Ref, entry: Option<&Json>, into: &Ref, name: &str, made: Vec<Json>,
           existing: &dyn Fn(&Ref) -> R<(&'static str, String)>,
           refusal: &dyn Fn(&Ref, &Ref, &(&str, String), &str, &Vec<Json>) -> Option<Acc>) -> R<Acc> {
        if made.contains(&src.to_json()) {
            let mut a = Acc::nothing(made);
            a.skipped.push(src.to_json());
            return Ok(a);
        }
        let s = match entry {
            Some(e) => e.clone(),
            None => stat(ctx, src)?,
        };
        let c = host::resolve(ctx, host::CREATABLE, into)?;
        let n = if name.is_empty() { get_str(&s, "name").to_string() } else { name.to_string() };
        let want = if is_container(&s) { "container" } else if get_str(&s, "kind") == "file" { "file" } else { "" };
        let dst = if want.is_empty() {
            into.clone()
        } else {
            host::invoke_bound(ctx, host::bound(&c, host::CREATABLE, "child")?, Json::obj(&[("name", Json::str(&n))]))?
                .to_ref()?
        };
        let ex = if want.is_empty() { ("absent", String::new()) } else { existing(&dst)? };
        if let Some(x) = refusal(src, &dst, &ex, want, &made) {
            return Ok(x);
        }
        match want {
            "container" => {
                let d = if ex.0 == "container" {
                    dst
                } else {
                    host::invoke_bound(ctx, host::bound(&c, host::CREATABLE, "mkdir")?,
                                       Json::obj(&[("name", Json::str(&n))]))?.to_ref()?
                };
                let kids = attempt(ls(ctx, src))?;
                let mut made = made;
                made.push(d.to_json());
                let mut acc = Acc::nothing(made);
                acc.dirs = if ex.0 == "container" { 0 } else { 1 };
                match kids {
                    Ok(ks) => {
                        for k in &ks {
                            let kr = k.opt("ref").cloned().unwrap_or(Json::Null);
                            let x = match host::entry_ref(k) {
                                Ok(r) => attempt(one(ctx, &r, Some(k), &d, get_str(k, "name"), acc.made.clone(),
                                                     existing, refusal))?,
                                Err(e) => Err(e),
                            };
                            let x = match x {
                                Ok(y) => y,
                                Err(e) => Acc::failed(&kr, &e.code, &e.message, acc.made.clone()),
                            };
                            acc = acc.add(x);
                        }
                        Ok(acc)
                    }
                    Err(e) => {
                        acc.errors.push(Json::obj(&[("ref", src.to_json()), ("code", Json::Str(e.code)),
                                                    ("message", Json::Str(e.message))]));
                        Ok(acc)
                    }
                }
            }
            "file" => {
                cp(ctx, src, &dst)?;
                let mut a = Acc::nothing(made);
                a.files = 1;
                Ok(a)
            }
            _ => {
                let mut a = Acc::nothing(made);
                a.skipped.push(src.to_json());
                Ok(a)
            }
        }
    }
    let a = one(ctx, src, None, into, name, vec![], &existing, &refusal)?;
    Ok(Json::obj(&[("files", num(a.files)), ("dirs", num(a.dirs)), ("skipped", Json::Arr(a.skipped)),
                   ("errors", Json::Arr(a.errors))]))
}

// ------------------------------------------------------------------------------------------------- the provider

const ANY_REF: &str = "{of: Ref<Any>}";
const ENTRY: &str = "{ref: Any, name: Str, kind: Str, ...}";

/// Make this process not dumpable (Linux, best effort), as every coreutils provider does: its /proc/PID/environ, mem,
/// maps... become readable by root only, so a program of the same user (one cu-proc runs, a file cu-fs reads) can't
/// read this provider's environment (findings/env.md 2).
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
    let mut p = Provider::new("org.lisse.coreutils.utils", "utils", "0.1");
    p.concurrent();

    let read = |name: &str, input: &str, output: &str, doc: &str| {
        Effect::new(name, input, output).action(&format!("utils.{name}.read")).doc(doc)
    };
    let change = |name: &str, input: &str, output: &str, doc: &str| {
        Effect::new(name, input, output).action(&format!("utils.{name}")).doc(doc)
    };

    p.effect_concurrent(read("cat", ANY_REF, "Str", "The content as text (invalid UTF-8 as U+FFFD): cu.cat."),
                        |ctx, a| Ok(Out::Value(Json::Str(cat_text(ctx, &of(a)?)?))));
    p.effect_concurrent(read("content", ANY_REF, "Any", "The whole content as Bytes (materializes): cu.content."),
                        |ctx, a| Ok(Out::Bytes(cat_bytes(ctx, &of(a)?)?)));
    p.effect_concurrent(
        read("open", ANY_REF, "Any",
             "A reader of the bytes (cu.open): an Openable's own stream, handed over as is (nothing is copied \
              through this provider), else a Readable's text as one chunk."),
        |ctx, a| {
            Ok(match content::open(ctx, &of(a)?)?.keep() {
                Source::Host(h) => Out::Value(h.to_json()),
                Source::Once(b) => Out::Stream(Box::new(std::iter::once(Item::Bytes(b.unwrap_or_default())))),
            })
        },
    );
    p.effect_concurrent(read("head", "{of: Ref<Any>, n?: Int}", "List<Str>", "The first n lines (10): cu.head."),
                        |ctx, a| Ok(Out::Value(strs(head(ctx, &of(a)?, opt_int(a, "n", 10)?)?))));
    p.effect_concurrent(
        read("tail", "{of: Ref<Any>, n?: Int}", "List<Str>",
             "The last n lines (10): a window at the end with Seekable and a known size, else read through: cu.tail."),
        |ctx, a| Ok(Out::Value(strs(tail(ctx, &of(a)?, opt_int(a, "n", 10)?)?))),
    );
    p.effect_concurrent(read("wc", ANY_REF, "{lines: Int, words: Int, chars: Int, bytes: Int}",
                             "Lines (\"\\n\"s), words, code points and bytes: cu.wc."),
                        |ctx, a| Ok(Out::Value(wc(ctx, &of(a)?)?)));
    p.effect_concurrent(
        read("grep", "{of: Ref<Any>, pattern: Str, invert?: Bool, fixed?: Bool}",
             "List<{n: Int, text: Str, binary?: Bool}>",
             "The lines matching pattern (a regular expression, spec/composition.md §7.2; fixed: a substring, as \
              cu.grep), as {n, text}; binary content: [{n: 0, text: \"\", binary: true}]."),
        |ctx, a| {
            let p = Pattern::new(a.get("pattern")?.as_str()?, opt_bool(a, "fixed")?)?;
            Ok(Out::Value(Json::Arr(grep(ctx, &of(a)?, &p, opt_bool(a, "invert")?)?)))
        },
    );
    p.effect_concurrent(
        read("hash", "{of: Ref<Any>, algorithm?: Str}", "{algorithm: Str, digest: Str, where: Str}",
             "A digest (sha256 by default): the resource's own Hashable when it knows the algorithm (where: \
              \"provider\"), else computed here (sha256, crc32, adler32; where: \"native\")."),
        |ctx, a| Ok(Out::Value(hash(ctx, &of(a)?, opt_str(a, "algorithm", "sha256")?)?)),
    );
    p.effect_concurrent(
        read("diff", "{a: Ref<Any>, b: Ref<Any>, minimal?: Bool, cost?: Int}",
             "{same: Bool, minimal: Bool, lines: List<Str>, hunks: List<{a: Int, a_len: Int, b: Int, b_len: Int, \
              lines: List<Str>}>}",
             "cu.diff: the two contents' lines compared (Myers; past cost rounds, 64, a cheaper cut)."),
        |ctx, a| {
            let cost = if opt_bool(a, "minimal")? { -1 } else { opt_int(a, "cost", 64)? };
            Ok(Out::Value(diff(ctx, &a.get("a")?.to_ref()?, &a.get("b")?.to_ref()?, cost)?))
        },
    );
    p.effect_concurrent(read("stat", ANY_REF, "{kind: Str, size: Known<Int>, modified: Known<Num>, name: Str, ...}",
                             "cu.stat: Stat's stat."),
                        |ctx, a| Ok(Out::Value(stat(ctx, &of(a)?)?)));
    p.effect_concurrent(read("ls", ANY_REF, &format!("List<{ENTRY}>"), "cu.ls: Listable's list."),
                        |ctx, a| Ok(Out::Value(Json::Arr(ls(ctx, &of(a)?)?))));
    p.effect_concurrent(read("ls_long", ANY_REF, "List<Any>", "cu.ls_long: the children with their stat."),
                        |ctx, a| Ok(Out::Value(ls_long(ctx, &of(a)?)?)));
    p.effect_concurrent(read("walk", "{of: Ref<Any>, max_depth?: Int}", "List<Any>",
                             "cu.walk(of, 0, {max_depth}): every entry under of, depth first, with its depth."),
                        |ctx, a| Ok(Out::Value(Json::Arr(walked(ctx, a)?))));
    p.effect_concurrent(read("find", "{of: Ref<Any>, name?: Str, max_depth?: Int}", "List<Any>",
                             "cu.find: every entry under of whose name contains name."),
                        |ctx, a| Ok(Out::Value(find(ctx, a)?)));
    p.effect_concurrent(read("tree", "{of: Ref<Any>, max_depth?: Int}", "List<Str>", "cu.tree: the tree as lines."),
                        |ctx, a| Ok(Out::Value(tree(ctx, a)?)));
    p.effect_concurrent(
        read("grep_tree", "{of: Ref<Any>, pattern: Str, fixed?: Bool, max_depth?: Int}", "List<Any>",
             "cu.grep_tree: grep in every file under of, [{ref, n, text}] (fixed: a substring, as cu.lis)."),
        |ctx, a| {
            let p = Pattern::new(a.get("pattern")?.as_str()?, opt_bool(a, "fixed")?)?;
            Ok(Out::Value(grep_tree(ctx, a, &p)?))
        },
    );
    p.effect_concurrent(read("du", ANY_REF, "{bytes: Int, files: Int, unknown: Int}",
                             "cu.du: bytes and files under of (or of itself), unknown sizes counted."),
                        |ctx, a| Ok(Out::Value(du(ctx, &of(a)?)?)));
    p.effect_concurrent(read("caps", ANY_REF, "List<Str>", "cu.caps: the catalogue interfaces of's type implements."),
                        |ctx, a| Ok(Out::Value(caps(ctx, &of(a)?)?)));
    p.effect_concurrent(read("search", "{query: Str}", "List<Any>", "cu.search: every Searchable this context may \
                                                                      search, asked for query."),
                        |ctx, a| Ok(Out::Value(search(ctx, a.get("query")?.as_str()?)?)));
    p.effect_concurrent(
        change("cp", "{src: Ref<Any>, dst: Ref<Any>}", "Int",
               "cu.cp: src's bytes into dst (Writable), copied by the host; the number of chunks."),
        |ctx, a| Ok(Out::Value(num(cp(ctx, &a.get("src")?.to_ref()?, &a.get("dst")?.to_ref()?)?))),
    );
    p.effect_concurrent(
        change("cp_r", "{src: Ref<Any>, into: Ref<Any>, name?: Str, overwrite?: Bool}",
               "{files: Int, dirs: Int, skipped: List<Any>, errors: List<{ref: Any, code: Str, message: Str}>}",
               "cu.cp_r: src copied into the container into (Creatable) as name, recursively."),
        |ctx, a| {
            Ok(Out::Value(cp_r(ctx, &a.get("src")?.to_ref()?, &a.get("into")?.to_ref()?, opt_str(a, "name", "")?,
                               opt_bool(a, "overwrite")?)?))
        },
    );
    p.effect_concurrent(change("rm", "{of: Ref<Any>, recursive?: Bool}", "Null",
                               "cu.rm: Removable's remove (recursive: the children first)."),
                        |ctx, a| {
                            rm(ctx, &of(a)?, opt_bool(a, "recursive")?)?;
                            Ok(Out::Value(Json::Null))
                        });
    p.effect_concurrent(change("stop", ANY_REF, "Null", "cu.stop: Stoppable's stop."),
                        |ctx, a| Ok(Out::Value(host::call(ctx, host::STOPPABLE, "stop", &of(a)?, Json::Null)?)));
    p.serve();
}
