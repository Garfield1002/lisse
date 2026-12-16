# Composition: resources, handles, nested providers, authority, contracts, intrinsics

Status: specified 2026-12-11 for the user's "Lisse — Post-coreutils implementation specification" (sections §n
below are that document's). It answers the gaps the coreutils experiment found (coreutils/FINDINGS.md, "Lisse gaps"
G1–G15) by **extending** what exists: references stay `ref(type, id)`, interfaces stay ids and shapes, policies stay
`Request -> Decision`, the provider protocol stays JSON lines and byte frames (now version 1). Decisions taken
without the user are marked **(C*n*)** and listed in docs/dev/OPEN-QUESTIONS.md; findings this work did not resolve
are in docs/dev/COMPOSITION-REPORT.md, not silently decided here.

Layers are unchanged: the core gains `fail` (§7.1) and nothing else; everything else is the extension library and
hosting API (spec/extension.md), the protocol (docs/PROTOCOL.md) and the SDKs.

## 1. Resource model (§1)

### 1.1 Structured references

`ref(type, id)`: `id` is any **reference datum**: `Str`, `Bytes`, `Num`, `Bool`, `Null`, a `List` or record of
reference data, or another `Ref` (nesting). Functions, Extensions, types, handles and tagged values are refused
(fault `type`). Equality is structural, as for any data. Existing string ids are unchanged.

```lisse
ref("File", "/srv/a.tar")
ref("Var", bytes.from_list([0xff, 0x41]))                         // a non-UTF-8 name, exactly
ref("archive:Member", {archive: ref("archive:Archive", {of: ref("File", "/srv/a.tar")}), path: "docs/x.md"})
```

`Ref<I>` and the domain are unchanged. A type is named by its short name when unique, or qualified by its
provider's namespace (`archive:Member`): spec/extension.md §5.1; canonical references, chains (`locations`,
`resource.ancestors`) and conversions carry canonical names, and providers see their own types under short names. On the wire a reference is `{"$ref": {"type": T, "ref": W}}` where `W` is the
id in wire form (bytes as `{"$bytes": b64}`, nested references as `$ref`, records with `$` keys escaped). Encoded
values (spec/values.md) carry the id as data (`Bytes` ids are as encodable as Bytes are: not, today — **C1**: a
`Bytes` id is still a valid reference, it just can't cross a value envelope; the provider protocol carries it).

**Canonicalization is structural.** Before a type's canonicalizer sees an id, the host canonicalizes every reference
nested in it (depth first, each by its own type's provider: an unknown type or a refused nested reference refuses the
whole reference). Canonicalizers stay pure, cheap and refusing (spec/extension.md §5). Because they are pure, the
host may cache their answers (**C2**: the Python host keeps a bounded cache per runtime, cleared on `register`).

### 1.2 Location and identity

A reference names a **location** by default: what is there may change. A resource type may declare stronger
guarantees, as metadata the host reports and policies may read, never as a different reference kind:

| `identity` | meaning |
|---|---|
| `"location"` (default) | the id names a place; content and object at it may change |
| `"object"` | the id names one object for its lifetime (a process start time + pid, an inode generation) |
| `"content"` | the id determines the content (a git blob hash): the content never changes |

`resource.info(type)` (pure, from the domain snapshot) gives `{provider, identity, interfaces, hierarchical,
runtime, name, qualified}` or `none` for an unknown type. A content-addressed id that is a digest is still just data: a type that
claims `"content"` promises its provider verifies it.

### 1.3 Hierarchy

A resource type may declare a **parent** function: `parent(canonical id) -> Option<Ref>`, pure and cheap like a
canonicalizer (no I/O: it is a function of the id). The parent may be of another type (an archive member's root's
parent is the archive's source, a `File`). Locations so form a forest across providers.

* `resource.parent(r)`: `Extension<Option<Ref>>`, the canonical parent.
* `resource.ancestors(r)`: `Extension<List<Ref>>`, nearest first, at most 64 (deeper: the fault `limit`; a cycle:
  the fault `denied`, the reference is refused).
* `resource.within(r, root)`: `Extension<Bool>`, `r == root` or `root` is an ancestor (descendant test: swap them).

They decide nothing (naming isn't access) and run the provider's pure functions only.

**Policies see locations.** A request (spec/extension.md §3) gains `locations: List<List<Ref>>`: for each of
`resources`, in the same order, the chain `[resource, parent, grandparent, ...]`. The `auth` module gains:

* `auth.under(root)`: a predicate on requests: there is at least one resource and each one's chain contains `root`.
  The predicate to **allow** with.
* `auth.any_under(root)`: a predicate on requests: some resource's chain contains `root`. The predicate to **deny**
  with: a copy from `/secret/k` to `/tmp/k` is not `under(/secret)` (one of its resources is outside), but it is
  `any_under(/secret)`.
* `root` is compared with canonical locations as they are: write it in canonical form (a pure policy can't ask the
  provider to canonicalize it), so `ref("File", "/secret")`, not `"/secret/"`, for a provider whose canonical paths
  have no trailing slash. A root that isn't canonical matches nothing.
* `auth.beneath(root, d)`: a policy: `d` when `auth.under(root)` holds, `deny` otherwise (compose with `rules`).

So `auth.rules([[auth.any_under(ref("File", "/secret")), auth.deny], [_ => true, auth.allow]])` also denies every member
of an archive stored under `/secret`, whatever provider serves the member: no policy parses an id grammar.

### 1.4 Indirections

Canonicalization never follows an indirection (it can't: it is pure). A symbolic link, an HTTP redirect, an alias is
followed by the provider when an operation reaches it, and then the location actually accessed is a **secondary
access** (§4.4): the provider asks the host `allows(action, target, via: [the operation's target])` before touching
the target. Both must be allowed: the target named by the program (decided as the invocation), and the location
reached (decided as a secondary access, `request.secondary == true`, `request.via` the chain followed). A provider
that can't mediate an indirection refuses it (fault `denied` with its own message, or `failed`), as cu-fs did.

`std.resource:Indirect` (an interface, `{target: () => Extension<Option<Ref>>}`, action `entry.read`) lets a consumer
see where an indirection points without following it.

### 1.5 One implementation per type; explicit conversions

Interfaces keep exactly one implementation per (interface, resource type) (**E4**). A resource that is "two things"
(a file that is an archive) is **converted**, explicitly, to a reference of another type:

* A provider declares a conversion: `provider.conversion(to="Archive", source=I)`, where `I` is an **interface id**
  (or a resource type name): the conversion accepts any reference whose type implements `I`. The converted reference
  is `ref(to, {of: r})`; its default parent is `r` (§1.3).
* `resource.convert(r, to)`: `Extension<Ref>`. It finds the conversion to `to` whose `source` `r`'s type is or
  implements (none: `no_implementation`; several: `ambiguous` unless `rt.prefer("convert:" + to, type, provider)`),
  and canonicalizes `ref(to, {of: r})`. It decides nothing; the converted resource's operations are decided like
  any.
* `resource.conversions(r)`: `Extension<List<Str>>`, the types `r` converts to.

The converted resource's provider reaches the source **through the source's interfaces** (§3), never through the
source's provider directly: an archive provider opens `{of: r}` as `cu.content:Openable`, so an archive on an http
`Url`, in a git blob, a program's output or a newly installed provider's resource works the same, with no staging.
An interface may also be implemented for every type implementing another one (`implements_any`, spec/extension.md
§4.1): that is one implementation per type still, explicit ones taking precedence. Per-reference dispatch (FINDINGS
G1's proposal) is not adopted: a consumer that wants to descend into archives says
so (`walk(..., {via: e => ... resource.convert(e.ref, "archive:Archive")})`), naming a type, never an id grammar.

## 2. Runtime resources (§2)

A **reference** is data: serializable, comparable, granting nothing. A **handle** is host-managed: a live stream,
watch, state, promise, or a provider resource that exists only at run time (a job a program started, a staged
archive). The host tracks every handle in a **handle table**:

| property | values | changed by |
|---|---|---|
| owner | the context that made it (a provider context for resources made under provider authority) | `transfer` |
| lifetime | `"execution"` (default: ends with the execution that made it) or `"context"` (ends with `ctx.close()`) | `promote` |
| access | the owner, plus principals it was shared with | `share`, `unshare`, `transfer` |

Lifetime, ownership and access are independent fields; none of them is authorization. Every **use** of a handle is
still decided by policies, as before (each read, write, invocation on a runtime resource).

**Runtime resource types.** A provider declares `resource_type(name, runtime=True, release=f)`. A reference of a
runtime type is valid only while the handle table has it: the first time the defining provider returns one (in a
result, a stream item, a list entry) the host records it, owned by the current authority's context with lifetime
`execution`. Any later use (a target, a nested id, `allows`) by a context without access, or after its lifetime
ended, is refused exactly like an invalid reference (same wording as a denial: no oracle). When its lifetime ends the
host tells its provider (`release(id)`; protocol: `release`), which frees it. A runtime reference is still data: it
may be stored, encoded or sent; it is useless where the table doesn't grant it.

**Live handles** (streams, watches, state) join the table with lifetime `execution` as before. `handle.export(h)`
gives a reference `ref("std:Handle", n)` for a live handle (a promise can't be exported: `unsupported`), so it can be
shared and named across executions; `handle.import(r)` gives the live handle back to a context with access.

The `handle` module (standard namespace, all Extensions, each a decided invocation of a standard operation whose
`request.resources` is `[r]`):

| operation | action | rule besides the policy |
|---|---|---|
| `handle.promote(r, lifetime)` | `handle.promote` | the owner only; `"context"` only |
| `handle.share(r, principal)` | `handle.share` | the owner only |
| `handle.unshare(r, principal)` | `handle.share` | the owner only |
| `handle.transfer(r, principal)` | `handle.transfer` | the owner only; the old owner loses access (unless shared back); the lifetime becomes `"context"` of a context of the new owner (**C3**: the receiving principal's next context to import it) |
| `handle.release(r)` | `handle.release` | the owner only: ends it now |
| `handle.export(h)` / `handle.import(r)` | `handle.export` / `handle.import` | import: access |
| `handle.info(r)` | `handle.read` | access: `{owner, lifetime, shared: List<Str>, kind}` |

Contexts are made, ended and given authority by the host only: `rt.create_context(...)`, `ctx.close()` (ends its
context-lifetime handles; later executions with it are refused), `ctx.set_policy(...)`. Providers manage the state
behind their resources; the host manages lifecycle and accessibility.

## 3. Provider composition (§3)

A provider operation may, while it runs, use the host as any Lisse program does: **invoke** any operation, **resolve**
and **discover** interfaces, **convert** references, **read and write streams** and **watch** cells it was given or
obtained, **pipe** two streams natively. Every such call is an invocation of the same execution, decided by the
host (§4), with the calling invocation recorded as its provenance. The host remains the authority for dispatch and
authorization; how the bytes move (pipes, shared memory, a direct connection) is an optimization that must keep that.

The handler API (Python in process; the same calls over the protocol in docs/PROTOCOL.md, and in the Rust SDK):

```python
def clone(ctx, url, into):
    creds = ctx.invoke("vault.get", {"name": "git"}, authority="provider")   # §4: the provider's own grant
    d = ctx.resolve("cu.tree:Creatable", into)                              # the caller's authority
    w = ctx.invoke(d["child"]["operation"], dict(d["child"]["bind"], name="README"))
    ...
r = ctx.invoke("files.read", {"of": ref})            # a result: data, a Ref, Bytes, or a live stream / watch
rd = ctx.open_interface("cu.content:Openable", "open", ref)    # resolve + invoke, bound to ref
for chunk in ctx.read_all(rd): ...                   # ctx.read(h) -> item or END; ctx.write(h, x); ctx.close(h)
ctx.pipe(rd, wr)                                     # host-side copy: bytes never cross this provider
```

* **Streams and handles as arguments and results.** A stream, watch or exported handle passed to a provider (a
  stream dictionary `{read, close, handle}` or the handle itself) crosses as `{"$stream": n}` / `{"$watch": n}`, a
  host handle number visible to that provider for that execution only. A provider may return one it holds; the
  caller gets the live stream (no copy). Streams the provider makes are its own, as before.
* **Nested and reentrant calls.** A nested invocation may reach any provider, the caller's own included. A provider
  whose manifest says `"concurrent": true` is sent several requests at once (one thread per request in both SDKs)
  and serves a nested call to itself while its outer request waits. To a provider that is not concurrent the host
  sends one request at a time, and a call that would need a second one (reentrancy) is refused (`failed`: it would
  deadlock).
* **Cancellation.** Cancelling an invocation cancels every invocation nested under it (the host knows the tree:
  provenance) and every request they have outstanding; a provider may cancel its own nested call.
* **Promises, cells, watches** cross unchanged: a nested call that would wait runs as the outer request's wait; a
  provider returns a cell (`{"cell": c, "value": v}`, later `{"publish": c, "value": v}` messages) and the program
  gets a Watch; a provider given a watch observes it with `snapshot`/`next` callbacks.
* **Scheduling** is the provider's: the host imposes no order across concurrent requests beyond the protocol's.

The same composition in Lisse (a composite operation registered by a provider, spec/extension.md §4.2), in native code
(a handler using `ctx.invoke`) or in compiled Lisse must decide the same invocations with the same authority. The
conformance tests run the same composition both ways (§8).

## 4. Authorization (§4)

### 4.1 Authority modes

Every invocation is decided under one **authority**: a context (whose policy decides), the restrictions around the
use, elevation scopes, and a **provenance** (the chain of invocations that led to it). A nested invocation names its
mode:

| mode | `request.authority` | decided by |
|---|---|---|
| `"caller"` (default) | `"context"` | the calling invocation's authority unchanged: its context, restrictions and scopes |
| `{"restrict": grant}` | `"delegated"` | the caller's authority **and** the grant (a restriction: it can only remove) |
| `"provider"` | `"provider"` | the provider's own grant for the running operation (below) **only**: never the caller's |

A **grant** (restriction) is data, so a native provider can state it: `{actions?: [glob], resources?: [Ref], under?:
[Ref]}`: allowed when the action matches one of `actions` (if given), and every resource is one of `resources` (if
given) and lies under one of `under` (if given, §1.3). In Lisse, `extension.restrict(policy, m)` is the same mode
with any policy.

**Provider authority** is granted by the administrator, per provider operation:

```python
rt.grant("org.example.git", "clone", policy)     # policy: Lisse source, function or callable, as for a context
rt.revoke("org.example.git", "clone")
```

A provider process is trusted with the authority of every request it is serving at the moment (it names the
request each call is for: docs/PROTOCOL.md, "What the host can't check"); the modes below bound what one request
gives it, not what a provider that serves several principals at once may mix.

It makes a context with principal `"provider:<id>"` used **only** for invocations an invocation of that operation
explicitly makes with `authority: "provider"`, while that invocation runs. It is never propagated (a call the
provider makes with the caller's authority is decided for the caller; an operation the provider calls doesn't get
it) and never merged (its decisions don't consult the caller's policy, nor the caller's restrictions). A provider
operation with no grant asking for it is refused (`denied`). A provider may pass it on only explicitly: by invoking
with `"provider"` itself, or giving a handle it obtained with it. A Lisse composite reaches its provider's grant with
`extension.as_provider(m)`, **lexically**: a composite's source is evaluated with its own `extension.as_provider`,
bound to that operation, and usable only while an invocation of it runs. The library's `extension.as_provider`
(what any other code, a caller's callback included, refers to) has no grant and is refused, so a function a
caller gives a composite never reaches the composite's grant even though it runs inside it. For the same reason
`effects` shows a composite's invocation without its arguments (`{cmd: "std.frame", args: {}}`, dynamic): what it
runs holds the grant. And because `as_provider` leaves the caller's restrictions behind, a composite that has a grant
is itself decided by the restrictions around its call (never by the context's policy): inside a read-only
restriction (an experience's read) it runs only if declared `readonly` (spec/extension.md §4.2).

### 4.2 Provenance

Requests gain:

```
{..., authority: "context" | "delegated" | "provider",
      provenance: List<{provider: Str, operation: Str, principal: Str}>,   // outermost first; [] at top level
      secondary: Bool, via: List<Ref>}
```

Provenance is kept across nested calls, tasks (`async.spawn` inherits it), stream and watch uses (a stream obtained
by a nested call is re-decided under the authority it was obtained with, and the restrictions around each use).

### 4.3 Audit

`Runtime(audit=f)` (or `rt.audit = f`) is called with every decision: `{principal, operation, action, resources,
decision, authority, provenance, secondary, via, hypothetical}` (`hypothetical`: the policy was asked without an
invocation following, by `ux.availability`, spec/ux.md §3). Revocation (`ctx.set_policy`, `rt.revoke`) applies from the next
decision, including to handles already handed out, nested calls in flight, and streams moved between providers.
Each use of a live handle (a stream's read or write) is decided again **as its opening was**: the same authority
mode, the same provenance, the restrictions and scopes it was obtained under plus those around the use. A stream a
provider opened with its own authority is read with that authority, never with the reader's; every use appears in
the audit as the opening operation.
Transports and optimizations (pipes, batching, shared memory) must keep every decision and audit record.

### 4.4 Secondary accesses

An operation that touches a resource other than its declared targets (a walk's descendants, an http connection's
address, a git ancestor, an indirection's target, a converted resource's source) asks the host first:
`ctx.allows(action, ref, via=[...])`, under the authority of the running invocation (or `authority="provider"`).
The request has `secondary: true` and `via` (the targets it went through). Reaching a converted resource's source
through an interface (§1.5) is a nested invocation and is decided as one.

## 5. Interface contracts (§5)

An interface is `interfaces.interface(id, shape, laws = {})`: `laws` is a record of **laws**, each a Lisse function
`(d, sample) => Extension<Bool>` over a resolved dictionary `d` and test data `sample`: the existing contract
machinery, no new specification language. `interfaces.laws(I, r, sample)` runs every law against `r`'s
implementation and gives a list `[{law: Str, result: ok(Bool) | err(fault)}]` in the laws' order. Laws are
documentation that runs: the shared conformance suite (tests/test_composition.py, coreutils' matrix) runs them on
every implementation.

The standard content interfaces (`interfaces.Readable`, `Writable`, `Editable`):

| id | shape | laws |
|---|---|---|
| `std.content:Readable` | `{get: () => Extension<Str>}` | `stable`: two gets with no modification between give the same |
| `std.content:Writable` | `{set: {text: Str} => Extension<Null>}` | `accepts`: a set of `sample.text` succeeds |
| `std.content:Editable` | `{get, set}` | `read_back`: after a successful `set({text})`, `get()` gives `text`, absent intervening modifications; and `stable` |

**Editable is claimed, never inferred**: a type implementing both Readable and Writable is not Editable unless its
provider registers Editable (a program's stdin is Writable and its stdout Readable; reading back what was written
gives the program's output). The byte-stream equivalents of coreutils' catalogue follow the same pattern
(`cu.content:Editable`, coreutils/lib/interfaces.lis). The final standard catalogue is not decided here
(COMPOSITION-REPORT.md).

## 6. Production coreutils (§6)

`coreutils/utils` is a Rust provider (`cu-utils`, namespace `utils`) whose operations take **any** reference
(`{of: Ref}`) and reach it only through the host: `ctx.resolve` of the catalogue's interfaces, nested invocations
with the caller's authority, streams read through callbacks or piped by the host. It names no provider and no
resource type, so a provider installed later works with it unchanged (tested with a provider written after it). Its
results are typed (records, lists, `Known`), the same shapes as the Lisse consumers'. Algorithms run natively (line
splitting, regex, sha256/crc32, Myers diff); bulk copies are host pipes. `coreutils/lib/cu.lis` stays as the
reference implementation; the matrix runs both and compares results. `coreutils/bench.py` measures the native
utilities, the Lisse ones and the protocol's per-call cost (§8).

## 7. Language and executor capabilities (§7)

### 7.1 Raising faults

`fail(e)` (core library): `e` is a record `{code: Str, message?: Str}` (an `err` payload caught by `attempt` fits).
It raises a catchable fault with that code. Codes the host reserves for its own decisions and limits can't be
raised: `denied`, and the fatal codes (`cancelled`, `effects`, `internal`, `bad_core`); `fail` with one of them is the
fault `arg`. A fault raised by `fail` is marked: `attempt` gives `err({code, message, origin: "program"})`, and the
embedder sees `Fault.origin == "program"`. Host and language faults have no `origin` field, so a program can't make
its fault look like a host's decision. (A caught `denied` can't be re-raised as `denied`: re-run the operation, or
raise a code of the library's own.)

### 7.2 Intrinsics

Optional, typed, pure functions an **executor** provides (the Python and JavaScript runtimes, later compiled code),
in the standard namespace `intrinsic`:

* `intrinsic.names()`: the names this executor provides (sorted).
* `intrinsic.get(name)`: `some(f)` (`f` checked against its declared `Fn` type at each call) or `none`.
* `intrinsic.require(name)`: `f`, or the fault `unsupported`.
* `intrinsic.signature(name)`: `Option<Str>`, the declared type as source text.

Availability may differ between executors; a program discovers and falls back (`match intrinsic.get("digest.new")`).
Intrinsics are pure (no effect, no authority): purity, effects and authorization are unchanged. The catalogue (names
are stable; each is in Python, and in JavaScript where noted):

| name | type | |
|---|---|---|
| `digest.new` | `Fn<Str, Digest>` | `"sha256"`, `"sha1"`, `"crc32"`; another: fault `arg`. JS: crc32 always, sha* where the platform has them |
| `digest.update` | `Fn<Digest, Bytes, Digest>` | a new state (states are immutable values) |
| `digest.hex` | `Fn<Digest, Str>` | lower-case hex |
| `digest.bytes` | `Fn<Str, Bytes, Str>` | one shot: algorithm, data → hex |
| `regex.valid` | `Fn<Str, Result<Null, Str>>` | the pattern's syntax (below) |
| `regex.test` | `Fn<Str, Str, Bool>` | pattern, text: a match anywhere |
| `regex.find` | `Fn<Str, Str, Int, Option<{start: Int, end: Int, groups: List<Option<Str>>}>>` | leftmost-first match at or after a code point index |
| `glob.match` | `Fn<Str, Str, Bool>` | whole-string match: `*` `?` `[a-z]` `[!x]` `\` escapes |
| `bytes.split_lines` | `Fn<Bytes, {lines: List<Bytes>, rest: Bytes}>` | the complete lines (without `"\n"`) and what follows the last one |

Regular expressions are a **linear-time** dialect (a Pike VM: no backreferences, no lookaround), the same in every
executor: literals, `.`, classes `[...]` with ranges and negation, `\d \w \s \D \W \S`, escapes, `^ $`, groups `(...)`
and `(?:...)`, alternation, `* + ? {m} {m,} {m,n}` and their lazy forms. Positions are code points. Details: `^`
matches only at index 0 and `$` only at the end of the text (not at `start`, no multiline mode); `.` is anything but
`"\n"`; `\d \w \s` are ASCII; the escapes are `\n \t \r \f \v` and `\` before any character that is not an ASCII
letter or digit (`\b`, `\1`, `\u` are syntax errors); a `{` that does not start a quantifier is an error; repeat counts
are at most 1000, a compiled pattern at most 50000 instructions (and, times its slots, groups' and optional
repetitions' marks, at most 2^23) and group nesting at most 100; empty iterations
follow Python `re` (an iteration that matched nothing ends the repetition). `regex.find` with a negative start is the
fault `arg`, with a start past the end `none`. In `glob.match` an unclosed `[` is a literal and a reversed range
matches nothing. A `Digest` is an
opaque immutable value (no equality, not encodable). The shared conformance cases are in
`conformance/intrinsics.json`. The standard namespace `regex` (spec/text.md §2) runs the same engine on an extended
dialect (flags, named groups, `\b`, `\A`, `\z`); the intrinsics keep this one.

## 8. Validation (§8)

| what | where |
|---|---|
| structured and nested references, hierarchy, `auth.under`, conversions, indirection | tests/test_composition.py |
| handles: isolation, promote, share, transfer, release, runtime resource types | tests/test_composition.py |
| nested calls (in process and over the protocol), reentrancy, concurrency, cancellation, cells | tests/test_composition.py, tests/test_protocol_v1.py |
| authority modes, provenance, audit, unauthorized indirect access | tests/test_composition.py |
| `fail`, intrinsics | conformance/fail.json, conformance/intrinsics.json (both languages), tests/test_intrinsics.py |
| interface laws | tests/test_composition.py, the coreutils matrix |
| native × interpreted × mixed, unknown providers, performance | coreutils/tests/test_utils.py, coreutils/matrix.py, coreutils/bench.py |
| conversions and nested references between the real providers (fs, http, git, proc, nested archives), links as secondary accesses, jobs as runtime resources, sharing across contexts | coreutils/tests/test_archive.py, test_fs.py, test_proc.py, test_composition_real.py, `coreutils/matrix.py --compare` |
