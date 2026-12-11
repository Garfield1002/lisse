//! A notes provider: the files of one directory as `Note` resources. Run by a Lisse host as a process:
//! `notes DIR`. Every note it opens is logged on stderr ("open NAME"), so a host can check which resources were
//! actually touched.

use lisse_provider::{Effect, EffectError, Item, Json, Out, Provider, Sink};
use std::fs;
use std::io::Write;
use std::path::PathBuf;

/// A note being written: into a hidden temporary file, renamed in place when the program closes the stream (so a
/// reader never sees half a note), removed if it is abandoned.
struct NoteWriter {
    tmp: PathBuf,
    dest: PathBuf,
    file: fs::File,
}

impl Sink for NoteWriter {
    fn write(&mut self, item: Item) -> Result<(), EffectError> {
        let data = match item {
            Item::Bytes(b) => b,
            Item::Value(Json::Str(s)) => s.into_bytes(),
            Item::Value(_) => return Err(EffectError::new("type", "a note is written as Bytes or Str")),
        };
        self.file.write_all(&data).map_err(|e| EffectError::new("failed", &e.to_string()))
    }
    fn finish(self: Box<Self>) -> Result<(), EffectError> {
        let r = self.file.sync_all().and_then(|_| fs::rename(&self.tmp, &self.dest));
        r.map_err(|e| {
            let _ = fs::remove_file(&self.tmp);
            EffectError::new("failed", &format!("the note wasn't saved: {e}"))
        })
    }
    fn abort(self: Box<Self>) {
        let _ = fs::remove_file(&self.tmp);
    }
}

fn valid(name: &str) -> Option<String> {
    let ok = !name.is_empty() && name.len() <= 200 && !name.starts_with('.')
        && name.chars().all(|c| c.is_alphanumeric() || c == '-' || c == '_' || c == '.');
    if ok { Some(name.to_string()) } else { None }
}

fn main() {
    let dir: PathBuf = std::env::args().nth(1).expect("usage: notes DIR").into();
    let mut p = Provider::new("org.example.notes", "notes", "1.0");
    p.resource_type("Note", Some(valid));

    let d = dir.clone();
    p.effect(
        Effect::new("read", "{of: Ref<Note>}", "Str").action("content.read").target("of").doc("A note's text."),
        move |_ctx, args| {
            let name = args.get("of")?.ref_id()?;
            let name = valid(name).ok_or_else(|| EffectError::new("arg", "not a note name"))?;
            eprintln!("open {name}");
            fs::read_to_string(d.join(&name))
                .map(|t| Out::Value(Json::Str(t)))
                .map_err(|_| EffectError::new("not_found", &format!("no note {name}")))
        },
    );

    let d = dir.clone();
    p.effect(
        Effect::new("search", "{query: Str}", "List<{ref: Any, title: Str}>").action("search").domain()
            .doc("Notes containing the query, among those this context may read."),
        move |ctx, args| {
            let q = args.get("query")?.as_str()?.to_string();
            let mut names: Vec<String> = fs::read_dir(&d)
                .map_err(|e| EffectError::new("failed", &e.to_string()))?
                .filter_map(|e| e.ok()?.file_name().into_string().ok())
                .filter_map(|n| valid(&n))
                .collect();
            names.sort();
            let mut out = vec![];
            let ok = ctx.allows_each("content.read", "Note", &names); // one exchange for all of them
            for (n, ok) in names.into_iter().zip(ok) {
                if !ok {
                    continue; // the restricted domain: never opened, never counted
                }
                eprintln!("open {n}");
                let text = fs::read_to_string(d.join(&n)).unwrap_or_default();
                if text.contains(&q) {
                    out.push(Json::obj(&[("ref", Json::reference("Note", &n)), ("title", Json::Str(n.clone()))]));
                }
            }
            Ok(Out::Value(Json::Arr(out)))
        },
    );

    let d = dir.clone();
    p.effect(
        Effect::new("open", "{of: Ref<Note>, chunk: Int}", "Any").action("content.read").target("of")
            .doc("A note's bytes, as a stream of chunks."),
        move |_ctx, args| {
            let name = valid(args.get("of")?.ref_id()?).ok_or_else(|| EffectError::new("arg", "not a note"))?;
            let chunk = match args.get("chunk")? {
                Json::Num(n) if *n >= 1.0 => *n as usize,
                _ => return Err(EffectError::new("arg", "chunk is a positive Int")),
            };
            eprintln!("open {name}");
            let data = fs::read(d.join(&name)).map_err(|_| EffectError::new("not_found", "no such note"))?;
            let chunks: Vec<Vec<u8>> = data.chunks(chunk).map(|c| c.to_vec()).collect();
            Ok(Out::Stream(Box::new(chunks.into_iter().map(Item::Bytes))))
        },
    );

    let d = dir.clone();
    p.effect(
        Effect::new("create", "{of: Ref<Note>}", "Any").action("content.write").target("of")
            .doc("Replace a note's content (or create it) from a stream of Bytes or Str: saved when it is closed."),
        move |_ctx, args| {
            let name = valid(args.get("of")?.ref_id()?).ok_or_else(|| EffectError::new("arg", "not a note"))?;
            let tmp = d.join(format!(".{name}.tmp"));
            let file = fs::File::create(&tmp).map_err(|e| EffectError::new("failed", &e.to_string()))?;
            eprintln!("create {name}");
            Ok(Out::Writer(Box::new(NoteWriter { tmp, dest: d.join(&name), file })))
        },
    );

    p.implements("Note", "std.content:Readable", &[("get", "read")]);
    p.implements("Note", "std.search:Searchable", &[("search", "search")]);
    p.serve();
}
