# Stress-testing Lisse with a Dolphin-like file explorer — summary (2026-12-15)

Features added to examples/files (details in the per-feature files here): indexed search (search.md), tags /
ratings / comments (tags.md), organize: trash, copy/move, batch rename, undo (organize.md), views: details, places,
timeline, properties (views.md), git status/history and archives as folders over a generic tree browser
(vcs_archives.md), a generic Dolphin-like web frontend (frontend.md, shots/). 57 tests in examples/files/tests.

## Works well
- **The four primitives held.** Six independently written features plugged into one experience through plain
  functions (features/*.lis hooks), with no change to group/information/collection/action.
- **UX description → UI.** A frontend that knows nothing about files renders a credible Dolphin (shots/frontend-*.png)
  from kinds, titles, icons, availability and ~20 hints.
- **Security by construction.** Reads are read-only; the search index can't leak: results are shown only after the
  caller can stat/read them (a guest saw nothing from a denied folder in 7 queries). Tags: guests read, can't write,
  with no policy change. Batch approvals list every invocation (a 50-file rename = 1 prompt, doubling as a preview).
- **Horizontal composition.** One tree browser over interfaces + cu.lis browses folders, archives (nested at any
  depth) and git commits; tags are Dolphin-compatible xattrs; search runs over Listable/Readable, not the OS.

## Works poorly / API limits (most painful first)
1. **Performance of Lisse-level logic.** Node building ~1 ms/item; search 170–490 ms of which 1 ms is the index;
   tag-by-glob on 2000 files 5.7 s; archive extract O(members × size) (17 s / 200 files). *Fixed partly:* `ux.page`
   (windows + column projection: 2000-file folder 27 s → 0.9 s), lazy `locate` (open one item 2.4 s → 0.17 s),
   linear `unique`. Still open: sorting by a column builds every node (14 s); no caching of pure item nodes.
2. **Availability of composed actions (U7/U8).** Any action written in Lisse is `#unknown`; guests see Edit/Rename
   enabled. Plans whose writes follow a read (`flat_map`) get no approval prompt and are denied even for the owner;
   a write anywhere turns an exact approval into "and what they lead to". Interfaces (`interfaces.resolve`) are
   always unknown, so `cu.rm` / Removable can't be approved.
3. **Missing UX concepts:** multi-selection (globs as workaround), links between nodes (`target` hint), conditional
   nodes (0-or-1 collections, `ux.when` proposed), results of actions as nodes, features adding columns to another
   node's collection, view state (hidden files, sort) — all survive only as hints, some of which leak layout.
4. **Standard library gaps:** no clock/date, regex, Unicode normalization, number parsing, substrings; Bytes have no
   display; `fail` can't re-raise a caught `denied`; `readonly` is all-or-nothing (an index cache's writes).
   *Closed since (2026-12-15, spec/text.md):* regex (namespace `regex`: a linear-time dialect with flags, named groups,
   `\b`; search/find_all/replace/split), number and JSON parsing (`parse_num`, `parse_int`, `parse_json`) and parser
   combinators (`parse`, tried on the search query language `tag:work rating:>=4 "a phrase" -draft`), Unicode
   normalization and accent/case folding (`text.normalize`, `text.fold`), camelCase/snake_case word splitting
   (`text.words`), substrings and code points (`text.slice`, `index_of`, `codes`, ...), and civil dates
   (`time.civil`, `time.format`, `time.parse`): experience.lis's hand-written Hinnant algorithm is now
   `time.format(t, "%Y-%m-%d %H:%M UTC")`, organize.lis's trash dates `time.format`. *Still open:* a clock
   (`time.now` is proposed as a standard operation decided by policy, docs/dev/OPEN-QUESTIONS.md), Bytes display,
   re-raising `denied`, partial `readonly`.
5. **Providers:** cu-fs `info` lacks owner/group; no list-with-stat; no copy; cu-git serves one repo fixed at start
   and its symbolic `HEAD` is cached as pure (stale after a commit); git/archive refs don't fit path-string policies
   (`auth.under` works for archives).

## Fixed during the run
- cu-fs: replacing content dropped xattrs (editing a file untagged it) → user.* xattrs copied on replace.
- cu-git, cu-archive declared nothing `readonly` → declared; server hack removed.
- Lisse core (the five upstream gaps): qualified resource-type names (`git:Session`); thread-safe runtime with
  `unregister`; `traverse([])` without a dictionary (polymorphic `Pure`); `A | B` union types (provider type strings
  too); cooperative scheduling of long pure work in async executions. Python + JS, specs, tests.
- `ux.page`, lazy `locate`, shapes built once per node kind, linear `unique` (Python + JS).

## Reusable for other extensions (music, photos, mail...)
features/tree.lis (browse any Listable/Readable/Stat provider), the tag model + expression parser (tags.lis: any
resource with a Tagged interface), the search pipeline (search.lis: freshness check, visibility by reading, query
language), trash/undo journal patterns (organize.lis), and the generic web frontend + hint vocabulary (index.html,
frontend.md).

## Round 2: interfaces first (2026-12-15)
- **Lisse-implemented interfaces** (core): composites implement interfaces exactly like native ops, process
  providers declare composites and `implements_any(source_iface, iface, ops)` (every type whose domain includes an
  interface), `lisse.LisseProvider(...)` registers a Lisse module as a provider (Python + JS + Rust SDK).
- **Shared services in coreutils/lib:** `tagging` (any resource: `std.meta:Tagged` when its type implements it,
  else the sidecar store examples/shared/providers/metastore.py; `std.meta:TagIndex` for browsing) and `indexing`
  (search over Listable/Stat/Readable only, ids of any shape, tags/rating/comment as fields, published as
  `std.search:Searchable` for every Listable type). The explorer's tags.lis and search.lis are now ~60/~50-line
  experiences over them.
- **Search speed:** typical query 260–490 ms → 30–42 ms end to end (no hits 170 → 11 ms): freshness walk at most
  every 10 s (plus `indexing.touch`/Reindex), visibility checked by batched hypothetical policy decisions with
  snippets from stored text, filters pushed into the store. Trade-off: decisions exact for policies on
  action/resource, not on operation names or arguments.
- **Plug-and-play proof:** examples/chats (a provider knowing nothing of search or tags) is tagged, browsed by tag
  and searched with zero glue; files and chats come back from one query. Glue still needed: `indexing.touch` after
  changes, `tagging.move` on rename (sidecar keyed by reference), orphaned tags on delete — see
  examples/chats/FINDINGS.md. Missing contracts: "under" is locations for tags but Listable for search; the index
  assumes container times move, unique names, kind "file".
- **Tests:** explorer 57 → 253, chats 69, Lisse-implemented interfaces 61 (+34 JS scenarios), text library 194
  conformance cases. 10 real bugs found and fixed by the adversarial tests (organize: batch rename/undo/collision
  bugs, exponential globs a guest could trigger; views: relative paths, trash count; server: nested JSON), plus a
  core one: `ux.perform` dropped inputs given after an omitted optional (now bound by name).
- **Change journal (2026-12-16):** `std.change:Journal`, a pull journal with a cursor (action `change.observe`, not a
  read; readonly), implemented by cu-fs and the notes test provider (`lisse.sdk.ChangeJournal` for Python providers).
  The index follows it on every search (an in-place edit through cu-fs is found by the very next search; renames and
  deletes drop the old entries at once) and the tag store before every use (renames keep store-backed tags, deletes
  forget them), compare-and-set on the cursor so no batch is applied twice; one extra provider call when nothing
  changed. `indexing.touch` / `tagging.move` are now only for providers without a journal. 54 tests
  (tests/test_journal.py). See ROUND2.md "As built: change journal".
- **Availability of composed actions (U7, U8; 2026-12-16):** `ux.action({..., requires})` names the operation(s),
  bound, that decide an action whose effect can't be judged ahead; frontends judge again with the inputs, so a
  refusal the inputs reveal still wins. A policy's failure is now told from its refusal: an explicit deny with
  inputs pending reads `#denied`, only a failure reads `#unknown`. Every composed explorer action (Edit, Rename, New
  file, organize, archives, places) has `requires`: a guest sees them refused before typing anything, the owner sees
  which need approval. Trade-off: an owner's batch rename is asked for approval before its plan is computed, so a
  collision or "nothing matches" shows after the approval (still before anything runs).
- **Per-type nodes (2026-12-16):** a type registers its node by implementing `std.ux:Experience` (usually a
  composite over a module's node function); `ux.for(r, fallback?)` gives it, and a collection's `item` may give an
  Extension giving a node (read read-only). The tag browser's and search results' defaults use it
  (`tagging.typed_node`, `indexing.result_node`, now an Extension), so a tagged or found item opens as its type's
  node anywhere, the generic node as fallback; the explorer sends non-File results there. Not yet: one experience
  for every resource implementing an interface.
- **Clock (2026-12-16):** `time.now()`, a standard operation decided by the policy (action `time.read`, readonly, so
  experiences may show it; deny it for reproducible runs), giving seconds as `Num`; hosts inject a clock
  (`Runtime(clock=...)`, JS `{clock}`). spec/text.md §7.
- **Next:** examples/chats still carries its glue (`indexing.touch`, `tagging.move`) and registers no Experience:
  left as is on purpose; implementing Journal in its provider and an Experience composite would remove both. Other
  standard operations (`std.state`, `stream.*`) still bypass the policy; only `time.now` is decided.
