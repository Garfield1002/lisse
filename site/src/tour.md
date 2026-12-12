title: A five-minute tour — Lisse
# A five-minute tour

<p class="lead">Six short steps, from one call to a program you can send anywhere. Each step adds one idea.</p>

The examples run against a small demo with two apps. A **notes app** has three notes (“Q3 budget”, “Team offsite”
and “Pizza dough”), and a **bookmarks app** has two links. Each app exposes a few operations to Lisse. The demo is
[one short Python file](../examples/tour/demo.py), and the [playground](repl.md) runs the same demo in your
browser, so you can paste any example there.

## 1. Call an operation

```lisse demo
notes.search({query: "budget"})
// => [ref("Note", "q3"), ref("Note", "offsite")]
```

`notes.search` is an operation the notes app exposes. Its argument is a record: `{query: "budget"}`. It answers
with **references**. `ref("Note", "q3")` names a note the way a URL names a page: it is just data, and holding one
grants nothing.

## 2. Combine operations

```lisse demo
do {
  hits <- notes.search({query: "budget"});
  titles <- traverse(hits, h => notes.title({of: h}));
  titles
}
// => ["Q3 budget", "Team offsite"]
```

A `do` block runs steps in order. `name <- step` runs a step and names its result. `traverse(list, f)` runs a step
for each item and collects the results. The last line is the answer.

**Why it matters:** the client sends this whole block at once, and it runs next to the data. One request does
the job, with no new “search and list titles” endpoint on the server.

## 3. Change things

```lisse demo
do {
  hits <- notes.search({query: "budget"});
  _ <- traverse(hits, h => notes.tag({of: h, tag: "money"}));
  tagged <- notes.find({tag: "money"});
  tagged
}
// => [ref("Note", "q3"), ref("Note", "offsite")]
```

Steps can write as well as read. `_ <-` runs a step whose result you don't need. This is the program from the
[home page](index.md): one search, a tag per note, and a lookup, all in one request.

## 4. Write it once for every app

Both apps let you tag things, and both implement a shared **interface** called `tags:Taggable`. Neither knows
about the other. Code written for the interface works with both:

```lisse demo
do {
  apps <- interfaces.discover("tags:Taggable", {tag: "finance"});
  found <- traverse(apps, app => app.find({tag: "finance"}));
  concat(found)
}
// => [ref("Link", "sheet"), ref("Note", "q3")]
```

`interfaces.discover` finds every app that implements the interface. The program names neither app: install a
third app that speaks `tags:Taggable` and the same code finds its items too. You can make it a function:

```lisse demo
let tagged = tag => do {
  apps <- interfaces.discover("tags:Taggable", {tag: tag});
  found <- traverse(apps, app => app.find({tag: tag}));
  concat(found)
};
tagged("recipes")
// => [ref("Link", "pasta"), ref("Note", "pizza")]
```

## 5. The host decides every step

So far the client was `alice`, who may do anything. The demo has other clients, each with a **policy**: a
function that sees each step before it runs and answers `auth.allow`, `auth.ask` or `auth.deny`. Here is
`reader`'s policy:

```lisse
let reader = r => if r.action == "read" then auth.allow else auth.deny;
[reader({action: "read"}), reader({action: "tag"})]
// => [#allow, #deny]
```

Run as `reader`, a program that tags a note stops before the notes app is called:

```lisse demo reader
notes.tag({of: ref("Note", "pizza"), tag: "dinner"})
// => fault denied
```

The request `r` a policy sees says who is asking, which operation, which resources and with which arguments. The
policy is consulted for each step at the moment that step would run, so a decision can depend on the actual
resources.

Searches respect it too. The `private` client may not see the offsite note, so a search doesn't return it:

```lisse demo private
notes.search({query: "budget"})
// => [ref("Note", "q3")]
```

The app asked the policy before opening each note. It skipped the hidden one; it did not read it and then filter
it out.

A policy can also answer **ask**: allowed, but only with the user's approval. The `careful` client's policy asks
before any write. `extension.sudo` shows the user what a computation will do, asks once, and then runs it:

```lisse demo careful
extension.sudo(notes.tag({of: ref("Note", "pizza"), tag: "dinner"}))
// => null
```

Without `sudo`, the same tag is refused. With it, a `deny` stays a deny: nothing turns a refusal into an
approval.

## 6. Programs are data

Building a program does nothing. The host gets a **plan** that it can look at before running anything:

```python run
from examples.tour.demo import runtime
rt, clients = runtime()

plan = rt.run('notes.tag({of: ref("Note", "pizza"), tag: "dinner"})')    # nothing has run yet
print(rt.inspect(plan)["known"][0]["cmd"])                              # -> notes.tag
print(rt.execute(plan, context=clients["alice"]))                       # -> None
```

A program also has a plain JSON form, so a client can build it in one place and send it to another. The JSON
carries no permissions. Whoever runs it decides, with their own policies:

```python run
import json, lisse

print(json.dumps(lisse.Runtime().parse('notes.search({query: "budget"})')))
# -> [["get", "notes", ["quote", "search"]], {"query": ["quote", "budget"]}]
```

The same JSON runs in Python and in JavaScript.

## What you've seen

<ol class="flow">
<li><strong>Operations</strong>Apps expose them. A call returns data and references.</li>
<li><strong>Programs</strong>Clients combine operations with <code>do</code>, and send the whole thing once.</li>
<li><strong>Interfaces</strong>Generic code works with every app that implements them.</li>
<li class="key"><strong>Policies</strong>Every step is checked before it runs: allow, ask or deny.</li>
</ol>

Next:

- [How Lisse works](concepts.md): the ideas behind what you just saw.
- [The language](language.md): records, functions, `match`, types. The pure part, with no apps involved.
- [Expose your operations](providers.md): turn your own app into one of the apps above.
