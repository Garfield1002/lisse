# usage: python3 mkast.py sources.json out.json   (sources: {"sources": {name: src}, "types": [src...]})
import sys, json
import os; sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
import lisse
from lisse.host import Host, allow_all, read_type, REF
from lisse.encoding import encode
src = json.load(open(sys.argv[1]))
h = Host(authorize=allow_all, domain={"File": ["File"], "Session": ["Session"]})
env = {"ref": REF, "Ref": h.values()["Ref"]}
out = {"sources": {k: lisse.parse(v) for k, v in src["sources"].items()},
       "types": {s: encode(read_type(s, s, env))["value"] for s in src.get("types", [])}}
open(sys.argv[2], "w").write(lisse.dumps(out))
