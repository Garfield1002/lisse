"""A provider speaking the protocol by hand that announces an enormous byte frame and then sends 3 bytes (the host
must refuse the length, not try to allocate it)."""
import json
import sys
import time

for line in sys.stdin:
    m = json.loads(line)
    sys.stdout.write(json.dumps({"id": m["id"], "bytes": 10 ** 15}) + "\n")
    sys.stdout.write("abc")
    sys.stdout.flush()
    time.sleep(30)
