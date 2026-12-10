title: The extension environment — Lisse
# The extension environment

The [quickstart](quickstart.md) covered the language: pure computation. This page is about what a program can *do*:
call your application's operations, under rules you set.

There are four roles:

- **Providers** expose operations: a notes app, a git plugin, a mail client. A provider is ordinary code in Python,
  JavaScript or Rust that registers operations with Lisse types.
- **Programs** compose those operations. Calling an operation in Lisse doesn't run it; it builds an
  **Extension**, a description of work to do.
- **The host** (your application) registers providers, creates a **context** for each user or client, and executes
  programs in a context.
- **Policies** decide each actual call: allow, ask or deny.

## A first provider

```python run
import lisse

notes = {"a": "Q3 budget", "b": "Pizza dough"}

app = lisse.Provider("org.example.notes", namespace="notes")
app.resource_type("Note")

@app.effect(input="{of: Ref<Note>}", output="Str", authorization={"action": "read", "target": "of"})
def read(ctx, of):
    return notes[of.ref]

@app.effect(input="{of: Ref<Note>, text: Str}", output="Null", authorization={"action": "write", "target": "of"})
def write(ctx, of, text):
    notes[of.ref] = text

rt = lisse.Runtime()
rt.register(app)
alice = rt.create_context("alice", 'r => if r.action == "read" then auth.allow else auth.deny')

m = rt.run('notes.read({of: ref("Note", "a")}) |> extension.map(upper)')     # builds; runs nothing
print(lisse.show(rt.execute(m, context=alice)))                              # -> "Q3 BUDGET"

try:
    rt.execute(rt.run('notes.write({of: ref("Note", "a"), text: "gone"})'), context=alice)
except lisse.Fault as f:
    print(f.code, "/", notes["a"])                                           # -> denied / Q3 budget
```

What happened:

- `rt.run(...)` evaluated the program. The result `m` is an Extension; nothing has been read yet.
- `rt.execute(m, context=alice)` ran it. Before calling `read`, the runtime built a **request** and asked
  alice's policy, which allowed it.
- The write was denied by the policy, so `write` never ran: the note is unchanged.

The policy is a Lisse function, given as source text or as a function value. It can also be a Python function of the
request returning `"allow"`, `"ask"` or `"deny"` (anything else is deny).

## Composing operations

Extensions compose like other computations. `do Extension { ... }` runs steps in order, each one able to use the
previous results:

```lisse
do Extension {
  text <- notes.read({of: ref("Note", "a")});
  _ <- notes.write({of: ref("Note", "b"), text: upper(text)});
  <- Extension.pure(len(text))
}
```

The `extension` module has the usual operations: `extension.pure(x)`, `extension.map(m, f)`,
`extension.flat_map(m, f)`, `extension.sequence(ms)`, and `traverse(xs, f, Extension)` runs `f` on every item.
`attempt(m)` turns a failure into a value (`ok(x)` or `err({code, message})`) instead of stopping.

Building an Extension does nothing, so a host can look at one before running it: `rt.inspect(m)` lists the
operations it will call first, and says whether later steps depend on results (`dynamic`). A program can also be
encoded as JSON (`rt.encode(m)`) and sent elsewhere; the encoding contains no authority, so whoever runs it decides
again.

## Policies

For every actual call the runtime builds a request:

```lisse
{principal, operation, provider, action, args, resources: [Ref...], elevated: Bool}
```

`action` and `resources` come from the operation's declaration (`authorization={"action": "read", "target":
"of"}`). `resources` are **canonical**: the provider of the resource type normalizes them first, so
`ref("File", "/public/../private")` reaches the policy as `/private`.

A policy returns `auth.allow`, `auth.ask` or `auth.deny`. Anything else, or a failure inside the policy, counts
as deny. The `auth` module has helpers: `auth.allow_all`, `auth.deny_all`, `auth.both(p, q)`,
`auth.all_of([p, ...])`, `auth.when(pred, d)` (d when `pred(request)` holds, else deny) and
`auth.rules([[pred, d], ...])` (the first matching rule decides). `auth.on_resources(pred)` is a predicate for them:
true when the request has resources and all satisfy `pred`, as in
`auth.when(auth.on_resources(r => starts_with(r.ref, "/public/")), auth.allow)`.

```lisse
let client = auth.rules([
  [r => r.action == "notes.delete", auth.deny],
  [r => r.action == "notes.tag", auth.ask],
  [_ => true, auth.allow]
]);
```

Revoking is `context.set_policy(new_policy)`: it applies from the next call, including calls a running program
hasn't made yet.

### Restrict

A program can narrow its own authority: `extension.restrict(policy, m)` runs `m` with `policy` added. Decisions
combine by **intersection**: deny wins over ask, ask over allow. Restriction can only remove authority, never add
it.

```lisse
// run a plugin's computation read-only, whatever the context allows
extension.restrict(r => if r.action == "read" then auth.allow else auth.deny, plugin_task)
```

### Ask and sudo

`ask` means "allowed, with the user's approval". Outside an approved scope it is refused. `extension.sudo(m)`
asks the context's `approve` hook once, showing what `m` will do; if approved, every `ask` inside `m` is allowed,
including calls built later from results. `deny` stays denied. The scope ends when `m` ends, succeeds or fails;
nothing started inside (a task, a stream, a function returned) keeps it.

```python run
import lisse

notes = {"a": "Q3 budget", "b": "Pizza dough"}
app = lisse.Provider("org.example.notes", namespace="notes")
app.resource_type("Note")

@app.effect(input="{of: Ref<Note>, text: Str}", output="Null", authorization={"action": "write", "target": "of"})
def write(ctx, of, text):
    notes[of.ref] = text

def approve(request):              # your UI: show the user request["effects"] and ask
    print("approve?", [e["cmd"] for e in request["effects"]["known"]])
    return True

rt = lisse.Runtime()
rt.register(app)
alice = rt.create_context("alice", 'r => if r.action == "write" then auth.ask else auth.allow', approve=approve)

both = '''extension.sudo(do Extension {
  _ <- notes.write({of: ref("Note", "a"), text: "Q4 budget"});
  <- notes.write({of: ref("Note", "b"), text: "Pizza"})
})'''
rt.execute(rt.run(both), context=alice)          # -> approve? ['notes.write']
print(notes)                                     # -> {'a': 'Q4 budget', 'b': 'Pizza'}
```

The approval lists the first write only: the second depends on the first one's result, so it isn't known before
running (`request["effects"]["dynamic"]` is true). One approval covers both.

## Resources

`ref(type, id)` names a resource: `ref("Note", "a")`, `ref("File", "/home/report.pdf")`. A reference is data and
proves nothing: anyone can write one. The provider that declares a resource type canonicalizes its references
(`provider.resource_type("File", canonicalize=f)`), and the policy decides on the canonical form. Canonicalizing
comes first, even for a call the policy then refuses, so it must be cheap and change nothing.

An operation either **targets** resources (`authorization={"target": "of"}`: the request carries them, the policy
decides on them) or works over a **domain** (`domain=True`, like a search). A domain operation must only touch what
the caller may see: it asks `ctx.allows(action, ref)` for each resource *before* opening it, so nothing forbidden
is read, counted or ranked.

```python
@app.effect(input="{query: Str}", output="List<Ref<Note>>", authorization={"action": "read"}, domain=True)
def search(ctx, query):
    return [lisse.RefValue("Note", i) for i in notes
            if ctx.allows("read", lisse.RefValue("Note", i)) and query in notes[i]]
```

## Interfaces: write it once

An **interface** is a named set of operations, like `tags:Taggable` with `find({tag})`, `tags({of})` and
`add({of, tag})`. Any provider can implement any interface for any resource type, its own or someone else's:

```python
notes_app.implements("Note", "tags:Taggable", {"find": "find", "tags": "tags", "add": "tag"})
git_plugin.implements("Commit", "tags:Taggable", {"find": "find", "tags": "tags", "add": "add"})
```

Generic code then works with every implementation, without naming any:

```lisse
let search_tags = tag => do Extension {
  taggables <- interfaces.discover("tags:Taggable", {tag: tag});
  found <- traverse(taggables, t => t.find({tag: tag}), Extension);
  <- Extension.pure(flat_map(found, refs => refs))
};
```

- `interfaces.discover(I, args)` gives the implementations whose operations accepting exactly `args` the context
  allows. Here only `find` accepts `{tag}` (record types are exact: `tags` and `add` take an `of`), so only `find`
  is judged. Discovery never asks for elevation, and each later call is decided again.
- `interfaces.resolve(I, ref)` gives the one implementation for a reference's type, with the reference already
  filled in: `d <- interfaces.resolve("std.content:Readable", r); text <- d.get()`. If two providers implement
  it, the host picks one with `rt.prefer(...)`; registration order never decides.

### The tags story

[`examples/notes`](../examples/notes/run.py) runs this, with the providers instrumented:

1. A notes app implements `tags:Taggable`. `search_tags("finance")` finds two notes.
2. A git plugin is registered, written by someone else, implementing the same interface with git's own tags.
   Nothing else changes: the same `search_tags("finance")` now also returns the tagged commit.
3. Under a policy that allows only the notes app, `search_tags` returns only notes, and the git plugin's log
   shows that git never ran: discovery skipped it, it wasn't called and filtered.

```sh
python3 examples/notes/run.py
```

## Time, streams and live values

These need `await rt.execute_async(m, context=...)`:

- `async.spawn(m)` starts a task; `async.await(p)`, `async.poll(p)`, `async.cancel(task)`, `async.all(ms)`,
  `async.race(ms)`, `async.timeout(m, seconds)`, `async.sleep(s)`. Tasks end with the execution and keep its
  restrictions: a task can't outlive a `sudo`.
- **Streams**: a provider returns a reader or writer; `stream.map`, `filter`, `take`, `concat`, `collect` and
  `copy` work item by item, so a large file is never loaded whole. Interfaces `stream.Replayable`,
  `stream.Seekable` and `stream.Retained` (logs with offsets and reported gaps) say what else a stream can do.
- **Watches**: a provider publishes a changing value (a `Cell`); a program reads `watch.snapshot(w)` and waits
  with `watch.next(w, revision)`. `Known` values (`unknown(reason)`) say when information is unavailable.

Every read, write and delivery is decided again, so revoking a policy stops a stream or a watch at once.

## Where this is specified

[spec/extension.md](../spec/extension.md) has the exact rules, including what is not done yet (§10), and
[docs/PROTOCOL.md](../docs/PROTOCOL.md) the protocol for providers in other processes.
