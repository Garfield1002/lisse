# Round 2: interfaces first, plug-and-play search and tagging, real test coverage

The user's direction: **proper Lisse is expandable and offers interfaces whenever possible**, and 57 tests is too few.
Read BRIEF.md (rules still apply: Lisse APIs first, findings honest) and REPORT.md (round 1) first.

## Goal
Search and tagging become shared, interface-based services any extension plugs into, proved by a toy **chats**
provider (LLM conversations) that is searched and tagged by the same code as files, with no chat-specific code in
search or tagging. Then every feature gets thorough tests.

## Layout (who owns what)
- Shared library modules live in `coreutils/lib/` (loaded by name: `server.modules` / `lsh.lib_loader`):
  - `coreutils/lib/interfaces.lis` (the catalogue, module `iface`): new interfaces added by the **tagging** agent.
  - `coreutils/lib/tagging.lis` (module `tagging`): tagging agent.
  - `coreutils/lib/indexing.lis` (module `indexing`): indexing agent.
- Providers: `examples/files/providers/` (explorer-specific) or a shared place if generic (say where in findings).
- Feature modules (`examples/files/features/tags.lis`, `search.lis`) become thin experiences over the shared modules.
- The chats example: `examples/chats/` (later agent).

## Contracts (agree on these; change them only by writing the change here)
- `std.meta:Tagged` (catalogue): per resource `{get: Fn([], Extension<{tags: List<Str>, rating: Int, comment: Str}>),
  set_tags: Fn<{tags: List<Str>}, Extension<List<Str>>>, rate: Fn<{rating: Int}, Extension<Int>>,
  comment: Fn<{text: Str}, Extension<Str>>}` (rating 0–10, Dolphin's scale).
- `std.meta:TagIndex` (catalogue): per container `{tagged: Fn<{under?: ...}, Extension<List<{ref, tags, rating}>>>}` —
  the tagging agent finalizes it: "every tagged item under this container", so tag browsing isn't file-only.
- `tagging` module: `tagging.info(r)` → Extension<{tags, rating, comment}> for ANY reference: through `Tagged` when
  r's type implements it, else the generic sidecar store (a provider keyed by canonical reference, storing outside
  any root), so a chat, a git commit or a note can be tagged without its provider's help. Plus `tagging.add/remove/
  set/rate/comment`, `tagging.tags_under(container)`, `tagging.matching(container, expr)` (AND/OR/NOT, rating>=N).
- `indexing` module: `indexing.refresh(container)`, `indexing.search(query, under, limit?)` over Listable/Stat/
  Readable only, with tags/rating/comment indexed as fields through `tagging.info` (query: `tag:work`,
  `rating:>=4`, `comment:word`), results `{ref, name, kind, rank, snippet, line, name_match, content_match, tags}` —
  ids of any shape (not only "/" paths; a display path is computed through Listable names, not string surgery). The
  store separates sources (by container) and is keyed by canonical reference.
- Publishing: `indexing` offers `std.search:Searchable` for container types and `tagging` `std.meta:TagIndex`, as
  Lisse **composite operations** registered by a provider (spec/extension.md §10 composites; the core agent is
  making composites usable as interface implementations and declarable by process providers). An experience node
  per result comes from a function the caller passes (`node_for: Ref => Node`), defaulting to a generic node built
  from the interfaces (Stat + Readable + Tagged actions), so search/tag results are actionable for any type.

### Tagging: as built (tagging agent, changes to the contracts above)
- `std.meta:Tagged`: as above, plus **optional** `add_tags` / `remove_tags` `Fn<{tags: List<Str>}, Extension<List<Str>>>`
  (atomic read-modify-write; `tagging.add/remove` use them when the resolved dictionary has them). Actions:
  `meta.read` (get), `meta.write` (the rest).
- `std.meta:TagIndex` **finalized**: resolved on the container (so no `under` argument: `of` is bound),
  `{tagged: Fn([], Extension<List<{ref: Any, tags: List<Str>, rating: Int, ...}>>)}`: every tagged or rated item
  under it at any depth, the container excluded, extra fields allowed (meta.py adds `name`, `path`, `kind`), a domain
  read filtered by the policy (`meta.read`).
- Sidecar store: **`examples/shared/providers/metastore.py`** (namespace `metastore`, id `org.lisse.metastore`):
  `get/set_tags/add_tags/remove_tags/rate/comment {of: Ref<Any>}`, `move {from, to}`, `forget {of}`, `all {}`
  (domain). State: `$LISSE_METASTORE`, else `$XDG_CACHE_HOME/lisse/meta/store.json` (`--dir DIR` overrides). The
  explorer registers it through `examples/files/providers/metastore.py` (a launcher).
- `tagging` (coreutils/lib/tagging.lis): `info where source add remove set rate comment add_all remove_all move
  tagged stored_under tags_under in_use matching add_matching remove_matching parse counts check panel default_node
  browser`. `tagged(c)` = c's TagIndex (if any) + the store's entries under c (`resource.within`) whose type has
  no Tagged. Errors: the fault `arg` with a message.
- `node_for` receives the **entry** `{ref, tags, rating, ...}` (not just the Ref: the row already has tags/rating and
  a path when the index gives one); `tagging.default_node(entry)` is the generic one.
- TagIndex publication: `examples/shared/tagindex.py` `publisher(types)` gives an in-process `lisse.Provider` whose
  composite `tagged` (`a => tagging.stored_under(a.of)`) implements TagIndex for those types (works today, tested
  with Note). It also maps `includes_store` so `tagging.tagged` doesn't read the store twice. When process providers
  can declare composites, the metastore process can declare it itself.

### Indexing: as built (indexing agent, changes to the contracts above)
- **Store**: `examples/shared/providers/index.py` (namespace `index`, id `org.example.index`), `python3 index.py NAME`,
  state in `$XDG_CACHE_HOME/lisse-index/<sha256(NAME)[:16]>/index.json`. The explorer starts it through
  `examples/files/providers/index.py` (a launcher; NAME = the root). Keyed by canonical reference (type + id in wire
  form: ids of any shape); entries are linked to the containers they were listed in (one entry may be in several),
  sources (containers walked) side by side. A corrupt store is rebuilt (status `recovered`).
- **Publishing**: the store declares the composite `index.search` (`a => indexing.searchable(a)`) and
  `implements_any("cu.tree:Listable", "std.search:Searchable", {search})`: every Listable type is Searchable unless it
  has its own (cu-fs's File keeps `fs.search`). Hosts must load coreutils/lib (`indexing`).
- `indexing` (coreutils/lib/indexing.lis): `search(query, under, opts?)`, `refresh(c, full?, opts?)`, `touch(r)`,
  `status(c)`, `parse(q)`, `syntax`, `matched(r)`, `result_node(r, node_for?)`, `generic_node(r)`, `searchable(a)`.
  opts: `{limit: 50, max_age, base, skip, actions: {see, read, meta}, max_text}`. `base`: the source walked and where
  paths start (the explorer passes its root, so "Search here" paths start at the root).
- Result rows: `{ref, parent, path: List<Str> (names), title (path joined by "/"), name, kind, rank, score, snippet,
  line, name_match, content_match, field_match, tags, rating, comment, size, modified, state}`. `node_for` gets the
  row (an entry: has ref, tags, rating); the default is `tagging.default_node` with `path: title`.
- **From tagging**: `tagging.info(r)` per entry read (comment included), and `tagging.tagged(c)` once per walk to sync
  tag/rating fields (items it doesn't give that the store has tags for are asked with `info`, never cleared blindly).
  A tag change is seen at the next walk (max_age) or at once with `indexing.touch(r)`: **the tags feature should call
  `indexing.touch(r)` after a change** if it wants searches to reflect it immediately.
- **Freshness**: a search walks its source only when the store says it is due (`max_age`, default 10 s,
  `$LISSE_INDEX_MAX_AGE`); it trusts container modified times; unknown times are re-listed every walk.
- **Visibility**: decided in the store with `ctx.allows_each` on the catalogue's actions (`entry.read` to show,
  `content.read` for content matches and snippets, `meta.read` for tag fields); a provider with other actions passes
  `opts.actions`.

### As built: change journal (2026-12-16)
Problem: the index and the sidecar tag store only learned about changes when features called them (`indexing.touch`
after a change, `tagging.move` on rename, nothing on delete; ROUND2's indexing notes, examples/chats/FINDINGS.md "Glue
needed"). Now **providers report what they changed through an interface and both services pick it up themselves**.
- **`std.change:Journal`** (catalogue, `iface.Journal`, in `iface.all`): a pull journal with a cursor, no core change.
  Resolved on any resource of the type; the journal is the provider's whole domain for that type.
  `changes({of, since: Str}) -> {journal: Str, cursor: Str, complete: Bool, events: List<{kind: Str, ref: Any,
  parent?: Any, to?: Any, to_parent?: Any}>}`; kinds `created`, `changed` (content or metadata), `deleted`, `moved`
  (`ref` -> `to`, one event per reference that changes, descendants included when the provider can list them).
  `since: ""` starts following (no events, the current cursor). `complete: false` (and no events): the cursor is too
  old, malformed, ahead, or from an earlier run (an epoch in the cursor). References only. Action **`change.observe`**
  (deliberately not a `.read`: read-only and guest policies don't grant it), declared **readonly** (usable inside UX
  reads). A caller refused it doesn't follow: everything behaves as without a journal. Changes made outside the
  provider are not in it (the max_age walk stays the backstop).
- **Provider helper:** `lisse.sdk.ChangeJournal(name, size=10000)` (`record`, `changes`, `lose`, `cursor`) and
  `lisse.sdk.JOURNAL_TYPE` (the output type). Thread-safe, bounded, cursor `"<epoch>:<n>"`.
- **Implementers:** cu-fs (Rust, `fs.changes`, journal `org.lisse.coreutils.fs`, a 10 000-event ring, cursor
  `"<nanos>-<pid>:<n>"`): records create/write (`created` / `changed`, the path actually written), remove, rename
  (`moved` with parents, then one per entry inside a moved folder, listed silently; more than 10 000: the journal is
  marked lossy and older cursors get complete false), mkdir, mkdir_in, ln, chmod. coreutils/tests/notes_provider.py
  (journal `org.example.notes`, with a new `rename {of, to}` (action `entry.rename`), `--journal-size N`,
  `--no-journal` for a provider without one). cu-utils' native `caps` lists Journal like cu.lis's `I.all`.
- **indexing:** `fresh(src)` (every search / status) gets the source's journal name and cursor from `index.due` (no
  extra store call), resolves Journal on src (failure: as before), pulls `changes` and, unless nothing changed, hands
  the batch to the store's new **`index.journal`** (readonly, `index.cache`): compare-and-set on the source's cursor
  (stored per source with its journal name, persisted); moved-from and deleted entries dropped at once (everywhere);
  `relist`: the containers concerned inside the source (the event's parent / to_parent, else the store's known
  parents of ref); `reread`: entries that `changed` (read again alone: an in-place edit costs one stat + one read, no
  listing); `walk: true` for complete false, another journal, or a move the store can't place. Until read again they
  are **pending** (`due` says due, the walk's plan lists their containers): a guest who couldn't read them leaves them
  for the next caller who can. A journal never followed is just recorded (the first walk indexes). The max_age walk
  stays. Only the source's own type's journal is followed.
- **tagging + metastore:** for store-backed references (no Tagged), `info`, every write, `move`, `tagged(c)` and
  `stored_under(c)` first sync: **`metastore.state {of}`** (readonly, `meta.read`) gives the entry plus the cursor
  where of's type's journal was left (the store keeps `journals: name -> cursor` and `types: type -> journal` in
  store.json, optional keys: older stores load); the provider's `changes`; nothing new: done, `state`'s metadata is
  the answer. Otherwise **`metastore.apply {of, journal, since, cursor, complete, events}`** (readonly, action
  **`meta.sync`**): moves carry an entry's tags/rating/comment to `to` (merged as `move`), deletes forget it, created /
  changed nothing; atomic with the cursor (one file write under the lock) and compare-and-set on `since` (a batch is
  never applied twice: double-application cases in metastore.py). Readonly because it keeps a cache of names
  consistent with what the provider already did, not a user's write; but the events are the caller's, so every
  reference it would change must be allowed `meta.write` (else nothing is applied and the cursor stays). complete
  false: the cursor is reset, lost moves leave metadata behind (as without a journal).
- **Cost when nothing changed** (measured, test_journal.py): `tagging.info` 1 call -> 2 (`metastore.state` +
  `notes.changes`): 0.87 -> 1.69 ms; a search 2 -> 3 calls (`index.due`, `fs.changes`, `index.lookup`): 2.44 ->
  3.1 ms over notes. A provider without Journal: exactly as before (no extra call; tested).
- `indexing.touch` and `tagging.move` stay for providers without a journal; with one they're no longer needed (an
  explicit move after the journal's finds `from` empty: harmless).
- **Open:** two hosts sharing one metastore, each with its own cu-fs process, share the journal name with different
  epochs: each sync sees the other's cursor as foreign (complete false) and moves are lost (no worse than before).
  `created` doesn't forget stale metadata left under a name by a delete made outside the provider. A batch refused
  because one reference isn't writable by the caller stays unapplied until a caller who may writes. tagging follows
  only r's (or c's) type's journal; the index only the source's type's.

## Tests
Every agent writes thorough tests for what it builds: unit tests of the Lisse modules (pure parts: query parsing,
tag expressions, ranking order), integration over real providers (cu-fs, the notes provider in
coreutils/tests/notes_provider.py, the chats provider), policy tests (owner/guest/denied subtrees: no leaks),
edge cases (empty containers, unicode, huge files, binary, renames/deletes between refreshes, duplicate tags,
case, whitespace, invalid input), Python/JS where a module is pure. Aim for dozens of meaningful tests per area,
not counts for their own sake: every test must be able to fail.
