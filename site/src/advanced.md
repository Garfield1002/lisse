title: Tasks, streams and composition — Lisse
# Tasks, streams and composition

<p class="lead">Beyond request and response: programs that wait, data that flows, values that change, and
providers that use other providers. None of this is needed to start. It is here when you need it.</p>

Each section is a short introduction. The exact rules are in [spec/extension.md](../spec/extension.md) (§7) and
[spec/composition.md](../spec/composition.md).

## Waiting: tasks and timeouts

Anything that waits needs the asynchronous driver, `await rt.execute_async(plan, context=...)`. The `async` module
then runs computations concurrently and bounds them in time:

```python run
import asyncio, lisse

rt = lisse.Runtime()
ctx = rt.create_context("alice", "auth.allow_all")

async def main():
    both = rt.run("async.all([async.sleep(0.01), async.sleep(0.01)])")         # run side by side
    print(lisse.show(await rt.execute_async(both, context=ctx)))                # -> [null, null]
    slow = rt.run("attempt(async.timeout(async.sleep(5), 0.05))")               # give up after 0.05 s
    print(lisse.show(await rt.execute_async(slow, context=ctx)))
    # -> err({code: "timeout", message: "the computation took more than 0.05 s"})

asyncio.run(main())
```

| operation | does |
|---|---|
| `async.spawn(m)` | starts `m`, gives a task `{promise, cancel}` |
| `async.await(p)`, `async.poll(p)` | waits for a promise; checks it without waiting |
| `async.all(ms)`, `async.race(ms)` | every result, in order; the first to finish, cancelling the rest |
| `async.timeout(m, seconds)`, `async.sleep(seconds)` | a deadline; a pause |

Tasks end with the execution that started them, and keep its restrictions. A task can't outlive a `sudo`.

## Data that flows: streams

A provider can return a **stream**, a reader or a writer, instead of a whole value. Programs then process it item
by item, so a large file is never loaded at once:

```python run
import asyncio, lisse

rt = lisse.Runtime()
ctx = rt.create_context("alice", "auth.allow_all")
plan = rt.run("do { r <- stream.of_list([1, 2, 3, 4]); xs <- stream.collect(stream.map(r, _ * 10)); xs }")
print(lisse.show(asyncio.run(rt.execute_async(plan, context=ctx))))        # -> [10, 20, 30, 40]
```

`stream.map`, `filter`, `take`, `concat`, `fold`, `collect` and `copy` work on any stream. A provider makes one by
returning a `lisse.Reader` or `lisse.Writer` (Python), an iterator (Rust's `Out::Stream`), or a
`lisse.RetainedLog` reader for logs with offsets. The interfaces `stream.Replayable`, `stream.Seekable` and
`stream.Retained` say what else a stream supports.

**Every read and write is decided again.** Revoking a policy stops a stream that is already open.

## Values that change: watches

A provider can publish a changing value, a `lisse.Cell`. A program reads it with `watch.snapshot(w)` and waits
for the next change with `watch.next(w, revision)`. When information may be unavailable (a sensor offline),
values are `known(x)` or `unknown(reason)`, never a silent stale value.

## Providers that use other providers

An operation can, while it runs, call other operations through the host, just as a Lisse program does. Every such
call is decided by the host, by default **for the original caller**:

```python run
import lisse
from examples.tour.demo import runtime

stats = lisse.Provider("org.example.stats", namespace="stats")

@stats.effect(input="{tag: Str}", output="Int", authorization={"action": "read"})
def count(ctx, tag):
    return len(ctx.invoke("notes.find", {"tag": tag}))      # a nested call, decided for the caller

rt, clients = runtime()
rt.register(stats)
print(rt.execute(rt.run('stats.count({tag: "finance"})'), context=clients["alice"]))    # -> 1

no_notes = rt.create_context("eve", 'r => if r.provider == "org.example.notes" then auth.deny else auth.allow')
try:
    rt.execute(rt.run('stats.count({tag: "finance"})'), context=no_notes)
except lisse.Fault as f:
    print(f.code)                                                                      # -> denied
```

`eve` may call `stats.count`, but not the notes app. Going through `stats` doesn't change that. The nested call's
request records the chain that led to it (`provenance: [{operation: "stats.count", ...}]`), so a policy or an audit
log can see it.

A handler has the whole host API: `ctx.invoke`, `ctx.resolve` and `ctx.open_interface` (reach a resource through
its interface), `ctx.discover`, `ctx.convert`, stream reads and writes, and `ctx.pipe` (a copy that stays inside the
host). The same calls exist over the process protocol, so a Rust provider composes the same way
([Rust](rust.md#composition-protocol-version-1)).

### Whose authority?

| mode | decided by | use it for |
|---|---|---|
| `"caller"` (default) | the caller's policy and restrictions | acting on the caller's behalf |
| `{"restrict": grant}` | the caller's policy **and** a narrower grant | doing less than the caller could |
| `"provider"` | the provider's own grant, set by the administrator with `rt.grant(provider, operation, policy)` | using the provider's own credentials, never the caller's |

Provider authority is never passed on implicitly, and an operation without a grant can't use it.

## Resources that exist only at run time

Some resources live only while something runs: a job a program started, an archive being built. A provider
declares such a type with `runtime=True`. The host tracks each one in a **handle table**: who owns it, how long
it lives (the execution, or the whole context), and who it is shared with. The `handle` module (`promote`,
`share`, `transfer`, `release`, `info`) manages them, and every use is still decided by the policy.

Resource types can also declare a **parent** (`resource.parent`, `resource.ancestors`), so a policy can grant a
whole subtree with `auth.beneath(root, auth.allow)`. They can declare an identity guarantee (a location, an
object, or content-addressed) and conversions between types.

## Fast pure functions: intrinsics

Executors can provide optional, pure, typed functions for work that is slow in an interpreter: digests (sha256,
crc32), linear-time regular expressions and glob matching. A program checks what is available and falls back:

```lisse
match intrinsic.get("regex.test") {
  some(test) => test("b+", "abbbc"),
  none => contains("abbbc", "b")
}
// => true
```

`intrinsic.names()` lists them. They are pure, with no effects and no authority, so they change nothing about
what a program may do.

Next: embed Lisse in [Python](python.md).
