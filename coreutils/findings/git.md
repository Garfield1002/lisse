# git: findings

Workstream: `providers/git` (binary `cu-git REPO`), tests `tests/test_git.py` (21 tests). Std only; git is always
an argument array with `--literal-pathspecs`, `--no-pager`, `-c core.fsmonitor=false` and `--end-of-options`.

## What was built

* `Commit`: canonical form a full hash (40 or 64 lower-case hex digits). A hash is canonical **as written, with no
  git call** (no existence oracle before the policy; an unknown hash is `not_found` after it). `HEAD` is resolved
  (`rev-parse --verify --quiet --end-of-options HEAD^{commit}`). A ref name is checked lexically (letters, digits,
  `._/-`, first an alphanumeric, no `..`, no empty component, none starting with `.` or ending with `.`/`.lock`:
  stricter than `check-ref-format`, so no process for that) and resolved by **one** `for-each-ref` over both
  candidates (`refs/tags/NAME`, then `refs/heads/NAME`; or the full `refs/...` name), exact matches only, annotated
  tags peeled. Abbreviated hashes, `HEAD~1`, `^{/regex}`, `@{...}`, `:/text` are refused without any git call.
* `Entry`: `<commit>:<path>` (`<commit>:` is the root tree), the path made canonical like an archive's inner path.
  Client paths never go through git's `<rev>:<path>` syntax: an entry is found with `ls-tree -z -l --full-tree
  --end-of-options <hash> -- <path>` (literal pathspecs; exact name match), contents read by object id from git's own
  output (`cat-file blob <oid>`).
* Operations: `list` (Entry folders), `files` (a Commit's root), `stat`, `commit_stat`, `open` (blob streamed from a
  `cat-file` process through the SDK's fallible `Out::Reader`; the process is killed and reaped when the reader is
  closed early), `get`, `show`, `log` (targeted, asks `allows` for every ancestor before reading its title), and
  the domain `search`.
* Interfaces: Entry: Listable, Stat, Openable, Readable; Commit: Listable (its tree), Stat, std.search:Searchable.

## The matrix (consumers of lib/cu.lis × git types)

| consumer | Entry (blob) | Entry (folder) / Commit | how |
|---|---|---|---|
| cat, head, wc, grep, content, diff | free | n/a | Openable; `diff` between two commits' versions of a file works as is |
| tail | free (reads all) | n/a | no Seekable |
| hash | free (Adler-32 in Lisse) | n/a | git's object id is SHA-1 of `"blob N\0" + data`, not a digest of the content: not Hashable's meaning |
| stat, ls, ls_long, tree, find, du, grep_tree | free | free | Stat, Listable (a Commit lists as its root tree) |
| cp from a blob | free | n/a | to fs, to a staged archive (`a.zip` committed in the repo, then `cu.tree` on its members: git + archive composed with no new code) |
| cp to, rm | n/a | n/a | read-only |
| search | free | free | discovered next to fs's and proc's searches |

So the answer to "does cat/grep/tree/cp written once work on a git blob with zero glue": **yes**, every one
(`Consumers` in the test file), including a symlink refused (`kind: "link"`, not followed), names with glob
characters read literally, and Unicode names.

## Findings

| # | where | what | status |
|---|---|---|---|
| G1 | canonicalizer, timing | **A timing oracle for refused clients, fixed.** The first version (examples/notes/git.py's shape: `check-ref-format` then `rev-parse` of `refs/tags/X`, then of `refs/heads/X`) took 5.2 ms for an existing tag and 10 ms for a branch or nothing, measured from a `deny_all` context: anyone could learn which tags exist. Now one `for-each-ref` over both candidates: 2.6 ms for a tag, a branch or nothing (2 to 4 times cheaper). Regression test `GitCalls` (a `git` wrapper on PATH logs every invocation: exactly one call, the same arguments but for the names, whatever exists; zero calls for refused syntax and for hashes) | fixed |
| G2 | canonicalizer, cost | spec §5 asks canonicalizers to be cheap; resolving `HEAD` or a name needs a process (2.6 ms), and it runs for calls the policy then refuses. Hashes are lexical (0.1 ms). A provider could keep a long-lived `git cat-file --batch-check` to make it ~0.1 ms, at the cost of state | worked around (cost noted) |
| G3 | policies, composite resources | **Containment is invisible to policies.** `Commit` and `Entry` are separate resources: denying the commit HEAD doesn't deny `HEAD:README.md` (`Policies.test_denying_a_commit_does_not_deny_its_files`). A policy that means "nothing of commit X" must know the Entry grammar and match `starts_with(r.ref, X + ":")`; "nothing under secret/" must match `contains(r.ref, ":secret/")`, which is right only because a hash never contains `:`, and wrong for `docs/secret/` (it would need `":secret/"` or `"/secret/"`): the policy author re-implements the id grammar. The same holds for archive Members and fs paths. Lisse's request has a flat `resources: [Ref]`; provider-declared parents (`r.parents`, or `resource.parent(ref)` decided by the provider like canonicalization) would let one rule cover a commit and its files. The single biggest policy-ergonomics gap found here | open (spec) |
| G4 | policies, moving refs | A policy only ever sees hashes: `HEAD`, `main`, `v1.0` are resolved before it runs, so "may read branch main" can't be written (a rule on the hash changes meaning at every commit). Canonicalization is the right default (an alias must not dodge a rule), but a provider that wants name-based rules needs another resource type (a `Ref`) and operations on it. Not done | open (design) |
| G5 | domain operations | Domain search must ask before touching: commits (`allows` per hash from `rev-list`, the newest 1000; only allowed messages are read, matched as plain text in Rust: never `git log --grep` with client text), then a walk of HEAD's tree that asks `tree.read` on each folder before listing it and `content.read` on each file before reading it. One callback per resource: 2 341 callbacks for a 2 000-file, 300-commit repository; the whole search takes 0.76 s (all denied: 0.06 s, ~0.2 ms per callback; a Lisse-source policy costs the same as a native one). The first version spawned `git cat-file` per file (5.5 s); now one `cat-file --batch` process. No batch `allows` in the protocol: fine at this size, linear in the repository | worked around |
| G6 | domain operations | `rev-list` reads the commit graph (hashes) before asking about any commit, and the tree walk reads tree objects of folders it was allowed to list. Hashes of denied commits are read by the provider but never revealed, counted or ranked. The spec's "never touch before allows" has no notion of *enumeration* vs *reading*: I took reading an id list as allowed, reading content (messages, blobs, a folder's listing) as needing `allows`. Worth stating in spec/extension.md §6 | open (spec wording) |
| G7 | targeted ops that reveal others | `log({of, n})` targets one commit but reveals its ancestors' titles: it asks `allows("content.read", Commit, h)` per ancestor inside a targeted operation. The protocol allows it (any handler may call `allows`), the spec only describes the pattern for domain operations | worked (spec silent) |
| G8 | git as a sandbox | git reads the repository's own config: `core.fsmonitor` runs a program on `ls-tree`/`status`-like commands, so `-c core.fsmonitor=false` is passed. The repository is the administrator's choice (a command-line argument), but a provider over *untrusted* repositories would need `safe.directory`-style care and no config-driven programs; Lisse can't help there | worked around |
| G9 | resource ids | A tree entry whose name isn't UTF-8 has no reference (Lisse ids are text): skipped from listings, logged on stderr. Same as archives (archive.md A5) | open (core) |
| G10 | stat | `modified` is `unknown("git records no time for a file, only for commits")` for entries, `known(committer time)` for a Commit; Known<T> says exactly that and `ls_long`/`du` cope | helped |
| G11 | streams | A blob stream owns a `git cat-file` process. Closing the reader early (`head`) dropped the `Child` without killing or reaping it: the process stayed blocked on its pipe, then a zombie until the provider exited. Fixed with a kill-and-wait on drop; regression test `test_a_stream_closed_early_leaves_no_process` (fails on the old code: verified) | fixed |
| G12 | sdk/rust | Handlers are `'static` closures: the repository is shared through `Rc<Git>` captured by each; canonicalizers are closures too, so one can run git. Fine. A canonicalizer can only answer `None` (no reason): refusals are all alike, as the spec wants | helped |
| G13 | protocol | One request at a time per provider: a search over a big repository blocks every other git call (and canonicalization of every Commit/Entry reference, so policies' requests wait too). The protocol has `cancel` now (docs/PROTOCOL.md, "Asynchronous executions and cancellation": `async.timeout` under `execute_async` cancels the request), but cu-git doesn't watch `ctx.cancelled()`: a cancelled search runs to its end, and past the host's `cancel_grace` (5 s) the host stops cu-git and every later git call fails | open (provider: watch the cancel; multiplexing: protocol) |

## Review round (adversarial review, 2026-12-11)

| # | what was found | fix | test |
|---|---|---|---|
| G14 MED | The Commit canonicalizer accepts any 40/64-hex id without asking git (G1: no oracle), and the Commit operations acted on whatever object it named: `git.show({of: Commit <blob oid>})` printed a refused blob (`show` of a blob), `files` listed a refused tree (`<tree>^{tree}`), and `Entry <tree oid>:path` reached into a tree; the differing errors were also an existence oracle (hash a guess with `git hash-object`, ask) | Every Commit operation (`files`, `commit_stat`, `show`, `log`, and every Entry operation) first checks `rev-parse --verify --quiet --end-of-options <id>^{commit}` gives the id itself: a commit object, never a tree, blob or (annotated) tag object. Otherwise `not_found` "<id>: no such commit", the same words and the same one git call whether the object is absent or of another type. Canonicalization stays lexical (cheap, no oracle) | `NotACommit` in tests/test_git.py (fails on the old code: verified) |
