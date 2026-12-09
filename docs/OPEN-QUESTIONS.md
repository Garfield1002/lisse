# Open questions and provisional decisions

The implementation follows the **recommendation** of each item so that the vertical slice runs, but none of them is
settled until reviewed. Items are numbered as in `SPEC.md` (**P*n***). "Contradiction" marks a place where the brief
(or v1) asks for two things that can't both hold.

## A. Architectural (need a decision)

### P1. Tagged Option/Result/Known and abortive faults (contradiction with v1)
v1: `null` is None; Err and Unknown are absorbing values that flow through every operation (CEL). The brief requires
nested monads to stay nested and monad laws to hold, which that representation cannot give (`some(none)` = `none`;
`pure(u) = u` breaks left identity). **Recommendation:** tagged variants (`#some/#none`, `#ok/#err`,
`#known/#unknown`), `null` an ordinary scalar, runtime errors as faults reified by `attempt`. **Cost:** v1 one-liners
over data with Unknown fields (`s.state == "idle"`) now fault instead of yielding Unknown; host data must be
*decoded through contracts* to become tagged (see P16). v1 filters would need migration (they are stored as v1 cores,
which stay runnable by a v1 evaluator).

### P16. How untagged host JSON becomes tagged values
Grovy's JSON says `{"$unknown": {...}}`, `{"$err": {...}}` and `null` inline in data, untagged. **Recommendation:**
decoding is contract-directed at the host boundary: with an output type `Known<Str>`, `"idle"` decodes to
`#known("idle")` and `{"$unknown": r}` to `#unknown(r)`; with `Any`, plain stays plain and only the `$`-forms become
tagged. Alternative: tag everything always (verbose for every consumer). Needs a decision before Grovy integration.

### P8. Promise is not a pure context
A pure `map(promise, f)` needs the host to run `f` later: that is a Plan. **Recommendation:** `await(p)` is a command,
Promises compose inside `do` over Plan. Alternative: a Promise context whose `flat_map` builds a host-side
continuation (two mechanisms for one thing).

### Watch as a Monad
`flat_map` on Watch is a dynamic re-subscription (`switch`), whose result depends on timing and cancellation.
**Recommendation:** Functor + Applicative (`zip`) only, with laws stated for values after quiescence; a named
`switch_map` later with no law claim. Watch descriptions are not implemented in phases 1–4.

### Plan concurrency
`all` nodes have no data dependence between branches; the brief says "do not assume traversal implies parallelism".
**Recommendation:** `all` runs left to right, always. A host-level opt-in to concurrency (commands declared
commuting) would be a later, separate decision, since it changes traces.

### Plan failure model
**Recommendation:** a failing command fails the plan (abort), `attempt(p)` turns failure into `Result`. Alternative:
every `invoke` returns `Plan<Result<A, E>>` (explicit everywhere, noisier). No rollback either way.

### Recursion
Not in the initial implementation (brief). Self-application is expressible and bounded by depth/fuel. If recursion
is wanted later, a bounded `fix` with fuel accounting is the smallest addition.

### Serialized closures are linked, not sealed
A closure's free *host* names (`content`, `now`) are resolved where it is decoded, not captured. This is what lets a
stored rule keep working when the host's table changes, but it means a closure's meaning depends on the host that
runs it. Alternative: capture host constants by value (commands stay by name either way).

## B. Language details (recommendation stands unless you object)

| # | question | recommendation | alternative |
|---|---|---|---|
| P4 | cross-kind `==` | a fault (except `null`, unequal to all else) | `false` (CEL, v1) |
| P5 | `@` syntax and precedence | postfix, operand a primary, binds named parameters from a record | a `bind` built-in only; `f(a: 1, ...)` named-call holes |
| P6 | how commands are called | one record argument (`cmd({...})`) | named-argument call syntax for everything |
| P7 | applicative primitive | `product` (monoidal) | `apply` |
| P9 | `??` and missing fields | `??` also catches `no_field`/`index` raised by its own access chain (lexically) | never catch faults; use `get(r, k)` → Option |
| P10 | built-ins as values | first-class (`xs.map(some)`) | v1: not values |
| P11 | method sugar | `recv.name(...)` is a member if `recv` is a namespace/context, else a built-in | v1: built-ins only |
| P12 | map keys | strings only (records) | general `Map<K, V>` with a key-kind tag |
| P13 | strict mode syntax | `strict e` prefix; also a host flag | an annotation form `e :! T` |
| P14 | record types | closed by default, `...` opens | open by default (v1's checker treated literals as open) |
| P15 | `_` placeholder inside `do` | parse error | allowed, expanding at the enclosing boundary |
| P17 | defaults | evaluated at call time in the closure env with earlier params bound | evaluated at definition |
| P18 | positional binding with `@` | not offered | `f @ [1]` |
| P19 | `?.` | functor map over Option/Known/Result; `null?.f` is `null` | v1 short-circuit on any "absent" |

## C. Known gaps in the vertical slice

* Static checker is best-effort and small (literals, arithmetic, records, annotated calls, `@` names).
* No JavaScript evaluator yet (phase 5); fixtures are JSON so it can share them.
* No Watch/Promise/Stream values beyond opaque handles.
* `matches`/`glob`/`duration`/`bytes` from v1 not yet ported (they port unchanged).
* No `to_text` printer yet.
