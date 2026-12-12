# coreutils: grovy's shell utilities as Rust providers, to stress-test Lisse

Goal (the user's words): "remake the grovy coreutils but as rust binaries and see how much horizontal
composability we get for free", as an overnight stress test of Lisse. The deliverable is **FINDINGS.md**: what
composed with zero glue, what needed glue (and what kind), what was impossible, and every Lisse gap found, each
fixed (with a regression test that fails on the old code) or written up.

"Horizontal composability for free" is measured as a matrix: every generic consumer (written once in Lisse, against
interfaces only, naming no provider) × every resource type of every provider. A cell is **free** (works, no glue),
**glue** (works after an adapter: say which and why), **n/a** (the interface makes no sense for that type), or
**gap** (should work, doesn't, because of Lisse: a finding).

Grovy is the reference for *what* the utilities do (branch `shell2` of ~/dev/grovy: `plugins/files.py`,
`taskmgr.py`, `exec.py`, `transfer.py`, `_http_client.py`, `archive.py`, `env.py`, `git.py`; read with
`git -C ~/dev/grovy show shell2:plugins/files.py`). **Never modify grovy** (not its files, not its branches).
Lisse stays independent of grovy: no grovy names or imports here.

## Layout

```
coreutils/
  Cargo.toml              workspace; crates depend on lisse-provider = { path = "../../sdk/rust" }; std only, no crates.io
  providers/<name>/       one binary crate per provider: fs, proc, http, archive, git, env
  lib/*.lis               the interface catalogue (below) and the generic consumers (cu.lis)
  utils/                  cu-utils: the consumers as a native provider reaching everything through the host
                          (spec/composition.md §6); lib/cun.lis is cu's API run by it, lsh.MIXED cu.lis over it
  bench.py                native vs Lisse, per-call cost, copy throughput (findings/bench.md)
  lsh.py                  a host + line REPL: registers every built provider binary, runs Lisse lines
  matrix.py               computes the consumer × resource-type matrix, writes it into FINDINGS.md
  tests/                  Python unittest tests (stdlib only) driving the real binaries through lisse
  findings/<name>.md      each workstream's raw findings; FINDINGS.md is the merged summary
```

Build: `cargo build --manifest-path coreutils/Cargo.toml` (debug is fine). Python stdlib only, no build step.
Lisse's own suite: `python3 -m unittest discover -s tests` from the repo root, and `node js/check.js`.

## The interface catalogue

Interfaces are ids plus a convention; `lib/interfaces.lis` documents each shape. Targeted operations take `of`
(filled in by `interfaces.resolve`). Bytes travel as streams of `Bytes` chunks (Out::Stream of Item::Bytes), never
whole files in JSON.

| interface | operations | meaning |
|---|---|---|
| `std.content:Readable` | `get({of}) -> Str` | existing Lisse std: the whole content as text (small things only) |
| `cu.content:Openable` | `open({of}) -> Reader<Bytes>` | the content as a byte stream |
| `cu.content:Writable` | `create({of}) -> Writer<Bytes>` | replace the content (or create it) from a byte stream |
| `cu.entry:Stat` | `stat({of}) -> {kind: Str, size: Known<Int>, modified: Known<Num>, name: Str}` | kind is "file", "dir", "link", "other" |
| `cu.tree:Listable` | `list({of}) -> List<{ref, name, kind}>` | the children of a container |
| `cu.entry:Removable` | `remove({of}) -> Null` | |
| `std.search:Searchable` | `search({query: Str}) -> List<{ref, title}>` | domain: only what ctx.allows (existing convention, see sdk/rust/examples/notes.rs) |
| `cu.proc:Stoppable` | `stop({of}) -> Null` | |
| `std.stream:Seekable` etc. | | existing Lisse std (lisse/std/stream.lis) |

You may add an interface when a utility needs one, documented in `lib/interfaces.lis` and noted in your findings
file (an interface added only to make one consumer work for one provider is glue, say so).

## Providers (resource types; what grovy's plugin does)

- **fs** (`File`: an absolute path, canonicalized lexically, no `..`, symlinks not followed by canonicalization):
  list, stat, open, create (writer), remove, rename, mkdir, find (domain, under a root), grep/hash/du/head/tail where
  a native op is worth it (say why in findings: performance vs composability), chmod, ln.
- **proc** (`Process`: a pid; `Exec`: a process this provider started): list (domain), stat, stop; exec new
  (argument array, never a shell) whose stdout/stderr are Openable.
- **env** (`Var`): get (Readable), list (domain/Listable), set for children of proc? (record what a separate
  process can and can't mean).
- **http** (`Url`): GET as Openable/Readable, HEAD as Stat, PUT as Writable if feasible. http:// with
  std::net::TcpStream; https by running `curl` as an argument array (no TLS crate).
- **archive** (`Member`: `<archive>!<inner path>`): tar (std only) and zip (stored + deflate: write a small inflate):
  Listable, Openable, Stat. The interesting part: an archive that is itself not a local file (an http Url, a git
  blob). Find out how far Lisse gets you, record it.
- **git** (`Commit`, `Blob`/tree entries in a repo given on the command line): via the `git` CLI as argument
  arrays with `--end-of-options`: Listable (trees), Openable (blobs), Stat, Searchable (log), canonicalizer accepting
  only full hashes/HEAD/validated names (see examples/notes/git.py for the rules already reviewed).

## Generic consumers (lib/cu.lis, against interfaces only)

cat, head, tail, wc, grep, hash (how? record it), cp (any Openable → any Writable), ls, tree/find (recursive over
Listable, across providers), du, diff, rm, stat, search (every Searchable via interfaces.discover).

## Rules

- Each provider canonicalizer must be cheap, pure, refuse rather than guess (spec/extension.md §5).
- Domain operations call `ctx.allows` before touching a resource. Tests check denied resources are never opened.
- Every Lisse change (lisse/, js/, sdk/, spec/) gets a regression test that FAILS on the old code, Python and JS
  kept identical where the feature exists in both, and the full Lisse suite must pass.
- Don't commit (the orchestrator commits). Don't push. Don't touch the untracked GROVY_PLAN.md.
- Don't kill processes you didn't start; never `pkill -f` with a pattern matching your own command line.
- Findings: concrete, each with where, what happened, and status (fixed / worked around (cost) / open).
