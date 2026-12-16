# Views and navigation (Dolphin's view modes, sorting, Places, timeline:/): findings

Files: `features/views.lis`, `tests/test_views.py` (7 tests, ~1 s), and in `experience.lis` the `entries` collection
and the `details` nodes (`ext`, `types`, `type_of`, `rwx`, `details`, `details_node`, `folders_first`,
`entries_hints`, `mark_hidden`).

## What was built

* **Details view data.** Every entry (folders too, now) has one `details` information: a record `{name, kind, type,
  folder, size, modified, mtime, permissions, hidden}` from a single `fs.info` (size in bytes, `null` for a folder;
  `modified` a civil date string that sorts as text; `mtime` seconds; `permissions` `rw-r-----` from `mode`; `type` a
  MIME-ish name from the extension). The `entries` collection carries `layout: "table"`, `columns:
  ["details.type", "details.size", "details.modified", "details.permissions"]`, `formats`, `sort`, and items come
  folders first, then by name case-insensitively (`sort_by` in Lisse).
* **Hidden files.** A dotfile's node gets `hints.hidden: true`; the collection says `hidden: "details.hidden"`. The
  frontend hides them until the user toggles (Ctrl+H).
* **Places** (root group, `role: "sidebar"`): the well-known folders that exist (Documents, Downloads, ...), the
  user's own places, Home, Trash (`ROOT/.Trash`, another feature's), Recent. Each place is the folder's own node
  (browsable from the sidebar) plus `hints.target` (its path in the explorer). Folders get **Add to Places**; a user
  place gets **Remove from Places**.
* **Timeline** (sidebar): Modified today / yesterday / this week / this month / earlier, as *one* collection of
  buckets whose items come from one walk; each bucket holds a table of rows.
* **Large files**: the 50 largest files under the root.
* **Information panel** per file (`role: "panel"`, collapsed group): type badge, size/dates/permissions/links/link
  target, location (with `target`), a preview of the first 10 lines for text types, and for images under 64 KiB a
  `data:` URL (base64 written in Lisse).
* **Properties** per folder: direct counts (files/folders/hidden, from `fs.list`) and totals (`fs.du`).
* **Filter** action (Ctrl+I as an experience action), to compare with the frontend-side filter.

## Works well

* Hints were enough to describe a Dolphin Details table without layout: columns as `info.field`, formats, initial
  sort. Putting a whole row in **one** record keeps a table to one provider call per row.
* Std-only, provider-generic code works: the timeline walk is `interfaces.resolve("cu.tree:Listable" /
  "cu.entry:Stat")`, the preview is `cu.content:Openable` + `stream.take` + `stream.collect` + `bytes.text_lossy` (as
  cu.head does), with no provider named. The generic walk costs 1.5 s against 1.0 s for the fs fast path
  (`fs.find` + `fs.info`) on 2000 files, so I kept the generic one.
* Persistence through the user's own files (`ROOT/.lisse-places`) needs nothing new. The policy decides it like any
  write (a guest is refused; tested), and the file shows up as a hidden file.
* "One read, many nodes": a collection whose items come from one Extension, and whose nested collections take
  **plain values** as items, gives every bucket from one walk. Reading the nested nodes costs nothing more.
* A collection of one item is a **lazy node**: the node is built only when the collection is read. Timeline rows
  use it to defer the explorer's full file node (`.../files/<path>/open/<name>`).

## Works poorly

* **Latency of a 2000-entry folder** (`a/big`, depth 2 from the root, cu-fs, Python runtime, warm):

  | view | no features | + views |
  |---|---|---|
  | folder at depth 1 (no items) | 0.02 s | 0.02 s |
  | folder at depth 2 (2000 item nodes built, no I/O) | 4.7 s | 7.1 s |
  | folder at depth 3 (the table: every row read) | 13.5 s | 15.2 s |
  | open one file in that folder (`resolve`) | 4.3 s | 6.4 s |

  Three causes, in order of size:
  1. `ux.items` builds **every** item's node to find or show any of them. `locate` of one file builds 2000 file
     nodes (actions, hooks, contract checks, ~2.3 ms each, more with each feature's hooks). Every request a frontend
     sends resolves its path again (U10), so a click on a file in a big folder costs seconds.
  2. `unique` is quadratic (`lisse/stdlib.py` `b_unique` compares each value with every earlier one), and
     `ux.items` calls it on the keys: 1.4 s for 2000 keys, about 30% of the depth-2 time in the profile.
  3. A table at depth 3 reads every informational child of every row: `details` (1 `fs.info`) **and `content` (1
     `fs.get`, the whole file)**, plus each feature's per-file informations, and an availability check for each of
     the 3 actions per row (6000 policy decisions). I kept `content` where it is (the existing test and the Edit
     prefill use it). The views hooks put everything expensive one group deeper (the Information panel,
     Properties), which is the only cost control a node has.
* **The root view walked the whole tree** while the timeline and Large files were collections directly under the
  root (4.5 s for each view of the root). Wrapping each in a group fixed it, because depth is the only laziness.
  Every feature author has to know this rule; nothing in the API says it.
* **Timeline buckets with 2000 rows**: 5 to 7 s per view (the walk 1.5 s, row building, key checks). Every path step
  through `timeline/dates/today/files/...` walks again, because reads are never shared or cached (§5).
* **The image preview** works but is slow: base64 in Lisse costs ~45 µs per byte, so 2.8 s for 60 KiB. That is why
  it is capped at 64 KiB.

## API limits (concrete)

1. **No clock.** No standard operation and no coreutils provider gives the time. "Modified today" is relative to
   the latest change under the root (`views.lis`: `let latest = reduce(w.files, 0, ...)`) and says so in its
   description. A `time.now` standard operation (readonly) is needed, or a provider. Recent (Dolphin's
   recentlyused:/) is impossible: nothing records file opens, so Recent points at the timeline.
2. **No links between nodes.** A place, a timeline row and an Information panel's Location must *point* at the
   explorer's node for a path. There is no primitive for that, so they say `hints: {target: [...path]}`, computed by
   string surgery (`target = r => concat(map(split(r, "/"), s => ["entries", s]))`). That couples the feature to
   experience.lis's path layout (U11). A place also *embeds* a rebuilt folder node (`experience.folder(abs(root, r),
   title, [], root)`), so it has a second path. Proposal: a `ux.link({title, path})` node, or a standard `target`
   hint.
3. **Hooks don't get the feature list.** A place's folder node is rebuilt with `feats = []`, so it lacks the other
   features' nodes (tags, search here, ...). Either pass `feats` to hooks or (better) item 2.
4. **No view state or parameters on collections.** Hidden files, sorting and filtering can't be asked of the
   experience. The approaches I tried:
   * Hidden files: a sibling collection "All entries incl. hidden" would read the listing twice, give every file two
     paths, and still be no toggle. Marking items (`hints.hidden`) leaves the toggle to the frontend. **Hints are
     right.**
   * Sorting: the experience gives the default order (folders first) cheaply. Sorting by size or date in Lisse
     needs a stat per item inside the items read (as Large files does: 1.6 s for 2000), and one collection per
     order. The frontend already has the column values once it draws the table, so **re-sorting is the frontend's
     job** (`sort` hint). Folders-first must survive a re-sort, so I proposed `sort.first: "details.folder"`.
   * Filter bar: the experience-side **Filter** action works, but its result is a list, not nodes (U12): you can't
     open what it found, and every keystroke is a provider round trip. **Live filtering is the frontend's job**
     (`filter: "title"` hint). The action is kept only as a worked counter-example.
5. **A collection's view doesn't carry its items' values**, only their nodes. A table therefore has to go one level
   deeper (depth 3) and read every row node's informations, including expensive ones like `content`.
   Proposals: (a) a `summary`/`row` field on item views (the item value or a projection, computed with the items,
   no extra read); (b) frontends reading only the informations named in `columns`; (c) `ux.items` computing keys
   first and building only the nodes it returns or locates (fixes `resolve` in big folders); (d) a linear `unique`.
6. **cu-fs.** `stat` (the cu.entry:Stat interface) has no mode; `fs.info` has `mode` but **no owner/group, no
   atime/ctime/btime**, so Dolphin's Owner, Group, Accessed and Created columns can't be shown. There is no "list
   with stat" operation (readdir-plus), so a details table costs 1 + N calls (~0.37 ms each: 0.75 s for 2000).
   Folder sizes need `du` per folder: a column of folder sizes would walk every subfolder.
7. **Bytes can't be shown.** View values are JSON, and `ux.plain` turns Bytes into the string `"<Bytes>"`. There is
   no base64 or hex in the standard library, so `views.lis` encodes base64 itself with `bytes.to_list`. A
   `format: "image"` whose value is a reference, fetched by the frontend through a read endpoint, would be the
   scalable way; the stateless web frontend has no such endpoint.
8. **cu.lis and the interface values can't be loaded** in this runtime (its modules come from examples/files only).
   The few lines of `cu.walk`, `cu.head` and `known_or` are repeated, and interfaces are named by id (no shape check).
   The same issue is in features/tree.lis.
9. **No dates in Lisse** (U11). `stamp` in experience.lis does civil dates by hand, and a timeline bucket is day
   arithmetic on seconds in UTC. There is no local time zone, so "yesterday" is a UTC yesterday.
10. **ids with `/`.** A timeline row's key is a relative path (`Documents/week.md`), so a path segment holds slashes.
    This is legal, but a frontend that joins segments with `/` will split it.

## Proposed hint additions

* collection: `formats: {"<column>": "bytes" | "date" | ...}`, `sort.first: "<column>"` (keep e.g. folders first
  whatever the sort), `hidden: "<column>"`, `filter: "title"` (live filter by title)
* any node: `hidden: true` (hidden until the user shows hidden items), `target: [path]` (where this thing lives in
  the experience: follow it on activation)
* group: `role: "panel"` below the root too (a file's Information panel)

## Reusable pieces

* `type_of` / `ext` / `types` / `rwx` / `stamp` in experience.lis (with the frontend demo's `type_of`, there are now
  two copies). A shared `features/_files_common.lis` (or a std `mime`/`time` module) should hold them.
* `files_under` (a generic, interface-only walk with stats) and the timeline bucketing (`bucket_of`, `day`) apply
  directly to a photo or music library ("added this week").
* `base64` and `first_chunk`/`first_lines` (preview of any Openable).
* Two patterns: rows as precomputed `details` with the real node one level down in a one-item collection (lazy); and
  many buckets from one read through nested collections over plain values.
