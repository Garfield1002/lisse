//! cu-archive: tar, tar.gz and zip archives as a Lisse provider (coreutils/PLAN.md, spec/composition.md §1.5). Std
//! only.
//!
//! An archive is reached only by an **explicit conversion** (`resource.convert(r, "Archive")`) from any resource
//! that implements `cu.content:Openable`, whatever its provider: a file, an http url, a git blob, a member of another
//! archive. This provider never opens a file and knows no other provider or resource type.
//!
//! * `Archive`: id `{of: Ref}` (the conversion `Archive` from `cu.content:Openable`). No parent function: its parent
//!   is the host's default for a converted reference, its source `of`.
//! * `Member`: id `{archive: Ref<Archive>, path: Str}`, `path` relative and canonical (`.`/empty parts dropped,
//!   never `..`, absolute, a control character or a backslash); `""` is the archive's root. Its parent is its
//!   folder's Member; the root's parent is the Archive. So a policy on the source (`auth.under(ref("File", d))`)
//!   covers the archive and every member.
//!
//! Operations (catalogue actions, target `of`): `list` (cu.tree:Listable: Archive, Member folders), `stat`
//! (cu.entry:Stat: Archive, Member), `open` (cu.content:Openable: a file member's bytes, 64 KiB chunks), `get`
//! (std.content:Readable: a small file member's text), `entries` (every entry as recorded, with why a refused one
//! is not a member).
//!
//! Every operation reads the source again, through the host, with the caller's authority: it resolves
//! `cu.content:Openable` for `of` and reads the stream it gets to the end (at most BYTES_MAX). The host decides that
//! nested open for the caller (with this operation as its provenance), so a policy that refuses the source refuses
//! the archive's contents. Nothing is cached across requests (a location's content may change, and a cache would
//! skip the source's authorization); within one request the source is read once. The provider is concurrent: an
//! archive inside an archive is read by a nested call back into this provider. What is read is logged on stderr
//! (`source <n> bytes`, `open <member path>`, `list <member path>`), so a host can check what was touched.

mod formats;
mod inflate;

use formats::{Data, Index, Node};
use lisse_provider::{Authority, Ctx, Effect, EffectError, HostStream, Item, Json, Out, Provider, Ref, ResourceType};
use std::io::Cursor;

const GET_MAX: u64 = 1 << 20; // Readable.get: small things only
const BYTES_MAX: usize = 64 << 20; // an archive's bytes, read from its source into memory

fn err(code: &str, m: &str) -> EffectError {
    EffectError::new(code, m)
}

fn known(v: Json) -> Json {
    Json::tagged("known", Some(v))
}
fn unknown(why: &str) -> Json {
    Json::tagged("unknown", Some(Json::str(why)))
}

/// `{"$ref": {"type": t, ...}}` of exactly that type.
fn is_ref_of(v: &Json, t: Option<&str>) -> bool {
    match Ref::from_json(v) {
        Ok(r) => matches!(v, Json::Obj(m) if m.contains_key("$ref")) && t.map_or(true, |t| r.rtype == t),
        Err(_) => false,
    }
}

/// The canonical Archive id: exactly `{of: <a reference>}` (the host has canonicalized `of` already).
fn canon_archive(id: &Json) -> Option<Json> {
    match id {
        Json::Obj(m) if m.len() == 1 && m.get("of").map_or(false, |o| is_ref_of(o, None)) => Some(id.clone()),
        _ => None,
    }
}

/// The canonical Member id: exactly `{archive: <an Archive reference>, path: <a relative path>}`, the path made
/// canonical.
fn canon_member(id: &Json) -> Option<Json> {
    match id {
        Json::Obj(m) if m.len() == 2 => {
            let a = m.get("archive").filter(|a| is_ref_of(a, Some("Archive")))?;
            let p = formats::inner_name(m.get("path")?.as_str().ok()?).ok()?;
            Some(member_id(a, &p))
        }
        _ => None,
    }
}

fn member_id(archive: &Json, path: &str) -> Json {
    Json::obj(&[("archive", archive.clone()), ("path", Json::str(path))])
}

/// A (canonical) Member's parent: its folder's Member, the Archive for the root.
fn member_parent(id: &Json) -> Option<Ref> {
    let a = id.get("archive").ok()?;
    let p = id.get("path").ok()?.as_str().ok()?;
    if p.is_empty() {
        return Ref::from_json(a).ok();
    }
    let up = p.rsplit_once('/').map_or("", |(d, _)| d);
    Some(Ref::new("Member", member_id(a, up)))
}

/// What an operation is about: the Archive reference (as a value), its source, and the inner path ("" for the
/// Archive itself or its root member).
struct Target {
    archive: Json,
    source: Ref,
    path: String,
    member: bool,
}

fn target(args: &Json) -> Result<Target, EffectError> {
    let of = args.get("of")?.to_ref()?;
    let (archive, path, member) = match of.rtype.as_str() {
        "Archive" => (args.get("of")?.clone(), String::new(), false),
        "Member" => {
            let c = canon_member(&of.id).ok_or_else(|| err("arg", "not a Member reference"))?;
            (c.get("archive")?.clone(), c.get("path")?.as_str()?.to_string(), true)
        }
        t => return Err(err("arg", &format!("of: an Archive or a Member, not a {t}"))),
    };
    let ar = archive.to_ref()?;
    let id = canon_archive(&ar.id).ok_or_else(|| err("arg", "not an Archive reference"))?;
    let source = id.get("of")?.to_ref()?;
    Ok(Target { archive, source, path, member })
}

/// The source's bytes, read to the end through the host: `of` opened as `cu.content:Openable` under the caller's
/// authority (a nested invocation the host decides), at most BYTES_MAX.
fn read_source(ctx: &Ctx, of: &Ref) -> Result<Vec<u8>, EffectError> {
    let h = match ctx.open_interface("cu.content:Openable", "open", of, Json::Null, &Authority::Caller)? {
        Item::Value(v) => HostStream::from_json(&v)
            .map_err(|_| err("type", "the source's open gave something else than a stream"))?,
        Item::Bytes(b) => return Ok(checked(b)?),
    };
    let mut data = Vec::new();
    let give_up = |e: EffectError| {
        let _ = ctx.close(&h);
        e
    };
    while let Some(item) = ctx.read(&h)? {
        if ctx.cancelled() {
            return Err(give_up(err("cancelled", "stopped")));
        }
        match item {
            Item::Bytes(b) => data.extend_from_slice(&b),
            Item::Value(_) => return Err(give_up(err("type", "the source's stream gave something else than Bytes"))),
        }
        if data.len() > BYTES_MAX {
            return Err(give_up(err("failed", &format!("the archive is over {} MiB (this provider reads an \
                                                       archive into memory)", BYTES_MAX >> 20))));
        }
    }
    eprintln!("source {} bytes", data.len());
    Ok(data)
}

fn checked(b: Vec<u8>) -> Result<Vec<u8>, EffectError> {
    if b.len() > BYTES_MAX {
        return Err(err("failed", &format!("the archive is over {} MiB", BYTES_MAX >> 20)));
    }
    eprintln!("source {} bytes", b.len());
    Ok(b)
}

/// The source's bytes and their index (this request's own: nothing is kept).
fn load(ctx: &Ctx, t: &Target) -> Result<(Vec<u8>, Index), EffectError> {
    let data = read_source(ctx, &t.source)?;
    let idx = formats::index(&mut Cursor::new(&data[..])).map_err(|e| err("failed", &format!("the archive: {e}")))?;
    Ok((data, idx))
}

fn shown(path: &str) -> String {
    if path.is_empty() { "the archive's root".into() } else { path.to_string() }
}

/// The node at `inner` (hard links resolved to the file they name, within the archive). A hard link is a second
/// name for another member's bytes, so following one is a secondary read of the member it names: `may` is asked
/// for each target, with the link as `via` (a policy that refuses `secret/key` refuses it through `pub/link` too).
fn node<'a>(idx: &'a Index, inner: &str, may: &dyn Fn(&str, &str) -> bool) -> Result<&'a Node, EffectError> {
    let what = shown(inner);
    let mut n = idx.nodes.get(inner).ok_or_else(|| err("not_found", &format!("{what}: no such member")))?;
    let mut at = inner.to_string();
    for _ in 0..8 {
        match &n.data {
            Data::HardLink(t) => {
                n = idx.nodes.get(t).filter(|t| t.kind == "file")
                    .ok_or_else(|| err("failed", &format!("{what}: a hard link to a missing file")))?;
                if !may(t, &at) {
                    return Err(err("denied", &format!("{what}: a hard link to {t}, which this request may not read")));
                }
                at = t.clone();
            }
            _ => return Ok(n),
        }
    }
    Err(err("failed", &format!("{what}: a chain of hard links")))
}

/// `node`'s check: may the caller read the member at `to`, reached through the link at `via`?
fn link_check<'a>(ctx: &'a Ctx, archive: &'a Json) -> impl Fn(&str, &str) -> bool + 'a {
    move |to, via| {
        let m = |p: &str| Ref::new("Member", member_id(archive, p));
        ctx.allows_ref("content.read", &m(to), &[m(via)], &Authority::Caller)
    }
}

fn children(idx: &Index, archive: &Json, inner: &str) -> Result<Json, EffectError> {
    let what = shown(inner);
    let n = idx.nodes.get(inner).ok_or_else(|| err("not_found", &format!("{what}: no such member")))?;
    if n.kind != "dir" {
        return Err(err("failed", &format!("{what}: not a folder")));
    }
    let out = idx.children(inner).into_iter().map(|(name, c)| {
        let full = if inner.is_empty() { name.clone() } else { format!("{inner}/{name}") };
        Json::obj(&[("ref", Json::reference_to("Member", member_id(archive, &full))), ("name", Json::Str(name)),
                    ("kind", Json::str(c.kind))])
    });
    Ok(Json::Arr(out.collect()))
}

/// The name and modification time the source's own `cu.entry:Stat` gives (the archive's root is named after its
/// source), if the source's type implements Stat; any other failure (a refusal, say) is the stat's.
fn source_stat(ctx: &Ctx, of: &Ref) -> Result<(Json, Json), EffectError> {
    match ctx.open_interface("cu.entry:Stat", "stat", of, Json::Null, &Authority::Caller) {
        Ok(Item::Value(s)) => {
            let name = s.get("name").ok().filter(|n| n.as_str().is_ok()).cloned().unwrap_or(Json::str(""));
            let modified = s.get("modified").ok().cloned().unwrap_or(unknown("the source doesn't say"));
            Ok((name, modified))
        }
        Ok(Item::Bytes(_)) => Err(err("type", "the source's stat gave Bytes")),
        Err(e) if e.code == "no_implementation" => Ok((Json::str(""), unknown("the source has no Stat"))),
        Err(e) => Err(e),
    }
}

fn stat(ctx: &Ctx, t: &Target) -> Result<Json, EffectError> {
    let (_, idx) = load(ctx, t)?;
    if t.path.is_empty() {
        let (name, modified) = source_stat(ctx, &t.source)?;
        return Ok(Json::obj(&[("kind", Json::str("dir")), ("size", unknown("a folder")), ("modified", modified),
                              ("name", name), ("container", Json::Bool(true))]));
    }
    let n = idx.nodes.get(&t.path).ok_or_else(|| err("not_found", &format!("{}: no such member", t.path)))?;
    let size = match n.size {
        Some(s) => known(Json::Num(s as f64)),
        None => unknown(if n.kind == "dir" { "a folder" } else { "not a file" }),
    };
    let modified = match &n.mtime {
        Ok(m) => known(Json::Num(*m)),
        Err(why) => unknown(why),
    };
    let name = t.path.rsplit('/').next().unwrap_or("");
    Ok(Json::obj(&[("kind", Json::str(n.kind)), ("size", size), ("modified", modified), ("name", Json::str(name)),
                   ("container", Json::Bool(n.kind == "dir"))]))
}

/// A member's bytes as a provider stream (the archive's bytes move into it). A failure found while reading
/// (damaged data, a zip member whose size or CRC is wrong: found at its end) is that read's fault.
fn stream(data: Vec<u8>, idx: &Index, n: &Node, what: &str) -> Result<Out, EffectError> {
    let mut o = formats::open(idx, n, Cursor::new(data)).map_err(|e| err("failed", &format!("{what}: {e}")))?;
    let what = what.to_string();
    let mut done = false;
    Ok(Out::Reader(Box::new(std::iter::from_fn(move || {
        if done {
            return None;
        }
        match o.next() {
            Ok(Some(c)) => Some(Ok(Item::Bytes(c))),
            Ok(None) => {
                done = true;
                None
            }
            Err(e) => {
                done = true;
                Some(Err(err("failed", &format!("{what}: {e}"))))
            }
        }
    }))))
}

fn read_all(data: &[u8], idx: &Index, n: &Node, max: u64, what: &str) -> Result<Vec<u8>, EffectError> {
    if n.size.map_or(false, |s| s > max) {
        return Err(err("failed", &format!("{what}: over {max} bytes (open it as a stream)")));
    }
    let mut o = formats::open(idx, n, Cursor::new(data)).map_err(|e| err("failed", &format!("{what}: {e}")))?;
    let mut out = vec![];
    while let Some(c) = o.next().map_err(|e| err("failed", &format!("{what}: {e}")))? {
        out.extend(c);
        if out.len() as u64 > max {
            return Err(err("failed", &format!("{what}: over {max} bytes")));
        }
    }
    Ok(out)
}

/// A file member's target: a Member (never the Archive itself, never its root).
fn file_target(args: &Json) -> Result<Target, EffectError> {
    let t = target(args)?;
    if !t.member || t.path.is_empty() {
        return Err(err("failed", "the archive's root is a folder, not a file"));
    }
    Ok(t)
}

fn entries_json(idx: &Index) -> Json {
    let es = idx.raw.iter().map(|r| {
        Json::obj(&[("name", Json::Str(r.name.clone())), ("kind", Json::str(r.kind)),
                    ("size", Json::Num(r.size as f64)),
                    ("refused", match &r.refused {
                        Some(w) => Json::tagged("some", Some(Json::Str(w.clone()))),
                        None => Json::tagged("none", None),
                    })])
    });
    Json::obj(&[("format", Json::str(idx.fmt.name())), ("entries", Json::Arr(es.collect()))])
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

const STAT: &str = "{kind: Str, size: Known<Int>, modified: Known<Num>, name: Str, container: Bool}";

fn main() {
    not_dumpable();
    let mut p = Provider::new("org.lisse.coreutils.archive", "archive", "0.2");
    p.concurrent();
    p.resource(ResourceType::new("Archive").canonicalize(canon_archive));
    p.resource(ResourceType::new("Member").canonicalize(canon_member).parent(member_parent));
    p.conversion("Archive", "cu.content:Openable");

    p.effect_concurrent(
        Effect::new("list", "{of: Ref<Any>}", "List<{ref: Ref<Member>, name: Str, kind: Str}>").action("tree.read").readonly()
            .target("of").doc("A folder's members (of: an Archive, its root), sorted by name."),
        |ctx, args| {
            let t = target(args)?;
            let (_, idx) = load(ctx, &t)?;
            eprintln!("list {}", t.path);
            Ok(Out::Value(children(&idx, &t.archive, &t.path)?))
        },
    );

    p.effect_concurrent(
        Effect::new("stat", "{of: Ref<Any>}", STAT).action("entry.read").readonly().target("of")
            .doc("What an Archive or a Member is (a member's size and time: as the archive records them; the \
                  archive's root: named after its source)."),
        |ctx, args| Ok(Out::Value(stat(ctx, &target(args)?)?)),
    );

    p.effect_concurrent(
        Effect::new("open", "{of: Ref<Member>}", "Any").action("content.read").readonly().target("of")
            .doc("A file member's bytes, as a stream of Bytes chunks (checked: size, CRC)."),
        |ctx, args| {
            let t = file_target(args)?;
            let (data, idx) = load(ctx, &t)?;
            let n = node(&idx, &t.path, &link_check(ctx, &t.archive))?.clone();
            eprintln!("open {}", t.path);
            stream(data, &idx, &n, &t.path)
        },
    );

    p.effect_concurrent(
        Effect::new("get", "{of: Ref<Member>}", "Str").action("content.read").readonly().target("of")
            .doc("A small file member's text (UTF-8, at most 1 MiB)."),
        |ctx, args| {
            let t = file_target(args)?;
            let (data, idx) = load(ctx, &t)?;
            let n = node(&idx, &t.path, &link_check(ctx, &t.archive))?.clone();
            eprintln!("open {}", t.path);
            let text = read_all(&data, &idx, &n, GET_MAX, &t.path)?;
            String::from_utf8(text).map(|t| Out::Value(Json::Str(t)))
                .map_err(|_| err("failed", &format!("{}: not UTF-8 text", t.path)))
        },
    );

    p.effect_concurrent(
        Effect::new("entries", "{of: Ref<Archive>}",
                    "{format: Str, entries: List<{name: Str, kind: Str, size: Int, refused: Option<Str>}>}")
            .action("tree.read").readonly().target("of")
            .doc("Every entry as the archive records it, with why a refused one isn't a member."),
        |ctx, args| {
            let t = target(args)?;
            let (_, idx) = load(ctx, &t)?;
            Ok(Out::Value(entries_json(&idx)))
        },
    );

    p.implements("Archive", "cu.tree:Listable", &[("list", "list")]);
    p.implements("Archive", "cu.entry:Stat", &[("stat", "stat")]);
    p.implements("Member", "cu.tree:Listable", &[("list", "list")]);
    p.implements("Member", "cu.entry:Stat", &[("stat", "stat")]);
    p.implements("Member", "cu.content:Openable", &[("open", "open")]);
    p.implements("Member", "std.content:Readable", &[("get", "get")]);
    p.serve();
}

#[cfg(test)]
mod tests {
    use super::*;

    fn file(p: &str) -> Json {
        Json::reference("File", p)
    }
    fn archive() -> Json {
        Json::reference_to("Archive", Json::obj(&[("of", file("/srv/a.tar"))]))
    }

    #[test]
    fn archive_ids_are_exactly_of_a_reference() {
        let ok = Json::obj(&[("of", file("/srv/a.tar"))]);
        assert_eq!(canon_archive(&ok), Some(ok.clone()));
        for bad in [Json::str("/srv/a.tar"), Json::obj(&[("of", Json::str("/srv/a.tar"))]),
                    Json::obj(&[("of", file("/a")), ("x", Json::Null)]), Json::obj(&[]),
                    Json::obj(&[("of", Json::obj(&[("type", Json::str("File")), ("ref", Json::str("/a"))]))])] {
            assert_eq!(canon_archive(&bad), None, "{bad:?}");
        }
    }

    #[test]
    fn member_paths_are_canonical_and_archives_are_archives() {
        let m = |a: Json, p: &str| Json::obj(&[("archive", a), ("path", Json::str(p))]);
        assert_eq!(canon_member(&m(archive(), "./docs//x.md/")), Some(m(archive(), "docs/x.md")));
        assert_eq!(canon_member(&m(archive(), "")), Some(m(archive(), "")));
        for bad in ["../x", "a/../../x", "/abs", "a\\b", "a\nb"] {
            assert_eq!(canon_member(&m(archive(), bad)), None, "{bad}");
        }
        assert_eq!(canon_member(&m(file("/srv/a.tar"), "x")), None);
        let member = Json::reference_to("Member", m(archive(), "x.tar"));
        assert_eq!(canon_member(&m(member, "y")), None);
        assert_eq!(canon_member(&Json::obj(&[("archive", archive())])), None);
        assert_eq!(canon_member(&Json::obj(&[("archive", archive()), ("path", Json::Num(1.0))])), None);
    }

    #[test]
    fn parents_climb_to_the_archive() {
        let m = |p: &str| member_id(&archive(), p);
        assert_eq!(member_parent(&m("a/b/c")), Some(Ref::new("Member", m("a/b"))));
        assert_eq!(member_parent(&m("a")), Some(Ref::new("Member", m(""))));
        assert_eq!(member_parent(&m("")), Some(archive().to_ref().unwrap()));
    }
}
