"""A client of the functional API: it sends one computation, in one request, and gets its result.

    python3 examples/notes/client.py [URL]      (default http://127.0.0.1:8765/)
"""
import json
import os
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
import lisse                    # noqa: E402

# find the notes mentioning "budget", tag each one "finance", then list everything tagged "finance"
PROGRAM = '''do Extension {
  hits <- notes.search({query: "budget"});
  _ <- traverse(hits, h => notes.tag({of: h.ref, tag: "finance"}), Extension);
  <- tags.search_tags("finance")
}'''


def call(url, token, source):
    """Run source on the server: the result as a Lisse value, or the fault raised."""
    body = json.dumps({"lisse": 1, "expr": lisse.parse(source)}).encode()       # the program as data
    req = urllib.request.Request(url, body, {"Authorization": f"Bearer {token}",
                                             "Content-Type": "application/json"})
    with urllib.request.urlopen(req) as r:
        answer = json.load(r)
    if "fault" in answer:
        raise lisse.Fault(answer["fault"]["code"], answer["fault"]["message"])
    return lisse.Runtime().decode(answer["result"])


if __name__ == "__main__":
    url = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765/"
    print(call(url, "alice-secret", PROGRAM))
    try:
        call(url, "alice-secret", 'notes.delete({of: ref("Note", "pizza")})')
    except lisse.Fault as f:
        print("delete:", f)
