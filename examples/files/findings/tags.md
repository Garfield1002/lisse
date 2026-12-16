# Findings: tags, ratings, comments (Dolphin's Information panel + tags:/)

Files: `providers/meta.py` (namespace `meta`), `features/tags.lis`, `tests/test_tags.py` (9 tests, ~2.6 s, passing).
No edit to `policies.lis` in the end (see Policies).

## What was built

* **Storage is Dolphin's**: extended attributes `user.xdg.tags` (comma-separated), `user.baloo.rating` (0..10 as text,
  removed at 0), `user.xdg.comment`. Tags written by Dolphin (`"work, red,,work"`) read back as `["work", "red"]`;
  `getfattr -d` shows what we write. Tested on ext4 and /tmp.
* **Provider, minimal** (after the user's "logic in Lisse" instruction; the first version had 13 operations with
  parsing, counting and glob tagging in Python):
  `meta.get {of}` and `meta.scan {under}` (action `meta.read`, `readonly`), and `meta.set_tags`, `meta.rate`,
  `meta.comment` (action `meta.write`). `scan` is a domain operation: it walks the tree with `listxattr` (an untagged
  file costs one system call), keeps entries carrying a tag or a rating, and filters them with **one**
  `ctx.allows_each("meta.read", ...)` exchange. Paths are confined to ROOT after `realpath` (a link inside ROOT to a
  file outside it is refused, `denied`, test). The provider also declares that it implements `files.meta:Tagged` for
  `File`.
* **Everything else is Lisse** (`features/tags.lis`):
  * an interface `Tagged = interfaces.interface("files.meta:Tagged", T => {get, set_tags, rate, comment})`, resolved
    per file with `interfaces.resolve`. Nothing in the per-file part names `meta`: a notes or photo provider that
    implements `files.meta:Tagged` gets the same panel;
  * add/remove a tag = read-modify-write (`get` then `set_tags`);
  * tag counts, "files with tag t", "rated >= n" = `group_by` / `filter` / `sort_by` over `meta.scan`;
  * **tag expressions** (`red AND (work OR "big project") AND NOT draft`, `rating>=8`, `*`): tokenizer and
    recursive-descent parser in Lisse (`letrec disj ... and more_or ... and conj ... and more_and ... and neg`) that
    builds a predicate. About 35 lines.
* **Per file** (feature hook `file`): informations Tags (`format: "chips"`), Rating (`format: "rating"`), Comment;
  actions Add tag (`options`: tags in use), New tag (free text), Remove tag (`options`: this file's tags), Rate
  (`options` 0..10, `prefill` from the Rating information), Set comment (multiline, prefilled).
* **Per folder**: "Tag files matching" and "Untag files matching" (a glob, the folder and below, `confirm: true`).
* **At the root**: a group `Tags` (`role: "sidebar"`) holding:
  * a collection "All tags". Each item is a tag (`red (2)`) whose node holds a collection of its files
    (`layout: "table"`, `columns: ["path", "tags", "rating"]`) and an "Untag all" action;
  * each file there has Tags, Rating and Path, an Untag action, and an `open` group: the explorer's own file (or
    folder) node, so Content, Edit, Rename and Delete work from the tag view;
  * a "Rated 4 stars or more" collection, and a "Find by tags" action (`result: "table"`).

## Works well

* **Interop for free.** xattrs are the right storage. Metadata is per inode: a rename keeps the tags (tested), and
  Dolphin and the explorer see the same data. No index has to be kept consistent.
* **Guest policy with zero policy edits.** The provider's actions follow the catalogue convention (`meta.read`,
  `meta.write`), so the guest's existing rule (`ends_with(r.action, ".read")`) lets a guest see tags and the tag
  browser and refuses every write (tested for every write action, including bulk tagging and Untag). Readonly reads
  plus a domain `scan` filtered by `allows_each` mean a policy that hides a subtree also hides its tags from the
  tag browser.
* **Lisse is enough for the logic.** Counting, filtering, sorting and a real expression parser fit in Lisse.
  Mutually recursive `letrec ... and ...` with records `{p, i}` as parser state reads well.
* **Interfaces are the right extension point.** Defining `Tagged` in a feature module and having a Python provider
  implement it for another provider's type (`File`, owned by cu-fs) just worked. So did taking `Ref<File>` inputs
  and returning `RefValue("File", ...)` from a Python provider.
* **Embedding the explorer's own node** (`experience.file(...)`) in the tag view gives "open" without a new concept.
  Experiences as values compose.

## Works poorly

1. **(Fixed in cu-fs, 2026-12-14: `fs.create` now copies the old file's `user.*` xattrs onto its replacement.)** **Editing a file through the explorer silently dropped its tags.** `fs.create` writes a temporary file and renames
   it over the target (`coreutils/providers/fs/src/main.rs:423`, `fs::rename(tmp, name)`). It keeps the mode but not
   the xattrs. Test `test_rename_keeps_tags_but_edit_drops_them` pins this. Copies lose metadata too: organize.lis's
   copy is built on `fs.create`, and there is no `fs.copy`. That part matches `cp` without `--preserve=xattr`, but
   the edit case is a data-loss bug from the user's point of view. Fix belongs in cu-fs: copy `user.*` xattrs onto
   the temporary file before the rename, as it already does for the mode. Not done (coreutils is off limits).
2. **U7 hits this feature hard, and moving logic into Lisse made it worse.** Every action is now a Lisse function
   (`(tag: Str) => add_tag(e.ref, tag)`), so it reads `#unknown`. Even "Untag" in the tag browser, where every input
   is bound, used to read `#denied` for a guest as `meta.remove_tag @ {of, tag}` and now reads `#unknown` (test
   asserts it). A guest sees every tag action enabled and is refused on submit. This is the core trade-off of the
   user's instruction: **logic in Lisse costs availability**. A `requires: meta.set_tags @ {of: e.ref}` field
   (U7's proposal) would recover it exactly here.
3. **Bulk actions are a loop of single invocations.** "Tag files matching" on 2000 files takes **5.7 s**: three
   invocations per file (resolve, get, set_tags) plus one policy decision each. The earlier Python
   `meta.tag_matching` did one walk and one `allows_each`, about 0.2 s by the scan numbers below. On the plus side,
   each file is decided by the policy on its own, so there is no coarse "write_many" action for a policy to reason
   about. An elevation's approval, however, could only list `fs.find ...` plus "and what they lead to": the user
   approves files they can't see. I used `confirm: true` instead of a policy `ask`.
4. **Options are eager and closed.**
   * **Eager:** `ux.view` reads every action's `options` when the node is shown. A folder view reads `in_use(root)`
     (a full tree scan) twice, once per bulk action, and a file view once more. Nothing is shared between reads in
     one view (spec §5: "every read executes again").
   * **Closed:** the web frontend renders `options` as a `<select>`, so "Add tag" can't take a new tag. That's why
     "New tag" is a second action. Proposal: an input hint `options_open: true` (a combo box, or a datalist on the
     web).
5. **Read-modify-write isn't atomic.** `add_tag` is `get` then `set_tags` in Lisse. Two concurrent writers can lose a
   tag. A primitive `set_tags` with an `expect: List<Str>` (compare-and-set) would fix it while keeping the logic in
   Lisse. In Python it was a lock.
6. **The scan scope is "entries with metadata".** So `NOT *` finds nothing and `NOT red` only sees tagged or rated
   files. Dolphin's semantics are the same (Baloo only queries indexed tags), but it is surprising. Walking every
   file from Lisse is not an option (below).

## API limits (concrete)

* **No selection / multi-target actions.** Lisse UX actions belong to one node.
  * Workaround: a folder action with a glob (`tags.lis` `each_matching`, `fs.find` + `traverse`). It works, but it
    can't express "these 3 files I clicked".
  * Proposal: a collection hint `select: [action ids]`, plus an action whose effect takes `items: List<key>` that the
    frontend fills from the selection. Availability would be judged per item.
* **No "go to" / link node.** A file in the tag view can't point to its place in the tree. It is embedded instead
  (`opened` in tags.lis, re-ided `open` because the embedded node's id is the file's name, which can collide with
  siblings like `tags` or `rating`).
* **Lisse strings.** There is no number parsing (`rating>=8` is matched with `find(range(11), n => "rating>=" +
  str(n) == w)`), no characters or regex (tokens come from `split` after `replace(s, "(", " ( ")`; quoted tags from
  `split(expr, "\"")`, so no escaped quotes), and no slice (`take` is used instead). A small `parse_int` and
  `chars`/`slice` would have made the parser simpler. It was still feasible.
* **`ux.plain` encodes refs as `{"$ref": [...]}`** in action results. Fine, but tests and frontends must know it.
* **Collection keys with `/`** (relative paths as keys) work. Paths are lists, and the web frontend serializes them
  as JSON, but a CLI path syntax would need escaping.

## Numbers (2000 files, 40 folders; warm page cache; this machine)

| what | time |
|---|---|
| Python walk, `listxattr` + `getxattr` on the 400 tagged files | 9 ms |
| same walk, `lstat` only (what a stat-validated cache costs) | 10 ms |
| `meta.scan` end to end (400 tagged + rated, policy-filtered, ~690 entries back) | 127 ms |
| `meta.scan`, all 2000 tagged | 366 ms |
| of which `allows_each` (policy per file, ~0.1 ms each): 400 files / 2000 files | ~45 ms / ~170 ms |
| tag counts in Lisse over scan / a tag expression in Lisse | +5 ms / +10–35 ms over scan |
| Lisse-only walk (`fs.find` + `meta.get` per file) | 1500 ms (12x `scan`) |
| view root / folder / file, explorer without the feature | 124 / 169 / 160 ms |
| same with the feature | 408 / 486 / 370 ms |
| view of tag `red` (275 files, each item embedding the file node) | 1050 ms |
| "Tag files matching *" on 2000 files (Lisse loop) | 5650 ms |

* **Cache decision: none.** An xattr change updates the file's ctime but not its folder's mtime. A correct cache
  therefore still stats every file, which costs what reading the xattrs costs (10 ms vs 9 ms). A cache trusted
  without stat misses Dolphin's changes.
* **The real costs are elsewhere:** per-file policy decisions, shipping records across the provider protocol, and
  UX node building (an ordinary folder of 267 files views in ~700 ms without this feature). A cache in
  `$XDG_CACHE_HOME` would only pay off on a cold disk (not measured) or on trees of 10^5 files. If one is added,
  key it by (path, ctime_ns) and treat it as an accelerator, never as the source of truth.

## Policies

* No rule added. The first version had a `meta.write_many` action (glob tagging) and an owner rule `ask` for it.
  With bulk tagging moved to Lisse, each file is an ordinary `meta.write`, and the existing rules already give the
  right answer: the owner may write, a guest may read (`*.read`).
* Policy action names: `meta.read` (get, scan) and `meta.write` (set_tags, rate, comment).
* A policy wanting "tags are free, content is not" can match on `r.action == "meta.write"`.

## Combining with full-text search (`providers/index.py`, built in parallel)

* Keep them separate and intersect in Lisse. `index` answers words, `meta.scan` answers tags, and a query like
  `report tag:work rating>=8` is
  `filter(index_hits, h => contains(set_of_paths(query(root, "work AND rating>=8")), h.path))`.
  The tag predicate from `tags.parse` can be applied to any record with `tags` and `rating`.
* The cheap path: if the index stores `tags` and `rating` per entry (it already stats entries), `tags.parse(expr)`
  runs directly on its hits with no scan. The index must then refresh an entry when its ctime changes (xattr
  writes change ctime, not mtime). The explorer's own tag writes could also call `index.put`.
* Parse one search string into `{words, tag_expr}` in Lisse: tokens prefixed `tag:` or `rating>=` go to the tag
  parser and the rest go to `index.lookup`.

## Reusable pieces

* The `Tagged` interface plus the per-file nodes (`file` hook) suit any library: music ratings, photo tags.
  `meta.py` is ~200 lines and could implement `Tagged` for any path-addressed type.
* The tag-expression parser (`tokens`, `disj`... `parse`) is generic over records `{tags, rating}`. Worth a shared
  module (e.g. `lib/tagexpr.lis`) together with `counts`.
* The "found entry" pattern (`found` / `opened`: info, more actions, and the explorer's own node embedded as `open`)
  fits every virtual folder: search results, recent files, duplicates.

## Round 2: tagging as a shared, interface-based service

Files: `coreutils/lib/interfaces.lis` (`std.meta:Tagged`, `std.meta:TagIndex`, in `all`), `coreutils/lib/tagging.lis`
(module `tagging`, ~260 lines), `examples/shared/providers/metastore.py` (the generic sidecar store, ~280 lines),
`examples/shared/tagindex.py` (TagIndex as a composite), `providers/meta.py` (now implements the catalogue's Tagged,
with atomic `add_tags`/`remove_tags`, and TagIndex for File via `tagged`), `providers/metastore.py` (the explorer's
launcher for the store), `features/tags.lis` (rewritten: 60 lines, only what is about files). Contract details:
ROUND2.md "Tagging: as built". Tests: `tests/test_tagging_module.py` (33) + `tests/test_tags.py` (13, 4 new), all
passing in ~13 s.

### What changed

* **Any reference can be tagged.** `tagging.info(r)` resolves `std.meta:Tagged` for r's type; if there is none it uses
  the sidecar store, keyed by r's canonical reference. A Note (coreutils/tests/notes_provider.py, which knows nothing
  of tags) is tagged, rated, browsed and searched by tag expression end to end, and shown in `tagging.browser` with a
  generic node built from the interfaces (Stat, Readable, the Tagged panel). Nothing in tagging names a type.
* **Precedence: Tagged always wins.** A store entry written for a File before meta.py was registered is ignored once
  it is (tested), and `tagged(c)` drops store entries whose type has Tagged. Without meta.py the same explorer feature
  keeps working, with File tags in the store (tested).
* **The parser moved to the module and is total**: every text gives a predicate or the fault `arg` with a message
  saying what and where (`unexpected ) (token 2)`, `it ends too early`, `rating>=11: a rating is a whole number
  0..10`, `a quote isn't closed`, `an empty quoted tag`). Added `rating>N <=N <N =N`; keywords in any case; a quoted
  text is always a tag (`"AND"`, `"rating>=3"`).
* **Lost updates fixed, not just documented.** `tagging.add/remove` use the implementation's `add_tags`/`remove_tags`
  when it has them (an optional part of Tagged). The store does them under an flock plus reload plus atomic
  replace; meta.py does them under an flock on the file itself. Tests run two processes × 15 concurrent adds and keep
  all 30 tags. A test still pins the race for a plain get-then-set, which is what an implementation without
  `add_tags` gets.
* **Multi-item operations** are `add_all/remove_all(refs, tag)` and `add_matching/remove_matching(c, expr, tag)`.
  The browser has "Tag matching" (an expression). The first fault stops the rest with its own code (`denied` for a
  guest), and the items before it stay done.

### Works well

* **Interfaces plus a fallback is the right shape.** The `resolve_opt` then sidecar logic is about 10 lines. Every
  feature (panel, browser, expressions) is written once against a dictionary. A resolved sidecar is just a record of
  closures with the same fields as a resolved Tagged.
* **Policies hold with no new mechanism.** `metastore.all` is a domain operation that filters with one
  `allows_each` per type. A policy denying `/secret` hides its tags from `tagged`, `tags_under` (the count says 2,
  not 3), `matching` and the published composite (all tested). A guest reads and every write is `denied`, with the
  store file byte-identical afterwards. A policy refusing `meta.read` gives the fault `denied`, never an empty list.
* **Composites as interface implementations work today, in process.** `p.composites = {tagged: "a =>
  tagging.stored_under(a.of)"}` plus `p.implements("Note", "std.meta:TagIndex", ...)` resolves like any
  implementation. The first try recursed 64 deep (tagging.tagged resolves TagIndex, which is the composite, which
  calls tagging.tagged): a composite over a module that resolves the same interface must call the module's
  lower layer.
* **Numbers** (2000 files, 400 tagged, this machine): `meta.tagged` 35 ms; `tagging.tags_under(root)` 46 ms; a
  tag expression 59 ms; `tagging.add` on the store ~5 ms per call.

### Works poorly / limits (new)

1. **The sidecar keys a name, not an object** (a store keyed by canonical reference can't do better). A rename by
   r's provider leaves the tags under the old reference. Worse, a new resource created later at the old name
   inherits them (tested with notes: copy+remove, then recreate). xattrs follow the inode, so files don't have this
   problem. Mitigations: `tagging.move(a, b)` (atomic `metastore.move` when both are in the store, merging) and
   `metastore.forget`. Nothing calls them automatically, because a provider's rename doesn't tell anyone. Proposal:
   a host-level "resource moved/removed" event (or a `std.entry:Renamed` watch) the store could subscribe to.
   Refs whose type has `identity: "object"` would avoid this, but File and Note are `location`.
2. **Persisted type names.** The store keys the canonical type name the host gives it (`"Note"`), which becomes
   `"notes:Note"` once a second provider declares `Note` (spec/extension.md §5.1). Old entries then no longer match.
   A provider can't ask the host for a type's qualified name (Lisse has `resource.info(T).qualified`, the SDK has
   nothing). Proposal: give providers qualified names for other providers' types (or `ctx.qualified(type)`).
3. **`stored_under` costs one `resource.within` per store entry**, including entries that can't be under the
   container (300 notes in the store take File `tags_under` from 46 to 78 ms). Lisse has no "is type A ever under
   type B" query, and the store can't answer `within` itself because location chains are the host's. A store-side
   `all {under}` would need the host to give providers `within` or ancestors (ctx has neither today).
4. **An interface carries operations only.** To tell tagging "this TagIndex is the store itself" (so the store isn't
   read twice), the composite also maps a dummy `includes_store` operation and tagging tests `has(d,
   "includes_store")`. Interfaces with properties (or a `provider` field on a resolved dictionary) would be cleaner.
5. **The generic node can't show notes' content.** notes_provider's `get`/`stat` don't declare `readonly`, and an
   experience reads only readonly operations, so Details/Content of a Note read `denied` in the browser (test pins it).
   The generic node is only as good as its providers' `readonly` declarations. The catalogue could require reads
   to be readonly.
6. **An optional store is awkward.** A host without the `metastore` provider leaves the name unbound. `tagged`
   catches `unbound` with `attempt(ux.defer(...))`, but a write to a store type is the fault `unbound`, whose message
   ("unbound name metastore") doesn't say "no metadata store is registered". Lisse code can't test whether a
   namespace exists, and can't raise `denied` (reserved), so re-raising a caught fault means running the call again
   (as cu.resolve_opt does).
7. **Unicode isn't normalized.** `café` in NFC and in NFD are two tags (tested), and Lisse has no normalization
   primitive. Dolphin doesn't normalize either. Case counts (`Work` ≠ `work`), as in Baloo. Commas are refused
   everywhere (module, store, meta.py), even though the store could hold them, so tags move between stores
   without loss.
8. **U7 is unchanged**: every tagging action is a Lisse function, so its availability reads `#unknown` and a guest
   sees enabled actions that are refused on submit.
9. **Bulk operations are still one invocation per item** (policy per item, good; slow for thousands, as in round 1).
   `tagging.add_all` stops at the first fault: a store-side `add_tags_each` with a per-item `allows_each` would be
   faster and partial-failure-friendly.

### Reusable

`tagging.panel(r, in_use)` (any item's metadata panel), `tagging.browser(c, {node_for, columns, min_rating})`
(tags:/ for any container), `tagging.parse` (any records with tags and rating: the indexing module already calls
`tagging.info` / `tagging.tagged`). For a new type, three things are needed: nothing (store), `publisher([type])`
(browsing), or implementing Tagged/TagIndex natively (metadata that lives with the resource, as meta.py does).
