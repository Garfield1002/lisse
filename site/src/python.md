title: Python — Lisse
# Lisse in Python

<p class="lead">The Python API in one place: evaluating, providers, running and sending programs. New to Lisse?
Start with the <a href="tour.html">tour</a> and the <a href="providers.html">guides</a>.</p>

Standard library only; tested with Python 3.13.

```sh
pip install git+https://github.com/Garfield1002/lisse
```

Or copy the `lisse/` folder into your project.

## Evaluate

```python run
import lisse

rt = lisse.Runtime()
total = rt.run("items => items |> map(_.price * _.qty) |> sum")      # a Lisse function, as a value
print(rt.call(total, [{"price": 2.5, "qty": 4}, {"price": 1, "qty": 3}]))   # -> 13
print(rt.run("rate * 100", values={"rate": 0.2}))                       # -> 20
print(lisse.show(rt.run("{a: [1, some(2)], b: #done}")))               # -> {a: [1, some(2)], b: #done}
```

- `rt.run(source, values=None)` parses and evaluates. `values` adds names the program can use.
- `rt.parse(source)` gives the canonical AST (plain JSON data); `rt.evaluate(ast, values=None)` evaluates one.
- `rt.call(fn, *args)` calls a Lisse function value.
- `lisse.show(value)` writes a value as Lisse source.

### Values

| Lisse | Python |
|---|---|
| `null`, `true`, numbers, strings | `None`, `True`, `int` / `float`, `str` |
| lists, records | `list`, `dict` |
| `#t`, `#t(v)`, `some(v)`, `none`, `ok(v)`, ... | `lisse.values.Tagged` (`.tag`, `.value`) |
| `ref(type, id)` | `lisse.RefValue` (`.type`, `.ref`) |
| bytes | `lisse.Bytes` |
| functions, types, extensions | opaque values: pass them back to `rt.call`, `rt.execute`, ... |

Values you pass in are checked and copied; values you get out are yours.

### Errors

```python run
import lisse

rt = lisse.Runtime()
try:
    rt.run("1 +")
except lisse.ParseError as e:
    print(e.line, e.col, e.message)            # -> 1 4 unexpected end of input
try:
    rt.run("check(-1, refine(Int, n => n >= 0))")
except lisse.Fault as f:
    print(f.code)                              # -> contract
```

A `lisse.Fault` has a `code` (`div_zero`, `contract`, `denied`, `cancelled`, ...) and a `message`.

### Limits

Lisse has no built-in step limit. Pass `poll` to stop long computations: it's called regularly and may raise
`lisse.Fault("cancelled", ...)`. `execute(..., max_effects=n)` caps the number of operations one execution calls.

```python
deadline = time.monotonic() + 2

def poll():
    if time.monotonic() > deadline:
        raise lisse.Fault("cancelled", "took too long")

rt = lisse.Runtime(poll=poll)
```

## Modules

A module is a file of `let` declarations; programs use it by name.

```python run
import lisse

rt = lisse.Runtime(modules=lisse.DictLoader({"pricing": "let vat = 0.2; let gross = n => n * (1 + vat);"}))
print(rt.run("pricing.gross(100)"))           # -> 120
```

`lisse.DirectoryLoader(path)` reads `name.lis` files (`a.b` is `a/b.lis`). Modules are pure: loading one never
performs an effect.

## Providers

A provider groups your operations under a namespace.

```python
app = lisse.Provider("org.example.notes", namespace="notes")
app.resource_type("Note", canonicalize=lambda id: id.strip().lower())

@app.effect(input="{of: Ref<Note>}", output="Str",
            authorization={"action": "notes.read", "target": "of"})
def read(ctx, of):                 # ctx: the trusted execution context; of: a lisse.RefValue
    return load(of.ref)

@app.effect(input="{query: Str}", output="List<Ref<Note>>",
            authorization={"action": "notes.read"}, domain=True)
def search(ctx, query):            # a domain operation: open only what ctx.allows
    return [lisse.RefValue("Note", i) for i in all_ids()
            if ctx.allows("notes.read", lisse.RefValue("Note", i)) and query in load(i)]

app.implements("Note", "std.content:Readable", {"get": "read"})
```

- `@app.effect(name=None, input="{}", output="Any", authorization=None, domain=False, doc="")`: an operation.
  Lisse calls it with one record, `notes.read({of: r})`; your handler gets the fields as keyword arguments. Types
  are Lisse type source text. `authorization` names the action and the argument holding the target resource. A
  handler may be `async`.
- `@app.pure(name=None, input="{}", output="Any")`: a pure function, run during evaluation, no context. It is
  called with positional arguments, in the order of its input's fields: `math.fib(30)`.
- `app.resource_type(name, canonicalize=None)`: a resource type this provider owns. `canonicalize(id)` returns the
  one true id (`"HEAD"` → the commit's hash) or raises to refuse it. It runs **before** the policy decides, so
  clients the policy refuses can trigger it: keep it cheap and free of side effects (no writes, no paid or logged
  calls).
- `app.implements(resource_type, interface, {interface_op: your_op})`: works for types you don't own too.
- To fail, raise `lisse.Fault("not_found", "no note 42")`. Any other exception becomes the fault `failed`.
- Streams: return a `lisse.Reader` or `lisse.Writer` subclass (`read()` returns an item or `lisse.END`; a writer
  commits in `close()`, and `abort()` is called instead when the execution ends without closing it), or a
  `lisse.RetainedLog().reader(...)`. Watches: return a `lisse.Cell` and `publish` new values to it.

## Running programs

```python
rt = lisse.Runtime()
rt.register(app)                                         # administrative: trusted code only
ctx = rt.create_context("alice", policy, approve=None)   # policy: Lisse source, a Lisse function or a callable
m = rt.run(source)                                       # an Extension; nothing done yet
rt.inspect(m)                                            # {"known": [...], "dynamic": bool}
result = rt.execute(m, context=ctx, max_effects=1000)    # or: await rt.execute_async(m, context=ctx)
ctx.set_policy(new_policy)                               # revoke: applies from the next call
```

`execute_async` is needed for `async` handlers and for the `async`, `watch` and `stream` operations that wait.
`approve(request)` is called when a program reaches `extension.sudo`; return `True` to allow its `ask` calls.

## Sending programs

A program is data. `rt.parse(source)` gives its canonical JSON AST, which can be sent anywhere and evaluated with
`rt.evaluate_program({"lisse": 1, "expr": ast})`. Any value, functions and Extensions included, encodes to JSON
with `rt.encode(value)` and back with `rt.decode(data)`. Encoded data carries no authority: the receiver's
context decides.

```python run
import lisse

rt = lisse.Runtime()
data = rt.encode(rt.run("x => x + 1"))
print(rt.call(rt.decode(data), 41))           # -> 42
```

## Providers in other processes

A provider can run as its own process and talk to the host over a small JSON protocol on stdin/stdout
([docs/PROTOCOL.md](../docs/PROTOCOL.md)). In the provider process:

```python
from lisse.sdk import serve
serve(app)                                     # until stdin closes
```

In the host:

```python
from lisse.sdk import ProcessProvider
rt.register(ProcessProvider(["python3", "mail_provider.py"]))
```

Under `execute_async` the host's exchanges with the process run off the event loop, and a task that is cancelled
(`async.timeout`) cancels its request: a handler that waits checks `ctx.cancelled`. One request runs at a time per
process. The [Rust SDK](rust.md) speaks the same protocol.

## Reference

| call | does |
|---|---|
| `lisse.Runtime(host=None, poll=None, modules=None)` | a runtime |
| `rt.parse(src)`, `rt.evaluate(ast, values)`, `rt.run(src, values)` | parse, evaluate, both |
| `rt.evaluate_program(envelope, values)` | evaluate `{"lisse": 1, "expr": ast}` |
| `rt.call(fn, *args)` | call a Lisse function |
| `rt.encode(v)`, `rt.decode(data)` | portable JSON form of any value |
| `rt.register(provider)`, `rt.prefer(interface, type, provider_id)` | install providers, choose between them |
| `rt.create_context(principal, policy, approve=None)` | an execution context |
| `rt.inspect(m)`, `rt.execute(m, context, max_effects)`, `rt.execute_async(...)` | look at, run an Extension |
| `lisse.show(v)` | a value as Lisse source text |
| `lisse.Provider(id, namespace)` | `.effect`, `.pure`, `.resource_type`, `.implements` |
| `lisse.DictLoader`, `lisse.DirectoryLoader` | module loaders |
| `lisse.Fault(code, message)`, `lisse.ParseError` | errors |

The full rules: [spec/embedding.md](../spec/embedding.md) and [spec/extension.md](../spec/extension.md).
