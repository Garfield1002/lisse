# archive: findings

Workstream: `providers/archive` (binary `cu-archive`), tests `tests/test_archive.py` (36 tests, all pass; the 2 expected
failures that pinned Lisse bugs pass since those were fixed). Std only: tar (ustar, GNU long names, pax `path`/`size`/`mtime`), tar.gz
(gzip + a std-only streaming inflate, `src/inflate.rs`, ~300 lines, puff-style bit-by-bit Huffman decoding: 16 MB in
0.7 s in a debug build) and zip (stored + deflate, CRC-32 checked).

## What was built

* Resource type `Member`: `<archive path>!<inner path>`. The archive path absolute and lexical (`.`/empty parts
  dropped, `..` refused, no `!`); the inner path relative (`.`/empty parts dropped; `..`, a leading `/`, control
  characters and backslashes refused). `PATH!` is the archive's root. `@NAME!` is a *staged* archive (below).
* `list` (cu.tree:Listable), `stat` (cu.entry:Stat), `open` (cu.content:Openable, 64 KiB Bytes chunks through the
  SDK's fallible `Out::Reader`), `get` (std.content:Readable, 1 MiB), `create` (cu.content:Writable, staged roots
  only), `entries` (every entry as recorded, with why a refused one is not a member).
* Experiments: `decode_list`/`decode_open` (an archive given as Bytes), `decode_stream` (a Reader as an argument),
  `--files` (implements cu.tree:Listable for fs's `File`).
* Hostile archives: names refused as above (listed by `entries` with the reason, never members); a name below a
  file, or a file and a folder of the same name, refused; at most 200 000 entries, 1 MiB of long-name/pax headers
  per entry, 16 MiB of zip central directory; zip64 and multi-disk refused; encrypted and other methods listed but
  unreadable; a declared size over 1 GiB, or over what deflate can produce from the compressed size (1032:1),
  refused before reading; inflate never produces more than the declared size (the size lie fails at byte 101 of
  a 5 MB bomb claiming 100); entries whose data overlap (the overlapping-file zip bomb) refuse the whole archive;
  CRC and size checked at a member's end (a read fault, not a short file); a damaged tar.gz refused at listing
  (its whole gzip stream and CRC are checked once, then the index is cached by dev/inode/size/mtime/ctime). The
  archive file is opened with O_NOFOLLOW|O_NONBLOCK after an lstat, and the descriptor's inode compared (a link
  or a swapped file is refused); streams reopen it through `/proc/self/fd/N` (same inode, own offset).

## The matrix (consumers of lib/cu.lis × Member)

| consumer | Member | how |
|---|---|---|
| cat, head, wc, grep, content, diff | free | Openable |
| tail | free (slow path) | no Seekable: reads the whole member (plain-tar and stored-zip members could be Seekable cheaply: not done) |
| hash | free (Adler-32 in Lisse) | no Hashable implemented |
| stat, ls, ls_long, tree, find, du, grep_tree | free | Stat, Listable; all three formats, same code |
| cp from a member | free | to fs `File`, to a staged archive, to anything Writable |
| cp to a member | glue/n.a. | only a staged root `@NAME!` is writable (archive files are read-only here) |
| rm | n/a | read-only |
| search | n/a | no Searchable (a domain search over members would need a domain of archives: none is configured) |

Every cell above is exercised by `Consumers`, `Nested`, `RealProviders` (cu-http, cu-proc, cu-fs) in the test file.

## The key experiment: an archive that is not a local file

A provider process can't call another provider: the protocol's only provider→host message is `allows`. So
cu-archive can't open an http Url, a git blob or a process's stdout itself. Four routes were tried; all are tested.

### 1. Bytes through a Lisse adapter — works, not composable

```lisse
let slurp = r => Extension.flat_map(cu.open(r), rd => Extension.map(stream.collect(rd), bytes.concat));
Extension.flat_map(slurp(ref("Blob", "tgz")), b => archive.decode_list({data: b}))
```

* Glue: two lines of Lisse, plus two provider operations that exist only for this (`decode_list`,
  `decode_open`).
* Cost: the whole archive in host memory, then base64 in one JSON line (+33%), then in provider memory (capped at
  64 MiB); re-sent and re-indexed on every call.
* What is lost: nothing inside gets a reference, so no consumer (`cat`, `tree`, `stat`...) works on the contents;
  `decode_open` gives a reader, nothing more. There is no resource for a policy to decide on either: the action
  (`archive.decode.read`) is invented, with no resources.
* `decode_*` are pure functions of their input, but the Rust SDK has no `pure` operations (the protocol has
  `kind: "pure"`): they must be effects, which policies must allow. **Open** (Rust SDK).
* `stream.collect` concatenates its list on every item (`concat([acc, [x]])`): quadratic in chunks. Not visible at
  250 chunks (16 MB); would be at thousands. **Open** (lisse/std/stream.lis).

### 2. A stream as an argument — impossible today, and it breaks the provider

**Resolved by protocol version 1 (2026-12-11, spec/composition.md §3):** a Reader argument crosses as a host stream
(`{"$stream": h}`) that the provider reads back through the host (`ctx.read`); `decode_stream` now decodes an archive
given as a Reader (test_archive.py `test_stream_argument`). The history below is kept.

`archive.decode_stream({source: r})` with `source: Any`: the contract admits the reader (a dictionary of closures),
then `lisse/sdk.py` fails serializing it: `failed: archive.decode_stream failed: TypeError: Object of type Closure
is not JSON serializable` (`r.handle`: `... StreamHandle is not JSON serializable`). The provider never sees the call.

**Bug (fixed, by the fs workstream: fs.md 9; was severe; lisse/sdk.py):** `ProcessProvider._call_locked` sets
`self._in_step = False` *before* `_exchange` serializes the message; `json.dumps` raises a `TypeError` (not a
`Fault`), nothing was sent, but `_in_step` stays False. Every later request to that provider, from every context,
fails with "out of step with the host", and every reference to its resource types is refused at canonicalization
(so programs see `denied` everywhere). Any program can do this with any `Any`-typed argument and a stream or a
function: a denial of service of a whole provider for all principals. Fix: encode the message before clearing
`_in_step` (or catch non-Fault exceptions in `_send` before anything is written), and refuse non-encodable
arguments with a `contract` fault. Pinned by `NotAFile.test_a_stream_argument_leaves_the_provider_usable` (was
expectedFailure, now passes: the arguments are encoded first, an unsendable one is a `type` fault).

What Lisse would need for real stream arguments (none of this exists):

1. A wire form for a stream argument, e.g. `{"$stream": S}`, S a host-side id valid for the invocation.
2. Provider→host callbacks to use it: `{"call": k, "method": "read", "stream": S}` (and `close`; and `open_at` for
   a `std.stream:Seekable` source, which zip needs: its directory is at the end). Each read decided like any read
   (under the restrictions around the use).
3. The host answering such a callback by reading another *process* provider's stream. Today a callback that would
   call a process provider is refused (`_CALLBACK.depth`: "can't be called while a provider's callback is being
   answered"), to avoid deadlocks. The deadlock is only real for a cycle (the same process, or A waiting on B
   waiting on A); reading a different process's stream from inside A's callback is safe if the host tracks which
   processes are waiting.

With that, `Member` could name its container (`ref("Member", ...)` over a `Url` or an `Entry`), and tar members
could stream without staging; zip would need (2)'s `open_at`.

### 3. The open world: cu.tree:Listable for fs's `File` — works mechanically, wrong unit of dispatch

`cu-archive --files` implements `cu.tree:Listable` for `File` (a type it doesn't declare), reading the archive file
itself.

* With fs registered, `interfaces.resolve(Listable, File)` is `ambiguous` (fs lists folders). `rt.prefer` chooses
  per (interface, resource type), not per resource: preferring cu-archive makes archive files listable and real
  folders unlistable ("not a regular file") (`OpenWorld.test_prefer_is_per_type_not_per_resource`). There is no
  way to say "this implementation applies to the Files that are archives".
* Authorization is preserved (the policy decides on the `File` reference, with cu-archive's action `tree.read`), but
  enforcement is duplicated: cu-archive re-implements fs's opening rules (no link followed, regular files only).
* Coupling: cu-archive must know fs's id grammar, and re-check it against its own (`!` is a legal file name for fs,
  not in a Member id): a File fs accepts may be one cu-archive can't name members under.
* Impossible for `Url` (cu-archive would have to reimplement HTTP) and for a git `Entry` (its id,
  `<commit>:<path>`, doesn't name the repository: that's cu-git's command-line argument).
* An implementation for a type nobody declares registers silently: `interfaces.resolve` succeeds (`{list:
  Partial}`), and the call is then `denied` with the generic message (unknown resource type). Misleading for whoever
  debugs it. **Open** (hosting: warn, or `no_implementation`).
* The working glue is in the consumer: `cu.find(ref("File", d), "todo", {via: e => if ends_with(e.name, ".zip")
  then some(ref("Member", e.ref.ref + "!")) else none})` (consumers' `walk` option). It names the archive provider's
  type and id grammar: coupling in the consumer, but explicit and local. Works with the real cu-fs
  (`RealProviders.test_fs`).

What would remove the glue: per-resource dispatch (an implementation that declares which resources it applies to,
e.g. by a predicate over `stat`, or a resource "kind" the resolver consults), or a resolver that tries
implementations in an order the host sets and takes the first that doesn't refuse.

### 4. Staging through cu.content:Writable — works with zero new consumer code

`create({of: ref("Member", "@NAME!")})` returns a writer; on close the bytes become the staged archive `@NAME`. So
`cp`, written once, brings an archive from anywhere:

```lisse
cu.cp(ref("Url", "http://127.0.0.1:8000/t.tar.gz"), ref("Member", "@web!"));   // then cu.tree(ref("Member", "@web!"))
```

Tested with an in-process blob, a git blob (`test_git.Consumers.test_a_zip_in_git_through_cp`), the real cu-http,
the real cu-proc (`tar cf -` stdout), and a member of another archive (a zip inside a tar.gz). `stream.copy` pipes
natively: the bytes never become Lisse values. This is the best answer found, and it is the same shape as a shell's
"download to a temp file, then open it". Costs, all real:

* The program picks a name and needs `content.write` on `Member @NAME!`.
* Memory: the staged archive is held whole in the provider (zip needs random access; 64 MiB each, 256 MiB, 16
  archives). Nothing frees it but replacing it or the provider exiting (no Removable implemented).
* **Authority decoupling**: the staged copy is a new resource, decided by policies on `Member @NAME`, not on where
  it came from. A principal refused the `Blob` reads its staged copy (`test_staging_through_writable`). It is the
  same as copying to a file, but here the namespace is global to the provider process: shared across contexts and
  principals, outliving the execution. Lisse has no execution-scoped resources (streams and handles end with their
  execution; resources never do), which is what a private scratch archive would need. **Open**.
* **A failed copy commits**: when the source fails mid-copy (a bomb's size lie, a damaged member), the host closes
  the writer instead of aborting it (docs/PROTOCOL.md, "Limits"), and close is the commit: a good `@s` is replaced
  by the bytes copied before the failure (`test_a_failed_copy_does_not_replace_a_staged_archive`, was
  expectedFailure). **Fixed** (host core, consumers.md C4: a writer still open at the execution's end is aborted).
* `cu.cp` opens the source before it resolves and creates the destination: with the write denied, the source was
  still opened (nothing read) (`Policies.test_staging_needs_write`). Harmless here; for a source whose `open` has a
  cost or a side effect (http, a process), the consumer should create the writer first. **Fixed** (lib/cu.lis,
  consumers.md C4: cu.cp creates the writer first; the test checks the source is never opened).

## Other findings

| # | where | what | status |
|---|---|---|---|
| A1 | sdk/rust `Out::Stream` | My first version had no way to fail a read: an iterator ending early reads as a complete stream (silent truncation). I pre-decompressed every zip member once to check its CRC (2× the work) and emitted `#error(...)` items for late failures. The fs workstream added `Out::Reader` (fallible reads) during the night; with it a CRC mismatch is a fault on the last read | fixed (SDK) |
| A2 | sdk/rust `Json` | No Bytes value: `{"$bytes": base64}` arguments decoded by hand (I wrote a decoder; the SDK now exports `base64_decode`) | fixed (SDK) |
| A3 | resource ids | Ids are strings: a nested identity (`<archive>!<inner>`) needs a separator and an escape rule. I refuse `!` in archive paths, so a file named `a!b.zip` can't be opened as an archive. Policies parse ids with `contains`/`starts_with`; `contains(x.ref, "!docs/notes")` also matches an archive whose *path* contains that text. Structured references (`ref("Member", {archive: ref("File", p), path})`) or provider-declared parents would make this exact | open (core) |
| A4 | cu.tree:Listable | No place for entries that exist but aren't members (traversal names, non-UTF-8 names): generic `ls`/`tree` don't show them at all; only the provider-specific `entries` does, with the reason | open (interface) |
| A5 | resource ids | Ids are Unicode text: an entry whose name isn't UTF-8 has no reference (listed by `entries` as refused) | open (core) |
| A6 | stat | Known<T> fits: a zip's DOS time has no time zone, so `modified` is `unknown("...")` unless the entry has the UT extra field; a folder's size is unknown | helped |
| A7 | canonicalization | Lexical only (cheap, pure, no file access), so a refused reference is indistinguishable from a deny (`Canonical.test_refused_references`). Existence is only learned after the policy allowed the call | helped |
| A8 | fault codes | interfaces.lis says failures are `failed`/`not_found`; cu-fs answers `invalid` for "not a folder" (`cu.ls` on an archive File): consumers can't branch on one code | open (cross-workstream) |
| A9 | limits | Lisse has no byte accounting: `max_effects` counts calls, so a program can read a 1 GiB member chunk by chunk; every bomb bound is the provider's own | open (host) |
| A10 | protocol | One request at a time per provider: indexing a large tar.gz (decompressing all of it) blocks every other archive call from every context. The protocol has `cancel` now (docs/PROTOCOL.md, "Asynchronous executions and cancellation"), but cu-archive doesn't watch `ctx.cancelled()`: a cancelled index runs to its end, and past the host's `cancel_grace` (5 s) the host stops cu-archive and every later archive call fails | open (provider: watch the cancel; multiplexing: protocol) |

## Review round (adversarial review, 2026-12-11)

Each fixed with a regression test that fails on the old code (verified on a copy of HEAD with the new tests in;
`ancestors_are_placed_once_and_checked` is a behaviour-keeping test and passes on both).

| # | what was found | fix | test |
|---|---|---|---|
| R1 HIGH | Only the archive path's last component was opened O_NOFOLLOW: `archive.get(pub/l/s.tar!secret.txt)` with `pub/l -> ../priv` read an archive the policy refused | `open_nofollow`: from `/`, one component at a time, O_PATH\|O_DIRECTORY\|O_NOFOLLOW through the previous descriptor (cu-fs's walk); a link anywhere is fault `conflict`, as cu-fs says it. `members` (`--files`) goes through the same open | `ReviewRound.test_a_link_among_the_archive_paths_folders_is_never_followed`, unit `a_link_in_the_archive_path_is_never_followed` |
| R2 HIGH | Hostile headers panicked the provider (debug: overflow; release: index out of bounds), killing it for every context: a 4-byte `PK\x05\x06` zip, base-256 / pax sizes of 2^64-1 (`data_off + skip`, `meta_bytes += size`), a pax record length of usize::MAX (`i + n`) | zip: refuse < 22 bytes; tar: every size checked against the archive's length (a tar.gz: TGZ_MAX) with checked arithmetic before skipping, metadata sizes saturating; pax: `n > len - i`. Audited the rest of formats.rs/inflate.rs: zip offsets are u32s summed in u64, the inflater's indices are bounded by its tables (and the differential fuzzer against zlib, 600 cases, finds no panic or mismatch) | `ReviewRound.test_hostile_headers_are_faults_and_the_provider_lives_on`, unit `hostile_sizes_are_refused_never_a_panic` |
| R3 HIGH/MED | Deep names: every implicit ancestor stored as a full-path key (4 KB names × 127 parts: 1.2 GB RSS for a 104 KB tar.gz, then cached), and each entry re-joined every ancestor | An index budget, NAMES_MAX = 32 MiB of key and raw-name bytes plus 128 bytes per node and raw entry (over it the archive is refused); raw names shown cut to 4096 bytes; ancestors looked up from the parent up (each present node's ancestors are folders already), so a known path costs one lookup; the cache keeps at most 64 MiB of indexes. The reviewer's archive: refused in 0.09 s, 38 MB peak | unit `deep_names_are_bounded_by_the_name_budget` |
| R4 MED | tar.gz bomb: up to 4 GiB inflated per call (17 s release, 105 s debug), failures not cached | TGZ_MAX 1 GiB (the reviewer's 4 GiB stream: refused after 23 s debug, ~4 s release); a failed index is cached under the same key (dev, inode, size, times) as a good one, so it costs once ("index PATH" on stderr once) | `ReviewRound.test_a_failed_index_is_kept_not_redone` |
| R5 MED | Open staging writers unbounded: only the per-writer 64 MiB was checked while writing, STAGED_TOTAL/COUNT only at close (16+ writers × 64 MiB) | Bytes held by open writers count against STAGED_TOTAL on every write (with what is staged under other names); at most 16 writers open; released when a writer closes or is dropped. Also: a close refused for space no longer deletes the archive it was replacing | unit `open_staging_writers_count_against_the_total`, `ReviewRound.test_open_staging_writers_are_capped` |
| R6 INFO | The inflater accepted incomplete Huffman codes that zlib refuses (the CRC caught it later) | zlib's rule: an incomplete code-length code is refused; an incomplete literal/length or distance code only when it is one code of length 1 (or none) | unit `incomplete_codes_are_refused_like_zlib` (bytes checked against zlib) |

Left open: a tar.gz member open still re-inflates from the start up to the member (bounded by TGZ_MAX: seconds per
open for a member near the end of a 1 GiB stream); a seek index or a faster table-driven Huffman decoder would cut it.
No ratio cap (zeros compress ~1000:1 legitimately). A10 (one request at a time, the cancel not watched) still makes
any slow index block every other archive call.

## Rewrite: archives by explicit conversion (2026-12-12)

The sections above describe the first provider (string `Member` ids over local files, staging, the four
experiments). It was rewritten to spec/composition.md §1.5: an archive is reached only by **explicit conversion**
from any resource implementing `cu.content:Openable`, and cu-archive never opens a file or knows another provider.

* Types. `Archive`, id `{of: Ref}`, declared `conversion("Archive", "cu.content:Openable")`; canonicalizer: exactly
  `{of: <ref>}` (the host canonicalizes `of` by its own type first); no parent function: the host's default for a
  converted reference (its source, `lisse/hosting.py` `_chain_g`). `Member`, id `{archive: Ref<Archive>, path: Str}`,
  the path relative and canonical (`formats::inner_name`: `.`/empty parts dropped, `..`, absolute, control
  characters, backslashes refused); `""` is the root. Parent: the folder's Member; the root's is the Archive. So
  `auth.under(ref("File", dir))` covers an archive file's Archive and every Member, and a nested archive's chain
  climbs out of both archives to the file (`Canonical.test_parents`, `Nested`).
* Operations. Archive: `cu.tree:Listable` (the root's entries), `cu.entry:Stat` (kind dir, container, named and
  dated by the source's own Stat when its type has one, through the host); Member: Listable, `cu.content:Openable`
  (64 KiB Bytes chunks), `std.content:Readable` (1 MiB), Stat; `archive.entries` on an Archive (refused entries and
  why). Children are structured Member refs, sorted by name.
* Reading. Every operation resolves `cu.content:Openable` for `of` and reads the host stream to its end
  (`ctx.open_interface` + `ctx.read`, caller's authority), at most 64 MiB (over it: `failed`, "the archive is over
  64 MiB"). Nothing is cached across requests (a location's content may change; a cache would skip the source's
  per-call authorization): `NoCache` checks that a rewritten file is seen and that each call reads the source again.
  The nested open is decided for the caller with the archive operation as provenance: a policy refusing the
  source's `content.read` makes every member read `denied` (`Policies.test_the_source_read_is_decided_for_the_caller`
  checks the audit record). A member stream owns the archive's bytes until it ends.
* Concurrent (`effect_concurrent`, no state at all): `Archive{of: Member{...inner.tar}}` reads its source by a nested
  call back into cu-archive (tar in tar, zip in tar.gz: `Nested`). The source read checks `ctx.cancelled()` per
  chunk (A10's blocking is gone; an index of a 64 MiB tar.gz is still not interruptible midway).
* Removed: string `<path>!<inner>` ids, direct file access (O_NOFOLLOW walk, fs-path canonical rules, the
  dev/inode index cache), staging (`@NAME!`, Writable), `decode_list`/`decode_open`/`decode_stream`, `--files`. The
  format code (formats.rs, inflate.rs) and every bound in it are unchanged; the hostile-archive tests run on
  Archives converted from files. stderr logs `source <n> bytes`, `list <path>`, `open <path>`.
* Tests: `tests/test_archive.py`, 33 (conversion, consumers on every format, canonical and forged references,
  parents, no cache, size limit, nested archives, policies, hostile archives, one archive over cu-http);
  `test_git.py`'s zip-in-git test now converts the blob. Unit tests: 9 (3 new: canonicalizers and parents).

Status of the older findings: A3 resolved (structured references and parents: policies use `auth.under` or
`x.ref.path`, no id grammar). A10 resolved for blocking (concurrent). A5 open (a non-UTF-8 entry name still has no
`path`: Bytes ids exist but can't cross a value envelope, C1). Experiments 1–4 are superseded by the conversion.

Costs of the design (architectural, not bugs): with no cache, a walk re-reads and re-indexes the whole source for
every folder listed and every member opened or stat'ed (`cu.du` over k members: k+1 source reads; a tar.gz is
inflated each time, and opening one of its members inflates it again up to the member); the test file takes ~13 s
against ~7 s before. A provider can't know whether a location changed (no version/etag interface in the catalogue),
so any cache would need one, or `identity: "content"` sources (a git blob) — a cache keyed on a content-identity
source would still have to re-ask `allows` for the source on each call.

## Project review fixes (2026-12)

* **A11. Hard links got round Member policies (HIGH).** `pub/hl`, a hard link to `secret/key.txt`, was followed
  with no check: a policy refusing `secret/` read it anyway. Fixed: following a hard link asks `allows`
  (`content.read`) for each member it leads to, with the link as `via`; refused, the open is `denied` and nothing is
  read. Test: `test_a_hard_link_is_a_read_of_what_it_names`.
* **A12. Empty deflate blocks: a CPU DoS (MED).** An empty fixed block is 10 bits, and the fixed codes were rebuilt
  for each (about 1 s per MB of input, so a minute per `get` at the 64 MiB cap, with no output for a limit to
  catch). Fixed: the fixed codes are built once (14 ms/MB, less than real data's ~19 ms/MB). Near-empty *dynamic*
  blocks (code tables built per block, ~63 ms/MB) are budgeted: 64, then one per 128 bytes of output. Checked
  against 357 streams (zlib levels and strategies, sync/full flushes every 512 B and 4 KiB, /usr/share/doc's .gz).
* **A13. The zip overlap check used the directory's lengths (MED).** Spans were computed with the central
  directory's name length, but `open` skips the *local* header's name and extra fields: a long local extra field
  moved an entry's data onto another's, unseen. Fixed: spans come from the local header (`local_skip`, shared with
  `open`).
* **A14. Data after a gzip stream was ignored (LOW).** A second member (`cat a.gz b.gz`) or trailing bytes were
  silently dropped, so the archive read differed from `gzip -d`'s. Fixed: members are read in turn (CRC and length
  checked each, the limit shared), zero padding is accepted, anything else is refused.
