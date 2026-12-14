title: Rust — Lisse
# Rust providers

A Rust library can expose operations to Lisse without a Lisse interpreter in Rust. The provider runs as its own
process and talks to a Lisse host (Python today) over a small protocol on stdin and stdout: JSON lines for calls,
binary frames for bulk data ([docs/PROTOCOL.md](../docs/PROTOCOL.md)). The SDK uses the Rust standard library
only.

## Install

In your `Cargo.toml`:

```toml
[dependencies]
lisse-provider = { git = "https://github.com/Garfield1002/lisse" }
```

## A provider

```rust
use lisse_provider::{Effect, EffectError, Json, Out, Provider};

fn main() {
    let mut p = Provider::new("org.example.notes", "notes", "1.0");
    // a note id is a plain name: anything else (`../x`, `./x`, `a/b`) is refused, so the policy decides on the
    // very file the handler opens
    p.resource_type("Note", Some(|id: &str| {
        let plain = !id.is_empty() && id.chars().all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_');
        if plain { Some(id.to_lowercase()) } else { None }
    }));

    p.effect(
        Effect::new("read", "{of: Ref<Note>}", "Str").action("notes.read").target("of"),
        |_ctx, args| {
            let id = args.get("of")?.ref_id()?;
            std::fs::read_to_string(format!("notes/{id}.txt"))
                .map(|text| Out::Value(Json::Str(text)))
                .map_err(|_| EffectError::new("not_found", &format!("no note {id}")))
        },
    );

    p.implements("Note", "std.content:Readable", &[("get", "read")]);
    p.serve();                          // answer the host until stdin closes
}
```

- `Provider::new(id, namespace, version)`.
- `Effect::new(name, input, output)` with Lisse types as text (the host checks them), then `.action(a)`,
  `.target(arg)` for the argument naming the resource, `.domain()` for an operation over everything available,
  and `.doc(text)`.
- A handler gets a context and the arguments as `Json`, and returns `Out::Value(json)`, `Out::Bytes(bytes)`,
  `Out::Stream(iterator)` (items made only when the host reads them), `Out::Reader(iterator)` (the same, for
  reads that can fail: an `Err` item is that read's fault, never a silent end) or `Out::Writer(sink)`, or an
  `EffectError(code, message)`. `Json::as_i64`, `as_bool` and `Json::tagged("known", Some(v))` help with
  arguments and results.
- A writer is a `Sink`: `write(item)` gets each item the program writes (`Item::Bytes` for binary data, sent as
  raw byte frames), `finish()` runs when the program closes the stream and can fail (the program sees the close
  fail: use it to commit, e.g. rename a temporary file in place), and `abort()` when it is abandoned instead (a
  failed write, or the host gone). After a failed write the SDK aborts the sink and never finishes it.
  `sdk/rust/examples/notes.rs` has one (`notes.create`).
- In a domain operation, ask before touching each resource: `ctx.allows("notes.read", "Note", id)`. The host's
  policy answers; your code never sees what it may not. `ctx.allows_each(action, type, &ids)` asks about many in
  one exchange (a walk asking for a whole folder's entries), and `allows` takes `&self`, so several closures of one
  handler can ask.
- `args.get("of")?` for a required field, `args.opt("depth")` for an optional one (`{depth?: Int}`).
- `resource_type(name, canonicalize)`: `canonicalize(id)` returns the canonical id, or `None` to refuse it. It runs
  before the policy decides, even for calls the policy will refuse: keep it cheap and free of side effects. It must be
  `Send`, because the host may ask for it at any time and it is answered on the thread that reads the input.
- `implements(type, interface, &[(interface_op, your_op)])`.
- The host can cancel a request (a timeout in the program). A handler that waits checks `ctx.cancelled()` and
  returns early; a stream's iterator that waits keeps `ctx.cancel_token()` and checks `is_cancelled()` (it sees the
  cancel of the read being served). A panic in your code fails that request, not the provider.

## Composition (protocol version 1)

A handler can use the host the way a Lisse program does. Every call is made for the request being served, and the
host decides it under that request's authority:

```rust
p.effect_concurrent(Effect::new("count", "{of: Ref<Any>}", "Int").action("content.read").target("of"),
    |ctx, args| {
        let of = args.get("of")?.to_ref()?;                       // any reference, ids may be structured
        let opened = ctx.open_interface("cu.content:Openable", "open", &of, Json::Null, &Authority::Caller)?;
        let h = match opened {
            Item::Value(v) => HostStream::from_json(&v)?,          // a live stream of the host's
            Item::Bytes(_) => return Err(EffectError::new("type", "not a stream")),
        };
        let mut n = 0;
        while let Some(item) = ctx.read(&h)? {
            if let Item::Bytes(b) = item { n += b.len() }
        }
        Ok(Out::Value(Json::Num(n as f64)))
    });
```

- `ctx.invoke("ns.op", args, &Authority::Caller)` calls any operation. `Authority::Provider` uses the provider's
  own grant, and `Authority::Restrict {..}` narrows the caller's authority. `ctx.resolve(interface, &r)` with
  `invoke_bound`, or `open_interface` in one step, reaches a resource through its interface, whatever provider
  serves it. Also available: `ctx.discover`, `ctx.convert(&r, "Type")`, and
  `ctx.allows_ref(action, &r, &via, &authority)` for a secondary access.
- Streams and watches passed in arguments are `HostStream` and `HostWatch`. Use them with `ctx.read`, `write`
  (bytes travel as raw frames), `close`, `abort`, `pipe(&src, &sink)` (a copy on the host's side),
  `snapshot` and `next`. A handler can return one it was given: `Out::Value(h.to_json())`.
- `Out::Source(Box::new(move |ctx| ...))` is a stream whose every read receives the context of that read, so it
  can read a host stream lazily. `Out::Cell(ctx.cell(), first)` returns a live value (a Watch). Its `Cell` publishes
  new values from any thread until the host unwatches it.
- `ResourceType::new(name).canonicalize(..).parent(..).runtime(release).identity(..)` declares structured ids, a
  hierarchy, runtime resources and an identity guarantee. `p.conversion(to, source)` declares a conversion.
- `p.concurrent()` serves requests on a thread each, so a nested call back into the provider is served while its
  caller waits. Its operations are then registered with `effect_concurrent` (`Fn + Send + Sync`). A provider
  without it serves one request at a time with `FnMut` handlers, as before, and still makes every call above.

[`sdk/rust/examples/compose.rs`](../sdk/rust/examples/compose.rs) is a complete composing provider.
[docs/PROTOCOL.md](../docs/PROTOCOL.md) ("Rust SDK") lists the whole API.

## Use it from a host

```python
import lisse
from lisse.sdk import ProcessProvider

rt = lisse.Runtime()
rt.register(ProcessProvider(["./target/release/notes-provider"]))
ctx = rt.create_context("alice", "auth.allow_all")
print(rt.execute(rt.run('notes.read({of: ref("Note", "ideas")})'), context=ctx))
```

To the host, and to programs, a Rust provider is the same as one written in Python: same namespaces, same types,
same policies, same interfaces. The repository's
[`sdk/rust/examples/notes.rs`](../sdk/rust/examples/notes.rs) is a complete provider (reading, a domain search, and
a byte stream), and `examples/demo` runs it next to Python providers.

## Limits

- Without `p.concurrent()`, a provider process serves one request at a time: a second request waits for the first
  (or for its cancel), and a nested call back into the provider is refused.
- The composition calls need a host that speaks protocol version 1.
- The JavaScript runtime doesn't speak the protocol yet: Rust providers need a Python host for now.
