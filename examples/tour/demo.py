"""The demo behind the site's tour (site/src/tour.md): two small apps that expose operations to Lisse, and a few
clients with different policies. examples/tour/demo.js is the same demo in JavaScript, for the playground; the
site's tests run every tour example in both and compare.

    from examples.tour.demo import runtime
    rt, clients = runtime()
    print(lisse.show(rt.execute(rt.run('notes.search({query: "budget"})'), context=clients["alice"])))
"""
import lisse
from lisse import RefValue as Ref


def notes_app(notes):
    """Notes: search them, read a title, tag them, delete them."""
    app = lisse.Provider("org.example.notes", namespace="notes")
    app.resource_type("Note")

    def visible(ctx):                   # a search only ever looks at the notes this client may read
        return [i for i in notes if ctx.allows("read", Ref("Note", i))]

    @app.effect(input="{query: Str}", output="List<Ref<Note>>", authorization={"action": "read"}, domain=True)
    def search(ctx, query):
        q = query.lower()
        return [Ref("Note", i) for i in visible(ctx) if q in (notes[i]["title"] + " " + notes[i]["text"]).lower()]

    @app.effect(input="{of: Ref<Note>}", output="Str", authorization={"action": "read", "target": "of"})
    def title(ctx, of):
        return note(notes, of)["title"]

    @app.effect(input="{of: Ref<Note>, tag: Str}", output="Null", authorization={"action": "tag", "target": "of"})
    def tag(ctx, of, tag):
        note(notes, of)["tags"].add(tag)

    @app.effect(input="{tag: Str}", output="List<Ref<Note>>", authorization={"action": "read"}, domain=True)
    def find(ctx, tag):
        return [Ref("Note", i) for i in visible(ctx) if tag in notes[i]["tags"]]

    @app.effect(input="{of: Ref<Note>}", output="Null", authorization={"action": "delete", "target": "of"})
    def delete(ctx, of):
        note(notes, of)
        del notes[of.ref]

    app.implements("Note", "tags:Taggable", {"find": "find", "add": "tag"})
    return app


def bookmarks_app(links):
    """Bookmarks, written by someone else: it speaks the same tagging interface."""
    app = lisse.Provider("org.example.bookmarks", namespace="bookmarks")
    app.resource_type("Link")

    @app.effect(input="{tag: Str}", output="List<Ref<Link>>", authorization={"action": "read"}, domain=True)
    def tagged(ctx, tag):
        return [Ref("Link", i) for i in links if tag in links[i]["tags"] and ctx.allows("read", Ref("Link", i))]

    @app.effect(input="{of: Ref<Link>, tag: Str}", output="Null", authorization={"action": "tag", "target": "of"})
    def label(ctx, of, tag):
        note(links, of)["tags"].add(tag)

    app.implements("Link", "tags:Taggable", {"find": "tagged", "add": "label"})
    return app


def note(table, of):
    if of.ref not in table:
        raise lisse.Fault("not_found", f"no {of.type} {of.ref}")
    return table[of.ref]


POLICIES = {
    "alice": "auth.allow_all",                                                  # may do anything
    "reader": 'r => if r.action == "read" then auth.allow else auth.deny',      # may only read
    "private": 'r => if r.resources == [ref("Note", "offsite")] then auth.deny else auth.allow',
    "notes_only": 'r => if r.provider == "org.example.notes" then auth.allow else auth.deny',
    "careful": 'r => if r.action == "read" then auth.allow else auth.ask',     # writes need the user's approval
}


def runtime(approve=lambda request: True, modules=None):
    """A fresh runtime with both apps and their sample data, and one context per client in POLICIES. modules: a
    module loader, as for lisse.Runtime."""
    notes = {"q3": {"title": "Q3 budget", "text": "Budget: 40k, travel included.", "tags": {"finance"}},
             "offsite": {"title": "Team offsite", "text": "Venue in May; budget to confirm.", "tags": set()},
             "pizza": {"title": "Pizza dough", "text": "Flour, water, salt, yeast.", "tags": {"recipes"}}}
    links = {"sheet": {"title": "Budget spreadsheet", "tags": {"finance"}},
             "pasta": {"title": "Fresh pasta", "tags": {"recipes"}}}
    rt = lisse.Runtime(modules=modules)
    rt.register(notes_app(notes))
    rt.register(bookmarks_app(links))
    return rt, {name: rt.create_context(name, policy, approve=approve) for name, policy in POLICIES.items()}
