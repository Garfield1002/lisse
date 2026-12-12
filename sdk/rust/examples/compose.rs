//! A composing provider (protocol version 1): it reaches other providers' resources through their interfaces, via
//! the host, never directly. Run by a Lisse host as a process: `compose`.
//!
//! * `shout.open({of})`: any resource that implements `cu.content:Openable` (a file, an archive member, an http
//!   url...), its bytes upper-cased. The host stream is opened at once (decided now, under the caller's authority)
//!   and read lazily: each read of the result reads the host stream during that read's request (`Out::Source`).
//! * `shout.count({of})`: the number of bytes of any Openable (read here, to the end).
//! * `shout.copy({source, sink})`: two host streams the program passed, copied on the host's side (`pipe`): the
//!   bytes never cross this process.
//! * `shout.first({of})`: the first stream of `of` if it is a stream, returned as is (the caller gets that stream).
//! * `shout.clock({})`: a live value (a Watch for the program) published every second until the host unwatches it.
//!
//! It is concurrent: requests are served on a thread each, so a nested call back into it is served while its
//! caller waits.

use lisse_provider::{Authority, Ctx, Effect, EffectError, HostStream, Item, Json, Out, Provider, Ref};

/// `of` opened through its `cu.content:Openable` implementation (whatever provider serves it): a host stream.
fn open(ctx: &Ctx, args: &Json) -> Result<HostStream, EffectError> {
    let of = args.get("of")?.to_ref()?;
    match ctx.open_interface("cu.content:Openable", "open", &of, Json::Null, &Authority::Caller)? {
        Item::Value(v) => HostStream::from_json(&v),
        Item::Bytes(_) => Err(EffectError::new("type", "open gave Bytes, not a stream")),
    }
}

fn main() {
    let mut p = Provider::new("org.example.shout", "shout", "1.0");
    p.concurrent();

    p.effect_concurrent(
        Effect::new("open", "{of: Ref<Any>}", "Any").action("content.read").target("of")
            .doc("Any Openable's bytes, upper-cased, read on demand."),
        |ctx, args| {
            let h = open(ctx, args)?;
            Ok(Out::Source(Box::new(move |ctx: &Ctx| {
                // `ctx` is the read being served: the host decides this read of `h` for it
                Ok(match ctx.read(&h)? {
                    Some(Item::Bytes(b)) => Some(Item::Bytes(b.to_ascii_uppercase())),
                    Some(Item::Value(Json::Str(s))) => Some(Item::Value(Json::Str(s.to_uppercase()))),
                    other => other,
                })
            })))
        },
    );

    p.effect_concurrent(
        Effect::new("count", "{of: Ref<Any>}", "Int").action("content.read").target("of")
            .doc("The number of bytes of any Openable."),
        |ctx, args| {
            let h = open(ctx, args)?;
            let mut n = 0usize;
            while let Some(item) = ctx.read(&h)? {
                if ctx.cancelled() {
                    let _ = ctx.close(&h);
                    return Err(EffectError::new("cancelled", "stopped"));
                }
                n += match item {
                    Item::Bytes(b) => b.len(),
                    Item::Value(Json::Str(s)) => s.len(),
                    Item::Value(_) => 0,
                };
            }
            Ok(Out::Value(Json::Num(n as f64)))
        },
    );

    p.effect_concurrent(
        Effect::new("copy", "{source: Any, sink: Any}", "Int").action("shout.copy")
            .doc("Copy a stream into a writer on the host's side; the count copied."),
        |ctx, args| {
            let source = HostStream::from_json(args.get("source")?)?;
            let sink = HostStream::from_json(args.get("sink")?)?;
            let n = ctx.pipe(&source, &sink)?;
            ctx.close(&sink)?; // the writer's commit
            Ok(Out::Value(Json::Num(n as f64)))
        },
    );

    p.effect_concurrent(
        Effect::new("first", "{of: Any}", "Any").action("shout.first").doc("A stream passed in, returned as is."),
        |_, args| Ok(Out::Value(HostStream::from_json(args.get("of")?)?.to_json())),
    );

    p.effect_concurrent(
        Effect::new("clock", "{}", "Any").action("shout.clock").doc("Seconds since it was asked, as a Watch."),
        |ctx, _| {
            let cell = ctx.cell();
            let c = cell.clone();
            std::thread::spawn(move || {
                let mut n = 0;
                loop {
                    std::thread::sleep(std::time::Duration::from_secs(1));
                    n += 1;
                    if !c.publish(Json::Num(n as f64)) {
                        return; // unwatched
                    }
                }
            });
            Ok(Out::Cell(cell, Json::Num(0.0)))
        },
    );

    // the domain restricts itself: a secondary access is asked with `via`
    p.effect_concurrent(
        Effect::new("readable", "{of: Ref<Any>, also: Ref<Any>}", "Bool").action("shout.readable").target("of")
            .doc("Whether `also` may be read, reached through `of` (a secondary access)."),
        |ctx, args| {
            let of: Ref = args.get("of")?.to_ref()?;
            let also: Ref = args.get("also")?.to_ref()?;
            Ok(Out::Value(Json::Bool(ctx.allows_ref("content.read", &also, &[of], &Authority::Caller))))
        },
    );

    p.serve();
}
