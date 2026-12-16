# Indexed search (Dolphin + Baloo): findings

## What was built

- `features/search.lis` (about 250 lines of Lisse) holds the logic: the walk, the incremental freshness check, the
  query parser, filters, visibility checks and the experience. It reads only through the standard interfaces
  (`cu.tree:Listable`, `cu.entry:Stat`, `std.content:Readable`, resolved by id; cu-fs is named nowhere in it) and with
  the caller's authority.
- `providers/index.py` is the store only: an inverted index of names and contents, persisted to
  `$XDG_CACHE_HOME/lisse-files/<sha(root)>/index.json`, keyed by reference (type, id), so it would work over any
  Listable provider. It also does the text processing Lisse can't do: Unicode folding, word splitting and camelCase
  splitting, postings with tf-idf scoring, prefix expansion, and phrase and snippet matching (`index.match`, a pure
  operation).
- Experience: a sidebar group **Search** holding *Search* (everywhere, primary, Ctrl+F), **Last search** (a
  collection), **Index** (status as kv, with `updated_now` = the number of stale entries fixed by this read) and
  **Reindex**. Each folder gets *Search here*.
- Query language: words (AND, each matching the name or the content), `"phrase"`, `prefix*`, `name:w`, `content:w`,
  `type:file|dir|text|binary|code|doc|image|audio|video|archive`, `ext:md,txt`, `size:>1M`, `modified:<7d`. Not
  supported: `name:"a phrase"`, absolute dates (`modified:>2026-01-01`), negation and OR.
- Tests: `tests/test_search.py`, 11 tests plus a benchmark (`LISSE_BENCH=2000`). All pass, and the whole
  `examples/files/tests` suite passes too (51 tests).
- Policy: one rule in `policies.lis`. The guest may also run `index.cache`, the store's own bookkeeping.

There were two versions. **v1** was a Python provider that did everything (walk, read, parse, filter), reading files
either through the host (`ctx.invoke("fs.list"/"fs.stat"/"fs.get")`, caller authority) or straight from the OS. Its
numbers are kept below. **v2**, the current one, moved everything to Lisse after the instruction "logic in Lisse,
minimal providers".

## Numbers

Corpus for precision: 15 realistic files plus an 11 MB log. It has code, notes, markdown, a PNG and a zip,
`café.md` next to `cafe-list.txt`, `naïve-notes.md`, `userService.py`, `http_client.rs`, `parseConfig.js`, a hidden
folder, and `private/`.

- **Precision and recall: 25/25 queries exact** (`EXPECT` in the test). Cases covered: `cafe` = `café`
  (accent-folded, both directions), `CAFÉ latte`, `user` / `service` (found in `userService.py` through the camelCase
  split), `get_user_name`, `pars*`, `"planning meeting"` (and `"meeting planning"` finds nothing: word order is
  checked), `name:`, `content:`, `ext:`, `type:binary` / `code` / `dir`, `size:>1M`, `modified:<1d`. Binaries, files
  over 10 MB and hidden folders are not content-indexed, as in Baloo. Caveat: I wrote the corpus and the expectations
  together. Misses I found by hand afterwards:
  - no stemming: `meetings` doesn't find `meeting`;
  - `name:"install guide"` isn't parsed;
  - `get_user_name` matches the three words anywhere in the file, not side by side.

**2000 files** (about 2 KB each, 111 folders, 10% binary). Index time and files/s:

| Indexer | Full index | Files/s |
|---|---|---|
| v1, Python reading the OS | 1.5 s | 1304 |
| v1, Python reading through the host (`ctx.invoke` from the provider) | 6.1 s | 327 |
| v2, Lisse over the interfaces (stat + get + `index.put` per file) | 8.0 to 9.1 s | 220 to 250 |

- Full reindex with nothing changed (v2): 3.2 s. Every folder is listed again and every entry stat'ed.
- Quick freshness check before every search (v2): 166 to 200 ms. That is one stat and one `index.known` per folder,
  about 1.8 ms per folder, mostly Lisse evaluation and round trips. In v1 it took 30 ms (OS) or 146 ms (host).
- Query latency, measured end to end through `Explorer.perform`: 170 ms for a query with no hits. Queries that
  match cost 260 to 380 ms, and `ext:md modified:<1d` costs 490 ms. `index.lookup` itself takes about 1 ms. Each
  shown result adds about 2.7 ms: a stat, a get and a match, because the caller checks every result itself.
- Baseline: `fs.search` (cu-fs's unindexed walk plus grep in Rust) takes **about 330 ms** on the same tree. At 2000
  small files, the indexed search is only somewhat faster, and slower for filter-only queries. The index is fast; the
  freshness check and the per-result checks done in Lisse are what cost.

**Staleness after the explorer's own actions:** Edit, Rename and Delete (with approval) are all reflected by the very
next search, with no Reindex needed. The test also checks that `updated_now` is 0 afterwards. Files written outside
the explorer are picked up by the next search or status read too. The one exception: **another program's in-place
write that leaves the folder's mtime unchanged** is missed until Reindex. The quick check trusts folder times, which
works because cu-fs writes by renaming. There is a test that documents this.

**Guest policy (does the index leak?):** No, in all three cases tested.
- The owner builds the index, including `private/salary.txt`. A guest whose policy hides `private/` gets nothing from
  `hunter2`, `salary`, `name:salary`, `ext:txt`, `type:dir` or `size:<1k`.
- A guest allowed names but not contents gets `salary` as a name match with no snippet, and nothing for `hunter2`.
- The guests' searches don't degrade the owner's index.

The reason it holds: a result is shown only after the **caller** stats it, and a content match only after the
caller reads the text (the snippet comes from that read). A forged or stale entry can only cause a miss, never a
leak. What does leak: `index.status` counts every entry, including ones the guest can't see.

## Works well

- **Reading through the host is natural in Lisse.** In v1 it needed `ctx.invoke` calls and a choice of authority. In
  v2 it is just `interfaces.resolve("cu.tree:Listable", r)` followed by `d.list()` inside the caller's execution, so
  policies apply with no extra code. The indexer and the search are generic over any Listable/Stat/Readable
  provider.
- **Visibility by reading.** "Can the caller stat or read it?" is the policy, asked in the most direct way, with no
  `allows` calls. v1 had to imitate fs.search (`allows_each` on `tree.read` for every ancestor and on `content.read`
  for the file) and got it subtly wrong twice: a guest's freshness check dropped entries it couldn't list, and the
  folder entries' own times went stale.
- **Results are navigable** (U12 workaround). The search actions also `index.remember` their query, and **Last
  search** is a collection that runs the query again on every read. Its items are the explorer's own file nodes,
  `experience.file(...)` and `experience.folder(...)`, with a *Match* information added in front, so Open, Edit,
  Rename and Delete all work from a result (screenshots checked). After an edit or a delete the collection is
  current, because it is a query rather than a stored result. In the web UI the sidebar's "Last search" updated as
  soon as the action ran. Reusing another module's node builders worked with no change: a feature module can call
  `experience.file`.
- The four primitives were enough. The only part that felt wrong is below.

## Works poorly

- **Results in two places.** The action's result appears as a table in a card. Its rows are plain values: not
  clickable, and showing every field unless trimmed (the frontend ignores `columns` on action results). The
  navigable version is elsewhere, under Search > Last search. *Search here* in `docs/` puts its results at the root's
  Last search. It works, but it is a detour. A real fix needs U12: an action result that is a node, such as a
  collection.
- **Ranking vs frontend sorting.** The frontend sorts collections by a column (by name by default), which destroys
  the ranking. Workaround: a `rank` field in the Match information and `sort: {by: "match.rank"}`. Proposed hint:
  `sort: "none"` (keep the experience's order).
- **Last search is per root, not per user.** It is one file in the cache, so a guest's search replaces the owner's.
  Lisse has no per-user or per-session state an experience could hold.
- **The quick freshness check is slower in Lisse than in Python** (166 ms vs 30 ms OS / 146 ms host for 111 folders).
  It runs on every search *and* on every read of the Index status, so a view showing Last search and Index walks
  twice.
- Two hazards hit while writing Lisse:
  - a pattern variable named `all` (`ok(all) => ...`) silently shadowed the list function, producing "can't call
    List" far away from the cause;
  - `<- n + m` in a `do` block must be `<- Extension.pure(n + m)`.

## API limits (with the workaround)

1. **`readonly` is binary.** Bringing the index up to date while a view is read (in Last search's items, or the
   status) needs writes to the store, and reads only allow `readonly` operations. Workaround:
   `index.put/listed/drop/flush` are declared `readonly=True` with the action `index.cache` (in `index.py`:
   `CACHE_WRITE = {"action": "index.cache"}`), and the guest policy allows `index.cache`. This is honest for a cache,
   but nothing stops a provider from calling any write a "cache". Proposal: a `cache: true` operation class that
   policies and the readonly restriction treat separately.
2. **No text processing in Lisse.** There is no regex, no Unicode normalization, no character classes, no number
   parsing, no substrings and no clock. Workarounds in `search.lis`:
   - `digit` / `to_num` parse numbers by finding each character in `"0123456789"`;
   - `head`, `tail_of` and `but_last` work through `split(s, "")`;
   - `now` comes back from `index.lookup` (`{now, rows}`);
   - tokenizing, accent folding and snippets stay in Python (`index.match`).
   A `text` std module (`normalize`, `words`, `fold`, `slice`, `parse_num`) and a clock would remove most of this.
3. **A pure provider operation can't be called with a record.** `index.match({name, text, terms})` failed with
   "missing argument terms": the record became the first positional argument. Positional arguments are mapped in an
   order I didn't expect (alphabetical?). Workaround: `(index.match @ {name: ..., text: ..., terms: ...})()`.
4. **A feature can't implement an interface.** The search is a Lisse function, so it can't be registered as
   `std.search:Searchable` (`interfaces.discover` returns provider operations only). v1 implemented Searchable in
   Python. v2 doesn't: making it Searchable would mean putting the pipeline back in the provider. Proposal:
   composites registered by modules (`interfaces.implement(Searchable, "File", {search: f})`).
5. **U7 hits:** *Search*, *Search here* and *Reindex* are Lisse functions, so their availability is `#unknown`.
6. **Filters in Lisse cost.** For `ext:md` with no words, up to `limit*20` rows travel from the store to Lisse and are
   filtered there (490 ms vs about 260 ms for a word query). Pushing `ext`/`size` filters into `lookup` would be
   quicker but moves logic back into Python.
7. **Shared store, several processes.** Each Explorer starts its own index process. Each loads the JSON once and
   rewrites it entirely when flushing, so the last writer wins (two explorers on one root lose each other's
   updates). A real store (sqlite) or one shared provider would fix it. Not done.

## Reusable pieces

- **`refresh(r, full)`** in `search.lis` is a generic incremental crawler over Listable/Stat/Readable: it diffs
  against a store, prunes by container time, keeps what a better-privileged reader saw, and doesn't mark a container
  listed when one of its children was unreadable. A music or photo library would reuse it as is, swapping
  `index_entry` for a tag or EXIF extractor. It would deserve a shared module (`features/_crawl.lis` or a
  `cu.crawl`) taking the store's `known` / `children` / `put` / `drop` / `listed` operations as parameters.
- **The store protocol** (`known`, `children`, `put`, `listed`, `drop`, `flush`, `lookup`) is resource-agnostic
  (keyed by Ref).
- **The "remembered query plus a collection that runs it again" pattern** for navigable action results.
- **The query parser** (`parse`, `filter_ok`, `measure`) for any library's search box.

## Round 2: a generic `indexing` module, fast

### What changed
- **`coreutils/lib/indexing.lis`** (module `indexing`, about 300 lines): walk, freshness, query language, result
  nodes. It reads only through `cu.tree:Listable`, `cu.entry:Stat` and `std.content:Readable`, so it works on any
  type. Ids can have any shape: display paths are built from Listable names (`path: List<Str>`, `title`), with no
  string surgery on ids. Tags, rating and comment are indexed as fields through the real `tagging` module
  (`tagging.info`, plus `tagging.tagged` once per walk). The contract is in ROUND2.md, "Indexing: as built".
- **The store moved to `examples/shared/providers/index.py`.** `examples/files/providers/index.py` is now a launcher.
  It is keyed by canonical reference and links each entry to the containers it was listed in, so several sources
  sit side by side and one entry can be in two containers. It also runs the whole query: candidates, filters,
  ranking, snippets from stored text, and the **visibility check**.
- **Searchable for every Listable type.** It is a composite `index.search` plus
  `implements_any("cu.tree:Listable", "std.search:Searchable")`, and it works today over Note and a record-id `Box`
  type. cu-fs's File keeps its explicit `fs.search`, as the rules require.
- **`features/search.lis` is 50 lines.** It is a thin experience whose `node_for` gives the explorer's own nodes.
- **Query language.** Round 1's language, plus `tag:t`, `comment:w`, `rating:>=N`, `field:"a phrase"`, and the
  operators `<= >= =` and units `kb`, `min`, `mo`. A plain word also finds tags. Malformed measures give the fault
  `arg` with an example. Empty or garbage queries return []. Round 1 misses that are now fixed: `name:"install guide"`
  works, and `Café` is no longer split as camelCase (`caf` + `e`).
- **Tests:** `test_indexing_module.py` (54) and `test_search.py` (20). The whole `examples/files/tests` suite passes.

### Numbers (2000 files, 111 folders; round 1 in brackets)

| | Module (`indexing.search`) | Explorer end to end (`perform`) |
|---|---|---|
| Typical query, up to 50 results | 22 to 32 ms | 30 to 42 ms [260 to 380 ms] |
| No hits | 8 ms | 11 ms [170 ms] |
| `ext:md modified:<1d` | 24 ms | 38 ms [490 ms] |
| Phrase only | 10 ms | 17 ms |

- Freshness walk, when it is due: 79 to 94 ms [166 to 200 ms on *every* search].
- Full index: 220 to 290 files/s. That now includes a `tagging.info` per entry and one `put_many` per folder.

How it got fast:
1. **No walk per search.** A source is walked only when the store says it is due (`max_age`, default 10 s). The walk
   gets its plan in one call (`index.containers`) and makes one stat per container.
2. **Visibility without reading.** The store asks `ctx.allows_each` once per batch: `entry.read` for every row
   shown, `content.read` only where text matters, `meta.read` only where the entry has tag fields. Snippets come
   from the stored text. This replaces a stat, a get and a match per result (2.7 ms each in round 1).
3. **Filters in the store.**
4. **Folded lines cached per entry.** Snippet matching dropped from 66 ms to 5 ms per 50 rows.
5. **Phrase words narrow the candidates.** A phrase-only query took 1 s before, because every entry was checked.
6. **Untyped result rows.** Checking `lookup`'s declared output type field by field cost **6.5 ms of a 15 ms
   lookup** (about 130 µs per row). The rows are now declared `List<Any>`.

### What was traded (honest)
- **Freshness.** A change made in the last `max_age` seconds may be missed: an added file isn't found, and a deleted
  one is still listed. The deleted one is harmless: its node reads again, and the content shows as a fault, never as
  stale text (tested). The explorer's own Edit, Rename and Delete live in experience.lis and don't tell the index.
  Tests set `LISSE_INDEX_MAX_AGE=0` for the round 1 staleness test. `indexing.touch(r)` and Reindex bring the index
  up to date at once. Watches would fix this, but neither cu-fs nor the walk has any.
- **Visibility is a hypothetical decision.** The store asks "would the policy allow `entry.read` on this ref?"
  instead of doing the read. It is exact for policies that decide on the action and the resources (every policy
  here). A policy that looks at `request.operation` or the arguments sees the store's `index.lookup`. The no-leak
  tests from round 1 still pass unchanged (guest, names-only), and new ones cover notes `/secret`, the record-id box,
  and `meta.read` refused (no tags and no `tag:` matches). The actions are passed in (`opts.actions`) for providers
  whose actions don't follow the catalogue's convention.
- **The store keeps text** (up to 1 MB per entry) for snippets, so the cache is bigger.
- `index.status` still counts entries the caller can't see.

### Works well
- **Composites and `implements_any`.** One line in the store made every Listable type Searchable, including types
  registered after it. The explicit-wins rule kept cu-fs's own search.
- **The real tagging module dropped in.** `tagging.info`, `tagged`, `default_node` and the metastore worked for Notes
  with no change to indexing. The tests started with a DictLoader stub of the contract, and the real module matched
  it.
- **The Listable/Stat/Readable trio covers notes** (no times at all) and a provider whose ids are records.

### Works poorly, and API limits
1. **`Ref` is unbound in a host with no resource types.** A provider whose signatures say `Ref` can't register
   first. The store declares a dummy type `IndexStore` (`index.py`).
2. **Type checks on provider results are expensive** (6.5 ms per 50 rows, above). A typed contract shouldn't be the
   slow path.
3. **A guest's walk could clear the owner's tags.** `tagged` is filtered by the guest's policy, so anything missing
   from it looked untagged. Fixed: the store returns the "stale" entries, `indexing` asks `info` for each, and an
   entry it can't read is left as it is (tested, and the test fails without the fix). Generic lesson: a domain read
   filtered by policy can't be used as "the complete set".
4. **No clock, no number parsing and no substrings in Lisse** (still). `int_of`, `num_of`, `from` and `upto` go
   through `split(s, "")`. Unit parsing stays in Lisse until the text/number std module lands. The tokenizer stays in
   Python.
5. **`_` can't name a lambda's parameter** (`(n, _) =>`: "`_` is the placeholder's parameter"). Patterns allow it
   (`err(_)`), so the two read alike but don't behave alike.
6. **The notes provider doesn't declare its reads `readonly`.** An experience can't show a Note's content or
   details: the generic node shows `denied`.
7. **Last search is still per root, not per user**, and U12 (an action result that is a node) still applies.

### Reusable
`indexing` itself, for any library: search over any Listable/Stat/Readable type (music, photos, chats), `node_for`
for the experience, and `opts.actions` for other action names. The store is generic, and `parse` gives any search
box the query language.
