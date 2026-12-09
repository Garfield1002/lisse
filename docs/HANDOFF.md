# Handoff (2026-12-09, Lisse)

Twig 2 has been renamed **Lisse** and is being rebuilt against the user's "Lisse — Language Design and
Implementation Specification" (not stored in the repo; its section numbers are §n in the docs). Start with
[`LISSE-REPORT.md`](LISSE-REPORT.md): what changed, what is kept, decisions D1–D15, questions for the user, and the
staged plan.

## Where things are

* Repo: `~/dev/lisse` (renamed from `~/dev/twig-next`), branch `main`, local only (**no remote: don't add or push one without the user's approval;
  publish nothing**). Independent of Grovy: don't modify `~/dev/grovy`.
* `lisse/`: the new implementation. **Stage 1 done** (commits `6be22e5`..; two review rounds fixed): canonical core (`spec/core.md`),
  explicit-stack evaluator (`machine.py`: tail calls, deep recursion, no fuel, generator natives), library
  (`stdlib.py`), desugaring of the Twig parser's output (`desugar.py`; the parser `syntax.py` started as Twig's: no library methods, types in expressions, `if/then/else`, `letrec`). **Stages 2–4 done**: types, dictionaries, plans and embedding.
* `twig/`, `js/twig.js`, `conformance/`, `docs/SPEC.md`, `docs/PORTABILITY.md`: Twig 2, frozen as reference. They are
  removed once `lisse/` covers them (stage 5).
* Tests: `python3 -m unittest discover -s tests -t .` (Twig's 66 + Lisse's). `tests/test_lisse_fixtures.py` runs
  Twig's fixtures through Lisse; `tests/lisse_pending.json` lists the ones awaiting a stage (each must still fail).

## Next

1. (Done) The user answered LISSE-REPORT.md §6: no library methods (`x.f(a)` reads field `f`; `x |> f(a)` is `f(x, a)`), fault messages not normative, directory renamed. Recorded in OPEN-QUESTIONS.md.
2. (Done) Stage 2, types as values (`spec/types.md`; `lisse/types.py`): commits `70bd0f6`, review fixes `9a76290`
   and the second-pass fixes after it. Known and accepted: `@` on an `Fn`-wrapped function checks the bound value,
   and each call checks it again (an `Fn`-typed one is wrapped twice); CPython GC slows ~100k-deep checks ~3×.
3. (Done) Stage 3, dictionaries (`spec/dictionaries.md`, `lisse/prelude.lisse`): derived map/product/apply in a
   Lisse prelude, `operation`, `flatten_m`/`lift2`/`map_m`/`fold_m`, State monad in `do`/`sequence`/`traverse`, law
   tests. Departure from the report: `sequence`/`traverse` stay native (fast paths, and their malformed-dictionary
   faults are `context`, which Lisse code can't raise); the prelude holds the derivations and the helpers. Two
   review rounds fixed (`3f91c99` and after). Surface limits now stated in spec/core.md §9 (do blocks ≤ 250
   statements; nesting 100). `as_dictionary` is a new public library name (do C checks C with it).
4. (Done) Stage 4, plans and embedding (`spec/effects.md`, `spec/embedding.md`; `lisse/plans.py` commands, `effects`,
   the executor and the host boundary codec; `lisse/host.py` Host/MockHost/refs; `lisse/runtime.py` Runtime): Twig's
   34 plan fixtures run (31 pass; namespace-as-record, `sig` text and `encode` are pending with reasons). Decisions in
   OPEN-QUESTIONS.md ("Taken in stage 4"). Two review rounds fixed (`4d38a23`, and the second pass after it: host
   data validated and copied both ways, linear boundary reading, shared poll counter, immutable type values).
   Not done here: encoding plans/continuations (stage 5), CLI (`lisse run`,
   D15), Promise/Watch/Stream.
5. Then stages 5–7 as in the report.

## Conventions the user asked for

Adversarial review by a fresh agent per stage (given the code, not conclusions), then a second pass on the fixes;
every bug fix gets a regression test checked to fail on the old code. Decisions that are the user's: ask (in prose,
with context and a recommendation), record answers in OPEN-QUESTIONS.md. Python standard library only; no build
step; Python and JS must agree (JS is rebuilt in stage 5).
