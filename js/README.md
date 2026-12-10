# Lisse in JavaScript

The JavaScript implementation of Lisse's canonical core, library, types, dictionaries, plans, embedding API, value
encoding and modules. It consumes **canonical ASTs** (spec/core.md); the surface parser is Python-only (spec §53
allows one implementation to produce the portable AST for the other). Plain scripts, no build step, no npm, no
dependencies; Node ≥ 18 or a browser.

## Files

One file per Python module, mirroring it **name for name**, so the two can be read side by side and a fix in one is
easy to carry to the other:

| file | mirrors | what |
|---|---|---|
| `lisse/values.js` | `lisse/values.py` | Fault, Tagged, Param, Closure, Native, Partial, Extension, kind, describe, numbers (`norm`, `numstr`), `equal`, `dumps`, `loads` |
| `lisse/core.js` | `lisse/core.py` | `prepare` (validation, key order, Global marking), `free_vars`, `load_program` |
| `lisse/machine.js` | `lisse/machine.py` | Env, `lookup`, requests (Call, Eval, TailCall, TailEval), Machine (the explicit-stack evaluator) |
| `lisse/types.js` | `lisse/types.py` | Type, NominalType, Branded, Contracted, TypeCtor, checks and contracts |
| `lisse/stdlib.js` | `lisse/stdlib.py` | the standard library natives, dictionaries |
| `lisse/plans.js` | `lisse/plans.py` | Command, effects, the executor, `to_host` / `from_host` |
| `lisse/encoding.js` | `lisse/encoding.py` | value encoding and decoding |
| `lisse/host.js` | `lisse/host.py` | Host, MockHost, RefValue, `fixture_host` |
| `lisse/extension.js` | `lisse/extension.py` | decisions, Context, Provider (the SDK), EffectContext, live handles (Cell, Watch, Reader, Writer, END, RetainedLog, StreamHandle, Promise), Bytes, Registry |
| `lisse/hosting.js` | `lisse/hosting.py` | the standard operations, `std_env`, the `Hosting` class Runtime extends (register, create_context, prefer, decisions, execute, execute_async, tasks) |
| `lisse/runtime.js` | `lisse/runtime.py` | Runtime |
| `lisse/modules.js` | `lisse/modules.py` | module resolution (`DictLoader`; loaders return canonical module envelopes, as there is no parser) |
| `lisse/init.js` | `lisse/__init__.py` | `standard_env`, `machine`, `evaluate`, `run`, loading the prelude |
| `lisse/prelude.js` | `lisse/prelude.lis` | **generated** by `tools/js_prelude.py`: the prelude's canonical AST (tests check it is current) |
| `lisse/std.js` | `stdlib/*.lis` | **generated** by `tools/js_std.py`: the standard modules' canonical ASTs and the standard operations' input types (tests check it is current) |
| `lisse.js` | | the entry: loads the files above in order; `require("./js/lisse.js")` returns the API |
| `check.js` | | runs `conformance/*.json` (and `--batch` for the differential test) |

## Conventions

**Modules.** Each file is an IIFE that adds its module to one global namespace object:

```js
(function () {
  "use strict";
  const L = globalThis.Lisse || (globalThis.Lisse = {});
  ...
  L.values = { Fault, Tagged, ... };       // the Python module's public names, same spelling (snake_case kept)
})();
```

Load order: values, core, machine, types, stdlib, plans, encoding, host, extension, hosting, runtime, modules, prelude,
std, init. A file may
destructure at load time only from files earlier in that order; anything later is reached at call time
(`L.stdlib.LIB`), as the Python code does with its function-level imports. `L.machine` is the exception: init.js
replaces it by the API's `machine()` function, so read the machine module's names (`POLL_EVERY`, ...) at load time.
Names stay as in Python (`well_formed`, `check_gen`, `TypeCtor`) so a reader can grep both.

**Values.**

| Lisse | Python | JavaScript |
|---|---|---|
| null, Bool | `None`, `True/False` | `null`, `true/false` |
| Num | `int` (integral and safe) or `float` | `number` (after `norm`: no -0, NaN, ±Infinity). `is_int(v)` is `Number.isInteger(v) && Math.abs(v) <= SAFE` |
| Str | `str` (code points; no lone surrogates) | `string`; **length, indexing, slicing in code points** (`Array.from(s)`), never UTF-16 units |
| List | `list` | `Array` |
| Record | `dict` (insertion order) | **`Map`** (insertion order, any string key, no prototype surprises). `type(x) is dict` is `x instanceof Map` |
| Tagged | `Tagged(tag, value=NOPAY)` | `new Tagged(tag, value = NOPAY)`; `NOPAY` and `ABSENT` are unique objects |
| everything else | classes | classes of the same name and fields |

**Ordering.** Python's `sorted()` on strings orders by code point. JavaScript's default sort compares UTF-16 code
units, which differs above U+FFFF: always sort keys with the shared `cp_compare` (values.js).

**Identifiers in a prepared AST.** Python marks a free identifier with `Global`, a `str` subclass. JS strings can't
be subclassed: `prepare` replaces such an identifier by an instance of `class Global { constructor(name) }`
(values.js or core.js exports it); local identifiers stay strings. The machine dispatches on `typeof e === "string"`
(local lookup) and `e instanceof Global` (lookup from `env.top`). Code that reads names (`free_vars`, the encoder's
`plain_ast`) treats a Global as its name.

**Generators.** Python generator natives (`yield Call(...)` / `yield Eval(...)`, returning a value or a TailCall)
become `function*` with the same protocol: the machine calls `gen.next(value)` / `gen.throw(fault)`, and
`{done: true, value}` is Python's `StopIteration.value`. `yield from g` is `yield* g`. A native's `gen` flag says
whether `impl` is a generator function.

**Async.** Python's coroutines and asyncio tasks are Promises here: a handler or standard operation may return a
Promise (Python: an awaitable), `execute` refuses one exactly where Python refuses an awaitable, and
`execute_async` runs `async.spawn` tasks as Promise-driven loops (`hosting.js` `Task`). Cancelling a task rejects
its current wait with `Cancelled` (Python's `CancelledError`) and calls the awaited value's `cancel()` if it has
one, so anything that waits (sleep, cells, retained logs, joins, copies) gives one; a task checks it was cancelled
after every wait. Python's `inspect.isawaitable` is `is_thenable`. A promise a synchronous caller refuses (a
policy's, a canonicalizer's, a pure native's) always gets a rejection handler: none may end the process. The
embedder cancels `execute_async` with an `AbortSignal` (`{signal}`, the fourth argument); `poll` is never called
while an execution waits (docs/PORTABILITY.md).

**Faults.** `class Fault extends Error` with `code` and `message` (and the same subclasses/marks as Python:
`Mismatch`, `lisse_own`). Only Faults leave the evaluator; a JS exception inside it is `internal`, like Python.

**Identity memos.** Python's `id(x)`-keyed dicts are `Map`s keyed by the object itself (or `WeakMap`).

**Numbers.** Arithmetic must give what Python gives after `norm` (Python computes on exact ints when both operands
are ints, then normalises; for operands that are doubles this is the same as one correctly rounded IEEE operation).
Port `numstr`, integer division and modulo signs, `round` (Python's banker's rounding vs JS's `Math.round`), and
overflow checks exactly as the Python code has them.

**No host recursion.** Python's evaluator, checks, equality, encoding and copying are iterative (explicit stacks)
so deep values and deep recursion work: keep them iterative in JS (Node's stack is smaller than Python's limit).

## Correspondence is the specification

Where the spec documents (spec/*.md) are silent, the Python code is the reference. Any intentional difference
between the two implementations is a bug unless it is listed in docs/PORTABILITY.md.
