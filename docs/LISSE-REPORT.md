# Lisse: Phase 0 report (2026-12-09)

> Historical. Twig 2's files referenced here (`twig/`, `js/twig.js`, `docs/SPEC.md`, the old `PORTABILITY.md`) were
> removed in stage 5; they are at the local git tag `twig2-reference`.

Twig 2 is renamed **Lisse** and repositioned as an independent, embeddable functional language for composing
capabilities across independently developed applications and plugins. This report reviews what Twig 2 already
has against the Lisse specification (the user's "Lisse — Language Design and Implementation Specification", not
stored in the repo; section numbers below, **§n**, refer to it), and sets the migration plan.

## 1. Current implementation state (Twig 2, commit `37d9201`)

| area | state | size |
|---|---|---|
| spec | `docs/SPEC.md` (17 sections, one round of user decisions), `docs/PORTABILITY.md` (~20 gaps found by the JS port) | 1300 lines |
| Python | lexer + parser → core, validation, evaluator, ~80 built-ins, runtime contracts incl. higher-order `Fn`/`Plan`, `@` with residual `sig`, `do` over 5 built-in contexts, Plans (inspect/execute, host only), host boundary codec, value encoding incl. closures, best-effort static checker with `strict`, REPL | 5000 lines |
| JavaScript | evaluator for cores, same fixtures, 2000-core differential test with 0 disagreements | 2700 lines |
| tests | 66 unit tests (laws, serialization, security, two adversarial review rounds) + 280 conformance cases | all green |

## 2. Where the Lisse spec supersedes Twig 2

### 2.1 The canonical AST (§4–§9): the largest change

Twig's core is a **surface-shaped** AST with ~30 forms (`lit`, `record`, `tag`, `call`, `method`, `partial`, `.`,
`?.`, `??`, `and`, `+`, `do`, `strict`, ...), types as a separate JSON type language, and a `["twig", 2, e]` wrapper.

Lisse's canonical AST is a **minimal calculus**: JSON scalars self-evaluate, a string is an identifier, an object is
a record whose values are evaluated, an array is an application unless its head is one of **six special forms**
(`quote fn let letrec if match`). Operators, field access, `@`, `do`, `??`, type construction and Plan construction
are all ordinary functions after desugaring. So:

* the evaluator is rewritten against the new core (the old one is organised per form);
* the parser is kept, and a **desugaring pass** lowers what it builds into the canonical AST;
* the JS evaluator is rewritten against the new core too (much smaller: six forms);
* fixtures are migrated: sources stay, frozen cores are regenerated, expected results mostly stay.

### 2.2 Fuel removed (§3)

Twig charges fuel everywhere, measures value sizes, caps depth at 200 and makes resource exhaustion a fatal fault;
its fixtures pin fuel use; PORTABILITY.md proposes a normative fuel schedule. **All of this goes**: termination is
not guaranteed, limits belong to the embedder. What replaces it is an embedding-level policy (a cancellation /
deadline hook polled by the evaluator, optional host caps on effects executed), explicitly outside the semantics.
`conformance/limits.json`, the fuel parts of PORTABILITY.md, and the size accounting in `eval.py`/`twig.js` are
dropped. Value nesting limits for encoding/decoding untrusted JSON stay as **codec** limits.

### 2.3 Recursion (§10–§11)

Twig has none (`let` is not recursive, self-application is bounded by fuel). Lisse adds `letrec` (mutually
recursive groups), and wants tail calls and recursion that don't depend on the host stack. That is an evaluator
architecture change: the new evaluator is a **CEK-style machine with an explicit continuation stack**, so tail calls
run in constant space and non-tail recursion is limited by memory, not by Python's or JS's call stack. Built-ins that
call functions (`map`, `filter`, `reduce`, ...) move into a **Lisse prelude** (as §22/§44 ask), so they don't
re-enter the host stack either.

### 2.4 Types are values (§14–§20)

Twig's types are JSON in the core (`["fn", params, ret_type, body]`), checked by a `Conformer`. In Lisse, type
expressions are ordinary expressions evaluated to immutable **type descriptor values**: `List<Int>` is
`["List", "Int"]`, `check(v, T)` is a function, constructors are functions returning descriptors. New on top of
Twig's structural types: **nominal** types, **refinements**, **dependent contracts** (annotations that mention
earlier parameters, return types that mention inputs), dependent **partial application**, recursive types. The
`Conformer` (structural checks, higher-order `Fn`/`Plan` wrappers, blame) is kept and re-pointed at descriptors.

### 2.5 Dictionaries are user values (§21–§25)

Twig's five contexts are built into the interpreter and selected by kind/tag; users can't add one. Lisse makes a
computational dictionary an ordinary record of functions (`{pure, map, flat_map}`), and `do M { ... }` must work for
a user's `M`. The standard dictionaries become Lisse values; generic algorithms (`sequence`, `traverse`, `apply`)
move into the prelude, written in Lisse; `do` desugars into calls of the block's dictionary, held in a hygienic
variable so the context is preserved throughout the block.

### 2.6 Modules (§34–§37)

Twig has none. Lisse: a module is the record of its top-level bindings; aliases are `let`; the host supplies module
resolution. New code.

### 2.7 Grovy's place

Twig was designed as Grovy's language (Grovy-flavoured examples, `ref("grovy:page", …)`, the command table shaped
like Grovy's). Lisse is general-purpose: Grovy becomes a consumer, and the phase 6 demonstration must not mention it.
The host contract keeps its shape (commands, constants, executor) but host namespaces become ordinary records of
command functions, the same thing as modules.

## 3. What is retained

| retained | as | notes |
|---|---|---|
| tagged `some/none`, `ok/err`, `known/unknown`; `null` is data; faults vs values; `attempt` | unchanged | §23 restates Twig's decisions 1, 3 |
| heterogeneous equality (`1 == "1"` is false), structural equality, functions have no equality | unchanged | §38 |
| strict Booleans, no truthiness | unchanged | §39 |
| `??` on values only, `?.` one step | unchanged | §40, decision 7e |
| `@` by name, residual signatures, `rebind`, normalisation `(f @ a) @ b = f @ (a ∪ b)`, no currying | kept, extended with dependent contracts | §13, §18 |
| `do` semantics: final expression lifted, final `<-` continues, no flattening, discard `_ <- m`, explicit context | kept; desugaring changes | §25 |
| Plans: `pure/invoke/map/bind/all/attempt/check` nodes, inspection (`effects`), host-only execution with the caller's identity, no transactions | kept | §26–§29 |
| Callable = `Fn<A, Plan<B>>`, command references, Promise awaited in Plan, Watch not a Monad | kept | Twig decisions 4–6 = §27, §30 |
| host boundary codec (`from_host`, read by declared type, nothing invented) | kept | §41 |
| value encoding: `$`-escaping records, `$tag`, `$fn` with captured free locals, `$cmd`, `$partial`, `$plan`, authority flag | kept, extended (graphs, types) | §42 |
| numbers (one representation, exact-integer overflow checks, JS `String(x)` formatting), code-point strings, canonical `dumps` | kept | §43 |
| lexer, most of the parser, the `_` placeholder rule | kept; parser output goes through the new desugaring | |
| string/list/record built-ins (behaviour in PORTABILITY.md P-lib) | kept as primitives | renamed where operators become functions |
| conformance fixtures, law tests, serialization and security tests, review regression tests | migrated | fuel-dependent cases dropped |
| `MockHost`, fixture host, REPL | kept | |

## 4. Migration strategy

1. New package **`lisse/`** next to `twig/`. Reused modules are copied over and adapted; `twig/` and `js/twig.js`
   stay frozen as reference until `lisse/` passes the migrated fixtures, then they are removed (one commit, easy to
   revert). No in-place rewrite, so the repo stays green at every commit.
2. The canonical AST is specified first (`spec/core.md`), then the Python evaluator is written against it and tested
   directly on canonical JSON (no parser), then the parser's output is lowered to it, with tests that surface and
   canonical evaluation agree.
3. Fixtures move to `conformance/` in a new format (`source`, frozen `canonical`, expected `value`/`fault`).
4. Spec documents move to `spec/` (`language.md`, `core.md`, `types.md`, `effects.md`, `json.md`, `modules.md`,
   `embedding.md`) as each phase lands. `docs/SPEC.md` (Twig) stays until then, marked superseded.
5. Names: package `lisse`, CLI `python3 -m lisse` (`lisse run|check|repl|format`), extension `.lisse`. The repo
   directory stays `~/dev/twig-next` for now (renaming it is the user's call; nothing depends on the name). Nothing is
   published; package-name availability is not checked until publishing is on the table.

## 5. Decisions I'm taking (open in the spec; each will be recorded in `docs/OPEN-QUESTIONS.md`)

The spec lists these as open (§56) and says to document a choice rather than stop. Each can be revisited.

1. **Canonical AST envelope and version.** A program is `{"lisse": 1, "expr": E}` (a module:
   `{"lisse": 1, "module": NAME, "body": E}`); bare expressions are accepted by the API. Canonical version `1`.
2. **Record evaluation order** (§7): record values and `let`/`letrec` groups are evaluated in **code-point order of
   their keys**, never host order. Duplicate keys in canonical JSON are rejected (the loader detects them).
3. **`let` binds one or more names** in an object, non-recursively (`["let", {"x": e}, body]`); every initializer
   sees only the outer scope. **Destructuring `let` desugars to a one-arm `match`** (a mismatch is the fault
   `no_match`), so the core `let` stays names only. `let x: T = e` desugars to `["let", {"x": ["check", e, T]}, …]`.
4. **`letrec` initialization**: all names are introduced uninitialized, initializers run in key order and each name
   is initialized as soon as its initializer returns; reading a name before that is the fault `uninitialized`.
5. **Patterns** (canonical): `"x"` binds, `"_"` matches anything, numbers/bools/null match equal values,
   `["quote", data]` matches equal data, `["list", p...]` a list of that length, `{k: p}` a record with at least
   those fields, `["tag", "name"]` / `["tag", "name", p]` a tagged value, `["check", T, p]` a value conforming to the
   type value `T`, `["as", "x", p]` binds the whole.
6. **Function signatures** (canonical): `["fn", [param...], body]` or `["fn", [param...], body, {"returns": T}]`;
   a param is `"x"` or `{"name": "x", "type": T, "default": D}`. `T` and `D` are expressions evaluated **lazily**,
   in the closure's scope extended with the earlier parameters: at call time, at `@` time for bound parameters, and
   by `sig` when their dependencies are bound. That single rule gives dependent contracts and dependent residual
   signatures; a contract that mentions a later parameter or itself is rejected when the function is built
   (forward/cyclic dependency), so evaluation order is always parameter order.
7. **Method syntax** — *superseded by the user's answer: no library methods; `x.name` is always a field, `x |> f(a)` is `f(x, a)`.* Original proposal (§9, the one real ambiguity): the spec's own examples need both `M.flat_map(m, f)` (a field of a
   dictionary) and `xs.reduce(...)` (a library function on a list). Rule: **`r.name(args)` on a record reads the
   field and calls it; on any other kind of value it calls the standard library's `name` with the receiver first.**
   Chosen by the receiver's kind, never by whether a field exists, so it is not a fallback. Canonically it is the
   ordinary library function `["method", recv, ["quote", "name"], args...]`, not a special form. (This departs from
   the spec's table, which writes `xs.map(f)` as `["map", "xs", "f"]`: that static desugaring would make
   `content.get(r)` and `foo.bar(1)` call the library's `get`/`bar`.) Plain `x.name` is always `get`.
8. **Host commands and modules are records.** A host namespace (`content`) is a record of command functions (nested
   for dotted names); a command function's identity is its qualified name. Name resolution: locals, then the
   environment the host supplies (modules, namespaces, constants), then the standard library.
9. **Type constructors carry their dictionaries.** `Option`, `Result`, `List`, `Plan`, `Known` are each one value:
   callable as a type constructor (`Option(Int)`) and holding its computational dictionary as fields
   (`Option.pure`, `Option.flat_map`), so `do Option { 42 }` and `x: Option<Int>` name the same thing without two
   meanings. Used where a type is expected, a constructor means its default instantiation (`List` = `List<Any>`).
   User dictionaries are plain records and work everywhere a dictionary does.
10. **Record-shaped types**: a record whose values are types, used where a type is expected (an annotation, `check`),
   is a closed structural record type; `Record({...}, {open: true, optional: ["b"]})` is the explicit form and the
   surface `{a: Int, b?: Str, ...}` desugars to it. A list of types likewise means a tuple type.
11. **Recursive types**: `Lazy(() => T)` is a type descriptor forced when a value is checked against it; the
   recursive `Tree` example writes `List<Lazy(() => Tree(T))>` (a surface sugar can come later). It handles
   non-regular recursion too, and serializes like any closure.
12. **Type equality**: structural over descriptors; nominal types by identity string (+ representation); a
   descriptor containing a function (refinement predicate, `Lazy`) has no equality, like functions (fault).
13. **Nominal types**: `nominal(id, T)` is a descriptor that is also a constructor: `SessionId("s1")` checks `T` and
   brands the value; `check(v, SessionId)` accepts only values branded with that id; `unbrand(v)` gives the payload.
   Branding grants nothing.
14. **No mandatory static checker in phase 1–2.** Twig's checker works on JSON types; with types as runtime values
   it must be rebuilt (closed type expressions can be evaluated ahead of time). Until then, `strict` is not offered
   rather than claiming guarantees it can't give.
15. **CLI and effects**: `lisse run f.lisse` evaluates and prints the value; if the value is a Plan it **does not**
   execute it unless `--execute` is given with a host. Execution is always intentional.

## 6. Questions for you (answered 2026-12-09: no library methods; messages not normative; directory renamed to `~/dev/lisse`; see OPEN-QUESTIONS.md)

1. **Method syntax** (decision 7). Recommend the receiver-kind rule above. Alternative: drop library methods
   (`xs |> map(f)` instead of `xs.map(f)`), so `.` only ever means "field". It is the simplest rule but loses
   `text.upper()`-style code.
2. **Fault messages and record field order** were the open Twig questions; with fuel gone the first stays
   (recommend: codes normative, messages informational) and the second is settled by decision 2.
3. **Renaming the directory** `~/dev/twig-next` → `~/dev/lisse`: harmless, but your tooling may point at it.

## 7. Risks and trade-offs

* **Performance.** A CEK machine in Python and a Lisse prelude for `map`/`filter` are slower than the Twig evaluator
  (maybe 3–10×). For a composition language this is acceptable; hot primitives can become native later without
  changing semantics. Immutable lists make `acc + [x]` loops quadratic; the prelude uses native list builders where
  that matters.
* **Without fuel, untrusted code can loop or allocate without bound.** The evaluator offers a cancellation hook and a
  step callback; real isolation (time, memory) is the embedder's job, and the docs must say so plainly.
* **Lazy, dependent contracts** make error timing depend on when a contract is first needed; the spec fixes the
  points (call, `@`, `sig`) to keep Python and JS identical.
* **Types as runtime values** make a static checker harder. Strict mode returns later, smaller and honest.
* **Two evaluators** double every semantic change; the conformance suite and the differential test are what keeps
  them aligned, so they move first.

* **CPython's cyclic GC on deep continuations** (found in stage 2): a check or recursion 100k levels deep keeps
  ~100k generator frames alive, and full collections make it ~3× slower than linear (6.3s vs 1.9s with GC off).
  Not specific to types. A host can tune `gc` around long runs; the library doesn't touch global GC settings.

## 8. Implementation order

| stage | content | done when |
|---|---|---|
| 1 | canonical core spec; Python CEK evaluator (6 forms, records, closures, `letrec`, TCO); minimal primitives; desugaring from the parser; surface ≡ canonical tests | factorial(100000) runs; all core fixtures pass; surface and canonical agree |
| 2 | type descriptors, contracts, nominal, refinement, `Lazy`, dependent signatures, `@` with residual/dependent contracts, higher-order contracts | `Vector(n, T)`, `replicate`, dependent `transfer @ {replace: false}` |
| 3 | dictionaries as values, prelude in Lisse (`map`, `sequence`, `traverse`, ...), `do` desugaring, user-defined dictionary demo, law tests | a user `State` monad in `do` and `sequence` |
| 4 | Plans, host records of commands, mock executor, context propagation, output contracts, embedding API, cancellation hook | Twig's plan fixtures pass |
| 5 | modules and resolution, value encoding with graphs (recursive closures), versioning; JS evaluator on the new core; differential test | 0 disagreements |
| 6 | an independent plugin demo app (no Grovy) | the transfer example across three providers |
| 7 | Grovy integration proposal (document only) | |

Each stage ends with the full suite green, an adversarial review of the stage, and a commit.
