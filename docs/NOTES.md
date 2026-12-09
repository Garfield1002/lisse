# Implementation notes

## Layout

| module | what |
|---|---|
| `twig/values.py` | value classes, faults, numbers (v1's normalisation), deep equality (P4), canonical `dumps` |
| `twig/syntax.py` | lexer (v1's, plus `#tag`, `<-`, `->`, `...`, `@`) and parser → core; the `_` placeholder frames; type syntax; source positions for the checker |
| `twig/core.py` | core validation and free variables (used to capture only free locals when encoding a closure) |
| `twig/types.py` | type cores, their text form, runtime contracts (`Conformer`), including higher-order `Fn` and `Plan` wrappers |
| `twig/eval.py` | `Budget`, `Host` (the host contract), the evaluator, calls, `@`, residual signatures, `do` |
| `twig/builtins.py` | the library; each built-in has named parameters (`SIGS`) so `@` and `sig` work on it |
| `twig/monads.py` | the computational dictionaries: `pure`, `map`, `product`, `flat_map` per context; `apply`, `sequence`, `traverse` |
| `twig/plans.py` | plan inspection (`effects`) and execution (host only) |
| `twig/encoding.py` | values ↔ JSON, the envelope with the authority flag |
| `twig/host.py` | `MockHost` (handlers, grants, trace), `demo_host()` for the REPL, `fixture_host()` for fixtures |
| `twig/check.py` | the best-effort static checker (refuted / residual; strict) |
| `twig/repl.py` | the REPL and a value printer in Twig notation |

## From v1

Reused nearly verbatim: the lexer, number normalisation and `numstr` (JS's `String(x)`), `dumps`, arithmetic overflow
rules, linked environments with chunked lookup charging. Not yet ported (they port unchanged): `matches` (the
Thompson-NFA regex), `glob`, `duration`, `bytes`, the `to_text` printer and the seeded differential tester.

Deliberately different (SPEC §1): tagged Option/Result/Known instead of `null` and absorbing Err/Unknown values;
faults instead of error values; built-ins as values; `@`; `do`; plans; contracts.

## Evaluation

* Environments are linked tuples `(name, value, parent)`; `None` is the empty environment, so pattern matching
  signals "no match" with a sentinel (`NO_MATCH`), never `None` (a bug found by the fixtures).
* `do` is evaluated by building, at each bind, the continuation as an ordinary closure over the rest of the block:
  `Closure([[pattern, type, None]], None, ["do", ["context", C], rest], env)`. So a Plan built by `do` is serializable
  with no special case, and `p: T <- m` gets its contract from the closure's parameter type.
* A function's `_` parameter (from the placeholder) is bound as a variable; `_` in every other pattern is a
  wildcard. (Binding it everywhere would let `match _.k { _ => _.v }` read the wrong value.)
* Commands are called with one record; the command's input contract is checked when the plan is **built**, so a
  malformed call faults before any effect, and the host's output contract when it is executed.
* Partial applications normalise (`(f @ a) @ b` is one `Partial(f, a ∪ b)`), so the partial-application laws hold on
  encodings, not only observationally.

## Reviews

Two adversarial reviews (2026-12-09): 14 findings, then 11 in the fixes; all fixed, each with a regression test in
`tests/test_review.py` checked to fail on the code before it. The lessons worth keeping: every kind that *holds*
values must count toward size (closures, plans, partials, contracts, refs), or a DAG hides an exponential encoding
behind O(1) fuel; caches belong to the evaluation (`Ctx`), never the module; anything that decodes untrusted JSON
must turn every failure into a fault.

## Fuel (what is charged)

1 per core node evaluated; 1 per call; 1 per 4 parameters bound; 1 per 16 names passed over in a lookup; 1 per
element/field built (lists, records, `+`, `map`, `range`, `product` n·m, `sequence` per row); string work at 1 per 64
characters; sorts n + n·⌈log₂n⌉; 1 per node compared by `==`; 1 per node a contract visits; 1 per plan node executed.
Values built are measured (memoised per object) against the size limit. One `Budget` is shared by everything a
computation does, including continuations run during plan execution (`tests/test_security.py` checks it).

## Testing

`tests/test_conformance.py` runs `conformance/*.json` (264 cases); `test_laws.py` checks every law of SPEC §16 over
seeded generated values for all five contexts (plans observed by result and trace against a deterministic host);
`test_serialization.py` round-trips data, closures, partials and plans and re-executes them; `test_security.py` covers
purity, authority and shared budgets; `test_check.py` covers the checker, including "never refutes a program that
runs" over every fixture.

For the JavaScript evaluator (phase 5): fixtures will need their `core` frozen (the parser is Python-only, as in v1);
`fixture_host` is data-driven so JS can build the same host.
