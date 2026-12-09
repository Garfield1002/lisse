# Handoff (2026-12-09)

State of Twig v2 at the end of the first working session, for whoever continues.

## Where things are

* Repo: `~/dev/twig-next`, branch `main`, local only (**no remote: don't add or push one without the user's approval**).
  Independent of Grovy: don't modify `~/dev/grovy` (incl. its `twig` and `shell` branches); they are reference only.
* The brief (the user's "Twig v2 — Language design and implementation", phases 0–6) is the guiding document; it isn't
  stored in the repo. Its acceptance list is tracked in `docs/ACCEPTANCE.md`.
* Done: phase 0 (`docs/SPEC.md`), Python slice through phases 1–4 (`twig/`), phase 5 JS evaluator for cores
  (`js/twig.js`), shared fixtures (`conformance/*.json`, cores frozen by `tools/freeze.py`).
* Tests: `python3 -m unittest discover -s tests -t .` (66 tests + 280 conformance cases + a 2000-core Python/JS
  differential test; needs node) and `node js/check.js`. All green at commit `487441b`.

## Read first

1. `docs/OPEN-QUESTIONS.md`: the **Decided** table (the user's answers of 2026-12-09) is authoritative; then what is
   still open.
2. `docs/SPEC.md` (the language), `docs/NOTES.md` (implementation notes, the two review rounds' lessons).
3. `docs/PORTABILITY.md`: ~20 gaps the JS evaluator found where the spec wasn't enough (with proposed spec text,
   and a full fuel schedule). **Not yet folded into SPEC.md.**

## Next steps, in order

1. **Ask the user three questions** (they prefer prose questions with context and a recommendation, not option IDs):
   * Are fault *messages* part of the language? `attempt` exposes `{code, message}` as data, and one fixture pins a
     message. Recommendation: codes only are normative; messages informational (fixtures compare codes).
   * Record field order in type cores: JS reorders integer-like keys of JSON objects, so `sig`/type text can differ.
     Recommendation: show fields sorted by name (alternative: ordered field lists in the core).
   * Equality with functions inside: spec says "a fault anywhere inside"; both evaluators short-circuit
     (`[1, f] == [2, f]` is `false`). Recommendation: spec says "a fault when the comparison reaches a function".
2. **Fold PORTABILITY.md into SPEC.md** with those answers: the built-in library (parameters, argument check order,
   edge cases), the fuel schedule and size definition, the small items. Then adjust both evaluators/fixtures if any
   answer changes behaviour, and rerun the differential test.
3. **Phase 6: the Grovy integration proposal** (a document, no migration): what in Grovy becomes redundant
   (Callables as `{cmd, args}` records, watch specs, v1 twig), what adapts (rules return Plans; grant conditions
   through `decide`; host decoding by declared output types; command tables as the host contract), how interfaces,
   discovery (residual signatures → context menus), rules and reactive objects use it. Grovy's references:
   `docs/commands.md` and `docs/DESIGN.md` ("twig", "twig in grovy") on the `twig`/`shell` branches, and
   `docs/interfaces.md` (uncommitted, in the `interfaces-design` worktree under `~/dev/grovy/.claude/worktrees/`).
   It must also settle (with the user) the open authorization question: how an *indeterminate* condition combines
   with other grants.

## Working conventions the user has asked for

* Big changes get an adversarial review by a fresh agent (given the code, not conclusions), then a second pass on
  the fixes. Every bug fix gets a regression test checked to fail on the old code (worktree of the previous commit).
* Decisions that are the user's: ask, don't settle silently; record answers in OPEN-QUESTIONS.md.
* Python and JS must agree: change both, add a fixture, rerun `tools/freeze.py` if a parse changes.
* Stdlib only, no build step, no npm.

## Not done (known gaps)

Watch/Promise values (specified only), cancellation mechanism (`cancelled` code reserved), v1 built-ins `matches`,
`glob`, `duration`, `bytes`, a `to_text` printer, writing Twig values back as legacy host JSON (open question).
