title: Reference — Lisse
# Reference

<p class="lead">The library, the request a policy sees, decisions, faults and limits, in one place. The
specifications linked below are the precise rules; this page summarizes them.</p>

## The specifications

| document | covers |
|---|---|
| [syntax](../spec/syntax.md) | what you type: tokens, grammar, operators, sugar, the `_` placeholder |
| [core](../spec/core.md) | the canonical JSON form every program becomes, and how it evaluates |
| [types](../spec/types.md) | types as values, contracts, refinements, nominal and recursive types |
| [dictionaries](../spec/dictionaries.md) | `do` blocks and the dictionaries (`pure`, `flat_map`) behind them |
| [effects](../spec/effects.md), [embedding](../spec/embedding.md) | Extensions (plans), execution, the Python host API |
| [extension](../spec/extension.md) | providers, contexts, policies, `restrict` and `sudo`, interfaces, async, watches, streams |
| [composition](../spec/composition.md) | structured and runtime resources, handles, nested calls, authority modes, interface laws, `fail`, intrinsics |
| [values](../spec/values.md) | the JSON encoding of any value, functions included |
| [modules](../spec/modules.md) | modules and loaders |
| [protocol](../docs/PROTOCOL.md) | providers in other processes: JSON lines and byte frames, versions 0 and 1 |
| [portability](../docs/PORTABILITY.md) | where Python and JavaScript differ |

## The standard library

Always available, in any runtime:

| group | names |
|---|---|
| lists | `map` `filter` `reduce` `find` `first` `last` `len` `take` `drop` `reverse` `sort` `sort_by` `group_by` `unique` `zip` `concat` `range` `sum` `min` `max` `count` `any` `all` |
| records | `keys` `values` `entries` `merge` `pick` `omit` `has` `get` |
| strings | `len` `upper` `lower` `trim` `split` `join` `contains` `starts_with` `ends_with` `replace` `str` |
| `text` | `normalize` `fold` `words` `slice` `index_of` `last_index_of` `codes` `from_codes` `pad_start` `pad_end` `repeat` ([spec/text.md](../spec/text.md)) |
| `regex` | `valid` `test` `search` `match` `match_at` `find_all` `replace` `split` `escape`: a linear-time dialect with flags `i` `m` `s`, named groups, `\b` |
| parsing | `parse_num` `parse_int` `parse_json` (`Option`/`Result`, never a fault on bad text); `parse`: parser combinators (`re` `lit` `seq` `alt` `many` `sep_by` `token` `run` ...) |
| `time` | `civil` `from_civil` `format` `parse`: seconds since 1970 to and from civil dates; `now()`: the clock, an Extension giving seconds since 1970, decided by the policy like an operation (action `time.read`, read-only) |
| numbers | `abs` `round` `floor` `ceil` `clamp` (`min` and `max` take a list) |
| tags | `some` `none` `ok` `err` `known` `unknown` `tag` `to_option` `to_result` |
| computations | `pure` `map` `flat_map` `product` `apply` `sequence` `traverse` `attempt` `effects` `context_of` |
| functions | `id` `compose` `bind` (`f @ {a: 1}`) `sig` |
| types | `Any` `Null` `Bool` `Num` `Int` `Str` `List` `Map` `Option` `Result` `Known` `Fn` `Record` `Tuple` `Union` `Tag` `Type` `Lazy` `Extension` `refine` `nominal` `check` `conforms` `type_name` |
| faults | `fail` (raise a fault of your own: `fail({code, message})`) |
| encoding | `encode` |
| `intrinsic` | `names` `get` `require` `signature`: optional fast pure functions (`digest.*`, `regex.*`, `glob.match`, `bytes.split_lines`) |

In an extension environment (a runtime with a host), also:

| module | names |
|---|---|
| `extension` | `pure` `map` `flat_map` `sequence` `seq` `restrict` `sudo` `as_provider` |
| `auth` | `allow` `ask` `deny` `rank` `intersect` `allow_all` `deny_all` `both` `all_of` `when` `rules` `on_resources` `under` `any_under` `beneath` |
| `interfaces` | `interface` `resolve` `discover` `laws` `law_text` `stable` `Readable` `Writable` `Editable` |
| `resource` | `ref` `uri` `info` `parent` `ancestors` `within` `convert` `conversions` |
| `handle` | `promote` `share` `unshare` `transfer` `release` `info` `export` `import` |
| `async` | `spawn` `await` `poll` `cancel` `all` `race` `timeout` `sleep` |
| `watch` | `snapshot` `next` `map` `zip` |
| `stream` | `map` `filter` `take` `concat` `collect` `fold` `copy` `of_list` `reader_of` `writer_of` `Replayable` `Seekable` `Retained` |
| `bytes` | `len` `text` `from_text` `concat` `slice` `find` `to_list` `from_list` `text_lossy` |

There, `ref(type, id)` (that is, `resource.ref`) is also available unqualified. Provider operations appear under each provider's namespace:
`notes.search`.

## The request

What a policy receives, for every operation a program reaches (and for every `ctx.allows` a domain operation
asks):

| field | type | meaning |
|---|---|---|
| `principal` | `Str` | the context's principal (`"provider:<id>"` under provider authority) |
| `operation` | `Str` | the full operation name, `notes.tag` |
| `provider` | `Str` | the id of the provider serving it |
| `action` | `Str` | the action the operation declares (`authorization={"action": ...}`) |
| `args` | record | the actual arguments |
| `resources` | `List<Ref>` | the targets, canonicalized by their types' providers |
| `locations` | `List<List<Ref>>` | for each resource, its chain of ancestors (when its type declares parents) |
| `elevated` | `Bool` | inside an approved `extension.sudo` |
| `authority` | `"context"`, `"delegated"`, `"provider"` | how a nested call is made (`caller`, `restrict`, `provider`) |
| `provenance` | `List<{provider, operation, principal}>` | the invocations that led here, outermost first; `[]` at top level |
| `secondary` | `Bool` | an access an operation makes to a resource besides its targets (`ctx.allows(..., via=...)`) |
| `via` | `List<Ref>` | for a secondary access, the targets it went through |

## Decisions

A policy returns `auth.allow`, `auth.ask` or `auth.deny`. Anything else, or a fault inside the policy, is `deny`.

| decision | outside `sudo` | inside an approved `sudo` |
|---|---|---|
| `allow` | runs | runs |
| `ask` | refused (`denied`) | runs |
| `deny` | refused (`denied`) | refused (`denied`) |

Several policies (the context's, plus each `extension.restrict` around the step) combine by intersection:
`deny` beats `ask`, which beats `allow` (`auth.intersect`). The `approve(request)` hook receives
`{principal, operation, effects: {known, dynamic}}` and is called once per `sudo`.

## Faults

| code | means |
|---|---|
| `contract` | a value didn't fit a type |
| `type`, `arg`, `arity` | a function got the wrong kind or number of values |
| `unbound` | a name isn't defined |
| `no_match`, `no_field`, `index` | no `match` arm fits; a missing field; an index out of range |
| `div_zero`, `overflow` | arithmetic |
| `denied` | a policy refused an operation (or it needed `sudo`); also an invalid or inaccessible reference |
| `no_implementation`, `ambiguous` | no provider implements an interface for a type; several do and none is preferred |
| `unsupported` | waiting (`async`, streams that follow) under `execute`: use `execute_async`; a missing intrinsic |
| `closed`, `timeout`, `task_cancelled` | a stream or watch used after it ended; `async.timeout`; awaiting a cancelled task |
| `unencodable` | `encode` of something with no portable form: a live value (a stream, a task), bytes, a built-in function |
| `module` | a module that can't be loaded or parsed |
| `limit` | a resource hierarchy deeper than 64; host data too deep |
| `context`, `no_equality` | a `do` step that isn't in its block's dictionary; comparing functions |
| `not_found`, `failed`, ... | raised by a provider (`failed`: any exception that isn't a `Fault`) |
| `cancelled` | the host stopped the program (time limit, cancellation): can't be caught |
| `effects` | the program called more operations than `max_effects` allows: can't be caught |

`attempt(m)` turns a fault inside an Extension into `err({code, message})`, except the fatal ones: `cancelled`,
`effects`, and `internal` or `bad_core` (a bug in the host, or a malformed program). A fault raised with `fail` is
marked `origin: "program"`, and `fail` can't raise `denied` or a fatal code, so a program can't make its own
failure look like a host's decision.

## Limits

Source of at most 65536 characters, syntactic nesting of 100, `do` blocks of 250 statements. Integers are exact
below 2^53. There is no step limit: hosts stop programs with `poll` and `max_effects`.

## Host APIs

The full lists of calls: [Python](python.md#reference), [JavaScript](javascript.md#reference),
[Rust providers](rust.md). What is implemented where: [what works today](status.md).
