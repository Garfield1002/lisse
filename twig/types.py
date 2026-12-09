"""Type cores, their text form, and runtime contracts (SPEC §3).

A contract is checked at runtime always. conform() returns the value, wrapped when the type is higher-order
(Fn -> a Contracted function, Plan -> a plan with a check node), or raises Fault("contract", ...).
"""

from .values import (Fault, Tagged, Closure, Builtin, Command, Partial, Contracted, Plan, Context, Namespace, Ref,
                     Handle, FUNCTIONS, kind, describe, is_int, is_num)

SCALARS = ("Any", "Null", "Bool", "Num", "Int", "Str", "Stream")
HANDLE_KIND = {"Watch": "watch", "Promise": "promise", "Stream": "stream"}


def type_str(t):
    """A type core as the text that parses back to it."""
    if t is None:
        return "Any"
    if isinstance(t, str):
        return t
    h = t[0]
    if h in ("List", "Map", "Option", "Known", "Plan", "Watch", "Promise"):
        return f"{h}<{type_str(t[1])}>"
    if h == "Result":
        return f"Result<{type_str(t[1])}, {type_str(t[2])}>"
    if h == "Ref":
        return "Ref" if t[1] == "Any" else f"Ref<{t[1]}>"
    if h == "Tuple":
        return "[" + ", ".join(type_str(x) for x in t[1:]) + "]"
    if h == "Record":
        props, optional, open_ = t[1], t[2], t[3]
        parts = [f"{_key(k)}{'?' if k in optional else ''}: {type_str(props[k])}" for k in props]
        if open_:
            parts.append("...")
        return "{" + ", ".join(parts) + "}"
    if h == "Fn":
        params, ret = t[1], t[2]
        if isinstance(ret, list) and ret[0] == "Plan" and len(params) == 1:
            return f"Callable<{type_str(params[0])}, {type_str(ret[1])}>"
        if len(params) == 1:
            return f"Fn<{type_str(params[0])}, {type_str(ret)}>"
        return "(" + ", ".join(type_str(p) for p in params) + ") -> " + type_str(ret)
    if h == "Tag":
        return "#" + t[1] + (f"({type_str(t[2])})" if t[2] is not None else "")
    if h == "Union":
        return " | ".join(type_str(x) for x in t[1:])
    return str(t)


def _key(k):
    return k if k.isidentifier() else '"' + k + '"'


def record_props(t):
    """(props, optional, open) of a record type, or None for Any / non-records."""
    if isinstance(t, list) and t[0] == "Record":
        return t[1], t[2], t[3]
    return None


class Conformer:
    """Checks values against types for an evaluation (cx gives fuel and the host's domain metadata)."""

    def __init__(self, cx):
        self.cx = cx

    def fail(self, where, t, v):
        raise Fault("contract", f"{where}: expected {type_str(t)}, got {describe(v)}")

    def conform(self, t, v, where):
        cx = self.cx
        cx.charge(1)
        if t is None or t == "Any":
            return v
        if isinstance(t, str):
            ok = {"Null": v is None, "Bool": isinstance(v, bool), "Num": is_num(v), "Int": is_int(v),
                  "Str": isinstance(v, str),
                  "Stream": isinstance(v, Handle) and v.kind == "stream"}.get(t)
            if ok is None:
                raise Fault("bad_core", f"unknown type {t}")
            if not ok:
                self.fail(where, t, v)
            return v
        h = t[0]
        if h == "List":
            if not isinstance(v, list):
                self.fail(where, t, v)
            return self._each(v, lambda i, x: self.conform(t[1], x, f"{where}[{i}]"))
        if h == "Tuple":
            if not isinstance(v, list) or len(v) != len(t) - 1:
                self.fail(where, t, v)
            return self._each(v, lambda i, x: self.conform(t[i + 1], x, f"{where}.{i}"))
        if h == "Map":
            if not isinstance(v, dict):
                self.fail(where, t, v)
            return self._fields(v, {k: t[1] for k in v}, where)
        if h == "Record":
            if not isinstance(v, dict):
                self.fail(where, t, v)
            props, optional, open_ = t[1], t[2], t[3]
            for k in props:
                if k not in v and k not in optional:
                    raise Fault("contract", f"{where}: missing field {k} ({type_str(t)})")
            if not open_:
                extra = [k for k in v if k not in props]
                if extra:
                    raise Fault("contract", f"{where}: unexpected field {sorted(extra)[0]} ({type_str(t)})")
            return self._fields(v, {k: props[k] for k in v if k in props}, where)
        if h in ("Option", "Known", "Result"):
            tags = {"Option": {"some": t[1], "none": False}, "Known": {"known": t[1], "unknown": "Any"},
                    "Result": {"ok": t[1], "err": t[2] if len(t) > 2 else "Any"}}[h]
            if not isinstance(v, Tagged) or v.tag not in tags:
                self.fail(where, t, v)
            pay = tags[v.tag]
            if pay is False:
                if v.has_value:
                    self.fail(where, t, v)
                return v
            if not v.has_value:
                self.fail(where, t, v)
            inner = self.conform(pay, v.value, f"{where}.{v.tag}")
            return v if inner is v.value else Tagged(v.tag, inner)
        if h == "Tag":
            if not isinstance(v, Tagged) or v.tag != t[1] or (t[2] is None) == v.has_value:
                self.fail(where, t, v)
            if t[2] is None:
                return v
            inner = self.conform(t[2], v.value, f"{where}.{v.tag}")
            return v if inner is v.value else Tagged(v.tag, inner)
        if h == "Union":
            for alt in t[1:]:
                try:
                    return self.conform(alt, v, where)
                except Fault as e:
                    if e.fatal:
                        raise
            self.fail(where, t, v)
        if h == "Fn":
            if not isinstance(v, FUNCTIONS):
                self.fail(where, t, v)
            from .eval import contract_fits
            why = contract_fits(v, t)
            if why:
                raise Fault("contract", f"{where}: {type_str(t)} can't describe this function: {why}")
            if all(p == "Any" for p in t[1]) and t[2] == "Any":
                return v
            return cx.built(Contracted(v, t, where))
        if h == "Plan":
            if not isinstance(v, Plan):
                self.fail(where, t, v)
            return v if t[1] == "Any" else cx.built(Plan(("check", t[1], v)))
        if h == "Ref":
            if not isinstance(v, Ref):
                self.fail(where, t, v)
            if t[1] != "Any" and not cx.host.implements(v.type, t[1]):
                raise Fault("contract", f"{where}: {v.type} doesn't implement {t[1]} (Ref<{t[1]}>)")
            return v
        if h in HANDLE_KIND:
            if not (isinstance(v, Handle) and v.kind == HANDLE_KIND[h]):
                self.fail(where, t, v)
            return v
        raise Fault("bad_core", f"unknown type {h}")

    def _each(self, xs, f):
        out = None
        for i, x in enumerate(xs):
            y = f(i, x)
            if y is not x and out is None:
                out = list(xs[:i])
            if out is not None:
                out.append(y)
        return xs if out is None else out

    def _fields(self, d, types, where):
        out = None
        for k in sorted(types):
            y = self.conform(types[k], d[k], f"{where}.{k}")
            if y is not d[k]:
                out = dict(d) if out is None else out
                out[k] = y
        return d if out is None else out


TYPE_HEADS = {"List": 2, "Map": 2, "Option": 2, "Known": 2, "Plan": 2, "Watch": 2, "Promise": 2, "Result": 3,
              "Ref": 2, "Tag": 3, "Fn": 3, "Record": 4}


def valid_type(t, depth=0):
    """Is t a well-formed type core?"""
    if depth > 50:
        return False
    if isinstance(t, str):
        return t in SCALARS
    if not isinstance(t, list) or not t or not isinstance(t[0], str):
        return False
    h = t[0]
    if h in ("Tuple", "Union"):
        return all(valid_type(x, depth + 1) for x in t[1:]) and (h == "Tuple" or len(t) > 2)
    if TYPE_HEADS.get(h) != len(t):
        return False
    if h == "Ref":
        return isinstance(t[1], str)
    if h == "Tag":
        return isinstance(t[1], str) and (t[2] is None or valid_type(t[2], depth + 1))
    if h == "Fn":
        return isinstance(t[1], list) and all(valid_type(x, depth + 1) for x in t[1]) and valid_type(t[2], depth + 1)
    if h == "Record":
        return (isinstance(t[1], dict) and all(valid_type(x, depth + 1) for x in t[1].values())
                and isinstance(t[2], list) and all(k in t[1] for k in t[2]) and isinstance(t[3], bool))
    return all(valid_type(x, depth + 1) for x in t[1:])


def kinds_of(t):
    """The runtime kinds a type admits (for the static checker), or None for 'any kind'."""
    if t is None or t == "Any":
        return None
    if isinstance(t, str):
        return {"Null": {"null"}, "Bool": {"bool"}, "Num": {"num"}, "Int": {"num"}, "Str": {"str"},
                "Stream": {"handle"}}[t]
    h = t[0]
    if h in ("List", "Tuple"):
        return {"list"}
    if h in ("Map", "Record"):
        return {"record"}
    if h in ("Option", "Known", "Result", "Tag"):
        return {"tagged"}
    if h == "Fn":
        return {"function"}
    if h == "Plan":
        return {"plan"}
    if h == "Ref":
        return {"ref"}
    if h == "Union":
        out = set()
        for a in t[1:]:
            k = kinds_of(a)
            if k is None:
                return None
            out |= k
        return out
    return {"handle"}


__all__ = ["type_str", "Conformer", "valid_type", "kinds_of", "record_props", "kind", "Closure", "Builtin",
           "Command", "Partial", "Context", "Namespace"]
