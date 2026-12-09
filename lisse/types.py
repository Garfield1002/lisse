"""Types as values (spec/types.md): immutable type descriptors, type constructors, runtime contracts.

A type descriptor is a `Type(ctor, args)`. Type constructors (`List`, `Option`, `Record`, ...) are `TypeCtor` values:
callable (`List(Int)`), usable where a type is expected as their default instantiation (`List` = `List(Any)`), and
the computational ones carry their dictionary as members (`Option.pure`). `as_type` turns what may stand for a type
into a descriptor: a record of types is a closed record type, a list of types a tuple type, `null` the Null type.

Contracts: `check(value, T)` returns the value (a function or plan wrapped by a higher-order contract) or faults
`contract`. Types without refinements, lazy parts or function types are checked by an iterative Python loop; the
rest by a generator native that delegates every sub-check to the machine (so recursive types over deep data never
use the host stack). A contract mismatch is a Fault marked `mismatch`; a fault raised *by* a refinement predicate is
not, so `conforms` (and union alternatives) tell "doesn't conform" from "the predicate failed".
"""

from .values import Fault, Tagged, NOPAY, Closure, Native, Partial, describe, is_num, is_int, kind, quote
from .machine import Call, TailCall

PRIMS = ("Any", "Null", "Bool", "Num", "Int", "Str", "Type")


class Type:
    KIND = "type"
    __slots__ = ("ctor", "args", "plain")

    def __init__(self, ctor, args=()):
        self.ctor, self.args = ctor, tuple(args)
        self.plain = ctor not in ("Refine", "Lazy", "Fn") and all(
            a.plain for a in _subtypes(self))

    def equal_parts(self, other):
        if not isinstance(other, Type):
            return False
        if self.ctor in ("Refine", "Lazy") or other.ctor in ("Refine", "Lazy"):
            raise Fault("no_equality", "a type with a refinement or a lazy part has no equality (it holds a function)")
        if self.ctor != other.ctor:
            return False
        if self.ctor == "Record":
            (fa, oa, pa), (fb, ob, pb) = self.args, other.args
            if sorted(fa) != sorted(fb) or oa != ob or pa != pb:
                return False
            return [(fa[k], fb[k]) for k in sorted(fa)]
        if self.ctor == "Tag":
            if self.args[0] != other.args[0] or (self.args[1] is None) != (other.args[1] is None):
                return False
            return [] if self.args[1] is None else [(self.args[1], other.args[1])]
        if self.ctor == "Nominal":
            return [(self.args[1], other.args[1])] if self.args[0] == other.args[0] else False
        if self.ctor == "Fn":
            if len(self.args[0]) != len(other.args[0]):
                return False
            return list(zip(self.args[0], other.args[0])) + [(self.args[1], other.args[1])]
        if len(self.args) != len(other.args):
            return False
        return list(zip(self.args, other.args))

    def __repr__(self):
        return type_str(self)


class NominalType(Type):
    """nominal(id, T): a type, and the constructor of its values (calling it brands a checked value)."""
    __slots__ = ()

    def apply(self, machine, args, named):
        if named or len(args) != 1:
            raise Fault("arity", f"{self.args[0]} takes one value")
        return TailCall(BRAND, [self, args[0]])

    def params_of(self):
        return [("value", True)]


class Branded:
    """A value of a nominal type: the identity and the checked representation. Branding grants no authority."""
    KIND = "branded"
    __slots__ = ("id", "value")

    def __init__(self, id_, value):
        self.id, self.value = id_, value

    def equal_parts(self, other):
        return [(self.value, other.value)] if self.id == other.id else False


class Contracted:
    """A function wrapped by an Fn contract: checks its arguments when called and its result when it returns."""
    __slots__ = ("fn", "type", "label")

    def __init__(self, fn, type_, label):
        self.fn, self.type, self.label = fn, type_, label

    def apply(self, machine, args, named):
        return TailCall(CALL_CONTRACTED, [self, list(args), named or {}])

    def params_of(self):
        from .stdlib import params_of
        names = [n for n, _ in params_of(self.fn)]
        n = len(self.type.args[0])
        return [(names[i] if i < len(names) else f"arg{i}", True) for i in range(n)]


def _subtypes(t):
    c = t.ctor
    if c == "Record":
        return list(t.args[0].values())
    if c == "Tag":
        return [] if t.args[1] is None else [t.args[1]]
    if c == "Nominal":
        return [t.args[1]]
    if c == "Fn":
        return list(t.args[0]) + [t.args[1]]
    if c in ("Refine", "Lazy"):
        return []
    return [a for a in t.args if isinstance(a, Type)]


PRIM = {n: Type(n) for n in PRIMS}
ANY = PRIM["Any"]


class TypeCtor:
    """A type constructor value: callable, a type by its default instantiation, maybe a dictionary."""
    KIND = "type"
    __slots__ = ("name", "min", "max", "build", "dict", "pnames")

    def __init__(self, name, min_, max_, build, pnames, dictionary=None):
        self.name, self.min, self.max, self.build, self.pnames, self.dict = name, min_, max_, build, pnames, dictionary

    def apply(self, machine, args, named):
        if named:
            raise Fault("arg", f"{self.name} takes its type arguments by position")
        if not self.min <= len(args) <= (self.max if self.max is not None else len(args)):
            raise Fault("arity", f"{self.name} takes {self.min}" + ("" if self.max == self.min else
                        f" to {self.max}" if self.max is not None else " or more") + " arguments")
        return self.build(list(args))

    def default(self):
        return self.build([])

    def member(self, name):
        from .stdlib import MISSING
        if self.dict is None:
            return MISSING
        return self.dict.get(name, MISSING)

    def dictionary(self):
        if self.dict is None:
            raise Fault("type", f"{self.name} is not a computational dictionary")
        return self.dict

    def params_of(self):
        return [(p, False) for p in self.pnames]

    def equal_parts(self, other):
        return [] if isinstance(other, TypeCtor) and other.name == self.name else False

    def __repr__(self):
        return self.name


def as_type(v, what="a type"):
    """What may stand for a type -> a descriptor (fault `type` otherwise)."""
    if isinstance(v, Type):
        return v
    if isinstance(v, TypeCtor):
        return v.default()
    if v is None:
        return PRIM["Null"]
    if type(v) is dict:
        return Type("Record", ({k: as_type(x, what) for k, x in sorted(v.items())}, frozenset(), False))
    if type(v) is list:
        return Type("Tuple", [as_type(x, what) for x in v])
    raise Fault("type", f"expected {what}, got {describe(v)}")


def is_type_like(v):
    if isinstance(v, (Type, TypeCtor)) or v is None:
        return True
    if type(v) is dict:
        return all(is_type_like(x) for x in v.values())
    if type(v) is list:
        return all(is_type_like(x) for x in v)
    return False


# ---------------------------------------------------------------------------------------------- type text

def type_str(t):
    c, a = t.ctor, t.args
    if c in PRIMS:
        return c
    if c in ("List", "Map", "Option", "Known", "Plan"):
        return f"{c}<{type_str(a[0])}>"
    if c == "Result":
        return f"Result<{type_str(a[0])}, {type_str(a[1])}>"
    if c == "Tuple":
        return "[" + ", ".join(type_str(x) for x in a) + "]"
    if c == "Record":
        fields, opt, open_ = a
        parts = [f"{_key(k)}{'?' if k in opt else ''}: {type_str(fields[k])}" for k in sorted(fields)]
        if open_:
            parts.append("...")
        return "{" + ", ".join(parts) + "}"
    if c == "Union":
        return " | ".join(type_str(x) for x in a)
    if c == "Tag":
        return "#" + a[0] + ("" if a[1] is None else f"({type_str(a[1])})")
    if c == "Fn":
        return "(" + ", ".join(type_str(x) for x in a[0]) + ") -> " + type_str(a[1])
    if c == "Nominal":
        return a[0]
    if c == "Refine":
        return f"refine({type_str(a[0])})"
    if c == "Lazy":
        return "lazy"
    return c


def _key(k):
    import re
    return k if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k) else '"' + k + '"'


# ------------------------------------------------------------------------------------------------ contracts

def mismatch(label, t, v, path=""):
    f = Fault("contract", f"{label}{path}: expected {type_str(t)}, got {describe(v)}")
    f.mismatch = True
    return f


TAGS = {"Option": ("some", "none"), "Result": ("ok", "err"), "Known": ("known", "unknown")}


def plain_check(v, t):
    """Check a plain type (no refinement, lazy or function part) iteratively. -> None, or (type, value, path) of
    the first mismatch (depth first, left to right)."""
    work = [(v, t, "")]
    while work:
        v, t, path = work.pop()
        c, a = t.ctor, t.args
        k = kind(v)
        if c == "Any":
            continue
        if c == "Null":
            ok = v is None
        elif c == "Bool":
            ok = k == "bool"
        elif c == "Num":
            ok = k == "num"
        elif c == "Int":
            ok = is_int(v)
        elif c == "Str":
            ok = k == "str"
        elif c == "Type":
            ok = is_type_like(v)
        elif c == "List":
            ok = k == "list"
            if ok:
                work.extend((x, a[0], f"{path}[{i}]") for i, x in reversed(list(enumerate(v))))
        elif c == "Map":
            ok = k == "record"
            if ok:
                work.extend((v[x], a[0], f"{path}.{x}") for x in sorted(v, reverse=True))
        elif c == "Tuple":
            ok = k == "list" and len(v) == len(a)
            if ok:
                work.extend((x, a[i], f"{path}[{i}]") for i, x in reversed(list(enumerate(v))))
        elif c == "Record":
            fields, opt, open_ = a
            ok = k == "record" and all(f in v or f in opt for f in fields) and (open_ or all(f in fields for f in v))
            if ok:
                work.extend((v[f], fields[f], f"{path}.{f}") for f in sorted(fields, reverse=True) if f in v)
        elif c in TAGS:
            yes, no = TAGS[c]
            ok = k == "tagged" and ((v.tag == yes and v.has_value) or (v.tag == no and v.has_value == (c != "Option")))
            if ok and v.tag == yes:
                work.append((v.value, a[0], f"{path}.value"))
            elif ok and c == "Result":
                work.append((v.value, a[1], f"{path}.error"))
        elif c == "Tag":
            ok = k == "tagged" and v.tag == a[0] and (v.has_value == (a[1] is not None))
            if ok and a[1] is not None:
                work.append((v.value, a[1], f"{path}.value"))
        elif c == "Union":
            ok = any(plain_check(v, alt) is None for alt in a)
        elif c == "Nominal":
            ok = k == "branded" and v.id == a[0]
        else:
            raise Fault("internal", f"plain_check on {c}")
        if not ok:
            return (t, v, path)
    return None


def check_gen(value, type_, label):
    t = as_type(type_)
    label = "value" if label is NOPAY else label
    if not isinstance(label, str):
        raise Fault("type", "check: the label is a Str")
    if t.plain:
        err = plain_check(value, t)
        if err:
            raise mismatch(label, err[0], err[1], err[2])
        return value
    c, a = t.ctor, t.args
    k = kind(value)
    if c == "Refine":
        v = yield Call(CHECK, [value, a[0], label])
        try:
            r = yield Call(a[1], [v])
        except Fault as f:
            if getattr(f, "mismatch", False):      # a contract inside the predicate failed: not *this* mismatch
                raise Fault(f.code, f.message)
            raise
        if r is not True and r is not False:
            raise Fault("type", f"a refinement predicate must give a Bool, got {describe(r)}")
        if not r:
            raise mismatch(label, t, value)
        return v
    if c == "Lazy":
        t2 = yield Call(a[0], [])
        return TailCall(CHECK, [value, as_type(t2), label])
    if c == "Fn":
        from .stdlib import is_fn, params_of
        if not is_fn(value):
            raise mismatch(label, t, value)
        ps = params_of(value)
        n = len(a[0])
        required = sum(1 for _, r in ps if r)
        rest = getattr(value, "rest", False)
        if not (required <= n and (rest or n <= len(ps))):
            f = Fault("contract", f"{label}: expected a function of {n} parameter{'s' if n != 1 else ''}, got one "
                      f"of {required}" + ("" if required == len(ps) else f" to {len(ps)}"))
            f.mismatch = True
            raise f
        return Contracted(value, t, label)
    if c == "List":
        if k != "list":
            raise mismatch(label, t, value)
        out = []
        for i, x in enumerate(value):
            out.append((yield Call(CHECK, [x, a[0], f"{label}[{i}]"])))
        return out
    if c == "Map":
        if k != "record":
            raise mismatch(label, t, value)
        out = {}
        for key in value:
            out[key] = yield Call(CHECK, [value[key], a[0], f"{label}.{key}"])
        return out
    if c == "Tuple":
        if k != "list" or len(value) != len(a):
            raise mismatch(label, t, value)
        out = []
        for i, x in enumerate(value):
            out.append((yield Call(CHECK, [x, a[i], f"{label}[{i}]"])))
        return out
    if c == "Record":
        fields, opt, open_ = a
        if k != "record" or not all(f in value or f in opt for f in fields) or \
                (not open_ and not all(f in fields for f in value)):
            raise mismatch(label, t, value)
        out = {}
        for key in value:
            out[key] = (yield Call(CHECK, [value[key], fields[key], f"{label}.{key}"])) if key in fields else value[key]
        return out
    if c in TAGS:
        yes, no = TAGS[c]
        if k != "tagged" or v_tag_bad(value, c, yes, no):
            raise mismatch(label, t, value)
        if value.tag == yes:
            return Tagged(yes, (yield Call(CHECK, [value.value, a[0], f"{label}.value"])))
        if c == "Result":
            return Tagged(no, (yield Call(CHECK, [value.value, a[1], f"{label}.error"])))
        return value
    if c == "Tag":
        if k != "tagged" or value.tag != a[0] or value.has_value != (a[1] is not None):
            raise mismatch(label, t, value)
        return Tagged(value.tag, (yield Call(CHECK, [value.value, a[1], f"{label}.value"])))
    if c == "Union":
        for alt in a:              # the first alternative that checks, in one pass (not "conforms, then check")
            if alt.plain:
                if plain_check(value, alt) is None:
                    return value
                continue
            try:
                return (yield Call(CHECK, [value, alt, label]))
            except Fault as f:
                if not getattr(f, "mismatch", False):
                    raise
        raise mismatch(label, t, value)
    if c == "Nominal":
        if k != "branded" or value.id != a[0]:
            raise mismatch(label, t, value)
        return value
    raise Fault("internal", f"check on {c}")


def v_tag_bad(v, c, yes, no):
    return not ((v.tag == yes and v.has_value) or (v.tag == no and v.has_value == (c != "Option")))


def conforms_gen(value, type_):
    t = as_type(type_)
    if t.plain:
        return plain_check(value, t) is None
    try:
        yield Call(CHECK, [value, t, "value"])
    except Fault as f:
        if getattr(f, "mismatch", False):
            return False
        raise
    return True


def call_contracted_gen(c, args, named):
    """Call a Contracted: arguments checked (parameter i against the contract's type i), then the result."""
    ps = c.params_of()
    names = [n for n, _ in ps]
    for key in named:
        if key not in names:
            raise Fault("arg", f"no parameter {quote(key)}")
    full, it = [], iter(args)
    for n in names:
        if n in named:
            full.append(named[n])
        else:
            v = next(it, NOPAY)
            if v is NOPAY:
                raise Fault("arity", f"missing argument {n}")
            full.append(v)
    if next(it, NOPAY) is not NOPAY:
        raise Fault("arity", f"expected {len(names)} arguments")
    ptypes, ret = c.type.args
    checked = []
    for i, v in enumerate(full):
        checked.append((yield Call(CHECK, [v, ptypes[i], f"{c.label}: argument {i + 1}"])))
    r = yield Call(c.fn, checked)
    return TailCall(CHECK, [r, ret, f"{c.label}: result"])


def brand_gen(t, value):
    v = yield Call(CHECK, [value, t.args[1], t.args[0]])
    return Branded(t.args[0], v)


CHECK = Native("check", [("value", True), ("type", True), ("label", False)], check_gen, True)
CONFORMS = Native("conforms", [("value", True), ("type", True)], conforms_gen, True)
CALL_CONTRACTED = Native("call_contracted", [("fn", True), ("args", True), ("named", True)], call_contracted_gen,
                         True)
BRAND = Native("brand", [("type", True), ("value", True)], brand_gen, True)


# ------------------------------------------------------------------------------------------------ constructors

def _t(name, n):
    def build(args):
        args = args + [ANY] * (n - len(args))
        return Type(name, [as_type(x) for x in args])
    return build


def _variadic(name):
    def build(args):
        return Type(name, [as_type(x) for x in args])
    return build


def _record(args):
    if not args:
        return Type("Record", ({}, frozenset(), True))
    fields = args[0]
    if type(fields) is not dict:
        raise Fault("type", f"Record: the fields are a record of types, got {describe(fields)}")
    opts = args[1] if len(args) > 1 else {}
    if type(opts) is not dict or not set(opts) <= {"optional", "open"}:
        raise Fault("type", "Record: options are {optional?: [names], open?: Bool}")
    optional = opts.get("optional", [])
    if type(optional) is not list or not all(type(x) is str and x in fields for x in optional):
        raise Fault("type", "Record: optional is a list of the record's field names")
    open_ = opts.get("open", False)
    if open_ is not True and open_ is not False:
        raise Fault("type", "Record: open is a Bool")
    return Type("Record", ({k: as_type(x) for k, x in sorted(fields.items())}, frozenset(optional), open_))


def _tag(args):
    if not args:
        raise Fault("arity", "Tag takes a tag name")
    if type(args[0]) is not str or not args[0]:
        raise Fault("type", "Tag: the name is a non-empty Str")
    return Type("Tag", (args[0], as_type(args[1]) if len(args) > 1 else None))


def _fn(args):
    if not args:
        return Type("Fn", ((ANY,), ANY))       # Fn = Fn<Any, Any>: one parameter
    params = args[0]
    params = [as_type(x) for x in params] if type(params) is list else [as_type(params)]
    return Type("Fn", (tuple(params), as_type(args[1]) if len(args) > 1 else ANY))


def _lazy(args):
    from .stdlib import is_fn
    if not args or not is_fn(args[0]):
        raise Fault("type", "Lazy takes a function of no arguments that returns the type")
    return Type("Lazy", (args[0],))


def ctors(dicts):
    """name -> TypeCtor for the library (dicts: the standard computational dictionaries by name)."""
    out = {
        "List": TypeCtor("List", 0, 1, _t("List", 1), ["T"], dicts.get("List")),
        "Map": TypeCtor("Map", 0, 1, _t("Map", 1), ["T"]),
        "Option": TypeCtor("Option", 0, 1, _t("Option", 1), ["T"], dicts.get("Option")),
        "Known": TypeCtor("Known", 0, 1, _t("Known", 1), ["T"], dicts.get("Known")),
        "Result": TypeCtor("Result", 0, 2, _t("Result", 2), ["T", "E"], dicts.get("Result")),
        "Tuple": TypeCtor("Tuple", 0, None, _variadic("Tuple"), []),
        "Union": TypeCtor("Union", 1, None, _variadic("Union"), []),
        "Record": TypeCtor("Record", 0, 2, _record, ["fields", "options"]),
        "Tag": TypeCtor("Tag", 1, 2, _tag, ["name", "T"]),
        "Fn": TypeCtor("Fn", 0, 2, _fn, ["params", "returns"]),
        "Lazy": TypeCtor("Lazy", 1, 1, _lazy, ["thunk"]),
    }
    return out
