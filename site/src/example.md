title: Worked example: a notes API — Lisse
# Worked example: a notes API

<p class="lead">Everything from the guides, end to end, over HTTP: an app, a third-party module, a server with one
endpoint, a client, and a plugin that joins later.</p>

A notes app exposes a few operations. A client doesn't call them one by one. It sends one Lisse program, and the
server runs it under the client's policy. Then a git plugin, written separately, joins in without any change to
the app or the client.

<ol class="flow">
<li><strong>notes.py</strong>the app: operations on notes</li>
<li><strong>tags.lis</strong>generic tagging code, by a third party</li>
<li class="key"><strong>server.py</strong>one endpoint; policies decide</li>
<li><strong>client.py</strong>one request</li>
<li><strong>git.py</strong>a plugin that joins later</li>
</ol>

All the code is in [`examples/notes`](../examples/notes/run.py) and runs with the standard library only:

```sh
python3 examples/notes/run.py                   # the whole story, printed
python3 examples/notes/server.py &               # the HTTP server ...
python3 examples/notes/client.py                 # ... and a client
```

## 1. The app: operations, not endpoints

The notes app is a provider. Each operation has Lisse types for its input and output, and says what it does to
which resource, so a policy can decide on it. `search` and `find` are *domain* operations: they only look at
notes the caller may read.

This app's `search` returns records, `{ref, title}`, so a client can show results without reading each note; a
program tags `h.ref`. (The [tour's](tour.md) smaller demo app returns bare references, so its programs tag `h`.)

<<< examples/notes/notes.py def provider

The app also implements two tagging interfaces (the last lines). It doesn't define them; a third party did.

## 2. A generic module: tags

`tags.lis` is written by someone who owns no data. It defines what a taggable thing offers, and two functions that
work with any provider implementing it:

<<< examples/notes/tags.lis

## 3. The server: one endpoint

The server has a single endpoint. The request body is a program in its canonical JSON form; the client's token
selects the context the server made for it. The program is data and carries no authority: what it may do comes
from the context's policy, decided at every step.

<<< examples/notes/server.py def app

The policies are Lisse too:

<<< examples/notes/policies.lis

## 4. The client: one request

The client writes what it wants done, parses it into canonical JSON, and sends it once:

<<< examples/notes/client.py PROGRAM

<<< examples/notes/client.py def call

The server answers with the result, `[ref("Note", "offsite"), ref("Note", "q3-budget")]`, after one search, two
tags and one lookup, all on the server. Asking it to delete a note gives the fault `denied`, and the app is never
called.

## 5. A plugin joins in

A git plugin exposes a repository's commits as `Commit` resources and implements the same tagging interface with
git's own tags. It canonicalizes references, so `HEAD`, a tag and a sha are one commit to the policy. It accepts
only those three forms: canonicalizing happens before the policy decides, so a client's text must never reach git's
revision syntax (`HEAD^{/password}` would search commit messages for a client the policy refuses).

<<< examples/notes/git.py def provider

The server registers it, and nothing else changes:

```python
rt.register(git.provider(repo, calls))
```

The same `tags.search_tags("finance")` now returns the tagged commit too:

```
-> [ref("Commit", "db782c07…"), ref("Note", "offsite"), ref("Note", "q3-budget")]
```

And under the `notes_only` policy it returns only the notes, while the git plugin's log of calls stays empty:
discovery skipped the plugin, rather than calling it and filtering the results.

## What to take from it

- The client composed `search` and `tag` into a task the server never had an endpoint for.
- The server decided every step: the policy allowed tagging and refused deleting, whatever the program said.
- Generic code (`search_tags`) worked with a provider installed after it was written.

Next: [tasks, streams and composition](advanced.md), or [embed Lisse in Python](python.md).
