# Examples

Every example runs from the repository root with Python 3 and its standard library only, except where noted.

| Example | What it shows | Needs |
| --- | --- | --- |
| [`tour/`](tour/demo.py) | the site's tour: a notes app and a bookmarks app, five client policies | Python (or Node for `demo.js`) |
| [`notes/`](notes/run.py) | the [worked example](../site/src/example.md): one HTTP endpoint, a third-party module, a git plugin | Python, `git` |
| [`demo/`](demo/run.py) | generic consumers over providers in two languages, in and out of process | Python; Cargo for the Rust provider (skipped without it) |
| [`files/`](files/server.py) | a file explorer: a Lisse UX experience over the coreutils `fs` provider, served to a web page | Python, Cargo, a file system with user xattrs for tags |
| [`chats/`](chats/server.py) | LLM chats with the same web page, shared search and tagging; also files **and** chats in one runtime | Python; Cargo for the combined mode |

```sh
python3 examples/notes/run.py          # tagging, a denied deletion, then a git plugin that joins later
python3 examples/demo/run.py
```

## Files, Chats and the combined experience

The three share one web frontend (`files/index.html`) and one server loop (`files/server.py`). Each server binds
to `127.0.0.1` only and runs every read and action under one policy, picked with `--as owner` or `--as guest`:

- **owner**: reads, creates and tags freely; renaming and deleting ask for approval in the page; `chmod` is refused.
- **guest**: reads and searches only; every write is denied. In Chats, a guest also doesn't see the hidden projects
  (`--hide`, by default `journal`): not in listings, search or tag browsing.

Build the file system provider once (the Files and combined servers start it as a subprocess):

```sh
cargo build --manifest-path coreutils/Cargo.toml -p cu-fs
```

**Files.** Point it at any folder; it never leaves it. A small sample:

```sh
mkdir -p /tmp/lisse-files/docs && echo "Q3 budget: 40k" > /tmp/lisse-files/docs/budget.md
python3 examples/files/server.py /tmp/lisse-files --as owner          # http://127.0.0.1:8766/
```

Tags, ratings and comments on files are stored in user extended attributes, so the folder must be on a file system
that keeps them (ext4, tmpfs).

**Chats.** The first run seeds the data folder with [`chats/corpus.py`](chats/corpus.py) (four projects, one of
them empty, multi-turn chats with code and accents). Without `--data` the folder is `$LISSE_CHATS`, else
`$XDG_DATA_HOME/lisse-chats` (`~/.local/share/lisse-chats`), so pass a scratch folder to try it:

```sh
python3 examples/chats/server.py --data /tmp/lisse-chats --as owner   # http://127.0.0.1:8770/
python3 examples/chats/server.py --data /tmp/lisse-chats --as guest --port 8771
```

**Files and chats together.** One search box and one tag browser over both, with the policies of
[`chats/combined.lis`](chats/combined.lis):

```sh
python3 examples/chats/server.py --data /tmp/lisse-chats --files /tmp/lisse-files --as owner
```

Try, as the owner: search `budget` (one file, two chats); tag a chat from its *metadata* panel, then search
`tag:dessert` or open *Tags*. As a guest: the same search answers (minus the hidden journal), and tagging is denied.

The servers also answer plain HTTP (the page sends `X-Lisse: 1`; requests without it are refused):

```sh
curl -s -H 'X-Lisse: 1' -d '{"path": ["search", "search"], "values": {"query": "budget"}}' \
  http://127.0.0.1:8770/api/perform
```

Tests: `python3 -m unittest discover -s examples/files/tests` and `... -s examples/chats/tests` (the `Both` class
covers the combined mode as owner and guest; it is skipped if `cu-fs` isn't built). What the two rounds of
integration found is in [`files/findings/ROUND2.md`](files/findings/ROUND2.md) and
[`chats/FINDINGS.md`](chats/FINDINGS.md).
