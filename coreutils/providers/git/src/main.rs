//! cu-git: one git repository (given on the command line) as a Lisse provider (coreutils/PLAN.md). Std only; git is
//! run as an argument array, never a shell, with `--literal-pathspecs` and `--end-of-options`.
//!
//! Resource types:
//! * `Commit`: a full hash (40 or 64 hex digits, lower case: canonical as written, no git call), `HEAD`, or a ref
//!   name (`main`, `v1.0`, `refs/heads/x`, `refs/tags/x`: validated, then resolved to its hash). A client's text
//!   never reaches git's revision syntax (examples/notes/git.py's rules).
//! * `Entry`: `<commit>:<path>`, a file or folder in a commit's tree (`<commit>:` is the root). The commit part as
//!   above; the path relative, `.` and empty parts dropped, never `..` or a control character.
//!
//! Interfaces: Commit and folder Entries are Listable; file Entries Openable and Readable; both Stat; Commit
//! carries the domain search (std.search:Searchable: commit messages and file contents, under ctx.allows).
//! Every resource actually read is logged on stderr (`open <id>`, `list <id>`, `read <sha>`).

use lisse_provider::{Ctx, Effect, EffectError, Item, Json, Out, Provider};
use std::io::Read;
use std::process::{Child, Command, Stdio};
use std::sync::Arc;
use std::time::{Duration, Instant};

const TIMEOUT: Duration = Duration::from_secs(30);
const GET_MAX: u64 = 1 << 20;
const SEARCH_COMMITS: usize = 1000; // commits a search looks at (the newest, from HEAD)
const SEARCH_FILES: usize = 5000; // files a search reads at most
const SEARCH_FILE_MAX: u64 = 1 << 20; // larger files aren't searched
const SEARCH_RESULTS: usize = 200;
const LOG_MAX: usize = 1000;
const NAME_BYTES: usize = 4096;

fn err(code: &str, m: &str) -> EffectError {
    EffectError::new(code, m)
}

fn is_hash(s: &str) -> bool {
    (s.len() == 40 || s.len() == 64) && s.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

/// Stricter than git's check-ref-format (so it needs no git call): letters, digits and `._/-` only (no glob or
/// revision syntax), the first an alphanumeric, no empty component, none starting with `.` or ending with `.` or
/// `.lock`.
fn plain_name(s: &str) -> bool {
    let b = s.as_bytes();
    !b.is_empty() && b.len() <= 200 && b[0].is_ascii_alphanumeric()
        && b.iter().all(|&c| c.is_ascii_alphanumeric() || b"._/-".contains(&c))
        && !s.contains("..") && s.split('/').all(|c| !c.is_empty() && !c.starts_with('.') && !c.ends_with('.') && !c.ends_with(".lock"))
}

fn inner_path(p: &str) -> Option<String> {
    if p.len() > NAME_BYTES || p.starts_with('/') || p.chars().any(|c| (c as u32) < 0x20 || c == '\u{7f}') {
        return None;
    }
    let mut parts = vec![];
    for x in p.split('/') {
        match x {
            "" | "." => {}
            ".." => return None,
            x => parts.push(x),
        }
    }
    Some(parts.join("/"))
}

struct Git {
    repo: String,
}

impl Git {
    fn cmd(&self, args: &[&str]) -> Command {
        let mut c = Command::new("git");
        c.arg("-C").arg(&self.repo).arg("--literal-pathspecs").arg("--no-pager")
            .args(["-c", "core.quotePath=false", "-c", "core.fsmonitor=false"])
            .args(args)
            .env("GIT_TERMINAL_PROMPT", "0")
            .env("GIT_OPTIONAL_LOCKS", "0")
            .stdin(Stdio::null());
        c
    }

    /// Run git to completion (at most TIMEOUT): (status ok, stdout).
    fn run(&self, args: &[&str]) -> Result<(bool, Vec<u8>), EffectError> {
        let mut child = self.cmd(args).stdout(Stdio::piped()).stderr(Stdio::piped()).spawn()
            .map_err(|e| err("failed", &format!("git: {e}")))?;
        let mut out = child.stdout.take().unwrap();
        let reader = std::thread::spawn(move || {
            let mut v = vec![];
            let _ = out.read_to_end(&mut v);
            v
        });
        let mut errp = child.stderr.take().unwrap();
        let ereader = std::thread::spawn(move || {
            let mut v = vec![];
            let _ = (&mut errp).take(1 << 16).read_to_end(&mut v);
            v
        });
        let ok = wait(&mut child)?;
        let stdout = reader.join().unwrap_or_default();
        let _ = ereader.join();
        Ok((ok, stdout))
    }

    /// Run git; a failure is the fault `failed`.
    fn out(&self, args: &[&str]) -> Result<Vec<u8>, EffectError> {
        match self.run(args)? {
            (true, o) => Ok(o),
            (false, _) => Err(err("failed", &format!("git {} failed", args[0]))),
        }
    }

    /// The hash of a commit named by trusted text (a hash, HEAD or a full ref name), or None.
    fn commit(&self, rev: &str) -> Option<String> {
        let spec = format!("{rev}^{{commit}}");
        match self.run(&["rev-parse", "--verify", "--quiet", "--end-of-options", &spec]) {
            Ok((true, o)) => {
                let s = String::from_utf8(o).ok()?.trim().to_string();
                if is_hash(&s) { Some(s) } else { None }
            }
            _ => None,
        }
    }

    /// Canonical commit: a full hash as written (no git call: no existence oracle, cheap); HEAD resolved; a validated
    /// ref name resolved by one `for-each-ref` over both candidates (refs/tags/NAME first, then refs/heads/NAME, as
    /// git does), so the work doesn't depend on which of them exists (a refused client timing canonicalization
    /// can't tell a tag from a branch or from nothing: findings/git.md).
    fn canon_commit(&self, id: &str) -> Option<String> {
        if is_hash(id) {
            return Some(id.to_string());
        }
        if id == "HEAD" {
            return self.commit("HEAD");
        }
        if !plain_name(id) {
            return None;
        }
        let cands: Vec<String> = if id.starts_with("refs/heads/") || id.starts_with("refs/tags/") {
            vec![id.to_string()]
        } else {
            vec![format!("refs/tags/{id}"), format!("refs/heads/{id}")]
        };
        let mut args = vec!["for-each-ref",
                            "--format=%(refname)%00%(objecttype)%00%(objectname)%00%(*objecttype)%00%(*objectname)",
                            "--end-of-options"];
        args.extend(cands.iter().map(|c| c.as_str()));
        let (ok, out) = self.run(&args).ok()?;
        if !ok {
            return None;
        }
        let text = String::from_utf8(out).ok()?;
        let mut found: Vec<(String, String)> = vec![];
        for line in text.lines() {
            let f: Vec<&str> = line.split('\0').collect();
            if f.len() != 5 {
                continue;
            }
            let sha = match (f[1], f[3]) {
                ("commit", _) => f[2],
                ("tag", "commit") => f[4], // an annotated tag: the commit it names
                _ => continue,
            };
            if is_hash(sha) {
                found.push((f[0].to_string(), sha.to_string()));
            }
        }
        // for-each-ref patterns also match below a name (refs/tags/v1 matches refs/tags/v1/x): exact names only
        cands.iter().find_map(|c| found.iter().find(|(r, _)| r == c).map(|(_, h)| h.clone()))
    }

    fn canon_entry(&self, id: &str) -> Option<String> {
        let (c, p) = id.split_once(':')?;
        Some(format!("{}:{}", self.canon_commit(c)?, inner_path(p)?))
    }

    /// What `<commit>:<path>` is: (mode, type, object, size). The root is its commit's tree.
    fn entry(&self, commit: &str, path: &str, what: &str) -> Result<Obj, EffectError> {
        self.need_commit(commit)?;
        if path.is_empty() {
            let o = self.run(&["rev-parse", "--verify", "--quiet", "--end-of-options", &format!("{commit}^{{tree}}")])?;
            let oid = String::from_utf8_lossy(&o.1).trim().to_string();
            if !o.0 || !is_hash(&oid) {
                return Err(err("not_found", &format!("{what}: no such commit")));
            }
            return Ok(Obj { mode: "040000".into(), kind: "tree".into(), oid, size: None });
        }
        let o = self.out(&["ls-tree", "-z", "-l", "--full-tree", "--end-of-options", commit, "--", path])?;
        for rec in o.split(|&b| b == 0).filter(|r| !r.is_empty()) {
            let (obj, name) = parse_ls(rec).ok_or_else(|| err("failed", "git ls-tree: unexpected output"))?;
            if name == path {
                return Ok(obj);
            }
        }
        Err(err("not_found", &format!("{what}: no such file or folder")))
    }

    /// A canonical Commit id (any 40/64-hex text: canonicalization asks git nothing) must name a commit object
    /// itself, never a tree, a blob or a tag (which `show`, `ls-tree` or `^{tree}` would act on: a refused blob's
    /// text through git.show). Anything else is not_found, worded the same whether the object is absent or of
    /// another type (no oracle for which objects a repository holds). One git call, the same for every case.
    fn need_commit(&self, c: &str) -> Result<(), EffectError> {
        let (ok, o) = self.run(&["rev-parse", "--verify", "--quiet", "--end-of-options", &format!("{c}^{{commit}}")])?;
        if ok && String::from_utf8_lossy(&o).trim() == c {
            Ok(())
        } else {
            Err(err("not_found", &format!("{c}: no such commit")))
        }
    }

    fn tree(&self, oid: &str) -> Result<Vec<(Obj, String)>, EffectError> {
        let o = self.out(&["ls-tree", "-z", "-l", "--end-of-options", oid])?;
        let mut v = vec![];
        for rec in o.split(|&b| b == 0).filter(|r| !r.is_empty()) {
            match parse_ls(rec) {
                Some(x) => v.push(x),
                None => eprintln!("skipped a tree entry whose name isn't UTF-8"),
            }
        }
        v.sort_by(|a, b| a.1.cmp(&b.1));
        Ok(v)
    }
}

fn wait(child: &mut Child) -> Result<bool, EffectError> {
    let start = Instant::now();
    loop {
        match child.try_wait() {
            Ok(Some(s)) => return Ok(s.success()),
            Ok(None) if start.elapsed() > TIMEOUT => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(err("failed", "git took too long"));
            }
            Ok(None) => std::thread::sleep(Duration::from_millis(2)),
            Err(e) => return Err(err("failed", &e.to_string())),
        }
    }
}

struct Obj {
    mode: String,
    kind: String, // blob tree commit (a submodule)
    oid: String,
    size: Option<u64>,
}

impl Obj {
    fn cu_kind(&self) -> &'static str {
        match (self.kind.as_str(), self.mode.as_str()) {
            ("tree", _) => "dir",
            ("blob", "120000") => "link",
            ("blob", _) => "file",
            _ => "other",
        }
    }
}

/// One `ls-tree -l -z` record: "MODE TYPE OID SIZE\tNAME".
fn parse_ls(rec: &[u8]) -> Option<(Obj, String)> {
    let tab = rec.iter().position(|&b| b == b'\t')?;
    let head = std::str::from_utf8(&rec[..tab]).ok()?;
    let name = String::from_utf8(rec[tab + 1..].to_vec()).ok()?;
    let mut f = head.split_whitespace();
    let (mode, kind, oid, size) = (f.next()?, f.next()?, f.next()?, f.next()?);
    if !is_hash(oid) {
        return None;
    }
    Some((Obj { mode: mode.into(), kind: kind.into(), oid: oid.into(), size: size.parse().ok() }, name))
}

fn known(v: Json) -> Json {
    Json::obj(&[("$tag", Json::str("known")), ("value", v)])
}
fn unknown(why: &str) -> Json {
    Json::obj(&[("$tag", Json::str("unknown")), ("value", Json::str(why))])
}

fn entry_id(g: &Git, id: &str) -> Result<(String, String), EffectError> {
    // the host gives canonical ids: the commit part is a hash, the path canonical
    let (c, p) = id.split_once(':').ok_or_else(|| err("arg", "not an entry"))?;
    if !is_hash(c) || inner_path(p).as_deref() != Some(p) {
        let _ = g;
        return Err(err("arg", "not a canonical entry"));
    }
    Ok((c.to_string(), p.to_string()))
}

fn commit_id(id: &str) -> Result<String, EffectError> {
    if is_hash(id) { Ok(id.to_string()) } else { Err(err("arg", "not a canonical commit")) }
}

fn children(g: &Git, commit: &str, path: &str, oid: &str) -> Result<Json, EffectError> {
    let v = g.tree(oid)?.into_iter().map(|(o, name)| {
        let full = if path.is_empty() { name.clone() } else { format!("{path}/{name}") };
        Json::obj(&[("ref", Json::reference("Entry", &format!("{commit}:{full}"))), ("name", Json::Str(name)),
                    ("kind", Json::str(o.cu_kind()))])
    });
    Ok(Json::Arr(v.collect()))
}

/// A child process killed and reaped when dropped (a stream closed before its end: no zombie left behind).
struct Reaped(Child);

impl Drop for Reaped {
    fn drop(&mut self) {
        if let Ok(None) = self.0.try_wait() {
            let _ = self.0.kill();
        }
        let _ = self.0.wait();
    }
}

/// A blob's bytes, streamed from `git cat-file` (never whole in memory). A short read (git died) is that read's
/// fault.
fn blob_stream(g: &Git, oid: &str, size: u64) -> Result<Out, EffectError> {
    let child = g.cmd(&["cat-file", "blob", oid]).stdout(Stdio::piped()).stderr(Stdio::null()).spawn()
        .map_err(|e| err("failed", &format!("git: {e}")))?;
    let mut child = Reaped(child);
    let mut out = child.0.stdout.take().unwrap();
    let mut left = size;
    let mut done = false;
    Ok(Out::Reader(Box::new(std::iter::from_fn(move || {
        if done {
            return None;
        }
        if left == 0 {
            done = true;
            let _ = child.0.wait();
            return None;
        }
        let mut buf = vec![0u8; left.min(1 << 16) as usize];
        let mut n = 0;
        while n < buf.len() {
            match out.read(&mut buf[n..]) {
                Ok(0) => break,
                Ok(k) => n += k,
                Err(e) if e.kind() == std::io::ErrorKind::Interrupted => {}
                Err(_) => break,
            }
        }
        if n < buf.len() {
            done = true;
            return Some(Err(err("failed", "git cat-file ended too soon")));
        }
        left -= n as u64;
        Some(Ok(Item::Bytes(buf)))
    }))))
}

/// A long-running `git cat-file --batch`: object ids in, contents out (killed and reaped when dropped).
struct Batch {
    child: Reaped,
    input: std::process::ChildStdin,
    output: std::io::BufReader<std::process::ChildStdout>,
}

impl Batch {
    fn new(g: &Git) -> Result<Batch, EffectError> {
        let mut c = g.cmd(&["cat-file", "--batch"]);
        let mut child = c.stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::null()).spawn()
            .map_err(|e| err("failed", &format!("git: {e}")))?;
        let input = child.stdin.take().unwrap();
        let output = std::io::BufReader::new(child.stdout.take().unwrap());
        Ok(Batch { child: Reaped(child), input, output })
    }

    /// A blob's bytes (oid: a hash from git's own output).
    fn blob(&mut self, oid: &str) -> Result<Vec<u8>, EffectError> {
        use std::io::{BufRead, Write};
        let broken = || err("failed", "git cat-file --batch: unexpected output");
        writeln!(self.input, "{oid}").and_then(|_| self.input.flush()).map_err(|_| broken())?;
        let mut head = String::new();
        self.output.read_line(&mut head).map_err(|_| broken())?;
        let f: Vec<&str> = head.split_whitespace().collect();
        if f.len() != 3 || f[0] != oid || f[1] != "blob" {
            return Err(broken());
        }
        let n: u64 = f[2].parse().map_err(|_| broken())?;
        if n > SEARCH_FILE_MAX {
            return Err(broken());
        }
        let mut data = vec![0u8; n as usize + 1];
        self.output.read_exact(&mut data).map_err(|_| broken())?;
        data.pop(); // the newline after the contents
        let _ = &self.child;
        Ok(data)
    }
}

fn search(g: &Git, ctx: &mut Ctx, query: &str) -> Result<Json, EffectError> {
    if query.is_empty() {
        return Err(err("arg", "search: an empty query"));
    }
    let head = match g.commit("HEAD") {
        Some(h) => h,
        None => return Ok(Json::Arr(vec![])), // an empty repository
    };
    let mut results = vec![];
    // commit messages: only commits the context may read are read at all
    let list = g.out(&["rev-list", &format!("--max-count={SEARCH_COMMITS}"), "--end-of-options", &head])?;
    let shas: Vec<String> = String::from_utf8_lossy(&list).split_whitespace().filter(|s| is_hash(s))
        .map(String::from).collect();
    let allowed: Vec<String> = shas.into_iter().filter(|s| ctx.allows("content.read", "Commit", s)).collect();
    for chunk in allowed.chunks(200) {
        let mut args = vec!["show", "-s", "--format=%H%x00%B%x00", "--end-of-options"];
        args.extend(chunk.iter().map(|s| s.as_str()));
        eprintln!("read {}", chunk.join(" "));
        let o = g.out(&args)?;
        let fields: Vec<&[u8]> = o.split(|&b| b == 0).collect();
        for pair in fields.chunks(2) {
            if pair.len() < 2 {
                continue;
            }
            let sha = String::from_utf8_lossy(pair[0]).trim().to_string();
            let msg = String::from_utf8_lossy(pair[1]).to_string();
            if is_hash(&sha) && msg.contains(query) && results.len() < SEARCH_RESULTS {
                let title = msg.lines().next().unwrap_or("").to_string();
                results.push(Json::obj(&[("ref", Json::reference("Commit", &sha)), ("title", Json::Str(title))]));
            }
        }
    }
    // file contents at HEAD: a folder is listed only if the context may list it, a file read only if it may read it
    let root = g.entry(&head, "", "HEAD")?;
    let mut stack = vec![(String::new(), root.oid)];
    let mut files = 0usize;
    let mut batch: Option<Batch> = None; // one `git cat-file --batch` for every file the search reads
    let mut dirs_seen = 0usize;
    while let Some((path, oid)) = stack.pop() {
        if results.len() >= SEARCH_RESULTS || files >= SEARCH_FILES || dirs_seen >= SEARCH_FILES {
            break;
        }
        dirs_seen += 1;
        if !ctx.allows("tree.read", "Entry", &format!("{head}:{path}")) {
            continue;
        }
        eprintln!("list {head}:{path}");
        let mut subdirs = vec![];
        for (o, name) in g.tree(&oid)? {
            let full = if path.is_empty() { name } else { format!("{path}/{name}") };
            match o.cu_kind() {
                "dir" => subdirs.push((full, o.oid)),
                "file" => {
                    if files >= SEARCH_FILES || o.size.map_or(true, |s| s > SEARCH_FILE_MAX) {
                        continue;
                    }
                    let id = format!("{head}:{full}");
                    if !ctx.allows("content.read", "Entry", &id) {
                        continue;
                    }
                    files += 1;
                    eprintln!("open {id}");
                    if batch.is_none() {
                        batch = Some(Batch::new(g)?);
                    }
                    let data = batch.as_mut().unwrap().blob(&o.oid)?;
                    let text = String::from_utf8_lossy(&data);
                    for (i, line) in text.lines().enumerate() {
                        if line.contains(query) && results.len() < SEARCH_RESULTS {
                            let shown: String = line.trim().chars().take(200).collect();
                            results.push(Json::obj(&[("ref", Json::reference("Entry", &id)),
                                                     ("title", Json::Str(format!("{full}:{}: {shown}", i + 1)))]));
                        }
                    }
                }
                _ => {}
            }
        }
        stack.extend(subdirs.into_iter().rev()); // depth first, in name order
    }
    Ok(Json::Arr(results))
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
    let repo = std::env::args().nth(1).expect("usage: cu-git REPO");
    let repo = std::fs::canonicalize(&repo).expect("cu-git: no such repository").to_string_lossy().into_owned();
    let git = Arc::new(Git { repo }); // Arc: its canonicalizers run on the input thread (protocol v1)
    let mut p = Provider::new("org.lisse.coreutils.git", "git", "0.1");
    let g = git.clone();
    p.resource_type("Commit", Some(move |id: &str| g.canon_commit(id)));
    let g = git.clone();
    p.resource_type("Entry", Some(move |id: &str| g.canon_entry(id)));

    let g = git.clone();
    p.effect(
        Effect::new("list", "{of: Ref<Entry>}", "List<{ref: Any, name: Str, kind: Str}>").action("tree.read").readonly()
            .target("of").doc("A folder's entries, sorted by name."),
        move |_ctx, args| {
            let id = args.get("of")?.ref_id()?.to_string();
            let (c, p) = entry_id(&g, &id)?;
            let o = g.entry(&c, &p, &id)?;
            if o.kind != "tree" {
                return Err(err("failed", &format!("{id}: not a folder")));
            }
            eprintln!("list {id}");
            Ok(Out::Value(children(&g, &c, &p, &o.oid)?))
        },
    );
    let g = git.clone();
    p.effect(
        Effect::new("files", "{of: Ref<Commit>}", "List<{ref: Any, name: Str, kind: Str}>").action("tree.read").readonly()
            .target("of").doc("A commit's top-level files and folders (its root tree)."),
        move |_ctx, args| {
            let c = commit_id(args.get("of")?.ref_id()?)?;
            let o = g.entry(&c, "", &c)?;
            eprintln!("list {c}:");
            Ok(Out::Value(children(&g, &c, "", &o.oid)?))
        },
    );
    let g = git.clone();
    p.effect(
        Effect::new("stat", "{of: Ref<Entry>}", "{kind: Str, size: Known<Int>, modified: Known<Num>, name: Str}")
            .action("entry.read").readonly().target("of").doc("What an entry is. modified is unknown: git keeps no file times."),
        move |_ctx, args| {
            let id = args.get("of")?.ref_id()?.to_string();
            let (c, p) = entry_id(&g, &id)?;
            let o = g.entry(&c, &p, &id)?;
            let name = if p.is_empty() { c.clone() } else { p.rsplit('/').next().unwrap().to_string() };
            let size = match o.size {
                Some(s) => known(Json::Num(s as f64)),
                None => unknown(if o.kind == "tree" { "a folder" } else { "not a file" }),
            };
            Ok(Out::Value(Json::obj(&[("kind", Json::str(o.cu_kind())), ("size", size),
                                      ("modified", unknown("git records no time for a file, only for commits")),
                                      ("name", Json::Str(name))])))
        },
    );
    let g = git.clone();
    p.effect(
        Effect::new("commit_stat", "{of: Ref<Commit>}", "{kind: Str, size: Known<Int>, modified: Known<Num>, name: Str}")
            .action("entry.read").readonly().target("of").doc("A commit as a folder: modified is its committer time."),
        move |_ctx, args| {
            let c = commit_id(args.get("of")?.ref_id()?)?;
            g.need_commit(&c)?;
            let (ok, o) = g.run(&["show", "-s", "--format=%ct", "--end-of-options", &c])?;
            let t: f64 = String::from_utf8_lossy(&o).trim().parse()
                .map_err(|_| err("not_found", &format!("{c}: no such commit")))?;
            if !ok {
                return Err(err("not_found", &format!("{c}: no such commit")));
            }
            Ok(Out::Value(Json::obj(&[("kind", Json::str("dir")), ("size", unknown("a commit")),
                                      ("modified", known(Json::Num(t))), ("name", Json::Str(c))])))
        },
    );
    let g = git.clone();
    p.effect(
        Effect::new("open", "{of: Ref<Entry>}", "Any").action("content.read").readonly().target("of")
            .doc("A file's bytes, as a stream of Bytes chunks."),
        move |_ctx, args| {
            let id = args.get("of")?.ref_id()?.to_string();
            let (c, p) = entry_id(&g, &id)?;
            let o = g.entry(&c, &p, &id)?;
            match o.cu_kind() {
                "file" => {}
                "link" => return Err(err("failed", &format!("{id}: a symbolic link (not followed)"))),
                k => return Err(err("failed", &format!("{id}: not a file ({k})"))),
            }
            eprintln!("open {id}");
            blob_stream(&g, &o.oid, o.size.unwrap_or(0))
        },
    );
    let g = git.clone();
    p.effect(
        Effect::new("get", "{of: Ref<Entry>}", "Str").action("content.read").readonly().target("of")
            .doc("A small file's text (UTF-8, at most 1 MiB)."),
        move |_ctx, args| {
            let id = args.get("of")?.ref_id()?.to_string();
            let (c, p) = entry_id(&g, &id)?;
            let o = g.entry(&c, &p, &id)?;
            if o.cu_kind() != "file" {
                return Err(err("failed", &format!("{id}: not a file")));
            }
            if o.size.unwrap_or(0) > GET_MAX {
                return Err(err("failed", &format!("{id}: over {GET_MAX} bytes (open it as a stream)")));
            }
            eprintln!("open {id}");
            let data = g.out(&["cat-file", "blob", &o.oid])?;
            String::from_utf8(data).map(|t| Out::Value(Json::Str(t)))
                .map_err(|_| err("failed", &format!("{id}: not UTF-8 text")))
        },
    );
    let g = git.clone();
    p.effect(
        Effect::new("show", "{of: Ref<Commit>}",
                    "{author: Str, time: Num, message: Str, parents: List<Ref<Commit>>}")
            .action("content.read").readonly().target("of").doc("A commit's author, committer time, message and parents."),
        move |_ctx, args| {
            let c = commit_id(args.get("of")?.ref_id()?)?;
            g.need_commit(&c)?;
            let (ok, o) = g.run(&["show", "-s", "--format=%an%x00%ct%x00%P%x00%B", "--end-of-options", &c])?;
            if !ok {
                return Err(err("not_found", &format!("{c}: no such commit")));
            }
            eprintln!("read {c}");
            let s = String::from_utf8_lossy(&o).to_string();
            let f: Vec<&str> = s.splitn(4, '\0').collect();
            if f.len() < 4 {
                return Err(err("failed", "git show: unexpected output"));
            }
            let parents = f[2].split_whitespace().filter(|p| is_hash(p)).map(|p| Json::reference("Commit", p));
            Ok(Out::Value(Json::obj(&[("author", Json::str(f[0])),
                                      ("time", Json::Num(f[1].trim().parse().unwrap_or(0.0))),
                                      ("parents", Json::Arr(parents.collect())),
                                      ("message", Json::str(f[3].trim_end()))])))
        },
    );
    let g = git.clone();
    p.effect(
        Effect::new("log", "{of: Ref<Commit>, n: Int}", "List<{ref: Ref<Commit>, title: Str}>").action("content.read").readonly()
            .target("of").doc("A commit and its ancestors, newest first: only those the context may read (each \
                               ancestor is asked about before its title is read)."),
        move |ctx, args| {
            let c = commit_id(args.get("of")?.ref_id()?)?;
            let n = match args.get("n")? {
                Json::Num(n) if *n >= 0.0 => (*n as usize).min(LOG_MAX),
                _ => return Err(err("arg", "n is a non-negative Int")),
            };
            g.need_commit(&c)?;
            let list = g.out(&["rev-list", "--end-of-options", &c])?;
            let mut shas = vec![];
            for s in String::from_utf8_lossy(&list).split_whitespace() {
                if shas.len() >= n {
                    break;
                }
                if is_hash(s) && ctx.allows("content.read", "Commit", s) {
                    shas.push(s.to_string());
                }
            }
            if shas.is_empty() {
                return Ok(Out::Value(Json::Arr(vec![])));
            }
            let mut a = vec!["show", "-s", "--format=%H%x00%s%x00", "--end-of-options"];
            a.extend(shas.iter().map(|s| s.as_str()));
            eprintln!("read {}", shas.join(" "));
            let o = g.out(&a)?;
            let fields: Vec<String> = o.split(|&b| b == 0).map(|f| String::from_utf8_lossy(f).trim().to_string()).collect();
            let out = fields.chunks(2).filter(|p| p.len() == 2 && is_hash(&p[0])).map(|p| {
                Json::obj(&[("ref", Json::reference("Commit", &p[0])), ("title", Json::Str(p[1].clone()))])
            });
            Ok(Out::Value(Json::Arr(out.collect())))
        },
    );
    let g = git.clone();
    p.effect(
        Effect::new("search", "{query: Str}", "List<{ref: Any, title: Str}>").action("search").readonly().domain()
            .doc("Commit messages (the newest 1000 from HEAD) and HEAD's files containing the query (plain text, \
                  case-sensitive), among those this context may read: nothing else is read."),
        move |ctx, args| {
            let q = args.get("query")?.as_str()?.to_string();
            Ok(Out::Value(search(&g, ctx, &q)?))
        },
    );

    p.implements("Entry", "cu.tree:Listable", &[("list", "list")]);
    p.implements("Entry", "cu.entry:Stat", &[("stat", "stat")]);
    p.implements("Entry", "cu.content:Openable", &[("open", "open")]);
    p.implements("Entry", "std.content:Readable", &[("get", "get")]);
    p.implements("Commit", "cu.tree:Listable", &[("list", "files")]);
    p.implements("Commit", "cu.entry:Stat", &[("stat", "commit_stat")]);
    p.implements("Commit", "std.search:Searchable", &[("search", "search")]);
    p.serve();
}
