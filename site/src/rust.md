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
- A handler gets a context and the arguments as `Json`, and returns `Out::Value(json)`, `Out::Bytes(bytes)` or
  `Out::Stream(iterator)` (items made only when the host reads them), or an `EffectError(code, message)`.
- In a domain operation, ask before touching each resource: `ctx.allows("notes.read", "Note", id)`. The host's
  policy answers; your code never sees what it may not.
- `resource_type(name, canonicalize)`: `canonicalize(id)` returns the canonical id, or `None` to refuse it. It runs
  before the policy decides, even for calls the policy will refuse: keep it cheap and free of side effects.
- `implements(type, interface, &[(interface_op, your_op)])`.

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

- No cancellation in the protocol yet, and one request at a time per provider process.
- The JavaScript runtime doesn't speak the protocol yet: Rust providers need a Python host for now.
