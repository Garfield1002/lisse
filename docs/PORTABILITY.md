# Portability: where SPEC.md was not enough

Written while implementing the JavaScript evaluator (`js/twig.js`) from `docs/SPEC.md`. It is the input for the next
spec revision. Each entry gives what the spec says (or doesn't), what Python does, what JS does, and the spec text
proposed. Unless an entry says otherwise, **JS does what Python does**: the fixtures and the differential test
(`tests/test_js.py`) require identical results, fault codes and `dumps`.

Result: `node js/check.js` passes all 267 core-bearing fixtures. The seeded differential test (2000 random cores,
fuel 30 to 20,000) has **no disagreements**. Spot checks over other seeds (5 × 4000 cores) found none either, and fault
messages matched too. One Python bug was found (P-pure-null): JS does not copy it, and the test marks that case as an
expected failure.

The four most important gaps:

1. **The built-in library is not specified at all** (P-lib). SPEC names a few built-ins in examples. Their
   parameters, the order in which arguments are checked, edge cases, and what each one charges are only in
   `twig/builtins.py`.
2. **Fault messages are observable** (P-messages). `attempt` turns a fault into the data `#err({code, message})`,
   and a fixture fixes one message. So messages are part of results, which contradicts §15.3 ("messages may
   differ").
3. **Fuel and size are not specified precisely enough to reproduce** (P-fuel, P-size). Fixtures with a small `fuel`
   depend on exactly where fuel is charged, and that includes per-evaluation caches keyed by object identity. The
   full schedule is given below as proposed normative text.
4. **Record key order leaks** (P-order). Python keeps records and record types in insertion order, and `sig`/type
   text print fields in that order. JSON objects (cores, types) can't carry that order portably: JS's `JSON.parse`
   reorders integer-like keys.

---

## P-lib: the built-in library

* **Spec:** §6.1 says built-ins are first-class values and §4.2 lists the function parameters of some. There is no
  list of built-ins, parameter names (which `@` and `sig` expose), types, or semantics.
* **Python:** `twig/builtins.py` `SIGS` + `IMPL`.
* **JS:** a port of both, with the same parameter names and the same order of checks.
* **Proposed:** a new section "Built-in library", one row per built-in: `name(params)`, with optional parameters
  marked; the result; faults in the order they are checked; charges (see P-fuel). The facts that a port needs and that
  are not derivable from the names:
  * Constructors `some ok err known unknown` (param `value`, `error` for err, `reason` for unknown); `ref(type, ref)`
    (type must be Str).
  * `map flat_map traverse` check that `f` is a function **before** checking the context (`[1].map(5)` is `type`,
    `5.map(x => x)` is `context`). `filter reduce sort_by any all count find group_by` do **not** check `f`. A
    non-function is only noticed when it is called (`[].filter(5)` is `[]`, `[1].filter(5)` is `type: can't call
    Int`).
  * Argument checks run in a fixed order that decides the fault: `take(xs, n)` checks `n` first, then `xs`;
    `drop(xs, n)` checks `xs` first; `omit(r, keys)` checks `keys` first; `has(r, key)` checks `key` first;
    `starts_with(s, prefix)` / `ends_with(s, suffix)` check the prefix/suffix first; `join(xs, sep)` checks `xs`,
    then each element, then `sep`; `contains(v, x)` on a string checks `x` after charging; `merge` checks `a`, then
    `b`; `clamp` checks `x, lo, hi` in that order, then `lo > hi` is `arg`; `replace(s, old, new)` with `old == ""`
    is `arg`.
  * `take`/`drop` need a non-negative Int (`type`); `range(a, b?)` needs Ints (`type`); `range(n)` is `0..n-1`, and an
    empty range when `b <= a`.
  * `count(xs, f?)` without `f` is `len(xs)`.
  * `sum` adds left to right from 0 with `+`'s overflow rule.
  * `min`/`max`/`sort`/`sort_by` need keys that are all numbers or all strings (`type`). `min`/`max` return
    `some(first minimal/maximal)` or `none`. `sort`/`sort_by` are stable. Strings compare by code point (§6.3 says
    so only for `<`).
  * `first`/`last`/`find`/`get` return Options. `get(v, key)` is `v[key]` without the fault (`none` when absent or out
    of range, including negative indexes); a wrong key type is still `type`.
  * `keys`/`values`/`entries` are in code-point key order. `merge` is right-biased. `pick(r, keys)` keeps the
    order of `keys` and ignores absent ones; `omit` keeps the order of `r`.
  * `group_by` keys must be strings (`type`).
  * `unique` keeps the first of each `==` class.
  * `split(s, "")` gives the code points; otherwise the parts are non-overlapping, left to right, and `split("", ",")`
    is `[""]`.
  * `trim` strips only space, `\t \n \r \x0b \x0c` (not NBSP or other Unicode spaces).
  * `lower`/`upper` use full Unicode case mapping, unconditional SpecialCasing plus the final-sigma rule (`"ß"` →
    `"SS"`, `"ΑΣ"` → `"ας"`). Python's `str.lower/upper` and JS's `toLowerCase/toUpperCase` agree on every case
    tried. The Unicode version should be pinned or declared implementation-defined.
  * `replace` replaces every non-overlapping occurrence literally. (JS must not use `String.replace` patterns: `$&`
    is literal. JS uses split/join.) It faults with `limit` before building a result over the size limit.
  * `str` takes only null/bool/num/str (`type` otherwise).
  * `round` is half away from zero, computed as `floor(x + 0.5)` / `-floor(-x + 0.5)` in double arithmetic, so
    `round(0.49999999999999994)` is `1`. `floor ceil abs` follow IEEE. `clamp` returns `x`, `lo` or `hi` unchanged.
  * `compose(f, g)` is a closure (see P-closures). `id(x)` is `x`. `sig(f)` is P-sig.
  * `encode(v)` is the encoding as data (P-fuel for its cost). `describe(p)` is the `$plan` part of the encoding.
  * `effects(p)` is `{known: [{cmd, args}], dynamic}`.
  * `context_of(v)` is a context or `null`. `to_result(v, error)` / `to_option(v)` take only the two named contexts
    (`type` otherwise, including a malformed variant).
  * `attempt(action)` takes a Plan (giving an attempt node) or a function.
  * `ctx` arguments: `null` counts as absent (`map(m, f, null)` is `map(m, f)`); any non-context other than `null` is
    `type`.

## P-pure-null: `pure(null, v)` crashes Python (Python bug)

**Fixed** (2026-12-09): Python now gives the same `type` fault, after the same 1 fuel; the test is no longer an
expected failure.

* **Spec:** §8.2 says `pure` always needs a context.
* **Python:** `pure(null, 1)` treats `null` as "no ctx" (P-lib) and then indexes `SUCCESS[None]`. That raises a
  KeyError, which the evaluator turns into a **fatal** `internal` fault. `pure(5, 1)` gives `type`.
* **JS:** `type` ("expected a context (Option, Result, Known, List, Plan), got Null"). `tests/test_js.py` marks
  Python's behaviour as an expected failure (`test_pure_null_is_a_type_fault_in_python_too`), and the differential
  tolerates it (`KNOWN["P-pure-null"]`).
* **Proposed:** "`pure(ctx, v)` with a `ctx` that is not a context, `null` included, is the fault `type`." Fix
  `monads.pure` / `builtins.b_pure`.

## P-messages: fault messages are part of results

* **Spec:** §6.2 says a fault is `{code, message}`, and `attempt` returns `#err({code, message})`. §15.3 says
  "messages may differ in wording only where a fixture says so", and the comparison is on results. But a reified
  message *is* a result: `attempt(() => 1 / 0)` in `eval.json` expects `"division by zero"`, and any program can
  branch on `e.message`.
* **Python:** f-string messages throughout.
* **JS:** Python's messages, ported verbatim. That includes `describe(v)` (`Int`/`Num`/`Str`/`#tag`/`function`...),
  `quote` (truncated at 200 code points + `…`), the "(has a, b)" lists (first 10 keys in code-point order),
  `type_str`, and the "where" labels of contracts (`parameter x`, `let x`, `binding k`, `X input`, `the function's
  result`, `[i]`/`.i`/`.k` suffixes). The differential test found no message difference in 22,000 cores.
* **Proposed:** pick one, either
  1. **(recommended)** make the message catalogue normative for catchable faults, as an appendix keyed by code and
     situation, or
  2. make the message implementation-defined, and have `attempt` give `#err({code, message})` where portable
     programs may read only `code`, and conformance compares `err` payloads by code only.

  Option 1 is what both evaluators do today.

## P-fuel: the fuel schedule (proposed normative text)

§14's one-line description ("1 per node evaluated + 1 per element/field/char-chunk allocated + contract checks +
sorting n·log n") cannot reproduce Python's charges, and fixtures with small `fuel` (`limits.json`, `eval.json`) depend
on them. In all of what follows, ⌊x⌋ is floor, `len` of a string is in **code points**, and "charge n" with n = 0 does
nothing. The budget faults with `fuel` as soon as the remaining fuel goes **below 0**, so a budget of `F` allows
exactly `F` units.

**Evaluation (`ev`)**
* Every core node evaluated: +1. The depth check comes first (P-depth), then this charge, then the node's own rule.
  This includes variables, constants and each sub-expression. Pattern nodes and type nodes are not evaluated, so they
  cost nothing here.
* Variable lookup: + ⌊n / 16⌋, where n is the number of local bindings passed over (the index of the binding in the
  innermost-first environment chain, or its full length when the name falls through to host names and built-ins).
* `["lit", j]`: the literal is decoded once **per evaluation context** (per core node identity) and shared. Each
  evaluation charges ⌊size(v) / 64⌋ (size from P-size).
* `["list", ...]`: + number of elements, after the elements. `["record", ...]`: + number of fields. `["tag", n, e]`:
  nothing beyond its node (it is size-checked).
* `["fn", ...]`: nothing beyond its node, but the closure is size-checked (P-size), and measuring a closure charges.
* `["index", r, k]` on a record: + ⌊len(k) / 64⌋.
* `+` on strings: + ⌊(len a + len b) / 64⌋ + 1. On lists: + len a + len b. Numbers: nothing.
* `< <= > >=` on strings: + ⌊min(len a, len b) / 64⌋.
* `==`/`!=`: the equality charge below.
* `do`: + 1 per statement executed by the statement loop (`let`, `pure`, `bind`, `seq`, `cont`), on top of the
  nodes evaluated.

**Equality** (`==`, `!=`, `contains` and `unique` on lists, literal patterns): +1 per pair of nodes compared, plus
⌊min(len a, len b) / 64⌋ for a pair of strings. It short-circuits (P-equality).

**Calls**
* Every application: +1. A partial application costs +1 for itself and +1 for the inner call. A contracted function
  costs +1, plus +1 for the inner call. A context member (`Option.pure(...)`) is a partial over a built-in, so +2.
* Closure: + ⌊number of parameters / 4⌋, then each default evaluated and each contract checked.
* Command: + number of argument fields (after the input contract is checked).
* `@`: +1 per key bound, in code-point order of the keys.

**Contracts**: +1 per type node visited (`conform`), including `Any` reached inside a structured type and each
alternative of a union tried. A failed alternative's charges stay spent. A contract whose type is `Any` (or absent) at
the top level costs nothing.

**Built-ins** (on top of the call's +1 and the functions they call):

| built-in | charge |
|---|---|
| `map` over a list, `traverse` | + len(xs) |
| `filter` | + len(xs) (before calling `f`) |
| `flat_map` over a list | + (len(r) + 1) per result list `r` |
| `product` over lists | + len(a)·len(b) + 1 |
| `sequence` | + len(ms); for lists also + rows·len(m) per step (rows = the cartesian product so far) |
| `pure` | + 1 (also for `do`'s final lift) |
| `sort`, `sort_by`, `min`, `max` | + n + n·max(1, ⌈log₂ n⌉) if n > 1, else + n (`sort_by` after computing the keys) |
| `reverse` | + len |
| `take(xs, n)` | + min(n, len) |
| `drop(xs, n)` | + max(0, len − n) |
| `zip` | + 3·min(len a, len b) |
| `group_by` | + len(xs) (after the calls) |
| `range` | + max(0, hi − lo) (before allocating) |
| `concat` | + total length |
| `keys`, `values` | + number of fields |
| `entries` | + 3 · number of fields |
| `merge` | + size of the result |
| `pick` | + len(keys) (keys given, duplicates included) |
| `omit` | + number of fields of `r` |
| `lower`, `upper`, `trim` | + ⌊len / 64⌋ + 1 |
| `split` | + number of parts + ⌊len(s) / 64⌋ |
| `join` | + len(xs) + ⌊len(result) / 64⌋ |
| `contains` on a string | + ⌊len(s) / 64⌋ + 1 |
| `starts_with`, `ends_with` | + ⌊len(prefix or suffix) / 64⌋ + 1 |
| `replace` | + ⌊len(result) / 64⌋ + 1 |
| `encode`, `describe` | see below |
| `effects` | + 1 per plan node walked |
| everything else (`len`, `str`, `get`, `has`, `first`, `last`, `sum`, `any`, `all`, `count`, `find`, `reduce`, `id`, `sig`, constructors, `attempt`, `to_*`, `context_of`, `round`...) | nothing of their own |

**`encode` / `describe`**: the encoder runs with a node cap of min(1,000,000, remaining fuel). If it hits that cap
(and the cap is below 1,000,000), the fault is `fuel`, not `limit`. Afterwards it charges 2 · (nodes written) +
⌊size(v) / 16⌋. "Nodes written" is 1 per value visited plus the JSON size (P-size) of every core and type it copies
(a closure's `[params, ret, body]`, a contract's type, a `check` node's type).

**Plans**: executing charges +1 per plan node visited (a `bind` continuation's plan is visited in the same loop), plus
everything the continuations and mappers evaluate, on the **same budget**. Contract checks of command inputs and
outputs charge as contracts. `effects()` charges +1 per node.

**Per-evaluation caches, which are part of the schedule.** An *evaluation context* is one `evaluate` or one `execute`
call. `execute` starts a fresh context on the same budget, so its caches start empty. Within a context:
* the JSON size of a core or type node (by node identity) is charged ⌊size / 16⌋ the **first** time it is measured;
* a closure body's free variables (by body identity) are computed once, charging another ⌊jsonsize(body) / 16⌋ the
  first time;
* the size of a value (by object identity) is computed once. Measuring a closure charges, for each free variable,
  ⌊n / 16⌋ for the environment entries passed over to find it. This happens on first measurement only.

Identity matters. `do` builds each continuation with a **fresh** body `["do", ["context", C], S]`, so every bind in a
Plan-context `do` pays for its body again. Other contexts never measure the continuation. Cores read from JSON have
distinct nodes, so an implementation must not intern equal sub-trees.

**Not charged**: validation, decoding of `env`, final encoding by the host (`run`), `from_host`'s union check (it runs
on a separate default budget: P-host-boundary).

**Deadline**: checked when an effect is executed and whenever the fuel charged since the last check reaches 4096 (the
counter resets at each check).

## P-size: value size (proposed normative text)

* **Spec:** §14 gives the rule informally ("nodes + characters, per value built; a closure counts its captured
  values…").
* **Python/JS:** `size(v)`:
  * string: 1 + len (code points). null, bool, number, built-in, command, context, namespace, handle: 1.
  * list: 1 + Σ size(x). record: 1 + Σ (len(k) + size(x)). tagged: 1 + len(tag) + size(payload).
  * closure: 1 + jsonsize(body) + Σ jsonsize(param) + Σ over its captured free variables (len(name) + size(value)).
  * partial: 1 + size(fn) + Σ (len(k) + size(x)). contracted: 1 + jsonsize(type) + size(fn). ref: 1 + len(type) +
    size(ref).
  * plan: 1 + node, where pure is 1 + size(v); invoke is 1 + len(cmd) + size(args); map/bind is 1 + size(p) +
    size(f); all is 1 + Σ size(p); attempt is 1 + size(p); check is 1 + jsonsize(T) + size(p).
  * jsonsize: list 1 + Σ; object 1 + Σ (len(k) + jsonsize(v)); string 1 + len; anything else 1.

  A shared part is measured once (memoised) but **counted** wherever it appears. When a measure exceeds `max_size`
  the fault is `limit`.
* **Where values are size-checked ("built")**: list and record literals; tags with a payload; closures; `+` on
  strings and lists; every `cx.built(...)` in the built-ins (constructors, `ref`, `map`/`flat_map`/`product`/
  `sequence`/`pure` results except `List.pure`, `filter`, `sort`, `sort_by`, `zip`, `group_by`, `unique`, `range`,
  `concat`, `entries`, `merge`, `split`, `join`, `compose`, `encode`, `describe`, `effects`, `attempt` on a plan);
  partials; contracted functions and `check` plans made by contracts; command calls; `?.` results; plan `all`
  results at execution. **Not** checked: `keys`, `values`, `pick`, `omit`, `take`, `drop`, `reverse`, `replace`
  (it has its own check), `List.pure`, `sig`, Option results of `first`/`last`/`find`/`get`, `attempt`'s
  `ok`/`err`, conversions, and `Tagged` values rebuilt by contracts. They are made from parts already checked.
* **Proposed:** the definition above, plus the list of construction points, or the simpler normative rule "every
  value a built-in returns is size-checked", which would change nothing observable except to fault earlier.

## P-order: record key order

* **Spec:** §2 says records are "iterated in code-point key order".
* **Python:** dicts keep **insertion** order. Sorting happens only in `keys/values/entries`, `dumps`, equality,
  `Map` contracts, field contracts, `@` key processing, and messages. Insertion order is observable in:
  1. `sig` of a command: the parameters come in the order of its input record type's fields as written;
  2. type text (`sig`'s `type`/`returns`, contract messages): record type fields in written order;
  3. which of several faults comes first when a size limit and a fuel charge race inside a record (very marginal).
* **JS:** records are `Map`s (insertion order, like Python). But types and cores are JSON, and `JSON.parse` puts
  integer-like keys (`"1"`) first. So a record type `{b: Int, "1": Int}` prints, and lists its `sig` parameters, in
  a different order in JS. No fixture or generated case hits this.
* **Proposed:** "Record types keep their fields in written order, and type text and `sig` list them in that order;
  the core writes a record type's fields as a list `["Record", [[k, T]...], [optional...], open]`, not a JSON
  object." Alternatively, specify code-point order for type text and `sig` too, and make Python sort.

## P-equality: what "anywhere inside" means

* **Spec:** §6.4: "comparing one [a function, plan or namespace], anywhere inside either side, is the fault
  `no_equality`".
* **Python:** comparison is depth-first, left to right, and **short-circuits**. `[1, f] == [2, f]` is `false`,
  `[f] == 1` is `false` (different kinds, not inspected), and `{a: f} == {b: 1}` is `false` (key sets differ). Only
  when a function is *reached* (`f == 1`, `[1] == [f]`) is it a fault. Lists compare lengths first; records compare
  their sorted key lists first, then values in code-point key order; tagged values compare tag and payload presence
  first. Literal patterns compare kinds first and only then use `==`, so `match [x => x] { [1] => 1, _ => 2 }` is `2`
  (the element pattern `1` meets a function: different kinds, no match). But `match [x => x] { ["lit", [1]] … }`,
  a list literal pattern against a list holding a function, reaches the function and faults.
* **JS:** the same.
* **Proposed:** "Equality compares depth-first, left to right, list lengths and record key sets before contents, and
  stops at the first difference. A function, plan or namespace that is *reached* (compared with anything) is the
  fault `no_equality`." Or make Python scan both sides first, if the stronger rule is intended. That would cost a
  full traversal on every comparison.

## P-sig: `sig` output and `default?`

* **Spec:** §7.4: `{params: [{name, type, required, default?}], returns}`.
* **Python:** never emits `default`. `name` is `null` for positional-only (destructuring, `_`) parameters. Built-in
  parameters are typed `Any`, built-ins return `Any`, commands return `Plan<output>`, and a contract's own
  parameter types replace the function's (P-contract-sig). Fixtures (`functions.json`) expect no `default`.
* **JS:** as Python.
* **Proposed:** drop `default?` from §7.4, or specify it, e.g. `default` as the encoded core of the default expression.

## P-typetext: type text

* **Spec:** §3.1 gives the type grammar. §7.4 says types are "printed as text", without the printing rules.
* **Python:** `type_str`: `List<T>` etc. A one-parameter `Fn` returning a `Plan` prints as `Callable<A, B>`, a
  one-parameter `Fn` as `Fn<A, B>`, otherwise `(A, B) -> R`. `Ref<iface>` and `Ref`. Tags print `#t(T)`, unions
  `A | B`, tuples `[A, B]`, records `{a: T, b?: T, ...}`. A record key is quoted when it isn't a Python identifier
  (`str.isidentifier`, i.e. XID_Start/XID_Continue), with **no escaping** inside the quotes.
* **JS:** the same, with `/^[\p{ID_Start}_][\p{ID_Continue}]*$/u` for "identifier". That differs from Python on a few
  characters that NFKC normalisation affects.
* **Proposed:** a printing grammar, with the key rule "quote the key, JSON-escaped, unless it matches `[A-Za-z_][A-Za-z0-9_]*`".

## P-contract-encoding: `$contract` has a `label`

* **Spec:** §15.1: `{"$contract": {"type": T, "fn": F}}`.
* **Python:** writes `{"$contract": {"type": T, "label": where, "fn": F}}`. `where` is the contract's site
  ("parameter g", "let g"), used in messages, so it is visible in `encode`/`dumps` and in messages. `decode` takes an
  optional `label` (default "contract").
* **JS:** as Python.
* **Proposed:** add `"label": Str` to §15.1 and say what it is (the site of the annotation, used in blame messages).

## P-closures: the exact cores of built continuations

* **Spec:** §9.3 says a continuation is "an ordinary closure over the core sub-tree `S`". `apply` and `compose` are
  "derived". The exact closures are not given, yet `encode`, `describe` and `dumps` expose them.
* **Python/JS:**
  * `do` bind `p: T <- m; S` gives a closure with params `[[p, T, null]]`, ret `null`, body `["do", ["context", C], S]`,
    over the block's environment. `e; S` is the same with `p = "_"`, `T = null`.
  * `apply` maps with the closure `params [[["tuple", "f", "x"], null, null]]`, body `["call", "f", "x"]`, env `{}`.
  * `compose(f, g)` is the closure `params [["x", null, null]]`, body `["call", "f", ["call", "g", "x"]]`, with env
    `{f, g}`.
  * Context members `Option.pure` etc. are `$partial`s of the built-in with `bound: {ctx: {"$context": ...}}`.
* **Proposed:** state these four as normative.

## P-underscore: `_` as a parameter

* **Spec:** §4.2 says the placeholder expands to `_ => …`. §5 lists `"_"` as a (wildcard) pattern.
* **Python:** in a **function parameter**, `_` is *bound* as a variable. Everywhere else it is a wildcard. The
  free-variable analysis used for closure encoding treats `_` as never bound by a pattern, so a closure whose body
  reads `_` captures an enclosing `_` if there is one.
* **JS:** as Python.
* **Proposed:** "A parameter whose pattern is `_` binds the name `_`; in every other pattern `_` binds nothing.
  For closure conversion, `_` is free in a body that reads it."

## P-depth: evaluation depth

* **Spec:** §14: evaluation depth 200, "calls included". Plan depth isn't mentioned.
* **Python:** +1 per core node being evaluated (`ev` nesting), whether or not it is a call; 201 nested is `depth`.
  Plan execution and `effects()` have their own limit of 500 nested plan nodes (`depth`). A `bind` continuation runs
  in a loop, not nested. Python's own recursion limit (1000 frames) can turn into `depth` **earlier** for
  constructs that use many interpreter frames per level (contracted functions, built-ins calling closures). That is
  host-dependent; JS's stack is deeper, so in principle JS could run further and fault on `fuel` instead.
* **JS:** the same counters. A JS stack overflow becomes `depth`.
* **Proposed:** "Depth is the nesting of core nodes being evaluated (limit 200) and of plan nodes being executed or
  inspected (limit 500); an implementation whose own stack is exhausted first reports `depth`." The Python evaluator
  should raise its recursion limit (about 2000) so its own stack never binds first.

## P-validate: core validation details

* **Spec:** §5: "shape, arities of fixed forms, depth (≤ 100), size, and duplicate names bound by one pattern".
* **Python:**
  * depth counts **do statements** as nesting levels (each statement is one level deeper), so a `do` block of
    about 100 statements is `bad_core`;
  * names, keys, fields and tags must have no lone surrogate; variables and tag names are non-empty;
  * a field index in `.`/`?.` must be a non-negative JSON **integer**: `1.0` is rejected (Python can tell `1.0`
    from `1` in JSON);
  * `["lit", j]` adds `len(str(j))` to the size, which is the length of **Python's repr** of the JSON;
  * the names bound across one function's parameters must be distinct;
  * types are validated (`valid_type`: depth ≤ 50, known heads, arities, record optional keys must be fields).
* **JS:** the same, except that `1.0` and `1` are the same JSON number in JS (so `[".", e, 1.0]` validates), and a
  literal's size uses its JSON text length.
* **Proposed:** "A field index is a JSON number with an integral value ≥ 0; a `lit` adds the code points of its JSON
  text (canonical `dumps`) to the core size; do statements count one level of depth each."

## P-numbers-core: numbers in cores and JSON

* **Spec:** §6.5: one representation per number.
* **Python:** JSON integers are exact, then normalised (`9007199254740993` becomes the double `9007199254740992`).
  Integers too large for a double (≥ 2¹⁰²⁴ − 2⁹⁷⁰) are an `overflow` fault at evaluation time. JS's `JSON.parse`
  gives `Infinity` for those, which validation rejects (`bad_core`).
* **JS:** numbers are doubles. `-0` is normalised to `0` everywhere (literal, arithmetic, `round`, `neg`).
* **Proposed:** "A core or encoded number is read as the nearest double; one that is not finite is `bad_core` (in a
  core) or `arg` (in an encoding)."

## P-strings: string semantics that the spec implies but doesn't spell out

* Indexing `s[i]` gives the i-th **code point** as a string. A negative or out-of-range index is `index`; a
  non-integer index is `type`. `len` counts code points. Ordering (`<`, `sort`, `min`, `max`, record keys in
  `dumps`) is by code point: in UTF-16 that is not unit order (U+E000…U+FFFF sort before astral characters).
* `dumps` strings: §15.2 only says "numbers as JS writes them". Python uses `json.dumps(s, ensure_ascii=False)`,
  which is byte-identical to JS `JSON.stringify(s)` for well-formed strings: `\" \\ \b \f \n \r \t`, other controls as
  lowercase `\u00xx`, and everything else (DEL, U+2028/2029, non-ASCII) raw.
* **Proposed:** add both to §2/§15.2.

## P-access: field and index access

* **Spec:** §4/§5 list `.f`, `xs[i]`, `?.`. Semantics are given only for `?.`.
* **Python/JS:** `.name` on a record is the field (`no_field`, message listing up to 10 keys). `.n` on a list is the
  element (`index`). `.type`/`.ref` on a ref are its parts. `.name` on a namespace/context is a member. `.f` on a
  tagged value is `type`, with a hint. Anything else is `type`. `r[k]` needs a string key on records (`type`), an
  integer on lists and strings. `?.` on a namespace or context gives `some(member)` or faults `no_field` (it is not
  soft there).
* **Proposed:** a short table of the above.

## P-methods: method calls

* **Spec:** §6.7 says otherwise it is "the built-in `name(recv, args...)`", but not what happens when `name` is not a
  built-in.
* **Python/JS:** the receiver and **all arguments are evaluated first**. Then a namespace or context gives its member
  (`no_field` when there is none). Context members are `pure map flat_map product apply sequence traverse`. Otherwise
  a name that isn't a built-in is `type` ("… has no method …").
* **Proposed:** state the order and the fault.

## P-calls: closures, commands, partials, contracts

Details a port needs that §7 doesn't give:
* Closure call: "too many arguments" is checked first (positional count > parameters − named). Parameters are then
  filled in order: by name if bound with `@`, else the next positional, else the default (evaluated in the closure's
  environment extended with the earlier parameters), else `arity`. The contract is checked before the pattern is
  bound. A destructuring mismatch is `no_match`. The return contract comes last.
* Command call: more than one positional argument is `arity`, a non-record is `type`, a key bound twice is `rebind`.
  Then the input contract applies, and the result is an `invoke` plan holding the (possibly contract-rebuilt) args.
* `@`: the order of checks is "left is a function (`type`), right is a record (`type`), `{}` returns `f` itself".
  Keys are processed in code-point order: `rebind`, then unknown name (`arg`), with one exception: a command whose
  input type is not a closed record (and not further restricted by a contract) accepts any name, **without a
  contract check**. Then the value is checked against the parameter's type.
* Fn contracts: a type whose parameters and result are all `Any` does not wrap. For a contracted non-command
  function, missing arguments, extra positionals or unused named arguments are `contract` (the caller's fault).
  For a command, the one parameter is the merged input record.
* `contract_fits` (§3.2's "must be able to describe the function") is decided by Python's `contract_fits`: for
  commands, one parameter, and when it is a record type its fields must be accepted names; for others,
  `required ≤ len(params of contract) ≤ total`.
* **Proposed:** fold these into §7.1–7.3.

## P-host-boundary: `from_host` and execution

* **Spec:** §12.2 and §11.3.
* **Python/JS:**
  * The input contract is re-checked at execution, but the host receives the args **as built**, not the
    contract's rebuilt copy.
  * The effect budget is decremented **before** authorization, so a denied or unknown command still uses an effect.
  * The host's result is read by `from_host` with the declared output type, then checked against it.
  * A union in `from_host` tries each alternative, checking it with a contract on a **separate default budget** (not
    the evaluation's). Readings that differ (by `dumps(encode(…))`) are ambiguous (`arg`).
  * A host value that already is a Twig value is passed through. `Map`/`Record` keys from the host are not passed
    through `well_formed`.
* **Proposed:** state that the union check is free (charged nowhere), or charge it to the evaluation's budget, which
  is fairer. State the effect-counting rule ("every invoke reached counts, authorized or not").

## P-decode: decoding details

* **Spec:** §15.1 gives the forms. §13 says malformed input is a fault.
* **Python/JS:** the **first** `$`-key in the object's key order decides the form. `$tag` allows a `value` key
  (others: `arg`); every other form must stand alone. A `$fn`'s core is validated (`bad_core`, fatal) and its env is
  bound in code-point name order. A `$partial` over a `$partial` is flattened (overlap: `arg`), and an empty
  `bound` gives the function itself. A `$cmd` takes its signature from the host (default `Any → Any`). `$handle`
  needs `host.handle(kind, id)` (else `denied`). Plan nodes are checked for shape (`arg`) and nesting (64). Depth
  over 64 is `limit`. Anything else malformed is `arg`.
* **Proposed:** add the "first `$` key" rule, which needs ordered JSON objects, or simply "an object with more than
  one `$` key is malformed" (better: order-independent). Also add the codes.

## P-fixture-host: the fixture host

* **Spec:** `plans.json`'s `about` text. Grants are "fnmatch on the name, optional (field=value)".
* **Python:** command `input`/`output` are **type text** (`"{of: Str}"`), parsed with the Twig parser. Grants use
  Python's `fnmatch.fnmatchcase` (`*`, `?`, `[seq]`, `[!seq]`, an unmatched `[` literal, its rules for `-` and empty
  ranges). A condition compares **Python's `str()`** of the argument with the text after `=`: `None`, `True`, and
  Python float repr such as `1e+16`, which is not JS's `String`. Responses are matched by `dumps(encode(args))`
  against `dumps(json)`. `returns: null` counts as present. `constants` are used raw.
* **JS:** a small type-text parser (`twig2.parseType`), only for host tables; fnmatch translated to a RegExp (the
  common cases; Python's odd range-merging corner cases are not reproduced); Python's `str()` emulated for scalars
  (and canonical `dumps` for anything else, which differs from Python's repr); constants decoded with `decode_json`.
* **Proposed:** freeze host command types as type cores in the fixtures (as the expression cores are), define
  grant conditions as "the argument is a string equal to the text" (or compare canonical `dumps`), and define the
  glob dialect (only `*` and `?` would do).

## P-deadline: the deadline clock

* **Spec:** §14 says "checked between plan steps and every 4096 fuel".
* **Python/JS:** a counter of fuel charged is compared with 4096 after each charge, then reset to 0. The deadline is
  also checked at every executed `invoke` (not at every plan step). The clock is the host's monotonic clock in
  seconds.
* **Proposed:** match the text to that, or check at every plan node.

## P-misc: smaller points

* `??` and `?.` treat malformed variants (`#some` without a payload, `#none(1)`) as plain values (§6.6 says so).
  `?.` on such a value faults like `.f` (`type`).
* `attempt(f)` calls `f` with **no** arguments. A function that needs one is `arity`, caught as `#err`.
* `match` with a literal pattern decodes the literal on every attempt (no cache). That is not observable.
* The final `run` encoding has its own 1,000,000-node cap (`limit`), independent of fuel.
* `decide` reads `known(true/false)` one level deep only.
* `is` on a malformed variant compares only the tag (`#some is some` is `true`).

---

## How JS was checked

* `node js/check.js`: every core-bearing fixture (267; the 13 parse-error cases have no core) with env, fuel,
  effects, host, execute, caller and trace, compared by `dumps`, fault code and trace.
* `tests/test_js.py`: runs `check.js`, then the seeded differential test. It generates 2000 cores from a grammar
  over literals (including astral and private-use strings, floats, 2⁵³−1), lists, records (including `$` keys),
  tags, every operator, `let` with patterns and types, closures with typed parameters, defaults and return types,
  calls with wrong arities, `@`, method calls to about 60 built-ins, higher-order built-ins, `attempt`, `??`, `?.`,
  index, `match` with every pattern form, `is`, `do` blocks over Option/Result/Known/List with binds, typed binds,
  lets, sequencing and `<-`, context members, and `encode`. Fuel is drawn from 30 to 20,000, so about 2.5% of cases
  run out of fuel at varied points. It evaluates each core in Python (`twig.run(core, budget=Budget(fuel=…))`) and
  in one node process, and requires the same `dumps` of `ok` or the same fault code. Current result: 2000 cores,
  ~600 ok, ~1400 faults (all codes), 0 disagreements. Over 5 × 4000 extra cores on other seeds, fault messages were
  also identical.
