title: Write generic code — Lisse
# Write generic code

<p class="lead">An interface lets code work with every app that implements it, including apps written later by
someone else. This is how independent apps compose in Lisse.</p>

## What an interface is

An interface is a name and a set of operations. In the [tour](tour.md), `tags:Taggable` has two:

| operation | does |
|---|---|
| `find({tag})` | everything tagged `tag` |
| `add({tag})` | tags one resource |

Nobody has to register the interface itself. It is an agreement: a provider that implements `tags:Taggable` for
its resources promises operations with these shapes. By convention the name is `module:Name`, after the module that
documents it (`tags` here).

## Implementing one

A provider maps the interface's operations to its own, for one of its resource types:

```python
notes_app.implements("Note", "tags:Taggable", {"find": "find", "add": "tag"})
bookmarks_app.implements("Link", "tags:Taggable", {"find": "tagged", "add": "label"})
```

The two apps name their operations differently (`notes.tag`, `bookmarks.label`). Through the interface, both
are simply `add`. A provider can implement an interface for a resource type it doesn't own too: an adapter for
someone else's data.

## Using one: `resolve` and `discover`

When you **have a reference**, `interfaces.resolve` gives you its implementation, with the reference already filled
in:

```lisse demo
do {
  t <- interfaces.resolve("tags:Taggable", ref("Link", "pasta"));
  _ <- t.add({tag: "dinner"});
  found <- bookmarks.tagged({tag: "dinner"});
  found
}
// => [ref("Link", "pasta")]
```

`t.add({tag: "dinner"})` became `bookmarks.label({of: ref("Link", "pasta"), tag: "dinner"})`. The code would be
the same for a note.

When you **want everything**, `interfaces.discover` gives every implementation that the client may use with the
given arguments:

```lisse demo
do {
  apps <- interfaces.discover("tags:Taggable", {tag: "finance"});
  found <- traverse(apps, app => app.find({tag: "finance"}));
  concat(found)
}
// => [ref("Link", "sheet"), ref("Note", "q3")]
```

Discovery asks the policy. Under a client that may only use the notes app, the bookmarks app isn't skipped
after the fact: it is never called at all.

```lisse demo notes_only
do {
  apps <- interfaces.discover("tags:Taggable", {tag: "finance"});
  found <- traverse(apps, app => app.find({tag: "finance"}));
  concat(found)
}
// => [ref("Note", "q3")]
```

Precisely: `discover(I, args)` keeps the implementations whose operations that accept exactly `args` the policy
allows. Here only `find` accepts `{tag}`, so only `find` is checked. Each later call is decided again.

## Ship generic code as a module

A module is a file of `let` declarations that programs use by name. Generic code usually lives in one, written
by someone who owns no data at all:

```python run
import lisse
from examples.tour.demo import runtime

tags = '''
let tagged = tag => do {
  apps <- interfaces.discover("tags:Taggable", {tag: tag});
  found <- traverse(apps, app => app.find({tag: tag}));
  concat(found)
};
'''
rt, clients = runtime(modules=lisse.DictLoader({"tags": tags}))
print(lisse.show(rt.execute(rt.run('tags.tagged("recipes")'), context=clients["alice"])))
# -> [ref("Link", "pasta"), ref("Note", "pizza")]
```

`lisse.DirectoryLoader(path)` reads modules from `name.lis` files instead. Loading a module never performs an
operation.

## When two apps implement the same thing

If two providers implement one interface for the same resource type, `resolve` can't guess: it fails with the
fault `ambiguous`. The host chooses, explicitly:

```python
rt.prefer("tags:Taggable", "Note", "org.example.notes")
```

The order in which providers were registered never decides, so installing a new plugin can't silently take over.

## Interfaces with types and laws

An interface can also be declared as a value, with the types of its operations and **laws**: small Lisse checks
that every implementation should pass. The standard library declares three this way:

| interface | operations | law |
|---|---|---|
| `interfaces.Readable` (`std.content:Readable`) | `get()` gives text | reading twice gives the same text |
| `interfaces.Writable` (`std.content:Writable`) | `set({text})` | a set succeeds |
| `interfaces.Editable` (`std.content:Editable`) | both | after `set({text})`, `get()` gives `text` |

Resolving a typed interface checks the implementation's shape. `interfaces.laws(I, ref, sample)` runs every law
against one implementation, which makes it a shared conformance test. Details are in
[spec/composition.md](../spec/composition.md) (§5).

<div class="planned">
<p>The standard catalogue of interfaces is still provisional: only the three above are in <code>std</code>, and
which others become standard is an open question (<a href="status.html">what works today</a>).</p>
</div>

## The full story

[The worked example](example.md) builds this end to end: a notes app, a third-party tagging module, an HTTP
server with one endpoint, and a git plugin that joins later without any change to the rest.

Next: [send programs anywhere](portable.md).
