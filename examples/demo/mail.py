"""A mail provider, run as a separate process over the provider protocol: `python3 mail.py ACCOUNT AUDITFILE`."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
import lisse                      # noqa: E402
from lisse.sdk import serve       # noqa: E402

account, audit = sys.argv[1], sys.argv[2]
MAILS = {"work": ["Q3 research plan", "lunch on Friday"], "personal": ["research for the holiday"]}[account]
p = lisse.Provider(f"org.example.mail.{account}", namespace=f"mail_{account}")


@p.effect(input="{query: Str}", output="List<{ref: Any, title: Str}>", authorization={"action": "search"},
          domain=True)
def search(ctx, query):
    with open(audit, "a") as f:
        f.write(f"mail.{account}: search {query!r}\n")
    return [{"ref": {"type": "Mail", "ref": f"{account}/{i}"}, "title": m} for i, m in enumerate(MAILS)
            if query in m]


p.implements("Mailbox", "std.search:Searchable", {"search": "search"})
serve(p)
