"""Reference ids (spec/composition.md §1.1): a reference's id is a *reference datum*: a Str, Num, Bool, Null, Bytes,
a List or record of reference data, or another reference. One module so every boundary (Lisse values, host data,
the value envelope, the provider wire, show) reads and writes ids the same way."""

import base64
import json

from .values import Fault, describe, well_formed, norm

ID_DEPTH = 64           # how deep a reference id may nest (records, lists and references inside it)


def _bytes_cls():
    from .extension import Bytes
    return Bytes


def _ref_cls():
    from .host import RefValue
    return RefValue


def check_id(x, what="ref(type, id)", depth=0):
    """A Lisse value as a reference id: a fresh copy (ids are immutable data), or the fault `type`."""
    if depth > ID_DEPTH:
        raise Fault("type", f"{what}: a reference id nests more than {ID_DEPTH} levels")
    t = type(x)
    if x is None or t is bool or t is str:
        return x
    if t is int or t is float:
        return norm(x)
    if t is list:
        return [check_id(y, what, depth + 1) for y in x]
    if t is dict:
        return {k: check_id(v, what, depth + 1) for k, v in x.items()}
    Bytes, RefValue = _bytes_cls(), _ref_cls()
    if t is Bytes:
        return x
    if t is RefValue:
        return RefValue(x.type, check_id(x.ref, what, depth + 1))
    raise Fault("type", f"{what}: an id is reference data (Str, Num, Bool, Null, Bytes, a List or record of them, "
                f"or a Ref), got {describe(x)}")


def from_host(x, where, depth=0):
    """Host data (a handler's, a canonicalizer's) as a reference id: bytes become Bytes, RefValues stay references
    (their ids read the same way). Anything else is the host's fault (contract)."""
    if depth > ID_DEPTH:
        raise Fault("contract", f"{where}: a reference id nests more than {ID_DEPTH} levels")
    t = type(x)
    if x is None or t is bool:
        return x
    if t is str:
        return well_formed(x)
    if t is int or t is float:
        try:
            return norm(x)
        except Fault:
            raise Fault("contract", f"{where}: a reference id holds a number Lisse can't represent") from None
    if t is list or t is tuple:
        return [from_host(y, where, depth + 1) for y in x]
    if t is dict:
        out = {}
        for k, v in x.items():
            if type(k) is not str:
                raise Fault("contract", f"{where}: a reference id's record keys are strings")
            out[well_formed(k)] = from_host(v, where, depth + 1)
        return out
    Bytes, RefValue = _bytes_cls(), _ref_cls()
    if t is bytes or t is bytearray:
        return Bytes(x)
    if t is Bytes:
        return x
    if t is RefValue:
        if type(x.type) is not str or not x.type:
            raise Fault("contract", f"{where}: a nested reference's type is a non-empty Str")
        return RefValue(well_formed(x.type), from_host(x.ref, where, depth + 1))
    raise Fault("contract", f"{where}: a reference id is reference data, got a Python {t.__name__}")


def to_host(x):
    """A copy of an id for host code (records and lists rebuilt; Bytes as Bytes, references as RefValues)."""
    t = type(x)
    if t is list:
        return [to_host(y) for y in x]
    if t is dict:
        return {k: to_host(v) for k, v in x.items()}
    RefValue = _ref_cls()
    if t is RefValue:
        return RefValue(x.type, to_host(x.ref))
    return x


def key(x):
    """A hashable key equal for equal ids (for caches and handle tables)."""
    t = type(x)
    if t is list:
        return ("L",) + tuple(key(y) for y in x)
    if t is dict:
        return ("R",) + tuple((k, key(x[k])) for k in sorted(x))
    if t is bool:
        return ("B", x)
    if t is int or t is float:
        return ("N", norm(x))
    Bytes, RefValue = _bytes_cls(), _ref_cls()
    if t is Bytes:
        return ("b", x.data)
    if t is RefValue:
        return ("ref", x.type, key(x.ref))
    return ("S", x) if t is str else ("0",)


def nested(x, out=None):
    """The references inside an id (depth first, outermost first)."""
    out = [] if out is None else out
    t = type(x)
    if t is list:
        for y in x:
            nested(y, out)
    elif t is dict:
        for k in sorted(x):
            nested(x[k], out)
    elif t is _ref_cls():
        out.append(x)
    return out


def replace_nested(x, f):
    """The id with each reference r directly inside it (not inside another reference) replaced by f(r)."""
    t = type(x)
    if t is list:
        return [replace_nested(y, f) for y in x]
    if t is dict:
        return {k: replace_nested(v, f) for k, v in x.items()}
    if t is _ref_cls():
        return f(x)
    return x


# --------------------------------------------------------------------------------------------- the value envelope

def encode(x):
    """An id in the value format (spec/values.md): strings, numbers, booleans and null as themselves, lists as lists,
    records always as {"$record": {...}} (never read as a marker), references as {"$ref": ...}. Bytes have no value
    encoding (unencodable)."""
    t = type(x)
    if x is None or t is bool or t is int or t is float:
        return x
    if t is str:
        return well_formed(x)
    if t is list:
        return [encode(y) for y in x]
    if t is dict:
        return {"$record": {k: encode(v) for k, v in x.items()}}
    if t is _ref_cls():
        return {"$ref": {"ref": encode(x.ref), "type": well_formed(x.type)}}
    raise Fault("unencodable", "a reference whose id holds Bytes can't be encoded (it can cross the provider protocol)")


def decode(j, bad, depth=0):
    """encode's inverse; bad(message) raises the decoder's fault."""
    if depth > ID_DEPTH:
        bad("a reference id nests too deeply")
    t = type(j)
    if j is None or t is bool or t is str:
        return j
    if t is int or t is float:
        return norm(j)
    if t is list:
        return [decode(y, bad, depth + 1) for y in j]
    if t is dict and set(j) == {"$record"} and type(j["$record"]) is dict:
        return {k: decode(v, bad, depth + 1) for k, v in j["$record"].items()}
    if t is dict and set(j) == {"$ref"} and type(j["$ref"]) is dict and set(j["$ref"]) == {"type", "ref"} \
            and type(j["$ref"]["type"]) is str and j["$ref"]["type"]:
        return _ref_cls()(j["$ref"]["type"], decode(j["$ref"]["ref"], bad, depth + 1))
    bad("a reference id is reference data")


# --------------------------------------------------------------------------------------------- the provider wire

def to_wire(x):
    t = type(x)
    if t is list:
        return [to_wire(y) for y in x]
    if t is dict:
        out = {k: to_wire(v) for k, v in x.items()}
        return {"$record": out} if any(k.startswith("$") for k in x) else out
    Bytes, RefValue = _bytes_cls(), _ref_cls()
    if t is Bytes or t is bytes or t is bytearray:
        return {"$bytes": base64.b64encode(x.data if t is Bytes else bytes(x)).decode()}
    if t is RefValue:
        return {"$ref": {"ref": to_wire(x.ref), "type": x.type}}
    return x


def text(x):
    """An id as Lisse source text (show)."""
    t = type(x)
    if t is str or x is None or t is bool or t is int or t is float:
        from .show import show
        return show(x)
    if t is list:
        return "[" + ", ".join(text(y) for y in x) + "]"
    if t is dict:
        return "{" + ", ".join(f"{json.dumps(k, ensure_ascii=False)}: {text(x[k])}" for k in sorted(x)) + "}"
    Bytes, RefValue = _bytes_cls(), _ref_cls()
    if t is Bytes:
        return f"<bytes {len(x.data)}>"
    if t is RefValue:
        return f"ref({json.dumps(x.type, ensure_ascii=False)}, {text(x.ref)})"
    return f"<{describe(x)}>"
