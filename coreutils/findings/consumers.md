# consumers: findings

The consumer side of the coreutils stress test: `lib/interfaces.lis` (the catalogue as interface values),
`lib/cu.lis` (the generic consumers), `lsh.py` (host + REPL), `matrix.py` (consumer × resource type), and their
tests (`tests/test_consumers.py`, `tests/test_matrix.py`, `tests/mock_provider.py`).

## The answer: how much horizontal composability Lisse gives for free

**A lot, for anything that fits the catalogue.** `cu.lis` is 249 lines (152 of code) and names no provider, namespace or
resource type. Against the six real providers it gives **116 free cells, 0 glue, 0 gaps, 0 failures, 88 n/a** in the
consumer × type matrix (FINDINGS.md, 12 types × 17 consumers; every content cell is checked against the sample's
actual content, not just "returned something"). Cross-provider calls (cp git → fs, cp fs → http PUT, diff a zip
member against an http URL, diff a process's stdout against an env var, grep over a commit's tree, one search over
every provider) are free too. Three things needed glue, all of the same kind: **a resource that is two things at
once** (an archive file is a File and a directory of Members; an archive on http is a Url and a directory).

What made it free:

- **`interfaces.resolve` + one record per operation.** A consumer resolves an interface for whatever reference it is
  handed and calls `d.open()`; it never knows who answers. Providers landed during the night and every consumer
  worked on them the first time it was tried (proc's Exec and Output, env's Var, http's Url, archive's Member,
  git's Entry/Commit, fs's File).
- **Optional interfaces are cheap to probe.** `resolve_opt` (an `attempt` around `resolve`) lets a consumer use the
  best a type offers: `cat` falls back from Openable to Readable (env's Var worked before it had Openable); `tail`
  uses `std.stream:Seekable` + `cu.entry:Stat` when both exist and reads only a window at the end (proc's Output,
  fs's File, http's Url via Range), and reads everything otherwise; `hash` uses the provider's digest (`Hashable`)
  where the bytes are, else computes Adler-32 in Lisse.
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
  fs, http implement it) and falls back to Adler-32 (sums mod 65521: arithmetic only) computed from the stream, at
  ~55 KB/s. Fine as "glue": the interface is the honest answer (hash where the bytes are). **Open** if a pure
  checksum matters (a `bytes.digest(b, alg)` native would be one line each side, but materializes; a streaming
  digest needs host state).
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
- **`kind` conflates "has content" and "has children"** (proc's finding 7): walk descends `kind == "dir"` only, so a
  Process (children, no content: `other`) gives a flat tree. Descending whatever resolves Listable would make fs's
  files and sockets errors. **Open (catalogue).**
- **Conventions a type can't check.** Actions (`*.read`), kinds, sorted children, fault codes (`not_found` vs fs's
  `invalid`, archive A8), Known sizes: interfaces fix shapes (now checked, C3), not meanings. The read-only policy
  fails closed on an unknown action, which is the right default. A request carries the provider's action and
  operation, never the interface it was called through, so "allow Openable everywhere" can't be written. **Open.**
- **Stat's record is open now** (`{kind, size, modified, name, ...}` in the shape): a provider may add fields
  (proc's pid) if its own output contract allows; generic consumers ignore them. (proc finding 6, catalogue half.)

## What was built

- `lib/interfaces.lis` — the catalogue as interface values (Readable, Openable, Writable, Stat, Listable,
  Removable, Stoppable, Searchable, plus **Hashable**, added here: `digest({algorithm})`, sha256 at least), the
  conventions (actions, kinds, chunks, faults), `all` for tables.
- `lib/cu.lis` — `cat head tail wc grep hash adler32 cp stat ls ls_long find tree grep_tree du rm diff search stop
  caps`, plus `open content fold_lines walk resolve_opt` for writing more.
- `lsh.py` — registers `target/debug/cu-*` (skips missing/broken, git needs `--arg git=REPO`), loads lib/, policies
  `allow-all`, `read-only`, `ask` (sudo per program, y/n), `ask-each` (y/n per distinct call); `-c`, stdin scripts,
  multi-line input, `let`/`<-` bindings, `:providers :caps :policy :help`, bounded `lisse.show`, Ctrl-C/EOF.
- `matrix.py` — fixtures (files, tar, zip, git repo, http.server with PUT, processes via proc), every consumer ×
  every declared type, classification free / glue / n/a / missing / fail / gap with content checks, cross-provider
  scenarios; `--write` puts it in FINDINGS.md between `<!-- matrix:start -->` markers.
- Tests: `tests/test_consumers.py` (33: each consumer, crossing providers, policies with access logs, lsh end to
  end, JS parity of cu.lis's pure parts), `tests/test_matrix.py` (6: mock matrix, content checks, writing, the real
  matrix with no fail/gap).
