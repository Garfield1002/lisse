# Changelog

## v0.1.0 — the experimental baseline (2026-12-16)

Tag `v0.1.0`, commit `eef4961b3a868d8d2b78d231987228c398ef07a3`.

The first tagged release: a reproducible snapshot of Lisse that shows portable programs, policy enforcement and
provider composition, to measure [v0.2](plan/v0.2.md) against. **Everything is experimental**: v0.2 may change
any API, the syntax, the standard library, the provider protocol and the canonical JSON form
([versions and stability](site/src/status.md#versions-and-stability)).

### Install

```sh
pip install git+https://github.com/Garfield1002/lisse@v0.1.0        # Python, standard library only
# JavaScript: js/lisse.bundle.js from the tag (one file, Node or a browser; no npm package)
# Rust providers, in Cargo.toml:
#   lisse-provider = { git = "https://github.com/Garfield1002/lisse", tag = "v0.1.0" }
```

### What is in it

- **The language**, in Python and JavaScript, agreeing on one canonical JSON form: parser, evaluator, types as
  values and contracts, dictionaries and `do`, modules, value encoding (closures, graphs, types), and a text library
  (regular expressions, Unicode text, parser combinators, civil time).
- **The extension library**: providers, contexts and policies (`allow`, `ask`, `deny`), `restrict`, `sudo`,
  audit, interfaces with discovery and laws, async tasks, streams and watches, runtime resources and handles,
  resource hierarchies and conversions, nested provider calls with authority modes and grants.
- **Out-of-process providers** over the [provider protocol](docs/PROTOCOL.md) (version 1): a Python host
  (`ProcessProvider`), and SDKs for providers in Python (`lisse.sdk.serve`) and Rust (`lisse-provider`).
- **Lisse UX** ([spec/ux.md](spec/ux.md)): experiences as values (group, information, collection, action) with
  per-action availability and paging, interpreted by any frontend; a generic web frontend in the examples.
- **Experiments built on it**: six Rust coreutils providers with generic consumers, shared indexing and tagging
  modules, a file explorer and an LLM chats browser sharing one search and one tag browser
  ([examples](examples/README.md)).
- **Documentation**: [the site](https://garfield1002.github.io/lisse/), whose runnable samples are tests, and the
  [specifications](spec/).

### Known limitations

See [what works today](site/src/status.md) and the [open questions](docs/dev/OPEN-QUESTIONS.md). In short: no
packages on PyPI, npm or crates.io; JavaScript hosts in-process providers only; no `Stream<T>`/`Watch<T>` types;
bytes and live values can't be encoded; approvals can't show a provider's nested calls; policy decisions aren't
cached; programs aren't transactions (a later refusal leaves earlier writes done:
[partial writes](site/src/policies.md#partial-writes)).

### Verification

All suites pass from a clean checkout of the tagged commit: 731 core tests, 1050 conformance cases in JavaScript,
33 Rust SDK and 31 coreutils Rust tests, 313 coreutils integration, 314 Files and 69 Chats tests. Details, tool
versions and the benchmark baseline: [plan/v0.1-verification.md](plan/v0.1-verification.md).
