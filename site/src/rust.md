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
    p.resource_type("Note", Some(|id: &str| if id.is_empty() { None } else { Some(id.to_lowercase()) }));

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
  before the policy decides, even for calls the policy will refuse: keep it cheap and free of side effects.
- `implements(type, interface, &[(interface_op, your_op)])`.
- The host can cancel a request (a timeout in the program). A handler that waits checks `ctx.cancelled()` and
  returns early; a stream's iterator that waits keeps `ctx.cancel_token()` and checks `is_cancelled()` (it sees the
  cancel of the read being served). A panic in your code fails that request, not the provider.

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

- One request at a time per provider process: a second request waits for the first (or for its cancel).
- The JavaScript runtime doesn't speak the protocol yet: Rust providers need a Python host for now.
