# Python and JavaScript: what is portable

Status: stage 5 (2026-12-10). The language is the same in both implementations: `node js/check.js` parses every
source of `conformance/*.json` to its frozen canonical core (or its expected parse error) and runs every case,
`tests/test_js.py` compares the two on seeded random canonical cores (0 disagreements; by design, faults are
compared by code and `err({code, message})` values without their message), and `tests/test_js_parser.py` compares
the two parsers on about 29,000 sources (the same AST, fresh names included, or the same error message, line and
column).

## Same by construction

* **Numbers**: one representation (spec/values.md §2). Python normalises after every operation to what an IEEE
  double holds (`norm`), so exact integer arithmetic on safe integers and one correctly rounded double operation
  agree. `numstr` writes numbers as JavaScript's `String(x)` does.
* **Strings** are sequences of code points in both: lengths, indexes and slices count code points, keys sort by
  code point (JavaScript's default comparison of UTF-16 units is never used).
* **Records** keep insertion order (Python `dict`, JavaScript `Map`); every operation that creates a record says its
  order (literal records and encodings: code-point order of the keys).
* **Encodings** (spec/values.md) are compared byte for byte through the canonical `dumps`, including the numbering
  of `shared` entries.
* Equality, evaluation order, faults' codes, contracts, dictionaries, plans, traces, modules: through the suite.

## Known differences (none affects a conformance result)

| where | difference |
|---|---|
| messages | fault messages differ in wording (they are not part of the language): where Python quotes a `repr` or a type name, JavaScript writes JSON or a JS type name |
| parsing | the same parser (`js/lisse/parser.js` is `lisse/parser.py`), producing the same ASTs (objects as `Map`s in JavaScript) and errors. Each can run out of host stack before `MAX_DEPTH` stops it: chains that recurse without counting a level (`!!!…x`, `- - …x`, `a ?? b ?? …`, `a ? b : c ? …`), and in Python (default recursion limit 1000) also nested records, calls and matches some 50 to 70 levels deep. Both then refuse the source with "nested too deeply for the parser (the host stack ran out)", but at a depth, and so a position, that depends on the host's stack (JavaScript's is deeper: it often reports `MAX_DEPTH`'s "nested too deeply" instead). The prelude and the standard modules come pre-parsed (`js/lisse/prelude.js`, `js/lisse/std.js`, generated), as a browser has no files to read |
| `upper`, `lower` | the host's Unicode case mappings (Python's `str.upper`, JavaScript's `toUpperCase`): the same full mappings, up to the Unicode version each engine ships |
| host data | a JavaScript handler returning `undefined` or a BigInt is refused (`contract`), as any non-Lisse object; return `null` for null. Host records may be `Map`s or plain objects |
| async | Python closes an un-awaited coroutine it refuses; JavaScript can't cancel a promise, so it attaches a no-op rejection handler |
| `from_host` depth | reading by a declared type is recursive in both (the host codec limit of 256 levels, fault `limit`, comes first); reading under `Any` is iterative in both |
| loaders | JavaScript's `DirectoryLoader` needs Node (a browser has no file system); it reads files as Python does (strict UTF-8, newlines translated), and names a read failure by Python's exception name |
| extension library | the same in-process library (`tests/test_js_extension.py` compares the two). No process protocol in JavaScript (`ProcessProvider`, `serve`: Python and Rust). Providers declare types as source text, type values or `{"$type": D}` (the generated `js/lisse/std.js` carries the standard operations' types), policies and composites are source text, functions or canonical ASTs. A handler gets `(ctx, args)` with args a `Map` (Python: keyword arguments) and may return a value or a Promise; binary data is a `Uint8Array` (Python: `bytes`) or `Bytes`. Request records and the `approve` hook's request are `Map`s |
| async tasks | Python's asyncio tasks are Promise-driven: a cancelled task stops where it waits (the wait is abandoned at once and what it waited on is told through its `cancel()`: a sleep's timer, a cell's or a retained log's waiter). A cancelled task never resumes past its wait, whether the wait succeeded or failed (checked after every wait, as asyncio raises `CancelledError` where the task resumes), and a task settles in the step that finishes it. A provider's pending promise can't be stopped: its result is ignored, and a stream end it gives after the execution ended, or after the waiting task was cancelled, is closed at once (Python cancels the provider coroutine, so it never opens one). Two tasks woken by the same event (both awaiting one promise) may resume in either order in either runtime, and the orders differ: in a race where one cancels the other, Python may finish the other first (`ok`, its effect done) where JavaScript cancels it first (`#cancelled`, no effect); either outcome is consistent, a cancelled task never acts afterwards. Python starts a coroutine when it is awaited, JavaScript an async function when it is called; tasks start on a later turn in both. Under `execute`, an asynchronous stream `close` at the execution's end is abandoned in both (Python closes the coroutine unrun; JavaScript can't, so it may finish) |
| `resource.uri` | a port of Python's `urllib.parse.urlsplit` (3.13) and `unquote`: the same on the tested cases; the deeper checks of bracketed IPv6 hosts and NFKC netlocs are Python's only |
| cancelling an execution | Python's embedder cancels the `execute_async` coroutine (`asyncio.wait_for`, `task.cancel()`); JavaScript's passes an `AbortSignal`: `execute_async(m, context, max_effects, {signal})`. Aborting stops the execution where it waits and ends it, its tasks and handles; the promise rejects with the fault `cancelled`. In both, `poll` is called between steps and invocations, never while an execution waits (a computation blocked on a sleep, a watch or a stream is cancelled this way, not by `poll`) |
| embedding API | the same names; JavaScript passes options as an object (`new Runtime(host, {poll, modules})`) and positional/named arguments as an array and a `Map` (`rt.call(f, [1], named)`) |

Any other difference is a bug. A new intentional one goes here and in `tests/test_js.py` `KNOWN`.
