# Twig v2: language specification

Status: **Phase 0 draft** (2026-12-09), with the first round of decisions taken (listed in
[`OPEN-QUESTIONS.md`](OPEN-QUESTIONS.md), with what is still open). The **(P*n*)** marks name those decisions. Nothing here is integrated with Grovy.

> Rich semantics. Pragmatic typing. Composable effects. Explicit authority.

The guiding principle: **a higher-kinded semantic model without a higher-kinded static type system.** Functor,
Applicative and Monad are runtime dictionaries selected by a value's computational context; the static checker only
has to understand first-order types, and refuses nothing it cannot prove wrong.

## 0. Reading guide

| § | topic |
|---|---|
| 1 | What changes from v1, and why |
| 2 | Values |
| 3 | Types, gradual checking and contracts |
| 4 | Surface syntax |
| 5 | Core (canonical AST) |
| 6 | Evaluation: environments, faults, equality, numbers |
| 7 | Functions, parameters and partial application (`@`) |
| 8 | Computational interfaces (Functor, Applicative, Monad) |
| 9 | `do` notation |
| 10 | Generic algorithms (`sequence`, `traverse`) |
| 11 | Effects: Callables and Plans |
| 12 | The host contract |
| 13 | Authority and security |
| 14 | Resource accounting |
| 15 | Serialization and portability |
| 16 | Laws and observational equivalence |
| 17 | Worked examples (each is a conformance fixture) |

## 1. What changes from v1, and why

v1 (Grovy branch `twig`, `grovylib/twig.py`) is a CEL-like pure expression language: `null` *is* None, and `Err` and
`Unknown` are **absorbing values**: `unknown + 1` is that Unknown, `[1, 0].map(1 / _)` is `[1, Err]`, and `&&`/`||`
use CEL's commutative absorption. That model is pleasant for one-line filters but it cannot carry the v2 requirements:

* **Nested monads are unrepresentable.** With `Option<T> = T | null`, `some(none)` and `none` are the same value, so
  "a plain final expression means lift" and "`<- e` means continue" could not be told apart by their results, and
  `flat_map(pure(x), f) ≡ f(x)` fails for any `f` that inspects absence.
* **Absorbing errors break laws.** If `pure(u) = u` for an Unknown `u`, then `flat_map(pure(u), f) = u ≠ f(u)` for a
  non-strict `f`.

So v2 makes three representation changes (all **P1**):

1. **Option, Result and Known are tagged unions**: `#some(x) | #none`, `#ok(x) | #err(e)`,
   `#known(x) | #unknown(r)`. They nest. `null` is an ordinary scalar (JSON's), distinct from `#none`.
2. **Runtime failures are faults, not values.** Division by zero, a missing field, a contract violation abort the
   evaluation (like an exception). The evaluation boundary turns a fault into `#err({code, message})`; inside the
   language, `attempt(() => e)` does the same. Resource exhaustion (fuel, size, depth, deadline, effects),
   cancellation and interpreter safety violations (a malformed core, an internal error) are **fatal**: not catchable
   by anything.
3. **Unknown no longer propagates silently.** `#unknown(r) + 1` is a type fault; to compute through Known, use `map`,
   `do`, `?.` or `??`. Equality stays ordinary equality (`#unknown(r) == "busy"` is `false`): whether a *proposition*
   is known is a separate question, answered by computing in Known and reading the result with `decide` (§13.1).

The resulting division of labour (decided 2026-12-09):

| abstraction | responsibility |
|---|---|
| `Fn` | pure computation (a Callable is only `Fn<A, Plan<B>>`) |
| `Plan` | effect description and composition: the one effect-sequencing mechanism |
| `Promise` | an eventual outcome, awaited inside a Plan |
| `Watch` | reactive state: `map`, `zip`, later `switch_map`; not a Monad |
| `Stream` | byte history |
| `Ref` | resource identity |
| interfaces | behavioural contracts (host-registered) |
| monads | algebraic composition (built-in dictionaries) |

Kept from v1: the lexer and literal syntax, numbers (IEEE doubles with exact-integer overflow checks), canonical
`dumps`, code-point strings, the syntactic `_` placeholder, `|>`, method sugar for built-ins, a fuel model that
charges allocation, the JSON S-expression core with a version, and "built-ins are only ever added".

What v2 adds: tagged unions in general, type annotations and contracts, first-class built-ins, named partial
application `@`, `do` notation over runtime dictionaries, Plans as effect descriptions, a host contract, and
serializable closures.

The biggest mechanism **removed** (§11.1): `Callable<A, B>` is not a value kind of its own. It is the type
`Fn<A, Plan<B>>`. A host command is just a function whose body is "invoke me"; a user's composite command is an
ordinary closure that returns a Plan. Constructing a Plan is pure, so every function is pure.

## 2. Values

Every runtime value has exactly one **kind**:

| kind | examples | notes |
|---|---|---|
| null | `null` | JSON's null: "no value here" in data. Not `#none`. |
| bool | `true` | |
| num | `1`, `2.5` | IEEE double; *integer* = integral and within ±(2⁵³−1) (§6.5) |
| str | `"héllo"` | sequence of Unicode code points; lone surrogates become U+FFFD on input |
| list | `[1, 2]` | immutable, ordered; tuples are lists |
| record | `{a: 1}` | immutable map from string keys; iterated in code-point key order |
| tagged | `#circle(2)`, `some(1)`, `none` | a tag name and at most one payload value |
| function | closures, built-ins, command references, partial applications, contracted functions | §7 |
| plan | `content.get({of: r})` | an effect description, §11 |
| context | `Option`, `List`, `Plan` | a computational dictionary, §8 |
| namespace | `content` | a host prefix under which commands live, §12 |
| ref | `{type: grovy:page, ref: "p1"}` as a typed reference | a resource *name*, no authority, §12.3 |
| handle | a Stream, Writer, Watch, Promise, Resolver given by the host | opaque; may carry authority, §13 |

**Tuples** are lists; the type `[Int, Str]` constrains length and positions. **Maps** with string keys are records;
`Map<V>` and record types are two static views of one runtime kind (**P12**: no non-string keys yet).

**Tagged values.** `#name` (no payload) and `#name(v)` (one payload; use a record or tuple for more). Tags are
structural: `some(1)` *is* `#some(1)`, and a user's `#some(1)` is an Option. The built-in tags and their helpers:

| union | variants | helpers |
|---|---|---|
| Option&lt;A&gt; | `#some(a)`, `#none` | `some(a)`, `none` |
| Result&lt;A, E&gt; | `#ok(a)`, `#err(e)` | `ok(a)`, `err(e)` |
| Known&lt;A&gt; | `#known(a)`, `#unknown(r)` | `known(a)`, `unknown(r)` |

The distinctions the language preserves, in one table:

| question | representation |
|---|---|
| "statically, anything" | the type `Any` (no runtime trace) |
| "nothing in this JSON slot" | `null` |
| "absent, and we know it" | `#none` |
| "we don't know right now" | `#unknown(reason)` |
| "this computation failed, as data" | `#err(e)` |
| "this evaluation went wrong" | a fault (not a value; `attempt` reifies it as `#err`) |

## 3. Types, gradual checking and contracts

### 3.1 The type language

```
T ::= Any | Null | Bool | Num | Int | Str
    | List<T> | Map<T> | [T, ...]                    tuple
    | {a: T, b?: T}  | {a: T, ...}                   closed record | open record (... = other fields allowed)
    | Option<T> | Result<T, E> | Known<T>
    | Fn<A, B> | (A, B) -> R                         one parameter | several
    | Callable<A, B>   = Fn<A, Plan<B>>              an alias, not a kind (§11.1)
    | Plan<T> | Ref<I> | Watch<T> | Promise<T> | Stream
    | #tag | #tag(T) | T | T                         tagged variants and unions
```

Omitted parameters default to `Any`: `List` = `List<Any>`, `Fn` = `Fn<Any, Any>`, `Ref` = `Ref<Any>`,
`Callable` = `Callable<Any, Any>`. A `Ref<Any>` value still carries its concrete type at runtime.

Not included (and not planned without a concrete need): structural subtyping beyond record width, user-defined
generics, type inference across functions, recursive types, higher-kinded types, dependent types. `Option<T>` is
an *alias* for `#some(T) | #none`; the checker knows the three standard unions by name.

### 3.2 Gradual semantics

Unannotated code is valid and runs. Annotations add **contracts**, checked at runtime **always**, whatever the static
checker concluded:

* parameter annotations on entry, a return annotation on exit, `let x: T = e` on binding, `p: T <- e` in `do`;
* binding with `@` checks the bound value against the parameter's type at binding time (§7.3);
* `Fn<A, B>` contracts on a function value **wrap** it (a higher-order contract): the wrapper checks `A` on each call and
  `B` on each result, and blames the caller or the function accordingly (the fault message says which). When applied,
  the contract must be able to describe the function: as many parameters as it takes (defaults may be left out), and
  for a command one record whose fields it still takes. Contract parameter *i* is the function's parameter *i*,
  matched by name when bound with `@`; a contract's own parameters are all that `@` and `sig` see through it;
* `Plan<T>` contracts wrap the plan: `T` is checked on its result when it is executed;
* every other type is checked structurally, deeply, charging fuel for what it visits.

`Any` is an escape hatch from **static precision**, never from runtime semantics: a value typed `Any` is still checked
by every contract it meets, every operation still type-checks its operands, and authority, limits and purity are
unaffected (they never consult types).

A contract is the same check whether or not a type was written: `(x: Int) => x * 2` and `x => x * 2` give the same
result on every input where the first doesn't fault. Annotations can only *add* faults (§16, "gradual guarantee").

### 3.3 The checker: three verdicts

`check(core, env_types, strict=False)` is a best-effort static pass returning diagnostics, each classified as:

| verdict | meaning | gradual mode | strict mode |
|---|---|---|---|
| **proven** | the property holds on every run | silent | silent |
| **refuted** | it can never hold (`"a" * 2`, a field absent from a closed record, binding a name the function doesn't have) | error (a **warning** in code that may not run: a `?:` branch, a `match` arm, the right of `&&`/`\|\|`/`??`, what follows a bind in `do`; and for an always-false `==` between incompatible types, which doesn't fault) | error |
| **residual** | it depends on values the checker can't see (`Any` flowing into `Int`) | allowed; a runtime contract enforces it | error |

**Strict contexts (P13).** `strict` before an expression, or `check(..., strict=True)` from a host, rejects residual
obligations in that expression. Runtime contracts still run there (static checks never replace runtime ones).

The checker never refuses what it can't prove wrong in gradual mode, terminates on every core (no recursion, a step
cap), and treats every unannotated parameter as `Any`.

## 4. Surface syntax

The text syntax desugars to the core (§5); the core is what is checked, stored, shipped and evaluated.

```
literals     1  2.5e3  "s" 's'  true false null  [1, 2]  {a: 1, "b c": 2, name}
tags         #circle  #circle(2)  some(1)  none  ok(x)  err(e)  known(x)  unknown(r)
access       r.f   t.0   xs[i]   r?.a?.b         (?. = optional access, one step: §6.6)
calls        f(a, b)   xs.map(f)   ns.cmd({...})  (method sugar: built-ins, namespaces, contexts: §6.7)
lambdas      x => e   (x, y) => e   (x: Int, n: Int = 1): Int => e   ({a, b}) => e   ([x, y]) => e
placeholder  _.cpu > 50   xs.map(_ * 2)                                  (v1's syntactic rule, §4.2)
binding      let x = e; body       let x: Int = e; body
partial      f @ {a: 1}                                                  §7.3
pipeline     x |> f        xs |> take(5)
condition    c ? a : b
match        match e { some(x) => .., #circle(r) => .., 0 => .., _ => .. }
test         e is some      e is #circle
default      e ?? d                                                      §6.6
do           do { x <- m; let y = f(x); g(y); x + y }   do Option { 42 }  do { x <- m; <- k(x) }
strict       strict e
comments     // to end of line
```

### 4.1 Precedence, loosest first

`let`, lambdas, `do`, `strict` · `|>` · `?:` · `||` · `&&` · `== != is` · `< <= > >=` · `??` (right-assoc) ·
`+ -` · `* / %` · unary `! -` · postfix (`.f`, `?.f`, `[i]`, `(args)`, `@ operand`).

`@` is **postfix**, at the level of calls: `add @ {a: 1}(10)` is `(add @ {a: 1})(10)` and `session.send @ {session:
"t1"}` binds to `session.send`. Its operand is a *primary* (a record literal, a name, or a parenthesized expression):
`f @ cfg.opts` is `(f @ cfg).opts`; write `f @ (cfg.opts)`. Since `|>` is looser, `x |> f @ {a: 1}` is
`(f @ {a: 1})(x)`.

`<-` is one token: `a<-1` is a parse error outside `do` ("write `a < -1`").

### 4.2 The placeholder `_`

Unchanged from v1 (Grovy `DESIGN.md` → "twig"): `_` turns the innermost enclosing **boundary** into `_ => …`.
Boundaries: a built-in's function parameter (`map filter flat_map sort_by any all count group_by find` their 2nd
argument, `reduce` its 3rd, `traverse` its 2nd, both of `compose`'s), every argument of a call to anything else
(including a method call whose name isn't a built-in, e.g. a command), and the applied right side of `|>`; otherwise
the whole expression. A built-in's value arguments, a method receiver and the operand of `@` are
transparent: `xs.map(add @ {a: _})` is `xs.map(x => add @ {a: x})`. Errors, as in v1: `_` inside an explicit lambda's
body, in a `let` value, a bare `_` where a function is expected. New: **a `_` that would expand at or beyond a `do`
block is a parse error** (a restriction for now, not an ambiguity: `_ <- m` is a discard pattern, `some(_)` an
expression); a boundary inside the block keeps its own (`do { x <- m; xs.map(_ + x) }` is fine), and named variables
follow ordinary lexical scoping across blocks.

## 5. Core

A program is `["twig", 2, expr]`. A JSON string is a **variable**; a number, bool or null is itself; everything else
is `[head, ...]`:

| form | meaning |
|---|---|
| `["lit", json]` | constant JSON data (strings, lists, records written as literals) |
| `["list", e...]`, `["record", [k, e]...]` | construction |
| `["tag", name, e?]` | tagged value |
| `["fn", [param...], ret_type \| null, body]` | closure; `param` = `[pattern, type \| null, default \| null]` |
| `["call", f, e...]` | application (f any expression; built-ins are variables) |
| `["method", recv, name, e...]` | `recv.name(e...)`: member of a namespace/context, else built-in `name(recv, e...)` |
| `["partial", f, e]` | `f @ e` |
| `[".", e, name \| index]`, `["?.", e, name \| index]`, `["index", e, i]` | access |
| `["??", a, b]`, `["and"\|"or", a, b]`, `["not", e]`, `["neg", e]`, `[op, a, b]`, `["if", c, a, b]` | operators |
| `["let", pattern, type \| null, value, body]` | local binding (not recursive) |
| `["match", e, [pattern, body]...]`, `["is", e, tag]` | tagged dispatch |
| `["do", ctx \| null, S]` | monadic block, `S` below |
| `["strict", e]` | strict-checking marker; evaluates `e` |

Patterns: a name, `"_"`, `["tuple", p...]`, `["fields", [k, p]...]`, `["tag", name, p?]`, `["lit", json]`.

Do statements nest (so a continuation is a sub-tree, never a copied list):
```
S ::= ["bind", pattern, type|null, e, S]   p <- e; ...
    | ["let",  pattern, type|null, e, S]   let p = e; ...
    | ["seq",  e, S]                       e; ...     (= _ <- e)
    | ["pure", e]                          final e    (lift)
    | ["cont", e]                          final <- e (continue)
```

Types in the core are JSON: `"Int"`, `["List", T]`, `["Map", T]`, `["Tuple", T...]`,
`["Record", {k: T}, [optional...], open]`, `["Option", T]`, `["Result", T, E]`, `["Known", T]`, `["Fn", [A...], B]`,
`["Plan", T]`, `["Ref", I]`, `["Tag", name, T|null]`, `["Union", T...]`, `["Watch", T]`, `["Promise", T]`, `"Stream"`.

`validate(core)` checks shape, arities of fixed forms, depth (≤ 100), size, and duplicate names bound by one pattern.
A core that fails it evaluates to the fault `bad_core`. A printer `to_text(core)` (source that parses back to the same
core, as v1 has) is planned, not yet written.

`["context", name]` evaluates to a context; the evaluator uses it in the continuations it builds for `do`.

## 6. Evaluation

### 6.1 Environments and scope

Lexical scope, immutable bindings, no recursion (`let` doesn't see itself). Name resolution order: locals, then the
**host environment** (namespaces and constants the host passed in explicitly, §12), then built-ins. A local may
shadow a built-in. An unbound name is the fault `unbound`.

Built-ins are first-class function values (`xs.map(some)`, `len @ {...}` are legal): `{"$builtin": "map"}` when encoded.

### 6.2 Faults

A fault is `{code, message}`. Codes: `type`, `no_field`, `index`, `div_zero`, `overflow`, `no_match`, `arg`,
`contract`, `context`, `unbound`, `no_equality`, `rebind`, `arity`, and a command's own failures such as `denied`,
`not_found`, `failed` (catchable); `fuel`, `limit`, `depth`, `deadline`, `effects` (resource exhaustion),
`cancelled` (cancellation), `bad_core`, `internal` (interpreter safety) are **fatal**. `attempt(thunk)` evaluates `thunk()` and returns `#ok(v)` or
`#err({code, message})` for a catchable fault; fatal faults pass through everything.

### 6.3 Operators

* `&&`, `||`, `!`, `?:` need bools (else `type`); `&&`/`||` short-circuit left to right.
* `+`: num+num, str+str, list+list. `- * / %`: nums. `/` is real division; `%` truncates toward zero.
* `<`, `<=`, `>`, `>=`: two nums or two strs (code-point order), else `type`.

### 6.4 Equality

`==`/`!=` are deep structural equality: null, bool, num, str, list, record, tagged (tag, then contents), ref;
contexts by name; handles by id. `1 == 1.0`. **Values of different kinds are unequal** (`1 == "1"` and
`#unknown(r) == "busy"` are `false`; `none == some(none)` is `false`). Functions, plans and namespaces have no
comparable contents: comparing one, anywhere inside either side, is the fault `no_equality`. `contains` and `unique`
use `==` (`[1, "a"].unique()` is `[1, "a"]`). Values nested deeper than 64 can't be compared, encoded or decoded
(`limit`, fatal).

Equality of values is not knowledge of a proposition: a condition that must not decide on unknown data computes in
Known (`do { s <- state; s == "busy" }` is `known(...)` or `unknown(...)`), and the host reads it with `decide`
(§13.1). The checker warns about comparisons between statically incompatible types and rejects them under
`strict` (§3.3).

### 6.5 Numbers

As v1: one representation per number (integral and safe → integer); every result of `+ - * / %` and `sum` must lie
within ±(2⁵³−1) or it is `overflow`; no Infinity or NaN ever; `str(x)` formats like JS's `String(x)`.

### 6.6 Absence operators

* Malformed variants (`#some` without a payload, `#none(1)`) are tagged values but not computations: `??`, `?.`,
  `map` and the conversions treat them as plain values.
* `e ?? d` works on **values only**: the result is `d` if `e` is `null`, `#none`, `#unknown(_)` or `#err(_)`, the
  payload if `e` is `#some(x)`, `#known(x)` or `#ok(x)`, and `e` otherwise. It never catches a fault: `r.a ?? 0`
  with no field `a` is `no_field`. It unwraps one level (`some(none) ?? 1` is `none`).
* `e?.f` is **optional access**, one step (`r?.a?.b`; `r?.a.b` is `.b` applied to an Option, a type fault):
  * on a plain record or list (`f` an index): `#some(e.f)`, or `#none` if there is no such field or element;
  * on `null` or `#none`: `#none`; on `#some(x)`: `x?.f` (Option's `flat_map` with optional access);
  * on `#known(x)` / `#ok(x)`: `#known(x?.f)` / `#ok(x?.f)` (it maps inside the context);
    `#unknown(_)` and `#err(_)` pass through unchanged;
  * on anything that can't have fields (a number, a string): the fault `type`, as for `.f`.

  So `r?.a?.b ?? 0` reads a nested optional field with a default, and no fault is ever caught by where it came
  from.

### 6.7 Calls and method sugar

`recv.name(args)` is `["method", recv, name, args]`: if `recv` is a namespace or a context, `name` is its member
(`content.get(r)`, `Option.pure(1)`); otherwise it is the built-in `name(recv, args...)`. Fields holding functions
are called with parentheses: `(r.f)(x)`. (Deciding on the receiver's kind, not its fields, means a data record with a
`map` key never hijacks `.map`.)

### 6.8 `match` and `is`

Arms are tried in order. Patterns: `some(p)` / `#tag(p)` / `#tag` (a tag with no payload, or one whose payload is
ignored), literals, destructuring, a name (binds anything), `_`. No arm matches: `no_match`. Unlike v1, `match` has no
implicit "pass None/Unknown/Err through". `e is some` / `e is #circle` tests a tag; on a non-tagged value it is `false`.

## 7. Functions, parameters and partial application

### 7.1 Parameters

A function has an ordered parameter list; each parameter has a pattern, an optional type and an optional default:
`(x: Int, n: Int = 1): Int => x * n`. A parameter written as a plain name is **named**: it can be bound by `@`.
Destructuring parameters are positional only.

Calling: positional arguments fill unbound parameters in order; then defaults fill the rest (each default evaluated
in the closure's environment with the earlier parameters bound); a missing required argument or an extra argument is
the fault `arity`. **No automatic currying**: `add(1)` for a two-parameter `add` is a fault, never a function.

**Commands take one record.** A host command's parameters are its input record's fields (§12); it is called with
that record (`content.get({of: r})`) or with nothing when every field is bound or optional.

### 7.2 Function kinds

All are the kind *function*; they differ in representation, never in what a caller can do:

| | made by | encoded as |
|---|---|---|
| closure | `x => e` | `{"$fn": {params, ret, body, env}}` |
| built-in | the language | `{"$builtin": name}` |
| command reference | the host's command table (§12) | `{"$cmd": name}` |
| partial application | `f @ r` | `{"$partial": {fn, bound}}` |
| contracted function | an `Fn<A, B>` contract | `{"$contract": {type, fn}}` |

### 7.3 `@`: binding named parameters

`f @ r` evaluates `f` (a function) and `r` (a record) and returns a **partial application**. It never calls `f`.

* every key of `r` must name an unbound named parameter of `f` (else `arg`, listing the names it has);
* a key already bound is the fault `rebind` (no accidental rebinding; to override, bind the original);
* each value is checked now against that parameter's type (`contract`);
* the result's **residual signature** is the original's minus the bound parameters, in their order, with their
  types and defaults; `sig(f)` returns it as data;
* `(f @ a) @ b` is normalised to `f @ (a ∪ b)`, so partial applications never nest and laws hold structurally;
* `f @ {}` is `f` itself.

Partial application **never grants authority**: binding `session: "t1"` to `session.send` makes a description; the
host authorizes at execution (§13).

Positional binding is not offered (bind by name, or write a lambda: `x => f(1, x)`). Tagged constructors take one
positional payload; `@` doesn't apply to them (they have no named parameters).

### 7.4 Residual signatures

`sig(f)` → `{params: [{name, type, required, default?}], returns: type}` with types printed as text, e.g. for
`session.send @ {session: "t1"}`: `{params: [{name: "text", type: "Str", required: true}], returns: "Plan<Any>"}`.
This is what a Grovy context menu would read to know what to ask for.

## 8. Computational interfaces

### 8.1 Dictionaries

A **context** is a runtime dictionary of operations. The primitive set is small; everything else is derived:

| operation | signature (higher-kinded, informal) | primitive? |
|---|---|---|
| `map` | `(m<a>, a -> b) -> m<b>` | yes (Functor) |
| `pure` | `(a) -> m<a>` | yes |
| `product` | `(m<a>, m<b>) -> m<[a, b]>` | yes (Applicative, monoidal form) |
| `flat_map` | `(m<a>, a -> m<b>) -> m<b>` | yes (Monad) |
| `apply` | `(m<a -> b>, m<a>) -> m<b>` | derived: `map(product(mf, mx), ([f, x]) => f(x))` |
| `sequence`, `traverse` | §10 | derived from `pure`, `product`, `map` |

**P7**: the applicative primitive is `product` (the monoidal presentation) rather than `apply`, because it is what an
independent combination *is* (two descriptions, neither depending on the other), what Plan inspection needs, and it
keeps List's cartesian `product` visibly distinct from `zip` (§8.3).

### 8.2 Context selection

The context of a value is decided by its kind and tag, never by its static type:

| value | context |
|---|---|
| list | `List` |
| `#some`, `#none` | `Option` |
| `#ok`, `#err` | `Result` |
| `#known`, `#unknown` | `Known` |
| plan | `Plan` |
| anything else | not a computation: `context` fault where one is required |

Generic built-ins (`map`, `flat_map`, `product`, `apply`) dispatch on their first computation argument and check
that every other computation argument and every continuation result has the **same** context (`context` fault
otherwise: Option and Result never mix silently; convert with `to_result(o, e)`, `to_option(r)`, `known_or(k, d)`).

Context identity for parameterised types: **only the constructor matters at runtime**. `Result<A, E1>` and
`Result<A, E2>` are the same context; mixing error types is allowed at runtime and is the static checker's concern.

Contexts are values named like their types (`Option`, `Result`, `Known`, `List`, `Plan`), with members
`Option.pure(1)`, `List.product(a, b)`. `pure` always needs a context: `Option.pure(1)` or `pure(Option, 1)`.

### 8.3 Instances

| instance | Functor | Applicative `product` | Monad | notes |
|---|---|---|---|---|
| Option | yes | `none` if either is | yes | |
| Result | yes | the **first** `#err`, left to right | yes | no error accumulation (that would be a different applicative, `Validation`, not provided) |
| Known | yes | the first `#unknown` | yes | |
| List | yes | **cartesian product** (row-major) | yes | `zip(a, b)` is a separate ordinary function; ZipList is not an instance |
| Plan | yes | an `all` node: both run, left then right, neither sees the other's result | yes | laws up to observation (§16) |
| Watch | yes (description) | `zip` (latest of each) | **no** | §8.4 |
| Promise | — | — | — | **P8**: not a pure context; `await(p)` is a command, compose in Plan |
| Stream | — | — | — | not a functor: lossless histories need folds, not latest-value semantics |

### 8.4 Watch, Promise, Stream (specified, not implemented in phase 3)

* **Watch&lt;A&gt;** values are *descriptions* of derived watches, exactly v1's watch spec (`{cmd, args}`, `every`,
  `zip`, `map`, `filter`). `map(w, f)` builds a description; the host runs `f` on each change. Functor laws hold for
  the sequence of *latest values observed after quiescence*; intermediate values may be skipped (Watch is lossy by
  design). `product` is `zip`. **No Monad**: `flat_map` would be a dynamic re-subscription (`switch`), whose
  observable behaviour depends on timing and cancellation; offer `switch_map` later as a named operation without a
  law claim.
* **Promise&lt;A&gt;** is a host handle: an eventual outcome, which may already be progressing independently of any Plan.
  Making it a pure context would need the host to run Twig continuations when it settles, i.e. a Plan anyway. So
  `await(p)` is a command returning `Plan<A>`, and Promises compose inside `do` over Plan:
  `do { result <- await(p); result.value }`. One sequencing mechanism.
* Watch transformations respect the boundary between **describing** a subscription (pure: `map(w, f)` is a new
  description) and **establishing** one (an effect: subscribing is a command, authorized like any other).
* **Stream** stays a byte history with offset reads (commands).

## 9. `do` notation

### 9.1 Grammar

```
do [Ctx] { stmt* final }
Ctx   ::= Name | ( expr )                 a context value: Option, Plan, ...
stmt  ::= pattern [: T] <- expr ;         bind
        | let pattern [: T] = expr ;      pure local
        | expr ;                          sequence: the result is ignored (= _ <- expr;)
final ::= expr                            lift: pure(expr)
        | <- expr                         continue: expr is the block's computation
```

### 9.2 Desugaring (the semantics)

With `C` the block's context:

```
do C { p <- m; S }      =  C.flat_map(m, p => do C { S })      (m must be in C)
do C { let p = e; S }   =  let p = e; do C { S }
do C { e; S }           =  C.flat_map(e, _ => do C { S })      (e must be in C)
do C { e }              =  C.pure(e)
do C { <- e }           =  e                                    (e must be in C)
```

**Explicit final binding.** A plain final expression is **always lifted**, whatever its runtime value: if `f`
returns an Option, `do { x <- some(5); f(x) }` is `some(f(5))`, a nested Option. `do { x <- some(5); <- f(x) }`
continues in Option and is `f(5)`. There is no flattening based on runtime types.

### 9.3 Context selection

* `do C { ... }`: `C` is evaluated first; every bound computation must be in it.
* `do { ... }`: the context of the **first** bound or sequenced computation (dynamically, once evaluated). A block
  with no binding and no explicit context (`do { 42 }`, `do { let x = 1; x }`) is a **parse error**: its context
  can't be determined. A final `<- e` with no earlier binding also fixes the context.
* A later computation of another context is the fault `context`, naming both. No silent mixing.
* `do {}` is a parse error.
* Patterns on the left of `<-` destructure; a pattern that doesn't match is the fault `no_match` (no `MonadFail`).
* `e;` with `e` not a computation is the fault `context` ("a statement in a do block must be a computation; use
  let"). This catches forgotten binds.
* Nested blocks are independent: an inner `do` has its own context.

The continuation `p => do C { S }` is an ordinary closure over the core sub-tree `S`, so a Plan built by `do` is
serializable like any other (§15).

## 10. Generic algorithms

```
sequence(ms, C?)     : Applicative m => List<m<a>> -> m<List<a>>
traverse(xs, f, C?)  : Applicative m => (List<a>, a -> m<b>) -> m<List<b>>
traverse(xs, f) = sequence(xs.map(f))
sequence([], C)      = C.pure([])
sequence([m, ...ms]) = map(product(m, sequence(ms)), ([x, xs]) => [x] + xs)   (in m's context)
```

* The context is that of the first element (after `f`); every element must share it.
* **Empty collections**: `sequence([])` / `traverse([], f)` with no context argument is the fault `context` ("can't
  tell the context of an empty list: pass one, e.g. traverse(xs, f, Option)"). With `C`, it is `C.pure([])`.
  Inside `do C { ... }` blocks, prefer passing `C` explicitly; the language does not infer it from the enclosing block.
* Traversal implies **no parallelism**: over Plan it builds `all` nodes, which run left to right.
* `traverse` evaluates `f` on every element eagerly (pure); short-circuiting happens in `product`, not by skipping
  calls (fuel is charged for every call).

## 11. Effects: Callables and Plans

### 11.1 Callables are functions returning Plans

`Callable<A, B>` = `Fn<A, Plan<B>>`. Three ways to have one:

1. a **command reference** from the host's command table: `content.get` (calling it returns `invoke(...)`);
2. a **partial application** of one: `session.send @ {session: "t1"}`;
3. any **closure** returning a Plan: `(src, dst) => do { r <- content.get({of: src}); <- content.new(...) }`.

Grovy's Callable record `{cmd, args}` is `(cmd @ args)` with every required field bound; calling it with no
arguments gives the Plan. The two are different values: the fully bound function is still a function (it can be
stored, passed, given optional fields, inspected with `sig`), the Plan is a description of one invocation. Command
references keep an identifiable encoding (`{"$cmd": name}`) but have no application or composition mechanism of
their own.

### 11.2 The Plan algebra

| node | built by | meaning when executed |
|---|---|---|
| `pure(v)` | `Plan.pure(v)`, `do Plan { v }` | gives `v` |
| `invoke(cmd, args)` | calling a command reference | the host authorizes and runs `cmd(args)` as the caller |
| `map(p, f)` | `map(p, f)` | runs `p`, then pure `f` on its result |
| `bind(p, k)` | `flat_map(p, k)`, `<-` | runs `p`, evaluates `k(result)` (pure), which must be a plan, runs that |
| `all([p...])` | `product`, `sequence`, `traverse` | runs each, left to right; gives the list of results |
| `attempt(p)` | `attempt(p)` | runs `p`; gives `#ok(v)` or `#err({code, message})` for a command failure or catchable fault |
| `check(T, p)` | a `Plan<T>` contract | runs `p`; checks `T` on its result |

`map` and `all` are derivable from `bind` + `pure` but are kept as nodes so that **inspection** can see through them:
the effects below an `invoke`/`map`/`all`/`pure` tree are statically known; a `bind` continuation is opaque until
run.

Failure: a command that fails, or a catchable fault while evaluating a continuation, fails the whole plan unless an
enclosing `attempt` catches it. Plans promise **no transaction and no rollback**: effects already performed stay
performed.

### 11.3 Constructing, inspecting, executing

* **Constructing** is pure evaluation. `copy(a, b)` builds a plan and reads nothing.
* **Inspecting** is pure: `effects(p)` returns `{known: [{cmd, args}...], dynamic: Bool}`: the invocations visible
  without running anything, and whether continuations hide more. `describe(p)` gives the tree as data. Inspection
  never performs an effect and never authorizes anything.
* **Executing** is only available to the host (`twig.execute(plan, host, caller, budget)`), never from Twig code. The
  interpreter walks the plan: each `invoke` goes to the host's dispatcher with the caller identity; each continuation
  is evaluated by the pure evaluator **on the same budget**.

Authorization preview can be partial: `effects(p).known` lists what a host may pre-authorize; `dynamic: true` means
the rest is decided as it runs. Static knowledge is a convenience, never a prerequisite for composition.

## 12. The host contract

Twig depends on no host. A host gives an evaluation:

* **a command table** (explicit, immutable for the evaluation): `{name: {input: T, output: T, doc?, flags?}}`. Names
  are dotted (`content.get`); a free variable that is a prefix of some command names is a **namespace**
  (`content`), and `.get` on it is the command reference. Pure evaluation never queries a live registry: the table
  is a value the host passed in.
* **constants** (a record of values bound as free variables: `now`, `self`, ...);
* **domain metadata** for `Ref<I>` checks: `{types: {name: {implements: [iface...]}}}`;
* **an executor** for plans: `invoke(caller, cmd, args) -> value | failure`, which authorizes every call.

### 12.1 Typed references

A ref is `{type, ref}` (Grovy's interface proposal): a resource *name*, not proof of existence and not a capability.
Built with `ref("grovy:page", "p1")`. `Ref<"grovy:content">` (in the core `["Ref", "grovy:content"]`) checks that the
ref's concrete type **implements** that interface according to the domain metadata the host passed, never by
comparing operation names. `Ref<Any>` accepts any ref.

### 12.2 Host data: read by the declared type

Hosts write absence, unknown and failure untagged (Grovy: a field is `"idle"`, or `{"$unknown": {...}}`, or
`{"$err": {...}}`, or `null`). A command's declared output type says what such JSON means (`twig.from_host`, applied
by the executor to every command result before its output contract is checked):

| declared | JSON | value |
|---|---|---|
| `Known<T>` | `{"$unknown": r}` / anything else | `unknown(r)` / `known(<T>)` |
| `Option<T>` | `null` / anything else | `none` / `some(<T>)` |
| `Result<T, E>` | `{"$err": e}` / anything else | `err(<E>)` / `ok(<T>)` |
| records, lists, tuples, maps | | field by field, element by element |
| `Any` | plain JSON | itself; only reserved encodings are read (`{"$tag"}` etc., and the legacy `$unknown` / `$err`) |

**Nothing is invented.** An explicit encoding (`{"$tag": ...}`) always says exactly what it is. A legacy form is
claimed by the outermost type that can claim it; when an inner type is *explicitly* one that could claim the same
JSON (`Option<Option<T>>` given `null`, `Known<Known<T>>` given `{"$unknown"}`, `Option<Int> | Null` given `null`),
the JSON can't say which was meant, and reading it is the fault `arg` ("ambiguous"), never a guess. A union takes the
one alternative that reads the JSON.

### 12.3 Resource interfaces vs computational interfaces

Both are dictionaries selected at runtime by a tag, resolved through **explicit registered instances** and never
inferred structurally. They differ in who owns them and when they run:

| | computational (§8) | resource (Grovy interfaces) |
|---|---|---|
| selected by | the value's context (kind/tag) | the ref's `type` |
| instances | built into the interpreter | registered by the host (plugins) |
| operations | pure | commands: they build plans |
| resolved | during pure evaluation | at execution, by the host dispatcher |

So `content.get({of: r})` is a plain command reference; dispatch on `r.type` to `doc.content.get` happens in the
host, as the caller, at execution, exactly as the interface proposal says. Twig needs nothing more than `Ref<I>`
checks against metadata it was given.

## 13. Authority and security

* The pure evaluator has no I/O: no filesystem, network, process, clock, randomness, reflection into host objects,
  or evaluation of Python/JS. Its only inputs are the core, the values and the tables the host passed.
* **Constructing a Callable or Plan authorizes nothing.** Binding, composing and inspecting are pure.
* **Execution authorizes every `invoke`**, through the host, under the caller identity the host supplies (not one
  recorded in the plan: a serialized plan carries no identity). Interface dispatch happens inside the host's
  authorization, so it can't bypass concrete command checks.
* Static checks and contracts never replace runtime authorization. `Any` changes nothing here.
* **Encodings are untrusted input.** `decode` turns anything malformed into a fault; a decoded plan's `invoke`
  arguments are checked against the command's input contract again when it runs.
* **Conditions and decisions** are §13.1.
* **References vs capabilities.** A `ref` is a name: anyone may hold one; using it is authorized at execution.
  A `{"$handle"}` encoding proves nothing: `decode` returns a handle only when the host vouches for it
  (`host.handle(kind, id)`), so an untrusted encoding can't mint one by naming its id.
  A `handle` (Stream, Writer, Resolver, ...) may *be* authority (possession). A closure or plan capturing a handle
  carries that authority transitively: `encode(v)` reports `authority: true` when a handle is reachable, and a host
  must treat such a value as a capability when storing or sharing it (default: refuse to share).
* Contexts, built-ins and command references are names; serializing them leaks nothing.

### 13.1 Conditions and decisions

Twig's equality is not changed to serve authorization. Instead, a host that uses Twig for a decision (a grant
condition, a rule guard) reads the result with `decide(expr)`:

| result | decision |
|---|---|
| `true`, `known(true)` | **true** |
| `false`, `known(false)` | **false** |
| anything else: `unknown(_)`, `none`, `err(_)`, a non-Bool, any fault (fuel included) | **indeterminate** |

A condition that depends on data which may be unknown must propagate it: mapping a predicate over `Known<Str>`
gives `Known<Bool>` (`do { s <- state; s == "busy" }`), which `decide` reports as indeterminate when the state is
unknown. Writing `state == "busy"` over a Known value is ordinary equality and is `false` for an unknown; the checker
flags it under `strict` (a comparison of incompatible types). Hosts should check security-sensitive conditions in
strict mode.

**How an indeterminate condition combines with other grants is the host's authorization policy, not the
language's** (an open question for Grovy: OPEN-QUESTIONS.md). The minimum rule: an indeterminate result never
allows, including for a deny rule (an indeterminate deny must not let the action through).

## 14. Resource accounting

One **budget** per top-level computation, shared by everything it does, including continuations evaluated during
plan execution (they do not get fresh budgets):

| limit | default | on exhaustion |
|---|---|---|
| fuel (1 per node evaluated + 1 per element/field/char-chunk allocated + contract checks + sorting n·log n) | 1,000,000 | `fuel` |
| value size (nodes + characters, per value built; a closure counts its captured values, a plan, partial or ref what it holds; a shared part counts each time it appears, as encoding would write it) | 1,000,000 | `limit` |
| encoding (nodes written by `encode`, a backstop for values that didn't come through a budget) | 1,000,000 | `limit` |
| value nesting (compare, encode, decode) | 64 | `limit` |
| evaluation depth (calls included) | 200 | `depth` |
| core size / depth | 1,000,000 / 100 | `bad_core` |
| effects executed | 1,000 | `effects` |
| plan nodes built | counted as allocation | `fuel` / `limit` |
| deadline (wall clock, checked between plan steps and every 4096 fuel) | host's | `deadline` |

No recursion: `let` is not recursive and there is no fixpoint built-in. Self-application (`(x => x(x))(x => x(x))`) is
expressible and stops on depth or fuel: absence of recursion is not the bound, the budget is.

## 15. Serialization and portability

### 15.1 Encoding values

`encode(v)` gives JSON; `decode(j, host)` reads it back. Plain data is itself. Special forms are one-key objects:

| value | encoding |
|---|---|
| record with a `$`-prefixed key | `{"$record": {...}}` (escape, so any record round-trips) |
| tagged | `{"$tag": name}` or `{"$tag": name, "value": v}` |
| closure | `{"$fn": {"params": [...], "ret": T, "body": core, "env": {name: value}}}` (only free locals captured) |
| built-in | `{"$builtin": name}` |
| command reference | `{"$cmd": name}` (its signature is re-read from the host's table on decode) |
| partial | `{"$partial": {"fn": F, "bound": {...}}}` |
| contracted | `{"$contract": {"type": T, "fn": F}}` |
| plan | `{"$plan": node}` with nodes `["pure", v]`, `["invoke", cmd, args]`, `["map", p, f]`, `["bind", p, k]`, `["all", [p...]]`, `["attempt", p]`, `["check", T, p]` |
| context | `{"$context": "Option"}` |
| namespace | `{"$namespace": "content"}` |
| ref | `{"$ref": {"type": t, "ref": r}}` |
| handle | `{"$handle": {"kind": k, "id": id}}` |

A closure's environment holds only the **free local variables** of its body (closure conversion at encoding), so a
closure is self-contained Twig code plus Twig values. Host names (namespaces, constants) stay free and are resolved
in the host environment where it is decoded: a serialized closure is linked, not sealed, against its host.

Envelope: `{"twig": 2, "value": V, "authority": bool}`. Versioning: the core version (`2`) and the encoding version
are the same number; evaluators accept every published version or migrate at load.

### 15.2 Equality and canonical text

`dumps(encode(v))` is canonical (keys sorted by code point, no spaces, numbers as JS writes them): byte-identical in
Python and JavaScript, so it can be hashed. It is defined for every value, including functions and plans, but it is
**not** an equality for them: two closures with equal encodings behave the same, while different encodings say
nothing.

### 15.3 Python and JavaScript

Both evaluators implement this document over the core, charge fuel at the same points, and run the same JSON fixtures
(`conformance/*.json`). The parser exists once, in Python (as in v1); JS evaluates core. Agreement is on results,
fault codes, and `dumps` of results; messages may differ in wording only where a fixture says so.

## 16. Laws and observational equivalence

**Observations.** Two pure expressions are equivalent when, for every environment, both give the same encoded result
or both give a fault with the same code. Fuel use is **not** observed (map fusion changes it). Fatal faults are
excluded (resource limits can break any law). Two plans are equivalent when, executed against the same deterministic
host from the same state, they produce the same **trace** (the ordered list of `(cmd, args, response)`) and the same
result or failure code.

Laws claimed:

| law | holds for |
|---|---|
| `map(m, x => x) ≡ m` | Option, Result, Known, List, Plan |
| `map(map(m, f), g) ≡ map(m, x => g(f(x)))` | same |
| `flat_map(C.pure(x), f) ≡ f(x)` | Option, Result, Known, List, Plan |
| `flat_map(m, C.pure) ≡ m` | same |
| `flat_map(flat_map(m, f), g) ≡ flat_map(m, x => flat_map(f(x), g))` | same |
| `product(C.pure(a), C.pure(b)) ≡ C.pure([a, b])` | same |
| `map(product(product(a, b), c), ([[x, y], z]) => [x, [y, z]]) ≡ product(a, product(b, c))` | same |
| `product(a, b) ≡ flat_map(a, x => map(b, y => [x, y]))` (the applicative agrees with the monad) | same |
| `f @ {} ≡ f`, `(f @ a) @ b ≡ f @ (a ∪ b) ≡ (f @ b) @ a` for disjoint, valid `a`, `b` | every function |
| gradual guarantee: removing an annotation never changes a non-faulting *data* result | all code (a contract wraps a function or plan, so its encoding, `sig` and `describe` do change: they show the contract) |

Each is a property test in `tests/test_laws.py` over generated values.

## 17. Worked examples

Each is a conformance fixture (`conformance/examples.json`); results in Twig notation.

| # | source | result |
|---|---|---|
| 1 | `let double = x => x * 2; double(21)` | `42` |
| 2 | `let double = (x: Int) => x * 2; double("a")` | fault `contract` (parameter x: expected Int, got Str) |
| 3 | `let gt = t => x => x > t; [10, 60, 70].filter(gt(50))` | `[60, 70]` |
| 4 | `let add = (a, b) => a + b; let inc = add @ {a: 1}; inc(10)` | `11` |
| 5 | `let add = (a, b) => a + b; (add @ {a: 1}) @ {a: 2}` | fault `rebind` |
| 6 | `let add = (a, b: Int) => a + b; sig(add @ {a: 1})` | `{params: [{name: "b", type: "Int", required: true}], returns: "Any"}` |
| 7 | `do { x <- some(5); y <- some(2); x + y }` | `some(7)` |
| 8 | `do { x <- some(5); some(x) }` | `some(some(5))` |
| 9 | `do { x <- some(5); <- some(x) }` | `some(5)` |
| 10 | `do { m <- ["a", "b"]; p <- [1, 2]; {m, p} }` | `[{m:"a",p:1},{m:"a",p:2},{m:"b",p:1},{m:"b",p:2}]` |
| 11 | `do { x <- ok(1); y <- err("no"); x + y }` | `err("no")` |
| 12 | `do { x <- some(1); y <- ok(2); x }` | fault `context` (Option, then Result) |
| 13 | `do Option { 42 }` | `some(42)` |
| 14 | `traverse([1, 2, 3], x => x > 0 ? some(x) : none)` | `some([1, 2, 3])` |
| 15 | `traverse([], x => some(x))` | fault `context` |
| 16 | `traverse([], x => some(x), Option)` | `some([])` |
| 17 | `product([1, 2], ["a", "b"])` vs `zip([1, 2], ["a", "b"])` | `[[1,"a"],[1,"b"],[2,"a"],[2,"b"]]` vs `[[1,"a"],[2,"b"]]` |
| 18 | `let copy = (s, d) => do { r <- content.get({of: s}); <- content.new({of: d, from: r.content}) }; effects(copy("a", "b"))` | `{known: [{cmd: "content.get", args: {of: "a"}}], dynamic: true}` |
| 19 | `traverse(["a", "b"], p => content.get({of: p}))` executed | trace `content.get a`, `content.get b`; result the list of both |
| 20 | `(session.send @ {session: "t1"})({text: "hi"})` executed by a caller lacking the grant | plan fails `denied`; nothing sent |
| 21 | `encode(let k = 3; x => x + k)` | the record `{"$fn": {params: [["x", null, null]], ret: null, body: ["+", "x", "k"], env: {k: 3}}}` (as data; its own encoding escapes the `$` key: `{"$record": {"$fn": …}}`) |
