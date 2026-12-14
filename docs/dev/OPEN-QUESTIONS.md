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

* (Twig) The old JavaScript evaluator is gone; Lisse's (`js/`) is complete, see [`PORTABILITY.md`](PORTABILITY.md).
* Watch/Promise are specified, not implemented (`await` needs a host with promises).
* `matches`, `glob`, `duration`, `bytes` from v1 not ported; no `to_text` printer.
* No cancellation mechanism yet (the `cancelled` fault code is reserved and fatal).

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
* **E9** The extension library is Python-only for now; the JavaScript evaluator has the rename only.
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
* **Open**: experiences registered by providers or for interfaces; live watches in frontends; a web frontend;
  results of actions as nodes; pagination.
