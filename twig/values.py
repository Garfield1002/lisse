"""Runtime values, faults, numbers, equality and the canonical text form (SPEC §2, §6.4, §6.5, §15.2).

Plain data is Python's own: None, bool, int/float (normalised: see norm), str, list (treated as immutable), dict
(a record, string keys). Everything else is one of the small classes below.
"""

import json
import math

SAFE = 2 ** 53 - 1
MAX_FLOAT_INT = 2 ** 1024 - 2 ** 970
QUOTE_MAX = 200

CATCHABLE = {"type", "no_field", "index", "div_zero", "overflow", "no_match", "arg", "contract", "context",
             "unbound", "no_equality", "rebind", "arity", "failed", "denied", "not_found"}
# never caught by attempt (pure or in a plan): resource exhaustion, cancellation, interpreter safety
FATAL = {"fuel", "limit", "depth", "deadline", "effects", "cancelled", "internal", "bad_core"}


class Fault(Exception):
    """A runtime failure (SPEC §6.2). Not a value: attempt() reifies a catchable one as #err({code, message})."""

    def __init__(self, code, message):
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message

    @property
    def fatal(self):
        return self.code in FATAL

    def as_record(self):
        return {"code": self.code, "message": self.message}


def quote(s):
    s = str(s)
    return s if len(s) <= QUOTE_MAX else s[:QUOTE_MAX] + "…"


# --------------------------------------------------------------------------------------------------- value classes

NOPAY = object()   # a tag without a payload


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


class Closure:
    """params: list of (pattern, type_core | None, default_core | None); env: a linked environment."""
    __slots__ = ("params", "ret", "body", "env")

    def __init__(self, params, ret, body, env):
        self.params, self.ret, self.body, self.env = params, ret, body, env


class Builtin:
    __slots__ = ("name",)

    def __init__(self, name):
        self.name = name


class Command:
    """A reference to a host command. sig = {"input": type core, "output": type core} from the host's table."""
    __slots__ = ("name", "sig")

    def __init__(self, name, sig):
        self.name, self.sig = name, sig


class Partial:
    __slots__ = ("fn", "bound")

    def __init__(self, fn, bound):
        self.fn, self.bound = fn, bound


class Contracted:
    """A function wrapped by an Fn<A, B> contract (SPEC §3.2)."""
    __slots__ = ("fn", "type", "label")

    def __init__(self, fn, type_, label):
        self.fn, self.type, self.label = fn, type_, label


class Plan:
    """An effect description (SPEC §11.2). node is a tuple: ("pure", v), ("invoke", cmd, args), ("map", p, f),
    ("bind", p, k), ("all", [p...]), ("attempt", p), ("check", T, p)."""
    __slots__ = ("node",)

    def __init__(self, node):
        self.node = node


class Context:
    __slots__ = ("name",)

    def __init__(self, name):
        self.name = name

    def __repr__(self):
        return self.name


class Namespace:
    __slots__ = ("prefix",)

    def __init__(self, prefix):
        self.prefix = prefix


class Ref:
    __slots__ = ("type", "ref")

    def __init__(self, type_, ref):
        self.type, self.ref = type_, ref


class Handle:
    """An opaque host object (Stream, Writer, Watch, ...). Possession may be authority (SPEC §13)."""
    __slots__ = ("kind", "id")

    def __init__(self, kind, id_):
        self.kind, self.id = kind, id_


FUNCTIONS = (Closure, Builtin, Command, Partial, Contracted)


def kind(v):
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "num"
    if isinstance(v, str):
        return "str"
    if isinstance(v, list):
        return "list"
    if isinstance(v, dict):
        return "record"
    if isinstance(v, Tagged):
        return "tagged"
    if isinstance(v, FUNCTIONS):
        return "function"
    if isinstance(v, Plan):
        return "plan"
    if isinstance(v, Context):
        return "context"
    if isinstance(v, Namespace):
        return "namespace"
    if isinstance(v, Ref):
        return "ref"
    if isinstance(v, Handle):
        return "handle"
    raise Fault("internal", f"not a twig value: {type(v).__name__}")


def describe(v):
    """A short name of a value's type for messages: Int, Num, Str, List, #some, function, ..."""
    k = kind(v)
    if k == "num":
        return "Int" if is_int(v) else "Num"
    if k == "tagged":
        return "#" + v.tag
    return {"null": "Null", "bool": "Bool", "str": "Str", "list": "List", "record": "Record"}.get(k, k)


# --------------------------------------------------------------------------------------------------------- numbers

def is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def norm(x):
    """One representation per number, the one JS has: integral and safe -> int, else float; no -0, inf or NaN."""
    if isinstance(x, int):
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

def equal(a, b, charge=None, depth=0):
    """Deep structural equality (SPEC §6.4). Values of different kinds are unequal; functions, plans and namespaces
    have no equality (a fault). charge(n) is called per node compared."""
    if depth > 64:
        raise Fault("limit", "values nested too deeply to compare")
    if charge:
        charge(1)
    ka, kb = kind(a), kind(b)
    for k in (ka, kb):
        if k in ("function", "plan", "namespace"):
            raise Fault("no_equality", f"{k}s have no equality")
    if ka != kb:
        return False
    if ka == "null":
        return True
    if ka in ("bool", "num"):
        return a == b
    if ka == "str":
        if charge:
            charge(min(len(a), len(b)) // 64)
        return a == b
    if ka == "list":
        if len(a) != len(b):
            return False
        return all(equal(x, y, charge, depth + 1) for x, y in zip(a, b))
    if ka == "record":
        if sorted(a) != sorted(b):
            return False
        return all(equal(a[k], b[k], charge, depth + 1) for k in sorted(a))
    if ka == "tagged":
        if a.tag != b.tag or a.has_value != b.has_value:
            return False
        return not a.has_value or equal(a.value, b.value, charge, depth + 1)
    if ka == "context":
        return a.name == b.name
    if ka == "ref":
        return a.type == b.type and equal(a.ref, b.ref, charge, depth + 1)
    if ka == "handle":
        return a.kind == b.kind and a.id == b.id
    raise Fault("no_equality", f"{ka}s have no equality")


# ----------------------------------------------------------------------------------------------- canonical text

def dumps(j):
    """Canonical JSON text of an encoded value: keys sorted by code point, no spaces, numbers as JS writes them."""
    if j is None or isinstance(j, bool):
        return json.dumps(j)
    if isinstance(j, (int, float)):
        return numstr(norm(j))
    if isinstance(j, str):
        return json.dumps(j, ensure_ascii=False)
    if isinstance(j, list):
        return "[" + ",".join(dumps(x) for x in j) + "]"
    return "{" + ",".join(json.dumps(k, ensure_ascii=False) + ":" + dumps(j[k]) for k in sorted(j)) + "}"


def decode_json(j, depth=0):
    """Plain JSON input -> twig data (numbers normalised, strings well-formed). No $-forms: see encoding.decode."""
    if depth > 64:
        raise Fault("limit", "input nested too deeply")
    if j is None or isinstance(j, (bool, str)):
        return well_formed(j) if isinstance(j, str) else j
    if isinstance(j, (int, float)):
        if isinstance(j, float) and not math.isfinite(j):
            raise Fault("arg", "not a finite number")
        return norm(j)
    if isinstance(j, list):
        return [decode_json(x, depth + 1) for x in j]
    if isinstance(j, dict):
        return {well_formed(k): decode_json(v, depth + 1) for k, v in j.items()}
    raise Fault("arg", f"not JSON: {type(j).__name__}")
