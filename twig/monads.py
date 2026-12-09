"""Computational interfaces: runtime dictionaries selected by a value's context (SPEC §8, §10).

Primitive operations per context: pure, map, product, flat_map. apply, sequence and traverse are derived (sequence
has a direct implementation per context, tested against its derived definition in tests/test_laws.py).
"""

from .values import Fault, Tagged, NONE, Plan, Closure, Context, describe

CONTEXT_OF_TAG = {"some": "Option", "none": "Option", "ok": "Result", "err": "Result", "known": "Known",
                  "unknown": "Known"}
SUCCESS = {"Option": "some", "Result": "ok", "Known": "known"}


def context_of(v):
    if isinstance(v, list):
        return "List"
    if isinstance(v, Tagged):
        # only well-formed variants are computations: #some needs a payload, #none has none
        c = CONTEXT_OF_TAG.get(v.tag)
        if c is not None and v.has_value == (v.tag != "none"):
            return c
        return None
    if isinstance(v, Plan):
        return "Plan"
    return None


def need(v, ctx, what):
    c = context_of(v)
    if c is None:
        raise Fault("context", f"{what}: expected a computation" + (f" in {ctx}" if ctx else "")
                    + f", got {describe(v)}")
    if ctx is not None and c != ctx:
        raise Fault("context", f"{what}: a {c} where a {ctx} was expected (convert it explicitly)")
    return c


def ctx_arg(ctx):
    """An optional ctx argument: a Context value, or absent."""
    from .values import NOPAY
    if ctx is NOPAY or ctx is None:
        return None
    if not isinstance(ctx, Context):
        raise Fault("type", f"expected a context (Option, Result, Known, List, Plan), got {describe(ctx)}")
    return ctx.name


def _call(cx, f, *args):
    from .eval import call
    return call(cx, f, list(args))


def pure(cx, ctx, v):
    cx.charge(1)
    if ctx == "List":
        return [v]
    if ctx == "Plan":
        return cx.built(Plan(("pure", v)))
    if ctx not in SUCCESS:   # pure(null, v): ctx_arg let null through as "absent", but pure's ctx is required
        raise Fault("type", "expected a context (Option, Result, Known, List, Plan), got Null")
    return cx.built(Tagged(SUCCESS[ctx], v))


def fmap(cx, m, f, ctx=None):
    c = need(m, ctx, "map")
    if c == "List":
        cx.charge(len(m))
        return cx.built([_call(cx, f, x) for x in m])
    if c == "Plan":
        return cx.built(Plan(("map", m, f)))
    if m.tag == SUCCESS[c]:
        return cx.built(Tagged(m.tag, _call(cx, f, m.value)))
    return m


def flat_map(cx, m, k, ctx=None):
    c = need(m, ctx, "flat_map")
    if c == "List":
        out = []
        for x in m:
            r = _call(cx, k, x)
            need(r, "List", "flat_map's function result")
            cx.charge(len(r) + 1)
            out.extend(r)
        return cx.built(out)
    if c == "Plan":
        return cx.built(Plan(("bind", m, k)))
    if m.tag == SUCCESS[c]:
        r = _call(cx, k, m.value)
        need(r, c, "flat_map's function result")
        return r
    return m


def product(cx, a, b, ctx=None):
    c = need(a, ctx, "product")
    need(b, c, "product")
    if c == "List":
        cx.charge(len(a) * len(b) + 1)
        return cx.built([[x, y] for x in a for y in b])
    if c == "Plan":
        return cx.built(Plan(("all", [a, b])))
    s = SUCCESS[c]
    if a.tag != s:
        return a
    if b.tag != s:
        return b
    return cx.built(Tagged(s, [a.value, b.value]))


# apply(mf, mx) = map(product(mf, mx), ([f, x]) => f(x)): the mapper is Twig code, so a Plan stays serializable
_APPLY_PAIR = Closure([[["tuple", "f", "x"], None, None]], None, ["call", "f", "x"], None)


def apply(cx, mf, mx, ctx=None):
    return fmap(cx, product(cx, mf, mx, ctx), _APPLY_PAIR)


def sequence(cx, ms, ctx=None):
    if not isinstance(ms, list):
        raise Fault("type", f"sequence: expected a list of computations, got {describe(ms)}")
    if not ms:
        if ctx is None:
            raise Fault("context", "can't tell the context of an empty list: pass one, e.g. sequence(xs, Option)")
        return pure(cx, ctx, [])
    c = need(ms[0], ctx, "sequence")
    for m in ms[1:]:
        need(m, c, "sequence")
    cx.charge(len(ms))
    if c == "Plan":
        return cx.built(Plan(("all", list(ms))))
    if c == "List":
        rows = [[]]
        for m in ms:
            cx.charge(len(rows) * len(m))
            rows = [r + [x] for r in rows for x in m]
            cx.built(rows)
        return rows
    s = SUCCESS[c]
    for m in ms:
        if m.tag != s:
            return m       # the first failure, left to right (as product does)
    return cx.built(Tagged(s, [m.value for m in ms]))


def traverse(cx, xs, f, ctx=None):
    if not isinstance(xs, list):
        raise Fault("type", f"traverse: expected a list, got {describe(xs)}")
    if not xs and ctx is None:
        raise Fault("context", "can't tell the context of an empty list: pass one, e.g. traverse(xs, f, Option)")
    cx.charge(len(xs))
    return sequence(cx, [_call(cx, f, x) for x in xs], ctx)
