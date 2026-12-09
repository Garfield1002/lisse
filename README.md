# Lisse (formerly Twig 2)

**Lisse — a functional language for seamless composition.** Twig 2 is being rebuilt as Lisse, an independent,
embeddable language: see [`docs/LISSE-REPORT.md`](docs/LISSE-REPORT.md) and [`spec/core.md`](spec/core.md). The new
implementation is `lisse/` (`import lisse; lisse.evaluate(lisse.parse("let x = 20; x + 22"))`); what follows
describes Twig 2 (`twig/`), kept as reference until Lisse covers it.

# twig-next (Twig 2)

Twig v2: a small, interpreted, gradually typed, functional language. Pure evaluation is safe for untrusted code;
effects are **descriptions** (Plans) that a host executes, authorizing every command.

*Rich semantics. Pragmatic typing. Composable effects. Explicit authority.*

Status: Phase 0 (specification) plus a Python vertical slice through phases 1–4. Independent of Grovy; nothing
here is integrated. Python standard library only, no build step.

```sh
python3 -m twig                       # REPL (:help); -e 'EXPR' for one expression
python3 -m unittest discover -s tests -t .
```

```
twig> let add = (a, b: Int) => a + b
twig> sig(add @ {a: 1})
{params: [{name: "b", type: "Int", required: true}], returns: "Any"}
twig> do { x <- some(5); some(x) }               // a plain final expression is lifted: nested
some(some(5))
twig> do { x <- some(5); <- some(x) }            // `<-` continues in the same context
some(5)
twig> let copy = (s, d) => do { r <- content.get({of: s}); <- content.new({of: d, from: r.content}) }
twig> effects(copy("a", "c"))                    // inspecting performs nothing
{known: [{cmd: "content.get", args: {of: "a"}}], dynamic: true}
twig> :run copy("a", "c")                        // the host executes and authorizes
{version: "1"}
twig> :as agent (session.send @ {session: "t1"})({text: "hi"})
fault denied: agent may not run session.send
```

| | |
|---|---|
| [`docs/SPEC.md`](docs/SPEC.md) | the language: values, types, syntax, core, semantics, interfaces, `do`, plans, host, security, limits, serialization, laws, worked examples |
| [`docs/OPEN-QUESTIONS.md`](docs/OPEN-QUESTIONS.md) | provisional decisions and contradictions awaiting review |
| [`docs/NOTES.md`](docs/NOTES.md) | implementation notes: layout, what came from v1, how fuel is charged |
| [`docs/HANDOFF.md`](docs/HANDOFF.md) | where the work stands and what comes next (start here) |
| [`docs/ACCEPTANCE.md`](docs/ACCEPTANCE.md) | the brief's acceptance examples and where each is demonstrated |
| [`docs/PORTABILITY.md`](docs/PORTABILITY.md) | what the JS evaluator needed beyond the spec (input for the next spec revision), incl. the fuel schedule |
| `js/twig.js`, `js/check.js` | the JavaScript evaluator (cores only; `node js/check.js` runs the fixtures) |
| `conformance/*.json` | language fixtures, shared with the future JavaScript evaluator |
