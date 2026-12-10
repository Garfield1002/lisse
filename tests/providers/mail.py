"""A mail provider run as a protocol process (tests): `python3 mail.py ACCOUNT LOG`; each search is logged."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
from lisse.extension import Provider        # noqa: E402
from lisse.sdk import serve                  # noqa: E402

account, log = sys.argv[1], sys.argv[2]
MAILS = {"work": ["research plan", "lunch"], "personal": ["research diary"]}[account]
p = Provider(f"org.example.mail.{account}", namespace=f"mail_{account}")


@p.effect(input="{query: Str}", output="List<{ref: Any, title: Str}>", authorization={"action": "search"},
          domain=True)
def search(ctx, query):
    with open(log, "a") as f:
        f.write(f"mail.{account}.search {query}\n")
    return [{"ref": {"type": "Mail", "ref": f"{account}/{i}"}, "title": m} for i, m in enumerate(MAILS) if query in m]


p.implements("Mailbox", "std.search:Searchable", {"search": "search"})
serve(p)
