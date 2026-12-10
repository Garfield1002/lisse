# Lisse computational dictionaries

Status: stage 3 (2026-12-09).

## 1. Dictionaries are records

A computational dictionary is an ordinary record of functions. Nothing registers it; it is passed like any value.

| operation | signature | required |
|---|---|---|
| `pure` | `(value) -> m` | yes |
| `flat_map` | `(m, f) -> m`, `f: (value) -> m` | for a monad (`do` binds, derived operations) |
| `map` | `(m, f) -> m` | derived from `pure` + `flat_map` if absent |
| `product` | `(a, b) -> m` of pairs `[x, y]` | derived from `flat_map` + `map` if absent |
| `apply` | `(mf, mx) -> m` | derived from `product` + `map`, else `flat_map` + `map` |
| `has` | `(value) -> Bool` | optional: lets `do` check a final `<- e` belongs to the dictionary (a non-Bool is the fault `type`) |
| `sequence` | `(ms) -> m` of a list | optional: replaces the derived one, for every list including the empty one |

An operation field that is `null` counts as absent; one that is not a function is the fault `context`.

The derivations of `map`, `product` and `apply` (from `flat_map`) are written in Lisse (`lisse/prelude.lis`);
`apply` from `product` + `map` and the derived `sequence` are native, so a dictionary whose `product` doesn't give
pairs is the fault `context`. The derived `sequence` is linear: it accumulates a chain (`null`, then `[previous, x]`
links) through the dictionary and flattens it with one final `map`. `operation(d, name)` gives a dictionary's
operation, or the derived one (`map`, `product`, `apply`, `sequence`); a missing operation that can't be derived is
the fault `context`.

The standard dictionaries `Option`, `Result`, `Known`, `List` and `Extension` (spec/effects.md) are the type constructors of the
same name (spec/types.md §1): `Option.pure(1)`, `Option.flat_map(m, f)`. Their operations are native and complete.

## 2. Generic functions

`map(m, f, ctx?)`, `flat_map(m, f, ctx?)`, `product(a, b, ctx?)`, `apply(mf, mx, ctx?)`, `pure(ctx, value)`,
`sequence(ms, ctx?)`, `traverse(xs, f, ctx?)`. Without `ctx`, the dictionary is found from the value: lists are
`List`, well-formed `#some/#none` `Option`, `#ok/#err` `Result`, `#known/#unknown` `Known`. A user's computations
(functions, records) can't be recognised: pass the dictionary. An empty list has no context: pass one.

Prelude helpers (Lisse): `flatten_m(mm, ctx?)`, `lift2(f, a, b, ctx?)`, `map_m(xs, f, ctx)` (= `traverse`),
`fold_m(xs, init, f, ctx)`.

## 3. `do`

`do { x <- m; ...; e }` takes its dictionary from the first bound computation; `do C { ... }` names it (needed for
a user's dictionary; `C` must be a dictionary: a record or a constructor carrying one, else the fault `type`; the
check is the library function `as_dictionary`). A do block holds at most 250 statements, nested blocks included
(each statement nests the rest of the block): split longer ones into functions. Each `x <- m` is `C.flat_map(m, x => rest)`; the final expression `e` is `C.pure(e)`; a final
`<- e` is `e` itself (checked with `C.has` when the dictionary has one). The dictionary is held in a hygienic
variable, so user names can't capture it.

```lisse
let State = {pure: x => s => [x, s], flat_map: (m, f) => s => match m(s) { [x, t] => f(x)(t) }};
let get_s = s => [s, s];
let put = n => _ => [null, n];
let tick = do State { n <- get_s; _ <- put(n + 1); n };
traverse(["a", "b"], name => do State { i <- tick; name + "#" + str(i) }, State)(0)    // [["a#0", "b#1"], 2]
```

## 4. Laws

Dictionaries are expected (not checked) to satisfy the functor, applicative and monad laws. `tests/test_lisse_dicts.py`
checks them for the standard dictionaries, a State monad and a dictionary with only `pure` and `flat_map` (so the
derivations are tested too).

## 5. Limits

The standard `List` operations loop natively but yield to the machine every 256 rows, so an embedder's `poll` can
cancel a combinatorial `sequence` or `product`. Derived operations run as Lisse code (~100µs per element for a
derived `sequence`); a dictionary that cares about speed defines its own operations.
