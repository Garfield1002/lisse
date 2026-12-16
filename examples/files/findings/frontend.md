# The generic web frontend: can a UX description generate a good-looking UI?

Files: `examples/files/index.html` (the frontend, about 1650 lines, no dependencies), `server.py` (one new endpoint,
`POST /api/page` (ux.page; it was `/api/cells` before ux.page existed: see "Windows" below), plus `img-src data:` in
the CSP), `findings/hints_demo.lis` + `findings/serve_demo.py` (a fixture: the explorer rebuilt with every hint),
`tests/test_frontend.py` (6 tests, passing; the whole suite passes: 57 tests, 1 skipped), screenshots
`findings/shots/frontend-*.png`.

Run it: `python3 examples/files/server.py ROOT --port P` (the real explorer with every feature), or
`python3 examples/files/findings/serve_demo.py ROOT --port P` (the hints fixture).

**Short answer: yes, mostly.** Shots 01–08 and 10–11 look like a file manager (sidebar, breadcrumbs, toolbar, a
sortable details table, an information panel, dialogs, light and dark), and the page has no idea it is showing files.
That needed about 20 hints, though, and six heuristics the experience can't express (listed below). Lists of more than
a few hundred items are too slow, and the cost is in building the nodes, not in the frontend.

## How it works (Lisse APIs first)

Everything is read with `ux.resolve` / `ux.view` and run with `ux.perform` through `lisse/ux.py`'s `Frontend`, as
before: inputs come from `ux.inputs` (signature types become number fields, selects and text areas), availability
from `ux.availability` (disabled when denied, a shield when `#ask`), `confirm` gets a red confirmation, and an
elevation shows server.py's approval lines, then sends them back. Input text is parsed on the server
(`Frontend.parse_input`). The page does only presentation: sorting, filtering, grouping, formatting values, icons,
keyboard handling and selection.

One API extension. A details table needs some children of every item, but `ux.view` has no projection. At depth 2 an
item is `{title, icon}` with `children: none`. At depth 3 every information of every item is read: a file's whole
content, plus tags and ratings. So `POST /api/cells {path, ids}` composes `ux.items` + `ux.body`/`ux.kind` +
`ux.view(child, 0)` (the `CELLS` Lisse source in server.py, 10 lines). It returns, per item, its `outline` (the
children's id, kind, title, icon and hints, with nothing read) and `cells` (the depth-0 views of the children named in
`ids`). The page asked for it right after the view, with the ids its collection's hints name. **Proposal:**
`ux.view(n, depth, {only: [ids]})`, or a `ux.outline(n)`. *Now done by `ux.page` (its `outline` and `cells`), which
also windows the items: /api/cells is gone (see "Windows").*

**Could the browser use js/lisse.bundle.js?** It loads and runs `ux.view` on pure experiences in Node (checked).
But every read here needs the cu-fs/meta/index providers, which are stdio processes on the server, and the
policy/context lives there too. So running the ux module in the page would need a remote-provider transport and
would put the context in the browser. That breaks "the page holds no authority". It could still be used for two
things, and I did neither (528 KB, and the CSP would need `script-src 'self'` plus a route):
1. Decode values in the portable encoding (spec/values.md) instead of `ux.plain`'s ad-hoc `$tag`/`$ref` JSON, and
   show them with `Lisse.show.show`, as the CLI does.
2. Parse and check input text before sending it.

## Hint vocabulary, as implemented

| node | hint | effect in index.html |
|---|---|---|
| group (root) | `role: "sidebar"` | a collapsible sidebar section: collection items and groups as rows (navigate), actions as rows (run), informations as one-line `title value` |
| group (root) | `role: "toolbar"` | its actions/informations at the right of the action bar (e.g. Undo) |
| group (any) | `role: "panel"` | a collapsible block in the information panel (root: always; below: when its parent is shown) |
| group/collection | `collapsed: true` | starts collapsed (sidebar/panel), and is never the node's main collection |
| collection | `layout: "table" \| "grid" \| "list"` | initial view mode. The user can switch (Details/Icons/Compact buttons). Default: table if `columns`, else list |
| collection | `columns: ["id" \| "id.field"]` | table columns: an item's information child, or a field of its record. Read by /api/cells. Header = the information's title, or the field name |
| collection | `formats: {"<column>": format}` | (views.lis) overrides a column's format |
| collection | `sort: {by, descending, first}` | initial sort (`by`: a column, or `"title"`). Headers re-sort. `first: "<column>"` (views.lis): truthy items first whatever the sort. Without it, items with a main collection (folders) come first |
| collection | `group_by: "<column>"` | section headers. Dates bucket as Today / Yesterday / Earlier this week / Last 30 days / month / year, ratings as stars, lists by their first element |
| collection | `hidden: "<column>"` | (views.lis) items whose column is true are hidden. Ctrl+H or the status bar shows them |
| collection | `filter: "title"` | (views.lis) accepted. The filter box (Ctrl+F) is always there and matches titles and column text |
| collection | `conditional: true` | (vcs.lis) a 0/1 collection stands for its item: a card/row going straight to it, nothing when empty |
| collection | `main: true` | (mine) this is the node's main collection (see heuristics) |
| collection | `select: [action ids]` | (proposed by tags/organize, implemented, unused by any feature yet) those actions of the node get input `items` = the selected keys (a Lisse list) |
| any node | `hidden: true` | (views.lis) hidden until Ctrl+H |
| any node | `target: [path]` | (views.lis, tags) activating it navigates to that path (a link: "where this lives in the tree") |
| information | `format: text markdown chips rating bytes date table kv image badge` | as named. `rating` 0–10 → five stars with halves. `date` is seconds → local time, "Today 14:03". `image` is a `data:image/...` URL or SVG markup. `table`: a list of records, or a record whose lists of records become tables. `badge`: a coloured pill, its colour hashed from the text |
| information | `formats: {field: format}` | formats of a `kv` record's fields (and of `id.field` columns) |
| action | `placement: "toolbar" \| "menu" \| "inline"` | the action bar / the "More" menu / an icon button on the item's row (inline: availability unknown until clicked). Unplaced: toolbar, first 7, the rest in More. In an item's context menu, toolbar ones come first |
| action | `primary: true` | the highlighted button in the panel. Double-click/Enter on an item without contents runs it |
| action | `shortcut: "F2" \| "Ctrl+Shift+F" \| "Delete"` | shown as `<kbd>`. Applies to the selected item's actions, else the current node's, else the toolbar groups'. With several selected: the shared action, run on each |
| action | `multiline: [input]`, `prefill: {input: info id}` | a text area (Ctrl+Enter submits) / starts with a sibling information's value |
| action | `options_open: [input] \| true` (tags.md), `suggest: [input]` | options as suggestions (`<datalist>`) instead of a closed `<select>` |
| action | `result: "table" \| "list" \| "text" \| "kv"` | how the result card shows what it returns (default: by its shape). `null` → a toast |

Icons: 60 inline SVG glyphs, plus aliases (`documents`, `download`, `tag`, `git-branch`, `clock`, `drive`...). Item
icons are drawn by family: `folder`/`home`/`documents`... are a filled folder with a glyph, `file-*` and `link` are a
sheet with a coloured type glyph, anything else is a tinted tile.

## What looked good automatically (no hint)

* **Breadcrumbs, back/forward/up, deep links** come from `trail` and paths. Collection segments are skipped.
* **Forms from signatures.** `Int` gives a number field, `options` a select, optional inputs are marked. A default is
  prefilled. Faults in options show inline.
* **Availability and elevation.** The `#ask` shield, disabled `#denied` buttons, and an approval dialog listing exactly
  the invocations (shot 12). The batch path gathers the approvals of N items into one dialog.
* **Faults are local.** An `err(fault)` information shows as a red line where it would be. Examples: a PNG's
  "not UTF-8 text" in the panel (shot 02), a denied read in a sidebar section. The rest renders.
* **Staleness.** After every action the page reads the view, the cells and the role groups again (§5). The sidebar's
  tag counts update after tagging (shot 06 flow) with no special code.
* **Several items selected** (shift/ctrl click, Ctrl+A, shift+arrows). The panel lists the actions every selected item
  has (matched by id in the outlines) and the total of `bytes` columns (shot 06).

## Heuristics the frontend had to invent (the experience can't say them)

1. **Which collection is "the content".** A folder has `entries` plus `batch` (collapsed), `git` (conditional), and
   the explorer's `details` comes before it. A file has a `git` collection. Rule: `hints.main`, else the first
   collection that has no role and isn't conditional or collapsed. A node without one is a "page": its informations
   become cards. Ordering-based rules broke twice (views.lis put `details` first). Proposal: a `main` hint, or a
   collection field.
2. **Folders first** ("has a main collection"), unless `sort.first` names a column.
3. **Action icons** from the title's verb (`New … folder`, `Delete`, `Rename`, `Find`, `Tag`, `Rate`...): actions never
   carry icons. English-only.
4. **Danger** = `confirm` (red). A first attempt that also used the verbs ("Remove tag") was wrong and was removed.
5. **References have no display name.** `Ref<File>` ids are absolute host paths. Tables elide the prefix shared by
   the references they show ("…src/main.py", shot 05). A ref can't be followed: nothing maps a reference to an
   experience path.
6. **What "open" means.** A container navigates. Otherwise the `primary` action runs, else the item's page opens.

## Which hints are layout leaking into the experience (smells)

* `role`, `placement`, `layout`, `collapsed`, `shortcut` are layout or keymap. They are harmless as hints (a CLI
  ignores them), but every feature now picks pixels: `placement: "toolbar"` on "Filter" crowds the bar of every
  folder. A frontend-side customization (`ux.override` for hints keyed by node id, or a per-frontend profile) would
  move them out.
* `columns: ["details.size"]` and `prefill: {text: "content"}` refer to **sibling ids by name**: a rename breaks
  them silently.
* `formats: {size: "bytes", mtime: "date"}` exists because values have no display types (U11): a number of seconds
  isn't a time. The `date` format helped, though. experience.lis computes a UTC civil date in Lisse, which the page
  now shows in local time.
* `target`, `conditional`, `hidden`, `main`, `select` are semantics missing from the four primitives (links,
  optional nodes, view state, selection) spelled as hints. They are the real proposals.
* **Who may set hints:** only the author of a node. A feature can't add a column to `entries` (vcs_archives.md,
  views.md), and `ux.override` can't reach a collection's items. `hints_demo.lis` is a copy of `folder`/`file`, not an
  override, for that reason.

## What is impossible or poor

* **Per-item cost** (measured on the hints demo with the tags feature, owner, warm):

  | folder | `/api/view` depth 2 | `/api/cells` (details, type) | depth 3 instead | payload view / cells |
  |---|---|---|---|---|
  | 8 entries | 0.10 s | 0.11 s | — | — |
  | 200 files | 0.93 s | 1.69 s | 5.9 s | 45 KB / 467 KB |
  | 2 200 entries | 10.0 s | 18.0 s (outline only: 13 s; + tags, rating: 24 s) | 67 s | 489 KB / — |

  `fs.list` of the 2 200 entries takes 0.12 s. `ux.items` alone takes 5.1 s: about 2.3 ms per item just to build
  each item's node (a group with 10–15 children, every `ux.action` checking its signature). The plain experience.lis
  with no feature needs 4.0 s. /api/cells lists and builds everything again, and server.py serializes executions
  (RUN lock), so the sidebar's reads queue behind them. The outline repeats the same 2 KB per item. Needed: lazy item
  nodes (build the node when it is located, not when listed), pagination (spec §7), or a projection that skips
  building.
* **Selection and multi-item actions.** Not in the model. The page runs the same action id on each item: one dialog,
  N performs, approvals merged. That works for Delete or Tag. It is wrong for Rename (every file gets the same name),
  and Edit's prefill can't apply. `select` is the proposed fix.
* **Drag and drop:** impossible generically. "Move A into B" needs an action of B taking A as a reference, and
  inputs travel as text (server.py reads `values` as strings), so a node can't be dropped as an input.
* **Live updates.** Watches aren't followed. The page re-reads after actions and when it becomes visible again.
* **Action results aren't nodes** (U12). Find/Grep/Search results are tables of references that can't be opened,
  renamed or tagged in place.
* **Availability before inputs** (U7/U8): as a guest, Edit, Rename and New folder look enabled (shot 09) and fail
  on submit. Inline actions show no availability: outlines carry none, and reading it would mean an action view per
  item.
* **Binary content:** `fs.get` refuses non-UTF-8, so PNGs have no thumbnail or preview. views.lis builds a data URL
  for small images; the grid uses an `image` column if there is one.
* **Prefill** reads a sibling's value already in the view: from the panel (item view at depth 1) it works, from a
  context menu it costs a read. For several items it is impossible.

## Reusable pieces

* index.html is not file-specific. Any experience with roles and columns renders (shot 10: the real explorer with
  trash, search, tags, places, timeline, large files, git and undo, from other agents, with none of my code knowing
  about them).
* `CELLS` in server.py (a projection over `ux.items`) should become a ux function. *Done: `ux.page`.*
* The value formatter (`show(v, format, hints, compact)`) and the icon set are standalone parts of the page.

## Windows (ux.page)

The page no longer reads a collection whole. A node is viewed at depth 1 (its collections come back with
`items: none`), then each collection the page shows is read through `POST /api/page {path, window}`, a thin wrapper
over `Frontend.page` (server.py checks the window's shape and caps `limit` at 500; ux.page checks it again). The
main area asks for 100 rows with `columns` = the ids its `columns`/`hidden`/`group_by` hints name (`details.size`
→ `details`; the `.field` stays for display), then 100 more on scroll (or "Load 100 more"). The status bar says
"200 of 2002 items". The filter box sends `filter` (250 ms after the last key), a header click sends `sort` (Name:
`{descending}`, by key; any other column: `{by: "details.size"}`, with a spinner in the header, "sorting by size:
reading it for every item…" in the status bar, and a tooltip saying so). Row context menus come from the row's
`outline` at once; their availability, inputs and `confirm` come from a second window filtered by the row's key
whose `columns` are the row's actions (and the informations their `prefill` names): one row's actions, read in
0.2 s, where the old menu read the item's whole view (its content too). Sidebar, panel and page sections read
windows of 100 with a "load more" row. Shots 13 (a 2000-file folder, scrolled to the second window) and 14
(filtered by "f19", sorted by size descending).

**Numbers** (/tmp/big2: 2000 one-byte files plus 2 folders, the real explorer with every feature, owner, warm, curl):

| | before: `/api/view` depth 2 + `/api/cells` (details) | after: `/api/view` depth 1 + `/api/page` (100 rows, details) |
|---|---|---|
| time | 10.7 s + 16.0 s = 26.7 s | 0.03 s + 0.9 s = 0.93 s |
| payload | 368 KB + 4.2 MB | 7 KB + 226 KB |
| next 100 rows (offset 1900) | (all read already) | 0.97 s |
| filter "f19" / sort by name descending | client side, after the 26.7 s | 0.88 s / 0.92 s |
| sort by size (a column) | client side | 14.4 s (every node built, the column read) |
| row's actions for a menu | `/api/view` depth 1 of the item | 0.22 s (a window filtered by its key) |
| the page, first rows visible (playwright) | ~11 s (their columns at ~27 s) | 1.3 s (with columns) |

A window's cost is its rows: ~9 ms per row here, mostly building the node (a group of 10–15 children per file).
Adding all 8 file actions as columns (per-row availability) doubles it (2.3 s, 470 KB), so the main windows don't;
only menus ask for them, one row at a time.

**What ux.page lacked (or made awkward):**

* **No exact key.** A row's actions are read with `filter: key`, which keeps keys *containing* it; the page picks the
  row among up to 500 matches (else falls back to the item's view). A `keys: [k]` (or `key`) window field, or cells
  on `ux.locate`, would say it.
* **No cheap "already sorted".** experience.lis lists folders first, then by name, and says so with
  `sort: {by: "details.name", first: "details.folder"}`. Applying that hint through ux.page costs a column sort of
  the whole folder (14 s), so the page doesn't apply `sort` hints that name a column: it shows the experience's
  order and only sends a sort when a header is clicked (a `by: "title"` hint, the demo's, is applied: by key). A
  collection field saying its own order (`order: "details.name"`), or ux.page skipping a sort equal to it, is needed.
* **No secondary key / `first`.** Sorting by name or size mixes folders among files: "folders first" (`sort.first`,
  heuristic 2) can't be asked for, and the page can't partition a window without breaking the order across windows.
* **Filter is by key, not title or column text.** Keys are names in the explorer, so it works; in collections keyed
  by references (`recent`: absolute paths) the filter matches the path. The old filter also matched column text.
* **Sort by a column blocks the server.** 14 s under server.py's RUN lock: the sidebar and any scroll wait. Nothing
  can cancel it (a newer sort only makes the page ignore the old answer).
* **Totals and hidden items.** `total` counts hidden (dotfile) items; the page hides them per window, so "100 of 2002"
  may show fewer rows. `group_by` groups consecutive rows only (a group spans windows; regrouping needs every item).
  Ctrl+A and shift-ranges select the rows read so far.
* **Sorting by key ≠ by title**: fine here (key = name), wrong for collections whose key isn't the title.
