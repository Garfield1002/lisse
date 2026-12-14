"""The notes app, as a provider: in-memory notes {id: {title, text, tags}}, each one a Note resource."""
import lisse
from lisse.host import RefValue


def sample():
    return {"q3-budget": {"title": "Q3 budget", "text": "Budget: 40k, travel included.", "tags": {"planning"}},
            "offsite": {"title": "Team offsite", "text": "Venue in May; budget to confirm.", "tags": set()},
            "pizza": {"title": "Pizza dough", "text": "Flour, water, salt, yeast.", "tags": {"recipes"}}}


def provider(notes, log):
    """log gets one line per handler call: what the app was actually asked to do."""
    p = lisse.Provider("org.example.notes", namespace="notes")
    p.resource_type("Note")

    def note(of):
        if of.ref not in notes:
            raise lisse.Fault("not_found", f"no note {of.ref}")
        return notes[of.ref]

    def readable(ctx):                  # the notes this context may read: a domain operation sees no others
        return [i for i in sorted(notes) if ctx.allows("notes.read", RefValue("Note", i))]

    @p.effect(input="{query: Str}", output="List<{ref: Ref<Note>, title: Str}>",
              authorization={"action": "notes.read"}, domain=True, readonly=True)
    def search(ctx, query):
        log.append(f"notes.search {query!r}")
        q = query.casefold()
        return [{"ref": RefValue("Note", i), "title": notes[i]["title"]} for i in readable(ctx)
                if q in (notes[i]["title"] + " " + notes[i]["text"]).casefold()]

    @p.effect(input="{of: Ref<Note>}", output="{title: Str, text: Str, tags: List<Str>}",
              authorization={"action": "notes.read", "target": "of"}, readonly=True)
    def read(ctx, of):
        log.append(f"notes.read {of.ref}")
        n = note(of)
        return {"title": n["title"], "text": n["text"], "tags": sorted(n["tags"])}

    @p.effect(input="{of: Ref<Note>, tag: Str}", output="Null", authorization={"action": "notes.tag", "target": "of"})
    def tag(ctx, of, tag):
        log.append(f"notes.tag {of.ref} {tag}")
        note(of)["tags"].add(tag)

    @p.effect(input="{of: Ref<Note>}", output="Null", authorization={"action": "notes.delete", "target": "of"})
    def delete(ctx, of):
        log.append(f"notes.delete {of.ref}")
        note(of)
        del notes[of.ref]

    @p.effect(input="{of: Ref<Note>}", output="List<Str>", authorization={"action": "notes.read", "target": "of"}, readonly=True)
    def tags(ctx, of):
        log.append(f"notes.tags {of.ref}")
        return sorted(note(of)["tags"])

    @p.effect(input="{tag: Str}", output="List<Ref<Note>>", authorization={"action": "notes.read"}, domain=True, readonly=True)
    def find(ctx, tag):
        log.append(f"notes.find {tag!r}")
        return [RefValue("Note", i) for i in readable(ctx) if tag in notes[i]["tags"]]

    # the notes app speaks the third-party tagging interfaces (tags.lis)
    p.implements("Note", "tags:Taggable", {"tags": "tags", "add": "tag", "find": "find"})
    return p
