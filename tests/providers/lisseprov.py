"""A process provider declaring composites (Lisse operations the host runs) and an implements_any: tests of
docs/PROTOCOL.md "Composites" (tests/test_lisse_providers.py)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
import lisse                                 # noqa: E402
from lisse.extension import Provider        # noqa: E402
from lisse.sdk import serve                  # noqa: E402

TEXTS = {"a": "pizza recipe", "b": "train times", "c": "pizza places"}

p = Provider("t.pdocs", namespace="pdocs")
p.resource_type("PNote")


@p.effect(input="{of: Ref<PNote>}", output="Str", authorization={"action": "note.read", "target": "of"},
          readonly=True)
def read(ctx, of):
    return TEXTS[of.ref]


p.composite("search", 'x => Extension.map(pdocs.read({of: x.of}), t => if contains(t, x.query) then [x.of] else [])',
            input="{of: Ref<PNote>, query: Str}", output="List<Ref<PNote>>", readonly=True, doc="match one note")
p.composite("echo", lisse.parse("x => extension.pure(x)"))        # its source as an AST
p.implements("PNote", "std.search:Searchable", {"search": "search"})
p.implements_any("std.content:Readable", "t.size:Sized", {"size": "size"})
p.implements("PNote", "std.content:Readable", {"get": "read"})
p.composite("size", 'x => do Extension { r <- interfaces.resolve("std.content:Readable", x.of); t <- r.get(); '
                    '<- extension.pure(len(t)) }', readonly=True)

if len(sys.argv) > 1 and sys.argv[1] == "bad":     # a malformed composite entry: the host refuses the manifest
    m = p.manifest
    p.manifest = lambda: dict(m(), composites=[{"name": "broken", "source": 42}])

serve(p)
