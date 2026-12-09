# Lisse runtime value format

Status: stage 5 (2026-12-09). Implemented by `lisse/encoding.py`; the library function `encode(v)` and the embedding
API's `Runtime.encode` / `Runtime.decode` use it.

Three JSON formats are distinct (spec §41): the canonical **program** AST (`{"lisse": 1, "expr": E}`, spec/core.md),
the **value** format described here (`{"lisse": 1, "value": V}`), and host JSON at the command boundary (read by
declared types, spec/embedding.md). A value encoding may contain canonical ASTs (a function's body), and those are
ASTs, not values: a string in a body is an identifier unless quoted; a string among a function's captures is a
string.

## 1. The envelope

```json
{"lisse": 1, "value": V}
{"lisse": 1, "value": V, "shared": [V0, V1, ...]}
```

`lisse` is the format version (an integer; this document is version 1, the same number as the canonical AST's).
`shared` holds the values that are referred to by `{"$shared": i}`. No other keys.

## 2. Values

| value | encoding |
|---|---|
| `null`, `true`, `false`, a string | itself |
| a number | a JSON number (one representation per number: integral and safe is an integer) |
| a list | a JSON array of encodings |
| a record | a JSON object of encodings, keys in code-point order; **escaped** as `{"$record": {...}}` when a key starts with `$` |
| a tagged value | `{"$tag": name}` or `{"$tag": name, "value": V}` |
| a closure | `{"$fn": {"params": P, "body": B, "returns"?: R, "captures": {name: V}}}` |
| a standard function or type constructor | `{"$lib": "map"}`, `{"$lib": "Option.flat_map"}` (a dictionary's operation), `{"$lib": "List"}` |
| a host command | `{"$command": "content.get"}` |
| `ref`, `Ref` (host-provided) | `{"$host": "ref"}`, `{"$host": "Ref"}` |
| a reference | `{"$ref": {"ref": id, "type": resource_type}}` |
| `f @ {...}` | `{"$partial": {"bound": {name: V}, "fn": V}}` (never nested) |
| a function wrapped by an `Fn` contract | `{"$contract": {"fn": V, "label": s, "type": D}}` |
| a type | `{"$type": D}` (§3) |
| a value of a nominal type | `{"$brand": {"type": D, "value": V}}` |
| a plan | `{"$plan": N}` (§4) |
| a shared value | `{"$shared": i}` |

**Reserved keys.** A JSON object with a key starting with `$` is an encoded special value: it must be exactly one of
the markers above, with exactly the keys shown. An ordinary record with such a key is escaped with `$record` (whose
content is an ordinary record again, so `{"$record": {"$record": 1}}` is the record with the one key `$record`).

**Closures.** `params`, `body` and `returns` are the function's canonical AST (spec/core.md §5) as the interpreter
holds it (keys in code-point order, numbers normalised). `captures` holds the values of the free names the function
reads, except standard-library names bound to the library's own value (the decoder has them). A name that is
unbound where the function was made is not captured (calling the function faults `unbound`, before and after
encoding). The decoded function resolves its free names in its captures, then in the decoding runtime's
environment (host values, then the standard library). Encoding a function that captures a name not yet initialized
(inside a `letrec` initializer) faults `uninitialized`.

**Nothing else is encoded.** An interpreter-internal function, an environment, a host object passed in as a value:
the fault `unencodable` (catchable: `attempt(() => encode(v))`).

## 3. Type descriptors

Inside `$type`, a type is written as a descriptor; its type parts are descriptors, its function parts values.

| type | descriptor |
|---|---|
| `Any`, `Null`, `Bool`, `Num`, `Int`, `Str`, `Type` | the name |
| `List(T)`, `Map(T)`, `Option(T)`, `Known(T)`, `Plan(T)` | `["List", D]`, ... |
| `Result(T, E)` | `["Result", D, D]` |
| `Tuple(...)`, `Union(...)` | `["Tuple", D...]`, `["Union", D...]` (a union has at least one) |
| `Record(fields, opts)` | `["Record", {name: D}, {"open": b, "optional": [names, sorted]}]` |
| `Tag(name)`, `Tag(name, T)` | `["Tag", name]`, `["Tag", name, D]` |
| `Fn(params, R)` | `["Fn", [D...], D]` |
| `refine(T, p)` | `["Refine", D, V]` (V: the predicate, a function value) |
| `Lazy(f)` | `["Lazy", V]` (V: the thunk) |
| `nominal(id, T)` | `["Nominal", id, D]` |
| `Ref`, `Ref(I)` | `["Ref"]`, `["Ref", I]` (decoding `Ref(I)` needs a host with a reference domain) |

Type constructors used as values (`List`, `Option`) are `$lib` values; used as types they are already their default
instantiation (`["List", "Any"]`).

## 4. Plans

`N` is a node; sub-plans and functions are values (so a plan or continuation reached twice is shared):

```
["pure", V]   ["invoke", command_name, V_args]   ["map", V_plan, V_fn]   ["bind", V_plan, V_fn]
["all", [V_plan...]]   ["attempt", V_plan]   ["check", D, V_plan, label]
```

A decoded plan is not trusted more than a built one: its invocations' arguments are checked against the commands'
declared input when it runs, and every invocation is authorized by the host (spec/embedding.md).

## 5. Sharing and cycles

Data (everything but functions and plans) is written as a tree, so **equal data encodes equally** whatever sharing
the implementation had (the encoder may share JSON objects in memory: it is linear in the value's size, while the
text may not be). Functions and plans have no equality but have identity: one that is reached more than once is
written once, as an entry of `shared`, and referred to by `{"$shared": i}`. Entries are numbered in the order the
encoder meets them: first while writing `value` depth-first, then while writing each entry in turn (parts in the
order of the tables above; record fields and captures in key order). So the encoding of a value is deterministic,
and the same in every implementation.

A value can be cyclic only through a closure's captures (bindings are immutable; a `letrec` function, or a `Lazy`
thunk, reads its names when called). The encoder walks the value depth-first (parts in the same order) and, on
meeting a value it is still walking, breaks that cycle at the closure on it nearest the point of return (the
last one entered), which is then shared:

```json
{"lisse": 1, "value": {"$shared": 0}, "shared": [
  {"$fn": {"params": ["n"], "body": ["if", ["eq", "n", 0], 1, ["mul", "n", ["fact", ["sub", "n", 1]]]],
           "captures": {"fact": {"$shared": 0}}}}]}
```

A recursive type is the same: `letrec T = Lazy(() => Union(Null, {next: T}))` encodes as
`{"$type": ["Lazy", {"$shared": 0}]}`, the thunk capturing `T`.

The decoder creates each closure before decoding its captures, so cycles through captures close. A cycle that
passes through no closure's captures (a list containing itself) is refused.

## 6. Decoding

Decoding validates everything and is safe on untrusted input: a malformed encoding is the fault `bad_value`, never
another error. Values are rebuilt through the language's own checks:

* a closure's AST is validated as canonical (spec/core.md); its captured names are valid binding names;
* types are rebuilt by their constructors (a malformed descriptor is `bad_value`);
* a partial's names must be parameters of its function; its values are checked when it is called, as for any call;
* **a brand is checked again**: its value against the nominal type's representation (a `contract` fault if it
  doesn't conform; a predicate's own fault propagates), so an encoding can't forge a nominal value;
* `$command` needs the decoding runtime's host to offer that command (its declared types are the host's, now);
  `$host` needs a host with a reference domain;
* references decode freely: a reference is data and grants nothing.

Both directions are iterative (no depth limit) and call the embedder's poll regularly.

## 7. What is not in version 1

* Module identity: a closure that reads a module captures the module's record (all of it). Encoding modules by name
  (and version) is open (docs/OPEN-QUESTIONS.md).
* `decode` is not a library function: decoding resolves host commands, which is the embedder's decision
  (`Runtime.decode`).
* Durable identity of host values beyond their names (handles, credentials): hosts keep those out of values.
