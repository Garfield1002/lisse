# Lisse UX

Status: implemented in Python and JavaScript (2026-12-14): the standard module `ux` (`lisse/std/ux.lis`, one
standard operation in `lisse/hosting.py` / `js/lisse/hosting.js`), and two reference frontends in Python
(`lisse/ux.py`: a command line and an interactive line interpreter).

Lisse UX is the layer between an API and a user interface. An **experience** structures the data, actions and state
changes of Lisse extensions into something a user can work with, without prescribing layout or rendering. Frontends
(a command line, an interactive CLI, a TUI, a native or web application) interpret the same experience in their own
way, so different UIs built on one API share one UX.

```lisse
repo => ux.group({
  id: "branches", title: "Branches", icon: "git-branch",
  children: [
    ux.information({title: "Current branch", value: git.current_branch({repo})}),
    ux.collection({title: "Available branches", items: git.branches({repo}), key: b => b.name,
      item: b => ux.group({title: b.name, children: [
        ux.action({title: "Switch to", effect: git.switch @ {repo, branch: b.ref}}),
        ux.action({title: "Delete", effect: git.delete_branch @ {repo, branch: b.ref}, confirm: true})
      ]})}),
    ux.action({title: "Create branch", effect: git.create_branch @ {repo}})
  ]
})
```

## 1. Principles

* **Experiences are values.** Building one performs nothing: `git.current_branch({repo})` is an Extension, a
  description. Experiences are ordinary Lisse records (tagged), so they compose, can be customized with ordinary
  functions, and encode portably (spec/values.md): a server can send one to a client.
* **The frontend executes, in the user's context.** Every read and every action is an Extension the frontend
  executes with the user's execution context: a frontend never has more authority than its user, and every
  invocation is decided by the policy as usual (spec/extension.md §3).
* **Looking changes nothing.** Reads (information values, collection items, input options) run under a
  restriction that allows only operations their providers declare read-only (`readonly`, spec/extension.md §6):
  any other is `denied` inside a read, whatever the policy allows. An experience received from elsewhere can't act
  by being shown; only an action the user runs can.
* **Inputs come from signatures.** An action's inputs are its effect's still-unbound parameters, `sig(effect)`
  (spec/types.md §4), so a provider's declared input types become CLI flags, prompts or form fields without a second
  schema. `git.create_branch @ {repo}` asks for `name: Str` and nothing else.
* **No layout.** Nodes say what is there (a title, an icon name, a description, hints), never where or how it is
  drawn. `hints` is an open record for frontend-specific customization; frontends ignore hints they don't know.

## 2. Nodes

A node is one of four tagged records. Every node has:

| field | type | |
|---|---|---|
| `id` | `Str` | a path segment, unique among its siblings, not empty; default: the title, lower case, spaces as `-` |
| `title` | `Str` | required |
| `description` | `Str` | optional |
| `icon` | `Str` | optional: an icon *name* (a hint; frontends map it or ignore it) |
| `hints` | `Map` | optional, default `{}`: open, frontend-specific |

The constructors check their argument (fault `contract` on a missing or ill-typed field, or an unknown one: a typo
in a field name is an error, not a silent hint; an action's `inputs` naming no input of its effect is too) and fill
in the defaults.

* **`ux.group({..., children: List<Node>})`** (`#ux_group`): a named set of nodes.
* **`ux.information({..., value})`** (`#ux_information`): something to show. `value` is an Extension (read by
  executing it, read-only: §1), a value (shown as is), or an Extension giving a watch (its snapshot is shown; see §5).
* **`ux.collection({..., items, item?, key?})`** (`#ux_collection`): a list of things, each with its own
  experience. `items` is like an information's value and gives a list; `item: T => Node` gives each item's node,
  or an Extension giving it (read like a value, read-only: a node chosen by reading, as `ux.for` gives) (default: an
  information showing the item, titled by its key); `key: T => Str` gives the item's path segment
  (default: `str` of its position, from 0). Keys must be unique in one reading (fault `ux` otherwise). Items whose
  nodes hold an action (directly or in groups) need a `key` (fault `ux` otherwise): a position names another item
  once the list changes, and an action found by its path would act on it.
* **`ux.action({..., effect, inputs?, confirm?, requires?})`** (`#ux_action`): something the user can do. `effect` is a
  function whose result is an Extension: an operation (possibly with fields bound by `@`), or a Lisse function.
  `inputs` is a record from parameter names to presentation of that input: `{title?, description?, options?,
  default?}` (`options` is like an information's value and gives the list of acceptable values; `default` is a
  value). `confirm: true` asks frontends to confirm before running even when the policy allows it (a destructive
  action); default `false`. `requires` is an operation with its arguments bound (`fs.create @ {of: here}`), or a
  list of them (fault `contract` for anything else): what the action needs allowed, judged by `ux.availability` in
  place of an effect that can't be judged ahead (a Lisse function composing operations, an operation whose target
  is an input). It is advice: what runs is decided again when it runs, and a `requires` that says less than the
  effect does only makes the action look more available than it is.

**Calling an effect.** An operation (a provider's, a standard one, or one with fields bound) is called with one
record of its inputs; a Lisse function has its given inputs bound by name (`f @ values`, spec/core.md §6) and is then
called with no arguments, so an optional input left out keeps the function's default and the inputs after it still
arrive. Its result must be an Extension (fault `ux` otherwise).

## 3. Reading an experience

All of these are pure functions or Extensions; frontends use them rather than walking nodes themselves, so every
frontend sees the same structure.

* `ux.body(n)`: the node's record. `ux.Node` is the type of nodes.
* `ux.kind(n)`: `"group"`, `"information"`, `"collection"` or `"action"` (fault `type` if `n` isn't a node).
* `ux.inputs(a)`: `[{name, type, type_name, required, title, description?, options?, default?}]`, the action's
  inputs: `sig(a.effect)`'s parameters, in order, merged with `a.inputs[name]` (`title` defaults to the name). A
  type that depends on a parameter not given yet is `#unresolved` (spec/types.md §4) and its `type_name` is `"Any"`.
* `ux.read(v)`: an Extension giving the current value of an information value, a collection's `items` or an input's
  `options`: an Extension is executed under the read-only restriction (§1), a watch is snapshotted (`.value`),
  anything else is the value itself.
* `ux.availability(a, values?)`: an Extension giving `#allowed`, `#ask`, `#denied` or `#unknown`: what the
  context's policy would decide, now, without running anything (a domain decision, as `interfaces.discover` makes:
  `ask` is reported as `#ask` outside an elevation scope, `#allowed` inside one). Without `values`: for the
  action's operation with its bound arguments; `#unknown` when it can't be judged before the inputs are known (the
  effect is a Lisse function, or an operation whose target, spec/extension.md §6, is one of its inputs). With
  `values` (its inputs, as for `perform`): for every invocation `effects(ux.perform(a, values))` knows of (the
  most restrictive wins: `#denied`, then `#unknown`, then `#ask`); `#unknown` when more may follow at run time and
  nothing known is refused or needs approval. When that is `#unknown` (with or without `values`) and the action has
  `requires`, it is the most restrictive decision on those operations, as bound. A policy that **fails** on what is
  not given yet (it reads an input still unbound) makes that decision `#unknown`; a policy that answers `deny` on
  what is known (the action, the target) makes it `#denied`. Availability is advice for presentation and for choosing to
  elevate: the actual invocation is decided again when it runs. A target reference the provider refuses reads
  `#denied`, as for `discover`. The audit records these decisions with `hypothetical: true`.
* `ux.items(c)`: an Extension giving the collection's `[{key, value, node}]`.
* `ux.locate(n, path)`: an Extension giving the node at `path` (a list of path segments) under `n`: a group's child
  by id, a collection's item by key (reading the collection). Fault `not_found` if there is none.
* `ux.resolve(n, path)`: an Extension giving `{node, path, rest, trail}`: the deepest node along `path`, stopping at
  an action (`path`: the segments followed; `rest`: those after the action, e.g. a command line's positional inputs;
  `trail`: `[{title, kind}]` for every node passed, `n` first, so a frontend can show where it is without reading
  again).
  Each collection on the way is read once.
* `ux.view(n, depth = 2)`: an Extension giving a **view**, the experience as plain data, read now:

  ```
  {kind, id, title, description?, icon?, hints, path,
   group:       children: some([View])                 (depth 0: none)
   information: value: ok(v) | err(fault)
   collection:  items: some(ok([{key, view}]) | err(fault))  (depth 0: none)
   action:      inputs: [{name, type_name, required, title, description?, default?, options?: ok(list) | err(fault)}],
                availability, confirm}
  ```

  A read that fails is that node's `err(fault)`, not the view's failure: one denied information doesn't hide the
  rest. `depth` counts the groups and collections expanded below `n` (`depth` 0: `n` alone). Frontends render
  views and send back paths.
* `ux.page(c, window?, path?)`: an Extension giving one **window** of the collection `c`, for collections too big
  to view whole (a folder of thousands of files):

  ```
  window: {offset?: Int (0), limit?: Int (100), filter?: Str, sort?: {by?: Str, descending?: Bool},
           columns?: List<Str>, depth?: Int (0)}
  gives   {total, offset, items: [{key, view, outline, cells}]}
  ```

  Every item's key is read (and checked, as by `ux.items`), but nodes are built, and read, only for the items in
  the window. `filter` keeps the items whose key contains it, ignoring case (`total` counts them). `view` is the
  item's view at `depth` (`path` + its key); `outline` its children (a group's) as `{id, kind, title, icon?,
  description?, hints}`, nothing read; `cells` the views at depth 0 (read: an information's value, an action's
  availability) of the children whose ids are in `columns`, by id: a **projection**, so a table of files reads
  their sizes and dates, never their contents. Order: the experience's; `sort` without `by` sorts by key (no node
  built); `sort.by` names a column (a child's id, or `id.field` for a field of its record value) and reads that
  column for every item (every node is built: the cost of one column over the whole collection); numbers then
  strings, each in order, then values that are neither, or failed reads (unchanged). Unknown window fields are the
  fault `contract`. On a 2000-file folder of examples/files with all its features, a window of 100 with one column
  takes ~0.9 s where `ux.view` of the whole folder takes ~11 s.
* `ux.perform(a, values)`: the Extension running the action `a` with `values`, a record of its inputs by name
  (defaults filled in from `a.inputs`; values are checked by the effect's own contracts). It is built when
  `perform` is called, so its effects are known before it runs: a required input missing, an unknown name, or an
  effect that doesn't give an Extension is the fault `ux`, raised then.

  **Running an action.** A frontend finds the action node once (`resolve` or `locate`) and runs *that node*: it
  never finds it again by its path between showing, confirming and running. When `a.confirm`, it asks the user
  itself, naming the action and where it is (the item's title). When `ux.availability(a)` is `#ask` or `#unknown`, it
  judges again with the inputs: `ux.availability(a, values)` `#denied` refuses at once (nothing is asked); else, when
  either says `#ask` (the first one possibly from `requires`), it runs `extension.sudo(ux.perform(a, values))`, the
  action's own Extension and nothing else (not the reads that found it): the context's `approve` hook is asked
  once (spec/extension.md §3) with the invocations it covers, so the confirmation is the embedder's, and the
  frontend doesn't ask again.

## 4. Customizing

Experiences are values, so customizing one is building another:

* `ux.override(n, path, patch)`: `n` with the node at `path` replaced by itself merged with `patch` (a record of
  fields; `kind` can't change; `children` replaces). Paths through collections are refused (their items are built
  when read; override the collection's `item` instead). Fault `not_found` if there is no such node.
* `ux.remove(n, path)`: `n` without the node at `path` (not the root).
* `ux.insert(n, path, child, at?)`: `n` with `child` added to the group at `path` (at the end, or at index `at`).

**Experiences per type.** A resource type says what its resources look like by implementing the interface
`ux.Experience` (`std.ux:Experience`: `node() -> Extension<Node>`), usually as a composite operation (spec/extension.md
§10) over a module's node function, registered by its provider, a host or an extension:
`implements("chats:Chat", "std.ux:Experience", {node: "node"})` with the composite `node: a => Extension.pure(
chats_ux.chat(a.of))`. Any experience showing resources it knows nothing about (a search's results, a tag browser's
items) then shows each as its own:

* `ux.for(r, fallback?)`: an Extension giving r's node: its type's Experience's, else `fallback(r)` (a node, or an
  Extension giving one); without a fallback, the fault `no_implementation`. A node() that fails is that fault (not
  the fallback); one that gives something else than a node is a fault `type`. Read like any reading (read-only), so
  an Experience uses read-only operations to build its node; its actions are decided when they run, as any action.
* `ux.later(x)`: `x` as an Extension giving it (`x` itself, read-only, when it is one; else `Extension.pure(x)`): for
  code taking "a node or an Extension giving one", as `item` does.

coreutils/lib/tagging.lis (`typed_node`, the tag browser's default) and indexing.lis (`result_node`'s default) use
it, so a tagged or found item opens as its type's node wherever it is browsed, with the generic node built from the
catalogue's interfaces as the fallback.

## 5. Freshness and watches

An experience doesn't cache: every `read` executes again. After an action runs, a frontend must consider every
value it shows from the same experience stale and read them again (the reference frontends read the view again).
A value that is an Extension giving a watch (a provider's `Cell`, spec/extension.md §7) can be followed live by a
frontend that keeps an asynchronous execution open (`watch.next`); a frontend that doesn't shows its snapshot. The
reference frontends show snapshots.

## 6. Reference frontends (Python, `lisse/ux.py`)

* **`ux.cli(rt, context, experience, argv)`**: a command line. `argv` is a path, then for an action its inputs as
  `--name value` (or positionally, in order). A path to an action runs it and prints its result; any other path
  prints its view (`--depth N`). Values are read by the input's type: `Str` as is, `Int`/`Num`/`Bool` parsed, `Ref<T>`
  as `ref(T, text)`, anything else as a Lisse expression (evaluated, never executed; for an untyped (`Any`) input,
  text that isn't an expression is that text); an option's text picks that option. `--json` prints plain JSON. A
  `confirm` action runs only with `--yes`; an `#ask` one runs inside `extension.sudo`, and the embedder's `approve`
  hook decides (examples/notes/app.py approves when the `--yes` flag is given: `ux.parse_args(argv).yes`, so a
  value spelt `--yes` isn't one).
* **`ux.interactive(rt, context, experience)`**: a line interpreter: shows the current node, numbered; a number
  enters a group or collection item or runs an action (prompting for each input, offering its options by number);
  `..` goes up, `q` quits. The view is read again after every action. Before an action, it is found and read again
  (its inputs, options and availability are current), and that node is what runs.

The example is `examples/notes/experience.lis`, run by `examples/notes/app.py` (`python3 examples/notes/app.py all
pizza`, or no arguments for the interactive frontend).

Both are a few hundred lines over `ux.resolve`, `ux.view`, `ux.availability` and `ux.perform`: other frontends
follow the same pattern.

A web frontend following it is `examples/files` (a file explorer over the coreutils `fs` provider):
`server.py` resolves, views and performs for a page (`index.html`) that renders views and sends back paths; an
`#ask` action's elevation is approved only for exactly the invocations the page showed the user.

## 7. Not yet

Live watches in the reference frontends; a web frontend (JavaScript); experiences for interfaces (one experience for
every resource implementing an interface: today a provider registers one per type, or for every type implementing
an interface with `implements_any`); results of actions
shown as nodes. `ux.page` builds the nodes of a window only, but still reads every key and, to sort by a column,
every node: an experience can't yet say how to sort or count without building items (e.g. by their values).
