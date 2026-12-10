"""A file provider (in-process): an in-memory tree of /paths, as File resources."""
import posixpath

import lisse
from lisse.host import RefValue


def provider(tree, audit):
    p = lisse.Provider("org.example.files", namespace="files")
    p.resource_type("File", canonicalize=lambda path: posixpath.normpath("/" + path.lstrip("/")))

    @p.effect(input="{of: Ref<File>}", output="Str", authorization={"action": "content.read", "target": "of"})
    def read(ctx, of):
        audit.append(f"files: read {of.ref}")
        if of.ref not in tree:
            raise lisse.Fault("not_found", f"no file {of.ref}")
        return tree[of.ref]

    @p.effect(input="{of: Ref<File>, text: Str}", output="Null",
              authorization={"action": "content.write", "target": "of"})
    def write(ctx, of, text):
        audit.append(f"files: write {of.ref}")
        tree[of.ref] = text

    @p.effect(input="{query: Str}", output="List<{ref: Any, title: Str}>", authorization={"action": "search"},
              domain=True)
    def search(ctx, query):
        out = []
        for path in sorted(tree):
            if not ctx.allows("content.read", RefValue("File", path)):
                continue                    # outside the authorized domain: never opened
            audit.append(f"files: open {path}")
            if query in tree[path]:
                out.append({"ref": {"type": "File", "ref": path}, "title": path})
        return out

    p.implements("File", "std.content:Readable", {"get": "read"})
    p.implements("File", "std.search:Searchable", {"search": "search"})
    return p
