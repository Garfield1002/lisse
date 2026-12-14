# Lisse effects: plans and host commands

Status: stage 4 (2026-12-09). Spec §26–§30. The embedding side (hosts, execution, limits) is in
[embedding.md](embedding.md).

## 1. Plans

A `Extension<T>` is an immutable value describing a computation that may interact with the host and would produce a `T`.
Building one performs nothing. Lisse has no way to run a plan: only the embedder's `execute` does (embedding.md §3),
so **pure evaluation can't perform an effect**. This holds by construction: a command value carries a name and types,
never the host's handler, and no library function interprets plans.

A plan is one of these nodes:

| node | built by | when run |
|---|---|---|
| `pure(v)` | `Extension.pure(v)`, `do Extension { v }` | gives `v` |
| `invoke(name, args)` | calling a host command | the host performs the command (authorized for the execution's context) |
| `map(p, f)` | `map(p, f)`, `Extension.map` | runs `p`, gives `f(result)` |
| `bind(p, f)` | `flat_map(p, f)`, a `<-` in `do` | runs `p`, then the plan `f(result)` (anything else: fault `context`) |
| `all([p...])` | `product(a, b)`, `sequence(ps)`, `traverse(xs, f)` | runs each plan **in order, left to right**; gives the list of results |
| `attempt(p)` | `attempt(p)` | runs `p`; gives `ok(result)`, or `err({code, message})` if a catchable fault stopped it |
| `check(T, p)` | checking a plan against `Extension<T>` | runs `p`, then checks the result against `T` (fault `contract`) |

A continuation (`f` above) is an ordinary pure Lisse function; it runs only when the result it receives exists, so a
plan's later steps can depend on earlier results (spec §28). Plans have no equality (fault `no_equality`).

`Extension` is a type constructor and a computational dictionary (spec/dictionaries.md): `pure`, `map`, `flat_map`,
`product`, `sequence` and `has` are its own; `apply`, `traverse`, `lift2`, `fold_m`, ... work through them. The
monad laws hold up to execution (same result, same invocations in the same order).

## 2. Inspection

`effects(plan)` gives `{known: [{cmd, args}...], dynamic: Bool}`: the invocations visible without running anything,
in execution order, and whether a continuation (`flat_map`) may add more. `map`, `attempt` and `check` hide nothing;
`all` is inspected left to right. Inspection is pure, and it never authorizes anything. A provider composite's invocation
(`std.frame`) is shown without its arguments and makes the result dynamic (spec/composition.md §4.1).

## 3. Host commands

A host registers commands (embedding.md §2). Each has a dotted name (`content.get`), an **input record type** and an
output type. Lisse code sees them as ordinary values:

* **namespaces are records** (decision D8): the command `content.get` is the field `get` of the record `content`,
  the host's environment entry. `content.nope` is the fault `no_field`. There are no namespace objects.
* **a command is a function of one record** that returns `invoke(name, args)`: `content.get({of: "a"})`. More than
  one argument is the fault `arity`, a non-record the fault `type`. The record is checked against the input type
  **when the plan is built** (fault `contract`; a closed record type refuses extra fields).
* **a command's parameters are its input record's fields**, so `@` binds them by name, and each bound value is checked
  against its field's type at once: `session.send @ {session: "t1"}` is a function of `{text}`. Binding a field twice
  is `rebind`, an unknown field `arg`. `sig` shows the remaining fields and `returns: Extension<output>`.
  A fully bound command is still a function: `(cmd @ {all fields})()` builds the plan.

So an operation's type is `Fn<A, Extension<B>>` (there is no separate `Callable` type). Twig's separate command-reference values are gone; a
command's identity is its name, which is what an `invoke` node holds.

## 4. Running a plan (summary; the embedder's side is embedding.md §3)

Nodes run one at a time, depth first, left to right. Each `invoke`:

1. counts against the execution's effect limit, if any (fault `effects`, fatal) and polls for cancellation;
2. finds the command in the executing host by name (fault `no_command` if it has none: a plan may come from
   elsewhere), and checks the arguments against its input type again;
3. is **authorized** by the host for the execution's context (fault `denied`); registration, inspection, `@`,
   type conformance and references grant nothing (spec §29);
4. runs the host's handler (its own failure is the fault `failed`, or the host's fault code);
5. reads the result by the declared output type (embedding.md §4) and checks it against that type
   (fault `contract`: the host's fault).

A fault stops the plan at once: no later invocation runs and nothing is rolled back (plans are not transactions).
`attempt` turns a catchable fault inside it into `err({code, message})`: language faults (`type`, `contract`, ...)
and host faults (`denied`, `not_found`, `failed`, ...) alike. Fatal faults (`cancelled`, `effects`, `internal`,
`bad_core`) are never caught; of these a host may raise only `cancelled` (embedding.md §2).

## 5. Resource references

`ref(type, id)` and `Ref<I>` are **host-provided**, present only when the host declares a domain (which resource
types implement which interfaces): `ref("doc:file", "a.md")` is a value with fields `type` and `ref`, equal to
another with the same two; `Ref` accepts any reference, `Ref<I>` one whose type is `I` or, by the host's declared
metadata, implements `I`. The domain is an immutable snapshot taken when the runtime is made (spec §32). A reference
grants nothing.

## 6. Not yet

* Encoding plans and their continuations (`$extension`, closures with captured environments): stage 5, with value
  encoding. Plans already hold only values that stage 5 will encode (names, records, closures, types).
* `Promise` / `await`, `Watch`, `Stream` (spec §30): specified as host-provided abstractions, not implemented.
* Concurrency inside `all` (always sequential; a host opt-in would change traces).
