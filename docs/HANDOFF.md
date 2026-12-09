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
  (`stdlib.py`), desugaring of the Twig parser's output (`desugar.py`; the parser `syntax.py` is Twig's, unchanged).
* `twig/`, `js/twig.js`, `conformance/`, `docs/SPEC.md`, `docs/PORTABILITY.md`: Twig 2, frozen as reference. They are
  removed once `lisse/` covers them (stage 5).
* Tests: `python3 -m unittest discover -s tests -t .` (Twig's 66 + Lisse's). `tests/test_lisse_fixtures.py` runs
  Twig's fixtures through Lisse; `tests/lisse_pending.json` lists the ones awaiting a stage (each must still fail).

## Next

1. (Done) The user answered LISSE-REPORT.md §6: no library methods (`x.f(a)` reads field `f`; `x |> f(a)` is `f(x, a)`), fault messages not normative, directory renamed. Recorded in OPEN-QUESTIONS.md.
2. Stage 2: type descriptors as values (`Int`, `List(T)`, record-shaped types, `Record`, `Union`, `Tag`, `Fn`,
   `nominal`, `refine`, `Lazy`), `check`/`conforms` natives (the machine already calls them for parameter and return
   contracts and `check` patterns), higher-order contracts, `sig` with dependent residual signatures, contracts at
   `bind` time. The parser must accept type expressions in expression position (`List<Int>`, `Vector(n, T)` as an
   annotation) and `if c then a else b`, `letrec ... and ...`.
3. Then stages 3–7 as in the report.

## Conventions the user asked for

Adversarial review by a fresh agent per stage (given the code, not conclusions), then a second pass on the fixes;
every bug fix gets a regression test checked to fail on the old code. Decisions that are the user's: ask (in prose,
with context and a recommendation), record answers in OPEN-QUESTIONS.md. Python standard library only; no build
step; Python and JS must agree (JS is rebuilt in stage 5).
