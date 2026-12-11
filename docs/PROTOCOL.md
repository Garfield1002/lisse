# The provider protocol

Status: version 0 (2026-12-10; `cancel` added 2026-12-11, announced in the manifest). Implemented by `lisse/sdk.py` (host side: `ProcessProvider`; provider side:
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
longer than 1 GiB (`failed`, out of step).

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
                 "action": "content.read", "targets": ["of"], "domain": false, "doc": "A note's text."}],
 "resource_types": [{"name": "Note", "canonicalize": true, "interfaces": []}],
 "implements": [{"resource_type": "Note", "interface": "std.content:Readable", "operations": {"get": "read"}}]}
```

* `input`/`output` are **Lisse type source text**: Lisse contracts are authoritative, there is no second schema
  language. `kind` is `effect` (calls build Extensions) or `pure` (a pure function run during evaluation).
* `action` and `targets` are the authorization semantics: what policies see as `request.action`, and which
  arguments name the resources the operation acts on (Refs, canonicalized before any policy sees them).
* `write_frames: true` (optional): the provider reads binary writes as raw byte frames. Both SDKs set it.
* `cancel: true` (optional): the provider reads `{"cancel": n}` while it serves a request. Both SDKs set it; to a
  provider without it, the host sends no cancel (it waits for the answer, within `cancel_grace`).
* `domain: true` marks an operation that processes "what is available": it must touch only resources `allows`
  approves, never filter afterwards, and decline (an error) if it can't restrict itself.

Python and Rust providers produce the same manifest shape (`tests/test_providers.py` checks one operation's
description is identical).

## Limits of version 0

* One request at a time per provider (no multiplexing, see above). A synchronous `execute` can't cancel anything; a
  provider's pure functions are synchronous even under `execute_async`, and are refused (the fatal `internal`,
  "busy") rather than wait for a busy provider: a policy calling one can be stopped by another client's work.
* No version negotiation: the manifest's `version` is the provider's, recorded, not checked.
* A provider's callbacks about its own resource types are taken as canonical (it canonicalizes them itself).
* Remote providers on other machines: the protocol is transport-agnostic (lines and frames), but only pipes to a
  local process are implemented. Authority never crosses: the provider receives the principal's name, never a
  context.
