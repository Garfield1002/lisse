"""A provider whose answer is one long JSON line (argv: its length in characters)."""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
from lisse.extension import Provider
from lisse.sdk import serve
n = int(sys.argv[1])
p = Provider("org.example.big", namespace="big")
@p.effect(output="Str", authorization={"action": "r"})
def text(ctx): return "x" * n
serve(p)
