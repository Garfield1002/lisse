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
A closure's free host names (`content`, `now`) resolve where it is decoded. Not separately reviewed.

## Known gaps in the implementation

* The JavaScript evaluator (`js/twig.js`) evaluates cores only; the spec gaps it exposed are in
  [`PORTABILITY.md`](PORTABILITY.md), awaiting a spec revision.
* Watch/Promise are specified, not implemented (`await` needs a host with promises).
* `matches`, `glob`, `duration`, `bytes` from v1 not ported; no `to_text` printer.
* No cancellation mechanism yet (the `cancelled` fault code is reserved and fatal).
