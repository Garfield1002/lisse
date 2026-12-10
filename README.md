# Lisse

**A functional language for seamless composition.** Small, embeddable, pure by default: programs compute values,
and effects are **plans** (descriptions) that the embedding host executes, authorizing every command. Types are
values, contracts are checked at runtime, computational dictionaries (Option, Result, List, Extension, your own) drive
`do` blocks, and every value — closures included — has a portable JSON encoding.

The **extension standard library** (Python and JavaScript) makes Lisse a programmable interface between independently written
components: providers (in process, or any language over a small protocol; a Rust SDK is included) register
operations, resource types and interface implementations; generic consumers discover and compose them; every
actual invocation is decided by the administrator's policy, `restrict` narrows a computation, `sudo` elevates one
scope with the user's approval and never lets deny through. See [`spec/extension.md`](spec/extension.md) and
`examples/demo`.

Two implementations agree on one canonical JSON AST: Python (`lisse/`, with the surface parser) and JavaScript
(`js/`, canonical ASTs). Python standard library only; no build step; no dependencies. Independent of any
application.

```python
import lisse
from lisse import Host, Runtime

host = Host(authorize=lambda call: call.context == "alice")

@host.command("files.read", input="{path: Str}", output="Str")
def read(call):
    return open(call.args["path"]).read()

rt = Runtime(host)
plan = rt.run('do { t <- files.read({path: "notes.md"}); <- Extension.pure(upper(t)) }')   # performs nothing
rt.inspect(plan)                         # the invocations it shows
rt.execute(plan, context="alice")        # runs it, every invocation authorized
rt.encode(plan)                          # portable JSON (spec/values.md)
```

```sh
python3 -m unittest discover -s tests -t .     # Python, the conformance suite, JS (when node is installed)
node js/check.js                               # the conformance suite through JavaScript
python3 tools/conformance.py --update          # refreeze conformance results from Python (review the diff)
python3 tools/js_prelude.py && python3 tools/js_std.py   # regenerate the JS prelude / standard modules after editing the .lis files
```

| | |
|---|---|
| [`spec/core.md`](spec/core.md) | the canonical core: forms, scope, evaluation, faults |
| [`spec/types.md`](spec/types.md) | types as values, contracts, refinement, nominal and recursive types |
| [`spec/dictionaries.md`](spec/dictionaries.md) | computational dictionaries, `do` |
| [`spec/effects.md`](spec/effects.md), [`spec/embedding.md`](spec/embedding.md) | plans, commands, execution, the host API |
| [`spec/extension.md`](spec/extension.md), [`docs/PROTOCOL.md`](docs/PROTOCOL.md) | the extension library: contexts, policies, sudo, interfaces, async, Watch, Stream; the provider protocol |
| [`spec/values.md`](spec/values.md) | the runtime value encoding (closures, graphs, types, plans) |
| [`spec/modules.md`](spec/modules.md) | modules: records of bindings, host-controlled loading |
| [`docs/PORTABILITY.md`](docs/PORTABILITY.md) | Python and JavaScript: what is the same, what differs |
| [`docs/OPEN-QUESTIONS.md`](docs/OPEN-QUESTIONS.md) | decisions taken, and those still open |
| [`docs/HANDOFF.md`](docs/HANDOFF.md) | where the work stands (start here) |
| [`docs/LISSE-REPORT.md`](docs/LISSE-REPORT.md) | the phase 0 report (history: Lisse grew out of Twig 2, tag `twig2-reference`) |
| `stdlib/*.lis`, `sdk/rust`, `examples/demo` | the library's Lisse side, the Rust provider SDK, the demonstration |
| [`docs/GROVY-PROPOSAL.md`](docs/GROVY-PROPOSAL.md) | how Grovy could host Lisse (a proposal; Grovy unchanged) |
| `conformance/*.json` | the cross-runtime suite: sources, canonical ASTs, frozen results |
| [`js/README.md`](js/README.md) | the JavaScript implementation |
