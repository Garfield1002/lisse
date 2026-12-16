# Decisions and open questions

## Lisse (2026-12-09)

Twig 2 is now **Lisse** (the user's "Lisse — Language Design and Implementation Specification"). Its provisional
decisions on the spec's open questions (§56) are numbered D1–D15 in [`LISSE-REPORT.md`](LISSE-REPORT.md) §5, and
the questions put to the user are in §6 there. Superseded below: decision 8 (phase order) and everything about fuel;
the **Recursion** item (Lisse has `letrec`). The Twig decisions 1–7 carry over to Lisse unchanged.

**User's answers (2026-12-09)** to LISSE-REPORT.md §6:

| question | decision |
|---|---|
| method syntax | **no library methods** (KISS): `x.name` is always field access, so `x.name(args)` is always "read the field, call it" (dictionaries, modules, host namespaces, records). Library functions are called as functions or through the pipeline: `xs |> map(f)`, `text |> upper()` |
| fault messages | **not part of the language**: codes are normative, messages informational (fixtures compare codes only) |
| directory | renamed `~/dev/twig-next` → `~/dev/lisse` |

Found while implementing stage 1 (taken, can be revisited):

* **Desugaring hygiene for library names.** Operators desugar to library calls (`x + 1` is `["add", "x", 1]`), so a
  user's local `add` would capture `+`. The desugarer tracks scope and writes `lisse:add` (an unbindable alias of the
  standard library) where `add` is shadowed. Hosts and modules may add names but not redefine library names.
* ~~Record methods are gone with D7~~: superseded by the user's answer above (no library methods at all).

Taken in stage 4 (plans and embedding; spec/effects.md, spec/embedding.md), can be revisited:

* **Plan nodes** are Twig's (`pure invoke map bind all attempt check`); `all` runs left to right, sequentially.
* **Commands are functions of one record** whose parameters are the input record's fields (so `@` binds fields,
  checked at once); the input is checked when the plan is built and again when it runs. Namespaces are plain records
  (D8): Twig's `$namespace` values are gone.
* **Purity is structural**: command values carry no handler, the library has no `execute`; only the embedder's
  `Runtime.execute` interprets plans.
* **`authorize` is required** when making a `Host` (`allow_all` opts out explicitly). The spec's example shows
  `Host()`; a forgotten authorizer meaning "allow everything" seemed the wrong default.
* **Failure model**: a fault stops the plan, no rollback; `attempt` catches language and host faults alike (they are
  told apart only by code); `cancelled` and `effects` (the embedder's limits) are fatal. The spec lists "separation
  between language errors and host errors" as open (§56): **still open**.
* **Execution context** is an opaque embedder object passed unchanged to `authorize` and every handler; Lisse code
  can't see it.
* **References are host-provided** (`ref`/`Ref` exist only when the host declares a domain), not standard library.
* **Host boundary**: Twig's type-directed reading, ported; encoded values (`$tag`, ...) from a host are refused until
  stage 5 brings decoding.
* New fault codes: `no_command` (the executing host has no such command), `effects` (fatal), `failed`, `denied`.

Taken in stage 5 (modules and portability; spec/values.md, spec/modules.md), can be revisited:

* **Value format**: data as trees (equal data encodes equally), functions and plans by identity through `shared`
  entries; cycles broken at a closure. Version 1 for both the AST and the value envelope (`lisse: 1`).
* **Library and host values are named**, not written out: `$lib` (functions, type constructors, dictionary
  operations), `$command`, `$host` (`ref`, `Ref`). Decoding a command needs the decoding host to offer it; its
  declared types are the decoder's. References decode freely (data).
* **Brands are checked again on decoding** (an encoding can't forge a nominal value); other values are rebuilt
  through the constructors' checks; partials and contracts are checked when called, as always.
* **`decode` is not a library function**, only `Runtime.decode`: decoding resolves host commands, the embedder's
  call. `encode` is (Twig had it); it reveals a closure's captures, which lexical scope never promised to hide.
* **Host JSON stays separate from the value format**: `$` keys in data a handler returns are still refused; a host
  that has an encoding decodes it itself.
* **Modules**: free names left after values, host and library are modules, through a loader the embedder gives
  (`DictLoader`, `DirectoryLoader`, any callable). Qualified names by literal paths with namespace records; a
  prefix conflict (`a` and `a.b` both modules) is an error rather than a shadowing rule; cycles refused; one load
  per runtime. New codes `module`, `bad_value` (embedder-level) and `unencodable` (catchable).
* **Whole numbers in envelopes**: `"lisse": 1.0` and `{"$shared": 0.0}` are accepted (stage 1 refused `1.0`): JSON
  and JavaScript can't tell them from `1` and `0`, and Lisse has one number 1. `true` is still refused.
* **Source files are `.lis`** (the user's GROVY_PLAN.md), the prelude included.
* **Open**: module versions and a package manifest; encoding modules by name instead of by their records.

## Twig 2

## Decided (2026-12-09)

| # | question | decision |
|---|---|---|
| 1 | representation of absence, unknown, failure | **tagged** `some/none`, `ok/err`, `known/unknown`; `null` is JSON's null; runtime errors are faults. `attempt` catches ordinary evaluation errors, never resource exhaustion, cancellation or interpreter safety violations |
| 2 | untagged host JSON | **read by the declared type** at the host boundary; `Any` keeps plain JSON (only reserved encodings are read); nothing is invented: ambiguous legacy JSON is refused (SPEC §12.2) |
| 3 | `==` across kinds | **`false`**; tagged values compare structurally; functions/plans have no equality. Authorization is fixed separately: `decide()` (true / false / indeterminate), Known-propagating conditions, strict checking (SPEC §13.1) |
| 4 | Callable | **merged**: `Callable<A, B>` is the type `Fn<A, Plan<B>>`; command references keep an identifiable encoding; a fully bound function and its Plan are different values |
| 5 | Promise | **inside Plan**: `await(p)` is a command; one sequencing mechanism |
| 6 | Watch | `map`, `zip`, later `switch_map`; **not a Monad**; describing a subscription is pure, establishing one is an effect |
| 7a–d, g | `@` by name, commands take one record, closed records, `strict e`, string keys | as proposed |
| 7e | `??` | **values only**; optional access is `?.`, one step at a time (`r?.a?.b ?? 0`) |
| 7f | `_` across `do` | restricted for now (a choice, not an ambiguity); named variables scope lexically |
| 8 | next phase | **JavaScript evaluator first**, then the Grovy integration proposal |

## Open

### Authorization semantics of indeterminate conditions (Grovy's, not the language's)
`decide()` reports an indeterminate condition; Grovy must specify how it combines with other grants before Twig is
used for security-sensitive decisions. Minimum rule already in SPEC §13.1: indeterminate never allows, including for
a deny rule. Still to decide: does an indeterminate *deny* deny outright, turn an allow into an ask, or only block the
allow rules it overlaps? Does an indeterminate *allow* fall through to the next rule or stop? Should strict checking
be mandatory for grant conditions?

### Writing Twig values back to host JSON
§12.2 covers host → Twig. The reverse (a Twig value as a command argument, sent to a host that expects legacy forms)
is today the canonical encoding. Whether hosts get legacy forms back (`unknown(r)` → `{"$unknown": r}`) by the
declared input type, symmetric to reading, is undecided.

### Plan concurrency
`all` nodes run left to right, always. A host-level opt-in to concurrency would change traces: a later decision.

### Plan failure model
A failing command fails the plan; `attempt(p)` gives `Plan<Result>`. Implemented this way; not separately reviewed.

### Recursion
None yet; self-application is bounded by depth and fuel. A bounded `fix` would be the smallest addition.

### Serialized closures are linked, not sealed
A closure's free host names (`content`, `now`) resolve where it is decoded. Not separately reviewed. (Lisse: a
closure captures its host values, so a command is named in its captures and must exist where it is decoded; library
names resolve in the decoder's library.)

## Known gaps in the implementation

Reconciled with the implementation for v0.1.0 (2026-12-16); the user-facing list is site/src/status.md.

* (Twig) The old JavaScript evaluator is gone; Lisse's (`js/`) is complete, see [`PORTABILITY.md`](../PORTABILITY.md).
* ~~Watch/Promise are specified, not implemented~~ Implemented (spec/extension.md §7, Python and JavaScript); they
  still have no types (`Stream<T>`, `Watch<T>`, `Promise<T>`: below, open).
* ~~`matches`, `glob`, `duration`, `bytes` not ported~~ Regular expressions and globs are intrinsics
  (spec/composition.md §7.2), civil time and text are the text library (spec/text.md), `bytes` is a standard
  module. Still missing: a duration type (measuring durations is the host's business, spec/text.md §7).
* ~~No cancellation mechanism~~ Protocol cancellation is implemented (`{"cancel": n}`, docs/PROTOCOL.md; decided
  2026-12-11, below).
* Authorization decisions aren't cached (every step runs the policy); a cache needs a revocation story.
* JavaScript hosts in-process providers only: no `ProcessProvider`, so Rust and other out-of-process providers need a
  Python host.

## Extension standard library (GROVY_PLAN.md), provisional

Taken without the user (overnight); each can be reversed. Details in spec/extension.md.

* **E1** `Plan` is renamed `Extension` everywhere (type, dictionary, value kind, `$extension`); no `Plan` alias.
* **E2** Execution contexts are opaque host objects: no Lisse value holds or encodes one, so a serialized Extension
  carries no authority and no elevation.
* **E3** One fault code `denied` for deny and for unapproved ask (the message says which); `ask` outside an approved
  sudo scope never prompts by itself.
* **E4** Several implementations of one interface for one resource type: `ambiguous` unless the administrator set a
  preference; registration order never decides.
* **E5** `sudo` asks the host's `approve` hook once per scope, with what `effects()` knows statically; no hook means
  refused.
* **E6** Policies see `{principal, operation, provider, action, args, resources, elevated}`; resources are the
  operation's declared targets, canonicalized by their provider before any policy runs.
* **E7** A provider's own references in its `allows` callbacks are taken as canonical (it is trusted and
  canonicalizes them; asking it again deadlocked the protocol).
* **E8** `stream.take`, `concat` and `of_list` give `Extension<Reader>` (their state is host-held); async needs
  `execute_async` (the fault `unsupported` otherwise); awaiting a cancelled task is the fault `task_cancelled`.
* **E9** ~~The extension library is Python-only for now~~ Superseded: JavaScript implements it too, compared with
  Python by `tests/test_js_extension.py`; only hosting out-of-process providers is Python-only.
* **Module names are at most 1024 characters** (stage 5 review: every prefix of a path is asked of the loader, so
  an unbounded path costs quadratic text); a path stops there, as at a key that isn't an identifier.
* **Types without equality are shared by identity in encodings** (stage 5 review), and checking a function against
  an `Fn` contract it is already wrapped by returns it unchanged (a decoded brand no longer grows a layer).
* **Open**: should `ask` inside a domain operation (discovery, search) be visible to the user as "more results need
  elevation"? Currently silent (§9: broad discovery must not request elevation).
* **Open**: `Stream<T>`, `Watch<T>`, `Promise<T>` type constructors (handles are typed `Any` today).
* **Decided (2026-12-11)**: protocol cancellation (`{"cancel": n}`; a provider ignoring it is stopped after the host's
  `cancel_grace`, never restarted). **Decided (2026-12-11)**: concurrency is protocol version 1 (multiplexed requests,
opt-in `concurrent` providers; spec/composition.md, docs/PROTOCOL.md).

## Composition (spec/composition.md, 2026-12-11), provisional

Taken without the user while implementing the post-coreutils specification; each can be reversed. Unresolved
findings (not decided here) are in docs/dev/COMPOSITION-REPORT.md.

* **C1** Reference ids may hold `Bytes`, but such a reference isn't value-encodable (Bytes aren't, today); it crosses
  the provider protocol, which has byte frames.
* **C2** The host caches canonical forms and location chains per runtime (bounded, cleared on `register`). This caches
  the providers' pure answers only, never a policy decision (authorization caching stays open).
* **C3** `handle.transfer(r, principal)`: the handle belongs to the receiving principal's next context that uses or
  imports it; until then nobody but the new owner can claim it.
* **C4** `interfaces.laws` gives a list `[{law, result}]` in the laws' order (a record would lose the order).
* **C5** Extending E7: references of the calling provider's own types given as `via` in `allows` are taken as given,
  like its targets.
* **C6** Protocol v1: `canonicalize` and `parent` are answered at any time, even while the provider waits on a
  callback (they are pure and cheap; without this a location chain asked mid-callback deadlocks a provider that
  isn't `concurrent`).
* **C7** A non-concurrent provider that is re-entered (its own operation reached again through a nested call while it
  waits) is refused with the fault `failed` (`internal` for a pure function), never queued (queueing deadlocks).
* **C8** Provider authority exists only by `runtime.grant(provider, operation, policy)`, one policy per operation;
  `revoke` takes effect at the next decision, including inside running operations. No grant means a nested call with
  `authority: "provider"` is denied with a message naming `runtime.grant`.
* **C9** Runtime handles live for the execution that created them unless promoted (`handle.promote`, lifetime
  `"context"`); a converted resource's default parent is its source.
* **C10** `fail` can't raise `denied` or a fatal code, and marks its faults `origin: "program"`; the regular
  expression dialect and its limits are in spec/composition.md §7.2.
* **C11** (resolved 2026-12-15) Resource type names are per provider (spec/extension.md §5.1): a type's qualified
  name is `namespace:Short` (colon, not dot: the form of interface ids and of `archive:Member` in this spec, and
  `Ref<git:Session>` parses while `Ref<git.Session>` doesn't); its canonical name is the short name while unique,
  else the qualified one, so every existing program and policy is unchanged. Ambiguous short names are the fault
  `ambiguous`; providers keep seeing and giving their own short names (the host maps; the protocol is unchanged);
  short names may not contain a colon. Known cost: registering a second provider of a short name changes what
  policies see for the first one (a deny rule on the short name then fails open; documented). The names are part
  of the tables a registration publishes atomically (spec/embedding.md §6), and unregister recomputes them: a short
  name ambiguous between two providers is unique again once one of them is unregistered.

## Lisse UX (2026-12-14), spec/ux.md

Agreed with the user: four primitives (group, information, collection, action); information refreshed by reading
again after actions, watches shown as snapshots by the reference frontends; availability reported per action and
left to each frontend; the `ux` standard module in Python and JavaScript, then Python CLI and interactive frontends.

Taken while building (can be revisited):

* **U1** Node fields are closed records: a misspelt field is the fault `contract`, not a silent hint. `hints` is the
  open, frontend-specific part.
* **U2** `id` defaults to the title, lower-cased, spaces as `-`; a collection item's path segment is its key, not
  its node's id.
* **U3** An action's effect is an operation (called with one record) or a Lisse function (called positionally): the
  `ux` module tells them apart with a private native, `kind_of`. Fields typed with `Fn` would wrap the effect in a
  contract and hide its signature, so they are checked with a refinement.
* **U4** `ux.availability` is a domain decision like discover's, recorded in the audit with `hypothetical: true`.
  `#unknown` for a Lisse function, a standard or composite operation, or an unbound target; a deny while some
  required input is unbound is `#unknown` too (the policy may have failed reading it, and a failing policy denies).
  With the inputs (`ux.availability(a, values)`) it judges every invocation `effects` knows of in the action's
  Extension, so frontends can elevate an action that was `#unknown`.
* **U5** `#ask` actions run inside `extension.sudo` and the context's `approve` hook is the confirmation; the
  frontend asks only for `confirm: true`. Only the action's own Extension is elevated (built eagerly by
  `ux.perform`, so the hook sees its invocations), never the reads that located it.
* **U6** (adversarial review, 2026-12-14) Reads are read-only: they run under a restriction allowing only operations
  their providers declare `readonly` (new in the provider SDKs, manifests and policy requests). Without it, merely
  showing an experience could run any effect the policy allows. Collection items holding actions need a `key`
  (positions move between readings), and frontends run the node they found, never re-locating it by path.
* **Taken (2026-12-16)**: experiences per type: a type implements `std.ux:Experience` (`node()`), usually as a
  composite its provider or a host registers; `ux.for(r, fallback?)` gives r's node, and a collection's `item` may
  give an Extension giving a node (read read-only), so a search's results and a tag browser's items open as their
  type's node (tagging.typed_node, indexing.result_node).
* **Open**: experiences for interfaces (one for every resource implementing one); live watches in frontends; a web frontend;
  results of actions as nodes. (Pagination: `ux.page`, 2026-12-15: windows of a collection with a projection
  of columns, key filter and sort; `locate` builds only the item it finds.)

Dogfooding: the file explorer (examples/files: cu-fs + an experience + a generic web frontend, 2026-12-14). It
worked with no change to the four primitives. Fixed: cu-fs declared no operation `readonly`, so every read of an
experience over it was denied; `ux.resolve` now also gives `trail` (titles and kinds along the path), so a frontend
opened on a deep link can show breadcrumbs without reading again. Still open, in order of how much they hurt:

* **U7** (done, 2026-12-16: `ux.action({..., requires})`, an operation with its arguments bound or a list of them,
  judged in place of an effect that can't be judged ahead; spec/ux.md §2–3) Actions whose effect is a Lisse function (Edit, New file, Rename: almost every real action, as soon as it
  composes two operations or computes a target) are always `#unknown` before their inputs are given: a guest sees
  them enabled and is refused on submit. Possibly: an optional `ux.action({..., requires: fs.create @ {of}})`
  judged in their place, or `effects` of the function applied to placeholder inputs.
* **U8** (done, 2026-12-16: a policy's failure is told from its refusal; only a failure with an input pending is
  `#unknown`) U4's rule hides explicit denials: `fs.mkdir_in @ {of: here}` with `name` unbound is `#unknown` for a guest
  whose policy denies on the action alone. `_decide` (Python and JS) could tell "the policy answered deny" from "the
  policy failed", and only the latter be `#unknown`.
* **U9** An input's `default` is a value, never read: an Edit form can't be prefilled with the current content.
  The explorer uses a frontend hint (`prefill: {text: "content"}`, a sibling information's id). `default` could
  accept what `options` accepts (an Extension, read read-only).
* **U10** A stateless web frontend can't keep the node it showed: each request resolves the path again (keys make
  that the same file, but not the same node value). Recording that is fine for keyed items; worth a sentence in
  spec/ux.md §3 for HTTP frontends.
* **U11** A collection nested in a group puts its id in every path (`entries/docs/entries/a.txt`); the frontend
  skips collection segments in its breadcrumbs. No values have display types: a time is a number (the explorer
  formats it in Lisse; there is no date function in the standard library).
* **U12** After an action, a frontend can't know where the node it shows went (a rename, a delete): the explorer
  falls back to the parent on `not_found`. "Results of actions as nodes" (above) would cover it.

## Resolved gaps (2026-12-14)

* **An empty `traverse`/`sequence` without a dictionary is a Pure** (spec/dictionaries.md §2), no longer the fault
  `context`. It is `pure(value)` with the context left open, a return-type-polymorphic `pure` resolved dynamically:
  standard dictionary operations (and their `flat_map` results), the generic functions (with `ctx`, the other
  arguments' context, or the laws when there is none), a `do` block's bindings and final `<- e`, the executor
  (`execute`, continuations, `async.spawn`, `effects`) and checks against `Extension<T>` all resolve it with
  `d.pure`, so the laws hold. Chosen over inferring from `f`'s declared return type (rarely written; the everyday
  `e => fs.stat(...)` has none) and over a dynamic "enclosing do block" (not lexical); the do-block case is covered
  anyway because bindings go through the block's dictionary. Not silent: as data, against other types, as the
  first binding of an unnamed `do` block and inside a user's dictionary called directly, it fails (`type`,
  `contract`, `context`); `traverse(xs, f, ctx)` is unchanged. Not encodable (`unencodable`).
* **`A | B` is `Union(A, B)` in expressions too** (spec/syntax.md §3, precedence 7: tighter than comparisons, looser
  than `??` and arithmetic), not only in annotations, so type strings (read as expressions) such as a provider's
  `input: "{a: Str | Null}"` parse. `||` is unchanged. A nullable field stays required: `a: Str | Null` must be
  present, `a?: Str` may be absent, `a?: Str | Null` both (spec/types.md §1): records tell absent from null, so
  types do. Found on the way and fixed: a provider's pure function called without one of its optional fields
  faulted `internal` (the missing argument reached the input check); the field is now absent.
## Resolved (2026-12-14)

* **Cooperative scheduling of pure work** (spec/embedding.md §5.1). A long pure computation inside an Extension
  (a continuation's `map` over 100k rows, a recursive loop) used to block every other execution, task, timer and I/O
  of the event loop until it ended, and couldn't be cancelled except by `poll`. Decided: asynchronous executions are
  preempted by time slice, with no change to Lisse programs. The machine gained `call_sliced(f, args, deadline)` and
  `resume(paused, deadline)`: at its existing check point (every 1024 steps) it compares the clock to the deadline
  and, past it, returns a `Paused` holding its registers and explicit stack (suspended natives included). The
  executor (`steps`) runs continuations that way when given a `Turn` and yields `PAUSE`; the async driver awaits
  `asyncio.sleep(0)` (JavaScript: a macrotask) and resumes. The driver also yields after an invocation answered
  without waiting once the slice is spent. Only the outermost run pauses (a run nested in a native has host frames
  above it). Slice: `Runtime(slice=0.01)`, seconds, `None` to turn off; the synchronous `execute`, `run`, `call`
  never pause. Rejected: a step budget (time adapts to the host's speed and to slow natives), and pausing from
  `poll` (poll is per runtime, shared by sync callers that can't pause). Overhead: one clock read per 1024 steps
  and one event-loop turn per 10 ms; the machine's per-step check became one comparison against the next check point
  (it was a modulo), so a sliced run of a 100k-row map/reduce costs the same as a plain one (Python 0.454 s vs 0.449 s,
  JavaScript 216 ms vs 216 ms, best of 15).
## Resolved

* **Text, regular expressions, parsing and civil time are standard library (2026-12-15)**. spec/text.md. The file
  explorer's round 1 lacked them (examples/files/findings/REPORT.md); added, pure, in both languages:
  `regex` (`valid test search match match_at find_all replace split escape`), `text` (`normalize fold words slice
  index_of last_index_of codes from_codes pad_start pad_end repeat`), `parse_num` `parse_int` `parse_json`
  (`Option`/`Result`, never a fault on bad text), `parse` (parser combinators written in Lisse, in the prelude), and
  `time` (`civil from_civil format parse`). **Regex engine**: the intrinsics' Pike VM, not Python's `re` /
  JavaScript's `RegExp` behind a validator: both backtrack (exponential, unbounded but by killing the thread) and
  differ in details a validator would have to forbid one by one (`$` before a final newline, Unicode `\w`/`\b`, case
  folding, successive empty matches); the shared engine is linear, polls the deadline and gives the same results
  by construction. Its dialect gains, in the `regex` namespace only, named groups, `\b \B \A \z` and the flags
  `i` (Unicode simple case folding), `m`, `s` (leading `(?ims)` or scoped `(?i:...)`); the intrinsics keep the
  strict dialect cu-utils implements natively. No backreferences or lookaround (not linear). Patterns are strings
  (cached), not compiled values (no new opaque kind). Successive matches follow Python's `re` (3.7+). `text.fold`
  is NFKD + per-code-point `lower(upper(c))` + marks removed + NFC (no final sigma, so it is context-free).
  Portability: Unicode data is the platform's; Python 15.1 and Node 17.0 differ on code points assigned since.
  Breaking only for names: `text`, `regex`, `time`, `parse`, `parse_num`, `parse_int`, `parse_json` can no longer
  be host names or module names (locals still shadow them).
* **A clock: `time.now` (2026-12-16, done)**. Reading the time is an effect, so not a library function:
  `time.now()` is an Extension invoking the standard operation `time.now` (spec/text.md §7), supplied by the runtime
  (no provider needed) and decided like a provider's operation: action `time.read`, read-only (a read-only policy
  and a UX read allow it; a policy denying it makes a run reproducible), `denied` when refused; on a plain Host's
  runtime its `authorize` decides too. The embedder supplies the clock: `Runtime(clock=f)` / `new Runtime(host,
  {clock: f})` (default the system clock). Decided against the proposal: the result is a plain `Num` (seconds since
  1970, fractions allowed), not `{seconds: Num}`: the unit the rest of `time` uses, so `time.format(t)` takes it as
  it is, and nothing else would go in the record (no monotonic reading, no zone: the host's business). The name is
  `time.now`, not `std.clock`: the operation is named where programs see it, so policies and audits read
  `operation: "time.now"`. Tests: tests/test_clock.py (JavaScript against Python).

* **Unregistering providers and threads (2026-12-14)**. `Runtime.unregister(id)` (Python and JavaScript; spec/
  extension.md §2.1) undoes `register` all-or-nothing: it removes the provider's operations, pure functions,
  composites, resource types, implementations, conversions, the preferences naming it and the grants to its
  operations; releases the context-lifetime handles it issued; resets modules. It is **refused** while an execution
  that invoked one of the provider's operations is in flight (rather than waiting, which would deadlock a handler
  that unregisters, or letting the execution reach a provider the host is about to close); executions that never
  used it see it gone (`no_command`) from their next invocation. Threads (Python; spec/embedding.md §6): the runtime
  is safe to use from several threads without a global lock. What a registration changes is built aside under an
  administrative lock and published as one tables object (atomic swap); an invocation looks its operation up and
  marks its provider used under a small lock that unregister's check-and-swap also takes; modules load under the
  module table's lock (each once); the handle table has its own lock. Evaluation and execution state was already
  per call. Rejected: one lock serialising every entry point (simple, but it serialises long-running executions and
  deadlocks a handler that calls back into the runtime on another thread). `examples/notes/server.py` no longer
  holds a lock around requests (its deadline is per thread). Not done: free-threaded CPython; `Machine.steps` (the
  poll cadence counter) is shared best-effort.

* **Extensions written in Lisse offer interfaces (2026-12-15)**. spec/extension.md §4.1-§4.3, docs/PROTOCOL.md
  "Composites". (1) **A composite is called as an operation**: a function of one record, `@`-bound fields merged in,
  so `interfaces.resolve` binds `of` and a composite implementing a method receives `{of, ...args}` (a method of no
  arguments `{of}`), exactly as a native operation; nested `ctx.invoke` passes the record too (breaking: a nested
  call with only `of` used to pass the bare reference, and `resolve` used to give a zero-argument thunk, which made
  every composite method with arguments fault `arity`). A composite called directly with one non-record argument
  still gets it as is. (2) **Declarations**: `provider.composite(name, source, input, output, readonly, action,
  doc)` (the `composites = {name: source}` form still works). (3) **Read-only iff declared**: a composite isn't
  decided as a whole by the context's policy (each invocation inside is); one with a grant is decided by the
  restrictions around it (`as_provider` leaves them behind), so inside an experience's read a granted composite
  runs only if declared `readonly`, an ungranted one always runs with its invocations restricted. Rejected:
  deciding every composite invocation by the context's policy (every default-deny policy would have to learn each
  composite's name, and it adds nothing: what it does is decided anyway). (4) **Cross-provider implementations**
  were already allowed (open world); the type's own provider has no precedence: two implementations are
  `ambiguous` until `prefer`. (5) **`implements_any(source, interface, ops)`**: every type whose domain includes
  `source`; explicit implementations win, two wildcards are ambiguous, wildcards don't chain (matched against the
  pre-wildcard domain, so no fixpoint and no order dependence), expanded at each table build. (6) **Process
  providers** declare `composites` and `implements_any` in the manifest (optional fields, no version bump); Python
  `serve` and the Rust SDK emit them. JavaScript has no process protocol. (7) **`LisseProvider`** (Python, JS):
  a module (by name or text) as a provider in one call. Left open: `ux.availability` of a composite stays
  `#unknown` (it would need running it); a module loaded by name can't reach its provider's grant (use `source=`).
