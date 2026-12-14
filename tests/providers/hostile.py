"""A raw version-1 provider that breaks the protocol on purpose. argv[1] = mode:
listid / listin / listcell: an answer, a call or a cell whose id is a list; badman: a manifest with an operation
that has no name; bigline <bytes>: an answer line that long; cell: an answer that is a cell, sent 0.3 s late (after a
cancel crosses it), and an "unwatch" recorded on stderr."""
import json
import sys
import threading
import time

mode = sys.argv[1]
inp, out = sys.stdin.buffer, sys.stdout.buffer
lock = threading.Lock()


def send(m):
    with lock:
        out.write(json.dumps(m).encode() + b"\n")
        out.flush()


man = {"id": "org.test.hostile", "namespace": "h", "version": "1", "protocol": 1, "concurrent": True,
       "cancel": True, "resource_types": [], "implements": [],
       "operations": [{"name": "go", "kind": "effect", "input": "{}", "output": "Any", "action": "h.go"}]}
if mode == "badman":
    man["operations"].append({"kind": "effect"})
for line in inp:
    m = json.loads(line)
    if "cancel" in m and "method" not in m or "reply" in m:
        continue
    if m.get("method") == "describe":
        send({"id": m["id"], "result": man})
    elif m.get("method") == "unwatch":
        sys.stderr.write(f"unwatch {m['cell']}\n")
        sys.stderr.flush()
        send({"id": m["id"], "result": None})
    elif mode == "listid":
        send({"id": [m["id"]], "result": 1})
    elif mode == "listin":
        send({"call": 1, "in": [m["id"]], "method": "allows", "action": "x", "type": "T", "ref": "a"})
        send({"id": m["id"], "result": "still served"})
    elif mode == "listcell":
        send({"id": m["id"], "cell": [1], "value": 0})
    elif mode == "bigline":
        with lock:
            out.write(b'{"id": %d, "result": "%s"}\n' % (m["id"], b"A" * int(sys.argv[2])))
            out.flush()
    elif mode == "cell":
        threading.Timer(0.3, send, [{"id": m["id"], "cell": 1, "value": 0}]).start()
    else:
        send({"id": m["id"], "result": "ok"})
