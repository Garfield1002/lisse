"""A provider with a pure operation and a domain search (tests: reentrancy while answering a callback)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
from lisse.extension import Provider        # noqa: E402
from lisse.host import RefValue             # noqa: E402
from lisse.sdk import serve                  # noqa: E402

p = Provider("org.example.vault", namespace="vault")
p.resource_type("Secret")


@p.pure(input="{s: Str}", output="Str")
def shout(s):
    return s.upper()


@p.effect(input="{query: Str}", output="List<Str>", authorization={"action": "search"}, domain=True)
def search(ctx, query):
    return [n for n in ("a", "b") if ctx.allows("content.read", RefValue("Secret", n))]


serve(p)
