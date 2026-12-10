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
