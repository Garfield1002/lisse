import sys, os, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
from lisse.extension import Provider
from lisse.host import RefValue
from lisse.sdk import serve
ns = sys.argv[1]
p = Provider("org.example." + ns, namespace=ns)
p.resource_type("S" + ns)
@p.pure(input="{s: Str}", output="Str")
def shout(s): return s.upper()
@p.effect(input="{query: Str}", output="List<Str>", authorization={"action": "search"}, domain=True)
def search(ctx, query):
    time.sleep(0.3)
    return [n for n in ("a",) if ctx.allows("content.read", RefValue("S" + ns, n))]
serve(p)
