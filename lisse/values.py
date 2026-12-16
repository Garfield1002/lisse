"""Runtime values, faults, numbers, equality and canonical JSON text (spec/core.md §values).

Plain data is Python's own: None, bool, int/float (normalised: see norm), str, list (treated as immutable), dict
(a record, string keys, kept in code-point key order where Lisse builds it). Everything else is a small class below.
"""

import json
import math
import threading

SAFE = 2 ** 53 - 1
MAX_FLOAT_INT = 2 ** 1024 - 2 ** 970
QUOTE_MAX = 200

# Faults that attempt() never catches: the embedder's cancellation and effect limit, and interpreter safety violations.
FATAL = {"cancelled", "effects", "internal", "bad_core"}


class Fault(Exception):
    """A runtime failure. Not a value: attempt() reifies a catchable one as err({code, message}). origin is
    "program" for a fault a program raised with fail() (spec/composition.md §7.1), None for host and language
    faults: attempt() then gives err({code, message, origin: "program"})."""
    origin = None

    def __init__(self, code, message, origin=None):
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message
        if origin is not None:
            self.origin = origin

    @property
    def fatal(self):
        return self.code in FATAL

    def as_record(self):
        if self.origin is not None:
            return {"code": self.code, "message": self.message, "origin": self.origin}
        return {"code": self.code, "message": self.message}


def quote(s):
    s = str(s)
    return s if len(s) <= QUOTE_MAX else s[:QUOTE_MAX] + "…"


# --------------------------------------------------------------------------------------------------- value classes

NOPAY = object()   # a tag without a payload; also "argument not given" for optional native parameters


class Tagged:
    __slots__ = ("tag", "value")

    def __init__(self, tag, value=NOPAY):
        self.tag, self.value = tag, value

    @property
    def has_value(self):
        return self.value is not NOPAY

    def __repr__(self):
        return f"#{self.tag}" if self.value is NOPAY else f"#{self.tag}({self.value!r})"


NONE = Tagged("none")


ABSENT = object()   # a parameter part (type, default, return type) that was not written: null is an expression


class Param:
    """A function parameter: a name ("_" binds nothing), and optional type and default *expressions* (canonical
    ASTs), evaluated lazily in the closure's scope extended with the earlier parameters."""
    __slots__ = ("name", "type", "default")

    def __init__(self, name, type_=ABSENT, default=ABSENT):
        self.name, self.type, self.default = name, type_, default

    @property
    def simple(self):
        return self.type is ABSENT and self.default is ABSENT


class Closure:
    """A lexical closure over a canonical body. ret: a return-type expression or ABSENT. node: the ["fn", ...] AST it
    was made from (for encoding)."""
    __slots__ = ("params", "body", "ret", "env", "node", "simple")

    def __init__(self, params, body, ret, env, node):
        self.params, self.body, self.ret, self.env, self.node = params, body, ret, env, node
        self.simple = ret is ABSENT and all(p.simple for p in params)


class Native:
    """A function implemented by the interpreter. params: [(name, required)]. impl(*args) gets one argument per
    parameter (NOPAY for an optional one not given); it returns a value, a TailCall/TailEval, or is a generator
    that yields Call/Eval requests (see machine.py)."""
    __slots__ = ("name", "params", "impl", "gen", "rest")

    def __init__(self, name, params, impl, gen, rest=False):
        self.name, self.params, self.impl, self.gen, self.rest = name, params, impl, gen, rest

    def __repr__(self):
        return f"<native {self.name}>"


class Partial:
    """f @ bound: never nested (binding a partial merges into one)."""
    __slots__ = ("fn", "bound")

    def __init__(self, fn, bound):
        self.fn, self.bound = fn, bound


FUNCTIONS = (Closure, Native, Partial)


class Extension:
    """A description of a computation that may interact with the host (spec/effects.md). Immutable; building one
    performs nothing. node is one of
      ("pure", value)            ("invoke", command_name, args)   ("map", plan, f)    ("bind", plan, f)
      ("all", [plan, ...])       ("attempt", plan)                ("check", type, plan, label)"""
    KIND = "extension"
    DESCRIBE = "Extension"
    __slots__ = ("node",)

    def __init__(self, node):
        self.node = node

    def __repr__(self):
        return f"<plan {self.node[0]}>"


class Pure:
    """pure(value) in a context not known yet: what `traverse` and `sequence` give for an empty list when no
    dictionary is passed (spec/dictionaries.md §2). Every dictionary operation of the library, a do block's binding
    and the executor resolve it with the dictionary they work in (`d.pure(value)`), so it stands for that
    dictionary's pure wherever it meets one; a user's dictionary called directly receives it as it is."""
    KIND = "pure"
    DESCRIBE = "Pure"
    __slots__ = ("value",)

    def __init__(self, value):
        self.value = value

    def __repr__(self):
        return f"<pure {self.value!r}>"

    def equal_parts(self, other):
        return [(self.value, other.value)] if type(other) is Pure else False


def kind(v):
    if v is None:
        return "null"
    if v is True or v is False:
        return "bool"
    t = type(v)
    if t is int or t is float:
        return "num"
    if t is str:
        return "str"
    if t is list:
        return "list"
    if t is dict:
        return "record"
    if t is Tagged:
        return "tagged"
    if isinstance(v, FUNCTIONS):
        return "function"
    k = getattr(v, "KIND", None)
    if k:
        return k
    raise Fault("internal", f"not a Lisse value: {type(v).__name__}")


def describe(v):
    """A short name of a value's type for messages: Int, Num, Str, List, #some, function, ..."""
    k = kind(v)
    if k == "num":
        return "Int" if is_int(v) else "Num"
    if k == "tagged":
        return "#" + v.tag
    d = getattr(v, "DESCRIBE", None)
    if d:
        return d
    return {"null": "Null", "bool": "Bool", "str": "Str", "list": "List", "record": "Record"}.get(k, k)


# --------------------------------------------------------------------------------------------------------- numbers

def is_num(v):
    t = type(v)
    return t is int or t is float


def is_int(v):
    return type(v) is int


def norm(x):
    """One representation per number, the one JS has: integral and safe -> int, else float; no -0, inf or NaN."""
    if type(x) is int:
        if -SAFE <= x <= SAFE:
            return x
        if -MAX_FLOAT_INT < x < MAX_FLOAT_INT:
            return float(x)
        raise Fault("overflow", "number overflow")
    if not math.isfinite(x):
        raise Fault("overflow", "number overflow")
    if x.is_integer() and -SAFE <= x <= SAFE:
        return int(x)
    return x


def numstr(x):
    """A number as JS's String(x) writes it."""
    if isinstance(x, int):
        return str(x)
    if x == 0:
        return "0"
    sign = "-" if x < 0 else ""
    r = repr(abs(x))
    mant, _, exp = r.partition("e")
    ip, _, fp = mant.partition(".")
    raw = ip + fp
    stripped = raw.lstrip("0")
    n = len(ip) + (int(exp) if exp else 0) - (len(raw) - len(stripped))
    digits = stripped.rstrip("0") or "0"
    k = len(digits)
    if k <= n <= 21:
        out = digits + "0" * (n - k)
    elif 0 < n <= 21:
        out = digits[:n] + "." + digits[n:]
    elif -6 < n <= 0:
        out = "0." + "0" * (-n) + digits
    else:
        e = n - 1
        out = digits[0] + ("." + digits[1:] if k > 1 else "") + "e" + ("+" if e >= 0 else "-") + str(abs(e))
    return sign + out


def well_formed(s):
    if any(0xD800 <= ord(c) <= 0xDFFF for c in s):
        return "".join("�" if 0xD800 <= ord(c) <= 0xDFFF else c for c in s)
    return s


# -------------------------------------------------------------------------------------------------------- equality

NO_EQUALITY = ("function", "extension", "digest")       # digest: an intrinsic state (lisse/intrinsics.py)
SHARED = ("list", "record", "tagged", "type", "branded")


def equal(a, b):
    """Deep structural equality. Values of different kinds are unequal; reaching a function or a plan on either
    side is the fault no_equality. Comparison goes left to right, depth first, and stops at the first difference.
    Iterative: any nesting depth."""
    work = [(a, b)]
    seen = set()            # container pairs already compared: shared parts (DAGs) once
    while work:
        a, b = work.pop()
        ka, kb = kind(a), kind(b)
        if ka in SHARED and kb in SHARED:
            key = (id(a), id(b))        # both stay alive (parts of the compared values): ids are stable
            if key in seen:
                continue                # its outcome is already decided by its first occurrence
            seen.add(key)
        for k in (ka, kb):
            if k in NO_EQUALITY:
                raise Fault("no_equality", f"{k}s have no equality")
        if (ka == "type" and getattr(a, "has_fn", False)) or (kb == "type" and getattr(b, "has_fn", False)):
            raise Fault("no_equality", "a type with a refinement or a lazy part has no equality (it holds a function)")
        if ka != kb:
            return False
        if ka in ("null",):
            continue
        if ka in ("bool", "num", "str"):
            if a != b:
                return False
            continue
        if ka == "list":
            if len(a) != len(b):
                return False
            work.extend(reversed(list(zip(a, b))))
            continue
        if ka == "record":
            ks = sorted(a)
            if ks != sorted(b):
                return False
            work.extend(reversed([(a[k], b[k]) for k in ks]))
            continue
        if ka == "tagged":
            if a.tag != b.tag or a.has_value != b.has_value:
                return False
            if a.has_value:
                work.append((a.value, b.value))
            continue
        eq = getattr(a, "equal_parts", None)
        if eq is None:
            raise Fault("no_equality", f"{ka}s have no equality")
        r = eq(b)                       # False, or a list of pairs still to compare
        if r is False:
            return False
        work.extend(reversed(r))
    return True


# ----------------------------------------------------------------------------------------------- canonical text

def dumps(j):
    """Canonical JSON text: keys sorted by code point, no spaces, numbers as JS writes them. Iterative."""
    out, work = [], [j]
    while work:
        x = work.pop()
        if type(x) is _Lit:
            out.append(x.s)
        elif x is None or isinstance(x, bool):
            out.append(json.dumps(x))
        elif isinstance(x, (int, float)):
            out.append(numstr(norm(x)))
        elif isinstance(x, str):
            out.append(json.dumps(x, ensure_ascii=False))
        elif isinstance(x, list):
            parts = [_Lit("[")]
            for i, y in enumerate(x):
                if i:
                    parts.append(_Lit(","))
                parts.append(y)
            parts.append(_Lit("]"))
            work.extend(reversed(parts))
        else:
            parts = [_Lit("{")]
            for i, k in enumerate(sorted(x)):
                parts.append(_Lit(("," if i else "") + json.dumps(k, ensure_ascii=False) + ":"))
                parts.append(x[k])
            parts.append(_Lit("}"))
            work.extend(reversed(parts))
    return "".join(out)


class _Lit:
    __slots__ = ("s",)

    def __init__(self, s):
        self.s = s


class DuplicateKey(ValueError):
    pass


def _pairs(pairs):
    d = {}
    for k, v in pairs:
        if k in d:
            raise DuplicateKey(f"duplicate key {k!r}")
        d[k] = v
    return d


def loads(text):
    """JSON text -> Python JSON, refusing duplicate keys (JSON parsers disagree on them) and non-finite numbers."""
    def bad_const(c):
        raise ValueError(f"not JSON: {c}")
    try:
        return json.loads(text, object_pairs_hook=_pairs, parse_constant=bad_const)
    except RecursionError:
        raise ValueError("JSON nested too deeply for this reader")


# The poll of the machine running on this thread (set by Machine._run): a native whose one call can take long (a
# regular expression, a glob) calls poll_now() as it works, so a deadline or a cancellation stops it.
_RUNNING = threading.local()


def poll_now():
    poll = getattr(_RUNNING, "poll", None)
    if poll is not None:
        poll()
