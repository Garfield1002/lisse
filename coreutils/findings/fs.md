# Findings: the `fs` provider (cu-fs) and the provider SDK/protocol

Workstream: `coreutils/providers/fs` (binary `cu-fs`), `sdk/rust/**`, `lisse/sdk.py`, `docs/PROTOCOL.md`.
Tests: `coreutils/tests/test_fs.py` (36 tests, 10 of them for links: the real binary, driven from Lisse under real policies),
`tests/test_providers.py` (+9 tests for the SDK/protocol), `cargo test` in `sdk/rust` (8, run by the suite) and in
`cu-fs` (4: canonical paths, globs, SHA-256 vectors).

Status words: **fixed** (with a regression test that fails on the old code), **worked around** (cost), **open**.

## What cu-fs is

Resource type `File`: an absolute path, canonicalized **lexically and purely** (empty and `.` parts dropped, `..`
refused, no I/O). Every operation opens its path one component at a time from `/` with
`O_PATH|O_DIRECTORY|O_NOFOLLOW`, and reaches the last entry through its folder's descriptor
(`/proc/self/fd/N/name`), so what it touches is exactly the path the policy decided on, whatever is renamed or
swapped for a link meanwhile (tested: a folder replaced by a link to a denied folder between two calls is a
`conflict`, never followed). A symlink is an entry of its own: `stat`/`info`/`readlink`/`remove`/`rename` act on it;
reading, writing, listing or chmod-ing through it was refused until 2026-12-12; it is now followed as a decided
secondary access (see "Symbolic links as secondary accesses"). Regular files only are opened for reading (a fifo
or device is `invalid`, never opened: a fifo would block forever). No shell, no subprocess.

| interface | op | action |
|---|---|---|
| `std.content:Readable` | `get` (UTF-8, ≤ 16 MiB) | content.read |
| `cu.content:Openable` | `open` (64 KiB Bytes chunks, read on demand; a read error is a fault, never an early end) | content.read |
| `std.stream:Seekable` | `open_at({offset})` | content.read |
| `cu.content:Writable` | `create` (writer: temp file in the same folder, mode of the old file, fsync, rename on close; a folder or link there is a conflict) | content.write |
| `cu.entry:Stat` | `stat` (lstat; a folder's size is `unknown`) | entry.read |
| `cu.tree:Listable` | `list` (name order; links as `link`) | tree.read |
| `cu.entry:Removable` | `remove` (file, link itself, empty folder) | entry.remove |
| `cu.content:Hashable` | `hash` → digest (sha256) | content.read |
| `std.search:Searchable` | `search` (domain, under the roots given on the command line: names and literal text) | search |

Native ops: `info` (mode, links, inode, link target), `readlink`, `rename` (never replaces: `renameat2(NOREPLACE)`,
falling back like grovy), `mkdir`, `chmod` (0..0o1777, setuid/setgid refused, links refused), `ln` (symlink, never
replacing), `head`/`tail` (`lines?`, default 10; tail reads backwards from the end), `du`, `find` (glob `*`/`?`,
`max_depth?`), `grep` (literal, file or tree; binaries skipped and said). `du`/`find`/`grep` target their root (the
policy decides it) and ask the policy about **every descendant before touching it** (`tree.read` before listing a
folder, `entry.read`/`content.read` before counting/opening an entry); what was refused or not reached is returned
in `skipped` and `complete`, never dropped silently. Tests check, from the provider's own log, that denied files and
folders are never opened or listed, by targeted ops, walks and the domain search.

## The SDK and protocol: what I changed

1. **Rust writers** — fixed. The Rust SDK could only return readers; `"write"` was an unknown method. Added
   `Out::Writer(Box<dyn Sink>)` with `Sink { write, finish, abort }`: `finish` runs on close and **can fail** (the
   program sees the close fail); a failed write aborts the sink and makes the later close fail too, so half a
   result is never committed; writers still open at end of input are aborted. Example: `notes.create`.
   Tests: `sdk/rust` unit tests (writers, failed finish, failed write, abort, end of input) and
   `test_rust_writer_commits_on_close` / `test_rust_writer_failed_commit_is_the_close_fault`.
2. **A writer's failed close was swallowed by the host** — fixed. `_RemoteEnd.close` in `lisse/sdk.py` caught every
   fault, so a commit that failed (a rename refused, a full disk) read as success. Writers now raise; readers still
   don't (releasing a reader loses nothing). Test: `Writers.test_a_writers_failed_close_is_a_fault`.
3. **Fallible Rust readers** — fixed. `Out::Stream` takes an `Iterator<Item = Item>`: a read error (EIO mid-file)
   could only end the stream early, which reads as a complete file. Added `Out::Reader` over
   `Result<Item, EffectError>`; an error is that read's fault. Test: `a_failed_read_is_a_fault_not_an_end`.
4. **Binary writes as byte frames** — fixed. The host sent every written chunk as `{"$bytes": base64}` inside JSON.
   Provider→host already had raw frames; host→provider now does too (`{"method": "write", "bytes": k}` + k bytes),
   negotiated by `"write_frames": true` in the manifest (both SDKs set it; old providers still get base64).
   Measured: a 64 MiB fs→fs `stream.copy` went from **12 MB/s to ~230 MB/s**. Tests:
   `test_binary_writes_are_byte_frames` (a hand-written provider logs what arrived), `test_serve_reads_byte_frames_and_aborts`.
5. **`abort`** — fixed (protocol + both SDKs + `ProcessProvider` writers have `abort()`). The host core (not mine)
   now calls it for writers an execution leaves open (see 12).
6. **The host read the provider's output one byte per system call** — fixed. `Popen(bufsize=0)` and `readline()` on
   the raw pipe: a 4 MB answer took **5.2 s**, now 0.18 s; a 100-entry `allows_each` question cost 9 ms. Every
   process provider was paying this on every message. Test: `Transport.test_a_long_answer_isnt_read_a_byte_at_a_time`.
7. **`allows_each`** — fixed (new). One `allows` callback per resource is one pipe round trip (~100–180 µs, measured
   independent of the Rust build mode). A native `du` over 10,100 entries spent 2 s in callbacks (coreutils `du`:
   19 ms). Added `{"call", "method": "allows_each", "action", "type", "refs": [...]}` → `[Bool]` (anything else = all
   false, ≤ 100,000 ids), `Ctx::allows_each`. cu-fs asks once per listed folder. Native `du` of 10,100 entries:
   2052 ms → 350 ms. The notes example's search uses it, so the existing cross-language search test fails on the old
   host. Rust test: `allows_each_is_one_exchange_and_fails_closed`.
8. **`Ctx::allows` took `&mut self`** — fixed. A walk with two closures ("may I list", "may I open") couldn't share
   the context without `unsafe`/`RefCell` in provider code. Now `&self`. Also `Json::opt`, `as_i64`, `as_bool`,
   `Json::tagged` (for `Known`/`Option` results), `Provider::serve_io` (tests, other transports).
9. **An unsendable argument broke the provider for everyone** — fixed (coordinator's report, found by the archive
   workstream). `ProcessProvider` marked the connection out of step before `json.dumps` of the arguments; a stream
   or function passed to an `Any` argument raised there, nothing was sent, and every later request from every
   context failed. Now the message is encoded first; an unsendable value is a plain catchable `type` fault. Test:
   `Transport.test_an_unsendable_argument_is_a_fault_and_leaves_the_provider_usable`; the archive workstream's
   `expectedFailure` was flipped.
10. **`ProcessProvider(argv, env=...)`** — fixed. Every provider inherited the host's whole environment (proc/env
    workstream: a policy hiding `TOKEN` from `env.get` is bypassed by any provider that can run `printenv`). Test:
    `test_a_providers_environment_is_the_hosts_choice`. The default is still "inherit everything": a host has to
    know to pass `env`.
11. `ProcessProvider.close()` left the output pipe open (ResourceWarning) — fixed.
12. **Abandoned writers were committed** — fixed by the core (not by me: `lisse/hosting.py` now aborts open writers
    at an execution's end, using the `abort` from 5). Before, a program that failed between two writes, or a
    `stream.copy` whose source failed, ended with the host *closing* the writer, which a provider can't tell from a
    deliberate close: half a file replaced the old one (reproduced on cu-fs). `test_an_abandoned_writer_is_never_committed`
    (was an expectedFailure, now passes; the temporary file is removed too). Note: archive's
    `test_a_failed_copy_does_not_replace_a_staged_archive` passes for the same reason (its marker since removed).

All verified to fail on the old code (a `git worktree` of HEAD with the new tests copied in).

## What Lisse gave for free

- **Generic consumers work on real files with zero glue**: `cu.cat/head/tail/wc/hash/cp/ls/tree/find/du/diff/search`
  all ran on `File` the first time, under a real path policy, and the denied subtree stayed untouched (checked in
  the provider's log). `cu.cp` between cu-fs (Rust process) and an in-process Python provider of another resource
  type works in both directions, `cu.diff` across them too, and `cu.search` merges both providers' results
  (`test_across_providers_with_no_glue`).
- **Opt-in performance through interfaces**: because cu-fs implements `std.stream:Seekable`, the generic `cu.tail`
  seeks instead of reading the whole file (200k-line file: 5 ms generic vs 1 ms native). Because it implements
  `cu.content:Hashable`, `cu.hash` gives a real sha256 computed next to the bytes. No consumer change.
- **`stream.copy` is native host-side**: bulk bytes never become Lisse values; with frames, fs→fs copy runs at
  ~200 MB/s (`cu.cp` 183 MB/s) against ~1.5 GB/s for `shutil.copy`. The rest is one round trip per 64 KiB per side.
- **Policies are written once over canonical ids**: the canonicalizer + "refusals all look alike" meant I didn't have
  to design an oracle-free error scheme: an invalid path and a denied one read the same.
- **`ctx.allows` in any handler** made the "targeted root, restricted descendants" pattern (du/find/grep) possible
  without new machinery; the spec only names targeted *or* domain ops, but this third shape works and is the right
  one for walks (the spec could bless it).
- **Optional record fields** (`{lines?: Int}`) work through the protocol (`Json::opt`), so `head`/`find` keep
  grovy-like defaults while `Openable.open` keeps its exact interface shape.

## Native vs generic: each native op, and why

Measured on a debug build, same tree, same policy (`Cost` test and ad-hoc runs; 100 folders × 100 files):

| op | generic Lisse consumer could do it? | why native |
|---|---|---|
| `du` | yes (`cu.du`: walk Listable + stat each) | performance: 350 ms vs 6.1 s for 10,100 entries (one invocation per entry, each decided, vs one invocation and one `allows_each` per folder) |
| `find` | yes (`cu.find`) | performance: 56 ms vs 1.2 s; also globs (Lisse std has `contains`, no glob/regex) |
| `grep` (tree) | yes (`cu.grep_tree`) | performance: 1.0 s vs 13.1 s on 10,000 files (generic folds every chunk through the evaluator); binary sniffing |
| `hash` | **no** for a real digest: Lisse has no bitwise ops/digest primitive (the consumer workstream's `cu.hash` falls back to adler32) | missing capability + performance; exposed as `cu.content:Hashable` so the generic `cu.hash` picks it up |
| `head` | yes (`cu.head` stops early) | convenience only (Str result, one call) |
| `tail` | yes, and fast *because* of `Seekable` | convenience; the generic one is within 5× |
| `rename`, `mkdir`, `chmod`, `ln`, `readlink`, `info` | **no**: no catalogue interface (rename ≠ cp+rm: atomic, keeps inode/metadata, works on folders and links) | missing capability; they are fs-specific and stay native |
| `create` vs `cp` | the generic `cu.cp` *uses* `create` | the atomic temp+rename commit can only be the provider's |

So horizontal composability is real for anything reading/copying, and costs 5–20× in time on wide walks, because
each generic step is one decided invocation (and one process round trip). Batched decision (`allows_each`) is what
made the native walks cheap; there is no equivalent for a *generic* consumer (no "invoke stat on these 100 refs"
batch), see open item O4.

## What got in the way, or is missing (open)

- **O1. Paths with links can't be named.** *Resolved 2026-12-12 (see "Symbolic links as secondary accesses"
  below); the original finding is kept:* Canonicalizers must be pure (no I/O), so `File` can't resolve symlinks;
  to keep the policy's view equal to what is opened, cu-fs refuses any link on the way. Consequence: a path through
  a symlinked folder (macOS `/tmp`, `/var`, a `~/proj → /data/proj` link) is unusable, where grovy (`realpath`
  before the grants) follows it. Worked around in tests with `realpath`. A `fs.resolve({path: Str}) -> Ref<File>`
  effect (asking `allows(entry.read)` for each link it reads) would give it back; not built.
- **O2. Names that aren't UTF-8 are unrepresentable**: ref ids are `Str`. cu-fs refuses to list such a folder
  (fault `unrepresentable`) rather than leave the name out (which would make `du`/`rm -r` silently wrong). grovy
  shows them escaped with `raw_path`. Lisse would need byte-string ids (or an escaping convention in the
  canonicalizer, which then must be bijective).
- **O3. No watches across the protocol.** grovy's `files.list` is live (a poller invalidates `files:FOLDER`). Lisse
  has `Cell`/`watch`, but the protocol is strictly host-request/provider-answer: a provider process can't publish a
  value or push anything unasked. A remote provider can't implement any live view. Needs a `cell` result kind and
  unsolicited `publish` messages (and the host side in `lisse/sdk.py` to feed a `Cell`).
- **O4. No batching for generic consumers.** A generic walk makes one decided invocation per entry (`stat` of 10,000
  files = 10,000 policy decisions and 10,000 round trips). A `traverse` that a host could execute as one batched
  invocation per provider (or interface ops over lists of refs) would close most of the 5–20× gap.
- **O5. The cancel isn't watched.** The protocol has `cancel` now (docs/PROTOCOL.md, "Asynchronous executions and
  cancellation": `async.timeout` under `execute_async` sends it), but cu-fs never looks at `ctx.cancelled()`:
  `fs.grep /` runs to completion, and past the host's `cancel_grace` (5 s) the host stops cu-fs and every later fs
  call fails. What stops a walk early today: callbacks of a cancelled request are answered false (as they are once
  the host's `poll` cancels), so walks that ask stop reading at the next folder — at folder granularity, only for
  ops that ask. Open (provider: check the token in the walks).
- **O6. Action vocabulary is a convention.** The request carries `action`, not the interface. A generic read-only
  policy works only because the consumer workstream fixed a suffix convention (`*.read`, `search`); cu-fs adopted
  it (`content.read`, `entry.read`, `tree.read`, `content.write`, `entry.remove`, `entry.create`, `entry.write`,
  `entry.rename`). `rename` is one action over two resources; a policy can't say "may remove the source, may
  create the destination" separately.
- **O7. Path-prefix policies are hand-written.** `starts_with(x.ref, "/pub/")` must handle the `/` boundary
  (`/pub` vs `/pub2`) and the root itself; every provider's ids have their own hierarchy syntax (`/`, `!`, ...).
  `auth` has no "under" helper per resource type; a canonicalizer-provided `parent`/`contains` would let one
  helper serve all.
- **O8. Hard links defeat path policies** (inherent to path-based authorization, same in grovy): a file of a denied
  folder hard-linked into an allowed one is readable there. cu-fs doesn't create hard links (`ln` is symlink-only)
  so a program can't make one, but can read existing ones.
- **O9. Linux-only, by necessity of std.** Rust std has no `openat`/`renameat2`; cu-fs reaches entries through
  `/proc/self/fd/N/name` and declares `renameat2` by hand (one `extern "C"`), with Linux O_* constants per arch.
  Cost: ~40 lines and a Linux dependency, instead of a crate.
- **O10. A provider's environment defaults to everything** (10 above: `env=` exists now, but must be asked for).
- **O11. Process-wide limits.** One request at a time per provider: a long `grep` blocks every other use of `fs`
  (all contexts). A second `ProcessProvider` of the same binary would need another provider id.
- **O12. Searchable `title` is free text**: cu-fs gives the path, the mock provider the name; a merged `cu.search`
  shows inconsistent titles. Minor convention gap.
- **O13. Live handle outputs are `Any`.** `open`/`create` are declared `-> Any`; nothing distinguishes a reader
  from a writer from a value in the contract (spec §10 already lists it). A program learns at the first `read`.

## Safety notes (compared with grovy's files plugin)

Kept from grovy: O_NOFOLLOW everywhere, descriptor-relative operations after opening a folder, lstat-then-open with
dev/inode check, regular files only, temp file + fsync + rename (keeping the old mode), rename never replacing
(renameat2, hard-link fallback for files, check-then-rename for folders), link removal never touching the target,
no silent truncation of listings (fault past 100,000 entries) or walks (`skipped`/`complete`).
Stricter than grovy: no link is ever followed (grovy follows one given as the path itself); `create` refuses to
replace a link (grovy's `if_absent=false` replaces it); `chmod` refuses setuid/setgid.
Not ported: grovy's protected folders (home, its own state: here the policy's job), mount-point detection for
recursive remove (no recursive remove native: the generic `cu.rm` does it through Removable, with no atomicity and
no mount awareness), watchable listings (O3), paging (`limit/after`).

## Review round (adversarial review, 2026-12-11)

Each fixed with a regression test (class `ReviewRound` in tests/test_fs.py) that fails on the old code (verified on a
copy of HEAD with the new tests in).

| what was found | fix | test |
|---|---|---|
| MED: `fs.grep` on a folder (action content.read) listed it without tree.read, and named refused files in `skipped`: with tree.read denied everywhere, grep still revealed `salary-2027-layoffs.txt` | grep on a folder also needs tree.read on it (else fault `denied`, before anything is listed), as du and find need it (their target's action). The rule, the same for du, find and grep: a refused entry is named in `skipped` only when its folder may be listed (the walk only lists folders the context may list), so `skipped` never shows a name `list` wouldn't | `test_grep_in_a_folder_needs_tree_read_on_it` |
| MED/LOW: grep/search read each line whole (`read_until`, no cap): a sparse 1 GiB newline-free file held 1 GB | A line is kept up to 64 KiB, the rest read and dropped (a match past that is missed; said in `skipped`: "lines over 64 KiB: only their start searched"); `fs.search` reads at most the first 8 MiB of each file | `test_grep_keeps_a_line_bounded` (peak RSS < 64 MB on a 256 MiB sparse line), `test_search_reads_a_bounded_start_of_each_file` |
| LOW: `fs.create` kept the replaced file's setuid/setgid bits (`mode & 0o7777`): new content inherited a setuid bit (chmod refuses to set one) | Mode masked with 0o1777 (sticky kept) | `test_create_drops_setuid_and_setgid` |

## Symbolic links as secondary accesses (2026-12-12, spec/composition.md §1.4, §4.4)

Resolves O1. When an operation's path meets a symbolic link (an intermediate component; the last one too for the
operations on content or children: get, open, open_at, create, list, hash, head, tail, du, find, grep, mkdir_in's
folder), cu-fs reads it, rewrites the path lexically (a relative target from the link's folder; `.`/empty dropped,
`..` drops the part before it, never above `/`), and asks `allows(<the operation's action>, File(new path), via:
[the named target, each link followed so far])` before touching anything there. Refused: fault `denied` ("a symbolic
link on it leads outside what is allowed"), nothing about the target. More than 40 links: fault `limit`. Entry
operations (stat, info, readlink, remove, rename, chmod, ln, mkdir) act on a last component that is a link. The
decided path is then opened one component at a time with O_NOFOLLOW as before: a link swapped in after the decisions
is a `conflict`. Walks (list, du, find, grep, search) list links as entries, never followed. `list`/`find`/`grep`
through a link name the entries where they are (the resolved path), so later uses are decided on the real location.

`File` now declares a parent (its folder: pure, lexical), so policies can use `auth.under(ref("File", "/x"))`, which
covers a link's target like any path (the tests' policy).

Choices to review:
- **Each hop is asked, not only the final path.** A chain `pub/a -> /secret/b -> /pub/c` is refused at the hop into
  /secret: reading the link /secret/b is touching /secret, and resolving the chain before asking would let a program
  probe what exists there (`not_found` vs `denied`). The final hop's request is the one the task describes (resolved
  path, via = named target + every link). Cost: one `allows` per link.
- **A link swapped in while links are being followed is one more hop.** Resolution re-walks after each decision; a
  link appearing there is followed only after its own decision (test_a_link_swapped_in_while_links_are_followed_is_
  asked_about: denied). One swapped in after resolution ends is a `conflict` (test_a_link_swapped_in_after_the_check_
  is_never_followed). Never followed unchecked either way.
- **Lexical `..`** differs from the kernel when the target is `a/../b` with `a` itself a link (the kernel follows `a`
  first). The path decided is the path opened, so this is a fidelity difference, never an unchecked access.
- `fs.search`'s roots (the provider's command line) are not followed (an administrator's configuration).
- Paths deeper than 64 components can no longer be decided under any policy (the host's location chain stops at 64:
  fault `limit` → deny). Not reachable before only because File had no parent.

Cost (test_native_and_generic_agree, CU_FS_TIMES=1, 300 files): native `du` 34 ms without the parent function, 178 ms
with it. The host computes each decision's location chain by calling the provider's `parent` once per ancestor and
caches whole chains by their first element only, so every entry of a folder walks all its ancestors again over the
pipe. Reusing a cached parent chain in `_chain_g` (lisse/hosting.py) would make it one call per entry; not changed
here (host). Generic consumers barely move (grep 1.8 s → 1.9 s).

Bug fixed on the way (lisse/sdk.py, regression test `test_a_parent_asked_during_a_callback_keeps_the_request_being_served`
in tests/test_protocol_v1.py): with a protocol-1 provider that isn't concurrent, a `parent`/`canonicalize` exchange made
while answering the provider's callback (a policy reading `locations`) took the request slot and cleared it, so the
provider's next callback in the same request was answered "no such request" and read as a refusal. A pure exchange
no longer takes the slot.

