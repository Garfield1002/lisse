"""The standard library's native functions and the standard computational dictionaries (spec/stdlib.md).

Each native has named parameters (so `@` binds them and `sig` shows them). A native that calls Lisse functions is a
generator yielding Call requests to the machine (see machine.py), so it never re-enters the host stack.
"""

import inspect
import math

from .values import (Fault, Tagged, NONE, NOPAY, ABSENT, Closure, Native, Partial, Extension, Pure, FUNCTIONS, describe, is_num,
                     is_int, norm, equal, numstr, quote, SAFE)
from .values import kind as _kind
from .machine import Call, Eval, TailCall, Env, fn_name
from .core import prepare

LIB = {}          # name -> Native (or a plain value, e.g. none)


def native(name, params="", rest=False):
    """Register a native. params: space-separated names; a leading ? marks an optional one."""
    spec = []
    for p in params.split():
        spec.append((p.lstrip("?"), not p.startswith("?")))

    def deco(fn):
        LIB[name] = Native(name, spec, fn, inspect.isgeneratorfunction(fn), rest)
        return fn
    return deco


# ------------------------------------------------------------------------------------------------------- helpers

def _list(name, v):
    if type(v) is not list:
        raise Fault("type", f"{name}: expected a List, got {describe(v)}")
    return v


def _str(name, v):
    if type(v) is not str:
        raise Fault("type", f"{name}: expected a Str, got {describe(v)}")
    return v


def _rec(name, v):
    if type(v) is not dict:
        raise Fault("type", f"{name}: expected a Record, got {describe(v)}")
    return v


def _num(name, v):
    if not is_num(v):
        raise Fault("type", f"{name}: expected a Num, got {describe(v)}")
    return v


def _nat(name, v):
    if not is_int(v) or v < 0:
        raise Fault("type", f"{name}: expected a non-negative Int, got {describe(v)}")
    return v


def is_fn(v):
    return isinstance(v, FUNCTIONS) or hasattr(v, "apply")


def _fn(name, v):
    if not is_fn(v):
        raise Fault("type", f"{name}: expected a function, got {describe(v)}")
    return v


def _pred(name, r):
    if r is not True and r is not False:
        raise Fault("type", f"{name}: the function must give a Bool, got {describe(r)}")
    return r


def _sort_keys(name, keys):
    if keys and not (all(is_num(k) for k in keys) or all(type(k) is str for k in keys)):
        raise Fault("type", f"{name}: keys must be all numbers or all strings")


def _opt(v):
    return NONE if v is NOPAY else Tagged("some", v)


# ------------------------------------------------------------------------------------------------ arithmetic

def arith(op, a, b):
    if op == "add":
        ta, tb = type(a), type(b)
        if ta is str and tb is str:
            return a + b
        if ta is list and tb is list:
            return a + b
    if not (is_num(a) and is_num(b)):
        if op == "add":
            raise Fault("type", f"add: expected two numbers, strings or lists, got {describe(a)} and {describe(b)}")
        raise Fault("type", f"{op}: expected two numbers, got {describe(a)} and {describe(b)}")
    if op in ("div", "mod") and b == 0:
        raise Fault("div_zero", "division by zero")
    try:
        if op == "add":
            r = a + b
        elif op == "sub":
            r = a - b
        elif op == "mul":
            r = a * b
        elif op == "div":
            r = a / b
        elif is_int(a) and is_int(b):
            r = abs(a) % abs(b)
            r = -r if a < 0 else r
        else:
            r = math.fmod(a, b)
    except OverflowError:
        raise Fault("overflow", "number overflow")
    if not -SAFE <= r <= SAFE:
        raise Fault("overflow", "number overflow")
    return norm(r)


for _op in ("add", "sub", "mul", "div", "mod"):
    native(_op, "a b")(lambda a, b, _op=_op: arith(_op, a, b))


@native("neg", "x")
def b_neg(x):
    if not is_num(x):
        raise Fault("type", f"neg: expected a number, got {describe(x)}")
    return norm(-x) if x != 0 else 0


@native("not", "x")
def b_not(x):
    if x is not True and x is not False:
        raise Fault("type", f"not: expected a Bool, got {describe(x)}")
    return not x


def compare(op, a, b):
    if not ((is_num(a) and is_num(b)) or (type(a) is str and type(b) is str)):
        raise Fault("type", f"{op}: expected two numbers or two strings, got {describe(a)} and {describe(b)}")
    return {"lt": a < b, "lte": a <= b, "gt": a > b, "gte": a >= b}[op]


for _op in ("lt", "lte", "gt", "gte"):
    native(_op, "a b")(lambda a, b, _op=_op: compare(_op, a, b))

native("eq", "a b")(lambda a, b: equal(a, b))
native("neq", "a b")(lambda a, b: not equal(a, b))


# ------------------------------------------------------------------------------------------- data construction

@native("list", "", rest=True)
def b_list(items):
    return items


@native("tag", "name ?value")
def b_tag(name, value):
    if type(name) is not str or name == "":
        raise Fault("type", f"tag: the name is a non-empty Str, got {describe(name)}")
    return Tagged(name, value)


@native("is_tag", "value name")
def b_is_tag(value, name):
    _str("is_tag", name)
    return type(value) is Tagged and value.tag == name


for _t, _p in (("some", "value"), ("ok", "value"), ("err", "error"), ("known", "value"), ("unknown", "reason")):
    native(_t, _p)(lambda v, _t=_t: Tagged(_t, v))
LIB["none"] = NONE


# ------------------------------------------------------------------------------------------------------ access

MISSING = object()


def index(v, i, soft=False):
    """v[i] / v.i: a record field, a list element or a string's code point."""
    tv = type(v)
    if tv is dict:
        if type(i) is not str:
            raise Fault("type", f"a record key is a string, got {describe(i)}")
        if i in v:
            return v[i]
        if soft:
            return MISSING
        raise Fault("no_field", f"no field {quote(i)}" + (f" (has {', '.join(sorted(v)[:10])})" if v else ""))
    if tv is list or tv is str:
        if not is_int(i):
            raise Fault("type", f"an index is an integer, got {describe(i)}")
        if 0 <= i < len(v):
            return v[i]
        if soft:
            return MISSING
        raise Fault("index", f"index {i} out of range (length {len(v)})")
    getter = getattr(v, "member", None)
    if getter is not None and type(i) is str:
        r = getter(i)
        if r is not MISSING:
            return r
        if soft:
            return MISSING
        raise Fault("no_field", f"{describe(v)} has no member {quote(i)}")
    if tv is Tagged:
        raise Fault("type", f"field {quote(i)} of {describe(v)}: use match, ?. or ??")
    raise Fault("type", f"field {quote(i)} of {describe(v)}")


@native("get", "value key")
def b_get(value, key):
    return index(value, key)


def _get_opt(v, k):
    if v is None:
        return NONE
    r = index(v, k, soft=True)
    return NONE if r is MISSING else Tagged("some", r)


@native("get_opt", "value key")
def b_get_opt(value, key):
    """value?.key: on a plain value or an Option, an Option (some(field) / none); on Known and Result it maps inside
    the context; none, null, unknown and err pass through."""
    c = context_name(value) if type(value) is Tagged else None
    if c is None:
        return _get_opt(value, key)
    if value.tag in ("none", "unknown", "err"):
        return value
    if value.tag == "some":
        return _get_opt(value.value, key)
    return Tagged(value.tag, _get_opt(value.value, key))


@native("or_else", "value default")
def b_or_else(value, default):
    """value ?? default (default is a zero-argument function, called only when needed)."""
    if value is None:
        return TailCall(default, [])
    if type(value) is Tagged and context_name(value) is not None:
        if value.tag in ("none", "unknown", "err"):
            return TailCall(default, [])
        return value.value
    return value


# ---------------------------------------------------------------------------------------- functions and partials

def params_of(f):
    """[(name, required)] of a function's still-unbound named parameters."""
    if isinstance(f, Closure):
        return [(p.name, p.default is ABSENT) for p in f.params if p.name != "_"]
    if isinstance(f, Native):
        return list(f.params)
    if isinstance(f, Partial):
        return [(n, r) for n, r in params_of(f.fn) if n not in f.bound]
    ps = getattr(f, "params_of", None)
    if ps is not None:
        return ps()
    if hasattr(f, "apply"):
        return []
    raise Fault("type", f"expected a function, got {describe(f)}")


@native("bind", "fn values")
def b_bind(fn, values):
    """fn @ values: bind named parameters; never calls fn. A bound value is checked now against its parameter's
    type when that type's dependencies (earlier parameters) are all bound; otherwise when the function is called."""
    _fn("bind", fn)
    _rec("bind", values)
    if not values:
        return fn
    base, bound = (fn.fn, dict(fn.bound)) if isinstance(fn, Partial) else (fn, {})
    open_names = {n for n, _ in params_of(fn)}
    # a composite operation with no declared input takes any record (spec/extension.md §4.2): any field binds
    any_field = getattr(base, "open_record", False) and base.input is None
    for k in values:
        if k in bound:
            raise Fault("rebind", f"{quote(k)} is already bound")
        if k not in open_names and not any_field:
            have = ", ".join(n for n, _ in params_of(fn)) or "none"
            raise Fault("arg", f"{fn_name(fn)} has no parameter {quote(k)} (parameters: {have})")
    bound.update(values)
    if isinstance(base, Closure):
        # In parameter order, so a type's dependencies are seen with their checked values. A parameter is settled
        # once bound and checked (or untyped); a type is evaluated only when its dependencies are all settled.
        from .core import free_vars
        names = {p.name for p in base.params if p.name != "_"}
        settled, checked = set(), set(values)       # checked: bound in, or checked during, this call
        for p in base.params:
            if p.name not in bound:
                continue
            if p.type is ABSENT:
                settled.add(p.name)
                continue
            deps = free_vars(p.type) & names
            if not deps <= settled:
                continue
            if p.name in values or deps & checked:
                t = yield Eval(p.type, Env({d: bound[d] for d in deps}, base.env))
                bound[p.name] = yield Call(CHECK, [bound[p.name], t, f"parameter {p.name}"])
                checked.add(p.name)
            settled.add(p.name)
    elif hasattr(base, "field_types"):          # a host command: its parameters are its input record's fields
        types = base.field_types()
        for k in sorted(values):
            bound[k] = yield Call(CHECK, [bound[k], types[k], f"{base.name}: {k}"])
    elif getattr(base, "open_record", False) and base.input is not None:     # a composite with a declared input
        types = base.input.args[0]
        for k in sorted(values):
            bound[k] = yield Call(CHECK, [bound[k], types[k], f"{base.name}: {k}"])
    elif isinstance(base, T.Contracted):
        names = [n for n, _ in base.params_of()]
        for k in sorted(values, key=names.index):
            bound[k] = yield Call(CHECK, [bound[k], base.type.args[0][names.index(k)],
                                          f"{base.label}: parameter {k}"])
    return Partial(base, dict(sorted(bound.items())))


@native("id", "x")
def b_id(x):
    return x


_COMPOSE = prepare(["fn", ["x"], ["f", ["g", "x"]]], bound=("f", "g"))


@native("compose", "f g")
def b_compose(f, g):
    from .machine import make_closure
    _fn("compose", f), _fn("compose", g)
    return make_closure(_COMPOSE, Env({"f": f, "g": g}, None))


@native("attempt", "action")
def b_attempt(action):
    """attempt(() => e): ok(value), or err({code, message}) for a catchable fault. attempt(plan): a plan whose
    failures, when it runs, become err(...) (Extension<Result>)."""
    hook = ATTEMPT_HOOKS.get(type(action))
    if hook is not None:
        return hook(action)
    _fn("attempt", action)
    try:
        v = yield Call(action, [])
    except Fault as f:
        if f.fatal:
            raise
        return Tagged("err", f.as_record())
    return Tagged("ok", v)


ATTEMPT_HOOKS = {}

RESERVED = {"denied"}       # with values.FATAL: codes only the host and the interpreter raise (fail can't)


@native("fail", "error")
def b_fail(error):
    """fail({code, message?}): raise a catchable fault with that code, marked origin "program" (attempt gives
    err({code, message, origin: "program"})). The host's reserved codes (denied, the fatal ones) are the fault arg.
    Other fields (an origin caught by attempt) are ignored. spec/composition.md §7.1."""
    from .values import FATAL
    if type(error) is not dict:
        raise Fault("type", f"fail: expected a record {{code: Str, message?: Str}}, got {describe(error)}")
    code, message = error.get("code"), error.get("message", "")
    if type(code) is not str:
        raise Fault("type", f"fail: the code is a Str, got {describe(code) if 'code' in error else 'none'}")
    if type(message) is not str:
        raise Fault("type", f"fail: the message is a Str, got {describe(message)}")
    if not code:
        raise Fault("arg", "fail: the code is a non-empty Str")
    if code in RESERVED or code in FATAL:
        raise Fault("arg", f"fail: {quote(code)} is reserved for the host")
    raise Fault(code, message, "program")


# ----------------------------------------------------------------------------------- computational dictionaries

TAG_CONTEXT = {"some": "Option", "none": "Option", "ok": "Result", "err": "Result", "known": "Known",
               "unknown": "Known"}
SUCCESS = {"Option": "some", "Result": "ok", "Known": "known"}
CONTEXT_OF = []         # extra (value -> context name or None) rules, e.g. plans
DICTS = {}              # context name -> the dictionary record
DICT_NAMES = {}         # id(dictionary) -> name, for messages


def context_name(v):
    t = type(v)
    if t is list:
        return "List"
    if t is Tagged:
        c = TAG_CONTEXT.get(v.tag)          # only well-formed variants are computations
        if c is not None and v.has_value == (v.tag != "none"):
            return c
        return None
    for rule in CONTEXT_OF:
        c = rule(v)
        if c is not None:
            return c
    return None


def need(v, ctx, what):
    c = context_name(v)
    if c is None:
        if what == "do: a statement":
            raise Fault("context", f"a statement in a do block must be a computation, got {describe(v)}: use let")
        raise Fault("context", f"{what}: expected a computation" + (f" in {ctx}" if ctx else "")
                    + f", got {describe(v)}")
    if ctx is not None and c != ctx:
        raise Fault("context", f"{what}: a {c} where a {ctx} was expected (convert it explicitly)")
    return c


def resolve(v, ctx, what):
    """v as a computation of the standard dictionary ctx: a Pure becomes ctx's pure, anything else is checked."""
    if type(v) is Pure:
        return DICTS[ctx]["pure"].impl(v.value)
    need(v, ctx, what)
    return v


def dict_name(d):
    return DICT_NAMES.get(id(d), "this dictionary")


def _tagged_dict(name):
    s = SUCCESS[name]

    def pure(value):
        return Tagged(s, value)

    def map_(m, f):
        m = resolve(m, name, f"{name}.map")
        if m.tag != s:
            return m
        r = yield Call(f, [m.value])
        return Tagged(s, r)

    def flat_map(m, f):
        m = resolve(m, name, f"{name}.flat_map")
        if m.tag != s:
            return m
        r = yield Call(f, [m.value])
        r = resolve(r, name, f"{name}.flat_map's function result")
        return r

    def product(a, b):
        a = resolve(a, name, f"{name}.product")
        b = resolve(b, name, f"{name}.product")
        if a.tag != s:
            return a
        if b.tag != s:
            return b
        return Tagged(s, [a.value, b.value])

    def apply(mf, mx):
        r = product(mf, mx)
        if r.tag != s:
            return r
        y = yield Call(r.value[0], [r.value[1]])
        return Tagged(s, y)

    def has(value):
        return context_name(value) == name or type(value) is Pure
    return {"pure": pure, "map": map_, "flat_map": flat_map, "product": product, "apply": apply, "has": has}


def _list_dict():
    def pure(value):
        return [value]

    def map_(m, f):
        m = resolve(m, "List", "List.map")
        out = []
        for x in m:
            out.append((yield Call(f, [x])))
        return out

    def flat_map(m, f):
        m = resolve(m, "List", "List.flat_map")
        out = []
        for x in m:
            r = yield Call(f, [x])
            r = resolve(r, "List", "List.flat_map's function result")
            out.extend(r)
        return out

    def product(a, b):
        a = resolve(a, "List", "List.product")
        b = resolve(b, "List", "List.product")
        out = []
        for x in a:
            for y in b:
                out.append([x, y])
                if len(out) % TICK_EVERY == 0:
                    yield Call(_TICK, [])
        return out

    def apply(mf, mx):
        mf = resolve(mf, "List", "List.apply")
        mx = resolve(mx, "List", "List.apply")
        out = []
        for f in mf:
            for x in mx:
                out.append((yield Call(f, [x])))
        return out

    def has(value):
        return type(value) is list or type(value) is Pure
    return {"pure": pure, "map": map_, "flat_map": flat_map, "product": product, "apply": apply, "has": has}


_DICT_PARAMS = {"pure": "value", "map": "m f", "flat_map": "m f", "product": "a b", "apply": "mf mx",
                "has": "value"}


def register_dict(name, impls):
    d = {}
    for op in sorted(impls):
        fn = impls[op]
        spec = [(p, True) for p in _DICT_PARAMS.get(op, "").split()] if op in _DICT_PARAMS else \
            [(p, True) for p in inspect.signature(fn).parameters]
        d[op] = Native(f"{name}.{op}", spec, fn, inspect.isgeneratorfunction(fn))
    DICTS[name] = d
    DICT_NAMES[id(d)] = name
    LIB[name] = d
    return d


def _plan_dict():
    """Extension: each operation builds a node; nothing runs until a host executes the plan (spec/effects.md)."""
    def pure(value):
        return Extension(("pure", value))

    def map_(m, f):
        m = resolve(m, "Extension", "Extension.map")
        return Extension(("map", m, _fn("Extension.map", f)))

    def flat_map(m, f):
        m = resolve(m, "Extension", "Extension.flat_map")
        return Extension(("bind", m, _fn("Extension.flat_map", f)))

    def product(a, b):
        a = resolve(a, "Extension", "Extension.product")
        b = resolve(b, "Extension", "Extension.product")
        return Extension(("all", [a, b]))

    def sequence(ms):
        if type(ms) is not list:
            raise Fault("type", f"Extension.sequence: expected a list of plans, got {describe(ms)}")
        return Extension(("all", [resolve(m, "Extension", "Extension.sequence") for m in ms]))

    def has(value):
        return type(value) is Extension or type(value) is Pure

    def restrict(policy, m):
        """m, run under the current context intersected with policy (a Request -> Decision function): it can only
        remove authority (spec/extension.md §3)."""
        m = resolve(m, "Extension", "Extension.restrict")
        return Extension(("restrict", _fn("Extension.restrict", policy), m))

    def sudo(m):
        """m, run in an elevated scope if the host approves it when execution reaches it: ask becomes allowed,
        deny stays denied; the scope ends with m."""
        m = resolve(m, "Extension", "Extension.sudo")
        return Extension(("sudo", m))
    return {"pure": pure, "map": map_, "flat_map": flat_map, "product": product, "sequence": sequence, "has": has,
            "restrict": restrict, "sudo": sudo}


_DICT_PARAMS["sequence"] = "ms"
_DICT_PARAMS["restrict"] = "policy m"
_DICT_PARAMS["sudo"] = "m"
CONTEXT_OF.append(lambda v: "Extension" if type(v) is Extension else None)
ATTEMPT_HOOKS[Extension] = lambda p: Extension(("attempt", p))      # attempt(plan): Extension<Result>, failures caught when run

for _n in ("Option", "Result", "Known"):
    register_dict(_n, _tagged_dict(_n))
register_dict("List", _list_dict())
register_dict("Extension", _plan_dict())


def dict_of(ctx, what):
    """A dictionary argument: a record with the operations (a standard one or a user's)."""
    if type(ctx) is dict:
        return ctx
    getter = getattr(ctx, "dictionary", None)
    if getter is not None:
        return getter()
    raise Fault("type", f"{what}: expected a computational dictionary (Option, Result, Known, List, Extension or a "
                f"record of operations), got {describe(ctx)}")


PRELUDE_PUBLIC = set()  # names the prelude added to LIB
PRELUDE = {}            # private prelude functions (lisse/prelude.lis), filled in by lisse/__init__.py
DERIVABLE = {"map": ("flat_map", "pure"), "product": ("flat_map",), "apply": ("flat_map",)}


def _own(d, op):
    """The dictionary's own operation op (null counts as absent); a non-function is the fault `context`."""
    f = d.get(op)
    if f is not None and not is_fn(f):
        raise Fault("context", f"{dict_name(d)}'s {op} is not a function ({describe(f)})")
    return f


def _op(d, op, what):
    """A dictionary's operation, or one derived: apply from product and map (natively, so a malformed product is a
    `context` fault), sequence natively, the rest from pure and flat_map (prelude)."""
    f = _own(d, op)
    if f is not None:
        return f
    if op == "apply" and d.get("product") is not None:
        return Partial(_APPLY_VIA_PRODUCT, {"d": d})
    if op == "sequence":
        return Partial(LIB["sequence"], {"ctx": d})
    needs = DERIVABLE.get(op)
    if needs and all(n in d for n in needs) and ("map" in d or "pure" in d) and PRELUDE:
        return Partial(PRELUDE["derive_" + op], {"d": d})
    raise Fault("context", f"{what}: {dict_name(d)} has no {op}" +
                (" (and no pure and flat_map to derive it from)" if needs else ""))


@native("operation", "ctx name")
def b_operation(ctx, name):
    """A dictionary's operation by name, derived from pure and flat_map when the dictionary has none."""
    if not isinstance(name, str):
        raise Fault("type", f"operation: the name is a Str, got {describe(name)}")
    return _op(dict_of(ctx, "operation"), name, "operation")


def context_dict(v, what):
    return DICTS[need(v, None, what)]


@native("context_of", "value")
def b_context_of(value):
    c = context_name(value)
    return None if c is None else DICTS[c]


@native("context_for", "value")
def b_context_for(value):
    """The dictionary of a computation (the first one bound in a do block fixes the block's context)."""
    if type(value) is Pure:
        raise Fault("context", "do: the first computation bound has no context yet (traverse or sequence of an empty "
                    "list): name the block's, do Extension { ... }, or pass it, traverse(xs, f, Extension)")
    return context_dict(value, "do: a statement")


@native("in_context", "ctx value")
def b_in_context(ctx, value):
    """value, checked to be a computation of ctx when ctx can tell (a final `<- e` in a do block)."""
    d = dict_of(ctx, "do")
    if type(value) is Pure:
        return TailCall(_op(d, "pure", "do"), [value.value])
    has = d.get("has")
    if has is None:
        return value
    ok = yield Call(has, [value])
    if ok is not True and ok is not False:
        raise Fault("type", f"do: {dict_name(d)}'s has must give a Bool, got {describe(ok)}")
    if ok is not True:
        raise Fault("context", f"do: a {context_name(value) or describe(value)} where a {dict_name(d)} was expected")
    return value


@native("as_dictionary", "ctx")
def b_as_dictionary(ctx):
    """ctx, if it is a computational dictionary (do C { ... } checks C with it)."""
    dict_of(ctx, "do")
    return ctx


@native("pure", "ctx value")
def b_pure(ctx, value):
    d = dict_of(ctx, "pure")
    return TailCall(_op(d, "pure", "pure"), [value])


def _resolved(d, vs, what):
    """vs with each Pure made d's pure (a generator: a user's pure is Lisse code)."""
    out = []
    for v in vs:
        out.append((yield Call(_op(d, "pure", what), [v.value])) if type(v) is Pure else v)
    return out


def _context(vs, ctx, what):
    """The dictionary of a generic operation: ctx when given, else that of the first argument with a context (a Pure
    has none); None when every argument is a Pure."""
    if not (ctx is NOPAY or ctx is None):
        return dict_of(ctx, what)
    for v in vs:
        if type(v) is not Pure:
            return context_dict(v, what)
    return None


def _generic(op, nfn):
    def impl(m, f, ctx):
        if nfn is not None:
            _fn(op, f)
        d = _context([m] if nfn else [m, f], ctx, op)
        if d is None:           # by the laws, in every context: map(pure x, f) = pure(f(x)), flat_map(pure x, f) = f(x),
            if op == "map":     # product(pure x, pure y) = pure([x, y])
                return Pure((yield Call(f, [m.value])))
            if op == "flat_map":
                return TailCall(f, [m.value])
            return Pure([m.value, f.value])
        args = yield from _resolved(d, [m, f], op)
        return TailCall(_op(d, op, op), args)
    return impl


native("map", "m f ?ctx")(_generic("map", 1))
native("flat_map", "m f ?ctx")(_generic("flat_map", 1))
native("product", "a b ?ctx")(_generic("product", None))


@native("apply", "mf mx ?ctx")
def b_apply(mf, mx, ctx):
    d = _context([mf, mx], ctx, "apply")
    if d is None:               # apply(pure f, pure x) = pure(f(x))
        return Pure((yield Call(mf.value, [mx.value])))
    args = yield from _resolved(d, [mf, mx], "apply")
    return TailCall(_op(d, "apply", "apply"), args)


def _pair(what, v):
    if type(v) is not list or len(v) != 2:
        raise Fault("context", f"{what}: the dictionary's product must give pairs [a, b], got {describe(v)}")
    return v


def _apply_pair(pair):
    f, x = _pair("apply", pair)
    return TailCall(f, [x])


def _snoc(pair):
    """The derived sequence accumulates a chain [previous, x] (null when empty): constant work per element."""
    xs, x = _pair("sequence", pair)
    if not (xs is None or (type(xs) is list and len(xs) == 2)):
        raise Fault("context", f"sequence: the dictionary must carry the accumulated values, got {describe(xs)}")
    return [xs, x]


def _unchain(chain):
    out = []
    while chain is not None:
        if type(chain) is not list or len(chain) != 2:
            raise Fault("context", f"sequence: the dictionary must carry the accumulated values, got "
                        f"{describe(chain)}")
        chain, x = chain
        out.append(x)
    out.reverse()
    return out


def _apply_via_product(d, mf, mx):
    pair = yield Call(_op(d, "product", "apply"), [mf, mx])
    return TailCall(_op(d, "map", "apply"), [pair, _APPLY_PAIR])


_APPLY_PAIR = Native("apply_pair", [("pair", True)], _apply_pair, False)
_SNOC = Native("snoc", [("pair", True)], _snoc, False)
_UNCHAIN = Native("unchain", [("chain", True)], _unchain, False)
_APPLY_VIA_PRODUCT = Native("apply", [("d", True), ("mf", True), ("mx", True)], _apply_via_product, True)
_TICK = Native("tick", [], lambda: None, False)
TICK_EVERY = 256            # a long native loop yields to the machine this often, so `poll` can cancel it


@native("sequence", "ms ?ctx")
def b_sequence(ms, ctx):
    if type(ms) is not list:
        raise Fault("type", f"sequence: expected a list of computations, got {describe(ms)}")
    d = _context(ms, ctx, "sequence")
    if d is None:               # no element tells the context (none at all, or only Pure ones): a Pure itself
        return Pure([m.value for m in ms])
    if any(type(m) is Pure for m in ms):
        ms = yield from _resolved(d, ms, "sequence")
    own = _own(d, "sequence") if not (ctx is NOPAY or ctx is None) else None
    if own is not None:
        return TailCall(own, [ms])
    if not ms:
        return TailCall(_op(d, "pure", "sequence"), [[]])
    name = DICT_NAMES.get(id(d))
    if name in SUCCESS or name == "List":
        for m in ms:
            need(m, name, "sequence")
        if name == "List":
            rows, n = [None], 0          # rows as [previous, x] chains (no copying), flattened at the end
            for m in ms:
                new = []
                for r in rows:
                    for x in m:
                        new.append([r, x])
                        n += 1
                        if n % TICK_EVERY == 0:
                            yield Call(_TICK, [])
                rows = new
            return [_unchain(r) for r in rows]
        s = SUCCESS[name]
        for m in ms:
            if m.tag != s:
                return m      # the first failure, left to right (as product does)
        return Tagged(s, [m.value for m in ms])
    own = _own(d, "sequence")
    if own is not None:
        return TailCall(own, [ms])
    # derived: fold with product and map (no dependence between elements), accumulating a chain
    acc = yield Call(_op(d, "pure", "sequence"), [None])
    for m in ms:
        pair = yield Call(_op(d, "product", "sequence"), [acc, m])
        acc = yield Call(_op(d, "map", "sequence"), [pair, _SNOC])
    return TailCall(_op(d, "map", "sequence"), [acc, _UNCHAIN])


@native("traverse", "xs f ?ctx")
def b_traverse(xs, f, ctx):
    _fn("traverse", f)
    if type(xs) is not list:
        raise Fault("type", f"traverse: expected a list, got {describe(xs)}")
    ms = []
    for x in xs:
        ms.append((yield Call(f, [x])))
    return TailCall(LIB["sequence"], [ms, ctx] if ctx is not NOPAY else [ms])


@native("to_result", "value error")
def b_to_result(value, error):
    if type(value) is Tagged and context_name(value) in ("Option", "Known"):
        if value.tag in ("some", "known"):
            return Tagged("ok", value.value)
        return Tagged("err", error)
    raise Fault("type", f"to_result: expected an Option or a Known, got {describe(value)}")


@native("to_option", "value")
def b_to_option(value):
    if type(value) is Tagged and context_name(value) in ("Result", "Known"):
        if value.tag in ("ok", "known"):
            return Tagged("some", value.value)
        return NONE
    raise Fault("type", f"to_option: expected a Result or a Known, got {describe(value)}")


# ------------------------------------------------------------------------------------------------- collections

@native("len", "value")
def b_len(value):
    if type(value) in (str, list, dict):
        return len(value)
    raise Fault("type", f"len: expected a Str, List or Record, got {describe(value)}")


@native("filter", "xs f")
def b_filter(xs, f):
    out = []
    for x in _list("filter", xs):
        if _pred("filter", (yield Call(f, [x]))):
            out.append(x)
    return out


@native("reduce", "xs init f")
def b_reduce(xs, init, f):
    acc = init
    for x in _list("reduce", xs):
        acc = yield Call(f, [acc, x])
    return acc


@native("sort_by", "xs f")
def b_sort_by(xs, f):
    keys = []
    for x in _list("sort_by", xs):
        keys.append((yield Call(f, [x])))
    _sort_keys("sort_by", keys)
    order = sorted(range(len(xs)), key=lambda i: keys[i])
    return [xs[i] for i in order]


@native("sort", "xs")
def b_sort(xs):
    _sort_keys("sort", _list("sort", xs))
    return sorted(xs)


native("reverse", "xs")(lambda xs: _list("reverse", xs)[::-1])


@native("take", "xs n")
def b_take(xs, n):
    _nat("take", n)
    return _list("take", xs)[:n]


@native("drop", "xs n")
def b_drop(xs, n):
    _list("drop", xs)
    return xs[_nat("drop", n):]


@native("zip", "a b")
def b_zip(a, b):
    n = min(len(_list("zip", a)), len(_list("zip", b)))
    return [[a[i], b[i]] for i in range(n)]


@native("any", "xs f")
def b_any(xs, f):
    for x in _list("any", xs):
        if _pred("any", (yield Call(f, [x]))):
            return True
    return False


@native("all", "xs f")
def b_all(xs, f):
    for x in _list("all", xs):
        if not _pred("all", (yield Call(f, [x]))):
            return False
    return True


@native("count", "xs ?f")
def b_count(xs, f):
    _list("count", xs)
    if f is NOPAY:
        return len(xs)
    n = 0
    for x in xs:
        if _pred("count", (yield Call(f, [x]))):
            n += 1
    return n


@native("sum", "xs")
def b_sum(xs):
    total = 0
    for x in _list("sum", xs):
        total = arith("add", total, _num("sum", x))
    return total


def _minmax(name, xs, pick):
    _sort_keys(name, _list(name, xs))
    return _opt(pick(xs) if xs else NOPAY)


native("min", "xs")(lambda xs: _minmax("min", xs, min))
native("max", "xs")(lambda xs: _minmax("max", xs, max))


@native("group_by", "xs f")
def b_group_by(xs, f):
    out = {}
    for x in _list("group_by", xs):
        k = yield Call(f, [x])
        if type(k) is not str:
            raise Fault("type", f"group_by: keys are strings, got {describe(k)}")
        out.setdefault(k, []).append(x)
    return dict(sorted(out.items()))


@native("unique", "xs")
def b_unique(xs):
    # strings, numbers and booleans are found by hashing (kind, value): linear for the usual lists of keys; other
    # values are compared (equal) with the other non-scalar values kept so far. NaN equals nothing: never hashed
    out, scalars, others = [], set(), []
    for x in _list("unique", xs):
        k = _kind(x)
        if k in ("str", "bool", "num") and x == x:
            if (k, x) in scalars:
                continue
            scalars.add((k, x))
        elif k == "null":
            if ("null", None) in scalars:
                continue
            scalars.add(("null", None))
        else:
            if any(equal(x, y) for y in others):
                continue
            others.append(x)
        out.append(x)
    return out


@native("range", "a ?b")
def b_range(a, b):
    lo, hi = (0, a) if b is NOPAY else (a, b)
    if not (is_int(lo) and is_int(hi)):
        raise Fault("type", "range: expected integers")
    return list(range(lo, hi))


@native("find", "xs f")
def b_find(xs, f):
    for x in _list("find", xs):
        if _pred("find", (yield Call(f, [x]))):
            return Tagged("some", x)
    return NONE


native("first", "xs")(lambda xs: Tagged("some", xs[0]) if _list("first", xs) else NONE)
native("last", "xs")(lambda xs: Tagged("some", xs[-1]) if _list("last", xs) else NONE)


@native("concat", "xss")
def b_concat(xss):
    out = []
    for xs in _list("concat", xss):
        out.extend(_list("concat", xs))
    return out


native("keys", "r")(lambda r: sorted(_rec("keys", r)))
native("values", "r")(lambda r: [r[k] for k in sorted(_rec("values", r))])
native("entries", "r")(lambda r: [[k, r[k]] for k in sorted(_rec("entries", r))])


@native("merge", "a b")
def b_merge(a, b):
    out = dict(_rec("merge", a))
    out.update(_rec("merge", b))
    return dict(sorted(out.items()))


def _names(name, ks):
    if type(ks) is not list or not all(type(k) is str for k in ks):
        raise Fault("type", f"{name}: expected a list of strings")
    return ks


@native("pick", "r keys")
def b_pick(r, keys):
    _rec("pick", r)
    return dict(sorted((k, r[k]) for k in _names("pick", keys) if k in r))


@native("omit", "r keys")
def b_omit(r, keys):
    drop = set(_names("omit", keys))
    return {k: v for k, v in _rec("omit", r).items() if k not in drop}


@native("has", "r key")
def b_has(r, key):
    return _str("has", key) in _rec("has", r)


# ------------------------------------------------------------------------------------------------------ strings

native("lower", "s")(lambda s: _str("lower", s).lower())
native("upper", "s")(lambda s: _str("upper", s).upper())
native("trim", "s")(lambda s: _str("trim", s).strip(" \t\n\r\x0b\x0c"))


@native("split", "s sep")
def b_split(s, sep):
    _str("split", s)
    return list(s) if _str("split", sep) == "" else s.split(sep)


@native("join", "xs sep")
def b_join(xs, sep):
    parts = [_str("join", x) for x in _list("join", xs)]
    return _str("join", sep).join(parts)


@native("contains", "v x")
def b_contains(v, x):
    if type(v) is str:
        return _str("contains", x) in v
    if type(v) is list:
        return any(equal(x, y) for y in v)
    raise Fault("type", f"contains: expected a Str or a List, got {describe(v)}")


@native("starts_with", "s prefix")
def b_starts_with(s, prefix):
    _str("starts_with", prefix)
    return _str("starts_with", s).startswith(prefix)


@native("ends_with", "s suffix")
def b_ends_with(s, suffix):
    _str("ends_with", suffix)
    return _str("ends_with", s).endswith(suffix)


@native("replace", "s old new")
def b_replace(s, old, new):
    _str("replace", s), _str("replace", old), _str("replace", new)
    if old == "":
        raise Fault("arg", "replace: the text to replace is empty")
    return s.replace(old, new)


@native("str", "v")
def b_str(v):
    if type(v) is str:
        return v
    if v is None:
        return "null"
    if v is True or v is False:
        return "true" if v else "false"
    if is_num(v):
        return numstr(v)
    raise Fault("type", f"str: expected a number, string, bool or null, got {describe(v)}")


# ------------------------------------------------------------------------------------------------------ numbers

def _round_half_away(x):
    return math.floor(x + 0.5) if x >= 0 else -math.floor(-x + 0.5)


native("round", "x")(lambda x: x if is_int(x) else norm(_round_half_away(_num("round", x))))
native("floor", "x")(lambda x: norm(math.floor(_num("floor", x))))
native("ceil", "x")(lambda x: norm(math.ceil(_num("ceil", x))))
native("abs", "x")(lambda x: norm(abs(_num("abs", x))))


@native("clamp", "x lo hi")
def b_clamp(x, lo, hi):
    _num("clamp", x), _num("clamp", lo), _num("clamp", hi)
    if lo > hi:
        raise Fault("arg", "clamp: lo > hi")
    return min(max(x, lo), hi)


# ------------------------------------------------------------------------------------------------------- types

from . import types as T                    # noqa: E402
from .types import CHECK, CONFORMS          # noqa: E402

LIB["check"] = CHECK
LIB["conforms"] = CONFORMS
LIB.update(T.PRIM)
for _name, _ctor in T.ctors(DICTS).items():
    LIB[_name] = _ctor
    if _ctor.dict is not None:
        DICT_NAMES[id(_ctor.dict)] = _name


@native("refine", "type predicate")
def b_refine(type, predicate):
    """The values of `type` for which `predicate` (pure, giving a Bool) holds."""
    _fn("refine", predicate)
    return T.Type("Refine", (T.as_type(type), predicate))


@native("nominal", "id type")
def b_nominal(id, type):
    """A nominal type: values made by calling it, identified by `id` over the representation `type`."""
    if not isinstance(id, str) or not id:
        raise Fault("type", "nominal: the identity is a non-empty Str")
    return T.NominalType("Nominal", (id, T.as_type(type)))


@native("unbrand", "value")
def b_unbrand(value):
    if not isinstance(value, T.Branded):
        raise Fault("type", f"unbrand: expected a nominal value, got {describe(value)}")
    return value.value


@native("type_of_brand", "value")
def b_brand_id(value):
    return value.id if isinstance(value, T.Branded) else None


@native("type_name", "type")
def b_type_name(type):
    """The text of a type, cut (with …) past TYPE_NAME_MAX characters: a shared type can be exponentially long."""
    return T.type_str(T.as_type(type), TYPE_NAME_MAX)


TYPE_NAME_MAX = 1_000_000


@native("sig", "fn")
def b_sig(fn):
    """{params: [{name, type, required}], returns}: a function's still-unbound parameters, in order. A type that
    depends on parameters not bound yet is #unresolved({needs: [names]})."""
    _fn("sig", fn)
    base, bound = (fn.fn, fn.bound) if isinstance(fn, Partial) else (fn, {})
    params, returns = [], T.ANY
    if isinstance(base, Closure):
        from .core import free_vars
        names = {p.name for p in base.params if p.name != "_"}
        for p in base.params:
            if p.name in bound:
                continue
            if p.type is ABSENT:
                t = T.ANY
            else:
                deps = free_vars(p.type) & names
                missing = sorted(deps - set(bound))
                t = Tagged("unresolved", {"needs": missing}) if missing else \
                    T.as_type((yield Eval(p.type, Env({d: bound[d] for d in deps}, base.env))))
            params.append({"name": p.name, "required": p.default is ABSENT, "type": t})
        if base.ret is not ABSENT:
            deps = free_vars(base.ret) & names
            missing = sorted(deps - set(bound))
            returns = Tagged("unresolved", {"needs": missing}) if missing else \
                T.as_type((yield Eval(base.ret, Env({d: bound[d] for d in deps}, base.env))))
    elif isinstance(base, T.Contracted):
        for (name, _), t in zip(base.params_of(), base.type.args[0]):
            if name not in bound:
                params.append({"name": name, "required": True, "type": t})
        returns = base.type.args[1]
    elif hasattr(base, "field_types"):
        types = base.field_types()
        for name, req in params_of(base):
            if name not in bound:
                params.append({"name": name, "required": req, "type": types[name]})
        returns = T.Type("Extension", [base.output])
    elif getattr(base, "open_record", False):        # a composite: its declared input's fields
        types = base.input.args[0] if base.input is not None else {}
        for name, req in params_of(base):
            if name not in bound:
                params.append({"name": name, "required": req, "type": types[name]})
        returns = T.Type("Extension", [base.output if base.output is not None else T.ANY])
    else:
        for name, req in params_of(base):
            if name not in bound:
                params.append({"name": name, "required": req, "type": T.ANY})
    return {"params": params, "returns": returns}
