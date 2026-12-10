"""show(v): a value as Lisse source text where it has one, for people (the REPL, the docs, error reports). Values
with no source form (functions, extensions, live handles) show as `<function>` and the like. js/lisse/show.js is
the same function; `encode` (spec/values.md) is the faithful, portable form."""

import json
import re

from .values import Tagged, numstr, norm, describe, NOPAY

HELPERS = {"some", "ok", "err", "known", "unknown"}
KEYWORDS = {"let", "letrec", "and", "if", "then", "else", "match", "is", "true", "false", "null", "do", "strict"}
MAX_DEPTH = 100


def show(v, depth=0):
    from .types import Type, type_str
    from .host import RefValue
    if depth > MAX_DEPTH:
        return "…"
    if v is None or isinstance(v, bool):
        return {None: "null", True: "true", False: "false"}[v]
    if isinstance(v, (int, float)):
        return numstr(norm(v))
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, list):
        return "[" + ", ".join(show(x, depth + 1) for x in v) + "]"
    if isinstance(v, dict):
        return "{" + ", ".join(f"{key(k)}: {show(x, depth + 1)}" for k, x in v.items()) + "}"
    if isinstance(v, Tagged):
        if v.value is NOPAY:
            return v.tag if v.tag == "none" else "#" + v.tag
        return f"{v.tag if v.tag in HELPERS else '#' + v.tag}({show(v.value, depth + 1)})"
    if isinstance(v, Type):
        return type_str(v)
    if isinstance(v, RefValue):
        return f"ref({json.dumps(v.type, ensure_ascii=False)}, {json.dumps(v.ref, ensure_ascii=False)})"
    return f"<{describe(v)}>"


def key(k):
    return k if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k) and k not in KEYWORDS else json.dumps(k, ensure_ascii=False)
