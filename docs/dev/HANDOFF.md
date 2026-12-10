# Handoff (2026-12-10, Lisse; this copy is the `extension` branch's)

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
* **Stage 5 done**: value encoding (`spec/values.md`), modules (`spec/modules.md`, source files `.lis`), the
  conformance suite (`conformance/*.json`, frozen by `tools/conformance.py`), the JavaScript implementation (`js/`,
  see `js/README.md`, `docs/PORTABILITY.md`). Twig 2 is gone from the tree (local tag `twig2-reference`).
* Tests: `python3 -m unittest discover -s tests -t .`: Lisse's unit tests, `test_conformance.py` (every case
  through Python), `test_js.py` (every case through JS, and a seeded Python/JS differential test; skipped without
  node).

## Next

1. (Done) The user answered LISSE-REPORT.md §6: no library methods (`x.f(a)` reads field `f`; `x |> f(a)` is `f(x, a)`), fault messages not normative, directory renamed. Recorded in OPEN-QUESTIONS.md.
2. (Done) Stage 2, types as values (`spec/types.md`; `lisse/types.py`): commits `70bd0f6`, review fixes `9a76290`
   and the second-pass fixes after it. Known and accepted: `@` on an `Fn`-wrapped function checks the bound value,
   and each call checks it again (an `Fn`-typed one is wrapped twice); CPython GC slows ~100k-deep checks ~3×.
3. (Done) Stage 3, dictionaries (`spec/dictionaries.md`, `lisse/prelude.lis`): derived map/product/apply in a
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
5. (Done) Stage 5, modules and portability: `47fe528` encoding, `bd1210c` modules, `0663b18` conformance suite and
   Twig removed, then the JS implementation (written by three parallel agents porting module for module, then
   integrated: 0 disagreements). Decisions in OPEN-QUESTIONS.md ("Taken in stage 5").
6. (Done, Python and JavaScript; merged into main 2026-12-10 at the user's request) the user's **`GROVY_PLAN.md`** ("Lisse — Extension Standard Library Specification", in the repo root) replaces
   the report's stages 6–7: Extension (the successor of Plan), resources and interfaces, permissions (restrict,
   sudo), async and Watch, streams, provider SDK (Python, Rust), an independent demo, then a Grovy proposal.
   All eight steps built: spec/extension.md (with its deviations, §10), docs/PROTOCOL.md, docs/dev/GROVY-PROPOSAL.md,
   tests/test_extension.py, test_providers.py (needs cargo), test_demo.py. Decisions E1–E9 in OPEN-QUESTIONS.md.
   Since ported to JavaScript in process (`js/lisse/extension.js`, `hosting.js`, generated `std.js`;
   `tests/test_js_extension.py` compares the two). Not done: the provider protocol in JavaScript; protocol
   cancellation; Stream/Watch type constructors.
   The stream interfaces (Replayable, Seekable, Retained in `lisse/std/stream.lis`) came after a check against
   GROVY_PLAN, with the plan's §16 layout differences listed in spec §10.
   Reviewed four times by fresh agents (`194a6de`: ten fixes; `009f854`: seven more, mostly the provider protocol's
   callbacks; `fb7f97c`: the JavaScript port; `f2c7bbe`: the second pass on it), each fix with a regression test that fails on the code before it. Stage 5 had two review rounds too
   (`0f288d3`, `eae6f4b`, `55cad63`, then `77f95d7`), merged into main.
7. (2026-12-10) Documentation and packaging, agreed with the user (see the plan in their memory notes): one-pass
   parsers in both languages (`lisse/parser.py`, `js/lisse/parser.js`, grammar in spec/syntax.md; differential test
   tests/test_js_parser.py, 29k sources), `lisse.show` in both, install from GitHub (`pyproject.toml`, the standard
   modules moved to `lisse/std/`, generated `js/lisse.bundle.js`), the site (`site/src` -> `tools/site_build.py` ->
   `site/*.html`, samples run by tests/test_site.py; served by GitHub Pages from the repo root via `index.html`
   and `.nojekyll`, once the user enables it), the notes/tags/git example (`examples/notes`), MIT licence.
   `interfaces.discover` now judges only the operations the arguments apply to (spec/extension.md §4).
   Not published anywhere but GitHub; no package registry.

## Conventions the user asked for

Adversarial review by a fresh agent per stage (given the code, not conclusions), then a second pass on the fixes;
every bug fix gets a regression test checked to fail on the old code. Decisions that are the user's: ask (in prose,
with context and a recommendation), record answers in OPEN-QUESTIONS.md. Python standard library only; no build
step; Python and JS must agree (JS is rebuilt in stage 5).
