# Lisse

**Expose capabilities, not just data.** Clients send computations; your policy decides every step.

Lisse is a small functional language for APIs. Your application exposes operations; a client composes them into one
program and sends it; the program runs next to the data, and every operation it reaches is checked against the
client's policy.

```lisse
// one request: find the notes about the budget, tag them, list everything tagged "finance"
do {
  hits <- notes.search({query: "budget"});
  _ <- traverse(hits, h => notes.tag({of: h, tag: "finance"}));
  tagged <- notes.find({tag: "finance"});
  tagged
}
```

This program runs as is against the [tour's notes app](examples/tour/demo.py) (`tests/test_readme.py` checks it).
The [worked example](site/src/example.md)'s app returns search records rather than bare references, so there the
program tags `h.ref`.

```python
import lisse

rt = lisse.Runtime()
rt.register(notes_app)                                   # your operations, as a provider
alice = rt.create_context("alice", "policies.client")    # what alice may do, step by step
m = rt.evaluate_program(request_body)                    # {"lisse": 1, "expr": ...}: data, no authority
result = rt.execute(m, context=alice)
```

- **Documentation**: https://garfield1002.github.io/lisse/ (the same pages are in [`site/src`](site/src)):
  [a five-minute tour](site/src/tour.md), [how Lisse works](site/src/concepts.md), guides
  ([the language](site/src/language.md), [providers](site/src/providers.md), [policies](site/src/policies.md),
  [interfaces](site/src/interfaces.md), [sending programs](site/src/portable.md), [an example](site/src/example.md)),
  [Python](site/src/python.md), [JavaScript](site/src/javascript.md), [Rust](site/src/rust.md),
  [reference](site/src/reference.md) and [what works today](site/src/status.md).
- **Install**: `pip install git+https://github.com/Garfield1002/lisse` (Python), `js/lisse.bundle.js` (JavaScript, one
  file, Node or a browser), `lisse-provider = { git = "https://github.com/Garfield1002/lisse" }` (Rust providers).
- **Specifications**: [`spec/`](spec) ([syntax](spec/syntax.md), [core](spec/core.md),
  [extension library](spec/extension.md), [UX](spec/ux.md), ...).

No dependencies and no build step: Python's and JavaScript's standard libraries only. MIT licence.

## Working on Lisse

```sh
python3 -m unittest discover -s tests -t .     # everything (the JavaScript parts need node; the Rust ones cargo)
node js/check.js                               # the conformance suite in JavaScript
python3 tools/conformance.py --update          # refreeze conformance results (review the diff)
python3 tools/js_prelude.py && python3 tools/js_std.py && python3 tools/js_bundle.py   # regenerate JS files
python3 tools/site_build.py                    # regenerate the site from site/src
```

The full release checks (coreutils, the Rust SDK, the Files and Chats examples) are in
[`plan/v0.1.md`](plan/v0.1.md#verify-the-candidate). Examples and how to start them: [`examples/`](examples/README.md).
What changed: [`CHANGELOG.md`](CHANGELOG.md).

Python (`lisse/`) and JavaScript (`js/`) are two implementations that agree on one canonical JSON form; tests
compare them. [`docs/dev`](docs/dev) has the design notes and history.
