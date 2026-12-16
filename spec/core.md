# Lisse Core: the canonical language

Status: stage 1 (2026-12-09). This is the portable computational protocol: every Lisse evaluator reads it, and
the surface language ([`syntax.md`](syntax.md)) is only one way to write it. Decisions marked
**(D*n*)** are listed in [`../docs/dev/LISSE-REPORT.md`](../docs/dev/LISSE-REPORT.md) §5 and may be revisited.

## 1. Programs

A program is `{"lisse": 1, "expr": E}`; `1` is the canonical version (D1). Evaluators accept the versions they know
and refuse others. APIs that take a bare expression don't wrap it.

Input JSON with a duplicate key in any object is refused (JSON parsers disagree on which one wins). Numbers must be
finite. Strings must not contain lone surrogates.

## 2. Expressions

| JSON | meaning |
|---|---|
| number, `true`, `false`, `null` | itself |
| string | an identifier |
| object | a record: each value is an expression; keys are literal field names |
| array `[h, ...]` with `h` one of the six special forms | that form |
| any other non-empty array `[f, a1, ..., an]` | application of `f` (an expression) to `a1..an` |
| `[]` | invalid (an empty list is `["list"]` or `["quote", []]`) |

The special forms, whose names are **reserved** (they can't be bound or used as identifiers):

| form | shape |
|---|---|
| `quote` | `["quote", datum]`: the datum, unevaluated (any JSON) |
| `fn` | `["fn", [param...], body]` or `["fn", [param...], body, {"returns": T}]` |
| `let` | `["let", {"name": expr, ...}, body]` |
| `letrec` | `["letrec", {"name": expr, ...}, body]` |
| `if` | `["if", condition, then, else]` |
| `match` | `["match", expr, [pattern, body], ...]` (at least one arm) |

A parameter is `"name"` or `{"name": "name", "type": T, "default": D}` (`type`, `default` optional). `"_"` as a
parameter binds nothing. Parameter names are distinct (`_` excepted). (D6) A part is absent only when its key is
omitted: `{"name": "x", "default": null}` has the default `null`.

Identifiers of the form `lisse:NAME` always mean the standard library's `NAME`: they can't be bound. Desugaring
uses them where a program has shadowed a library name it relies on (§7).

## 3. Evaluation order

* Application: the function expression, then the arguments, **left to right**; then the call.
* Records, `let` groups and `letrec` groups: in **code-point order of the keys**, whatever order the JSON had (D2).
* `if`: the condition, then exactly one branch. `match`: the subject, then the arms in order.

Ordinary application is eager. There is no implicit currying: calling a function with too few or too many arguments
is the fault `arity`.

## 4. Scope and binding

Lexical scope; bindings are immutable; inner bindings shadow outer ones.

* **`let` binds after evaluation.** Each initializer is evaluated in the scope *outside* the `let` (so in a group,
  initializers don't see each other, and `let x = x + 1` reads the outer `x`); then the names are bound for the
  body. (D3)
* **`letrec` binds before evaluation.** All names are introduced, uninitialized; the initializers are evaluated in
  key order in the extended scope, each name initialized as soon as its initializer returns; then the body. Reading a
  name before it is initialized is the fault `uninitialized`. Typical initializers are functions, which read the
  names only when called. (D4)
* **Name resolution**: local bindings, then the evaluation's own values, then the host's environment (host
  namespaces and constants: hosts may add names but not redefine the standard library's), then the standard
  library, then modules (the free names that remain, through the embedder's loader: spec/modules.md §3). An unbound
  identifier is the fault `unbound`. Resolution is lexical: a closure resolves free names in the environment it was made in, even
  when it is called from another evaluation.

## 5. Functions

`fn` makes a closure over the current scope. Calling it binds the parameters **left to right**:

1. the value is the next positional argument (or a named one from a partial application, §6); if there is none, the
   default `D` is evaluated; if there is no default, the fault `arity`;
2. if the parameter has a type `T`, `T` is evaluated and the value is checked against it (`contract` on failure;
   a function value may come back wrapped by a higher-order contract);
3. the parameter is bound.

`T` and `D` are evaluated in the closure's scope **extended with the earlier parameters**. That one rule gives
dependent contracts (`(n: Int, xs: Vector(n, Int)) => ...`). A parameter's `T` or `D` may read only earlier
parameters: reading itself or a later one is refused when the AST is validated, so the order is always parameter
order (D6).

With `{"returns": R}`, `R` is evaluated after the body, with all parameters bound, and the result checked against it.

A call in tail position (the body of a function, a branch of `if`, the body of `let`/`letrec`/a `match` arm, in
tail position themselves) does not grow the evaluator's continuation: tail calls run in constant space. Recursion
depth is limited by memory, not by the host language's stack.

## 6. Partial application

`["bind", f, {"name": value, ...}]` (surface `f @ {...}`) is an ordinary library function: it returns a function
with those named parameters bound, and never calls `f`. Binding a name that is already bound is the fault `rebind`;
a name `f` doesn't have is `arg`; `bind(f, {})` is `f`; binding a partial application merges into one. Calling the
result fills the remaining parameters positionally, in order. Contracts and residual signatures: stage 2.

## 7. Patterns

| pattern | matches |
|---|---|
| `"x"` | anything, binding `x` |
| `"_"` | anything |
| a number, `true`, `false`, `null` | an equal value of the same kind |
| `["quote", datum]` | a value equal to the datum (a function inside the value is simply unequal) |
| `["list", p1, ..., pn]` | a list of exactly `n` elements matching `p1..pn` |
| `{"k": p, ...}` | a record with at least those fields, matching |
| `["tag", "name"]` | a tagged value with that tag (payload, if any, ignored) |
| `["tag", "name", p]` | a tagged value with that tag and a payload matching `p` |
| `["check", T, p]` | a value conforming to the type `T` (evaluated in the scope outside the arm) and matching `p` |
| `["as", "x", p]` | a value matching `p`, binding `x` to all of it |

A pattern binds each name at most once. No arm matching is the fault `no_match`. Conditions in `if` must be Booleans
(the fault `type` otherwise): there is no truthiness.

## 8. Faults

A runtime failure is a **fault** `{code, message}`, not a value. `attempt(() => e)` (a library function) gives
`ok(v)` or `err({code, message})`. A program raises its own with `fail({code, message?})` (a library function,
spec/composition.md §7.1): `attempt` gives `err({code, message, origin: "program"})` for it, and the codes the host
reserves (`denied` and the never-caught ones below) can't be raised (`fail` with one of them is the fault `arg`). Codes are normative; messages are informational. Catchable: `type`, `no_field`,
`index`, `div_zero`, `overflow`, `no_match`, `arg`, `arity`, `contract`, `context`, `unbound`, `uninitialized`,
`no_equality`, `rebind`, `unencodable` (spec/values.md), and host failures (`denied`, `not_found`, `failed`, ...). Raised to the
embedder only (outside any evaluation): `bad_value` (a malformed value encoding, spec/values.md) and `module` (module
loading, spec/modules.md). Never caught: `cancelled` (the
embedder stopped the evaluation), `internal` and `bad_core` (interpreter safety).

The standard library also has the namespace `intrinsic` (`names`, `get`, `require`, `signature`): optional, typed,
pure functions the evaluator provides (digests, regular expressions, globs, line splitting), whose catalogue and
availability per evaluator are in spec/composition.md §7.2. Text, regular expressions, number and JSON parsing,
parser combinators and civil time are the namespaces `text`, `regex`, `parse` and `time` and the functions
`parse_num`, `parse_int`, `parse_json`: spec/text.md.

## 9. Termination and limits

Lisse does not guarantee termination and has no fuel. Time, memory, cancellation and isolation are the embedder's:
an evaluator offers a hook to stop an evaluation (`cancelled`), polled regularly. Hosts running untrusted programs
must use it, and bound memory by other means.

The canonical core has no depth limit: deep ASTs, data and recursion are evaluated without host recursion. The
**surface parser** (Python and JavaScript) has limits: source of at most 65536 characters, syntactic nesting of 100
(parentheses, blocks, `let` chains), and do blocks of at most 250 statements. Beyond those, or where the host's stack
runs out first (very long operator chains), parsing is a `ParseError` ("nested too deeply"), never a crash.

## 10. Surface notes that affect the core

Field access `x.name` is `["get", x, ["quote", "name"]]`, so `x.name(a)` reads the field and calls it: there are
no library methods (the user's decision). The pipeline `x |> f(a)` is `f(x, a)`, and `x |> f` is `f(x)`.

## 11. What the core does not have

Operators, field access, `@`, `do`, `??`, types, Plans and modules are not core forms: they are library functions
and desugarings. The canonical AST is not normalised or optimised by desugaring.
