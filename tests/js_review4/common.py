import sys, json, asyncio
import os; sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
import lisse
from lisse import Fault
from lisse.extension import Provider, Cell, Reader, Writer, END, Bytes, Handle
from lisse.values import Tagged, Extension, FUNCTIONS
from lisse.host import RefValue

def show(v):
    if v is None or type(v) in (bool, int, float, str): return v
    if type(v) in (list, tuple): return [show(x) for x in v]
    if type(v) is dict: return {k: show(x) for k, x in v.items()}
    if type(v) is Tagged: return {"$tag": v.tag, "value": show(v.value)} if v.has_value else {"$tag": v.tag}
    if isinstance(v, Bytes): return {"$bytes": list(v.data)}
    if isinstance(v, (bytes, bytearray)): return {"$raw": list(v)}
    if isinstance(v, RefValue): return {"$ref": [v.type, v.ref]}
    if isinstance(v, Handle): return {"$handle": v.DESCRIBE}
    if isinstance(v, FUNCTIONS): return "$fn"
    if isinstance(v, Extension): return "$extension"
    return {"$other": type(v).__name__}

def outcome(f):
    try: return {"value": show(f())}
    except Fault as e: return {"fault": e.code, "msg": str(e)[:100]}

async def aoutcome(f):
    try: return {"value": show(await f())}
    except Fault as e: return {"fault": e.code, "msg": str(e)[:100]}

ASTS = None
def load(path):
    global ASTS
    ASTS = json.load(open(path))["sources"]
    return ASTS

def simple(ns, name, fn, output="Any", input_="{}", **kw):
    p = Provider(f"org.example.{ns}", namespace=ns)
    p.effect(name, input=input_, output=output, **kw)(fn)
    return p
