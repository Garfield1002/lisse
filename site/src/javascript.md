title: JavaScript — Lisse
# Lisse in JavaScript

<p class="lead">The same language and library as in Python, for Node and browsers. The
<a href="repl.html">playground</a> is built on it.</p>

The same language and library as in Python, in plain JavaScript: no dependencies, no build step. It runs in Node 18+
and in browsers.

## Install

One file, `js/lisse.bundle.js`. In a page:

```html
<script src="https://cdn.jsdelivr.net/gh/Garfield1002/lisse@main/js/lisse.bundle.js"></script>
<script>
  const rt = new Lisse.Runtime();
  console.log(Lisse.show(rt.run("[1, 2, 3] |> map(_ * 10)")));    // [10, 20, 30]
</script>
```

In Node, from a clone of the repository (or a copy of the file):

```js
const L = require("./js/lisse.bundle.js");
```

`js/lisse.js` loads the separate files of `js/lisse/` instead, which is handier when working on Lisse itself.

## Evaluate

```js run
const L = require("./js/lisse.bundle.js");

const rt = new L.Runtime();
const total = rt.run("items => items |> map(_.price * _.qty) |> sum");
const order = [new Map([["price", 2.5], ["qty", 4]]), new Map([["price", 1], ["qty", 3]])];
console.log(rt.call(total, [order]));                        // -> 13
console.log(rt.run("rate * 100", new Map([["rate", 0.2]])));  // -> 20
console.log(L.show(rt.run("{a: [1, some(2)], b: #done}")));  // -> {a: [1, some(2)], b: #done}
```

- `rt.run(source, values)` parses and evaluates; `values` is a `Map` of extra names.
- `rt.parse(source)` gives the canonical AST; `rt.evaluate(ast, values)` evaluates one.
- `rt.call(fn, [args])` calls a Lisse function value.
- `L.show(value)` writes a value as Lisse source; it gives the same text as Python's `lisse.show`.

### Values

| Lisse | JavaScript |
|---|---|
| `null`, `true`, numbers, strings | `null`, `true`, `number`, `string` |
| lists | `Array` |
| records | **`Map`** (keys in order, any string as a key) |
| tagged values | `L.values.Tagged` (`.tag`, `.value`) |
| `ref(type, id)` | `L.RefValue` (`.type`, `.ref`) |
| functions, types, Extensions | opaque values |

Strings are measured in characters (code points), as in Python: `len("😀")` is 1.

### Errors

```js run
const L = require("./js/lisse.bundle.js");

const rt = new L.Runtime();
try {
  rt.run("1 +");
} catch (e) {
  console.log(e instanceof L.ParseError, e.line, e.col, e.message);   // -> true 1 4 unexpected end of input
}
try {
  rt.run("check(-1, refine(Int, n => n >= 0))");
} catch (e) {
  console.log(e instanceof L.Fault, e.code);                           // -> true contract
}
```

Lisse has no step limit: pass `{poll}` to `new L.Runtime(null, {poll})` and throw
`new L.Fault("cancelled", "...")` from it to stop a long computation.

## Providers and execution

Providers, contexts, policies, `restrict`, `sudo`, interfaces, async tasks, watches and streams work as in Python.
Handlers receive the context and the arguments as a `Map`, and may return a promise.

```js run
const L = require("./js/lisse.bundle.js");

const notes = { a: "Q3 budget", b: "Pizza dough" };
const app = new L.Provider("org.example.notes", { namespace: "notes" });
app.resource_type("Note");
app.effect("read", { input: "{of: Ref<Note>}", output: "Str", authorization: { action: "read", target: "of" } },
  (ctx, args) => notes[args.get("of").ref]);

const rt = new L.Runtime();
rt.register(app);
const alice = rt.create_context("alice", 'r => if r.action == "read" then auth.allow else auth.deny');

const m = rt.run('notes.read({of: ref("Note", "a")}) |> extension.map(upper)');
console.log(L.show(rt.execute(m, alice)));                  // -> "Q3 BUDGET"
```

- `new L.Provider(id, {namespace})`, then `.effect(name, {input, output, authorization, domain}, handler)`,
  `.pure(name, {input, output}, fn)`, `.resource_type(name, {canonicalize})`, `.implements(type, interface, ops)`.
- `rt.execute(m, context, max_effects)`; `await rt.execute_async(m, context, max_effects, {signal})` for promises,
  tasks and waiting streams. An `AbortSignal` cancels the execution.
- Errors from handlers: `throw new L.Fault("not_found", "...")`.

## What JavaScript doesn't have yet

- The provider protocol: providers in other processes (and so the [Rust SDK](rust.md)) need a Python host.
  Everything in-process works.
- `DirectoryLoader` (modules read from files) is Node-only; in a browser use `L.DictLoader`.

[docs/PORTABILITY.md](../docs/PORTABILITY.md) lists every difference between the two implementations; the tests
run the same programs in both and compare.

## Reference

| call | does |
|---|---|
| `new L.Runtime(host, {poll, modules})` | a runtime |
| `rt.parse(src)`, `rt.evaluate(ast, values)`, `rt.run(src, values)` | parse, evaluate, both |
| `rt.call(fn, args)`, `rt.encode(v)`, `rt.decode(data)` | call a function; portable JSON form of a value |
| `rt.register(p)`, `rt.prefer(...)`, `rt.create_context(principal, policy, approve)` | providers and contexts |
| `rt.inspect(m)`, `rt.execute(m, ctx)`, `rt.execute_async(m, ctx, max, {signal})` | look at, run an Extension |
| `L.show(v)`, `L.parse(src)`, `L.ParseError`, `L.Fault` | text of a value, parsing, errors |
