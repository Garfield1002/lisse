# The provider protocol

Status: version 0 (2026-12-10). Implemented by `lisse/sdk.py` (host side: `ProcessProvider`; provider side:
`serve`) and `sdk/rust` (a std-only Rust crate). A provider in another process, in any language, exposes operations
to a Lisse host without implementing a Lisse interpreter: the host parses and checks the Lisse contracts the
provider declares, decides authorization, and only then forwards an invocation.

## Transport

The host starts the provider (`ProcessProvider(argv)`: an argument array, never a shell line) and talks to it on
its stdin/stdout: **one JSON object per line** (UTF-8), and **raw byte frames** for bulk data, each announced by a
JSON line giving its length. The provider's stderr is its own (the host passes it through or to a file). One
request is outstanding at a time; while serving it, the provider may **call back** the host (`allows`), and the
host answers before anything else.

## Messages

Host to provider:

| message | meaning |
|---|---|
| `{"id": n, "method": "describe"}` | the manifest (below) |
| `{"id": n, "method": "invoke", "operation": NAME, "args": {...}, "principal": P}` | run an operation (already authorized; args checked against its input contract, target references canonical) |
| `{"id": n, "method": "canonicalize", "type": T, "ref": ID}` | the canonical id of a reference to one of the provider's resource types (an error refuses it) |
| `{"id": n, "method": "read" \| "write" \| "close", "stream": S [, "item": V]}` | use a stream the provider returned |
| `{"reply": k, "result": V}` | the answer to the provider's call `k` |

Provider to host:

| message | meaning |
|---|---|
| `{"id": n, "result": V}` | a JSON result (read against the operation's output contract) |
| `{"id": n, "error": {"code": C, "message": M}}` | the operation failed with fault `C` (catchable by `attempt` unless fatal; a provider can't raise Lisse's own fatal codes but `cancelled`) |
| `{"id": n, "stream": S, "direction": "reader" \| "writer"}` | the result is a live stream, `S` its provider-local number (default direction: reader) |
| `{"id": n, "item": V}` / `{"id": n, "end": true}` | a read's item / the end of the stream (end is not failure) |
| `{"id": n, "bytes": k}` + k raw bytes | a result or read item that is binary data |
| `{"call": k, "method": "allows", "action": A, "ref": {"type": T, "ref": ID}}` | may the current context do A on this resource? (domain operations restrict themselves with it) |

Values cross as JSON. A resource reference is `{"$ref": {"type": T, "ref": ID}}`, binary data inside JSON is
`{"$bytes": base64}`, a tagged value `{"$tag": name, "value"?: V}`, and a record with any key starting with `$` is
escaped as `{"$record": {...}}` (so a record can never be read as a reference, bytes or a tag).

While the host answers any provider's callback, requests to every process provider from that thread are refused
(fault `failed`): a policy can't call a provider mid-callback, which would deadlock (the protocol is not reentrant,
and two providers waiting on each other would never finish). A callback is always answered, even when answering
fails (a cancelled policy: the answer is false, later callbacks of the request are refused, and the failure is
raised when the request ends), so the provider never takes the next request for its reply. A connection that
breaks off mid-exchange is out of step: every later request to it fails.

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
* `domain: true` marks an operation that processes "what is available": it must touch only resources `allows`
  approves, never filter afterwards, and decline (an error) if it can't restrict itself.

Python and Rust providers produce the same manifest shape (`tests/test_providers.py` checks one operation's
description is identical).

## Limits of version 0

* One request at a time per provider; `cancel` is not implemented (an execution's end closes its streams; a
  pending invocation runs to completion).
* No version negotiation: the manifest's `version` is the provider's, recorded, not checked.
* A provider's callbacks about its own resource types are taken as canonical (it canonicalizes them itself).
* Remote providers on other machines: the protocol is transport-agnostic (lines and frames), but only pipes to a
  local process are implemented. Authority never crosses: the provider receives the principal's name, never a
  context.
