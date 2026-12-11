# proc: findings

Provider `cu-proc` (coreutils/providers/proc, namespace `proc`), modelled on grovy's taskmgr and exec plugins.
Tests: coreutils/tests/test_proc.py (29 tests, 1 an expected failure that documents finding 1).

Resource types:

| type | id | implements |
|---|---|---|
| `Process` | `PID@START` (START: /proc start time in clock ticks); a bare `PID` is canonicalized to the process that has it now | Stat, Listable (children), Stoppable, Searchable (pgrep) |
| `Processes` | `all` only | Listable (the table), Stat |
| `Exec` | `OWNER/N`, OWNER = the principal that started it | Openable + Readable (its stdout), Writable (its stdin, with `pipe_stdin`), Listable (process while running, stderr, stdout), Stat (kind dir), Stoppable (SIGTERM to its group), Removable (only once ended) |
| `Output` | `OWNER/N/stdout`, `OWNER/N/stderr` | Openable (follows until the program closes it), Readable, Stat (size so far), std.stream Seekable, Replayable, Retained |

Other operations: `ps({})` (domain), `info`, `argv` (own action), `exec`, `status`, `wait`.

## The answer: does a consumer written once work on a running process's output?

Yes, with zero glue, for everything byte-oriented. `cu.cat`, `head`, `tail`, `wc`, `grep`, `stat`, `ls`, `tree`,
`du`, `rm`, `stop`, `cp`, `diff`, `hash` (Adler-32 fallback), `search` all work on `Output` and `Exec` refs, none of
them naming the provider. `cu.cat` on a still-running program waits for its output and returns once the program
closes it (test_cat_follows_a_running_program...); `cu.head` on `yes` returns after 3 lines
(test_head_of_an_endless_program_then_stop). `cu.tail` picks up `std.stream:Seekable` + a known Stat size by itself
and reads only a window. `cu.tree(exec)` crosses into the process table (an Exec's child is a `Process` ref).
`cu.cp(job_a.stdout, job_b.exec)` is a pipe between two programs built from two interfaces. `cu.search("sleep")`
finds processes next to env variables and anything else Searchable.

Matrix (consumer x type): free unless said.

| | Output | Exec | Process | Processes |
|---|---|---|---|---|
| cat/head/tail/wc/grep/diff/hash | free | free (stdout) | n/a (a process's output belongs to whoever started it) | n/a |
| stat | free | free | free | free |
| ls | n/a | free | free (children) | free |
| tree/find/du | n/a | free | gap (flat: kind, finding 7) | gap (flat) |
| rm | n/a | free (ended only) | n/a | n/a |
| stop | n/a | free | free | n/a |
| cp (source / dest) | free / n/a | free / free (stdin: finding 3) | n/a | n/a |
| search | | | free | |

## Findings

### 1. A blocking read freezes the whole execute_async execution (host, protocol). Open

Where: lisse/sdk.py `ProcessProvider._effect_handler` and `_RemoteEnd.read` are synchronous; lisse/hosting.py calls a
handler's result directly unless it is awaitable. What: a read of a running program's output blocks the event loop
thread until the program writes. `async.timeout(cu.cat(j.stdout), 0.2)` on `sleep 1.5` returns after 1.5 s with the
full result instead of timing out; every other task, timer and provider waits too
(test_blocking_read_holds_the_whole_execution, marked expectedFailure: it is the regression test for a fix). Even
with the host fixed, the protocol is one request at a time per provider and has no cancel, so `cu.stop(job)` from
another task queues behind the read of that job's output: a program can't stop what it is reading from through the
same provider (measured: stop issued 0.2 s in, served after the 3 s `sleep` ended by itself).
Proposed fix, in order: (a) under `execute_async`, ProcessProvider handlers and stream reads return awaitables that
run the exchange in a worker thread (`asyncio.to_thread`; the provider's lock already serializes); (b) protocol
`cancel {id}` for a pending read, which the Rust SDK would need to pass to the iterator (a poll-style
`Iterator<Item = Poll<..>>` or a cancel flag); (c) request multiplexing (several outstanding ids per provider), so
`stop` isn't queued behind `read`.
Worked around in the provider: `Output` implements `std.stream:Retained` with `tail({offset, follow: false})` never
waiting, so a follower polls (`tail`, `async.sleep`, `tail` from the new offset) and the provider is never held
(test_retained_tail_without_follow...). Cost: ~10 lines of Lisse per consumer that wants it, and it is not what
`cu.cat` does; cu.lis has no follower.

### 2. Rust SDK streams couldn't fail, so truncated output read as complete. Fixed (by the fs workstream)

`Out::Stream(Iterator<Item = Item>)` had no error item: past the 16 MiB kept per stream, the only honest options were
to block or end, and ending looks like the whole output. The fs workstream added `Out::Reader(Iterator<Item =
Result<Item, EffectError>>)`; cu-proc uses it and fails the read (`failed`, "longer than the 16777216 bytes kept")
(test_output_past_what_is_kept_is_a_fault_not_an_end). `Readable.get` and `Stat.size` say so too (`failed`,
`unknown(...)`).

### 3. Writable on an Exec is its stdin: the shape fits, the meaning doesn't. Open (catalogue)

With `Out::Writer` (fs workstream) an Exec started with `pipe_stdin: true` implements `cu.content:Writable`, so
`cu.cp(any_openable, job.exec)` feeds a program (test_copy_one_program_into_another). But the catalogue says Writable
*replaces the content*, and the Exec's content (Openable) is its stdout: write-then-read doesn't round-trip, and a
generic `cp`-then-`diff` check would report a difference. Interfaces are shapes plus prose; nothing stops this. Better:
a separate input resource (`OWNER/N/stdin`, Writable only) or a `cu.proc:Feedable` interface. Kept as is to show the
gap.
Also fixed here: a writer that wrote straight into the pipe blocked the whole provider (every request, from every
program) as soon as a program stopped reading its stdin with 64 KiB pending. Writes now queue to a thread (capped at
16 MiB, then the write fails). Regression test test_a_program_not_reading_its_stdin_never_holds_the_provider, checked
to fail (TimeoutError) on the blocking version.

### 4. Process identity and pid reuse: what a Ref can and can't say. Worked around / open

A Lisse reference is `(type, string)`. cu-proc packs time into the string: `PID@START`. What works:
- The policy decides on the canonical `PID@START` (test_the_policy_sees_the_canonical_pid_and_start), each handler
  re-checks that the pid still has that start time (`not_found` otherwise, test_a_reused_pid_is_not_the_process_named),
  and `stop` uses a pidfd (raw `syscall(434/424)`, std has no pidfd API) so the check and the signal name the same
  process.
- Refusals are worded alike (invalid id, unknown pid, policy deny), so ids are no existence oracle except by timing.

What it can't say:
- **Structure.** A policy wanting "pids under 1000" or "children of X" must parse strings (`split(x.ref, "@")`).
  There is no structured identity.
- **"Whatever has pid N now" vs "that process".** A bare `PID` is canonicalized at each invocation, so
  `stat(ref("Process", "1234"))` then `stop(ref("Process", "1234"))` may name two processes if the pid is reused
  in between. Holding the canonical ref avoids it, but a program can only get one from an operation that returns refs
  (ps, exec, search): Lisse has no `resource.canonical(r)`. (Adding one needs care: for a reference the context may
  not use, it would be an existence oracle; the runtime hides that today by wording every refusal alike.)
- **Canonicalizer purity.** spec/extension.md §5 asks for cheap canonicalizers that change nothing. Resolving a bare
  pid reads /proc/PID/stat: no side effect, cheap, but time-dependent (not a pure function of the id). Deliberate.
- **Ask before touching is "ask before revealing".** To ask `ctx.allows` about a process, `ps` must first read
  /proc/PID/stat (its start time is part of its name). That file also holds name and state; nothing is revealed
  before the policy answers, but the resource is read. Any provider whose canonical identity comes from the
  resource's state has the same constraint.

### 5. "Jobs this context started" isn't expressible. Worked around (cost: every policy carries an owner rule)

grovy's exec records who started a job and shows it to them. In Lisse a canonicalizer receives no principal (protocol
`canonicalize` has only type and id), nothing marks a resource as created by a context, and a Ref is forgeable data.
cu-proc names a job `OWNER/N` from the invoking principal, and the policy enforces ownership:
`all(r.resources, x => starts_with(x.ref, r.principal + "/"))` (test_a_job_is_its_starters_under_an_owner_policy).
Costs: under `auth.allow_all` anyone reads anyone's job output; principal names must fit an id
(`[A-Za-z0-9_.-]{1,64}`, others can't exec); two contexts with the same principal name share jobs. A core feature
that would help: an operation able to return references carrying the creating context (capabilities), or the request
exposing provider-declared ownership.

### 6. Stat is a closed record: process details can't ride on it. Open (catalogue)

`cu.entry:Stat` returns exactly `{kind, size, modified, name}` (record types are closed, and the host checks the
output contract), so pid, parent, state, cpu and rss need a separate `proc.info`, which no generic consumer knows:
`cu.ls_long` on the process table shows names and start times only. Lisse has open record types
(`{kind: Str, ..., ...}`); declaring Stat's result open would let providers add fields that generic consumers ignore
and specific ones use.

### 7. `kind` conflates "has content" and "has children". Open (catalogue)

An Exec has both (its stdout is its content, its outputs are its children): it says `dir`, and `cu.cat(exec)` still
works because cat resolves Openable rather than looking at kind. A Process has children but no content: it says
`other`, so `cu.tree(ref("Processes", "all"))` is flat (1500 entries, no nesting) and there's no free `pstree`.
Saying `dir` would make tree work and mislead `rm -r`-style consumers. Suggest: entries carry what they are
(`listable: Bool`), or walk decides by resolving Listable.

### 8. One action per operation: a secret field needs its own operation. Worked around

Command lines may hold secrets (grovy shows them only to the process's owner). An operation's authorization is one
action for its whole result, so `argv` is a separate operation with action `proc.argv.read`
(test_stat_info_and_argv_have_separate_actions). It still ends in `.read`, so the catalogue's "read-only policy
allows *.read" convention lets it through: the convention has no notion of sensitive reads.

### 9. exec has no target resource: policies see arguments, not things. Open

`proc.exec` targets nothing: a policy can look at `r.args.argv[0]` (test_a_policy_can_see_the_program...), but the
program is found on PATH by the provider, so `"echo"` names whatever is first there, and the policy can't
canonicalize it. `cwd` is a `Str`, not a `Ref<File>`: a File ref would make the fs provider canonicalize it and the
policy apply fs path rules, but it couples cu-proc to the fs provider (if fs isn't registered, the reference type is
unknown and every exec with a cwd is refused). Lisse has no "optional foreign resource type". As grovy says of its
own exec: a convenience, not a boundary, for whoever may run any program.

### 10. Closing a reader doesn't reach the program. Provider design, recorded

`yes | head` ends `yes` with SIGPIPE. Here output is retained (so Openable is replayable and Seekable), so a closed
reader tells the program nothing: `cu.head(job, 3)` returns, `yes` keeps running (its output past 16 MiB dropped)
until stopped. The provider stops the jobs it still runs when its host goes (stdin closed).

### 11. Performance. Recorded

Each operation is a canonicalize round trip plus an invoke; each stream read is a round trip plus a policy decision.
Byte-level consumers are fast (1 MB through `cu.content`: 0.01 s). Line-level consumers cost ~140 µs per line in the
Lisse evaluator: `cu.wc` of `yes | head -c 1000000` (500k lines) takes 70 s, 100 kB 7 s (see findings/consumers.md;
not this provider). `ps` with ~1500 per-process `allows` callbacks under a Lisse policy: 0.3-0.4 s.

### 12. SDK and host ergonomics. Worked around (cost: small)

- No base64 helper for `{"$bytes": ...}` inside JSON items (Retained items are `{offset, data: Bytes}`): wrote one
  (15 lines).
- `$record` escaping of a record argument with `$` keys (exec's `env` map) is unescaped by hand: the Rust SDK hands
  raw wire JSON, so every handler must know the protocol's conventions (`$ref`, `$tag`, `$bytes`, `$record`).
- `wait({seconds})` blocks the provider up to 300 s (finding 1).
- `ProcessProvider.close()` closes stdin and waits, but leaves the provider's stdout pipe open (ResourceWarning in
  every test): tests close `p.proc.stdout` themselves.
- Handlers are `FnMut + 'static`, not `Send`: shared state is `Rc<RefCell<_>>`, output pipes are drained by threads
  into `Arc<Mutex<_>>` buffers; that combination was easy.

## What Lisse got right here

- Interfaces + resolve: zero glue for every consumer above; cu.tail found Seekable on its own.
- Domain operations with `ctx.allows`: "a refused process is never revealed" was a 3-line loop
  (test_a_refused_process_is_never_revealed checks ps, the table's Listable and a process's children, and that the
  refused process was asked about).
- Uniform refusal wording: invalid job ids, unknown pids and denials are indistinguishable.
- `Known<T>`: exit code, signal, start time, sizes say *why* they are unknown.
- Cross-provider values: a `Map<Str>` from env's `export` goes straight into `proc.exec({env})`.
