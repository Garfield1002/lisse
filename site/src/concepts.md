title: How Lisse works — Lisse
# How Lisse works

<p class="lead">Lisse rests on a few simple principles. Together they make it reasonable to run a program someone
else wrote on your server, next to your data.</p>

## The problem

A typical API exposes **data**: endpoints that return records and endpoints that change them. Anything more
involved is the client's job. The client fetches, loops, decides and sends more requests. This has costs:

- **Round trips.** A task with ten steps takes ten requests, and every intermediate result crosses the network so
  the client can make a decision the server could have made.
- **Endpoint sprawl.** Each new combination that should run in one request ("tag all search results") becomes a
  new endpoint, written and maintained by the server's team.
- **Blind servers.** The server sees a stream of small requests and can't tell what the client is trying to do,
  so it can't show a user "this integration wants to tag 12 notes" before it happens.

The obvious alternative, letting clients upload scripts, is worse. A script in a general-purpose language can do
anything the server can.

Lisse sits between the two. Clients send **programs**, but a program can only use the operations you chose to
expose, and **each step is checked** against the client's policy before it runs.

## The four parts

<div class="stack">
<div class="row"><div class="box"><strong>Program</strong>written by the client: what to do</div></div>
<div class="arrow">sent to</div>
<div class="row"><div class="box"><strong>Host</strong>your application, running Lisse: it runs the program in a context</div></div>
<div class="arrow">before every step, asks</div>
<div class="row"><div class="box key"><strong>Policy</strong>of the client's context: allow, ask or deny</div></div>
<div class="arrow">if allowed, calls</div>
<div class="row"><div class="box"><strong>notes app</strong>provider</div><div class="box"><strong>bookmarks app</strong>provider</div><div class="box"><strong>git plugin</strong>provider</div></div>
</div>

- **Providers** expose operations, such as `notes.search` or `notes.tag`. A provider is ordinary code (Python,
  JavaScript or Rust) that declares each operation with its types and says what it does to which resources.
- **Programs** combine operations. They are written in Lisse, a small language designed for this job.
- **The host** is your application. It registers providers and creates a **context** for each client: who the
  client is, and its policy. It runs programs in a context.
- **Policies** decide each step. A policy is a function from a request to `allow`, `ask` or `deny`.

The sections below explain the principles that tie these together.

## 1. A program is a plan

Running a Lisse program doesn't perform anything. Its result is a **plan**: a description of the operations to
call and of what to do with their results. Only the host can carry a plan out.

Think of a recipe and the act of cooking. A recipe can be read, checked, approved, copied and sent before anyone
turns on the stove. This is what lets the host:

- **inspect** a plan before running it (`rt.inspect(plan)` lists the first operations it will call);
- **ask a user** to approve a computation as a whole, showing what it will do;
- **store** a plan, or **send** it to run somewhere else.

In the API and the specifications, a plan is called an **Extension**: `do Extension { ... }`,
`rt.execute(extension, ...)`.

## 2. Authority comes from the context, not from the program

A program is data. It contains no keys, no tokens and no permissions. When the host runs it, the host chooses the
**context**, typically from the client's credentials, and that context's policy is the only source of authority.
The same program run in two contexts can have two different outcomes, and that is intended.

There is also nothing ambient. A program has no file system or network unless some provider exposes them as
operations, and then each use goes through the policy like any other step. Even the clock is such an operation:
`time.now()` is supplied by the runtime, but the policy decides each reading (action `time.read`).

## 3. Every step is decided when it happens

Before each operation runs, the host builds a **request** and asks the context's policy:

```lisse
{principal: "alice", operation: "notes.tag", action: "tag",
 resources: [ref("Note", "q3")], args: {of: ref("Note", "q3"), tag: "money"}, ...}
```

The policy answers `allow`, `ask` or `deny`. Because the decision happens at that moment, it sees the real
arguments, including ones computed from earlier results that nobody could have known in advance. A few rules keep
this predictable:

- **Deny wins.** A program can narrow its own authority (`extension.restrict`). It can ask the user to approve a
  computation (`extension.sudo`), which turns `ask` into `allow` for that computation. Nothing turns a `deny`
  into an `allow`.
- **Failure is refusal.** A policy that fails, or answers anything else, counts as `deny`.
- **Revocation is immediate.** Changing a context's policy applies from the next step, including in programs that
  are already running.

## 4. Searches only see what you may see

Some operations work over "everything": a search, a listing, a count. In Lisse these are **domain operations**.
A domain operation asks the policy about each resource *before* it opens it. Anything the client may not read is
never read, counted or ranked. Nothing is fetched and then filtered out, so results can't leak through counts,
timing or ordering.

## 5. Write against interfaces, not apps

An **interface** is a named set of operations, such as `tags:Taggable` with `find` and `add`. Any provider can
implement any interface for its own resource types, without coordinating with anyone else.

<div class="stack">
<div class="row"><div class="box"><strong>generic code</strong><code>tagged("finance")</code></div></div>
<div class="arrow">uses</div>
<div class="row"><div class="box key"><strong>an interface</strong><code>tags:Taggable</code>: find, add</div></div>
<div class="arrow">implemented by</div>
<div class="row"><div class="box"><strong>notes app</strong>Note</div><div class="box"><strong>bookmarks app</strong>Link</div><div class="box ghost"><strong>an app installed later</strong>anything</div></div>
</div>

Generic code finds implementations with `interfaces.discover`, or the one for a given reference with
`interfaces.resolve`. Discovery is itself policy-aware: it only returns implementations the client may call.
If two providers implement the same interface for the same type, the host decides which one wins; the order in
which they were registered never does.

This is how independent apps compose. A tagging module, a notes app and a git plugin written by three different
people work together without any of them knowing about the others.

## 6. One small language, one portable form

Programs are written in Lisse: values, records, functions, `match`, `do` blocks, and types that are ordinary
values. The language is pure, so evaluating a program never has a side effect by itself.

Every program has a **canonical JSON form**. There are two implementations, Python and JavaScript, and tests check
that they give the same results on the same JSON. A program written in a browser runs on a Python server, and
any value, functions included, can be encoded and sent. Providers run in the host's process (Python,
JavaScript) or in their own process, speaking a small protocol over stdin and stdout (Python, Rust).

Lisse is a library, not a platform: there is no server to run and nothing to install beyond the library itself.

## Vocabulary

| on this site | in the API and specifications |
|---|---|
| app, plugin | **provider**: registers operations under a namespace |
| operation | **effect** (`@app.effect`), invoked as `namespace.name({...})` |
| plan | **Extension**: the value a program builds; `rt.execute` runs it |
| client | **principal**, with a **context**: `rt.create_context(principal, policy)` |
| permission check | a **request** given to the **policy**, which returns a **decision** |
| reference | `ref(type, id)`, a `Ref<T>`: names a **resource**, grants nothing |

## When to use Lisse

Lisse earns its place when clients need to **combine** operations:

- scripts and automations written by users;
- AI agents that call tools, where you want every call checked and a plan you can show before it runs;
- integrations between apps that don't know each other;
- any API where you keep adding endpoints for new combinations.

If clients only ever read and write single records, plain endpoints are simpler.

Next: [the language](language.md), or straight to [exposing your own operations](providers.md).
