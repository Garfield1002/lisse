# The extension standard library (design)

Status: design, 2026-12-10, for the user's "Lisse — Extension Standard Library Specification" (`GROVY_PLAN.md`;
its sections are §n here). Decisions marked **(E*n*)** are provisional, taken without the user, and listed in
docs/OPEN-QUESTIONS.md. Each section says what is built in which step of §17.

## 0. Layers

* **Core** (unchanged): spec/core.md, types.md, dictionaries.md, values.md, modules.md.
* **Extension library and hosting API**: `Extension<T>`, permissions, resources and interfaces, async, Watch,
  Stream; the hosting API (`Runtime`, providers, contexts). Lisse modules where practical (`stdlib/*.lis`, loaded as
  the standard modules `extension`, `auth`, `interfaces`, `resource`, `async`, `watch`, `stream`), natives where
  trust or the outside world is involved.
* **Providers and applications**: the SDK (Python in-process and over the provider protocol; a Rust provider), the
  demo. Nothing here depends on Grovy.

## 1. Extension (step 1)

**E1. `Plan` becomes `Extension`.** One public computational abstraction (§3): the type constructor and dictionary
`Extension` (`Extension.pure`, `.map`, `.flat_map`, ... and `do Extension { ... }`), the value kind `extension`, the
encoding marker `$extension`. `Plan` is not kept as an alias (the spec: "no separate public Plan type"). The module
`extension` exposes the same operations in lower case (`extension.pure(v)`, `extension.map(m, f)`,
`extension.flat_map(m, f)`, `extension.restrict(p, m)`, `extension.sudo(m)`).

Representation: the reified nodes of stage 4 plus two:

```
pure(value)  invoke(operation, args)  map(m, f)  bind(m, f)  all([m...])  attempt(m)  check(T, m, label)
restrict(policy, m)  sudo(m)
```

Execution is the executor of stage 4, now carrying an **execution context** (§3).

## 2. Operations (step 1)

An operation is `Fn<Arguments, Extension<R>>`: a native one is a host command (stage 4), a composite one an
ordinary Lisse function. Registration (§4) is the trusted hosting API's: `Provider` (SDK) declares operations with
a stable identity (`org.example.files/read`, exposed under a namespace the host chooses, e.g. `files.read`), a
version, input and output contracts (Lisse types), an implementation, interface registrations, authorization
semantics (which argument names the target resource, which action it is) and documentation.

## 3. Contexts, policies, restrict, sudo (step 3)

**Decision** is a tagged value: `allow`, `ask`, `deny` (the library values `auth.allow`, `auth.ask`, `auth.deny`).
**Policy** is `Fn<Request, Decision>`: an ordinary Lisse function (or a native one the administrator installs). A
**Request** is a record built by the host, never by the caller:

```
{principal: Str, operation: Str, action: Str, args: {...}, resources: [Ref...], elevated: Bool}
```

`resources` are the validated identities of the arguments the operation's declaration marks as targets (§6).

**Context.** `runtime.create_context(principal, policy)` (trusted, administrative) makes an opaque context: the
principal, a stack of policies (intersected), and the active elevation scopes. Lisse code never sees or builds one
(E2): a serialized Extension contains no context, and decoding can't produce one.

**Decision rule** for every actual invocation: evaluate every policy in the context's stack on the request (an
error, a non-Decision, or a fault in a policy is `deny`: fail closed), intersect (table in §8: deny wins, then ask,
then allow). `allow` runs; `deny` faults `denied` (under sudo too); `ask` runs only inside an **approved, active**
sudo scope, else faults `denied` with the message saying elevation is required (E3: one fault code; the message is
informational).

**`extension.restrict(policy, m)`** runs `m` with `policy` pushed on the stack: intersection can only remove
authority. **`extension.sudo(m)`**: when execution reaches it, the host's trusted `approve(context, request)` hook is
asked once (request: `{principal, operation: "sudo", effects: effects(m)}`: what is known statically). Approved: `m`
runs in a scope where `ask` becomes allowed; the scope ends when `m` completes, fails or is cancelled, and anything
that outlives it (a spawned task, a live handle, a continuation run later) sees it inactive. Refused: fault
`denied`. Not approvable without a hook: `denied` (fail closed). The principal never changes.

## 4. Interfaces and discovery (step 2)

An interface is a dictionary contract with a stable identity: `interfaces.interface(id, T => record_type)` gives
an interface value (`Readable = interfaces.interface("std.content:Readable", T => {get: Fn<Ref<T>,
Extension<Stream<Bytes>>>})`). Structural compatibility never registers anything (§5).

Registrations are the hosting API's (`runtime.register(provider)`, the provider's `implements(resource_type,
interface_id, operations)`). Open world: anyone may register an implementation of any interface for any resource
type. **E4**: two registrations for the same (interface, resource type) are an ambiguity: `resolve` faults
`ambiguous` unless the administrator set a selection (`runtime.prefer(interface_id, resource_type, provider_id)`);
registration order never decides.

* `interfaces.resolve(I, ref)` is an Extension: the implementation for `ref`'s resource type, as a dictionary whose
  operations are partially applied to `ref` (`{get: () => ...}`).
* `interfaces.discover(I, args)` is an Extension: the implementations (one dictionary per provider) whose
  operations the current context **allows** for those arguments (a domain operation, §9: `ask` counts only inside
  an active sudo scope; it never asks). Discovery isn't authorization: each actual invocation is checked again.

## 5. Resources (step 2)

`resource.uri(text)` parses a URI purely (`{scheme, authority, path, query, fragment}` or `err`); `ref(type, id)`
(stage 4) is the typed reference; `Ref<T>` its type. Resource types and their interfaces are declared by providers
(the host's domain, stage 4). A reference names a resource; it proves nothing (§6). Providers canonicalize their
own identities; the host validates a target argument (is it a `Ref` of a type the operation accepts) before it goes
into a Request.

## 6. Targeted and domain operations (step 3)

An operation's declaration says whether it is **targeted** (its target arguments name resources: unauthorized means
`denied`) or a **domain** operation (it processes "what is available": the handler receives the context's
authorization as `ctx.allows(action, ref) -> bool` and must use it, or individually authorized resource
operations, and never return or count what isn't allowed). A provider that can't enforce a restriction declines
(fault `failed`, never an empty success).

## 7. Async, Watch, Stream (steps 4–5)

* `async.spawn(m)`: an Extension giving a Task `{promise, cancel}` (a dictionary); the task runs `m` in the
  spawning context (same policies, same scopes, whose end it can't outlive). `async.await(p)`, `async.poll(p)`,
  `async.cancel(t)`, `async.all(ms)`, `async.race(ms)`, `async.timeout(m, seconds)`. Structured: every task of an
  execution is cancelled when the execution ends. Promises settle once: `ok`, `err` (a fault record) or cancelled.
  Async needs `execute_async`.
* `Watch<T>`: a host handle with a revision. `watch.snapshot(w)` and `watch.next(w, after)` are Extensions
  (`{value, revision}`); `watch.map(w, f)`, `watch.zip(a, b)` are pure descriptions. Each delivery is authorized
  against the current context (revocation stops delivery). Publication is a separate Cell (host side).
* `Stream<T>`: a Reader dictionary `{read: () => Extension<Option<T>>, close: () => Extension<Null>}` (zero
  arguments: Lisse functions of no parameters), Writer `{write, close}`. `stream.map/filter/take/concat/copy/collect`
  are Lisse functions over those (incremental: one item at a time, constant memory except `collect`). `Bytes` is a
  library value kind (opaque, `len`, encoded `{"$bytes": base64}`); providers move bulk bytes outside the evaluator.

## 8. Provider SDK and protocol (step 6)

Python: `lisse.sdk.Provider(id)` with `@provider.effect(name, input, output, authorization)`,
`@provider.pure(name, ...)`, `provider.resource_type(...)`, `provider.implements(...)`; registered in-process with
`runtime.register(provider)`, or served over the **provider protocol**: JSON lines on stdin/stdout (`describe`,
`invoke`, `cancel`, `read`/`write`/`close` on handles) with binary frames for bulk data (a JSON header line giving
the length, then the raw bytes). A Rust provider (std only) speaks the protocol; the host side is
`lisse.sdk.ProcessProvider(argv)`.

## 9. Acceptance (step 7)

The demo (`examples/`) runs generic consumers (search, transfer, read) across independently written providers
(Python files, Python mail with work and personal accounts, a Rust notes provider) and checks the §18 criteria,
instrumenting actual provider invocations.
