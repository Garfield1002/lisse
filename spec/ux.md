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
  experience. `items` is like an information's value and gives a list; `item: T => Node` gives each item's node
  (default: an information showing the item, titled by its key); `key: T => Str` gives the item's path segment
  (default: `str` of its position, from 0). Keys must be unique in one reading (fault `ux` otherwise). Items whose
  nodes hold an action (directly or in groups) need a `key` (fault `ux` otherwise): a position names another item
  once the list changes, and an action found by its path would act on it.
* **`ux.action({..., effect, inputs?, confirm?})`** (`#ux_action`): something the user can do. `effect` is a
  function whose result is an Extension: an operation (possibly with fields bound by `@`), or a Lisse function.
  `inputs` is a record from parameter names to presentation of that input: `{title?, description?, options?,
  default?}` (`options` is like an information's value and gives the list of acceptable values; `default` is a
  value). `confirm: true` asks frontends to confirm before running even when the policy allows it (a destructive
  action); default `false`.

**Calling an effect.** An operation (a provider's, a standard one, or one with fields bound) is called with one
record of its inputs; a Lisse function is called with its inputs as positional arguments in parameter order,
stopping at the first optional parameter given no value. Its result must be an Extension (fault `ux` otherwise).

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
  nothing known is refused or needs approval. Availability is advice for presentation and for choosing to
  elevate: the actual invocation is decided again when it runs. A target reference the provider refuses reads
  `#denied`, as for `discover`. The audit records these decisions with `hypothetical: true`.
* `ux.items(c)`: an Extension giving the collection's `[{key, value, node}]`.
* `ux.locate(n, path)`: an Extension giving the node at `path` (a list of path segments) under `n`: a group's child
  by id, a collection's item by key (reading the collection). Fault `not_found` if there is none.
* `ux.resolve(n, path)`: an Extension giving `{node, path, rest}`: the deepest node along `path`, stopping at an
  action (`path`: the segments followed; `rest`: those after the action, e.g. a command line's positional inputs).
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
* `ux.perform(a, values)`: the Extension running the action `a` with `values`, a record of its inputs by name
  (defaults filled in from `a.inputs`; values are checked by the effect's own contracts). It is built when
  `perform` is called, so its effects are known before it runs: a required input missing, an unknown name, or an
  effect that doesn't give an Extension is the fault `ux`, raised then.

  **Running an action.** A frontend finds the action node once (`resolve` or `locate`) and runs *that node*: it
  never finds it again by its path between showing, confirming and running. When `a.confirm`, it asks the user
  itself, naming the action and where it is (the item's title). When `ux.availability(a)` is `#ask`, or it was
  `#unknown` and `ux.availability(a, values)` is `#ask`, it runs `extension.sudo(ux.perform(a, values))`, the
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

## 7. Not yet

Live watches in the reference frontends; a web frontend (JavaScript); experiences registered by providers or for
interfaces (`ux.for(Readable)`: one experience for every resource implementing an interface); results of actions
shown as nodes; pagination of collections.
