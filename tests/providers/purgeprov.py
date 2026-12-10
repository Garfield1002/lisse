import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
from lisse.extension import Provider
from lisse.host import RefValue
from lisse.sdk import serve
p = Provider("org.example.store", namespace="store")
p.resource_type("Item")
@p.effect(input="{names: List<Str>}", output="List<Str>", authorization={"action": "purge"}, domain=True)
def purge(ctx, names):
    gone = []
    for n in names:
        if ctx.allows("delete", RefValue("Item", n)):
            print("DELETED", n, "for", ctx.principal, file=sys.stderr, flush=True)
            gone.append(n)
    return gone
serve(p)
