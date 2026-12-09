"""Built-in functions. Each is a first-class value (SPEC §6.1) with named parameters (so `@` binds them)."""

import math

from .values import (Fault, Tagged, NONE, NOPAY, Closure, Plan, Context, Ref, FUNCTIONS, describe, is_num,
                     is_int, norm, equal, numstr, kind)
from . import monads as M
from . import eval as E

R, O = True, False   # required, optional
SIGS = {
    "some": [("value", R)], "ok": [("value", R)], "err": [("error", R)], "known": [("value", R)],
    "unknown": [("reason", R)], "ref": [("type", R), ("ref", R)],
    "map": [("m", R), ("f", R), ("ctx", O)], "flat_map": [("m", R), ("f", R), ("ctx", O)],
    "product": [("a", R), ("b", R), ("ctx", O)], "apply": [("mf", R), ("mx", R), ("ctx", O)],
    "pure": [("ctx", R), ("value", R)], "sequence": [("ms", R), ("ctx", O)],
    "traverse": [("xs", R), ("f", R), ("ctx", O)],
    "attempt": [("action", R)], "effects": [("plan", R)], "describe": [("plan", R)],
    "context_of": [("value", R)], "to_result": [("value", R), ("error", R)], "to_option": [("value", R)],
    "filter": [("xs", R), ("f", R)], "reduce": [("xs", R), ("init", R), ("f", R)], "sort_by": [("xs", R), ("f", R)],
    "sort": [("xs", R)], "reverse": [("xs", R)], "take": [("xs", R), ("n", R)], "drop": [("xs", R), ("n", R)],
    "zip": [("a", R), ("b", R)], "any": [("xs", R), ("f", R)], "all": [("xs", R), ("f", R)],
    "count": [("xs", R), ("f", O)], "sum": [("xs", R)], "min": [("xs", R)], "max": [("xs", R)],
    "group_by": [("xs", R), ("f", R)], "unique": [("xs", R)], "range": [("a", R), ("b", O)], "len": [("v", R)],
    "find": [("xs", R), ("f", R)], "first": [("xs", R)], "last": [("xs", R)], "concat": [("xss", R)],
    "keys": [("r", R)], "values": [("r", R)], "entries": [("r", R)], "merge": [("a", R), ("b", R)],
    "pick": [("r", R), ("keys", R)], "omit": [("r", R), ("keys", R)], "has": [("r", R), ("key", R)],
    "get": [("v", R), ("key", R)],
    "lower": [("s", R)], "upper": [("s", R)], "trim": [("s", R)], "split": [("s", R), ("sep", R)],
    "join": [("xs", R), ("sep", R)], "contains": [("v", R), ("x", R)], "starts_with": [("s", R), ("prefix", R)],
    "ends_with": [("s", R), ("suffix", R)], "replace": [("s", R), ("old", R), ("new", R)], "str": [("v", R)],
    "round": [("x", R)], "floor": [("x", R)], "ceil": [("x", R)], "abs": [("x", R)],
    "clamp": [("x", R), ("lo", R), ("hi", R)],
    "sig": [("f", R)], "id": [("x", R)], "compose": [("f", R), ("g", R)], "encode": [("v", R)],
}


def call_builtin(cx, name, pos, named):
    params = SIGS[name]
    if len(pos) > len(params) - len(named):
        raise Fault("arity", f"{name}: too many arguments")
    args = []
    it = iter(pos)
    for pname, required in params:
        if pname in named:
            args.append(named[pname])
            continue
        v = next(it, NOPAY)
        if v is NOPAY and required:
            raise Fault("arity", f"{name}: missing argument {pname}")
        args.append(v)
    return IMPL[name](cx, *args)


# ------------------------------------------------------------------------------------------------------- helpers

def _list(name, v):
    if not isinstance(v, list):
        raise Fault("type", f"{name}: expected a List, got {describe(v)}")
    return v


def _str(name, v):
    if not isinstance(v, str):
        raise Fault("type", f"{name}: expected a Str, got {describe(v)}")
    return v


def _rec(name, v):
    if not isinstance(v, dict):
        raise Fault("type", f"{name}: expected a Record, got {describe(v)}")
    return v


def _num(name, v):
    if not is_num(v):
        raise Fault("type", f"{name}: expected a Num, got {describe(v)}")
    return v


def _int(name, v):
    if not is_int(v) or v < 0:
        raise Fault("type", f"{name}: expected a non-negative Int, got {describe(v)}")
    return v


def _fn(name, v):
    if not isinstance(v, FUNCTIONS):
        raise Fault("type", f"{name}: expected a function, got {describe(v)}")
    return v


def _pred(name, r):
    if not isinstance(r, bool):
        raise Fault("type", f"{name}: the function must give a Bool, got {describe(r)}")
    return r


def _call(cx, f, *args):
    return E.call(cx, f, list(args))


def _sort_keys(cx, name, keys):
    if keys and not (all(is_num(k) for k in keys) or all(isinstance(k, str) for k in keys)):
        raise Fault("type", f"{name}: keys must be all numbers or all strings")
    n = len(keys)
    cx.charge(n + n * max(1, math.ceil(math.log2(n))) if n > 1 else n)


def _opt(v):
    return NONE if v is NOPAY else Tagged("some", v)


# ------------------------------------------------------------------------------------------------ implementations

def b_tag(tag):
    return lambda cx, v: cx.built(Tagged(tag, v))


def b_ref(cx, t, r):
    return cx.built(Ref(_str("ref", t), r))


def b_map(cx, m, f, ctx):
    return M.fmap(cx, m, _fn("map", f), M.ctx_arg(ctx))


def b_flat_map(cx, m, f, ctx):
    return M.flat_map(cx, m, _fn("flat_map", f), M.ctx_arg(ctx))


def b_product(cx, a, b, ctx):
    return M.product(cx, a, b, M.ctx_arg(ctx))


def b_apply(cx, mf, mx, ctx):
    return M.apply(cx, mf, mx, M.ctx_arg(ctx))


def b_pure(cx, ctx, v):
    return M.pure(cx, M.ctx_arg(ctx), v)


def b_sequence(cx, ms, ctx):
    return M.sequence(cx, ms, M.ctx_arg(ctx))


def b_traverse(cx, xs, f, ctx):
    return M.traverse(cx, xs, _fn("traverse", f), M.ctx_arg(ctx))


def b_attempt(cx, action):
    if isinstance(action, Plan):
        return cx.built(Plan(("attempt", action)))
    _fn("attempt", action)
    try:
        return Tagged("ok", _call(cx, action))
    except Fault as e:
        if e.fatal:
            raise
        return Tagged("err", e.as_record())


def b_effects(cx, plan):
    from .plans import effects
    if not isinstance(plan, Plan):
        raise Fault("type", f"effects: expected a Plan, got {describe(plan)}")
    return effects(cx, plan)


def b_describe(cx, plan):
    from .encoding import encode
    from .values import decode_json
    if not isinstance(plan, Plan):
        raise Fault("type", f"describe: expected a Plan, got {describe(plan)}")
    return cx.built(decode_json(_charged_encode(cx, plan)["$plan"]))


def b_context_of(cx, v):
    c = M.context_of(v)
    return None if c is None else Context(c)


def b_to_result(cx, v, error):
    if M.context_of(v) is None:
        raise Fault("type", f"to_result: expected an Option or a Known, got {describe(v)}")
    if isinstance(v, Tagged) and v.tag in ("some", "known"):
        return Tagged("ok", v.value)
    if isinstance(v, Tagged) and v.tag in ("none", "unknown"):
        return Tagged("err", error)
    raise Fault("type", f"to_result: expected an Option or a Known, got {describe(v)}")


def b_to_option(cx, v):
    if M.context_of(v) is None:
        raise Fault("type", f"to_option: expected a Result or a Known, got {describe(v)}")
    if isinstance(v, Tagged) and v.tag in ("ok", "known"):
        return Tagged("some", v.value)
    if isinstance(v, Tagged) and v.tag in ("err", "unknown"):
        return NONE
    raise Fault("type", f"to_option: expected a Result or a Known, got {describe(v)}")


def b_filter(cx, xs, f):
    _list("filter", xs)
    cx.charge(len(xs))
    return cx.built([x for x in xs if _pred("filter", _call(cx, f, x))])


def b_reduce(cx, xs, init, f):
    acc = init
    for x in _list("reduce", xs):
        acc = _call(cx, f, acc, x)
    return acc


def b_sort_by(cx, xs, f):
    keys = [_call(cx, f, x) for x in _list("sort_by", xs)]
    _sort_keys(cx, "sort_by", keys)
    order = sorted(range(len(xs)), key=lambda i: keys[i])
    return cx.built([xs[i] for i in order])


def b_sort(cx, xs):
    _sort_keys(cx, "sort", _list("sort", xs))
    return cx.built(sorted(xs))


def b_reverse(cx, xs):
    cx.charge(len(_list("reverse", xs)))
    return xs[::-1]


def b_take(cx, xs, n):
    cx.charge(min(_int("take", n), len(_list("take", xs))))
    return xs[:n]


def b_drop(cx, xs, n):
    cx.charge(max(0, len(_list("drop", xs)) - _int("drop", n)))
    return xs[n:]


def b_zip(cx, a, b):
    n = min(len(_list("zip", a)), len(_list("zip", b)))
    cx.charge(3 * n)
    return cx.built([[a[i], b[i]] for i in range(n)])


def b_any(cx, xs, f):
    return any(_pred("any", _call(cx, f, x)) for x in _list("any", xs))


def b_all(cx, xs, f):
    return all(_pred("all", _call(cx, f, x)) for x in _list("all", xs))


def b_count(cx, xs, f):
    _list("count", xs)
    if f is NOPAY:
        return len(xs)
    return sum(1 for x in xs if _pred("count", _call(cx, f, x)))


def b_sum(cx, xs):
    total = 0
    for x in _list("sum", xs):
        total = E.arith(cx, "+", total, _num("sum", x))
    return total


def _minmax(cx, name, xs, pick):
    _sort_keys(cx, name, _list(name, xs))
    return _opt(pick(xs) if xs else NOPAY)


def b_min(cx, xs):
    return _minmax(cx, "min", xs, min)


def b_max(cx, xs):
    return _minmax(cx, "max", xs, max)


def b_group_by(cx, xs, f):
    out = {}
    for x in _list("group_by", xs):
        k = _call(cx, f, x)
        if not isinstance(k, str):
            raise Fault("type", f"group_by: keys are strings, got {describe(k)}")
        out.setdefault(k, []).append(x)
    cx.charge(len(xs))
    return cx.built(out)


def b_unique(cx, xs):
    out = []
    for x in _list("unique", xs):
        if not any(equal(x, y, cx.charge) for y in out):    # cross-kind: a fault, as == (P4)
            out.append(x)
    return cx.built(out)


def b_range(cx, a, b):
    lo, hi = (0, a) if b is NOPAY else (a, b)
    if not (is_int(lo) and is_int(hi)):
        raise Fault("type", "range: expected integers")
    cx.charge(max(0, hi - lo))
    return cx.built(list(range(lo, hi)))


def b_len(cx, v):
    if isinstance(v, (str, list, dict)):
        return len(v)
    raise Fault("type", f"len: expected a Str, List or Record, got {describe(v)}")


def b_find(cx, xs, f):
    for x in _list("find", xs):
        if _pred("find", _call(cx, f, x)):
            return Tagged("some", x)
    return NONE


def b_first(cx, xs):
    return Tagged("some", xs[0]) if _list("first", xs) else NONE


def b_last(cx, xs):
    return Tagged("some", xs[-1]) if _list("last", xs) else NONE


def b_concat(cx, xss):
    out = []
    for xs in _list("concat", xss):
        out.extend(_list("concat", xs))
    cx.charge(len(out))
    return cx.built(out)


def b_keys(cx, r):
    cx.charge(len(_rec("keys", r)))
    return sorted(r)


def b_values(cx, r):
    cx.charge(len(_rec("values", r)))
    return [r[k] for k in sorted(r)]


def b_entries(cx, r):
    cx.charge(3 * len(_rec("entries", r)))
    return cx.built([[k, r[k]] for k in sorted(r)])


def b_merge(cx, a, b):
    out = dict(_rec("merge", a))
    out.update(_rec("merge", b))
    cx.charge(len(out))
    return cx.built(out)


def _names(name, ks):
    if not isinstance(ks, list) or not all(isinstance(k, str) for k in ks):
        raise Fault("type", f"{name}: expected a list of strings")
    return ks


def b_pick(cx, r, ks):
    _rec("pick", r)
    out = {k: r[k] for k in _names("pick", ks) if k in r}
    cx.charge(len(ks))
    return out


def b_omit(cx, r, ks):
    drop = set(_names("omit", ks))
    out = {k: v for k, v in _rec("omit", r).items() if k not in drop}
    cx.charge(len(r))
    return out


def b_has(cx, r, k):
    return _str("has", k) in _rec("has", r)


def b_get(cx, v, k):
    r = E.index(cx, v, k, soft=True)
    return NONE if r is E.MISSING else Tagged("some", r)


def b_lower(cx, s):
    cx.charge(len(_str("lower", s)) // 64 + 1)
    return s.lower()


def b_upper(cx, s):
    cx.charge(len(_str("upper", s)) // 64 + 1)
    return s.upper()


def b_trim(cx, s):
    cx.charge(len(_str("trim", s)) // 64 + 1)
    return s.strip(" \t\n\r\x0b\x0c")


def b_split(cx, s, sep):
    _str("split", s)
    if _str("split", sep) == "":
        out = list(s)
    else:
        out = s.split(sep)
    cx.charge(len(out) + len(s) // 64)
    return cx.built(out)


def b_join(cx, xs, sep):
    parts = [_str("join", x) for x in _list("join", xs)]
    out = _str("join", sep).join(parts)
    cx.charge(len(xs) + len(out) // 64)
    return cx.built(out)


def b_contains(cx, v, x):
    if isinstance(v, str):
        cx.charge(len(v) // 64 + 1)
        return _str("contains", x) in v
    if isinstance(v, list):
        return any(equal(x, y, cx.charge) for y in v)       # cross-kind: a fault, as == (P4), never false
    raise Fault("type", f"contains: expected a Str or a List, got {describe(v)}")


def b_starts_with(cx, s, p):
    cx.charge(len(_str("starts_with", p)) // 64 + 1)
    return _str("starts_with", s).startswith(p)


def b_ends_with(cx, s, p):
    cx.charge(len(_str("ends_with", p)) // 64 + 1)
    return _str("ends_with", s).endswith(p)


def b_replace(cx, s, old, new):
    _str("replace", s), _str("replace", old), _str("replace", new)
    if old == "":
        raise Fault("arg", "replace: the text to replace is empty")
    n = s.count(old)
    if len(s) + n * (len(new) - len(old)) > cx.budget.max_size:
        raise Fault("limit", "value too large")
    out = s.replace(old, new)
    cx.charge(len(out) // 64 + 1)
    return out


def b_str(cx, v):
    if isinstance(v, str):
        return v
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if is_num(v):
        return numstr(v)
    raise Fault("type", f"str: expected a number, string, bool or null, got {describe(v)}")


def _round_half_away(x):
    return math.floor(x + 0.5) if x >= 0 else -math.floor(-x + 0.5)


def b_round(cx, x):
    return norm(_round_half_away(_num("round", x))) if not is_int(x) else x


def b_floor(cx, x):
    return norm(math.floor(_num("floor", x)))


def b_ceil(cx, x):
    return norm(math.ceil(_num("ceil", x)))


def b_abs(cx, x):
    return norm(abs(_num("abs", x)))


def b_clamp(cx, x, lo, hi):
    _num("clamp", x), _num("clamp", lo), _num("clamp", hi)
    if lo > hi:
        raise Fault("arg", "clamp: lo > hi")
    return min(max(x, lo), hi)


def b_sig(cx, f):
    _fn("sig", f)
    return E.signature(f)


def b_id(cx, x):
    return x


def b_compose(cx, f, g):
    # compose(f, g) = x => f(g(x)), as Twig code (so it serializes like any closure)
    _fn("compose", f), _fn("compose", g)
    return cx.built(Closure([["x", None, None]], None, ["call", "f", ["call", "g", "x"]], ("g", g, ("f", f, None))))


def _charged_encode(cx, v):
    """encode inside an evaluation: it may write at most what fuel is left, and pays for what it wrote."""
    from .encoding import encode, Flags, MAX_NODES
    cap = max(0, min(MAX_NODES, cx.budget.fuel))
    f = Flags(max_nodes=cap)
    try:
        j = encode(v, f)
    except Fault as e:
        if f.left < 0 and cap < MAX_NODES:
            raise Fault("fuel", "out of fuel")
        raise
    cx.charge(2 * (cap - f.left) + cx.size(v) // 16)     # nodes written and read back, and their characters
    return j


def b_encode(cx, v):
    from .values import decode_json
    return cx.built(decode_json(_charged_encode(cx, v)))


IMPL = {name: globals().get("b_" + name) for name in SIGS}
for _t in ("some", "ok", "err", "known", "unknown"):
    IMPL[_t] = b_tag(_t)
IMPL["ref"] = b_ref
assert all(IMPL.values()), [k for k, v in IMPL.items() if not v]
