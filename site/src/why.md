title: Why Lisse
# Why Lisse

An API usually exposes **data**: endpoints that return records, and endpoints that change them. Anything more is
the client's job. It fetches, loops, decides, and sends more requests. The server only sees a stream of small
requests and can't tell what the client is trying to do.

Lisse lets an API expose **capabilities** instead: operations a client can compose into a program. The client
sends the program, and the server runs it next to the data.

## One request instead of many

Take "tag every note about the budget". With endpoints, the client searches, gets the notes back, then posts one
tag per note: N + 1 round trips, and all the data crosses the network so the client can make choices the server
could have made itself.

With Lisse the client sends this, once:

```lisse
do Extension {
  hits <- notes.search({query: "budget"});
  _ <- traverse(hits, h => notes.tag({of: h.ref, tag: "finance"}), Extension);
  <- tags.search_tags("finance")
}
```

The server runs it and answers with the result. The client wrote the logic; the server never had to add a
"tag all search results" endpoint.

## Safe to run someone else's program

Running a client's code sounds dangerous. Lisse is built so that it isn't:

- **Programs are pure.** Evaluating a Lisse program performs nothing. Its effects are a value, an *Extension*,
  that only the host can execute. So the host can look at it first, store it, or refuse it.
- **Every step is checked.** Each operation the program actually reaches is decided by the client's policy, at
  that moment, with the real arguments: allow, ask or deny. A program carries no authority of its own, and
  composing operations never adds any.
- **Deny wins.** A program can restrict itself further (`extension.restrict`), and ask the user to approve a
  whole computation at once (`extension.sudo`), but nothing turns a deny into an allow.
- **Domains, not filters.** An operation that searches "everything" only ever opens what the caller may read.
  It never fetches everything and hides the rest.
- **Nothing ambient.** No file system, no network, no clock: a program can only use the operations the host
  registered.

## Write it once, use it everywhere

Operations are grouped into **interfaces** that anyone can implement. A generic function like `search_tags` works
with every provider that implements the tagging interface, including ones installed later. A notes app and a git
plugin, written by different people, both become searchable by tag without either knowing about the other, or
about the code that searches them. The [example](example.md) shows this step by step.

## Small enough to understand

Lisse is a little functional language: values, functions, records, tagged values, `match`, `do` blocks, types
that are ordinary values. The whole language has two implementations, Python and JavaScript, that agree on a
canonical JSON form of programs, so a program written or built in one runs in the other. Providers can be
written in Python, JavaScript or Rust, in the same process or in another one.

It is a library, not a platform: no server to run, no dependencies, no build step. You embed it where your
operations already live.

## When not to use it

If clients only ever read and write records, plain endpoints are simpler. Lisse earns its place when clients
need to combine operations: automations, scripts written by users, AI agents, integrations between apps that
don't know each other, or anything where you'd otherwise keep adding endpoints for each new combination.

Next: [the quickstart](quickstart.md).
