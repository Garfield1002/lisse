# Lisse types

Status: stage 2 (2026-12-09). Types are ordinary immutable values; contracts are checked at runtime, always.
There is no static checker yet (D14): nothing here claims a guarantee established before execution.

## 1. Type values

| value | meaning |
|---|---|
| `Any`, `Null`, `Bool`, `Num`, `Int`, `Str`, `Type` | primitive types (`Type`: values that stand for a type) |
| `List(T)`, `Map(T)`, `Option(T)`, `Known(T)`, `Result(T, E)` | constructed types (surface `List<T>`) |
| `Tuple(A, B, ...)` | a list of exactly those types |
| `Record(fields, {optional?: [names], open?: Bool})` | a record type; closed unless `open` |
| `Union(A, B, ...)` | the first alternative that checks (surface `A \| B`, in a type or an expression) |
| `Tag(name, T?)` | a tagged value with that tag (and a payload of `T`, or none) |
| `Fn(params, returns)` | a function type; `params` a list of types (surface `(A, B) -> R`, `Fn<A, R>`) |
| `refine(T, p)` | the values of `T` for which the pure predicate `p` gives `true` |
| `nominal(id, T)` | a nominal type with identity `id` over the representation `T` |
| `Lazy(() => T)` | a deferred type, evaluated when a value is checked against it (recursive types) |

Type constructors are values too. Used where a type is expected, a constructor means its **default instantiation**
(`List` = `List(Any)`, `Fn` = `Fn([Any], Any)`). A constructor that needs arguments (`Union`, `Tag`, `Lazy`) has
none, so it is not a type by itself: it does not conform to `Type` (messages call it a "type constructor"). A
parameter that takes a constructor to apply is typed `Fn` (or left untyped), not `Type`. `Option`, `Result`, `Known`, `List` (and `Extension`, stage 4) also
carry their computational dictionary as members (`Option.pure`, `List.flat_map`): one name, one value, two uses
(D9).

**What stands for a type** (where a type is expected: annotations, `check`, constructor arguments): a type value; a
type constructor (its default); `null` (the Null type); a **record whose values stand for types** (a closed record
type: `{x: Int, y: Int}`); a **list** of them (a tuple type). Records and lists stay ordinary values everywhere else
(D10). Surface sugar `{a: Int, b?: Str, ...}` is `Record({a: Int, b: Str}, {optional: ["b"], open: true})`.

**Absent and null are different.** `b?: T` lets the field be absent; `b: T | Null` lets it be `null` but requires
it; `b?: T | Null` allows both. A nullable type does not make a field optional: records tell an absent field from a
null one everywhere (`has`, patterns, equality), so a type does too. Type strings given by embedders and providers
(`input: "{a: Str | Null}"`) are Lisse expressions, so they read the same way.

## 2. Contracts

`check(value, T, label?)` returns the value if it conforms, else faults `contract` (the message names the label and
the path, e.g. `parameter xs[2]: expected Int, got Str`). `conforms(value, T)` is the Boolean form.

* Structural checks are deep. Records are closed unless open; optional fields may be absent.
* `refine(T, p)`: the value is checked against `T`, then `p` is called on it; `p` must give a Bool (fault `type`
  otherwise). A fault raised by the predicate (including a contract failing *inside* it) propagates as that fault:
  it is distinguishable from a mismatch, and `conforms` does not turn it into `false`.
* `Fn(params, R)`: the value must be a function whose parameter count fits (required ≤ n ≤ total; a host command,
  even with fields bound by `@`, is called with one record, so it counts as one parameter, required when one of
  its remaining fields is); it is returned
  **wrapped**: each call checks the arguments against `params` and the result against `R` (a higher-order
  contract). A function's conformance to a function type is never "proved", only enforced at each call. A function
  already wrapped by the same contract (the same type, and the same blame label) is returned as it is: wrapping it
  again would check the same things twice. Two types are the same when they are the very same value, or have the
  same constructor and pairwise the same arguments, where a part without equality (a refinement, a `Lazy` type, a
  function) is the same only as the very same value: `Fn([P], P)` built twice from one refinement `P` is the same.
* `Lazy(thunk)`: the thunk is called (once per top-level check) and its result checked against. A fault raised
  by the thunk propagates like a predicate's. A recursive type that needs itself to check the same value (e.g.
  `Lazy(() => Union(T, Int))`) makes no progress: fault `type`.
* One top-level check memoises (value, type) results, so a union of recursive types checks each part once (a
  result that needed an `Fn` check, even one that left the function as it was, is checked again at each position,
  so its blame label names that position).
  Shared parts of a value or type (a DAG) are checked and compared once, so sharing never costs exponential time.
* `@` on a function wrapped by an `Fn` contract checks the bound values against the contract's parameter types.
* `nominal(id, T)`: only values made by calling the type conform. `N(v)` checks `v` against `T` and brands it;
  `unbrand(n)` returns `v`. Identity is the string `id`. Branding grants no authority.

## 3. Annotations

Parameter types, defaults and return types are **expressions** (spec/core.md §5): evaluated when needed, in the
closure's scope plus the earlier parameters. So types can depend on values:

```lisse
let Vector = (n: Int, T: Type) => refine(List<T>, xs => len(xs) == n);
let replicate = (T: Type, n: Int, x: T): Vector(n, T) => range(n) |> map(_ => x);
```

`let x: T = e` is `let x = check(e, T)`; `p: T <- m` in `do` puts `T` on the continuation's parameter.

## 4. Partial application and residual signatures

`f @ {name: v}` (`bind`) checks a bound value against its parameter's type **as soon as that type's dependencies
(earlier parameters) are all bound**: immediately for an independent type, later (at a later `@` or at the call) for
a dependent one. A value bound before its dependency is checked when the dependency is bound. An incomplete function
is never rejected because a dependent contract can't be evaluated yet.

`sig(f)` gives `{params: [{name, type, required}], returns}` for the still-unbound parameters, in order, with
**type values**. A type whose dependencies are not all bound is `#unresolved({needs: [names]})`; binding them
resolves it. Binding a value checks, in parameter order, every bound parameter whose type depends (directly or
through other parameters checked in the same `@`) on what was just bound:

```lisse
let Destination = replace => if replace then {new: Int, set: Int} else {new: Int};
let transfer = (replace: Bool, source, destination: Destination(replace)) => ...;
sig(transfer @ {replace: false})     // destination: {new: Int}
```

Dependency order can't be forward or cyclic: a parameter's type or default may read only earlier parameters
(checked when the AST is validated).

## 5. Equality of types

Structural over descriptors (two nominal types are equal when their identities and representations are; a type
constructor equals its default instantiation, `List == List<Any>`). A descriptor containing a function anywhere (a
refinement predicate, a `Lazy` thunk) has **no equality**: comparing it with anything is the fault `no_equality`,
like functions. Lisse never compares functions semantically. Conformance, not type equality, is the enforcement
mechanism. A record or list of types compared with `==` is an ordinary record or list: value equality applies (it
stops at the first difference), `{x: Int} == {x: Int}` is `true` as records.

A nominal value conforms to a nominal type with the same identity **and** an equal representation; a
representation without equality matches only the very same type value.

## 6. Not yet

`Watch`, `Promise`, `Stream` types (`Extension<T>` and the host-provided `Ref`: spec/effects.md); serialization of type values (stage 5); a static
checker and `strict` (later); surface sugar for recursive references (today `Lazy(() => Tree(T))`).
