title: Send programs anywhere — Lisse
# Send programs anywhere

<p class="lead">A Lisse program is data. A client can build it in a browser and send it to a server, which runs it
under its own rules. This guide covers the JSON form, inspecting programs before running them, and a minimal
server.</p>

## A program is JSON

Every program has one **canonical JSON form**. Here a browser (JavaScript) builds a program:

```js run
const L = require("./js/lisse.bundle.js");

const program = { lisse: 1, expr: new L.Runtime().parse('notes.search({query: "budget"})') };
console.log(L.dumps(program));
// -> {"expr":[["get","notes",["quote","search"]],{"query":["quote","budget"]}],"lisse":1}
```

And a server (Python) runs it, in the client's context:

```python run
import json, lisse
from examples.tour.demo import runtime

body = '{"expr":[["get","notes",["quote","search"]],{"query":["quote","budget"]}],"lisse":1}'
rt, clients = runtime()
plan = rt.evaluate_program(json.loads(body))                  # evaluate: builds the plan, runs nothing
print(lisse.show(rt.execute(plan, context=clients["alice"])))
# -> [ref("Note", "q3"), ref("Note", "offsite")]
```

`{"lisse": 1, "expr": ...}` is the envelope: a version and the program. Python and JavaScript produce and accept
the same JSON, and the conformance tests check that they evaluate it the same way.

The JSON carries **no authority**. It names operations, but whether any of them runs is decided by the context the
server picks, usually from the client's credentials and never from the program.

## Look before you run

Because evaluating a program only builds a plan, a server can examine it first:

```python run
from examples.tour.demo import runtime

rt, clients = runtime()
plan = rt.run('''do {
  hits <- notes.search({query: "budget"});
  _ <- traverse(hits, h => notes.tag({of: h, tag: "money"}));
  tagged <- notes.find({tag: "money"});
  tagged
}''')
info = rt.inspect(plan)
print([step["cmd"] for step in info["known"]], info["dynamic"])     # -> ['notes.search'] True
```

`known` lists the operations the plan will call first, with their arguments. `dynamic` is `True` when later steps
depend on earlier results and so can't be known yet. Use it to log intent, to show a user what is about to
happen (this is what `sudo` approval shows), or to reject a program outright.

## Any value travels: functions too

`rt.encode(value)` turns any value into JSON, including functions and plans, and `rt.decode(data)` turns it back.

```python run
import lisse

rt = lisse.Runtime()
data = rt.encode(rt.run("x => x + 1"))
print(data)                                    # -> {'lisse': 1, 'value': {'$fn': {'body': ['add', 'x', 1], 'captures': {}, 'params': ['x']}}}
print(rt.call(rt.decode(data), 41))           # -> 42
```

So a client can send a callback, or a server can return a plan for later. What can't travel is anything **live**:
an open stream, a running task, raw bytes. Encoding one gives the fault `unencodable`.

## A server with one endpoint

The [worked example](example.md) has a complete HTTP server. Its core is a few lines:

```python
ctx = contexts[token]                                       # who the client is: from its credentials
plan = rt.evaluate_program(json.loads(body))                # the program: data, no authority
result = rt.execute(plan, context=ctx, max_effects=1000)    # every step decided by ctx's policy
reply({"result": rt.encode(result)})
```

Before exposing it, also:

- **cap the request size** (source is at most 65536 characters anyway);
- **bound the time**, with `lisse.Runtime(poll=...)` raising `lisse.Fault("cancelled", ...)` past a deadline;
- **bound the work**, with `max_effects`;
- **keep provider errors private**: the fault `failed` means a provider broke, and its message is for your logs.

## Across languages

| | Python | JavaScript |
|---|---|---|
| parse source into JSON | `rt.parse(src)` | `rt.parse(src)`, then `L.dumps(...)` |
| run a JSON program | `rt.evaluate_program(envelope)` | `rt.evaluate_program(envelope)` |
| encode and decode values | `rt.encode(v)`, `rt.decode(d)` | `rt.encode(v)`, `rt.decode(d)` |

[docs/PORTABILITY.md](../docs/PORTABILITY.md) lists the few places where the two implementations differ, none of
them in results. The JSON form itself is specified in [spec/core.md](../spec/core.md), and encoded values in
[spec/values.md](../spec/values.md).

Next: [the worked example](example.md).
