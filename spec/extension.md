# The extension standard library

Status: implemented in Python (2026-12-10), for the user's "Lisse — Extension Standard Library Specification"
(`GROVY_PLAN.md`, sections §n). Decisions marked **(E*n*)** were taken without the user and are listed in
docs/OPEN-QUESTIONS.md; deviations from GROVY_PLAN.md are in §10.

## 0. Layers and files

* **Core** (unchanged but for the rename of Plan): spec/core.md, types.md, dictionaries.md, values.md, modules.md.
* **Extension library and hosting API**: the trusted side in `lisse/extension.py` (contexts, decisions, the
  Provider SDK, live handles) and `lisse/hosting.py` (what `Runtime` does: registration, contexts, decisions,
  standard operations, execution); the Lisse side in `stdlib/*.lis`. Every runtime has the standard namespaces
  `extension`, `auth`, `bytes`, `resource`, `interfaces`, `async`, `watch`, `stream` (host names and modules can't
  take them). Each `.lis` file is a module evaluated once per process with `native` bound to its trusted
  primitives (standard operations: invocations the runtime performs itself).
* **Providers and applications**: `lisse/sdk.py` and `sdk/rust` (the provider protocol, docs/PROTOCOL.md),
  `examples/demo`. Nothing depends on Grovy or a shell.

## 1. Extension

**E1.** `Plan` is renamed `Extension` everywhere: the type constructor and dictionary (`Extension.pure`, `.map`,
`.flat_map`, `.product`, `.sequence`, `.restrict`, `.sudo`; `do Extension { ... }`), the value kind `extension`, the
encoding marker `$extension`. There is no `Plan` alias and no `Callable` sugar (an operation's type is
`Fn<A, Extension<R>>`). The module `extension` has the same operations in lower case, and `seq(m, k)`.

An Extension is a reified description (nodes `pure invoke map bind all attempt check restrict sudo`): building one
performs nothing; `effects(m)` inspects it; it encodes portably (spec/values.md) with no authority in it.

```lisse
let transfer = (source, destination) => do Extension {
  data <- files.read({of: source});
  <- files.write({of: destination, text: data})
};
```

Operations take one record (spec/effects.md): `files.read({of: r})`; a resolved interface binds the resource, so
`d.get()`.

## 2. Hosting API

```python
rt = lisse.Runtime()
rt.register(provider)                                   # administrative: trusted providers
rt.prefer("std.content:Readable", "File", "org.example.files")
ctx = rt.create_context("agent", policy, approve=hook)  # administrative: policy is Lisse source, a Lisse function
                                                        # or a Python callable; approve(request) -> True to elevate
m = rt.run(source)                                      # evaluation: never executes anything
rt.execute(m, context=ctx)                              # or: await rt.execute_async(m, context=ctx)
ctx.set_policy(new_policy)                              # revocation: applies from the next decision
```

`Runtime(host)` with a plain `Host` (stage 4) still works (its `authorize` hook decides; `register` needs a runtime
made without one). A `Context` is opaque to Lisse (**E2**): no value holds or encodes one; a context belongs to one
runtime.

## 3. Decisions, policies, restrict, sudo

A **Decision** is one of the tags `auth.allow`, `auth.ask`, `auth.deny`. A **Policy** is `Request -> Decision`. A
**Request** is built by the host for every actual invocation:

```
{principal, operation, provider, action, args, resources: [Ref...], elevated: Bool}
```

`resources` are the operation's target arguments, **canonicalized** by the resource type's provider (an alias like
`/public/../private` reaches the policy as `/private`; a reference of an unknown resource type, or one the provider
refuses, is denied before any policy runs); the handler receives the same canonical references.

The decision for an invocation is the **intersection** of the context's policy and every `restrict` around it
(deny wins, then ask; table in GROVY_PLAN §8). The context's policy is evaluated first; once it refuses (deny, or
ask outside an elevation) no restriction runs, so a computation's own policies never see requests the context
already refuses (they could time them: an enumeration oracle). Anything that isn't exactly a Decision, and any fault in a policy, is
deny (fail closed; fatal faults like `cancelled` still stop the execution). `allow` runs; `deny` is the fault
`denied`; `ask` runs only inside an approved, active elevation scope, else `denied` (**E3**: one code; the message
says elevation is needed).

* `extension.restrict(policy, m)`: m with policy added to the intersection; it ends with m. Restriction can only
  remove authority; it survives encoding.
* `extension.sudo(m)`: when execution reaches it, the context's `approve` hook is asked once (**E5**), with
  `{principal, operation: "sudo", effects}` (what `effects(m)` knows before running). Approved: m runs in a scope
  where ask is allowed (deny stays denied); the scope ends when m completes, fails (even if an `attempt` outside
  catches it) or is cancelled, and anything that outlives it (a task, a stream, a continuation run later, the same
  computation decoded and run again) sees it ended. Refused, or no hook: `denied`. The principal never changes.
  One scope covers every invocation inside m, including ones built by continuations at run time.

The `auth` module has `allow ask deny intersect allow_all deny_all both all_of when rules on_resources`.

## 4. Interfaces and discovery

An interface is a stable identity and a shape: `interfaces.interface("std.content:Readable", T => {get: ...})`,
or just its id. Implementations are registered by providers (`provider.implements(resource_type, interface_id,
{op: local_op})`), for resource types of their own or not (open world). Structural compatibility registers nothing.

* `interfaces.resolve(I, ref)` (an Extension): the implementation for `ref`'s resource type, its operations bound
  to `ref` by partial application (`{get: files.read @ {of: ref}}`). Several implementations: the fault
  `ambiguous` unless the administrator chose one with `prefer` (**E4**: registration order never decides). None:
  `no_implementation`. Resolution isn't authorization: each invocation is decided.
* `interfaces.discover(I, args)` (an Extension): the implementations (one dictionary each) whose operations the
  context allows for `args` (a domain operation: `ask` counts only inside an active scope, and discovery never asks
  for elevation). Operations whose input contract `args` don't meet are not applicable. Each actual invocation is
  decided again.

## 5. Resources

`ref(type, id)` and `Ref<T>` (stage 4) are the typed reference; `resource.ref` is the same constructor, and
`resource.uri(text)` parses a URI purely (`ok({scheme, authority, path, query, fragment})` or `err(message)`). A
reference names a resource; it proves nothing. Providers declare resource types and their canonicalization
(`provider.resource_type("File", canonicalize=f)`); the domain (which types implement which interfaces) is rebuilt
on every registration.

## 6. Targeted and domain operations

An operation's declaration says what it does: `authorization={"action": a, "target": arg names}`. A **targeted**
operation names its resources in its targets: unauthorized means `denied`. A **domain** operation
(`domain=True`) processes what is available: its handler gets `ctx.allows(action, ref)` and must use it before
touching a resource (never filter results afterwards: counts and ranking would leak); a provider that can't
restrict itself declines with a fault. A provider's failure is a fault, never an empty result.

## 7. Async, Watch, Stream

* **async** (needs `execute_async`; under `execute` the fault `unsupported`): `spawn(m)` gives a task `{promise,
  cancel}`; `await(p)`, `poll(p)` (`#pending`, `ok(v)`, `err(fault record)`, `#cancelled`), `cancel(task)`,
  `sleep(s)`, and in Lisse `race(ms)`, `all(ms)`, `timeout(m, s)`. A promise settles once; awaiting a cancelled one
  is the fault `task_cancelled`; `all` fails as soon as any task fails, cancelling the others. Tasks run in the spawning point's context (same restrictions and scopes, so they
  can't outlive an elevation) and are cancelled when the execution ends (structured).
* **Watch**: a provider returns a `Cell` (it `publish`es values; revisions grow); the computation gets a `Watch`
  handle. `watch.snapshot(w)` and `watch.next(w, after)` (Extensions giving `{value, revision}`; `next` returns at
  once if the revision is already past `after`, so nothing is missed between a snapshot and a wait; changes may be
  coalesced); `watch.map(w, f)` and `watch.zip(a, b)` are pure descriptions (zip's revision is `{a, b}`; combining
  watches isn't an atomic snapshot). Every delivery is decided again (revocation stops buffered changes).
* **Stream**: a Reader is `{read: () => Extension<Option<T>>, close: () => Extension<Null>}`, a Writer `{write,
  close}`. A provider returns a `Reader`/`Writer` object; the computation gets the dictionary (with its `handle`).
  `stream.map`, `filter` (pure, incremental), `take`, `concat`, `of_list` (Extensions: their position is
  host-held state), `collect`, `copy` (natively between two host streams: bulk bytes never become Lisse values).
  End is `none`, distinct from failure. Each read and write is decided again, after any wait too, under the
  restrictions around the use as well as those it was obtained under; a reader can't be written (or a writer
  read); a provider's stream failure is the fault `failed`. Streams, watches and state handles end with their
  execution (`closed` afterwards). `Bytes` is a value kind (`bytes.len/text/from_text/concat`).
* **Retained** byte streams: `RetainedLog(retain)` (a provider's), `log.reader(offset, follow)`: items `{offset,
  data}`, and `#gap({from, to})` when data was dropped before the reader got to it.

## 8. Provider SDK

```python
p = lisse.Provider("org.example.files", namespace="files")
p.resource_type("File", canonicalize=normalize)

@p.effect(input="{of: Ref<File>}", output="Str", authorization={"action": "content.read", "target": "of"})
def read(ctx, of): ...                     # ctx: principal, allows(action, ref); may be async

@p.pure(input="{text: Str}", output="Int")
def count(text): ...                       # a pure native function, run during evaluation

p.implements("File", "std.content:Readable", {"get": "read"})
```

Out of process: `lisse.sdk.serve(p)` (Python) or the Rust crate in `sdk/rust`, registered with
`ProcessProvider(argv)`; see docs/PROTOCOL.md.

## 9. Acceptance (GROVY_PLAN §18)

`tests/test_extension.py` (in-process), `tests/test_providers.py` (Python and Rust processes) and
`tests/test_demo.py` (`examples/demo/run.py`) check the criteria, instrumenting the providers' actual accesses.

## 10. Deviations and limitations

* **Python only.** The JavaScript evaluator has the rename (Extension) and runs the conformance suite, but not the
  extension library (no hosting API, standard namespaces or providers).
* Operations take one record (the core's command convention), so interface operations are called with records
  (`p.search({query: q})`), and zero-argument stream operations are functions of no parameters.
* `stream.take`, `concat` and `of_list` return `Extension<Reader>` (state must live in the host: Lisse is pure).
* `Bytes` and live handles (promises, watches, streams, state) are not encodable (`unencodable`).
* Live handle output types are declared `Any` (no `Stream<T>`/`Watch<T>` type constructors yet).
* The protocol runs one request at a time per provider and has no cancel (docs/PROTOCOL.md).
* A provider's (or plain Host's) asynchronous handler under the synchronous `execute` is the fatal `internal` (the
  embedder chose the wrong driver: stage 4's rule); the standard operations that would wait give the catchable
  `unsupported` (the computation chose to wait).
* Lisse-defined composite operations registered by a provider (`provider.composites = {name: source}`) are
  discoverable but undecided as a whole (each invocation inside is decided).
