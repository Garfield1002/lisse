title: Expose your operations — Lisse
# Expose your operations

<p class="lead">A <strong>provider</strong> is how your application offers operations to Lisse programs. This
guide builds one in Python, step by step.</p>

The same ideas apply in [JavaScript](javascript.md) and [Rust](rust.md); only the syntax changes.

## The smallest provider

```python run
import lisse

notes = {"a": "Q3 budget", "b": "Pizza dough"}

app = lisse.Provider("org.example.notes", namespace="notes")

@app.effect(input="{id: Str}", output="Str")
def read(ctx, id):
    return notes[id]

rt = lisse.Runtime()
rt.register(app)
anyone = rt.create_context("anyone", "auth.allow_all")

print(rt.execute(rt.run('notes.read({id: "a"})'), context=anyone))     # -> Q3 budget
```

Three things happened:

1. `lisse.Provider(id, namespace)` made a provider. Its operations appear to programs under the namespace, as
   `notes.read`.
2. `@app.effect` declared an operation with Lisse types for its input and output. A program calls it with one
   record, `notes.read({id: "a"})`, and your function receives the fields as keyword arguments. The host checks
   both types on every call.
3. The host registered the provider, made a context for a client, and ran a program in it. `rt.run` built the
   plan; `rt.execute` carried it out.

The policy `auth.allow_all` lets everything through. The rest of this guide gives the policy something to decide
on.

## Say what each operation does

A policy decides on a **request**. To make useful decisions it needs to know what kind of thing an operation does
(its **action**) and to what (its **resources**). You declare both:

```python run
import lisse

notes = {"a": "Q3 budget", "b": "Pizza dough"}
app = lisse.Provider("org.example.notes", namespace="notes")
app.resource_type("Note")                       # this provider's resources are Notes

@app.effect(input="{of: Ref<Note>}", output="Str", authorization={"action": "read", "target": "of"})
def read(ctx, of):
    return notes[of.ref]

@app.effect(input="{of: Ref<Note>, text: Str}", output="Null", authorization={"action": "write", "target": "of"})
def write(ctx, of, text):
    notes[of.ref] = text

rt = lisse.Runtime()
rt.register(app)
reader = rt.create_context("bob", 'r => if r.action == "read" then auth.allow else auth.deny')

print(rt.execute(rt.run('notes.read({of: ref("Note", "a")})'), context=reader))     # -> Q3 budget
try:
    rt.execute(rt.run('notes.write({of: ref("Note", "a"), text: "gone"})'), context=reader)
except lisse.Fault as f:
    print(f.code, "/", notes["a"])                                                 # -> denied / Q3 budget
```

- `app.resource_type("Note")` declares a kind of resource this provider owns. Programs name one with
  `ref("Note", "a")`, and your handler receives a `lisse.RefValue` (`.type`, `.ref`).
- `authorization={"action": "write", "target": "of"}` says that this operation writes, and that the resource it
  writes is the argument `of`. The policy sees `action: "write"` and `resources: [ref("Note", "a")]`.
- The write was refused **before** `write` ran: the note is unchanged.

Name actions however suits your policies. Plain verbs (`read`, `write`) let one policy cover many providers;
qualified names (`notes.read`) let it single one out. The request also carries the provider id and the full
operation name, so a policy can always be precise. See [deciding what runs](policies.md).

## Operations over everything: domains

A search looks at many resources, none of them named in its arguments. Declare it as a **domain** operation, and
ask the host about each resource **before** opening it:

```python
@app.effect(input="{query: Str}", output="List<Ref<Note>>", authorization={"action": "read"}, domain=True)
def search(ctx, query):
    return [lisse.RefValue("Note", i) for i in notes
            if ctx.allows("read", lisse.RefValue("Note", i)) and query in notes[i]]
```

`ctx.allows(action, ref)` asks the client's policy. A note the client may not read is skipped before it is
opened, so it can't show up in the results, in a count or in the ranking. The [tour](tour.md#5-the-host-decides-every-step)
shows this from the client's side.

## Canonical references

A reference is just data, and anyone can write one, including tricky ones like
`ref("File", "/public/../private")`. Give the resource type a **canonicalizer**, and the policy always sees the one
true id:

```python
app.resource_type("File", canonicalize=lambda path: posixpath.normpath("/" + path.lstrip("/")))
```

(`lstrip` matters: POSIX `normpath` keeps a leading `//`, so `normpath("/" + "/private")` is `"//private"`, an id the
policy wouldn't recognise as `/private`.)

The canonicalizer runs before the policy decides, even for calls the policy then refuses. Keep it cheap and free
of side effects, and raise to reject an id outright.

## Failing

Raise `lisse.Fault(code, message)` to fail an operation with a meaningful code:

```python
@app.effect(input="{of: Ref<Note>}", output="Str", authorization={"action": "read", "target": "of"})
def read(ctx, of):
    if of.ref not in notes:
        raise lisse.Fault("not_found", f"no note {of.ref}")
    return notes[of.ref]
```

Any other exception becomes the fault `failed`, and its text stays on the host. A program can catch a failure with
`attempt`.

## Join an interface

If your operations fit an interface someone else defined, say so, and generic code will find your provider:

```python
app.implements("Note", "tags:Taggable", {"find": "find", "add": "tag"})
```

This maps the interface's operations (`find`, `add`) to yours (`find`, `tag`) for your `Note` resources.
[Write generic code](interfaces.md) explains interfaces from both sides.

## Pure helpers

`@app.pure` adds a function with no effects. It runs while the program is evaluated, with no policy involved, so
use it only for computations that touch nothing:

```python run
import lisse

app = lisse.Provider("org.example.money", namespace="money")

@app.pure(input="{cents: Int}", output="Str")
def fmt(cents):
    return f"${cents / 100:.2f}"

rt = lisse.Runtime()
rt.register(app)
print(rt.run("money.fmt(1999)"))           # -> $19.99
```

## Where providers can live

| where | how | languages |
|---|---|---|
| in the host's process | `rt.register(provider)` | Python, JavaScript |
| in their own process | `rt.register(ProcessProvider([...]))`; the provider calls `serve` | Python, Rust (any language that speaks [the protocol](../docs/PROTOCOL.md)) |

To programs and policies, both look the same. Details: [Python](python.md#providers-in-other-processes),
[Rust](rust.md).

Next: [decide what runs](policies.md).
