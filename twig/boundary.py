"""Host JSON -> Twig values, directed by the declared type (SPEC §12.2).

Hosts like Grovy write absence, unknown and failure inline and untagged: a field is "idle", or {"$unknown": {...}},
or {"$err": {...}}, or null. The declared type says what such JSON means:

  Known<T>      {"$unknown": r} -> unknown(r); anything else -> known(<T>)
  Option<T>     null -> none; anything else -> some(<T>)
  Result<T, E>  {"$err": e} -> err(<E>); anything else -> ok(<T>)
  Any           plain JSON stays plain; only reserved encodings are read ({"$tag"}, {"$record"}, ...,
                and the legacy {"$unknown"} / {"$err"}, which become unknown(...) / err(...))

Nothing is invented. Explicit encodings ({"$tag": ...}) always say exactly what they are. A legacy form is claimed by
the outermost type that can claim it; when an inner type is *explicitly* one that could claim the same JSON
(Option<Option<T>> given null, Known<Known<T>> given {"$unknown"}), the JSON can't say which was meant: that is a
fault ("ambiguous"), never a guess. Unions take the one alternative that reads the JSON; several: ambiguous.
"""

from .values import Fault, Tagged, NONE, FUNCTIONS, Plan, Context, Namespace, Ref, Handle, decode_json, describe
from .types import type_str

TWIG_OBJECTS = (Tagged, Plan, Context, Namespace, Ref, Handle) + FUNCTIONS


def from_host(j, t, host=None, where="result", depth=0):
    if depth > 64:
        raise Fault("limit", "host value nested too deeply")
    d = depth + 1
    if isinstance(j, TWIG_OBJECTS):
        return j                                     # a host that already speaks Twig values
    if _explicit(j):
        from .encoding import decode
        return decode(j, host)                       # says what it is; the contract checks it afterwards
    if t is None or t == "Any" or isinstance(t, str):
        return _any(j, host, d)
    h = t[0]
    if h == "Known":
        if _legacy(j, "$unknown"):
            _unambiguous(t[1], "Known", where)
            return Tagged("unknown", _any(j["$unknown"], host, d))
        return Tagged("known", from_host(j, t[1], host, where + ".known", d))
    if h == "Option":
        if j is None:
            _unambiguous(t[1], "Option", where)
            return NONE
        return Tagged("some", from_host(j, t[1], host, where + ".some", d))
    if h == "Result":
        if _legacy(j, "$err"):
            _unambiguous(t[1], "Result", where)
            return Tagged("err", from_host(j["$err"], t[2], host, where + ".err", d))
        return Tagged("ok", from_host(j, t[1], host, where + ".ok", d))
    if h == "List" and isinstance(j, list):
        return [from_host(x, t[1], host, f"{where}[{i}]", d) for i, x in enumerate(j)]
    if h == "Tuple" and isinstance(j, list) and len(j) == len(t) - 1:
        return [from_host(x, t[i + 1], host, f"{where}.{i}", d) for i, x in enumerate(j)]
    if h == "Map" and isinstance(j, dict):
        return {k: from_host(x, t[1], host, f"{where}.{k}", d) for k, x in j.items()}
    if h == "Record" and isinstance(j, dict):
        props = t[1]
        return {k: from_host(x, props.get(k, "Any"), host, f"{where}.{k}", d) for k, x in j.items()}
    if h == "Union":
        reads = []
        for alt in t[1:]:
            try:
                v = from_host(j, alt, host, where, d)
                _check(v, alt, host)
                reads.append(v)
            except Fault as e:
                if e.fatal or e.code == "arg" and "ambiguous" in e.message:
                    raise
        distinct = []
        from .encoding import encode
        from .values import dumps
        for v in reads:
            if all(dumps(encode(v)) != dumps(encode(w)) for w in distinct):
                distinct.append(v)
        if len(distinct) > 1:
            raise Fault("arg", f"{where}: ambiguous: the JSON reads as more than one of {type_str(t)}")
        if distinct:
            return distinct[0]
    return _any(j, host, d)                          # the contract will say what's wrong with it


def _explicit(j):
    return isinstance(j, dict) and len(j) >= 1 and any(k in j for k in (
        "$tag", "$record", "$fn", "$builtin", "$cmd", "$partial", "$contract", "$plan", "$context", "$namespace",
        "$ref", "$handle"))


def _legacy(j, key):
    return isinstance(j, dict) and len(j) == 1 and key in j


# a type that is explicitly a wrapper of this kind (directly or in a union) could read the same legacy JSON
_CLAIMS = {"Known": ("Known",), "Option": ("Option", "Null"), "Result": ("Result",)}


def _unambiguous(inner, outer, where):
    heads = _heads(inner)
    if heads & set(_CLAIMS[outer]):
        raise Fault("arg", f"{where}: ambiguous: untagged JSON can't tell {outer}<{type_str(inner)}>'s outer "
                           f"variant from an inner one (send it tagged, {{\"$tag\": ...}})")


def _heads(t):
    if isinstance(t, str):
        return {t}
    if t[0] == "Union":
        out = set()
        for a in t[1:]:
            out |= _heads(a)
        return out
    return {t[0]}


def _any(j, host, d):
    """Under Any: plain JSON stays plain; reserved forms are read, legacy ones included."""
    if d > 64:
        raise Fault("limit", "host value nested too deeply")
    if _explicit(j):
        from .encoding import decode
        return decode(j, host)
    if _legacy(j, "$unknown"):
        return Tagged("unknown", _any(j["$unknown"], host, d + 1))
    if _legacy(j, "$err"):
        return Tagged("err", _any(j["$err"], host, d + 1))
    if isinstance(j, list):
        return [_any(x, host, d + 1) for x in j]
    if isinstance(j, dict):
        return {k: _any(x, host, d + 1) for k, x in j.items()}
    return decode_json(j)


def _check(v, t, host):
    from .eval import Ctx
    Ctx(host).conform(t, v, "result")


__all__ = ["from_host", "describe"]
