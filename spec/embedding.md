# Embedding Lisse (Python)

Status: stage 4 (2026-12-09), updated since. Spec §45, §29, §3. The JavaScript API mirrors it (js/README.md).

## 1. The steps are separate

```python
from lisse import Runtime, Host

host = Host(authorize=lambda call: call.context["user"] == "alice")

@host.command("files.read", input="{path: Str}", output="Str")
def read(call):                         # call.name, call.args (a copy of plain data), call.context
    return open(call.args["path"]).read()

rt = Runtime(host)
ast = rt.parse('do { t <- files.read({path: "notes.md"}); upper(t) }')    # surface -> canonical AST
plan = rt.evaluate(ast)                 # pure: an Extension, nothing performed
rt.inspect(plan)                        # {"known": [...], "dynamic": True}
rt.execute(plan, context={"user": "alice"})            # runs it
await rt.execute_async(plan, context={"user": "alice"})  # the same, awaiting coroutine handlers
```

| call | does |
|---|---|
| `rt.parse(src)` | surface syntax → canonical AST (`lisse.ParseError`) |
| `rt.evaluate(expr, values=None)` | pure evaluation of a canonical expression; `values` adds free names |
| `rt.evaluate_program(envelope, values=None)` | the same for a `{"lisse": 1, "expr": ...}` program (a record expression is never read as one) |
| `rt.run(src, values=None)` | `parse` + `evaluate` |
| `rt.call(fn, *args, **named)` | apply a Lisse function value |
| `rt.inspect(plan)` | `effects(plan)`, as a copy |
| `rt.execute(plan, context=None, max_effects=None)` | interpret a plan (§3) |
| `rt.execute_async(...)` | the same, `await`ing handlers that return awaitables |

Also: `rt.encode(value)` / `rt.decode(data)` (spec/values.md), and `lisse.show(value)`, a value as Lisse source text.
Not offered yet: `check` (static checking: decision D14), `format`.

## 2. Hosts

`Host(authorize=f, domain=None)`. **`authorize` is required**: `f(call) -> bool` decides every actual invocation
(spec §29); a host whose handlers authorize for themselves passes `lisse.allow_all`, so forgetting it never means
"allow everything". Anything but `True`/`False` (an awaitable too), or any exception (a `Fault` too), is the
fault `internal` (fatal).

`host.command(name, input="{}", output="Any", handler)` (or as a decorator). Names are dotted ASCII identifiers, none a
keyword or a core form (`fn`, `quote`, ...); a name can't be both a command and a namespace (`a` and `a.b`); its first part can't be a standard library
name, nor `ref`/`Ref` in a host with a domain (all refused by `command`, `ValueError`).
Types are Lisse type values or Lisse source text evaluated in the standard library (`"{of: Str, n?: Int}"`,
`"List<Str>"`, and `"Ref<content>"` in a host with a domain); the input must be a record type. `domain={"doc:file": ["content"], ...}` provides `ref`/`Ref`
(effects.md §5).

A handler gets a `HostCall` (`name`, `args`, `context`) and returns host data (§4), or raises `lisse.Fault(code,
message)` for a failure with its own code. The fault is rebuilt as a plain one: a code that isn't a non-empty Str
becomes `failed`, the message is made a Str; a host may raise the fatal `cancelled` (it stops the plan), but Lisse's
own fatal codes (`internal`, `effects`, `bad_core`) become `failed`. Any other exception is the fault `failed`. A handler may be `async`.

The runtime reads the host's environment (its namespaces and domain) once, when it is made.

`MockHost(grants, domain=None)` is a host for tests and demos: `grants = {caller: ["content.*", "session.send(session=t2)"]}`
(fnmatch on the name, optionally one required argument value); the context is the caller's name; every invocation that
reaches it is appended to `host.trace` as `{caller, cmd, args, ok, result}`: the outcome of authorization and the
handler (an output that then fails its contract is still `ok` there; an async result a sync `execute` refused is
`not_awaited`).

The clock (`time.now()`, spec/text.md §7) is the runtime's: `Runtime(host, clock=f)` (JavaScript: `new Runtime(host,
{clock})`), `f()` giving seconds since 1970, default `time.time` (`Date.now() / 1000`); an attribute, `rt.clock`.
Every reading is authorized: by `authorize`, with a call named `time.now`, arguments `{}` and the context (a MockHost
grant `time.*` allows it; it isn't traced, reaching no handler), after any restriction around it.

## 3. Execution

`execute(plan, context, max_effects)` interprets the plan's nodes (effects.md §4). The **context** is any object the
embedder chooses (who the plan runs for, their grants); it is passed unchanged to `authorize` and every handler,
for every invocation, including those built by continuations after earlier results. Lisse code can't read or change
it, and a plan, a function or a reference carries no authority of its own: authority is re-established at each
invocation.

Continuations run on the evaluator; the executor is a loop over an explicit stack, so plans of any depth and any
number of dependent steps don't use Python's stack. Invocations run one at a time, in plan order, also in
`execute_async`. A sync `execute` refuses a handler that returns an awaitable (fault `internal`).

## 4. The host boundary

Arguments go to the handler as checked Lisse values, copied (records, lists, tagged values, references, branded
values, plans): a handler mutating them can't change a Lisse value or a plan. Type values are immutable (their
record fields too; a `Ref<I>` type holds a frozen set of resource types, never the host's domain). Functions are
passed as they are: opaque to the host. Every value the runtime hands the embedder (from `evaluate`, `run`, `call`,
`inspect`, `execute`) is such a copy too. Copies keep sharing (each shared part copied once) and poll. Results come back as **host data read by the declared output type** (Twig decision 2, spec §41), then
checked against it:

| declared | host data | Lisse value |
|---|---|---|
| `Option<T>` | `null` / other | `none` / `some(<T>)` |
| `Known<T>` | `{"$unknown": r}` / other | `unknown(r)` / `known(<T>)` |
| `Result<T, E>` | `{"$err": e}` / other | `err(<E>)` / `ok(<T>)` |
| `List`, `Tuple`, `Map`, records | element-wise | |
| a nominal type | its representation | branded (the host declared it), after checking the representation |
| `Ref`, `Ref<I>` | `{"type": Str, "ref": Str}` | a reference |
| `Any` | plain JSON stays plain; the legacy `{"$unknown"}` / `{"$err"}` forms are read | |

Nothing is invented: data two readings could explain (`null` for `Option<Option<Int>>`, a union with two matching
alternatives, looking through refinements, nominal and `Lazy` types) is the fault `arg` ("ambiguous"). Tagged values
and references a host returns are read like data (validated and copied; a tagged payload is read under `Any`).
Recursive (`Lazy`) types are read through, and each piece of host data is read once per type (shared types stay
linear); under `Any` reading is iterative, so the 256 levels hold whatever the embedder's stack. Cyclic host data
is the fault `contract`. The result shares nothing with the host's data. Anything else is the fault `contract`: a Python object that isn't Lisse data, a number Lisse can't represent
(NaN, infinities, beyond ±2^1024), a non-string key, two keys equal once lone surrogates are replaced, or an encoded
value (`{"$tag": ...}`; reading encodings is stage
5). Host data deeper than 256 levels is the fault `limit` (a codec limit, not a language one).

## 5. Limits and cancellation

There is no fuel and termination isn't guaranteed (spec §3). The embedder's tools:

* `poll` (`Runtime(host, poll=f)`): called every 1024 evaluation steps, every 1024 plan steps and before each
  invocation; it may raise `Fault("cancelled", ...)`, which nothing in Lisse catches. A deadline is a `poll` that
  checks the clock.
* `max_effects` (per `execute`): more invocations than that is the fault `effects`, also uncatchable.
* Memory, CPU and isolation are not Lisse's: run untrusted programs in a process the embedder can kill.

### 5.1 Cooperative scheduling

Lisse code has no way to yield, and needs none: an **asynchronous** execution (`execute_async`, and every task it
spawns) is preempted at the evaluator's own check points. Each driver holds a time **slice** (`Runtime(...,
slice=0.01)`, seconds; JavaScript: `new Runtime(host, {slice})`; an attribute, `rt.slice`, read when each execution
or task starts). Once the slice is spent, the execution pauses at the next check point and lets the event loop run
(Python: `await asyncio.sleep(0)`; JavaScript: a macrotask, `setImmediate` in Node, a `MessageChannel` message in a
browser), then resumes where it stopped with a fresh slice. The check points:

* every 1024 evaluation steps of a continuation (`map`, `flat_map`, a `check` node; the machine's state is an
  explicit stack, so the paused run is kept whole, natives suspended inside it included: `map`, `sort_by`, `reduce`
  and the other library loops yield to the machine at least every 256 rows, dictionaries.md §5);
* every 1024 plan steps;
* after each invocation, if the slice is spent: a long run of invocations that never make the execution wait (a
  synchronous handler, a standard operation such as a stream's state, a coroutine/promise that settles at once)
  yields too.

Guarantees: other coroutines, tasks, timers and I/O run at least once every `slice` seconds of an execution's work,
give or take one check interval (1024 steps) or one native step. Pausing changes no result, fault, effect or effect
order: only when other work runs. A paused execution is also where cancellation takes effect: cancelling the
coroutine (`asyncio.wait_for`, `task.cancel()`) or aborting the JavaScript `signal` now stops a computation stuck in
pure work (before, it could only be stopped by `poll`), and `async.timeout`/`async.race` stop a spawned task that
loops. Not preempted: pure evaluation outside a plan's continuations (`run`, `evaluate`, `call`, `inspect`, a module's
loading, which are synchronous), Lisse code a native runs on the host's behalf (a contract check of an invocation's
input, a policy, `effects` for an approval), the host-boundary copies of arguments and results, and a single native
step (a `sort` without a key function, `bytes.find`, a regular expression): these are bounded by their input or by
the embedder's `poll`. The synchronous `execute` never pauses, whatever the slice.

Tuning: smaller slices give other work lower latency at the cost of more event-loop turns (each a few microseconds
in Python, below the noise of a CPU-bound benchmark at the default 10 ms); `slice=0` pauses at every check point;
`slice=None` (JavaScript `null`) turns pausing off, so an execution runs until it waits, as before. The slice is per
driver, so N busy executions share the loop round-robin, each running at most about one slice at a time. Lisse runs
on one thread: for parallelism, or to bound CPU, run executions in other processes (or workers).
## 6. Threads (Python)

A `Runtime` may be used from several threads at once: `run`, `evaluate`, `call`, `inspect`, `encode`, `decode`,
`execute` (and `execute_async` on several event loops) on one runtime, concurrently, with `register`, `unregister`,
`prefer`, `grant` and `revoke` (spec/extension.md §2.1) on yet another thread. Nothing is serialised but what must
be; the model:

* **Per call**: an evaluation's stack and environment, and an execution's state (its context, budget, tasks, live
  handles, the providers it used) belong to that call. Evaluations and executions on different threads share no
  mutable state but the following.
* **Tables, swapped whole**: what a registration changes (the commands, operations, resource types and their names
  (spec/extension.md §5.1), registry, environment, machine, modules, canonicalization caches, keyed by canonical
  type names) is built aside under the runtime's administrative lock (one change at a time) and published as one
  object. Every evaluation reads the tables once, at its start; every invocation reads them once, when it looks its
  operation up. So a thread sees the runtime before a registration or after it, never half of it. A registration on one thread doesn't wait for executions on others (an
  execution already running finds the new provider's operations from its next invocation, as in one thread).
* **Modules** are loaded under the module table's lock: a module needed by two threads at once is loaded once.
* **The handle table** (spec/composition.md §2) is changed under a lock of its own; exported handle numbers are
  unique.
* **What isn't the runtime's**: `poll` and `audit` are called on the thread that runs the evaluation or makes the
  decision (a per-request deadline is a thread-local or a `contextvars` value the poll reads); host handlers and
  in-process providers are called from any thread that executes, concurrently, and must be thread-safe themselves
  (or lock). A process provider (`lisse.sdk`) that isn't `concurrent` gets one request at a time: a call from a
  second thread waits for the connection (a pure function or canonicalization under `execute_async` is refused
  instead, as for a busy provider). A `Context` may be used by several executions at once; `set_policy` applies
  from each one's next decision. A live handle imported into an execution on another thread is shared as is: two
  threads reading one stream at once is the embedder's race.
* Under CPython's global interpreter lock. A free-threaded build isn't supported yet.

The JavaScript implementation is single-threaded: several `execute` calls interleave only at their awaits, and the
same tables-swap rule (an invocation reads the tables when it looks its operation up) holds there.
