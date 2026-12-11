# consumers: findings

The consumer side of the coreutils stress test: `lib/interfaces.lis` (the catalogue as interface values),
`lib/cu.lis` (the generic consumers), `lsh.py` (host + REPL), `matrix.py` (consumer × resource type), and their
tests (`tests/test_consumers.py`, `tests/test_matrix.py`, `tests/mock_provider.py`).

## The answer: how much horizontal composability Lisse gives for free

**A lot, for anything that fits the catalogue, but less than the first headline said.** `cu.lis` names no provider,
namespace or resource type. The first matrix claimed 116 free cells, 0 glue, 0 gaps. A skeptical review (round 2,
below) showed that most of its checks couldn't fail: cp never read the destination back, diff only compared a thing
with itself, ls/tree/find passed on any list, du on anything (it wrapped its walk in `attempt`), rm/stop on `null`.
Some "free" cells were wrong (du of a URL measured an HTML index page; tree of a process didn't descend; hash
silently gave adler32 where sha256 was asked).

The rebuilt matrix checks every cell against the fixture's truth (bytes read back, the real children and sizes, the
thing gone or stopped afterwards, the expected search hit) and gives every non-free cell a reason that is itself
checked. Against the six real providers: **220 cells (20 consumers x 11 resource types; http's Address is left out:
not a resource). 76 are n/a. Of the 144 that make sense, 118 work with no glue (114 free, 4 free with a caveat),
5 are degraded (hash: no sha256 without the provider), 21 are missing in a provider, 0 gaps, 0 failures.** The
glue is in the cross-provider scenarios (3 of 20): a resource that is two things at once (an archive file is a File
and a folder of Members; an archive on http is a Url and a folder).

What made it free:

- **`interfaces.resolve` + one record per operation.** A consumer resolves an interface for whatever reference it is
  handed and calls `d.open()`; it never knows who answers. Providers landed during the night and every consumer
  worked on them the first time it was tried (proc's Exec and Output, env's Var, http's Url, archive's Member,
  git's Entry/Commit, fs's File).
- **Optional interfaces are cheap to probe.** `resolve_opt` (an `attempt` around `resolve`) lets a consumer use the
  best a type offers: `cat` falls back from Openable to Readable (env's Var worked before it had Openable); `tail`
  uses `std.stream:Seekable` + `cu.entry:Stat` when both exist and reads only a window at the end (proc's Output,
  fs's File, http's Url via Range), and reads everything otherwise; `hash` uses the provider's digest (`Hashable`)
  where the bytes are (and fails rather than give a weaker one: round 2).
- **Children carry references, not paths.** A Listable entry's `ref` may be any provider's: `walk` (tree, find,
  du, grep_tree, rm -r) crosses providers with no code for it (tested with a mount between two mock providers;
  an Exec lists its Outputs, a Commit its Entries).
- **`stream.copy` is native between two host streams**: `cu.cp` of 50 MB fs → fs takes 0.3 s (763 chunks; the bytes
  never become Lisse values). Policies still see every chunk.
- **Policies compose with all of it for free.** A read-only policy (`search` and `*.read` actions) refuses `cp`'s
  create and `rm` before anything is touched; a subtree the policy denies shows up as `[denied]` in `tree` and is
  never listed or opened (tested against the access log); `search` discovers only the providers the context may
  search.

Where generic stops: line-wise work runs in the evaluator (~200 KB/s, ~150 µs per line), anything that stays a stream
of chunks runs at native speed. Natives beat generic ~4× on bulk entry walks (`cu.du` of 59k files: 50 s; fs's
native `du`: 12 s). Hashing needs the provider. Regular expressions don't exist.

## Fixed in Lisse (each with a regression test that fails on the old code; Python and JS identical)

### C1. Bytes had no way to find or cut: line-wise consumers were impossible. Fixed

`Bytes` had `len`, `text`, `from_text`, `concat` only. A chunk can end in the middle of a line or of a UTF-8
sequence, so a consumer can't `bytes.text` a chunk (a cut character faults `arg`, a pure fault `attempt` can't catch)
and had no way to split at `"\n"`. Without this: no head, tail, wc, grep, diff on any Openable.

Fix (`lisse/hosting.py`, `js/lisse/hosting.js`): `bytes.slice(b, start, end)` (clamped), `bytes.find(b, needle,
start)` → `Option<Int>`, `bytes.to_list` / `bytes.from_list` (Ints 0–255), `bytes.text_lossy` (each invalid sequence,
maximal subpart, → U+FFFD: Python's `"replace"` and WHATWG's decoder agree, checked on surrogates and overlongs).
`"\n"` never occurs inside a UTF-8 sequence, so cutting lines at it gives whole characters: `fold_lines` in cu.lis
is ~20 lines. Tests: `tests/test_extension.py` `ByteAccess`, `tests/test_js_extension.py` `bytes_more`/`bytes_bad_*`.

### C2. No fold over a stream: every consumer wrote the read loop. Fixed

`stream` had `collect` (materializes) and `copy`. wc, grep, head and a hash need a fold that can stop early and
closes its input. Added `stream.fold(input, init, step)` (`step` gives `#more(acc)` or `#stop(acc)`) to
`lisse/std/stream.lis` (shared by both languages through `tools/js_std.py`). Tests: `StreamFold`,
`stream_fold`.

### C3. Interface shapes were decorative, and the std ones were wrong. Fixed

`interfaces.interface(id, shape)` carried a shape nobody checked: `resolve` used only the id. A provider that
implemented `cu.entry:Stat` with a `stat` returning a Str registered fine and broke `cu.du` far away with "an index is
an integer, got Str". Checking showed the std shapes themselves were wrong: `stream.Replayable` and `Retained` wrote a
no-argument operation as `Fn<[], R>`, which is a function of **one** argument (an empty tuple); `Fn([], R)` is the
no-argument one. Nothing had ever noticed.

Fix: `interfaces.resolve(I, r)` with an interface *value* checks the resolved dictionary against `I.shape(r.type)`
(`check(d, shape, "interfaces.resolve: ID for TYPE")`): a missing operation is a contract fault at once, and every
operation is wrapped by its `Fn` contract, so a wrong result fails at the call naming the interface and type:
`interfaces.resolve: cu.entry:Stat for Bad.stat: result (when the plan ran): expected {kind: Str, ...}, got Str`.
Resolving by id stays unchecked. The std shapes are corrected.

That exposed a second core bug: an `Fn` contract counted a host command's parameters as its input record's fields,
but a command is *called* with one record. `check(files.write, Fn<{of: Ref<File>, text: Str}, Any>)` was refused
("expected a function of 1 parameter, got one of 2"), so no shape could describe a two-field operation
(`Retained.tail({offset, follow})`). Fixed in `lisse/types.py` / `js/lisse/types.js` (`_call_params`: a command, even
partially bound, is one parameter, required while a field is). Tests:
`StreamInterfaces.test_resolving_an_interface_value_checks_its_shape`, `shape_*`/`command_arity*` in the JS
comparison. All six real providers pass the check (every matrix cell runs through it).

Limits: `discover` is unchecked (its dictionaries hold unbound operations, a different shape than resolve's), and a
command's arity always "fits", so a missing field fails at the call against the provider's input contract rather
than at resolve.

### C4. A failed copy committed half the data (found by http, F1; fixed here, the host is core)

When a `stream.copy` failed half-way (a cut download), or a program never closed a writer, the execution's end
*closed* every open handle, and for a writer close is commit: half a download became the file, half a PUT was sent as
complete. Fix (`lisse/hosting.py` `_end`, `js/lisse/hosting.js`, `Writer.abort()` default no-op in
`lisse/extension.py` / `js/lisse/extension.js`): a writer still open when its execution ends is **aborted**, never
closed; readers are closed as before. The protocol's `abort` (added by the fs workstream) is what a process
provider's writer gets. Tests: `UnfinishedWriters` (sync and async), `unfinished_writers` in the JS comparison; three
of http's `expectedFailure` tests now pass (`test_http`: unexpected successes; the http workstream can drop the
markers). This also let `cu.cp` create the destination *before* opening the source (a write the policy refuses no
longer opens the source, which for http is a download and for proc a process), since a source that then fails
leaves an aborted writer, not an empty file (`test_a_failed_copy_leaves_the_destination_alone`).

## Worked around (cost)

- **Lisse code can't raise a fault.** `resolve_opt` wants `no_implementation` → `none` but must not hide `ambiguous`;
  after `attempt` the only way to re-raise is to run `interfaces.resolve` again. Cost: one line and a re-resolve;
  but a library can never turn an `err` back into the fault it was, or fail with its own code ("not a directory").
  A `extension.fail({code, message})` (the host already has `async.fail` internally) would do. **Open.**
- **A module can't be named `interfaces`.** The std namespace always wins (spec/modules.md §3), so
  `lib/interfaces.lis` is loaded as `iface` by a loader mapping. Cost: a loader entry. Harmless; worth a sentence
  in the docs.
- **Approval (`sudo`) is blind for generic code.** lsh's `ask` policy runs each program in `extension.sudo` and asks
  once; the approval shows `effects(m)`, and every generic consumer starts with `interfaces.resolve`, so the user is
  asked "first: interfaces.resolve (and more, decided by results)" for a `cp` that writes. Correct (nothing is known
  before running) but useless for a decision. lsh also offers `ask-each` (a Python policy asking per call). **Open**
  (an approval could at least show the interfaces and references the program resolves, which are pure arguments).
- **Every stream read and write is a policy decision.** By design (revocation stops a stream at once); but a policy
  that *asks* the user per call asked 24 times for one `cp` (once per chunk, on `kv.create`). lsh memoizes answers
  per question per program. Cost: a dict in the host; a policy can't tell "open the writer" from "write chunk 7"
  (the request is the same). **Open** (a request field saying it's a stream use would let policies treat it).
- **Lines, words, numbers in hex.** No regex (`grep` is a literal substring; `words` replaces `\t\r\f` with spaces
  then splits), no number formatting (hex digits by `%` and `floor`). Each a few lines. **Open** (regex: a real gap
  for grep/find; fs's native grep and find are literal/glob for the same reason).
- **No bitwise operations: no real hash in Lisse.** SHA-256/CRC need xor, and, rotations; emulating them with
  arithmetic is impractical. `cu.hash` uses the provider's digest (`cu.content:Hashable`, added to the catalogue:
  fs, http implement it). Without it, `cu.hash` now fails (`no_implementation` naming Hashable) instead of falling
  back silently to Adler-32 (round 2, R3); Adler-32 (sums mod 65521: arithmetic only) is computed in Lisse only when
  asked for by name, at ~50 KB/s. 5 matrix cells are `degraded` because of this. **Open**: a streaming
  `bytes.digest` native (or bitwise operations) would make hashing generic over any Openable; see FINDINGS.md.
- **The interpreter's per-line cost.** `cu.wc` on 1 MB / 30k lines: 4.8 s; `grep` ~2× faster; `head` of a 1 MB
  single chunk 0.02 s after `fold_lines` was rewritten to cut lazily (it first cut every line of a chunk: 1.8 s).
  proc and http measured the same (~0.1–0.15 ms per line). **Open** (performance, not semantics).
- **`walk` is sequential.** `traverse` lists one directory after another: `cu.find` of 23.8k entries 6.6 s, `cu.du`
  of 59k files 50 s vs fs's native `du` 12 s. Natives are worth it for bulk walks; the generic one is the one that
  crosses providers. **Open** (no parallel traverse for Extensions short of `async.all`).
- **A REPL has to invent bindings.** A Lisse program is one expression; lsh adds `let x = e;` (bind a value) and
  `x <- e` (execute, bind the result) and passes them back as `values`. Cost: two regexes in lsh.
- **Ctrl-C during a call leaves a process provider out of step** (the protocol has no cancel): lsh restarts every
  provider. Bindings survive (they're values), handles don't.
- **`ProcessProvider(stderr=...)` needs a real file descriptor**: passing a `StringIO` failed every provider at
  start (`UnsupportedOperation: fileno`), which lsh first reported as "skipped". lsh now takes a separate
  `provider_stderr`. For the SDK owner (fs): accept any object with `write`, or say so in the error. **Open (SDK).**

## Found while composing: catalogue and convention issues

- **One type, one implementation per interface: "a file that is also a folder" needs glue.** fs's `File` is Listable
  as a directory; an archive file can't *also* list as a folder of Members (two providers implementing Listable for
  File is `ambiguous`; `prefer` picks one for the whole type, not per file). `walk` takes a `via` option: a function
  from an entry to `Option<Ref>`, a mount table (`e => if ends_with(e.name, ".tar") then some(ref("Member", e.ref.ref
  + "!")) else none`). It names Member and its id grammar: glue, local and explicit. The same for an archive on
  http: archive's staging (`cp` to `Member @x!`, then any consumer) or `archive.decode_open({data})` from Lisse.
  **Open** (Lisse has no per-reference dispatch; a provider could declare "these refs of type X are also Y").
- **`kind` conflated "has content" and "has children"** (proc's finding 7). **Fixed in round 2 (R2):** a list entry
  or stat record may say `container: Bool`.
- **Conventions a type can't check.** Actions (`*.read`), kinds, sorted children, fault codes (`not_found` vs fs's
  `invalid`, archive A8), Known sizes: interfaces fix shapes (now checked, C3), not meanings. The read-only policy
  fails closed on an unknown action, which is the right default. A request carries the provider's action and
  operation, never the interface it was called through, so "allow Openable everywhere" can't be written. **Open.**
- **Stat's record is open now** (`{kind, size, modified, name, ...}` in the shape): a provider may add fields
  (proc's pid) if its own output contract allows; generic consumers ignore them. (proc finding 6, catalogue half.)

## What was built

- `lib/interfaces.lis` — the catalogue as interface values (Readable, Openable, Writable, Stat, Listable,
  Removable, Stoppable, Searchable, plus **Hashable** and **Creatable**, added here), the conventions (actions,
  kinds and `container`, chunks, faults), `all` for tables.
- `lib/cu.lis` — `cat head tail follow wc grep hash adler32 cp cp_r stat ls ls_long find tree grep_tree du rm diff
  search stop caps`, plus `open content fold_lines walk is_container edits edits_of hunks diff_text resolve_opt` for writing more.
- `lsh.py` — registers `target/debug/cu-*` (skips missing/broken, git needs `--arg git=REPO`), loads lib/, policies
  `allow-all`, `read-only`, `ask` (sudo per program, y/n), `ask-each` (y/n per distinct call); `-c`, stdin scripts,
  multi-line input, `let`/`<-` bindings, `:providers :caps :policy :help`, bounded `lisse.show`, Ctrl-C/EOF.
- `matrix.py` — fixtures (files, tar, zip, git repo, http.server with PUT, processes via proc), every consumer ×
  every resource type, each cell checked against the fixture's truth and classified free / free* / glue / degraded /
  missing / n/a / gap / fail; every non-free cell's reason in `OVERRIDES` with a check that it holds; cross-provider
  scenarios; `--write` puts it in FINDINGS.md between `<!-- matrix:start -->` markers.
- Tests: `tests/test_consumers.py` (57: each consumer, crossing providers, policies with access logs, the reviews'
  regressions on mocks and on the real binaries, lsh end to end, JS parity of cu.lis's pure parts),
  `tests/test_matrix.py` (14: mock matrix, the classifier refusing wrong results and stale reasons, writing, the real
  matrix with no fail/gap).

## Review round 2 (a skeptical audit of the matrix, 2026-12-11)

The auditor's evidence: the matrix's checks, probes of each "free" cell, and timings. Each item below has a
regression test that fails on the code before it (checked: a worktree of 7695970 with the new test files copied in,
its binaries built there: 29 of the new tests fail or error, the others are behaviour-keeping).

### R1. The matrix overstated. Fixed

What: content was checked for cat/head/tail/wc/grep/hash only; cp returned "an int" (the destination was never read),
diff compared r with r, stat needed `"kind" in v`, ls/tree/find any list (empty passed), du `"bytes" in v` (always:
du wrapped its walk in `attempt`), rm/stop `null`, search one hit of the type. `search` was hard-coded n/a where the
provider had no Searchable on that type, though git's search returns Entries. Address (not a resource) padded the
denominator with 17 n/a.

Fix (`matrix.py`): every cell runs against a sample with known truth: the bytes of a cp destination read back (from
disk, from the http server's directory, through env, through `cat`'s stdout), diff against a copy with its first
line changed (the lines and one hunk checked), stat's kind/size/name, ls/tree/find/du against the fixture's real
children and sizes, rm and stop checked afterwards (the file gone, `not_found`, the job's status `exited` by TERM,
the pid gone or a zombie), search by the expected reference. Classes: free, free* (a caveat), glue, degraded,
missing, n/a, gap, fail. Every non-free cell is in `OVERRIDES` with a reason and a check of it (`lacks(...)`,
`faulted(code, text)`, "no size", "nothing under it is a file", "adler32 only"); a reason that stops holding, or a
missing interface without a reason, is `fail`. Non-resources (`NOT_RESOURCES`) are left out. Tests:
`test_matrix.Classify` (a wrong result, a destination not read back, a thing not gone, a stale or absent reason all
fail; on the old matrix those cells were free), `RealMatrix.test_the_auditors_cells`.

### R2. "Has children" was a kind. Fixed (catalogue + proc)

Decision: a list entry or stat record may carry `container: Bool`; without it a container is kind "dir"
(`cu.is_container`). Kind keeps saying what the content is. Walks (tree, find, du, grep_tree, rm -r, cp_r) descend
containers. Chosen over "descend whatever resolves Listable" because fs's File type is Listable for every file (one
type, one implementation): resolving says nothing about one reference. `interfaces.lis`'s Listable shape now allows
`container?` and extra fields.

proc (provider change): a Process's stat and its entries as a child (of a Process, of an Exec) say `container: true`
(kind stays "other"): `cu.tree(process)` is pstree. The process table's entries say `container: false`: the table
already lists every process once, and walking it would list each again under its parent (and list every process's
children: O(P²) reads of /proc). Tests: `test_a_container_that_isnt_a_dir_is_walked` (mock),
`RealProviders.test_a_process_tree_is_walked`.

### R3. hash silently degraded. Fixed

`cu.hash(r)` asked for sha256 and, without Hashable, returned `{algorithm: "adler32", ...}`; the matrix accepted any
algorithm. Decision: the consumer **requires** the algorithm asked for. sha256 (or anything but adler32) comes only
from the provider's Hashable (an unknown algorithm is the provider's `arg` fault); without Hashable, `cu.hash` fails
`no_implementation` naming `cu.content:Hashable` (re-resolving to raise it: Lisse code can't raise a fault).
`cu.hash(r, "adler32")` is computed in Lisse, always, also where the provider could hash. The matrix calls those cells
`degraded` and checks that adler32-on-request gives zlib's value. Tests: `test_hash_never_gives_a_weaker_digest_than_asked`,
`test_hash_where_the_bytes_are_or_in_lisse`, `test_expected_content_is_checked`.

### R4. du measured the wrong thing. Fixed

`du` walked inside `attempt` and, on any failure (no Listable, refused, not found), measured `r` itself: du of an
http "folder" URL gave the HTML index page's size, du of a process `{bytes: 0, files: 1, unknown: 1}`. Now du stats
`r` first (a fault if it can't), walks only a container, and counts containers it couldn't list as `unknown`. A URL
has no folders: `du × Url` is free* ("the one resource's size; a URL ending in / is a page"). `du × Process/Processes`
is n/a (no sizes; nothing under them is a file). Test: `test_du_is_honest`.

### R5. No recursive copy. Fixed (catalogue + fs + mock)

Nothing could make a child reference without knowing the destination's id grammar, nor make a folder. Added
`cu.tree:Creatable` (`interfaces.lis`): `child({of, name}) -> Ref` (the reference a child would have; nothing is
created) and `mkdir({of, name}) -> Ref`. fs implements it (`child`, `mkdir_in`; a name is one component: no `/`, not
`.`/`..`; `mkdir_in` is decided twice, `entry.create` on the folder (the request) and on the new folder's own path
(`ctx.allows`), so a path rule about the new folder still applies). `cu.cp_r(src, into, name?)` copies a file or a
container tree, across providers, using list entries for children (no stat each), skipping non-files (links,
processes: listed in `skipped`), and never re-copying a container it made (copying a tree into itself through a
mount ends). Archive staging doesn't implement Creatable: a staged archive is written whole, it can't take members
one by one (recorded as `missing`). Tests: `test_cp_r_copies_a_tree_across_providers`, `test_cp_r_into_itself_ends`,
`test_cp_r_under_read_only_creates_nothing`, `RealProviders.test_fs_creatable_and_cp_r`,
`test_mkdir_in_asks_about_the_new_folder_itself`; scenarios "cp -r a commit's tree / a tar's folder into an fs folder".

### R6. rm -r of a finished Exec failed. Fixed (proc)

An Exec's children are its Outputs (and its process while running); Output wasn't Removable, so `cu.rm(exec, true)`
failed on the first child. proc now implements Removable for Output (`out_remove`): only once its job has ended and
the output is closed; its bytes are freed, and opening, reading, stat-ing it is `not_found` after (a reader already
open gets `not_found` at its next read, never a short stream that looks complete); an Exec lists only the outputs
left. Chosen over "rm -r skips what isn't Removable", which would make rm -r report success while things remain.
Test: `RealProviders.test_rm_r_of_an_ended_job_and_its_outputs`, scenario "rm -r a finished exec".

### R7. grep searched binary bytes. Fixed

`grep_tree` over an fs folder holding archives grepped raw tar bytes. Now a content with a NUL byte is binary (what
grep calls it): `cu.grep` stops reading at the first chunk with a NUL and gives one entry
`{n: 0, text: "", binary: true}` instead of its lines; `grep_tree` passes it on with the ref, so a binary file is
said, not hidden. `fold_lines` gives each line `binary` (a NUL read so far, one native `bytes.find` per chunk). Tests:
`test_grep_says_binary`, `test_grep_tree_crosses_providers`, `RealProviders.test_grep_tree_says_which_files_are_binary`.

### R8. No tail -f. Fixed

proc's Output implements `std.stream:Retained`; nothing consumed it. `cu.follow(r, {from?: "end" | "start", lines?})`
reads a following `tail`, cuts lines across items, records `#gap`s (data dropped before it was read) instead of
skipping them, and ends when the stream ends or after `lines` lines. Tests: `test_follow` (a Retained mock with a gap),
`RealProviders.test_follow_a_running_program`.

### R9. diff was quadratic. Fixed

`lcs_rows` built the full LCS table: 1000 lines 30 s, 3000 lines 284 s (one change). Replaced by Myers' O(ND)
algorithm in linear space (the middle snake, recursively; common prefix and suffix cut first), in plain Lisse: each
round of furthest-reaching paths is a list built by `map`, so no mutable arrays are needed; diagonals are bounded to
the grid so off-grid paths never fake an overlap. `diff` now also gives `hunks` (unified-diff style, 3 lines of
context). The edit script is checked minimal against an LCS on 150 random pairs, and valid (both sides rebuilt).
Measured: see FINDINGS.md "Performance". Test: `test_diff_is_minimal_and_fast`; JS parity covers `edits`/`hunks`.

### R10. A hidden variable reached programs through cu-proc. Partly fixed (lsh); see F1 below

`ProcessProvider(argv, env=...)` exists now (fs.md 10). lsh starts cu-proc with only `SAFE_ENV` (PATH, HOME, LANG,
LANGUAGE, LC_ALL, LC_CTYPE, LC_MESSAGES, TERM, TZ, USER, LOGNAME, SHELL, TMPDIR) of the host's environment, so a
policy that hides a variable from `env.get` isn't bypassed by `proc.exec printenv`; a program that needs more passes
it in exec's `env`, where the policy sees it. cu-env still gets the whole environment (it serves it, under the
policy). `Session(provider_env=...)` overrides per provider. Test: `RealProviders.test_proc_children_get_a_restricted_environment`
(this only closed `printenv`: a program could still read the host's `/proc/PID/environ`, and cu-fs the host's or
cu-env's. The final review's F1 closes those as far as a host can; env.md "Final review" says what remains).

### Still open after round 2

- Catalogue cells marked `missing` (21): git and archive are read-only (cp to, rm, cp -r into), http has no DELETE
  and no Creatable, a commit's message isn't content, fs doesn't implement Retained (follow a growing file), proc
  doesn't search its jobs. Each is a provider's choice, not a Lisse limit.
- `cp to × Exec` writes stdin (proc finding 3): free*, the shape fits and the meaning doesn't.
- cp to / rm on a Var change cu-env's copy only (env finding 1): free*.

## Final review (adversarial, of the consumers and the matrix, 2026-12-11)

Each has a regression test that fails on the code before it (checked: a worktree of 232d4db with the new test files
copied in and its own binaries built: all 8 new tests fail there, as do the changed cp_r assertions).

### F1. (HIGH) The environment was still readable through /proc. Fixed as far as a host can

R10 gave cu-proc a restricted environment, but a program could read its grandparent's (the lsh host's)
`/proc/PID/environ`, and cu-fs the host's or cu-env's. Now lsh (`harden_process()`) and every provider
(`not_dumpable()`) call `prctl(PR_SET_DUMPABLE, 0)` at start, making their `/proc/PID/` files root-only, and only
cu-env is given the whole environment (`FULL_ENV`; the others get `SAFE_ENV`). Still open: programs cu-proc runs are
dumpable again (execve resets it) and can read each other's environment; a policy hiding variables must also deny fs
reads under `/proc`. Details, costs (no core dumps, no ptrace attach) and why lsh doesn't scrub its own `os.environ`:
env.md "Final review". Test: `RealProviders.test_no_environment_is_readable_through_proc`.

### F2. (MED) walk's max_depth cut silently. Fixed

A container at `max_depth` (default 64) was dropped with nothing said: tree/find/grep_tree under-reported and du
counted it `unknown: 0`. It now adds the same entry as a container that can't be listed, `{kind: "error", error:
"max_depth", ref, depth}`: tree shows `[max_depth]`, du counts it in `unknown`, find and grep_tree skip it as they skip
any error entry. Tests: `FinalReview.test_walk_says_where_max_depth_cut_it`, `test_du_counts_what_max_depth_cut_as_unknown`.

### F3. (MED) cp_r replaced files silently, faulted on folders, and left partial trees unreported. Fixed

Decision: `cu.cp_r(src, into, name?, opts?)` never replaces what exists unless `opts.overwrite`: an existing file or
folder (seen through the destination's Stat; no Stat, or a stat failing other than `not_found`, is "can't tell" and is
refused too) is an error entry, and the copy goes on; with `overwrite: true` a file is replaced and a folder is copied
into (merged), never a file by a folder or the reverse. Like `cp -r`, it carries on past what fails under src (a
child it can't read, a write refused) and reports each in `errors: [{ref (the source not copied, or not wholly),
code, message}]` next to `files`, `dirs`, `skipped`: a partial tree is always said. A fault remains only when the copy
can't start (src can't be stat'ed, `into` has no Creatable, the first write is refused: `test_cp_r_under_read_only`
still creates nothing). Limit: the existence check and the write aren't atomic (fs's `create` replaces). The matrix's
cp -r cells and scenarios now require `errors: []`. Tests: `FinalReview.test_cp_r_never_replaces_and_reports_what_it_couldnt_copy`,
`RealProviders.test_fs_creatable_and_cp_r` (exists, then overwrite merges).

### F4. (MED-LOW) Myers diff was far slower than the old LCS when the inputs share few lines. Fixed

All-different 1000 vs 1000 lines took 179 s (Myers runs D = 2000 rounds when nothing can be kept; the old LCS table
~30 s). Two shortcuts, as GNU diff has. (1) `edits_of` sets aside the lines with no equal on the other side (they can
only be removed or added; keys by `str` through the native `group_by`, after cutting the common prefix and suffix) and
diffs only the rest; the result stays minimal. All-different 1000: 0.3 s; changes that bring new lines (10% of 3000
lines): 0.8 s, from 36 s. (2) A cost cap: past `cost` rounds (default 64) of one middle-snake search, the range is cut
at the furthest point either direction reached, and the result says `minimal: false`; `{minimal: true}` has no
bound, `{cost: N}` sets it. That bounds the case shortcut 1 can't help: every line shared, but moved or drawn from
few distinct lines (10% of 3000 lines moved: 12 s capped, 32 s exact; the script found had the same length here).
`cu.edits` stays exact. Tests: `FinalReview.test_diff_of_inputs_sharing_few_lines_is_fast`,
`test_diff_past_its_cost_is_valid_and_says_so`; `test_diff_is_minimal_and_fast` still checks minimality on 150
random pairs.

### F5. (LOW) A missing final newline was a difference with no hunk. Fixed

`diff("a\nb\n", "a\nb")` said `same: false` and showed no changed line. Now, as diff -u: a last line without "\n"
differs from the same line with one (`- b`, `+ b`), and `\ No newline at end of file` follows any line that ends a
text without "\n", in `lines` and in the hunk (not counted in `a_len`/`b_len`); both without: one marker, no change.
The pure part is `cu.diff_text(x, y, opts?)`. The scenario "diff exec stdout vs env var" (printenv's newline vs the
bare value) now expects exactly that. Test: `FinalReview.test_diff_tells_a_missing_final_newline`.

### F6. (LOW) The matrix's diff check compared sorted lines and only the hunk's start. Fixed

`matrix.expected_diff` works the expected lines and the whole hunk (start, lengths, lines, markers) out in Python,
without cu.lis, and the cell compares them in order, plus `same: false` and `minimal: true`. Test:
`Classify.test_diff_is_checked_in_order_and_whole` (shuffled lines, a cut hunk, wrong lengths: each `fail`).

### F7. (LOW) "cp -r into × Url" claimed something it didn't check. Fixed

Still `missing`, reworded "files only: http could name children by joining URLs and PUT files (it is Writable), but
folders need WebDAV (MKCOL): plain HTTP has no mkdir", and the check now holds both halves: no Creatable, and
Writable.
