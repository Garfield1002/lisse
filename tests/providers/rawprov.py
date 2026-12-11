"""A provider speaking the protocol by hand (no SDK): it logs how each write reached it ("frame N" for a raw byte
frame, "json" for an item in JSON), so a test sees what the host actually sent. argv: LOG, and "frames" to
advertise write_frames in its manifest."""
import json
import sys

log = open(sys.argv[1], "a", buffering=1)
frames = "frames" in sys.argv[2:]
inp, out = sys.stdin.buffer, sys.stdout.buffer


def send(m):
    out.write(json.dumps(m).encode() + b"\n")
    out.flush()


man = {"id": "org.example.raw", "namespace": "raw", "version": "1",
       "operations": [{"name": "sink", "kind": "effect", "input": "{}", "output": "Any", "action": "w",
                       "targets": [], "domain": False, "doc": ""}],
       "resource_types": [], "implements": []}
if frames:
    man["write_frames"] = True
while True:
    line = inp.readline()
    if not line:
        break
    m = json.loads(line)
    meth = m.get("method")
    if meth == "describe":
        send({"id": m["id"], "result": man})
    elif meth == "invoke":
        send({"id": m["id"], "stream": 1, "direction": "writer"})
    elif meth == "write":
        if "bytes" in m:
            data = inp.read(m["bytes"])
            log.write(f"frame {len(data)} {data.decode(errors='replace')}\n")
        else:
            log.write(f"json {json.dumps(m['item'])}\n")
        send({"id": m["id"], "result": None})
    else:
        log.write(f"{meth}\n")
        send({"id": m["id"], "result": None})
