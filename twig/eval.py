"""The pure evaluator (SPEC §6, §7, §9). It has no I/O: its inputs are the core, values, and the host's tables."""

import time

from .values import (Fault, Tagged, NONE, NOPAY, Closure, Builtin, Command, Partial, Contracted, Plan, Context,
                     Namespace, Ref, Handle, FUNCTIONS, kind, describe, is_num, is_int, norm, equal, quote, SAFE)
from .types import Conformer, type_str, record_props
from .core import CONTEXTS
from . import syntax

DEFAULT_FUEL = 1_000_000
MAX_SIZE = 1_000_000
MAX_EVAL_DEPTH = 200
ENV_CHUNK = 16


class Budget:
    """One per top-level computation, shared by every continuation it runs (SPEC §14)."""

    def __init__(self, fuel=DEFAULT_FUEL, effects=1000, deadline=None, max_size=MAX_SIZE, clock=time.monotonic):
        self.fuel, self.start_fuel = fuel, fuel
        self.effects = effects
        self.deadline = deadline          # an absolute clock() value, or None
        self.max_size = max_size
        self.clock = clock
        self._tick = 0

    @property
    def used(self):
        return self.start_fuel - self.fuel

    def charge(self, n):
        self.fuel -= n
        if self.fuel < 0:
            raise Fault("fuel", "out of fuel")
        self._tick += n
        if self.deadline is not None and self._tick >= 4096:
            self._tick = 0
            self.check_deadline()

    def check_deadline(self):
        if self.deadline is not None and self.clock() > self.deadline:
            raise Fault("deadline", "past the deadline")

    def effect(self):
        self.effects -= 1
        if self.effects < 0:
            raise Fault("effects", "too many effects")
        self.check_deadline()


class Host:
    """What a host gives an evaluation (SPEC §12). This base host has commands' signatures and constants but
    executes nothing; see twig.host.MockHost for one that does."""

    def __init__(self, commands=None, constants=None, domain=None):
        from .syntax import parse_type
        self.commands = {}
        for name, s in (commands or {}).items():
            s = dict(s or {})
            for k in ("input", "output"):
                if isinstance(s.get(k), str) and not _is_type_name(s[k]):
                    s[k] = parse_type(s[k])
                s.setdefault(k, "Any")
            self.commands[name] = s
        self.constants = dict(constants or {})
        self.domain = domain or {"types": {}}
        self.prefixes = set()
        for name in self.commands:
            parts = name.split(".")
            for i in range(1, len(parts)):
                self.prefixes.add(".".join(parts[:i]))

    def implements(self, type_, iface):
        t = self.domain.get("types", {}).get(type_)
        return bool(t) and iface in t.get("implements", ())

    def invoke(self, caller, cmd, args):
        raise Fault("denied", f"this host executes nothing ({cmd})")


def _env_get(env, name):
    n = 0
    while env is not None:
        if env[0] == name:
            return True, env[1], n
        env = env[2]
        n += 1
    return False, None, n


def json_size(j):
    """Nodes and characters of a JSON value (a core, a type): what encoding it writes."""
    if isinstance(j, list):
        return 1 + sum(json_size(x) for x in j)
    if isinstance(j, dict):
        return 1 + sum(len(k) + json_size(x) for k, x in j.items())
    return 1 + (len(j) if isinstance(j, str) else 0)


def _plan_size(cx, node):
    h = node[0]
    if h == "pure":
        return 1 + cx.size(node[1])
    if h == "invoke":
        return 1 + len(node[1]) + cx.size(node[2])
    if h in ("map", "bind"):
        return 1 + cx.size(node[1]) + cx.size(node[2])
    if h == "all":
        return 1 + sum(cx.size(p) for p in node[1])
    if h == "attempt":
        return 1 + cx.size(node[1])
    return 1 + cx.json_cached(node[1]) + cx.size(node[2])


def _is_type_name(s):
    return s in ("Any", "Null", "Bool", "Num", "Int", "Str", "Stream")


class Ctx:
    def __init__(self, host=None, budget=None):
        self.host = host or Host()
        self.budget = budget or Budget()
        self.depth = 0
        self.conf = Conformer(self)
        self._sizes = {}
        self._keep = []
        self._lits = {}
        self._json = {}      # id(core or type node) -> (node, size): per evaluation, freed with it
        self._free = {}      # id(fn body) -> (body, free variables)

    def json_cached(self, j):
        """json_size of a core/type node, computed once per evaluation and charged then."""
        if not isinstance(j, (list, dict)):
            return json_size(j)
        hit = self._json.get(id(j))
        if hit is not None and hit[0] is j:
            return hit[1]
        n = json_size(j)
        self.charge(n // 16)
        self._json[id(j)] = (j, n)
        return n

    def free_of(self, c):
        hit = self._free.get(id(c.body))
        if hit is not None and hit[0] is c.body:
            return hit[1]
        from .core import free_vars
        fv = sorted(free_vars(["fn", c.params, c.ret, c.body]))
        self.charge(self.json_cached(c.body) // 16)
        self._free[id(c.body)] = (c.body, fv)
        return fv

    def charge(self, n=1):
        if n:
            self.budget.charge(n)

    def conform(self, t, v, where):
        if t is None or t == "Any":
            return v
        return self.conf.conform(t, v, where)

    def size(self, v):
        """A value's total size (memoised per object, so a shared part costs once to measure)."""
        if isinstance(v, str):
            return 1 + len(v)
        if not isinstance(v, (list, dict, Tagged, Closure, Partial, Contracted, Plan, Ref)):
            return 1
        s = self._sizes.get(id(v))
        if s is not None:
            return s
        # every kind that holds values counts what it holds (what encoding it would write): a shared part counts
        # each time it appears, so a DAG of closures or plans can't hide an exponential encoding behind O(1) fuel
        if isinstance(v, list):
            s = 1 + sum(self.size(x) for x in v)
        elif isinstance(v, dict):
            s = 1 + sum(len(k) + self.size(x) for k, x in v.items())
        elif isinstance(v, Tagged):
            s = 1 + len(v.tag) + (self.size(v.value) if v.has_value else 0)
        elif isinstance(v, Closure):
            s = 1 + self.json_cached(v.body) + sum(self.json_cached(p) for p in v.params)
            for name in self.free_of(v):
                found, val, walked = _env_get(v.env, name)
                self.charge(walked // ENV_CHUNK)
                if found:
                    s += len(name) + self.size(val)
        elif isinstance(v, Partial):
            s = 1 + self.size(v.fn) + sum(len(k) + self.size(x) for k, x in v.bound.items())
        elif isinstance(v, Contracted):
            s = 1 + self.json_cached(v.type) + self.size(v.fn)
        elif isinstance(v, Ref):
            s = 1 + len(v.type) + self.size(v.ref)
        else:
            s = 1 + _plan_size(self, v.node)
        if s > self.budget.max_size:
            raise Fault("limit", "value too large")
        self._sizes[id(v)] = s
        self._keep.append(v)
        return s

    def built(self, v):
        """Check a value just built against the size limit."""
        if self.size(v) > self.budget.max_size:
            raise Fault("limit", "value too large")
        return v


# ------------------------------------------------------------------------------------------------ name resolution

def lookup(cx, env, name):
    n = 0
    e = env
    while e is not None:
        if e[0] == name:
            cx.charge(n // ENV_CHUNK)
            return e[1]
        e = e[2]
        n += 1
    cx.charge(n // ENV_CHUNK)
    return host_name(cx, name)


def host_name(cx, name):
    h = cx.host
    if name in h.constants:
        return h.constants[name]
    if name in h.commands:
        return Command(name, h.commands[name])
    if name in h.prefixes:
        return Namespace(name)
    return builtin_value(name)


def builtin_value(name):
    from . import builtins as B
    if name == "none":
        return NONE
    if name in CONTEXTS:
        return Context(name)
    if name in B.SIGS:
        return Builtin(name)
    raise Fault("unbound", f"unknown name {quote(name)}")


def member(cx, recv, name):
    """recv.name for a namespace or a context."""
    if isinstance(recv, Namespace):
        full = recv.prefix + "." + name
        h = cx.host
        if full in h.commands:
            return Command(full, h.commands[full])
        if full in h.prefixes:
            return Namespace(full)
        raise Fault("no_field", f"no command {quote(full)}")
    if isinstance(recv, Context):
        if name not in ("pure", "map", "flat_map", "product", "apply", "sequence", "traverse"):
            raise Fault("no_field", f"{recv.name} has no operation {quote(name)}")
        return Partial(Builtin(name), {"ctx": recv})
    raise Fault("internal", "member of a non-namespace")


# ---------------------------------------------------------------------------------------------------- evaluation

def ev(cx, e, env):
    cx.depth += 1
    if cx.depth > MAX_EVAL_DEPTH:
        cx.depth -= 1
        raise Fault("depth", "evaluation nested too deeply")
    try:
        cx.charge(1)
        if isinstance(e, str):
            return lookup(cx, env, e)
        if e is None or isinstance(e, bool):
            return e
        if isinstance(e, (int, float)):
            return norm(e)          # one representation per number, whoever wrote the core
        return FORMS[e[0]](cx, e, env)
    finally:
        cx.depth -= 1


def f_lit(cx, e, env):
    """A literal is decoded once per evaluation context (well-formed strings, normalised numbers) and then shared:
    evaluating it again costs its size / 64, as v1 charged, without redoing the work."""
    from .values import decode_json
    hit = cx._lits.get(id(e))
    if hit is not None and hit[0] is e:
        v = hit[1]
    else:
        v = decode_json(e[1])
        cx._lits[id(e)] = (e, v)
    cx.charge(cx.size(v) // 64)
    return v


def f_list(cx, e, env):
    out = [ev(cx, x, env) for x in e[1:]]
    cx.charge(len(out))
    return cx.built(out)


def f_record(cx, e, env):
    from .values import well_formed
    out = {well_formed(k): ev(cx, x, env) for k, x in e[1:]}
    cx.charge(len(out))
    return cx.built(out)


def f_tag(cx, e, env):
    if len(e) == 2:
        return Tagged(e[1])
    return cx.built(Tagged(e[1], ev(cx, e[2], env)))


def f_fn(cx, e, env):
    return cx.built(Closure(e[1], e[2], e[3], env))


def f_call(cx, e, env):
    f = ev(cx, e[1], env)
    args = [ev(cx, x, env) for x in e[2:]]
    return call(cx, f, args)


def f_method(cx, e, env):
    recv = ev(cx, e[1], env)
    name = e[2]
    args = [ev(cx, x, env) for x in e[3:]]
    if isinstance(recv, (Namespace, Context)):
        return call(cx, member(cx, recv, name), args)
    from . import builtins as B
    if name not in B.SIGS:
        raise Fault("type", f"{describe(recv)} has no method {quote(name)} (a function in a field: (r.f)(x))")
    return call(cx, Builtin(name), [recv] + args)


def f_partial(cx, e, env):
    return partial(cx, ev(cx, e[1], env), ev(cx, e[2], env))


def f_field(cx, e, env):
    return field(cx, ev(cx, e[1], env), e[2])


MISSING = object()


def field(cx, v, f, soft=False):
    if isinstance(v, dict) and isinstance(f, str):
        if f in v:
            return v[f]
        if soft:
            return MISSING
        raise Fault("no_field", f"no field {quote(f)}" + (f" (has {', '.join(sorted(v)[:10])})" if v else ""))
    if isinstance(v, list) and is_int(f):
        if f < len(v):
            return v[f]
        if soft:
            return MISSING
        raise Fault("index", f"no element {f} (length {len(v)})")
    if isinstance(v, (Namespace, Context)) and isinstance(f, str):
        return member(cx, v, f)
    if isinstance(v, Ref) and f in ("type", "ref"):
        return v.type if f == "type" else v.ref
    if isinstance(v, Tagged):
        raise Fault("type", f".{f} on {describe(v)}: use match, ?. or ??")
    raise Fault("type", f".{f} on {describe(v)}")


def index(cx, v, i, soft=False):
    if isinstance(v, list):
        if not is_int(i):
            raise Fault("type", f"a list index is an integer, got {describe(i)}")
        if 0 <= i < len(v):
            return v[i]
        if soft:
            return MISSING
        raise Fault("index", f"index {i} out of range (length {len(v)})")
    if isinstance(v, dict):
        if not isinstance(i, str):
            raise Fault("type", f"a record key is a string, got {describe(i)}")
        cx.charge(len(i) // 64)
        return field(cx, v, i, soft)
    if isinstance(v, str):
        if not is_int(i):
            raise Fault("type", f"a string index is an integer, got {describe(i)}")
        if 0 <= i < len(v):
            return v[i]
        if soft:
            return MISSING
        raise Fault("index", f"index {i} out of range (length {len(v)})")
    raise Fault("type", f"[...] on {describe(v)}")


def f_index(cx, e, env):
    return index(cx, ev(cx, e[1], env), ev(cx, e[2], env))


def f_optchain(cx, e, env):
    return opt_field(cx, ev(cx, e[1], env), e[2])


def opt_field(cx, v, f):
    """e?.f (SPEC §6.6): optional access. On a plain value or an Option it gives an Option (some(field) / none); on
    Known and Result it maps inside the context; none, null, unknown and err pass through as values."""
    from .monads import context_of
    c = context_of(v) if isinstance(v, Tagged) else None
    if c is None:
        return _get_opt(cx, v, f)
    if v.tag in ("none", "unknown", "err"):
        return v
    if v.tag == "some":
        return _get_opt(cx, v.value, f)                 # Option's flat_map with get
    return cx.built(Tagged(v.tag, _get_opt(cx, v.value, f)))


def _get_opt(cx, v, f):
    if v is None:
        return NONE
    r = field(cx, v, f, soft=True)
    return NONE if r is MISSING else cx.built(Tagged("some", r))


def f_default(cx, e, env):
    """e ?? d: on values only. d if e is null, none, unknown or err; the payload of some, known or ok; else e."""
    v = ev(cx, e[1], env)
    if v is None:
        return ev(cx, e[2], env)
    from .monads import context_of
    if isinstance(v, Tagged) and context_of(v) is not None:     # well-formed variants only
        if v.tag in ("none", "unknown", "err"):
            return ev(cx, e[2], env)
        return v.value
    return v


def _bool(v, what):
    if not isinstance(v, bool):
        raise Fault("type", f"{what} needs a Bool, got {describe(v)}")
    return v


def f_and(cx, e, env):
    return _bool(ev(cx, e[1], env), "&&") and _bool(ev(cx, e[2], env), "&&")


def f_or(cx, e, env):
    return _bool(ev(cx, e[1], env), "||") or _bool(ev(cx, e[2], env), "||")


def f_not(cx, e, env):
    return not _bool(ev(cx, e[1], env), "!")


def f_neg(cx, e, env):
    v = ev(cx, e[1], env)
    if not is_num(v):
        raise Fault("type", f"-: expected a number, got {describe(v)}")
    return norm(-v) if v != 0 else 0


def f_if(cx, e, env):
    return ev(cx, e[2] if _bool(ev(cx, e[1], env), "?:") else e[3], env)


def arith(cx, op, a, b):
    if op == "+":
        if isinstance(a, str) and isinstance(b, str):
            cx.charge((len(a) + len(b)) // 64 + 1)
            return cx.built(a + b)
        if isinstance(a, list) and isinstance(b, list):
            cx.charge(len(a) + len(b))
            return cx.built(a + b)
    if not (is_num(a) and is_num(b)):
        if op == "+":
            raise Fault("type", f"+: expected two numbers, strings or lists, got {describe(a)} and {describe(b)}")
        raise Fault("type", f"{op}: expected two numbers, got {describe(a)} and {describe(b)}")
    if op in ("/", "%") and b == 0:
        raise Fault("div_zero", "division by zero")
    try:
        if op == "+":
            r = a + b
        elif op == "-":
            r = a - b
        elif op == "*":
            r = a * b
        elif op == "/":
            r = a / b
        elif is_int(a) and is_int(b):
            r = abs(a) % abs(b)
            r = -r if a < 0 else r
        else:
            import math
            r = math.fmod(a, b)
    except OverflowError:
        raise Fault("overflow", "number overflow")
    if not -SAFE <= r <= SAFE:
        raise Fault("overflow", "number overflow")
    return norm(r)


def compare(cx, op, a, b):
    if not ((is_num(a) and is_num(b)) or (isinstance(a, str) and isinstance(b, str))):
        raise Fault("type", f"{op}: expected two numbers or two strings, got {describe(a)} and {describe(b)}")
    if isinstance(a, str):
        cx.charge(min(len(a), len(b)) // 64)
    return {"<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b}[op]


def f_binop(cx, e, env):
    op = e[0]
    a = ev(cx, e[1], env)
    b = ev(cx, e[2], env)
    if op in ("==", "!="):
        r = equal(a, b, cx.charge)
        return r if op == "==" else not r
    if op in ("<", "<=", ">", ">="):
        return compare(cx, op, a, b)
    return arith(cx, op, a, b)


def f_let(cx, e, env):
    v = ev(cx, e[3], env)
    v = cx.conform(e[2], v, f"let {pattern_label(e[1])}")
    env2 = bind(cx, e[1], v, env)
    if env2 is NO_MATCH:
        raise Fault("no_match", f"let: the value doesn't match the pattern ({describe(v)})")
    return ev(cx, e[4], env2)


def f_match(cx, e, env):
    v = ev(cx, e[1], env)
    for pat, body in e[2:]:
        env2 = bind(cx, pat, v, env)
        if env2 is not NO_MATCH:
            return ev(cx, body, env2)
    raise Fault("no_match", f"no arm matches {describe(v)}")


def f_is(cx, e, env):
    v = ev(cx, e[1], env)
    return isinstance(v, Tagged) and v.tag == e[2]


def f_strict(cx, e, env):
    return ev(cx, e[1], env)


def f_context(cx, e, env):
    return Context(e[1])


def f_do(cx, e, env):
    ctx = None
    if e[1] is not None:
        c = ev(cx, e[1], env)
        if not isinstance(c, Context):
            raise Fault("type", f"do expects a context (Option, Result, Known, List, Plan), got {describe(c)}")
        ctx = c.name
    return run_stmts(cx, ctx, e[2], env)


def run_stmts(cx, ctx, s, env):
    from . import monads as M
    while True:
        cx.charge(1)
        h = s[0]
        if h == "let":
            v = cx.conform(s[2], ev(cx, s[3], env), f"let {pattern_label(s[1])}")
            env2 = bind(cx, s[1], v, env)
            if env2 is NO_MATCH:
                raise Fault("no_match", f"let: the value doesn't match the pattern ({describe(v)})")
            env, s = env2, s[4]
            continue
        if h == "pure":
            v = ev(cx, s[1], env)
            if ctx is None:
                raise Fault("context", "this do block's context is unknown: name it (do Option { ... })")
            return M.pure(cx, ctx, v)
        m = ev(cx, s[1] if h in ("cont", "seq") else s[3], env)
        c = M.context_of(m)
        if c is None:
            what = "the final <- expression" if h == "cont" else "a statement in a do block"
            raise Fault("context", f"{what} must be a computation (Option, Result, Known, List, Plan), got "
                                   f"{describe(m)}" + ("; use let" if h != "cont" else ""))
        if ctx is None:
            ctx = c
        elif c != ctx:
            raise Fault("context", f"a {c} in a do block over {ctx} (convert it explicitly)")
        if h == "cont":
            return m
        if h == "seq":
            pat, ty, rest = "_", None, s[2]
        else:
            pat, ty, rest = s[1], s[2], s[4]
        k = Closure([[pat, ty, None]], None, ["do", ["context", ctx], rest], env)
        return M.flat_map(cx, m, k, ctx)


FORMS = {"lit": f_lit, "list": f_list, "record": f_record, "tag": f_tag, "fn": f_fn, "call": f_call,
         "method": f_method, "partial": f_partial, ".": f_field, "index": f_index, "?.": f_optchain,
         "??": f_default, "and": f_and, "or": f_or, "not": f_not, "neg": f_neg, "if": f_if, "let": f_let,
         "match": f_match, "is": f_is, "do": f_do, "strict": f_strict, "context": f_context}
for _op in ("+", "-", "*", "/", "%", "==", "!=", "<", "<=", ">", ">="):
    FORMS[_op] = f_binop


# ------------------------------------------------------------------------------------------------------- patterns

def pattern_label(p):
    return p if isinstance(p, str) else "pattern"


NO_MATCH = object()   # (None is the empty environment)


def bind(cx, p, v, env):
    """Bind a pattern; the extended environment, or NO_MATCH if v doesn't match."""
    if isinstance(p, str):
        return env if p == "_" else (p, v, env)
    h = p[0]
    if h == "tuple":
        if not isinstance(v, list) or len(v) != len(p) - 1:
            return NO_MATCH
        for q, x in zip(p[1:], v):
            env = bind(cx, q, x, env)
            if env is NO_MATCH:
                return NO_MATCH
        return env
    if h == "fields":
        if not isinstance(v, dict):
            return NO_MATCH
        for k, q in p[1:]:
            if k not in v:
                return NO_MATCH
            env = bind(cx, q, v[k], env)
            if env is NO_MATCH:
                return NO_MATCH
        return env
    if h == "tag":
        if not isinstance(v, Tagged) or v.tag != p[1]:
            return NO_MATCH
        if len(p) == 3:
            if not v.has_value:
                return NO_MATCH
            return bind(cx, p[2], v.value, env)
        return env
    if h == "lit":
        from .values import decode_json
        lit = decode_json(p[1])
        if kind(lit) != kind(v):
            return NO_MATCH
        return env if equal(lit, v, cx.charge) else NO_MATCH
    raise Fault("bad_core", f"unknown pattern {h}")


# ---------------------------------------------------------------------------------------------- calling functions

def call(cx, f, pos, named=None):
    """Apply a function value to positional arguments and named ones (from `@`)."""
    named = named or {}
    cx.charge(1)
    if isinstance(f, Closure):
        return call_closure(cx, f, pos, named)
    if isinstance(f, Builtin):
        from . import builtins as B
        return B.call_builtin(cx, f.name, pos, named)
    if isinstance(f, Command):
        return call_command(cx, f, pos, named)
    if isinstance(f, Partial):
        return call(cx, f.fn, pos, {**f.bound, **named})
    if isinstance(f, Contracted):
        return call_contracted(cx, f, pos, named)
    raise Fault("type", f"can't call {describe(f)}")


def call_closure(cx, f, pos, named):
    params = f.params
    if len(pos) > len(params) - len(named):
        raise Fault("arity", f"too many arguments: {len(pos)} given, the function takes "
                             f"{len(params) - len(named)}" + (" more" if named else ""))
    env = f.env
    cx.charge(len(params) // 4)
    it = iter(pos)
    for i, (pat, ty, default) in enumerate(params):
        name = pat if isinstance(pat, str) and pat != "_" else None
        if name is not None and name in named:
            v = named[name]
        else:
            v = next(it, NOPAY)
            if v is NOPAY:
                if default is None:
                    raise Fault("arity", f"missing argument {name or i + 1}")
                v = ev(cx, default, env)
        v = cx.conform(ty, v, f"parameter {name or i + 1}")
        # a function's `_` parameter is the placeholder's: it is bound (elsewhere `_` is a wildcard)
        env2 = ("_", v, env) if pat == "_" else bind(cx, pat, v, env)
        if env2 is NO_MATCH:
            raise Fault("no_match", f"argument {i + 1} doesn't match its pattern ({describe(v)})")
        env = env2
    r = ev(cx, f.body, env)
    return cx.conform(f.ret, r, "the function's result")


def call_command(cx, f, pos, named):
    if len(pos) > 1:
        raise Fault("arity", f"{f.name} takes one record of arguments")
    args = dict(named)
    if pos:
        if not isinstance(pos[0], dict):
            raise Fault("type", f"{f.name} takes a record of arguments, got {describe(pos[0])}")
        for k, v in pos[0].items():
            if k in args:
                raise Fault("rebind", f"{f.name}: {k} is already bound")
            args[k] = v
    args = cx.conform(f.sig.get("input", "Any"), args, f"{f.name} input")
    cx.charge(len(args))
    return cx.built(Plan(("invoke", f.name, args)))


def _command_like(f):
    """A command, possibly partially applied or under contracts: it takes one record."""
    while isinstance(f, (Partial, Contracted)):
        f = f.fn
    return isinstance(f, Command)


def contract_fits(f, t):
    """None if an Fn contract t can describe f, else why not (checked when the contract is applied)."""
    ptypes = t[1]
    if _command_like(f):
        if len(ptypes) != 1:
            return f"a command takes one record, the contract says {len(ptypes)} parameters"
        rp = record_props(ptypes[0])
        if rp is not None and not accepts_any_name(f):
            names = {p["name"] for p in params_of(f)}
            extra = [k for k in rp[0] if k not in names]
            if extra:
                return f"the function doesn't take {extra[0]} (already bound, or not a parameter)"
        return None
    ps = params_of(f)
    required = sum(1 for p in ps if p["required"])
    if len(ptypes) > len(ps) or len(ptypes) < required:
        return f"the function takes {required}" + (f" to {len(ps)}" if len(ps) != required else "") + \
               f" arguments, the contract says {len(ptypes)}"
    return None


def call_contracted(cx, f, pos, named):
    """An Fn<A..., B> contract. Parameter i of the contract is parameter i of the wrapped function, matched by its
    name whether it arrives positionally or bound by `@`; for a command, the one parameter is its input record."""
    ptypes, rtype = f.type[1], f.type[2]
    if _command_like(f.fn):
        if len(ptypes) != 1 or len(pos) > 1:
            raise Fault("contract", f"{f.label}: a command takes one record (caller's fault)")
        args = dict(named)
        if pos:
            if not isinstance(pos[0], dict):
                raise Fault("contract", f"{f.label}: expected a record, got {describe(pos[0])} (caller's fault)")
            for k, v in pos[0].items():
                if k in args:
                    raise Fault("rebind", f"{k} is already bound")
                args[k] = v
        args = cx.conform(ptypes[0], args, f"{f.label}: argument 1 (caller's fault)")
        r = call(cx, f.fn, [args])
    else:
        names = [p["name"] for p in params_of(f.fn)]
        slots, it, used = [], iter(pos), set()
        for i, t in enumerate(ptypes):
            name = names[i] if i < len(names) else None
            if name is not None and name in named:
                v = named[name]
                used.add(name)
            else:
                v = next(it, NOPAY)
                if v is NOPAY:
                    raise Fault("contract", f"{f.label}: missing argument {name or i + 1} (caller's fault)")
            slots.append(cx.conform(t, v, f"{f.label}: argument {name or i + 1} (caller's fault)"))
        if next(it, NOPAY) is not NOPAY or set(named) - used:
            raise Fault("contract", f"{f.label}: expected {len(ptypes)} argument{'s' if len(ptypes) != 1 else ''} "
                                    "(caller's fault)")
        r = call(cx, f.fn, slots)
    return cx.conform(rtype, r, f"{f.label}: result (the function's fault)")


# ------------------------------------------------------------------------------------------ partial application

def params_of(f):
    """The (remaining) parameters of a function: [{name, type, required, default?}], name None if positional-only.
    For a command: its input record's fields (all named); open=True when it accepts other names too."""
    if isinstance(f, Closure):
        out = []
        for pat, ty, default in f.params:
            name = pat if isinstance(pat, str) and pat != "_" else None
            out.append({"name": name, "type": ty or "Any", "required": default is None, "default": default})
        return out
    if isinstance(f, Builtin):
        from . import builtins as B
        return [{"name": n, "type": "Any", "required": req, "default": None} for n, req in B.SIGS[f.name]]
    if isinstance(f, Command):
        rp = record_props(f.sig.get("input"))
        if rp is None:
            return []
        props, optional, _ = rp
        return [{"name": k, "type": t, "required": k not in optional, "default": None} for k, t in props.items()]
    if isinstance(f, Partial):
        return [p for p in params_of(f.fn) if p["name"] not in f.bound]
    if isinstance(f, Contracted):
        if _command_like(f.fn):
            # the contract's one parameter is the input record: its fields, typed by the contract where it says
            rp = record_props(f.type[1][0]) if len(f.type[1]) == 1 else None
            inner = params_of(f.fn)
            if rp is None:
                return inner
            return [{**p, "type": rp[0].get(p["name"], p["type"])} for p in inner] + \
                   [{"name": k, "type": t, "required": k not in rp[1], "default": None}
                    for k, t in rp[0].items() if k not in {p["name"] for p in inner}]
        out = []
        for i, p in enumerate(params_of(f.fn)[:len(f.type[1])]):   # the contract's parameters, no others
            out.append({**p, "type": f.type[1][i]})
        return out
    raise Fault("type", f"{describe(f)} is not a function")


def accepts_any_name(f):
    """A command whose input isn't a closed record accepts names it doesn't list."""
    base = f.fn if isinstance(f, Partial) else f
    if isinstance(base, Contracted) and _command_like(base.fn):
        rp = record_props(base.type[1][0]) if len(base.type[1]) == 1 else None
        return accepts_any_name(base.fn) and (rp is None or rp[2])
    if isinstance(base, Command):
        rp = record_props(base.sig.get("input"))
        return rp is None or rp[2]
    return False


def partial(cx, f, r):
    """f @ r (SPEC §7.3): bind named parameters; never calls f."""
    if not isinstance(f, FUNCTIONS):
        raise Fault("type", f"@ needs a function on its left, got {describe(f)}")
    if not isinstance(r, dict):
        raise Fault("type", f"@ needs a record of named arguments on its right, got {describe(r)}")
    if not r:
        return f
    base, bound = (f.fn, dict(f.bound)) if isinstance(f, Partial) else (f, {})
    params = {p["name"]: p for p in params_of(base) if p["name"] is not None}
    open_ = accepts_any_name(base)
    for k in sorted(r):
        cx.charge(1)
        if k in bound:
            raise Fault("rebind", f"{k} is already bound")
        if k not in params:
            if open_:
                bound[k] = r[k]
                continue
            names = [n for n in params if n not in bound]
            raise Fault("arg", f"the function has no parameter {quote(k)}"
                               + (f" (it takes {', '.join(names)})" if names else " (it takes no named parameters)"))
        bound[k] = cx.conform(params[k]["type"], r[k], f"binding {k}")
    return cx.built(Partial(base, bound))


def returns_of(f):
    if isinstance(f, Closure):
        return f.ret or "Any"
    if isinstance(f, Command):
        return ["Plan", f.sig.get("output", "Any")]
    if isinstance(f, Partial):
        return returns_of(f.fn)
    if isinstance(f, Contracted):
        return f.type[2]
    return "Any"


def signature(f):
    """sig(f): the residual signature as data (SPEC §7.4)."""
    out = []
    for p in params_of(f):
        d = {"name": p["name"], "type": type_str(p["type"]), "required": p["required"]}
        out.append(d)
    return {"params": out, "returns": type_str(returns_of(f))}
