# Findings: the http provider (cu-http)

Workstream: `coreutils/providers/http` (binary `cu-http`), tests `coreutils/tests/test_http.py`. Reference: grovy's
`plugins/_http_client.py` (branch shell2), read only.

## What was built

* Resource type **`Url`**: an http(s) URL in one canonical form (`url.rs`), refused rather than guessed (rules in F6).
* Resource type **`Address`**: where a connection actually goes, `CLASS/IP:PORT`, CLASS one of `public`, `loopback`,
  `private`, `linklocal` (`net.rs`; IPv6 forms of IPv4 addresses take the IPv4 address's class; any address of this
  machine, whatever its class, is `loopback` when connecting: see the review round). No operation targets it: the provider asks the host about it
  (`ctx.allows`) after the name lookup and before connecting (F2).
* Operations, all targeting `of: Ref<Url>`:

  | op | interface | action | what |
  |---|---|---|---|
  | `open` | `cu.content:Openable` | `content.read` | GET, the body as a `Reader` of Bytes chunks (64 KiB), read from the socket only as the host reads; a cut body is that read's fault |
  | `open_at` | `std.stream:Seekable` | `content.read` | GET with `Range: bytes=N-` (206 checked against Content-Range; 200: the provider drops N bytes; 416: empty) |
  | `get` | `std.content:Readable` | `content.read` | GET as UTF-8 text, capped (`--text-max`, 1 MiB): `too_large`, `not_text` |
  | `stat` | `cu.entry:Stat` | `entry.read` | HEAD: size from Content-Length, modified from Last-Modified, `unknown(reason)` otherwise; name = last segment of the final URL |
  | `digest` | `cu.content:Hashable` | `content.read` | GET hashed as it streams (sha256, std-only implementation) |
  | `create` | `cu.content:Writable` | `content.write` | PUT: a `Writer`; each write is a chunk (chunked encoding over http, curl's stdin over https); the server's answer is the close's outcome |

* http:// is HTTP/1.1 written on `std::net::TcpStream` (Content-Length, chunked, or until close; anything ambiguous
  refused: both TE and CL, several different CLs, other transfer codings, folded headers, heads over 64 KiB).
  https:// runs `curl` as an argument array: `-q` (no .curlrc), `--proto =https`, `--max-redirs 0`, `--noproxy *`, an
  emptied environment (only PATH), `--globoff --path-as-is`, `--resolve host:port:ip` (pinned to the authorized
  address), `--speed-limit 1 --speed-time T`, `--max-time` (the exchange's deadline), `--cacert` when the host gives one; stdout is streamed (`--include`,
  head parsed by the same code), exit 18 is a cut body, exit 7 tries the next allowed address.
* Every hop's URL and address is authorized before anything is sent to it; redirects (301/302/303/307/308, at most
  5) are followed only when the policy allows the URL they lead to.
* Counts: 30 Python tests (26 pass, 4 `expectedFailure` documenting open Lisse gaps, F1/F3; they turn into
  "unexpected success" when fixed), 5 Rust unit tests (canonical forms, joins, address classes, sha256, dates).
  Review round: +11 Python tests (41), +2 Rust unit tests (7). Cancel (F3): +6 (47). No `expectedFailure` is left
  (F1 and F3 are fixed).
  About 1770 lines of Rust (url 340, net 170, fetch 740, main 370, util 150).

## The question: generic consumers on a URL

Every consumer of `lib/cu.lis` was run on a real `Url` against a local server, unchanged:

| consumer | on Url | how |
|---|---|---|
| cat, head, wc, grep | **free** | Openable; chunk boundaries inside lines and UTF-8 sequences don't matter (`/chunked.txt`) |
| tail | **free** | Seekable + Stat: cu.tail asks HEAD for the size, then one `Range: bytes=size-512-` GET (tested: exactly those two requests). Without Seekable it would read the whole body; a server that ignores Range still gives the right answer |
| stat, du | **free** | Stat (HEAD). du of a Url: walk fails (no Listable), falls back to stat |
| hash | **free** (sha256 in the provider) | Hashable; see F8 for what this cost and what Lisse alone gives |
| cp Url → File (cu-fs), Url → KvKey, File → Url, KvKey → Url, Url → Url | **free** | Openable → Writable through `stream.copy` (natively piped, bytes never become Lisse values) |
| diff | **free** | via cat |
| ls, tree, find, grep_tree, rm, search, stop | **n/a** | a URL has no children (an HTML index isn't a listing; WebDAV PROPFIND would be), DELETE wasn't implemented, nothing to search |

`cu.caps(url)` = Hashable, Openable, Readable, Stat, Writable (and Seekable, a std interface outside `iface.all`).
Zero glue anywhere: the only things written for URLs were the provider's operations and its `implements` lines.
Streaming is real: `cu.head` of an endless chunked body returns three lines and the server stops sending (the reader
is closed); buffering would never return (`test_open_is_incremental`, over https too).

What the generic consumers cost (1 MB, 40000 lines, local server, debug build):

| | time |
|---|---|
| cu.cat, cu.cp, cu.tail(2), cu.head(2) | 0.01 s |
| cu.hash (provider sha256) | 0.06 s |
| cu.grep | 3.3 s |
| cu.wc | 6.5 s |
| cu.adler32 (the pure-Lisse fallback hash) | 21 s |

Line-wise consumers pay the interpreter per line (~0.1 ms); anything that stays a stream of chunks is native speed.

## Findings

### F1. A failed execution commits its open writers (half a download becomes the file; half a PUT is sent as whole)

**Status: fixed in the Lisse host (consumers.md C4: a writer still open at the execution's end is aborted, never
closed). Three tests document it** (were `expectedFailure`, now pass: `Faults.test_a_failed_copy_commits_nothing`,
`Faults.test_abandoned_writer_is_never_a_complete_put`, `ToFiles.test_a_cut_download_leaves_no_file`).

`cu.cp(ref("Url", ".../cut"), ref("File", "/tmp/x/cut.txt"))` where the server promises 1000 bytes and sends 10:
the read fails (good: F4), the program gets the fault `failed`... and `cut.txt` exists with the 10 bytes. Same with
the kv mock, and with a PUT: a program that writes "half" and then faults makes the server receive a complete
chunked body "half" (201 Created).

Where: `lisse/hosting.py`. `stream.pipe` (`_op_pipe`) lets a read or write fault escape without closing or aborting
either end; then `Runtime._end` "closes" every still-open stream handle with `h.end.close()`, and for a writer close
*is* commit (the protocol's `close` → `Sink::finish`: rename the temporary file in place, send the last chunk). The
same happens to any writer a program opened and never closed, even when the program succeeds (`attempt(cu.cp(...))`
also commits).

Fix (precise): (1) `_end`: for a handle whose end is a `Writer`, call `end.abort()` when it has one, never `close()`
(an unclosed writer was not finished by the program); readers keep `close()`. (2) `lisse.extension.Writer` gets a
default `abort()` that does nothing, so in-process writers that commit only in `close` (like the mock's
`CollectWriter`) are safe by default. (3) `_op_pipe` (sync and async): on any fault, close the source and **abort**
the sink, then re-raise. (4) JS `hosting.js` the same. The provider side is already right: cu-http's `abort` shuts the
socket before the final chunk (the server never sees a complete body) or kills curl; `lisse/sdk.py`'s
`_RemoteWriter.abort` exists (added tonight by the fs workstream); only the host never calls it.

### F2. The policy decides on names; the network decides on addresses. Canonicalization can't bridge that: a callback does

**Status: worked around in the provider (the Address type + `ctx.allows` in targeted operations); spec gap open.**

What a network policy needs: scheme, host, port, path (all in the canonical `Url`), and *what the host reaches*
(loopback, a private network, a link-local metadata service). The second needs a name lookup: impure, slow, its answer
changes (DNS rebinding), so a canonicalizer can't do it (spec §5: pure, cheap, before any policy). The tension is
real: a canonical `http://localhost:8080/` or `http://intranet.example/` tells a policy nothing about where it goes,
and `http://2130706433/` (127.0.0.1 to inet_aton) or `http://127.1/` would even hide a loopback address from a policy
that looks for `127.`; the canonicalizer refuses those numeric forms (F6), but it can't refuse names.

What I did (grovy's design, transposed): the provider resolves the name **inside the operation**, after the host
allowed the URL, and asks `ctx.allows(action, Address "CLASS/IP:PORT")` for each address; it connects only to an
allowed one, by that address (pinned; curl via `--resolve`). The class is the address's own except that any
address of this machine (a socket can be bound to it: public, but also private, CGNAT, ULA, or the IPv4-mapped form
of one) is `loopback`: it reaches the services listening here, which is what a policy refusing loopback refuses
(review round, R4). Tested: a policy that allows
`http://localhost:PORT/` but only `public/` addresses gets `denied` and the server's log stays empty;
`auth.ask` on addresses works inside an approved `sudo` (the callback is decided like a call).

What it cost / what Lisse lacks:

1. The spec documents `ctx.allows` for **domain** operations only (§6). Using it in a targeted operation for a
   resource the provider discovers at run time works mechanically, but nothing says it's legitimate, and the request
   the policy sees is odd: `operation: "http.open"`, `action: "content.read"`, `resources: [Address ...]`,
   **`args: {}`** (the Rust SDK's `allows` sends no args; `EffectContext.allows` defaults them to `{}`). A policy
   can't tell "the address for which URL". Proposed: spec §6 gets "secondary resources" (a targeted operation may ask
   about resources it finds while running, before touching them), and the callback request carries
   `via: {resources: [the targets]}` so a policy can relate the address to the URL.
2. **Action naming.** The catalogue's convention is "a read-only policy allows exactly `search` and `*.read`". A
   separate `net.connect` action would make every read-only policy refuse all network access, so the address is asked
   under the operation's own action (`content.read`, `entry.read`, `content.write`). The resource type, not the
   action, says it's a connection. Policies that check resources must therefore know `Address`: a natural policy
   written only for URLs (`auth.on_resources(x => starts_with(x.ref, "http://h/"))`) refuses every connection
   (fail-safe, but every first-time policy author hits it: `test_a_policy_that_knows_only_urls_denies_every_connection`).
3. **Not in the preview.** `rt.inspect(cu.cat(url))` and the `sudo` approval show only
   `interfaces.resolve(cu.content:Openable, url)` with `dynamic: true`: neither the GET, nor the address, nor any
   redirect. An approval covers callbacks the user never saw (by design: "every ask inside m is allowed").
4. **Re-decisions on reads don't cover them.** Each read of the body is re-decided (revoking the context's policy
   stops a stream mid-body: tested), but against the *original* request (the Url target). Revoking the address or a
   redirect target doesn't stop a body already flowing from it. A provider can't re-ask either: stream reads reach
   the provider with no context (`_RemoteEnd.read` calls with `ectx=None`, so a Rust `allows` in an iterator would
   get `null` → false). Proposed: let a handler attach the secondary resources it was allowed to the stream
   (`ctx.bind(ref)` or an `also` list in the stream reply), re-decided with each read.
5. **Oracle.** A refused program learns that a name resolves to a refused class (denied vs. connected). The
   provider's message no longer names the address (`"the policy refuses connecting to the address of localhost"`;
   the addresses go to stderr for the administrator), but the distinction itself is inherent. Note the asymmetry:
   the host words target refusals uniformly (§5), a provider's own `denied` passes through with whatever message it
   wrote; nothing tells provider authors to scrub it.
6. DNS lookups (`ToSocketAddrs`) have no timeout in std; a hung resolver hangs the operation and, with F3, the whole
   provider. Partly fixed: the lookup runs on a thread of its own and the operation stops waiting for it when the
   host cancels the request (F3); without a cancel (a synchronous `execute`) it still waits as long as the resolver
   does, and a cancelled lookup's thread lingers until the resolver answers.

### F3. A process provider's call blocked the event loop: `async.timeout` couldn't bound a slow server

**Status: fixed in the Lisse host and protocol (2026-12-11), and cu-http watches the cancel (below). Test:
`Async.test_timeout_bounds_a_slow_server` (was expectedFailure, now passes); lisse `tests/test_providers.py`
`Async` (a Python fixture provider, fails on the old code); `Cancel`, `CancelHttps` (below).**

`async.timeout(http.get({of: slow}), 0.5)` under `execute_async`, with a server that answers after 3 s: returned the
value after 3 s; no `timeout`. And `async.spawn(http.get(slow))` followed by `async.sleep(0.1)` took 3 s: the
spawned task froze the whole execution. Cause: `ProcessProvider._call` was a blocking pipe read on the event loop's
thread (`lisse/sdk.py`), and the protocol had no cancel.

Fix: under `execute_async` a `ProcessProvider`'s exchanges (invocations, stream requests, the canonicalization of an
invocation's targets) run on a worker thread per provider, in order; callbacks are answered by the policies on the
event loop's thread. A task cancelled while it waits (a timeout, a race) sends the new protocol message
`{"cancel": n}`; the answer is discarded, a stream it made released, a stream it read abandoned (PROTOCOL.md
"Asynchronous executions and cancellation"). The timeout now returns at 0.5 s.

cu-http then ignored the cancel: after a timeout it still finished the request (its answer thrown away), later
http requests waited behind it, and past the host's `cancel_grace` (5 s by default) the host stopped the process:
every later http request failed (`failed`, "was stopped"). Fixed (`fetch.rs`): every wait looks at the token
(`ctx.cancel_token()`, which a body stream keeps, so a later read's cancel is seen) every 20 ms. Socket reads and
writes wait in 20 ms slices (`Timed`, `send_all`; --timeout and --max-time bound them as before); curl's output is
read through a channel fed by a thread (`Pumped`), and curl is killed on a cancel; the name lookup and the
connection run on a thread the request stops waiting for. A cancelled request answers within ~20 ms. Tests:
`Cancel` / `CancelHttps` (a server silent for 4 s, while waiting for the head, a Content-Length body, a chunk;
`cancel_grace=1`; the next call is served at once, no curl left): fail on the old code (the provider stopped, the
next call refused). Left: a write to curl's stdin (a PUT over https) is a blocking pipe write, not watched (curl's
--speed-time bounds it to --timeout). And requests are still not multiplexed: two downloads in `async.all` are
serialized, a slow body read holds every other http operation (bound it with `async.timeout`).

### F4. Streams couldn't fail: a cut body read as a complete one

**Status: fixed tonight in the SDK by the fs workstream (`Out::Reader`, an iterator of `Result<Item, EffectError>`);
cu-http uses it. Test: `Faults.test_a_cut_body_is_a_fault_not_a_short_file` (cat, hash, get, cp; over https too).**

The Rust SDK's `Out::Stream(Iterator<Item = Item>)` had no way to fail: a body that ends before its Content-Length
or last chunk could only end early, which every consumer takes as a complete file (`cu.cp` would have written a
truncated file with no fault at all). My first version emitted a last non-Bytes item so byte consumers would fault on
it (wrong code, confusing message). The host side already turned a read's `error` reply into a fault; only the SDK
lacked it. (F1, the half copy being committed after the fault, is fixed too.)

### F5. Redirects are new resources the policy never saw

**Status: handled in the provider; preview gap (F2.3) open.**

Each redirect target is canonicalized and asked `ctx.allows(action, Url target)`, then its addresses (F2); at most
5 hops; a `Location` that isn't http(s) or isn't canonical is a `failed` fault. Tested: same-origin redirect
followed; a redirect to `http://localhost:PORT/private/secret.txt` under a policy for `http://127.0.0.1:PORT/` is
`denied`, and the server's log shows the first request only. No caller headers exist to leak across origins (the
provider sends none of the program's). PUT never follows redirects: the body was streamed and can't be sent again;
the close fails with the Location in the message. A provider that just let curl `-L` or followed redirects itself
without asking would let any allowed URL reach any host: nothing in Lisse prevents that, it's the provider's
discipline.

### F6. What the canonicalizer can express, and what it refuses

**Status: done (cheap, pure, no DNS); limits recorded.**

Canonical: scheme and host lower-cased, default port dropped, IPv4 as a strict dotted quad, IPv6 in RFC 5952 form
in brackets, path percent-encoding normalized (unreserved decoded, others upper-case), non-ASCII path/query bytes
encoded, `//` collapsed **before** dot segments are removed (so `/pub//../private` is `/private`, as a
`//`-collapsing server would read it), empty query and fragment dropped. Refused (the host words it as a policy
refusal, never a guess): user:password, non-ASCII hosts (no IDNA tables in std: give the `xn--` form), a trailing
dot, any host that some parser reads as a number (`127.1`, `0x7f.0.0.1`, `2130706433`, `010.0.0.1`), IPv6 zones,
empty or out-of-range ports, backslashes anywhere, spaces/controls, a `%` not starting `%XX`, `%2F`/`%5C`/`%00` in
the path, `..;`-style segments, any scheme but http/https. Tested: none of the refused URLs reach the server.

For policies: because the form is canonical and always has `/` after the authority, `starts_with(ref,
"http://h:8080/pub/")` is a sound prefix rule; `starts_with(ref, "http://h")` is not (`http://h.evil/`). Lisse helps
here: `resource.uri` is available inside policies, so a host allow-list can compare `u.authority` exactly
(`test_policy_on_hosts_with_resource_uri`). It lacks: host and port as separate fields (authority is `host:port` as
one string), and any notion of address class (F2). A developer debugging a refused URL gets only "denied by the
policy" (spec §5 hides canonicalizer refusals on purpose), with no way to ask *why* short of calling the provider's
canonicalizer by hand; a host-side `rt.canonical(ref)` that raises with the provider's reason (for the
administrator, not programs) would help.

### F7. Readable's contract has no size or encoding: the provider caps it, consumers avoid it

**Status: worked around (cost: two fault codes a consumer can't predict).**

`std.content:Readable.get` must return `Str`. A URL's body may be huge or not UTF-8, so `get` is capped
(`too_large`) and strict (`not_text`). Nothing in the interface tells a consumer either limit exists; `cu.lis`
prefers Openable for everything, so in practice only a consumer that resolves Readable directly meets them. Openable
is uncapped and `cu.cat` shows non-UTF-8 lossily. Proposed: document in `interfaces.lis` that Readable may refuse
large or non-text content with these codes.

### F8. Hashing: no digest in Lisse, so every provider ships its own sha256

**Status: worked around (cost: ~100 lines of SHA-256 per provider).**

Lisse has no digest primitive and no bitwise operations; `cu.hash` falls back to a pure-Lisse Adler-32 at 21 s/MB.
The consumer workstream added `cu.content:Hashable`, so cu-http hashes the GET as it streams (0.06 s/MB) and the
consumer is still zero-glue. But the SHA-256 is written twice tonight (`providers/http/src/util.rs`,
`providers/fs/src/sha256.rs`): the workspace has no shared crate and the SDK has no digest helper. Either a
`coreutils/common` crate or `bytes.sha256` in Lisse's std (a pure native, like `bytes.find`) would remove that; the
latter would also make hashing composable over any Openable without a provider op. Cross-provider agreement is
tested (cu-http's and cu-fs's sha256 of the same 1 MB agree).

### F9. Stat on a URL is an approximation, and says so with Known

**Status: fine; noted.** HEAD gives `kind: "file"` always (HTTP has no directories), `size` from Content-Length
(`unknown("the server gave no Content-Length")` for chunked answers), `modified` from an IMF-fixdate Last-Modified
only (the two obsolete date forms give `unknown`). `Known<T>` fits well: `cu.du` counts the unknown sizes instead of
inventing zeros. HEAD can disagree with GET on some servers; a consumer can't tell.

### F10. Seekable via Range: an existing std interface, zero glue for tail

**Status: done.** Implementing `std.stream:Seekable` (Range requests) turned `cu.tail` from "read 1 MB" into a HEAD
and one ranged GET of 512 bytes, with no change to the consumer. A server that ignores Range answers 200: the
provider reads and drops the first N bytes (right but costly; logged on stderr); past the end (416) gives an empty
stream, as the interface asks.

### F11. Smaller things

* **Writable's close is the outcome.** A PUT's HTTP status is known only after the body: the SDK's `Sink::finish`
  error becomes the program's close fault (tested: 403 → `failed` with "403" in the message). Fits well.
* **Faults have no structure.** 404/410 → `not_found`, anything else → `failed` with the status in the message; a
  consumer that wants the status code must parse a message. Open (a fault with data, or provider-specific codes).
* **`ProcessProvider.close` leaves its stdout pipe open** (ResourceWarning in every test); the tests close
  `proc.stdout` themselves. Open, trivial (`lisse/sdk.py`).
* **Building one crate.** `cargo build --manifest-path coreutils/Cargo.toml` builds every provider: with five
  workstreams editing at once, one broken crate fails everyone's setUpClass; the tests build `-p cu-http` (and
  `-p cu-fs` for the cross-provider tests, skipped if it doesn't build).
* **Untested**: https to an IPv6 literal (`--resolve` with a bracketed address), HTTP/2 (the local server speaks
  HTTP/1.1; curl's `HTTP/2 200` status line is parsed by the same code), real DNS (tests use 127.0.0.1 and
  `localhost` only: no network).
* **The SDK helped**: `Out::Reader`/`Out::Writer` + `Sink` (added tonight) mapped one-to-one onto GET bodies and PUT
  uploads; `Json::tagged` for `Known`; the host's own checks (contracts, canonicalization before policy, uniform
  refusals, re-decided reads) meant the provider had no authorization code of its own beyond the two callbacks.

## Review round (adversarial review, 2026-12-11)

Each fixed with a regression test that fails on the old code (checked in a worktree of the previous commit):
`Hostile`, `HostileCapped`, `HostileHttps`, `HostileHttpsCapped`, `OwnAddresses` in test_http.py (11 tests), and two
Rust unit tests in fetch.rs. The `*Capped` tests use the new flags, so on the old binary they fail at its "unknown
argument" refusal; their behaviour (and the uncapped tests') was checked with the reviewer's PoCs too.

* **R1. A panic on a status line (HIGH).** `&l[..60]` on an answer's first line panicked when byte 60 fell inside a
  character: the provider died, every later call failed. Fixed: `fetch::clip` cuts on a character boundary. Audit of
  string slicing on untrusted data in the crate: the other slices are on bytes (`[u8]`), after an ASCII prefix
  (`0x`), or at an ASCII `/` found in a canonical path (`url::join`, made total anyway). Test:
  `test_a_status_line_cut_inside_a_character_is_a_fault_not_a_crash`.
* **R2. One client held the provider for everyone (HIGH).** The provider answers one request at a time, and a
  per-read `--timeout` never fires on a server that sends a byte a second. Fixed:
  * `--max-time` (default 300 s): a deadline for the whole exchange, connection to last byte. Over http:// every
    read goes through `Timed` (each socket read waits at most min(--timeout, time left)); `read_head` also checks it
    before each line; over https:// curl gets `--max-time`. Streamed bodies and PUTs are under it too, so a download
    slower than 5 minutes needs a larger value: the trade is deliberate (a deadline that only covers the head leaves
    get/digest holding the provider for as long as a slow body lasts).
  * the 64 KiB head budget is one budget for the exchange, shared by interim 1xx heads (an endless `100 Continue`
    flood used to loop forever);
  * chunked trailers are capped (64 KiB; were read and ignored without end);
  * `digest` stops at `--digest-max` (1 GiB, `too_large`); `open_at` refuses to read and drop more than
    `--skip-max` (16 MiB) when the server ignores Range (was: any offset, skipped in one blocking call).
  What remains: a synchronous operation (get, digest, stat, open_at's skip) still holds every other client for up
  to `--max-time` unless the program bounds it: under `execute_async` a timeout cancels the request and cu-http
  stops at once (F3). DNS lookups are unbounded unless cancelled (F2.6).
* **R3. https hang on a refused head (HIGH).** When `read_head` refused curl's output (over 200 headers, then a big
  body), `finish` waited for curl while curl waited on a full stdout pipe nobody read: forever. Fixed: the reader is
  dropped and curl killed before the wait, unless curl itself ended its output (then its exit and message are the
  news, e.g. exit 7 still tries the next address); curl's stderr is drained on a thread from the start (no deadlock
  on it, 8 KiB kept). The test also checks no curl is left as the provider's child.
* **R4. "Deny loopback" bypassed through this host's private addresses (MED).** Only *public* own addresses were
  upgraded to loopback; `http://10.0.0.1:PORT/` (or 192.168.x, 100.64.x, an fd00::/8 address, or `[::ffff:10.0.0.1]`)
  reached a server listening on 0.0.0.0 under a policy allowing every class but loopback. Fixed: `class_connect` asks
  `is_own` for every non-loopback class, and `is_own` tests the IPv4 address of an IPv4-mapped one. The Address
  canonicalizer stays pure (no upgrade): a policy reasoning on a canonical id the program wrote still sees the
  address's own class, but the provider only ever asks about the class it computed when connecting. Not covered:
  link-local own addresses need a scope id to bind or connect (the URL syntax refuses zones), so they can't be
  reached either; an own address added after the check and before the connection (a race of milliseconds).

## Project review fixes (2026-12)

* **R5. With `ip_nonlocal_bind=1` every address counted as loopback (HIGH).** `is_own` binds to the address, and
  with `net.ipv4.ip_nonlocal_bind` (or freebind) every bind succeeds: every address was relabelled loopback, so a
  policy allowing loopback alone reached 169.254.169.254. Fixed: relabelling only adds a check
  (`classes_connect`): an own address must be allowed as its own class *and* as loopback (one `allows_each`).
  Where the probe is wrong, a loopback-only policy still refuses linklocal/private/public addresses, and a policy
  refusing loopback refuses everything (fails closed). Test: `NonlocalBind` (a user and network namespace with the
  sysctl set; skipped without unprivileged namespaces). R4's text above says `class_connect`: now `classes_connect`.
* **R6. https appended chunked trailers to the body (MED).** curl with `--include` writes trailers after the body,
  and accepted an ambiguous framing (chunked with Content-Length). Fixed: curl runs `--http1.1 --raw` and the body is
  framed by the same `framed` as http:// (trailers read and dropped, ambiguity refused).
* **R7. Redirects weren't secondary accesses; server text reached messages raw (LOW).** A redirect's URL and its
  addresses are now asked with `via` (the URLs before it), so a policy can tell a URL the program named from one a
  server chose (`r.secondary`). A status line's reason phrase and a Location quoted in a message have control
  characters shown as `?` (`printable`); `stat`'s name is the decoded last segment unless decoding gives a control
  character or invalid UTF-8 (then the encoded segment).
