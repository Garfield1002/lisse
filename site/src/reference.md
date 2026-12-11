title: Reference — Lisse
# Reference

## The specifications

These are the precise rules; the rest of this site explains them.

| document | covers |
|---|---|
| [syntax](../spec/syntax.md) | what you type: tokens, grammar, operators, sugar, the `_` placeholder |
| [core](../spec/core.md) | the canonical JSON form every program becomes, and how it evaluates |
| [types](../spec/types.md) | types as values, contracts, refinements, nominal and recursive types |
| [dictionaries](../spec/dictionaries.md) | `do` blocks and the dictionaries behind them |
| [effects](../spec/effects.md), [embedding](../spec/embedding.md) | Extensions, execution, the Python host API |
| [extension](../spec/extension.md) | providers, contexts, policies, `restrict` and `sudo`, interfaces, async, watches, streams |
| [values](../spec/values.md) | the JSON encoding of any value, functions included |
| [modules](../spec/modules.md) | modules and loaders |
| [protocol](../docs/PROTOCOL.md) | providers in other processes |
| [portability](../docs/PORTABILITY.md) | where Python and JavaScript differ |

## The standard library

Always available:

| group | names |
|---|---|
| lists | `map` `filter` `reduce` `find` `first` `last` `len` `take` `drop` `reverse` `sort` `sort_by` `group_by` `unique` `zip` `concat` `range` `sum` `min` `max` `count` `any` `all` |
| records | `keys` `values` `entries` `merge` `pick` `omit` `has` `get` |
| strings | `len` `upper` `lower` `trim` `split` `join` `contains` `starts_with` `ends_with` `replace` `str` |
| numbers | `abs` `round` `floor` `ceil` `clamp` (`min` and `max` take a list) |
| tags | `some` `none` `ok` `err` `known` `unknown` `tag` `to_option` `to_result` |
| computations | `pure` `map` `flat_map` `product` `apply` `sequence` `traverse` `attempt` `effects` `context_of` |
| functions | `id` `compose` `bind` (`f @ {a: 1}`) `sig` |
| types | `Any` `Null` `Bool` `Num` `Int` `Str` `List` `Map` `Option` `Result` `Known` `Fn` `Record` `Tuple` `Union` `Tag` `Type` `Lazy` `Extension` `refine` `nominal` `check` `conforms` `type_name` |
| encoding | `encode` |

In an extension environment, also:

| module | names |
|---|---|
| `extension` | `pure` `map` `flat_map` `sequence` `seq` `restrict` `sudo` |
| `auth` | `allow` `ask` `deny` `intersect` `allow_all` `deny_all` `both` `all_of` `when` `rules` `on_resources` |
| `interfaces` | `interface` `resolve` `discover` |
| `resource` | `ref` `uri` |
| `async` | `spawn` `await` `poll` `cancel` `all` `race` `timeout` `sleep` |
| `watch` | `snapshot` `next` `map` `zip` |
| `stream` | `map` `filter` `take` `concat` `collect` `fold` `copy` `of_list` `reader_of` `writer_of` `Replayable` `Seekable` `Retained` |
| `bytes` | `len` `text` `from_text` `concat` `slice` `find` `to_list` `from_list` `text_lossy` |

## Faults

| code | means |
|---|---|
| `contract` | a value didn't fit a type |
| `type`, `arg`, `arity` | a function got the wrong kind or number of values |
| `unbound` | a name isn't defined |
| `no_match`, `no_field`, `index` | no `match` arm fits; a missing field; an index out of range |
| `div_zero`, `overflow` | arithmetic |
| `denied` | a policy refused an operation (or it needed `sudo`) |
| `no_implementation`, `ambiguous` | no provider implements an interface for a type; several do and none is preferred |
| `unsupported` | waiting (`async`, streams that follow) under `execute`: use `execute_async` |
| `closed`, `timeout`, `task_cancelled` | a stream or watch used after it ended; `async.timeout`; awaiting a cancelled task |
| `unencodable` | `encode` of something with no portable form: a live value (a stream, a task), bytes, a built-in function |
| `module` | a module that can't be loaded or parsed |
| `context`, `no_equality`, `limit` | a `do` step that isn't in its block's dictionary; comparing functions; host data too deep |
| `not_found`, `failed`, ... | raised by a provider |
| `cancelled` | the host stopped the program (time limit, cancellation): can't be caught |
| `effects` | the program called more operations than `max_effects` allows: can't be caught |

`attempt(m)` turns a fault inside an Extension into `err({code, message})`, except the fatal ones: `cancelled`,
`effects`, and `internal` or `bad_core` (a bug in the host or a malformed program).

## Limits

Source of at most 65536 characters, syntactic nesting of 100, `do` blocks of 250 statements. Integers are exact
below 2^53. There is no step limit: hosts stop programs with `poll` and `max_effects`.
