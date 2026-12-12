# Composition: what was built, and what is left open

The post-coreutils specification (2026-12-11) asked for structured resources, host-managed runtime handles,
provider composition, authority modes, interface contracts, native coreutils, raising faults and intrinsics, and a
wider test matrix. The design is spec/composition.md; the wire is docs/PROTOCOL.md "Version 1". Decisions taken
without the user are C1–C10 in OPEN-QUESTIONS.md. This file lists what the specification asked to be **reported
rather than silently resolved**, and the findings the implementation raised.

## Not decided (reported, as asked)

### Approval UI
`sudo`/`approve` (E5) is unchanged: the host's `approve` hook sees what `effects()` knows statically. Composition
makes this weaker than it was: a provider's nested invocations aren't in `effects()` (they are decided at run time,
for the caller, with provenance), so an approval prompt can't list them. Options: providers declare the operations
they may invoke (a manifest field the prompt shows); or a prompt per nested ask at run time; or `ask` inside a
nested call is always `deny`. Today: a nested `ask` is decided like any other (`denied` outside an approved scope).
The audit records carry `provenance`, so a UI could show the chain; none exists.

### Authorization caching
Nothing caches a decision. C2 caches canonical forms and location chains (the providers' pure answers), per
runtime, cleared on `register`. A walk over n children still runs the policy n times (`allows_each` batches the
exchange, not the decision). Caching decisions needs an invalidation story (policy changes, revocation, `under`
over moving locations) that the specification left open.

### The standard interface catalogue
`std.content:Readable/Writable/Editable` (Str) exist with laws. Coreutils' byte-stream catalogue (`cu.content:*`,
`cu.tree:*`, `cu.entry:*`) is unchanged and not promoted to `std`. Open: which interfaces are standard, Str vs
Bytes variants (`Writable` means `set({text})` in std but `create() -> Writer` in cu), and whether `Editable` for
byte streams is needed.

## Findings the implementation raised

1. **Deadlock across two non-concurrent providers** (sync execution). A calls B with a nested invocation while B,
   in another execution, calls A: each waits for the other's request slot. The host refuses only the cases it can
   see (a reentrant call into a provider in the same chain, C7); cross-execution cycles between two
   non-concurrent providers can still wait on each other until cancelled. Asynchronous executions don't block a
   thread but still wait. Options: a global wait-for graph; or a timeout fault; or require `concurrent` for any
   provider that makes nested calls.
2. **A provider's cancel of its own call is advisory** in synchronous executions: the call already being answered
   runs to its end (PROTOCOL.md). Cancelling a nested invocation mid-flight would need the nested execution to be
   cancellable from another thread.
3. **Bytes in reference ids aren't value-encodable** (C1): such a reference can't be stored or sent in an encoded
   Lisse value, only across the protocol.
4. **Identity is metadata only.** `identity: "object" | "content"` is reported by `resource.info` but the host
   doesn't use it (no inode or hash checks): a provider declaring "object" identity is trusted to canonicalize to
   it. Stronger identity verification is open.
5. **Per-use decisions are not batched.** Every read of a stream is a full policy decision and an audit record (a
   1 MB file read through a nested open gives hundreds of records). That is what revocation per use costs;
   authorization caching (above) would be where to reduce it.
6. **Indirection depends on the provider.** The host mediates a secondary access only when the provider asks
   (`allows` with `via`); a provider that follows a symlink without asking isn't caught. (cu-fs, cu-archive and
   cu-proc now follow the model: see "Round 2" below.)
7. **Handle transfer to a principal with no context** (C3) waits for that principal's next context; there is no
   expiry.
8. **Provider authority grants are per operation** with no way to scope them to a caller (any caller of `git.clone`
   lends it the same authority). That is what "independent of the caller" means, but a grant per (operation,
   caller) may be wanted.
9. **JavaScript has no process providers**: composition works in process only (PORTABILITY.md).

## Validation and performance

Where each requirement is tested: spec/composition.md §8. Results on 2026-12-11 (local runs, 64-CPU shared machine):

* Python suite 529 tests OK; `node js/check.js` 840 cases OK (Python and JavaScript agree, intrinsics and `fail`
  included); Rust SDK 32 tests OK; coreutils suites OK (archive 36, consumers 57, env 13, fs 26, git 21, http 47,
  matrix 14, proc 35, utils 23).
* The matrix in three modes (`python3 coreutils/matrix.py --compare`): 215 of 220 cells in the same class
  interpreted, native (cu-utils) and mixed; the 5 others are `hash`, degraded in Lisse (no sha256) and free natively.
  Values compared on 106 cells: 103 agree, 0 differ, 3 not compared (the live process table).
* A provider written after cu-utils (coreutils/tests/notes_provider.py) works with it unchanged.
* Performance (coreutils/findings/bench.md, release builds, a loaded machine: ratios only): native consumers are
  28x (diff) to over 1000x (hash) faster than the interpreted ones; one provider-process call costs about 0.4-0.5 ms
  against 0.05 ms in process; each nested call from a native provider adds about 0.8 ms (two hops, a decision and
  an audit record); a host pipe copies at about 90 MB/s, no faster than `stream.copy` in Lisse, because every
  chunk crosses the Python host. A transport that doesn't route bytes through the host (shared memory, or fd
  passing with the decisions kept) is where copy speed would come from; per §6 nothing was optimized.

## Round 2 (2026-12-12): composition between the real native providers

Asked: rewrite the archive provider to explicit conversion, test conversions from fs, http, git, a program's
output and nested archives with the generic consumers unchanged, test indirect accesses, forged nested references,
reentrancy, handle lifetimes and sharing, integrate fs links and host-managed jobs, rerun the matrix and the
benchmarks. Not asked (and not done): the 21 missing interface implementations, transport speed.

### What changed

* **cu-archive** (coreutils/findings/archive.md, "Rewrite"): `Archive {of: r}` is a conversion from
  `cu.content:Openable`; `Member {archive, path}` is a structured reference whose location chain runs through the
  Archive to its source. The provider never opens a file, names no other provider or type, and reads the source
  through the host (`open_interface`) with the caller's authority on every request; it is concurrent, so an archive
  inside an archive is a reentrant call into itself. Staging, `decode_*`, `--files` and string member ids are gone.
* **cu-fs** follows symbolic links: each hop is a secondary access the host decides (`via`: the named target and
  the links followed), then the decided path is opened one component at a time without following (a link swapped in
  afterwards is refused, never followed unchecked). `File` declares its parent, so `auth.under(ref("File", dir))`
  now works for fs (it didn't: File had no hierarchy).
* **cu-proc**: `Exec` is a runtime resource (released, its process group stopped, when its lifetime ends);
  `Output` is `{exec: Ref<Exec>, stream}`, so the host's existing rule for runtime references nested in ids makes an
  output exactly as usable as its job: no rule of proc's own.
* **Results**: matrix 240 cells, 124 of 151 working without glue, 0 gaps, 0 failures; across providers 14 free, 8
  explicit conversions, **0 glue** (3 before); the three modes (interpreted, native, mixed) agree on every compared
  value (109). Tests: Python 530, JS 840 cases, coreutils 292 (archive 33, composition_real 8, consumers 57, env 13,
  fs 36, git 21, http 47, matrix 14, proc 40, utils 23), all passing.

### Design decisions taken in this round (reversible; none adds a rule to the host)

* **D1 No source cache in cu-archive.** A location's content may change and the provider has no validator (Openable
  is a sequential stream with no version or etag); a cache would also skip the per-request decision on the source.
  Cost: one full source read per request (`cu.du` of a 200-member archive: 1.2 s, against 5 ms for one `ls`).
* **D2 cu-fs asks at every link hop**, not only for the final path: resolving the whole chain first would read links
  inside refused folders, and `not_found` vs `denied` would reveal what exists there. The final request carries the
  whole chain in `via`.
* **D3 Jobs live for their execution unless promoted**, as the spec says for every runtime resource. Tests and the
  matrix promote explicitly. A released or unknown job is `denied` ("no such ... here"), not `not_found` (no oracle).
* **D4 cu-proc keeps `OWNER/N` ids** and its own counters; after `handle.transfer` the id still names the starter
  (only a policy written against the id would notice).
* **D5 An Archive's stat asks the source's own Stat** (nested call) for its name and time; without one it says an
  empty name and an unknown time.
* **D6 A walk descending into archives writes the converted reference** (`ref("Archive", {of: e.ref})`) because
  `via` is pure; `resource.convert` is an Extension. The matrix counts it as an explicit conversion, not glue: it
  names the conversion's form, shared by every converted type, not a provider's id grammar. If this is judged glue,
  the fix is in the consumer library (let `via` return an Extension), not in the providers.

### Architectural limitations (not bugs)

* **L1 Re-reading is the price of exact authorization without a cache.** Correct composition needs either a
  validator interface (versions, etags) or content identity on the source (a git blob: `identity: "content"`) for
  a provider to cache safely, and even then the source's decision must be asked each time (`allows`). Not designed.
* **L2 Ancestor chains cost one `parent` round trip per level per decision.** The host caches whole chains, not
  parents, so every entry of a walk re-walks its ancestors: native `du` over 300 fs files went from 34 ms to 178 ms
  when File gained a parent. Reusing cached chain prefixes in the host would fix it (implementation work, semantics
  unchanged).
* **L3 Paths deeper than 64 components are refused** under any policy (the host's chain limit, CHAIN_MAX).
* **L4 Sequential sources only.** Openable is a stream: a zip's central directory is at the end, so every access
  reads everything. Random access (an interface for reading at an offset) would let a zip be indexed cheaply.
* **L5 Lexical `..` vs the kernel**: a link target `a/../b` with `a` itself a link resolves lexically (what was
  decided is what is opened, so it is a fidelity difference, not an unchecked access).
* **L6 Non-UTF-8 member names** still have no reference (Str paths; Bytes ids can't cross a value envelope: C1).
* **L7 lsh runs one execution per line**, so a job started on one line is released before the next. Options (not
  chosen): an explicit helper that starts and promotes (`cu.spawn`), or a `:keep NAME` command; auto-promotion would
  change the model and was not done.

### Implementation bugs found in this round

* **Fixed** (lisse/sdk.py `_Mux.exchange`): a `parent`/`canonicalize` exchange made while answering a non-concurrent
  v1 provider's callback took and then cleared the request slot, so the provider's next callback in the same request
  got "no such request" (read as a refusal). Regression test in tests/test_protocol_v1.py.
* **Fixed** (lisse/hosting.py and js/lisse/hosting.js `_reauthorize`, found in round 1's integration): each use of a
  stream was re-decided without the authority and provenance it was opened with.
* **Not fixed** (coreutils/lsh.py): `:policy` makes a new context without closing the old one, so jobs promoted in
  the old context are unreachable until cu-proc exits (and never released by the host). Whether `:policy` should
  close, or transfer from, the old context is a REPL design choice.
