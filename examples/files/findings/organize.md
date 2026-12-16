# Organizing files (Dolphin's file operations), in pure Lisse over cu-fs

Files: `features/organize.lis` (about 430 lines of Lisse, no provider), `tests/test_organize.py` (13 tests, about 2.8 s).

## What was built

| Dolphin | here | where (path) |
|---|---|---|
| Move to Trash (Del) | rename into `ROOT/.Trash/files/NAME` + `.Trash/info/NAME.trashinfo` (freedesktop: `Path=` %-escaped, `DeletionDate=`), `NAME (2)` on a clash | `…/<entry>/organize/move-to-trash` |
| Trash view: Restore, Delete permanently, Empty trash | root group `trash`: a collection read from `.Trash/files` + `info`, per item Original location, Deleted, Restore, Restore as…, Delete permanently; Empty trash | `trash/items/<name>/…`, `trash/empty` |
| Move to / Copy to (with a folder picker) | `dest` input whose `options` are every folder under root (`fs.find`) | `…/organize/move-to`, `copy-to` |
| "File already exists" dialog | input `on_conflict`: `ask` (default: stop with fault `exists`), `skip`, `keep both` (`a (2).txt`), `overwrite` (files only) | the same actions |
| Duplicate (Ctrl+D) | `a copy.txt`, `a copy 2.txt`… (folders recursively) | `…/organize/duplicate` |
| Batch rename: `name ###`, find/replace, change extension | in every folder: `batch/all/rename-counter`, `find-replace`, `change-extension`; plus `move-matching`, `copy-matching`, `trash-matching` | `<folder>/batch/all/…` |
| Create New → from ~/Templates | `new-from-template`: options are the entries of `ROOT/Templates` | `<folder>/new-from-template` |
| Undo (Ctrl+Z) | one level: the last rename/move/copy/batch, journal in `.Trash/organize-undo`, root collection `undo` | `undo/last/undo` |
| Compress / Extract | not done: cu-archive is read-only (list/stat/open/get/entries), so Compress can't exist without a new provider op; Extract belongs to features/archives.lis | — |

## Works well

* **One approval per action, whatever its size.** The owner policy makes rename and remove `ask`. A batch rename
  of 50 files is *one* prompt that lists 50 `fs.rename {of, to}` lines (plus one more line, see below). Restore is
  one prompt of exactly two lines (`fs.rename` back, `fs.remove` of the .trashinfo). Undo is one prompt that lists
  every rename back, with nothing else on it. The server's rule ("approve exactly the lines you showed") worked
  unchanged for every action.
* **The approval is the preview.** Lisse UX has no dry run, but the approval prompt is one: it shows every rename
  before anything runs. This needs a policy that asks, and a plan known before it runs.
* **A pre-flight check comes free.** `ux.perform` builds the plan before running it, so `rename_plan` refuses
  clashes when the plan is built. Two new names that are the same, or a name already taken by an entry that isn't
  being renamed, gives the fault `conflict` and nothing runs (`test_batch_collisions_are_refused_before_anything_runs`).
  When a new name is another entry's old name (renaming 1,2 to 2,3), the renames go through temporary names in two
  phases, and all of it is still known before running.
* **`fs.rename` is atomic and never replaces** (`RENAME_NOREPLACE`). That makes "rename first, handle `exists`
  after" safe, and it is the base of every move, trash and conflict path here.
* **Partial failure is data.** Each step is wrapped in `attempt`, and a batch returns a table of
  `{from, to, result}` rows (`hints.result: "table"`). One failing entry doesn't stop the others
  (`test_batch_partial_failure_is_reported_and_the_rest_goes_on`). Single-entry actions turn a failed row back
  into a fault (`or_fault`), so the page shows an error rather than a table.
* **Copy streams natively:** `stream.copy(fs.open, fs.create)` pipes provider to provider. Copy is ported from
  `cu.cp` / `cu.cp_r` and goes through the standard interfaces (Stat, Listable, Creatable, Openable, Writable).
* **It coexists with the other features** (ids under `organize` / `batch` / `trash` / `undo`). Lisse had enough
  for every algorithm here: a glob matcher, %-encoding over `bytes`, civil dates.

## Works poorly / API limits

### 1. Whether an action can be approved depends on how its plan is written (the main finding)

A frontend elevates only when `ux.availability(a, values)` is `#ask`. That needs an invocation that requires
approval among those `effects(plan)` knows *before running*. What `effects` sees:

```
Extension.sequence([fs.mkdir(..), fs.rename(..)])          known: mkdir, rename        dynamic: false
traverse(names, n => fs.rename(..), Extension)             known: every rename         dynamic: false
do Extension { _ <- fs.rename(a); <- fs.rename(b) }        known: rename a             dynamic: true
Extension.flat_map(fs.list(dir), es => …renames…)          known: list                 dynamic: true  -> #unknown
```

The last line is how anyone would write "rename everything in this folder". It is `#unknown`, so the server doesn't
elevate. `fs.rename` then runs outside sudo and fails with "denied … needs approved elevation (sudo)". **The owner
can't run it at all.** Calling `extension.sudo` inside the effect doesn't help either: the approve hook is asked, but
the server only reports approval lines for an elevation it started itself (`server.py` `perform`: `if elevate and
asked`). Workarounds, all in organize.lis:

* **Applicative prefix.** Every invocation that needs approval goes first, in `Extension.sequence`; reads and writes
  that are allowed anyway come after (`trash_one`: rename, *then* write the .trashinfo). This reverses the
  freedesktop spec's order. The spec writes the info file first to reserve the name. Writing first would make the
  rename unknown.
* **Read in a collection.** When an action needs data first (the folder's entries, the trash, the undo journal),
  that data is read by a *collection with one item* holding the action. The action is then built from it:
  `ux.collection({id: "batch", items: Extension.map(fs.list(here), es => [es]), key: _ => "all", item: …})`. It
  works, but it puts a meaningless level in every path (`docs/batch/all/rename-counter`), and the page renders it
  as a list with one item.
* **Rename first.** Empty trash renames `.Trash` to `.Trash-emptying` before deleting anything (a rename that needs
  approval comes first), then removes the tree, which is only known at run time. As a bonus, the trash looks empty
  at once.
* **Optimistic conflicts.** Move tries the rename to the target name first. The `skip`, `keep both` and
  `overwrite` handling only happens after an `exists` fault.

Suggestion: say this in spec/ux.md §3. Better still, let an action declare its approvable footprint (U7's
`requires:`), or let `effects` see through a `flat_map` whose argument is a readonly read. That read could be run
once during `availability`, since reads are side-effect free by §1.

### 2. Any file write turns an exact approval into a blanket one

Writing a file is `fs.create` followed by `w.write`/`w.close`, and those are steps after `fs.create` returns. So
**any plan that writes a file is `dynamic: true`**, and the approval ends with `and what they lead to`. Under that
sudo, the unknown part may do any `ask` operation: a probe showed a second `fs.rename` running unannounced.
Concretely:

* Move to Trash: 5 lines. The 3 `fs.mkdir` for `.Trash/{files,info}` are allowed anyway but still listed, which
  is noise. Then 1 `fs.rename`, then `and what they lead to`, because of the .trashinfo write.
* The batch rename would be an *exact* list of N renames. Adding the **undo journal** appends `and what they lead
  to`. Undo and an exact approval pull against each other.

Suggestions: let `effects` treat the stream operations on a writer from a known `fs.create` as known (or as
harmless); a one-shot write op (`fs.put({of, text})`); or a sudo that covers exactly the known invocations and
refuses any further `ask`.

### 3. The standard interfaces and `cu` can't be used where approval is needed (and `cu` can't be loaded)

* `interfaces.resolve` is a standard operation. A plan whose first invocation is one is `#unknown`
  (`hosting._op_availability`: "a standard or composite operation"). So `cu.rm`, or `Removable.remove`, is never
  approvable. `test_a_plan_through_an_interface_is_never_approvable` shows that `fs.remove` is `#ask` while the
  same remove through `cu.entry:Removable` is `#unknown`. That is why rename and remove call `fs.*` directly, and
  only copy, stat and existence checks go through the interfaces.
* The catalogue has no Renamable or Movable interface, and `cu` has no `mv`. Moving is only possible through the
  provider's own `fs.rename`.
* `server.py` loads modules from `examples/files` only (`DirectoryLoader(HERE)`), so `cu` and `iface` can't be
  imported. `cu.cp` and a trimmed `cu.cp_r` are ported, and interfaces are named by id, as features/tree.lis also
  had to. Suggestion: a composite loader in server.py (HERE, then `cu`/`iface` from coreutils/lib).

### 4. No interaction mid-action: conflicts, previews, selection

* Dolphin asks *during* the operation, per file ("skip / rename / overwrite / apply to all"). A Lisse UX action
  has its inputs up front and can't ask anything later. So the choice is an input with `options`, and the default
  `ask` means "stop with fault `exists`, then run again with another choice". In a batch, the choice applies to
  every file: there is no per-file decision.
* No multi-selection: a batch selects by a glob input (`only: "*.txt"`). Lisse has no glob, so it is a recursive
  character matcher written in Lisse. features/tags.lis's "tag files matching" does the same. Proposal: a
  `selectable: true` hint on collections and an action input `List<key>` filled from the selection. The keys are
  already stable for this.
* There is no preview for policies that don't ask (and there is none for the guest).

### 5. Atomicity, rollback, undo

* Nothing is atomic beyond one rename. A batch that fails half-way leaves what was done, reported row by row.
  Rolling back would mean a `flat_map` on the results, which makes the plan dynamic (finding 1/2). So it isn't done.
* Undo is possible: a journal plus a collection of at most one item, so the inverse plan is known and approved
  exactly. But it has limits:
  * It has only one level.
  * It is stored inside root (`.Trash/organize-undo`), because a pure-Lisse feature has nowhere else to keep state.
  * It is written *after* the operation, so a crash in between leaves nothing to undo.
  * It undoes copies by deleting them, which needs approval as a remove.
  * Undo of Move to Trash is Restore.

### 6. Guests (U7, hit hard)

Every action in this feature is a Lisse function, so a guest sees all of them as `#unknown`. They appear enabled
until submitted. Single actions then fail with a `failed … denied` fault. **Batches "succeed"** with a table of
`error: denied …` rows, because `attempt` turns a policy denial into data. A frontend can't tell "ran, some rows
failed" from "you may not do this". Nothing changes on disk.

### 7. Smaller limits met

* **No clock.** The DeletionDate is the mtime of `.Trash/files` just after the rename (a `fs.stat`), written in
  UTC. The spec wants local time.
* **No string slicing, `index_of`, regex or number parsing**: `split(s, "")` is the workaround everywhere.
* **Reserved words**: `strict` is a keyword (one helper had to be renamed), and `match` is too, so an input can't
  be called `match`: it is `only`.
* **Unhelpful contract message.** A misspelt node field (`shortcut:` on an action) gives `contract: ux.action:
  expected {…}, got Record`, which doesn't name the field.
* **A feature can't hide entries.** `.Trash`, `.Trash-emptying` and the journal appear in the core `entries`
  collection. Features can only add nodes, and `ux.override` refuses paths through collections. The folder hook
  returns `[]` inside `.Trash`, so at least no organize actions appear there.
* **Delete vs Move to Trash.** Delete (`fs.remove @ {of}`) is a bound operation, so the view already shows it as
  `#ask`. It has `confirm: true` and refuses a non-empty folder. Move to Trash is a function: `#unknown` in the
  view, it takes a whole folder, and it can be undone (Restore), so it has no `confirm`. "Delete permanently" in
  the Trash is recursive, removing the content first and the .trashinfo last, so a failure keeps the item listed.

## Numbers

These were measured over 50 files in one folder, under the owner policy:

* Folder view: 100 ms without organize, 207 ms with it. The batch collection lists the folder a second time.
* File view at depth 3: 90 ms without organize, 180 ms with it. The two destination pickers each run `fs.find`
  over the whole tree.
* Batch rename of 50 files: 209 ms to get the approval (51 lines), then 338 ms to run.

## Reusable pieces

These are generic, and a music or photo library would want the same operations:

* `glob`, `pct`/`unpct`, `split_ext`, `numbered`, `copy_name`, `counter_name`.
* `rename_plan`: checks for clashes and does chains in two phases.
* `trash_one` / `trashed`: a freedesktop trash over any Creatable/renamable tree.
* The **collection-of-one** pattern, for actions built from a read.
* The journal and undo.

A shared module (say `examples/files/lib/organize.lis`, or into `coreutils/lib/cu.lis` as `cu.mv`, `cu.trash`)
would let them be imported instead of copied, once the loader serves it (finding 3).
