# The provider protocol

Status: version 1, current in Lisse 0.1.0 (version 0: 2026-12-10, `cancel` added 2026-12-11, announced in the
manifest; version 1, [below](#version-1-2026-12-11-composition), extends it and still accepts version-0 providers). Implemented by `lisse/sdk.py` (host side: `ProcessProvider`; provider side:
`serve`) and `sdk/rust` (a std-only Rust crate). A provider in another process, in any language, exposes operations
to a Lisse host without implementing a Lisse interpreter: the host parses and checks the Lisse contracts the
provider declares, decides authorization, and only then forwards an invocation.

## Transport

The host starts the provider (`ProcessProvider(argv)`: an argument array, never a shell line) and talks to it on
its stdin/stdout: **one JSON object per line** (UTF-8), and **raw byte frames** for bulk data, each announced by a
JSON line giving its length. The provider's stderr is its own (the host passes it through or to a file). Its environment is the host's unless `ProcessProvider(argv, env={...})` chooses it (a provider that runs programs or reads variables otherwise sees every secret of the host's environment). One
request is outstanding at a time; while serving it, the provider may **call back** the host (`allows`), and the
host answers before anything else. The host may also send `{"cancel": n}` for the outstanding request at any time
(below): the provider must read its input while it serves a request to see it (both SDKs read on a thread of their
own). A line the provider can't read (not a JSON object, or nested deeper than it parses: the Rust SDK reads 512
levels, the host sends at most 500) is answered `{"id": null, "error": ...}`, never skipped: a host waiting for an
answer would otherwise wait forever (the host takes the id-null answer as the connection being out of step).

## Messages

Host to provider:

| message | meaning |
|---|---|
| `{"id": n, "method": "describe"}` | the manifest (below) |
| `{"id": n, "method": "invoke", "operation": NAME, "args": {...}, "principal": P}` | run an operation (already authorized; args checked against its input contract, target references canonical). Arguments with no JSON form (a stream or a function passed to `Any`) are refused by the host before anything is sent (fault `type`) |
| `{"id": n, "method": "canonicalize", "type": T, "ref": ID}` | the canonical id of a reference to one of the provider's resource types (an error refuses it) |
| `{"id": n, "method": "read" \| "write" \| "close", "stream": S [, "item": V]}` | use a stream the provider returned |
| `{"id": n, "method": "write", "stream": S, "bytes": k}` + k raw bytes | write binary data as a byte frame (only to a provider whose manifest has `"write_frames": true`; to others it is `"item": {"$bytes": base64}`) |
| `{"id": n, "method": "abort", "stream": S}` | abandon a writer: the provider discards what was written, never commits it (answered `null`, even for an unknown stream) |
| `{"reply": k, "result": V}` | the answer to the provider's call `k` |
| `{"cancel": n}` | give up request `n` (see Cancellation); not a request: it has no answer of its own. Sent only to a provider whose manifest has `"cancel": true` |

Provider to host:

| message | meaning |
|---|---|
| `{"id": n, "result": V}` | a JSON result (read against the operation's output contract) |
| `{"id": n, "error": {"code": C, "message": M}}` | the operation failed with fault `C` (catchable by `attempt` unless fatal; a provider can't raise Lisse's own fatal codes but `cancelled`) |
| `{"id": n, "stream": S, "direction": "reader" \| "writer"}` | the result is a live stream, `S` its provider-local number (default direction: reader) |
| `{"id": n, "item": V}` / `{"id": n, "end": true}` | a read's item / the end of the stream (end is not failure) |
| `{"id": n, "bytes": k}` + k raw bytes | a result or read item that is binary data |
| `{"call": k, "method": "allows", "action": A, "ref": {"type": T, "ref": ID}}` | may the current context do A on this resource? (domain operations restrict themselves with it) |
| `{"call": k, "method": "allows_each", "action": A, "type": T, "refs": [ID, ...]}` | `allows` for many resources of one type in one exchange (a walk asks for a folder's entries at once): answered with a list of Bools, one per id; anything else means all false. At most 100000 ids. |

Values cross as JSON. A resource reference is `{"$ref": {"type": T, "ref": ID}}`, binary data inside JSON is
`{"$bytes": base64}`, a tagged value `{"$tag": name, "value"?: V}`, and a record with any key starting with `$` is
escaped as `{"$record": {...}}` (so a record can never be read as a reference, bytes or a tag).

**Writers.** A writer's `close` is its commit (a file renamed in place, a request sent) and **can fail**: the
provider answers it with an error, which is the program's fault for that close (`stream.copy` included). A failed
write leaves the writer failed: the provider discards what was written, and the later close fails again, so half a
result is never committed. `abort` is the other end of a writer: abandoned, never committed; a provider also aborts
every writer still open when its input ends. The Python host aborts the writers an execution leaves open (a program
that failed between two writes, a `stream.copy` whose source failed), so they are never committed. A `stream.copy`
that read its source to the end closes both ends whatever either close does (a source whose close fails still has
its writer closed, the close sent and awaited); a writer whose close couldn't run (it would wait, under the
synchronous `execute`; the copy was cancelled before it) is aborted, never left looking closed. An in-process writer
whose `abort` is itself asynchronous is aborted under `execute_async` as a task of its own, awaited by the end of
the execution; under the synchronous `execute` such an abort can't run (no event loop), so that writer is left
neither committed nor aborted: an in-process provider with asynchronous writers needs `execute_async`.

While the host answers any provider's callback, requests to every process provider from that thread are refused
(fault `failed`; for a pure function the fatal `internal`, as for a busy provider (below), so the refusal is never a
value a policy branches on: it stops the execution): a policy can't call a provider mid-callback, which would deadlock (the protocol is not reentrant,
and two providers waiting on each other would never finish). A callback is always answered, even when answering
fails (a cancelled policy: the answer is false, later callbacks of the request are refused, and the failure is
raised when the request ends), so the provider never takes the next request for its reply. A connection that
breaks off mid-exchange is out of step: every later request to it fails. A provider's code that crashes (a Rust
panic, a Python exception, a Python answer with no JSON form such as a set) fails that request (`failed`; a stream
involved is dropped, a writer aborted: a reader whose read failed, or whose item has no JSON form, is closed and
later requests on it fail `closed`), never the provider: it serves every context. The Rust SDK catches a panic
in a handler, a canonicalizer, a stream's read/write/finish/abort and a stream's `Drop`; a provider built with
`panic = "abort"` can't catch any, and isn't covered (a panic ends it, and the connection with it). The host reads a byte frame in pieces as it arrives and refuses one announced
longer than 1 GiB, and a message line longer than 64 MiB (`failed`, out of step): large data travels in byte
frames.

## Asynchronous executions and cancellation

Under `execute_async` the Python host runs a provider's exchanges on a worker thread of its own, one at a time and in
the order they were asked, so the event loop, its timers and the execution's other tasks keep going while a provider
works: `async.timeout(slow_call, 0.5)` returns after 0.5 s, and two providers work at once. A callback (`allows`,
`allows_each`) is answered by the context's policies on the event loop's thread (policies and the Lisse machine
never run on two threads at once), and the rule above still holds: while a callback is answered, no provider can be
called. Invocations, stream reads/writes/closes and the canonicalization of an invocation's targets run this way.
The synchronous `execute` is unchanged.

**A pure function never waits.** It runs during evaluation, which can't be suspended, so it stays synchronous, on the
event loop's thread. Under `execute_async` it runs only if its provider is free: while the provider has a request
running or queued (this execution's, another one's, another thread's), the call is refused at once instead of
holding the event loop, its timers and the cancel of the very request it would wait for. The refusal is the
**fatal** `internal` ("busy"): `attempt` doesn't catch it, and in a policy it stops the execution (a fatal fault in a
policy is never a decision), so it can only end the execution, never be a value a program or a policy branches on.
Whether it happens depends on other executions, so as a value it would let one client steer another's program, or
bypass a policy written to fail open (`attempt(() => p.listed(x)) == ok(true)` reading a refusal as "not listed").
The same holds for a canonicalization asked synchronously (`EffectContext.allows` about another provider's resource
type, from an in-process provider's handler): it can't be done, so the answer is false (fail closed). (An
invocation's targets and `interfaces.discover`'s are canonicalized asynchronously: they wait their turn.) A pure
function of a free provider still runs on the event loop: keep it quick. (The busy state is checked before the
answer reaches the waiting task: right after a call to a provider returns, its pure functions run.)

**A policy should not call a process provider's pure function.** Under `execute_async`, any other execution (another
client's) keeping that provider busy makes the call refused, and so stops the execution the policy decides for: a
cross-client availability limit (fail closed: never an allow). A policy's facts belong in the policy, or in an
in-process provider's pure function.

The end of an execution releases its streams (a reader closed, a writer left open aborted) without waiting: from a
thread running an event loop, a release is always queued for the provider's worker, never run on the loop's thread
(a provider slow to abort would hold it).

When a task waiting for a request is cancelled (`async.timeout`, `async.race`, `task.cancel()`, the end of the
execution), the host:

* drops the request if it wasn't sent yet (it is never sent);
* otherwise sends `{"cancel": n}`. The provider should stop as soon as it can (`ctx.cancelled` in Python,
  `ctx.cancelled()` / `ctx.cancel_token()` in Rust; a token kept by a stream's iterator sees the cancel of a later
  read of that stream) and answer request `n` with anything: the SDKs answer an error `cancelled`. A cancel for any
  other id is ignored (it can cross the answer);
* reads the answer and discards it: callbacks of a cancelled request are answered false, a stream the answer made is
  released (a reader closed, a writer aborted), and a **stream used by a cancelled read, write or close is
  abandoned** (a reader closed, a writer aborted, never committed; later requests on it fail `closed`). A cancelled
  read may have consumed an item, so the stream can't be trusted afterwards: abandoning it means an item is never
  lost silently. (A cancelled close of a writer may already have committed: the program doesn't learn which.)

**Cancels are sent in order**, by one sender thread per provider (and the grace below is kept by one watchdog thread
per provider: two threads however many requests are cancelled, started at the first cancel, ended by `close`). A
cancel of a request answered meanwhile is skipped. The host may still write `{"cancel": n}` before request `n`'s own
line has been written (the cancel is decided as the request is sent), and a cancel may arrive after its request was
answered. So a provider keeps **the highest id cancelled** (`max`, never the last one received) and treats request `n`
as cancelled when that is `n`: a stale cancel never un-cancels the request being served, and a cancel read before its
request still applies to it. Both SDKs do this.

**A provider that ignores the cancel** (an old provider, a handler that doesn't look): the host waits for its answer
for `cancel_grace` seconds (`ProcessProvider(argv, cancel_grace=5.0)`; `None`: however long it takes). Past them it
stops the process (killed and reaped) and the connection is out of step: every later request fails `failed` ("was stopped"). It is not
restarted: a new process would have lost the provider's state (its streams, the jobs it runs) while references to
it are still held, so failing closed is the only answer that is never wrong. Meanwhile the connection is busy: later
requests to that provider wait behind the cancelled one (each can itself be bounded by a timeout).

**Requests are not multiplexed.** One request is outstanding per connection, and the others queue, so a `stop` from
one task still waits behind another task's read of the same program's output until that read returns: an item, the
end, or the read is cancelled (bound it with `async.timeout`, or poll with a `std.stream:Retained` tail that never
waits). Multiplexing (several outstanding ids, callbacks tagged with theirs) would need every provider to serve
requests concurrently: both SDKs and every provider's state would have to be thread-safe, for a case cancellation
and non-waiting reads mostly cover. Not done.

## Manifest

```json
{"id": "org.example.notes", "namespace": "notes", "version": "1.0",
 "operations": [{"name": "read", "kind": "effect", "input": "{of: Ref<Note>}", "output": "Str",
                 "action": "content.read", "targets": ["of"], "domain": false, "readonly": true,
                 "doc": "A note's text."}],
 "resource_types": [{"name": "Note", "canonicalize": true, "interfaces": []}],
 "implements": [{"resource_type": "Note", "interface": "std.content:Readable", "operations": {"get": "read"}}]}
```

* `input`/`output` are **Lisse type source text**: Lisse contracts are authoritative, there is no second schema
  language. Unions are written `A | B` (`{name: Str, parent: Str | Null}`); a field that may be absent is `b?: T`
  (spec/types.md §1). `kind` is `effect` (calls build Extensions) or `pure` (a pure function run during evaluation).
* `action` and `targets` are the authorization semantics: what policies see as `request.action`, and which
  arguments name the resources the operation acts on (Refs, canonicalized before any policy sees them).
* `write_frames: true` (optional): the provider reads binary writes as raw byte frames. Both SDKs set it.
* `cancel: true` (optional): the provider reads `{"cancel": n}` while it serves a request. Both SDKs set it; to a
  provider without it, the host sends no cancel (it waits for the answer, within `cancel_grace`).
* `domain: true` marks an operation that processes "what is available": it must touch only resources `allows`
  approves, never filter afterwards, and decline (an error) if it can't restrict itself.
* `readonly: true` (optional, default false) declares that the operation changes nothing: policies see
  `request.readonly`, and Lisse UX experiences read only such operations (spec/ux.md). Both SDKs emit it
  (`readonly=True` in Python, `.readonly()` in Rust).

Python and Rust providers produce the same manifest shape (`tests/test_providers.py` checks one operation's
description is identical).

### Composites and wildcard implementations (2026-12-15)

Two optional manifest fields, present only when declared (a host that doesn't know them ignores them, and a
provider that doesn't send them is unchanged; no version bump):

```json
"composites": [{"name": "search", "source": "x => ...", "input": "{of: Ref<Note>, query: Str}",
                "output": "List<Ref<Note>>", "readonly": true, "action": "org.example.notes/search", "doc": ""}],
"implements_any": [{"source": "std.fs:Listable", "interface": "std.search:Searchable",
                    "operations": {"search": "search"}}]
```

* A **composite** is an operation written in Lisse that the **host** runs (spec/extension.md §4.2): `source` is
  Lisse text (or its canonical AST, as in a module envelope), evaluated in the host's environment, so it may call
  any provider's operations, this provider's included, and the runtime's modules. The provider is never sent its
  invocations; only the invocations it makes reach providers (each decided, with the composite in their
  provenance). `input`/`output` (Lisse type text or null), `readonly`, `action` and `doc` are optional; their
  meaning is the in-process declaration's. A name is a composite or an operation, never both. A malformed entry
  (no name, a source that is neither text nor a list) refuses the manifest; a source that doesn't evaluate, or names
  undeclared types, refuses the registration. `implements` may name composites.
* **`implements_any`** implements `interface` for every type whose domain includes `source` (spec/extension.md
  §4.1; explicit implementations take precedence).

Python: `Provider.composite(name, source, input=, output=, readonly=, action=, doc=)` and
`Provider.implements_any(source, interface, ops)`, served by `serve`. Rust: `p.composite(Composite::new(name,
source).input(..).output(..).readonly().action(..).doc(..))` and `p.implements_any(source, interface, &[...])`.

## Limits of version 0

* One request at a time per provider (no multiplexing, see above). A synchronous `execute` can't cancel anything; a
  provider's pure functions are synchronous even under `execute_async`, and are refused (the fatal `internal`,
  "busy") rather than wait for a busy provider: a policy calling one can be stopped by another client's work.
* No version negotiation: the manifest's `version` is the provider's, recorded, not checked.
* A provider's callbacks about its own resource types are taken as canonical (it canonicalizes them itself).
* Remote providers on other machines: the protocol is transport-agnostic (lines and frames), but only pipes to a
  local process are implemented. Authority never crosses: the provider receives the principal's name, never a
  context.

# Version 1 (2026-12-11): composition

Version 1 extends version 0; a version-0 provider still works unchanged (the host treats it as non-concurrent and
offers it none of the callbacks below, which it can't send anyway). spec/composition.md is the semantics; this is
the wire. A provider announces version 1 in its manifest:

```json
{"protocol": 1, "concurrent": true, "write_frames": true, "cancel": true, ...,
 "resource_types": [{"name": "Member", "canonicalize": true, "parent": true, "runtime": false,
                     "identity": "location"}],
 "conversions": [{"to": "Archive", "source": "cu.content:Openable"}]}
```

## Values

* A reference id is any wire value (spec/composition.md §1.1): `{"$ref": {"type": T, "ref": W}}`, `W` a string as
  before, or a number, boolean, null, list, object (escaped with `$record` if it has `$` keys), bytes
  (`{"$bytes": b64}`) or a nested `$ref`.
* `{"$stream": n}` / `{"$watch": n}`: a host handle (a live stream or watch) numbered `n` by the host, inside
  arguments, callback results and provider results. Usable by this provider, through callbacks, for the execution
  that gave it (any of its requests); anything else is refused (`closed`).

## Concurrency (`"concurrent": true`)

The host may send any number of requests before their answers; the provider answers each (by `id`) in any order,
and serves them concurrently (both SDKs: a thread per request). Every provider-to-host call carries `"in": id`, the
request it is made for; the host answers it with `{"reply": k, ...}` (call numbers `k` are unique per connection).
Cancels are per request: the provider keeps the **set** of cancelled ids it is serving (version 0's "highest id"
rule applies only to a non-concurrent provider). Streams a provider made are used by one request at a time (the host
never reads one stream twice at once). To a non-concurrent provider the host sends one request at a time, as in
version 0; a nested call that would need a second one (reentrancy) is refused (`failed`).

## Host to provider (new)

| message | meaning |
|---|---|
| `{"id": n, "method": "canonicalize", "type": T, "ref": W}` | as before; `W` any wire id, its nested references already canonical; the answer is the canonical wire id |
| `{"id": n, "method": "parent", "type": T, "ref": W}` | the canonical id's parent: a `$ref` or `null` (types with `"parent": true` only) |
| `{"id": n, "method": "release", "type": T, "ref": W}` | a runtime resource's lifetime ended (types with `"runtime": true`): free it. Answered `null` |
| `{"id": n, "method": "unwatch", "cell": c}` | the host no longer watches cell `c`: stop publishing it. Answered `null` |

`canonicalize` and `parent` are pure and cheap: a version-1 provider answers them **at any time**, even while it
serves another request and even when it isn't concurrent (both SDKs answer them on the thread that reads the input).
The host sends them without waiting for the provider's request slot, for instance to locate a resource while the
same provider's request waits for the answer to an `allows` call. So they are never refused as busy or reentrant.

## Provider to host (new)

Results: `{"id": n, "cell": c, "value": V}`: the result is a live value (a Watch for the program); later
`{"publish": c, "value": V}` (no id, any time, never answered) publishes a new value; `{"id": n, "result": {"$stream":
h}}` returns a host stream the provider was given (the caller gets that stream).

Calls (all `{"call": k, "in": n, "method": M, ...}`; `"authority"` is optional everywhere, default `"caller"`, else
`"provider"` or `{"restrict": {"actions": [glob], "resources": [ref], "under": [ref]}}`):

| method | fields | reply |
|---|---|---|
| `allows` | `action, ref, via?: [ref], authority?` | `{"result": Bool}` (as before; `via` makes it a secondary access) |
| `allows_each` | `action, type, refs, via?, authority?` | `{"result": [Bool]}` |
| `invoke` | `operation` (full name `ns.op`), `args`, `authority?` | `{"result": V}`, `{"bytes": k}` + frame, or `{"error": {code, message}}` |
| `resolve` | `interface, ref` | `{"result": {op: {"operation": full name, "bind": {arg: ref}}}}` (the operations bound to the reference; invoke them with `bind` merged into the arguments) |
| `discover` | `interface, args` | `{"result": [{op: full name}]}` |
| `convert` | `ref, to` | `{"result": $ref}` |
| `read` | `stream: h` | `{"item": V}`, `{"bytes": k}` + frame, or `{"end": true}` |
| `write` | `stream: h, item` (or `bytes: k` + frame) | `{"result": null}` |
| `close` / `abort` | `stream: h` | `{"result": null}` |
| `pipe` | `source: h, sink: h` | `{"result": count}` (host-side copy; bytes never cross this connection) |
| `snapshot` / `next` | `watch: h`, `after` (next) | `{"result": {"value": V, "revision": Int}}` |
| `cancel` | `target: k2` | none: the host gives up the provider's outstanding call `k2` if it can (an asynchronous execution: the reply is then an error `cancelled`); a call already being answered synchronously runs to its end and is answered normally, so a provider must accept either reply |

Every reply may be `{"reply": k, "error": {"code": C, "message": M}}` (a nested invocation's fault: the provider
decides what to do with it; it is not the request's failure unless the provider returns it). A provider's frames
after a call line (`write` with `bytes`) are read like the host's.

Every call is decided by the host as an invocation of the request's execution (spec/composition.md §4): the
request's authority (or the one the call names), with the request's invocation appended to the provenance.
Callbacks are answered only while their request (`in`) is outstanding; after its answer they are refused.

**What the host can't check.** The host attributes a call to the request its `in` names, and can't tell which
request a provider is "really" working on. So a provider holds the authority of **every request it is serving at
the moment**: a concurrent provider serving alice's and bob's requests at once may make a call `in` bob's while
working for alice, and it is decided as bob's. (Unguessable request ids wouldn't help: the provider is given them.)
The same holds for data: a provider sees every argument and result it is given, for anyone. A provider is trusted
with the requests it serves; to keep principals apart from a provider you don't trust that far, run one provider
process per principal (or per runtime with one context), or don't declare it concurrent (one request at a time, so
its calls can only be the running request's).

## Wire details the SDKs fix

Points the tables above leave open, as `sdk/rust` implements them (a host must accept them):

* **A provider's `cancel`** is `{"call": k, "in": n, "method": "cancel", "target": k2}`: `k` is a call number of
  its own (it is never answered), `target` the call to cancel.
* **References in a call's fields** are values, `{"$ref": {"type": T, "ref": W}}` (`via`, `resolve`'s and
  `convert`'s `ref`, a restriction's `resources` and `under`), but for `allows`' `ref`, the bare
  `{"type": T, "ref": W}` it was in version 0. The SDK reads either form in a reply.
* `allows_each`'s `refs` are wire ids (`W`), possibly structured.
* A host's reply with `bytes` (`invoke`, `read`) is followed by its frame, as a request's `write` is.
* `parent` of a type without a parent function, or `canonicalize` of an id a type's canonicalizer can't read (a
  structured id given to a string-only canonicalizer), is the error `arg`. `release` and `unwatch` are answered
  `null` whatever the id.
* A non-concurrent provider that receives a request while its request waits for a reply (reentrancy the host should
  have refused) answers it at once with the error `failed`, so neither side waits forever (`canonicalize` and
  `parent` excepted: they are answered at any time).
* A cell published before the request returning it is answered keeps the latest value and publishes it right after
  the answer. The `publish` lines of a cell stop once `unwatch` is answered; a cancelled request's cell never starts.
* A concurrent provider keeps a cancel of an id higher than any request it has read (it can arrive before its request)
  and ignores a cancel of an id it has already answered.

## Rust SDK

`sdk/rust` (std only) implements version 1; a provider written for version 0 compiles and behaves as before (its
manifest now says `"protocol": 1`, `"concurrent": false`, and its calls carry `"in"`, which a version-0 host ignores).

```rust
let mut p = Provider::new("org.example.shout", "shout", "1.0");
p.concurrent();                                                   // optional: a thread per request
p.resource(ResourceType::new("Member")                            // version-1 resource types
    .canonicalize(|id: &Json| canonical(id))                      // any wire id -> canonical id (None refuses)
    .parent(|id: &Json| parent_of(id))                            // pure: Option<Ref>
    .identity(Identity::Location));                               // .runtime(|id| free(id)) for runtime types
p.conversion("Archive", "cu.content:Openable");
p.effect_concurrent(Effect::new("open", "{of: Ref<Any>}", "Any").action("content.read").target("of"),
    |ctx, args| {
        let of = args.get("of")?.to_ref()?;
        let h = match ctx.open_interface("cu.content:Openable", "open", &of, Json::Null, &Authority::Caller)? {
            Item::Value(v) => HostStream::from_json(&v)?,
            Item::Bytes(_) => return Err(EffectError::new("type", "not a stream")),
        };
        Ok(Out::Source(Box::new(move |ctx: &Ctx| ctx.read(&h))))  // each read reads h during that read
    });
p.serve();
```

* **Values.** `Ref { rtype, id: Json }` (`Ref::new`, `Ref::str`, `to_json` for `$ref`, `wire` for the bare form,
  `Ref::from_json` reads both, `id_str`); `Json::reference_to(type, id)`, `Json::to_ref`, `Json::ref_wire_id`,
  `Json::bytes(&[u8])` / `as_bytes` (`{"$bytes"}`), `Json::record(map)` / `fields()` (`$record` escaping),
  `base64_encode` / `base64_decode`.
* **Manifest.** `Provider::concurrent()`, `resource(ResourceType)` (`canonicalize`, `parent`, `runtime(release)`,
  `identity(Identity::{Location, Object, Content})`), `conversion(to, source)`; `resource_type(name, canonicalize)`
  is the version-0 form (string ids only).
* **Calls** (`Ctx`, all blocking until the host replies; a reply's error is the `Err`): `allows(action, type, id)`,
  `allows_ref(action, &Ref, via: &[Ref], &Authority) -> bool`, `allows_each(action, type, &[String])`,
  `allows_each_ref(action, type, &[Json], via, &Authority) -> Vec<bool>`, `invoke(op, args, &Authority) ->
  Result<Item>` (a value, or a frame as `Item::Bytes`), `resolve(interface, &Ref) -> BTreeMap<String, Bound>`,
  `invoke_bound(&Bound, args, &Authority)` (bind merged in), `open_interface(interface, op, &Ref, args,
  &Authority)`, `discover(interface, args) -> Vec<BTreeMap<String, String>>`, `convert(&Ref, to) -> Ref`,
  `read(&HostStream) -> Option<Item>`, `write(&HostStream, Item)` (bytes as a frame), `close`, `abort`,
  `pipe(&source, &sink) -> i64`, `snapshot(&HostWatch)` / `next(&HostWatch, after) -> Revision {value, revision}`.
  `Ctx::call(method, fields, frame) -> Pending` is the low-level form: `Pending::wait`, `wait_timeout`, `cancel`
  (or `canceller()` for another thread). `Authority::{Caller, Provider, Restrict {actions, resources, under}}`.
* **Host handles.** `HostStream::from_json(&args["s"])` / `HostWatch::from_json`: plain numbers, usable through any
  later `Ctx` of the provider (the host decides). A handler returns one it was given as `Out::Value(h.to_json())`.
* **Results.** `Out::Value`, `Bytes`, `Stream`, `Reader`, `Writer` as before; `Out::Source(Box<dyn FnMut(&Ctx) ->
  Result<Option<Item>, EffectError>>)`: a reader given the context of each `read` request (it may call the host for
  that read); `Out::Cell(ctx.cell(), first)`: a `Cell` (`Send + Sync + Clone`) whose `publish(v)` sends
  `{"publish": c, "value": v}` from any thread and returns false once unwatched. `Sink::write_in` / `finish_in` give
  a writer the context of its `write` / `close` request (they default to `write` / `finish`).
* **Concurrency.** Without `concurrent()`, requests are served one at a time on the serving thread, with `FnMut`
  handlers and non-`Send` streams, exactly as in version 0 (cancels: the highest id), and every call above works.
  With it, one dispatcher thread reads the input, each request runs on a thread of its own, replies are routed to
  the waiting thread by call number, and cancels are a set of ids. Every operation must then be registered with
  `effect_concurrent` (`Fn + Send + Sync`; `serve` panics otherwise). A
  stream a handler returns need not be `Send`: it stays on the thread that made it, which serves its reads and
  writes one at a time until it ends (a thread per open stream). `Ctx` is `Send + Sync`.
* **`canonicalize` and `parent` at any time.** The thread that reads the input answers them as soon as they arrive,
  in both modes, whatever is being served. So canonicalizers and parent functions are `Send`:
  `ResourceType::canonicalize` / `parent` take `Fn + Send + Sync`, and the version-0 `resource_type(name,
  canonicalize)` now takes `FnMut(&str) -> Option<String> + Send` (run under a lock of its own). `release` runs where
  requests run.
* `serve_io(input, output)` takes a `Write + Send` output (every thread writes through one lock, a line and its
  frame together). A panic in a handler, a canonicalizer, a parent or release function, or a stream fails that
  request only.

`sdk/rust/examples/compose.rs` is a complete concurrent provider (an Openable opened through the host and read
lazily, a host-side `pipe`, a stream returned as is, a cell, a secondary access with `via`).
