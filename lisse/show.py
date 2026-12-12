"""show(v): a value as Lisse source text where it has one, for people (the REPL, the docs, error reports). Values
with no source form (functions, extensions, live handles) show as `<function>` and the like. js/lisse/show.js is
the same function; `encode` (spec/values.md) is the faithful, portable form."""

import json
import math
import re

from .values import Tagged, numstr, norm, describe, NOPAY

HELPERS = {"some", "ok", "err", "known", "unknown"}
KEYWORDS = {"let", "letrec", "and", "if", "then", "else", "match", "is", "true", "false", "null", "do", "strict"}
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
MAX_DEPTH = 100


def show(v, limit=None):
    """limit: about how many characters to write at most; past it, the rest is `…` (a value may share its parts,
    so its text can be exponentially longer than the value)."""
    return _show(v, 0, [math.inf if limit is None else limit])


def _show(v, depth, budget):
    from .types import Type, type_str
    from .host import RefValue
    if depth > MAX_DEPTH or budget[0] <= 0:
        return "…"
    if isinstance(v, list):
        return "[" + _items(v, lambda x: _show(x, depth + 1, budget), budget) + "]"
    if isinstance(v, dict):
        return "{" + _items(v.items(), lambda kx: f"{_spend(key(kx[0]), budget)}: {_show(kx[1], depth + 1, budget)}",
                            budget) + "}"
    if isinstance(v, Tagged):
        name = v.tag if v.tag in HELPERS else "#" + v.tag
        if not NAME.fullmatch(v.tag):                    # not writable as #name
            head = "tag(" + json.dumps(v.tag, ensure_ascii=False)
            return _spend(head + ")", budget) if v.value is NOPAY else \
                _spend(head + ", ", budget) + _show(v.value, depth + 1, budget) + ")"
        if v.value is NOPAY:
            return _spend("none" if v.tag == "none" else "#" + v.tag, budget)
        return _spend(name + "(", budget) + _show(v.value, depth + 1, budget) + ")"
    if v is None or isinstance(v, bool):
        s = {None: "null", True: "true", False: "false"}[v]
    elif isinstance(v, (int, float)):
        s = numstr(norm(v)) if isinstance(v, int) or math.isfinite(v) else "<Num>"
    elif isinstance(v, str):
        s = json.dumps(v, ensure_ascii=False)
    elif isinstance(v, Type):
        s = type_str(v) if budget[0] == math.inf else type_str(v, max(budget[0], 1))
    elif isinstance(v, RefValue):
        from .refs import text as _id_text
        s = _id_text(v)
    elif getattr(v, "KIND", None) == "digest":
        s = f"<digest {v.algorithm}>"
    else:
        s = f"<{describe(v)}>"
    return _spend(s, budget)


def _items(xs, one, budget):
    out = []
    for x in xs:
        if budget[0] <= 0:
            out.append("…")
            break
        out.append(one(x))
        budget[0] -= 2
    return ", ".join(out)


def _spend(s, budget):
    if len(s) > budget[0]:                      # a long string, key or type: cut it too
        s = s[:max(budget[0], 0)] + "…"
    budget[0] -= len(s)
    return s


def key(k):
    return k if NAME.fullmatch(k) and k not in KEYWORDS and k != "_" else json.dumps(k, ensure_ascii=False)
