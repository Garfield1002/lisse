"""Types as values (spec/types.md): immutable type descriptors, type constructors, runtime contracts.

A type descriptor is a `Type(ctor, args)`. Type constructors (`List`, `Option`, `Record`, ...) are `TypeCtor` values:
callable (`List(Int)`), usable where a type is expected as their default instantiation (`List` = `List(Any)`), and
the computational ones carry their dictionary as members (`Option.pure`). `as_type` turns what may stand for a type
into a descriptor: a record of types is a closed record type, a list of types a tuple type, `null` the Null type.

Contracts: `check(value, T)` returns the value (a function wrapped by a higher-order contract) or faults `contract`.
"Plain" types (no refinement, lazy part or function type; unions only of union-free alternatives) are checked by an
iterative Python loop. The rest by a generator native (`%check`) that delegates every sub-check to the machine, so
recursive types over deep data never use the host stack. One top-level check shares a `Ctx`: (value, type) results
are memoised (unions of recursive types stay linear) and a (value, type) pair met again while it is being checked is
a recursive type that makes no progress (fault `type`). Paths ("xs[2].a") are linked tuples, made text only for a
failure message. A mismatch is a Fault marked `mismatch`; any other fault (one raised by a refinement predicate or a
Lazy thunk, even a contract failing inside it) is not, so `conforms` and union alternatives never swallow it.

Every helper here is iterative: type descriptors and values may be nested to any depth.
"""

from types import MappingProxyType

from .values import Fault, Tagged, NOPAY, Native, describe, is_int, kind, quote, equal
from .machine import Call, TailCall

PRIMS = ("Any", "Null", "Bool", "Num", "Int", "Str", "Type")
NO_EQ = "a type with a refinement or a lazy part has no equality (it holds a function)"


class Type:
    KIND = "type"
    __slots__ = ("ctor", "args", "plain", "has_fn", "has_union")

    def __init__(self, ctor, args=()):
        if ctor == "Record" and type(args[0]) is dict:
            args = (MappingProxyType(args[0]),) + tuple(args[1:])      # type values are immutable, fields too
        self.ctor, self.args = ctor, tuple(args)
        subs = _subtypes(self)
        self.has_fn = ctor in ("Refine", "Lazy") or any(a.has_fn for a in subs)
        self.has_union = ctor == "Union" or any(a.has_union for a in subs)
        self.plain = ctor not in ("Refine", "Lazy", "Fn", "Extension") and all(a.plain for a in subs) and \
            (ctor != "Union" or not any(a.has_union for a in subs))

    def equal_parts(self, other):
        if self.has_fn or getattr(other, "has_fn", False):
            raise Fault("no_equality", NO_EQ)
        if isinstance(other, TypeCtor):
            if other.min > 0:
                return False
            other = other.default()
        if not isinstance(other, Type) or self.ctor != other.ctor:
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
        if self.ctor == "Ref":
            return [] if self.args == other.args else False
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


def same_nominal(a, b):
    """Is a brand of nominal type `a` a value of nominal type `b`? Same identity and representation. A representation
    without equality (a refinement) is the same only as the very same type value."""
    if a is b:
        return True
    if a.args[0] != b.args[0]:
        return False
    try:
        return equal(a.args[1], b.args[1])
    except Fault as f:
        if f.code == "no_equality":
            return False
        raise


class Branded:
    """A value of a nominal type: its type and the checked representation. Branding grants no authority."""
    KIND = "branded"
    __slots__ = ("type", "value")

    def __init__(self, type_, value):
        self.type, self.value = type_, value

    @property
    def id(self):
        return self.type.args[0]

    def equal_parts(self, other):
        return [(self.value, other.value)] if same_nominal(self.type, other.type) else False


class Contracted:
    """A function wrapped by an Fn contract: checks its arguments when called and its result when it returns."""
    KIND = "function"
    __slots__ = ("fn", "type", "label", "ps")

    def __init__(self, fn, type_, label):
        self.fn, self.type, self.label, self.ps = fn, type_, label, None

    def apply(self, machine, args, named):
        return TailCall(CALL_CONTRACTED, [self, list(args), named or {}])

    def params_of(self):
        """Its Fn type's parameters, named after the wrapped function's. Computed once per layer (from the inner
        layer's, cached the same way), so N layers cost O(N) to build and to call. Iterative over uncached layers of
        contracts (and partials of them): a function checked against Fn many times doesn't grow the host's stack."""
        if self.ps is not None:
            return list(self.ps)
        from .stdlib import params_of
        from .values import Partial
        layers, f = [], self
        while (type(f) is Contracted and f.ps is None) or (type(f) is Partial and type(f.fn) is Contracted):
            layers.append(f)
            f = f.fn
        cur = f.ps if type(f) is Contracted else params_of(f)
        for layer in reversed(layers):
            if type(layer) is Partial:
                cur = [(n, r) for n, r in cur if n not in layer.bound]
                continue
            base = layer.fn.fn if hasattr(layer.fn, "bound") else layer.fn
            # a host command's own parameters are its record's fields, not its one positional argument
            names = [] if hasattr(base, "field_types") else [n for n, _ in cur]
            k = len(layer.type.args[0])
            cur = layer.ps = tuple((names[i] if i < len(names) else f"arg{i}", True) for i in range(k))
        return list(cur)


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
    if c == "Lazy":
        return []
    if c == "Refine":
        return [t.args[0]]
    return [a for a in t.args if isinstance(a, Type)]


PRIM = {n: Type(n) for n in PRIMS}
ANY = PRIM["Any"]


class TypeCtor:
    """A type constructor value: callable, a type by its default instantiation, maybe a dictionary."""
    KIND = "type"
    DESCRIBE = "type constructor"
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
        if self.min > 0:
            raise Fault("type", f"{self.name} needs arguments to be a type")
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
        if isinstance(other, TypeCtor):
            return [] if other.name == self.name else False
        if self.min > 0 or not isinstance(other, Type):
            return False
        return [(self.default(), other)]

    def __repr__(self):
        return self.name


def _leaf_type(v, what):
    if isinstance(v, Type):
        return v
    if isinstance(v, TypeCtor):
        return v.default()
    if v is None:
        return PRIM["Null"]
    raise Fault("type", f"expected {what}, got {describe(v)}")


def as_type(v, what="a type"):
    """What may stand for a type -> a descriptor (fault `type` otherwise). Iterative over nested records/lists."""
    if type(v) is not dict and type(v) is not list:
        return _leaf_type(v, what)
    done = {}                                    # id(container) -> descriptor; values are immutable, never cyclic
    stack = [v]
    while stack:
        x = stack[-1]
        if id(x) in done:
            stack.pop()
            continue
        kids = x.values() if type(x) is dict else x
        todo = [c for c in kids if (type(c) is dict or type(c) is list) and id(c) not in done]
        if todo:
            stack.extend(todo)
            continue
        stack.pop()
        conv = (lambda c: done[id(c)] if type(c) is dict or type(c) is list else _leaf_type(c, what))
        if type(x) is dict:
            done[id(x)] = Type("Record", ({k: conv(c) for k, c in sorted(x.items())}, frozenset(), False))
        else:
            done[id(x)] = Type("Tuple", [conv(c) for c in x])
    return done[id(v)]


def is_type_like(v):
    stack, seen = [v], set()
    while stack:
        x = stack.pop()
        if type(x) is dict or type(x) is list:
            if id(x) in seen:
                continue
            seen.add(id(x))
        if isinstance(x, (Type, TypeCtor)):
            if isinstance(x, TypeCtor) and x.min > 0:
                return False
            continue
        if x is None:
            continue
        if type(x) is dict:
            stack.extend(x.values())
        elif type(x) is list:
            stack.extend(x)
        else:
            return False
    return True


# ---------------------------------------------------------------------------------------------- type text

def _pieces(t):
    """The text of t as strings and sub-types, in order (sub-types expanded by type_str)."""
    c, a = t.ctor, t.args
    if c in PRIMS:
        return [c]
    if c in ("List", "Map", "Option", "Known", "Extension"):
        return [c + "<", a[0], ">"]
    if c == "Ref":
        return ["Ref"] if a[0] is None else ["Ref<" + a[0] + ">"]
    if c == "Result":
        return ["Result<", a[0], ", ", a[1], ">"]
    if c == "Nominal":
        return [a[0]]
    if c == "Lazy":
        return ["lazy"]
    if c == "Refine":
        return ["refine(", a[0], ")"]
    if c == "Tag":
        return ["#" + a[0]] if a[1] is None else ["#" + a[0] + "(", a[1], ")"]

    def joined(items, sep):
        out = []
        for i, x in enumerate(items):
            if i:
                out.append(sep)
            out.extend(x if type(x) is list else [x])
        return out
    if c == "Tuple":
        return ["["] + joined(list(a), ", ") + ["]"]
    if c == "Union":
        return joined(list(a), " | ")
    if c == "Fn":
        return ["("] + joined(list(a[0]), ", ") + [") -> ", a[1]]
    if c == "Record":
        fields, opt, open_ = a
        items = [[f"{_key(k)}{'?' if k in opt else ''}: ", fields[k]] for k in sorted(fields)]
        if open_:
            items.append(["..."])
        return ["{"] + joined(items, ", ") + ["}"]
    return [c]


def type_str(t, limit=None):
    """The text of a type; with `limit`, cut after about that many characters (for messages)."""
    out, stack, n = [], [t], 0
    while stack:
        x = stack.pop()
        if type(x) is str:
            out.append(x)
            n += len(x)
            if limit is not None and n > limit:
                return "".join(out)[:limit] + "…"
        else:
            stack.extend(reversed(_pieces(x)))
    return "".join(out)


def _key(k):
    import re
    return k if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k) else '"' + k + '"'


# ------------------------------------------------------------------------------------------------ contracts

def path_str(path):
    segs = []
    while path is not None:
        path, seg = path
        segs.append(seg)
    return "".join(reversed(segs))


class Mismatch(Fault):
    """A contract mismatch. Its message is made only when read: union alternatives and conforms make and drop many."""
    mismatch = True

    def __init__(self, label, t, v, path):
        Exception.__init__(self, "contract")
        self.code, self._parts, self._message = "contract", (label, t, v, path), None

    @property
    def message(self):
        if self._message is None:
            label, t, v, path = self._parts
            self._message = f"{label}{path_str(path)}: expected {type_str(t, 200)}, got {describe(v)}"
        return self._message

    def __str__(self):
        return f"contract: {self.message}"


def _call_params(value, params_of):
    """[(name, required)] as a call sees them. A host command (or one with some fields bound by `@`) is called with
    one record, not one argument per field: one parameter, required when a field still is (0 or 1 arguments)."""
    from .values import Partial
    base = value.fn if type(value) is Partial else value
    if hasattr(base, "field_types") or getattr(base, "open_record", False):
        return [("input", any(r for _, r in params_of(value)))]
    return params_of(value)


def mismatch(label, t, v, path=None):
    return Mismatch(label, t, v, path)


def unmark(f):
    """A fault raised by user code inside a check (predicate, thunk): never a mismatch of the enclosing check."""
    return Fault(f.code, f.message) if getattr(f, "mismatch", False) else f


TAGS = {"Option": ("some", "none"), "Result": ("ok", "err"), "Known": ("known", "unknown")}


def _tag_ok(v, c):
    yes, no = TAGS[c]
    return (v.tag == yes and v.has_value) or (v.tag == no and v.has_value == (c != "Option"))


def plain_check(v, t, path=None):
    """Check a plain type iteratively. -> None, or (type, value, path) of the first mismatch (depth first, left to
    right). A union's alternatives are union-free, so the recursion for them is one level deep."""
    work = [(v, t, path)]
    seen = set()                    # (id(value), id(type)) of containers already checked: shared parts once
    while work:
        v, t, path = work.pop()
        c, a = t.ctor, t.args
        k = kind(v)
        if c == "Any":
            continue
        if k in ("list", "record", "tagged"):
            key = (id(v), id(t))    # both stay alive (parts of the checked value and type): ids are stable
            if key in seen:
                continue
            seen.add(key)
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
            if ok and a[0].ctor != "Any":
                work.extend((v[i], a[0], (path, f"[{i}]")) for i in range(len(v) - 1, -1, -1))
        elif c == "Map":
            ok = k == "record"
            if ok and a[0].ctor != "Any":
                work.extend((v[x], a[0], (path, f".{x}")) for x in sorted(v, reverse=True))
        elif c == "Tuple":
            ok = k == "list" and len(v) == len(a)
            if ok:
                work.extend((v[i], a[i], (path, f"[{i}]")) for i in range(len(v) - 1, -1, -1))
        elif c == "Record":
            fields, opt, open_ = a
            ok = k == "record" and all(f in v or f in opt for f in fields) and (open_ or all(f in fields for f in v))
            if ok:
                work.extend((v[f], fields[f], (path, f".{f}")) for f in sorted(fields, reverse=True) if f in v)
        elif c in TAGS:
            ok = k == "tagged" and _tag_ok(v, c)
            if ok and v.tag == TAGS[c][0]:
                work.append((v.value, a[0], (path, ".value")))
            elif ok and c == "Result":
                work.append((v.value, a[1], (path, ".error")))
        elif c == "Tag":
            ok = k == "tagged" and v.tag == a[0] and (v.has_value == (a[1] is not None))
            if ok and a[1] is not None:
                work.append((v.value, a[1], (path, ".value")))
        elif c == "Union":
            ok = any(plain_check(v, alt) is None for alt in a)
        elif c == "Nominal":
            ok = k == "branded" and same_nominal(v.type, t)
        elif c == "Ref":
            ok = ref_ok(v, t)
        else:
            raise Fault("internal", f"plain_check on {c}")
        if not ok:
            return (t, v, path)
    return None


class Ctx:
    """One top-level check: its label, memoised (value, type) results, forced Lazy types, and a count of the Fn
    checks made so far (a result that needed one names its position in its contracts: it is never reused)."""
    __slots__ = ("label", "memo", "forced", "fns")
    KIND = "internal"

    def __init__(self, label):
        self.label, self.memo, self.forced, self.fns = label, {}, {}, 0


BUSY, DONE, BAD = 0, 1, 2


def check_gen(value, type_, label):
    t = as_type(type_)
    label = "value" if label is NOPAY else label
    if not isinstance(label, str):
        raise Fault("type", "check: the label is a Str")
    if t.plain:
        err = plain_check(value, t)
        if err:
            raise mismatch(label, *err)
        return value
    return TailCall(CHECK_IN, [value, t, Ctx(label), None])
    yield                                         # a generator native (registered gen=True)


def check_in_gen(value, t, ctx, path):
    if t.plain:
        err = plain_check(value, t, path)
        if err:
            raise mismatch(ctx.label, *err)
        return value
    key = (id(value), id(t))
    e = ctx.memo.get(key)
    if e is not None:
        if e[2] == BUSY:
            raise Fault("type", f"the recursive type {type_str(t, 200)} makes no progress (it needs itself to check "
                        f"{describe(value)})")
        if e[2] == BAD:
            f = e[3]
            raise mismatch(ctx.label, t, value, path) if isinstance(f, Mismatch) else f
        if e[3] is value:
            return value
        # a wrapped result (a function under an Fn contract) names its position: check again for this one
        del ctx.memo[key]
    e = ctx.memo[key] = [value, t, BUSY, None]        # holds value and t: their ids stay theirs
    fns = ctx.fns
    try:
        r = yield from _check_body(value, t, ctx, path)
    except Fault as f:
        if getattr(f, "mismatch", False):
            e[2], e[3] = BAD, f
        else:
            del ctx.memo[key]
        raise
    if ctx.fns != fns:
        # its result depends on the path (an Fn contract's label), even when it is the value itself (already wrapped
        # by a contract with this very label): met again elsewhere, it is checked again. Plain data stays linear.
        del ctx.memo[key]
    else:
        e[2], e[3] = DONE, r
    return r


def _same_list(value, out):
    return value if all(x is y for x, y in zip(value, out)) else out


def _same_record(value, out):
    return value if all(out[k] is value[k] for k in value) else out


def _same_tagged(value, v):
    return value if v is value.value else Tagged(value.tag, v)


def _sub(value, t, ctx, path):
    return Call(CHECK_IN, [value, t, ctx, path])


def _check_body(value, t, ctx, path):
    c, a = t.ctor, t.args
    k = kind(value)
    if c == "Refine":
        v = yield _sub(value, a[0], ctx, path)
        try:
            r = yield Call(a[1], [v])
        except Fault as f:
            raise unmark(f)
        if r is not True and r is not False:
            raise Fault("type", f"a refinement predicate must give a Bool, got {describe(r)}")
        if not r:
            raise mismatch(ctx.label, t, value, path)
        return v
    if c == "Lazy":
        ft = ctx.forced.get(id(t))
        if ft is None:
            try:
                ft = yield Call(a[0], [])
            except Fault as f:
                raise unmark(f)
            ft = as_type(ft)
            ctx.forced[id(t)] = ft      # t is held by the memo entry for as long as ctx lives
        return (yield _sub(value, ft, ctx, path))
    if c == "Fn":
        from .stdlib import is_fn, params_of
        if not is_fn(value):
            raise mismatch(ctx.label, t, value, path)
        ps = _call_params(value, params_of)
        n = len(a[0])
        required = sum(1 for _, r in ps if r)
        rest = getattr(value, "rest", False)
        if not (required <= n and (rest or n <= len(ps))):
            f = Fault("contract", f"{ctx.label}{path_str(path)}: expected a function of {n} parameter"
                      f"{'s' if n != 1 else ''}, got one of {required}" +
                      ("" if required == len(ps) else f" to {len(ps)}"))
            f.mismatch = True
            raise f
        ctx.fns += 1
        label = ctx.label + path_str(path)
        if type(value) is Contracted and value.label == label and _same_type(value.type, t):
            return value            # already wrapped by this very contract: wrapping it again checks nothing more
        return Contracted(value, t, label)
    if c == "List":
        if k != "list":
            raise mismatch(ctx.label, t, value, path)
        out = []
        for i, x in enumerate(value):
            out.append((yield _sub(x, a[0], ctx, (path, f"[{i}]"))))
        return _same_list(value, out)
    if c == "Map":
        if k != "record":
            raise mismatch(ctx.label, t, value, path)
        out = {}
        for key in value:
            out[key] = yield _sub(value[key], a[0], ctx, (path, f".{key}"))
        return _same_record(value, out)
    if c == "Tuple":
        if k != "list" or len(value) != len(a):
            raise mismatch(ctx.label, t, value, path)
        out = []
        for i, x in enumerate(value):
            out.append((yield _sub(x, a[i], ctx, (path, f"[{i}]"))))
        return _same_list(value, out)
    if c == "Record":
        fields, opt, open_ = a
        if k != "record" or not all(f in value or f in opt for f in fields) or \
                (not open_ and not all(f in fields for f in value)):
            raise mismatch(ctx.label, t, value, path)
        out = {}
        for key in value:
            out[key] = (yield _sub(value[key], fields[key], ctx, (path, f".{key}"))) if key in fields \
                else value[key]
        return _same_record(value, out)
    if c in TAGS:
        if k != "tagged" or not _tag_ok(value, c):
            raise mismatch(ctx.label, t, value, path)
        yes, no = TAGS[c]
        if value.tag == yes:
            return _same_tagged(value, (yield _sub(value.value, a[0], ctx, (path, ".value"))))
        if c == "Result":
            return _same_tagged(value, (yield _sub(value.value, a[1], ctx, (path, ".error"))))
        return value
    if c == "Tag":
        if k != "tagged" or value.tag != a[0] or value.has_value != (a[1] is not None):
            raise mismatch(ctx.label, t, value, path)
        return _same_tagged(value, (yield _sub(value.value, a[1], ctx, (path, ".value"))))
    if c == "Union":
        for alt in a:              # the first alternative that checks, each tried once
            if alt.plain:
                if plain_check(value, alt) is None:
                    return value
                continue
            try:
                return (yield _sub(value, alt, ctx, path))
            except Fault as f:
                if not getattr(f, "mismatch", False):
                    raise
        raise mismatch(ctx.label, t, value, path)
    if c == "Nominal":
        if k != "branded" or not same_nominal(value.type, t):
            raise mismatch(ctx.label, t, value, path)
        return value
    if c == "Extension":
        if k == "pure":             # a Pure checked as an Extension is one: its context is decided by the type
            from .values import Extension
            value, k = Extension(("pure", value.value)), "extension"
        if k != "extension":
            raise mismatch(ctx.label, t, value, path)
        if a[0].ctor == "Any":
            return value
        # a higher-order contract, like Fn: the result is checked when the plan runs
        from .values import Extension
        if value.node[0] == "check" and _same_type(value.node[1], a[0]):
            return value            # already checked against this type when it runs: once is enough
        return Extension(("check", a[0], value, ctx.label + path_str(path)))
    if c == "Ref":
        if not ref_ok(value, t):
            raise mismatch(ctx.label, t, value, path)
        return value
    raise Fault("internal", f"check on {c}")


def _same_type(a, b):
    """Do types a and b check exactly the same thing? Identical, or the same constructor with pairwise-same
    arguments; a part without equality (a refinement, a Lazy type, a function) is the same only as the very same
    object. So Fn([P], P) built twice from the same P is the same type. Iterative: types nest to any depth."""
    work = [(a, b)]
    while work:
        x, y = work.pop()
        if x is y:
            continue
        if isinstance(x, Type):
            if not isinstance(y, Type) or x.ctor != y.ctor or x.ctor in ("Refine", "Lazy"):
                return False
            work.append((x.args, y.args))
            continue
        tx = type(x)
        if tx is not type(y):
            return False
        if tx is tuple or tx is list:
            if len(x) != len(y):
                return False
            work.extend(zip(x, y))
        elif tx is MappingProxyType or tx is dict:
            if len(x) != len(y) or not all(k in y for k in x):
                return False
            work.extend((x[k], y[k]) for k in x)
        elif tx is frozenset or tx is set:
            if not all(type(e) is str for e in x) or x != y:        # names: sets of anything else only identical
                return False
        elif tx is str or tx is bool or tx is int or tx is float:
            if x != y:
                return False
        else:
            return False                                             # a function, or anything else: identity only
    return True


def ref_ok(v, t):
    """Ref<I>: a resource reference whose type is I or, by the host's declared metadata, implements I (the frozen
    set of such resource types, taken from the host's domain when the type was made)."""
    if kind(v) != "ref":
        return False
    iface, accepted = t.args[0], t.args[1]
    if iface is None or v.type == iface or v.type in accepted:
        return True
    for short, alternatives in (t.args[2] if len(t.args) > 2 else ()):
        if v.type == short:     # a short name two providers declare, one of them accepted here (spec/extension.md §5.1)
            raise Fault("ambiguous", f"the resource type {quote(short)} is ambiguous: several providers declare it "
                        f"(name one of {alternatives}; Ref<{iface}> expected)")
    return False


def conforms_gen(value, type_):
    t = as_type(type_)
    if t.plain:
        return plain_check(value, t) is None
    try:
        yield Call(CHECK_IN, [value, t, Ctx("value"), None])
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
    return Branded(t, v)


CHECK = Native("check", [("value", True), ("type", True), ("label", False)], check_gen, True)
CHECK_IN = Native("%check", [("value", True), ("type", True), ("ctx", True), ("path", True)], check_in_gen, True)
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
        "Extension": TypeCtor("Extension", 0, 1, _t("Extension", 1), ["T"], dicts.get("Extension")),
    }
    return out
