# Proposal: Grovy as a Lisse host (document only)

Status: a proposal (GROVY_PLAN §17.8), written after the independent library and demo were validated. **Nothing
in Grovy has been changed**, and nothing here should be until the user approves it. Lisse stays independent: Grovy
would depend on Lisse, never the reverse.

## What Grovy has today

Grovy runs Claude Code sessions in tmux and serves a phone UI. Its extensibility is two APIs: daemon plugins
(`plugins/*.py`, the `Api` object: git, push, worktrees, github, overleaf, share, doc) and page extensions
(`extensions/*.js`, `window.grovy`). Authorization is Grovy's own: the token for the UI, per-session permission
prompts answered on the phone, "force" consents that last one moment.

## The mapping

| Grovy today | As Lisse |
|---|---|
| a daemon plugin (`git.py`) | a **provider** (`org.grovy.git`), in process; its endpoints become operations with Lisse contracts |
| a session, a project, a worktree | **resource types** `Session`, `Project`, `Worktree`, with canonical ids (`session://host/name`, the project's real path) |
| session state (idle, busy, waiting, unknown) | a **`Watch<Known<SessionState>>`** fed by hook events (`Cell.publish`); `unknown` stays unknown (never guessed: Grovy's own rule) |
| a session's transcript, a long command's output | **retained byte streams** (offsets, gaps reported) |
| "type into a session", "approve a permission" | **targeted operations** on `Ref<Session>`, decided by policy; the phone's approval dialog is the context's `approve` hook (one approval covers a whole `sudo` scope, never longer) |
| the phone user, Claude in a session, a peer machine | **principals** with their own contexts: the phone user broad; a session's Claude restricted to its own project (`restrict`), asking for anything else |
| "search everything" (issues, git log, docs) | generic consumers over `std.search:Searchable`, implemented by each plugin |
| peers (`pc:NAME`) | remote providers over the provider protocol; the receiving machine's policy still decides (local sudo doesn't override it) |

## What it would give Grovy

* One way to write a feature: an operation in a provider, composed by Lisse programs (phone automations, Claude's
  own scripts) instead of a new endpoint and a new UI path each time.
* Claude in a session could compose Grovy's capabilities (e.g. "when the build session is idle, run the tests in
  the worktree and post the result") as an inspectable Extension, shown to the user before it runs (`effects`),
  approved once (`sudo`), and unable to touch other projects (restriction).
* Generic UI: the phone could list discovered operations and their remaining arguments (partial application over
  contracts) instead of hand-written sheets.

## Steps (each needs approval)

1. Add Lisse as an optional dependency of Grovy (vendored or installed; Grovy stays stdlib-only, so does Lisse).
2. One read-only provider (`git` status/log) and a `grovy lisse run FILE` command in a scratch daemon; no write
   operation, policy allow-all for the local user.
3. Sessions as resources with a state Watch; a policy for a session's Claude (its own project only).
4. Write operations behind `ask`, the phone as the approval hook; measure that every Grovy invariant still holds
   (never guess state, typing only into hook-confirmed idle sessions, consents that don't survive).
5. Peers as remote providers.

## Risks and open questions

* Grovy's hooks path must stay import-cheap and never block; Lisse would live in the daemon only.
* The phone's approval of a `sudo` scope shows `effects` known statically; a dynamic continuation can do more
  within the policy's `ask` set. Is that the right granularity for Grovy users?
* Live handles are host-local: the phone UI would observe Watches through the daemon's event stream, not hold them.
* The JavaScript Lisse has the extension library but not the provider protocol: page extensions could run
  Extensions over in-browser providers, but reaching the daemon's providers would need a protocol transport in
  JavaScript (e.g. over the daemon's HTTP API), which doesn't exist yet.
