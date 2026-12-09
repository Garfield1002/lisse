"""Runtime values <-> JSON (spec/values.md).

    encode(v)  ->  {"lisse": 1, "value": V}            (and "shared": [V, ...] when the value has a cycle or shares a
                                                        function or plan: {"$shared": i} stands for entry i)

Data (null, booleans, numbers, strings, lists, records, tagged values, types, references, branded values) is
written as a tree: equal data encodes equally, whatever sharing the implementation had. Functions and plans have
no equality, so they keep their identity: one reached twice is written once, in `shared`. That is also how a
recursive closure is written (a `letrec` function captures itself), and every cycle a Lisse value can have passes
through a closure's captures (bindings are immutable, so only a function, which reads its names later, can see
itself).

Both directions are iterative (no host recursion, whatever the depth) and call `tick` every POLL_EVERY parts, so an
embedder's poll can stop them. Decoding validates everything and rebuilds values through the same checks the
language applies: a malformed encoding is the fault `bad_value`, never another exception. Values that can't be
written (an interpreter-internal function, a host object) are the fault `unencodable`.
"""

from .values import (Fault, Tagged, NOPAY, Closure, Native, Partial, Plan, ABSENT, norm, describe)
from .core import Global, CoreError, prepare, free_vars, _ident, VERSION
from .machine import Env, UNINIT, make_closure, POLL_EVERY
from . import types as T

ENTER, EXIT = 0, 1
SHARABLE = (Closure, Partial, T.Contracted, Plan)        # values with identity (no equality)
MARKERS = ("$record", "$tag", "$shared", "$fn", "$lib", "$host", "$command", "$ref", "$partial", "$contract",
           "$type", "$brand", "$plan")
PRIMS = frozenset(T.PRIMS)
UNARY = ("List", "Map", "Option", "Known", "Plan")


def _lib_names():
    """id(value) -> its name, for the standard library's functions and type constructors (a dictionary's operation
    is NAME.op). Types and data are not named: they are written out."""
    from . import stdlib as S
    out = {}
    for name in sorted(S.LIB):
        v = S.LIB[name]
        if name.startswith("lisse:") or not (isinstance(v, (Native, Closure, Partial, T.TypeCtor))):
            continue
        out.setdefault(id(v), name)
    for name in sorted(S.LIB):
        v = S.LIB[name]
        if isinstance(v, T.TypeCtor) and v.dict is not None and not name.startswith("lisse:"):
            for op in sorted(v.dict):
                f = v.dict[op]
                if isinstance(f, (Native, Closure, Partial)):
                    out.setdefault(id(f), f"{name}.{op}")
    return out


def _lib_value(path):
    from . import stdlib as S
    name, _, op = path.partition(".")
    v = S.LIB.get(name) if not name.startswith("lisse:") else None
    if v is None:
        return None
    if op:
        if not isinstance(v, T.TypeCtor) or v.dict is None or op not in v.dict or "." in op:
            return None
        v = v.dict[op]
    return v if isinstance(v, (Native, Closure, Partial, T.TypeCtor)) else None


# ------------------------------------------------------------------------------------------------------- encoding

class _Enc:
    def __init__(self, tick):
        from .host import REF
        self.tick = tick
        self.lib = _lib_names()
        self.ref_native = REF
        self.captures = {}       # id(closure) -> [(name, value)]
        self.keep = []           # what captures were computed from stays alive (ids stay unique)
        self.n = 0

    def step(self):
        self.n += 1
        if self.n % POLL_EVERY == 0:
            return self.tick()

    def leaf(self, x):
        """The encoding of a value with no parts, or None if x has parts."""
        if x is None or x is True or x is False or type(x) is str:
            return x
        t = type(x)
        if t is int or t is float:
            return norm(x)
        if t in (Native, Closure, Partial, T.TypeCtor) and id(x) in self.lib:
            return {"$lib": self.lib[id(x)]}
        if t is Native:
            if x is self.ref_native:
                return {"$host": "ref"}
            raise Fault("unencodable", f"the function {x.name} can't be encoded (it is internal to the interpreter)")
        if t is T.TypeCtor:
            if x.name == "Ref":
                return {"$host": "Ref"}
            raise Fault("unencodable", f"the type constructor {x.name} can't be encoded")
        k = getattr(x, "KIND", None)
        if k == "ref" and hasattr(x, "ref"):
            return {"$ref": {"ref": x.ref, "type": x.type}}
        if k == "function" and hasattr(x, "field_types"):
            return {"$command": x.name}
        return None

    def parts(self, x):
        """The parts of a value with parts, in the order build() consumes them."""
        t = type(x)
        if t is dict:
            return [x[k] for k in sorted(x)]
        if t is list:
            return x
        if t is Tagged:
            return [x.value] if x.value is not NOPAY else []
        if t is Closure:
            return [v for _, v in self.closure_captures(x)]
        if t is Partial:
            return [x.fn] + [x.bound[k] for k in sorted(x.bound)]
        if t is T.Contracted:
            return [x.fn, x.type]
        if isinstance(x, T.Type):
            return _type_parts(x)
        if t is T.Branded:
            return [x.type, x.value]
        if t is Plan:
            n = x.node
            h = n[0]
            if h == "pure":
                return [n[1]]
            if h == "invoke":
                return [n[2]]
            if h in ("map", "bind"):
                return [n[1], n[2]]
            if h == "all":
                return list(n[1])
            if h == "attempt":
                return [n[1]]
            if h == "check":
                return [n[1], n[2]]
            raise Fault("internal", f"unknown plan node {h}")
        raise Fault("unencodable", f"a value of kind {_what(x)} can't be encoded")

    def closure_captures(self, c):
        got = self.captures.get(id(c))
        if got is None:
            from . import stdlib as S
            got = []
            for name in sorted(free_vars(c.node)):
                found, v = _find(c.env, name)
                if not found:
                    continue            # unbound: calling the function faults, and so will the decoded one
                if v is UNINIT:
                    raise Fault("uninitialized", f"can't encode a function capturing {name} before its recursive "
                                                 "definition is complete")
                if S.LIB.get(name, ABSENT) is v:
                    continue            # the standard library's own: the decoder has it
                got.append((name, v))
            self.captures[id(c)] = got
            self.keep.append(c)
        return got

    def build(self, x, ps):
        t = type(x)
        if t is dict:
            r = dict(zip(sorted(x), ps))
            return {"$record": r} if any(k.startswith("$") for k in r) else r
        if t is list:
            return ps
        if t is Tagged:
            return {"$tag": x.tag, "value": ps[0]} if ps else {"$tag": x.tag}
        if t is Closure:
            names = [n for n, _ in self.closure_captures(x)]
            node = x.node
            out = {"body": plain_ast(node[2]), "captures": dict(zip(names, ps)), "params": plain_ast(node[1])}
            if len(node) == 4 and "returns" in node[3]:
                out["returns"] = plain_ast(node[3]["returns"])
            return {"$fn": dict(sorted(out.items()))}
        if t is Partial:
            return {"$partial": {"bound": dict(zip(sorted(x.bound), ps[1:])), "fn": ps[0]}}
        if t is T.Contracted:
            return {"$contract": {"fn": ps[0], "label": x.label, "type": ps[1]["$type"]}}
        if isinstance(x, T.Type):
            return {"$type": _type_build(x, ps)}
        if t is T.Branded:
            return {"$brand": {"type": ps[0]["$type"], "value": ps[1]}}
        if t is Plan:
            n = x.node
            h = n[0]
            if h == "pure":
                return {"$plan": ["pure", ps[0]]}
            if h == "invoke":
                return {"$plan": ["invoke", n[1], ps[0]]}
            if h in ("map", "bind"):
                return {"$plan": [h, ps[0], ps[1]]}
            if h == "all":
                return {"$plan": ["all", ps]}
            if h == "attempt":
                return {"$plan": ["attempt", ps[0]]}
            return {"$plan": ["check", ps[0]["$type"], ps[1], n[3]]}
        raise Fault("internal", f"can't build {type(x).__name__}")


def _what(x):
    try:
        return describe(x)
    except Fault:
        return type(x).__name__


def _find(env, name):
    while env is not None:
        if name in env.vars:
            return True, env.vars[name]
        env = env.parent
    return False, None


def _type_parts(t):
    c, a = t.ctor, t.args
    if c in PRIMS or c == "Ref":
        return []
    if c == "Record":
        return [a[0][k] for k in sorted(a[0])]
    if c == "Tag":
        return [] if a[1] is None else [a[1]]
    if c == "Fn":
        return list(a[0]) + [a[1]]
    if c == "Refine":
        return [a[0], a[1]]
    if c == "Lazy":
        return [a[0]]
    if c == "Nominal":
        return [a[1]]
    return list(a)


def _type_build(t, ps):
    c, a = t.ctor, t.args
    d = [p["$type"] if type(p) is dict and "$type" in p and len(p) == 1 else p for p in ps]
    if c in PRIMS:
        return c
    if c == "Ref":
        return ["Ref"] if a[0] is None else ["Ref", a[0]]
    if c == "Record":
        return ["Record", dict(zip(sorted(a[0]), d)), {"open": a[2], "optional": sorted(a[1])}]
    if c == "Tag":
        return ["Tag", a[0]] + d
    if c == "Fn":
        return ["Fn", d[:-1], d[-1]]
    if c == "Refine":
        return ["Refine", d[0], ps[1]]
    if c == "Lazy":
        return ["Lazy", ps[0]]
    if c == "Nominal":
        return ["Nominal", a[0], d[0]]
    return [c] + d


def plain_ast(e):
    """A prepared AST as plain JSON (Global markers dropped), iteratively."""
    out = [None]
    work = [(e, out, 0)]
    while work:
        x, box, slot = work.pop()
        if type(x) is Global:
            box[slot] = str.__str__(x)
        elif type(x) is list:
            new = [None] * len(x)
            box[slot] = new
            work.extend((y, new, i) for i, y in enumerate(x))
        elif type(x) is dict:
            new = dict.fromkeys(x)
            box[slot] = new
            work.extend((y, new, k) for k, y in x.items())
        else:
            box[slot] = x
    return out[0]


def encode_gen(v, tick):
    """The envelope of v. A generator: it yields what tick() returns every POLL_EVERY parts (a request for the
    machine, from a native) and returns the envelope."""
    enc = _Enc(tick)
    # Pass 1: count how often each function or plan is reached, and find the cycles: each is broken at a closure on
    # it, which is then written once (in `shared`) and referred to.
    count, state, pos, path, forced = {}, {}, {}, [], set()
    work = [(ENTER, v)]
    while work:
        op, x = work.pop()
        if op == EXIT:
            state[id(x)] = 2
            path.pop()
            continue
        r = enc.step()
        if r is not None:
            yield r
        if enc.leaf(x) is not None or x is None or x is True or x is False:
            continue
        i = id(x)
        count[i] = count.get(i, 0) + 1
        st = state.get(i)
        if st == 1:             # back to a value still being walked: a cycle
            for y in reversed(path[pos[i]:]):
                if type(y) is Closure:
                    forced.add(id(y))
                    break
            else:
                raise Fault("internal", "a cycle that passes through no closure")
            continue
        if st == 2:
            continue
        state[i] = 1
        pos[i] = len(path)
        path.append(x)
        work.append((EXIT, x))
        work.extend((ENTER, k) for k in reversed(enc.parts(x)))

    # Pass 2: write. Data is written where it occurs (each part once: the JSON shares it); a shared function or plan
    # is written in `shared`, in the order first met, and referred to by index.
    index, bodies, memo = {}, [], {}

    def shared(x):
        return type(x) in SHARABLE and (count.get(id(x), 0) > 1 or id(x) in forced)

    def write(root, body):
        vals = []
        work = [(ENTER, root, body)]
        while work:
            op, x, top = work.pop()
            if op == EXIT:
                ps = enc.parts(x)
                k = len(ps)
                got = vals[len(vals) - k:] if k else []
                del vals[len(vals) - k:]
                j = enc.build(x, got)
                if not top:
                    memo[id(x)] = j
                vals.append(j)
                continue
            r = enc.step()
            if r is not None:
                yield r
            lf = enc.leaf(x)
            if lf is not None or x is None:
                vals.append(lf)
                continue
            if not top and shared(x):
                i = index.get(id(x))
                if i is None:
                    i = index[id(x)] = len(bodies)
                    bodies.append(x)
                vals.append({"$shared": i})
                continue
            if not top and id(x) in memo:
                vals.append(memo[id(x)])
                continue
            work.append((EXIT, x, top))
            work.extend((ENTER, k, False) for k in reversed(enc.parts(x)))
        return vals[0]

    value = yield from write(v, False)
    out_shared, i = [], 0
    while i < len(bodies):
        out_shared.append((yield from write(bodies[i], True)))
        i += 1
    env = {"lisse": VERSION}
    if out_shared:
        env["shared"] = out_shared
    env["value"] = value
    return env


def drive(gen, poll=None):
    """Run an encode/decode generator outside the machine: each yield is a poll."""
    try:
        while True:
            next(gen)
            if poll is not None:
                poll()
    except StopIteration as stop:
        return stop.value


def encode(v, poll=None):
    return drive(encode_gen(v, lambda: True), poll)


# ------------------------------------------------------------------------------------------------------- decoding

def bad(msg):
    return Fault("bad_value", msg)


def _need(ok, msg):
    if not ok:
        raise bad(msg)


def _whole(v):
    """An integer given as a JSON number: 1 and 1.0 are the same number (JSON and JS can't tell them apart)."""
    if type(v) is int:
        return v
    if type(v) is float and v.is_integer():
        return int(v)
    return None


def _str(s, what):
    _need(type(s) is str, f"{what} is a string")
    _need(not any(0xD800 <= ord(c) <= 0xDFFF for c in s), f"a lone surrogate in {what}")
    return s


class _Dec:
    """Decodes one envelope. base: the environment decoded closures resolve their free names in (the standard
    library and the decoding runtime's host values); host_values: those values, for $command and $host."""

    def __init__(self, shared, base, host_values, machine):
        self.shared = shared
        self.base = base
        self.host_values = host_values or {}
        self.machine = machine
        self.memo = {}           # shared index -> value
        self.busy = set()
        self.deferred = []       # (env vars, captures JSON) of closures not filled in yet
        self.brands = []         # (Branded, its nominal type) to check once every closure is complete
        self.n = 0

    def run(self, j):
        """Decode one JSON value (iteratively). A task is (ENTER, json) or (EXIT, build, k): build gets the last k
        decoded values."""
        vals = []
        work = [(ENTER, j, None)]
        while work:
            op, x, k = work.pop()
            if op == EXIT:
                got = vals[len(vals) - k:] if k else []
                del vals[len(vals) - k:]
                vals.append(x(got))
                continue
            self.n += 1
            if self.n % POLL_EVERY == 0:
                yield True
            self.enter(x, vals, work)
        return vals[0]

    def enter(self, x, vals, work):
        t = type(x)
        if x is None or t is bool:
            vals.append(x)
        elif t is int or t is float:
            if t is float and x != x or x in (float("inf"), float("-inf")):
                raise bad("a number that isn't finite")
            try:
                vals.append(norm(x))
            except Fault:
                raise bad("a number out of range")
        elif t is str:
            vals.append(_str(x, "a string"))
        elif t is list:
            work.append((EXIT, lambda ps: ps, len(x)))
            work.extend((ENTER, y, None) for y in reversed(x))
        elif t is dict:
            marks = [k for k in x if type(k) is str and k.startswith("$")]
            if not marks:
                self.record(x, work)
            else:
                _need(len(marks) == 1 and marks[0] in MARKERS, f"an unknown or ambiguous marker: {marks[0]}")
                getattr(self, "m_" + marks[0][1:])(x, x[marks[0]], vals, work)
        else:
            raise bad(f"not JSON: {type(x).__name__}")

    def record(self, r, work):
        keys = sorted(r)
        for k in keys:
            _str(k, "a record key")
        work.append((EXIT, lambda ps: dict(zip(keys, ps)), len(keys)))
        work.extend((ENTER, r[k], None) for k in reversed(keys))

    def sub(self, work, items, build):
        """Decode items (JSON values), then build(values)."""
        work.append((EXIT, build, len(items)))
        work.extend((ENTER, y, None) for y in reversed(items))

    def only(self, x, keys, what):
        _need(set(x) == set(keys), f"{what} has exactly the keys {', '.join(keys)}")

    # markers ------------------------------------------------------------------------------------------------

    def m_record(self, x, v, vals, work):
        self.only(x, ["$record"], "$record")
        _need(type(v) is dict, "$record holds a record")
        self.record(v, work)

    def m_tag(self, x, v, vals, work):
        _need(set(x) <= {"$tag", "value"}, "a tagged value has the keys $tag and value")
        tag = _str(v, "a tag")
        _need(tag != "", "a tag is a non-empty string")
        if "value" in x:
            self.sub(work, [x["value"]], lambda ps: Tagged(tag, ps[0]))
        else:
            vals.append(Tagged(tag))

    def m_shared(self, x, v, vals, work):
        self.only(x, ["$shared"], "$shared")
        v = _whole(v)
        _need(v is not None and 0 <= v < len(self.shared), "$shared names an entry of shared")
        if v in self.memo:
            vals.append(self.memo[v])
            return
        _need(v not in self.busy, "a cycle that passes through no function's captures")
        body = self.shared[v]
        if type(body) is dict and set(body) == {"$fn"}:
            c = self.closure(body["$fn"])        # allocated now, completed later: a cycle through it closes
            self.memo[v] = c
            vals.append(c)
            return
        self.busy.add(v)

        def done(ps, v=v):
            self.busy.discard(v)
            self.memo[v] = ps[0]
            return ps[0]
        work.append((EXIT, done, 1))
        work.append((ENTER, body, None))

    def m_fn(self, x, v, vals, work):
        self.only(x, ["$fn"], "$fn")
        vals.append(self.closure(v))

    def closure(self, v):
        _need(type(v) is dict and {"params", "body", "captures"} <= set(v) <= {"params", "body", "captures",
                                                                               "returns"}, "a malformed $fn")
        caps = v["captures"]
        _need(type(caps) is dict, "a $fn's captures are a record")
        try:
            for k in caps:
                _ident(k, "a captured name")
            node = ["fn", v["params"], v["body"]] + ([{"returns": v["returns"]}] if "returns" in v else [])
            node = prepare(node, bound=tuple(caps))
        except CoreError as e:
            raise bad(f"a $fn that isn't canonical: {e}")
        env = Env({}, self.base, top=True)
        self.deferred.append((env.vars, caps))
        return make_closure(node, env)

    def m_lib(self, x, v, vals, work):
        self.only(x, ["$lib"], "$lib")
        f = _lib_value(v) if type(v) is str else None
        _need(f is not None, f"$lib names no standard function: {v!r}"[:200])
        vals.append(f)

    def m_host(self, x, v, vals, work):
        self.only(x, ["$host"], "$host")
        _need(v in ("ref", "Ref"), "$host is ref or Ref")
        f = self.host_values.get(v)
        _need(f is not None, f"{v} needs a host that declares a reference domain")
        vals.append(f)

    def m_command(self, x, v, vals, work):
        self.only(x, ["$command"], "$command")
        _str(v, "a command name")
        node = self.host_values
        for seg in v.split("."):
            node = node.get(seg) if type(node) is dict else None
        _need(node is not None and getattr(node, "name", None) == v and hasattr(node, "field_types"),
              f"the host has no command {v!r}"[:200])
        vals.append(node)

    def m_ref(self, x, v, vals, work):
        from .host import RefValue
        self.only(x, ["$ref"], "$ref")
        _need(type(v) is dict and set(v) == {"type", "ref"}, "$ref has a type and a ref")
        _need(_str(v["type"], "a reference's type") != "", "a reference's type is a non-empty string")
        vals.append(RefValue(v["type"], _str(v["ref"], "a reference")))

    def m_partial(self, x, v, vals, work):
        from .stdlib import is_fn, params_of
        self.only(x, ["$partial"], "$partial")
        _need(type(v) is dict and set(v) == {"fn", "bound"} and type(v["bound"]) is dict and v["bound"],
              "$partial has a fn and a non-empty bound record")
        keys = sorted(v["bound"])
        for k in keys:
            _str(k, "a bound name")

        def build(ps):
            fn, values = ps[0], dict(zip(keys, ps[1:]))
            _need(is_fn(fn) and not isinstance(fn, Partial), "a $partial's fn is a function (not a partial)")
            names = {n for n, _ in params_of(fn)}
            _need(set(values) <= names, "a $partial binds a name its function has no parameter for")
            return Partial(fn, values)
        self.sub(work, [v["fn"]] + [v["bound"][k] for k in keys], build)

    def m_contract(self, x, v, vals, work):
        from .stdlib import is_fn
        self.only(x, ["$contract"], "$contract")
        _need(type(v) is dict and set(v) == {"fn", "type", "label"}, "$contract has a fn, a type and a label")
        label = _str(v["label"], "a contract's label")

        def build(ps):
            fn, t = ps
            _need(is_fn(fn), "a $contract's fn is a function")
            _need(isinstance(t, T.Type) and t.ctor == "Fn", "a $contract's type is an Fn type")
            return T.Contracted(fn, t, label)
        work.append((EXIT, build, 2))
        work.append((ENTER, {"$type": v["type"]}, None))
        work.append((ENTER, v["fn"], None))

    def m_brand(self, x, v, vals, work):
        self.only(x, ["$brand"], "$brand")
        _need(type(v) is dict and set(v) == {"type", "value"}, "$brand has a type and a value")

        def build(ps):
            t, value = ps
            _need(isinstance(t, T.NominalType), "a $brand's type is a nominal type")
            b = T.Branded(t, value)
            self.brands.append(b)       # checked against its representation once the closures are complete
            return b
        work.append((EXIT, build, 2))
        work.append((ENTER, v["value"], None))
        work.append((ENTER, {"$type": v["type"]}, None))

    def m_plan(self, x, v, vals, work):
        from .stdlib import is_fn
        self.only(x, ["$plan"], "$plan")
        _need(type(v) is list and v and type(v[0]) is str, "a $plan is a node [head, ...]")
        h, n = v[0], len(v)

        def plan(p):
            _need(isinstance(p, Plan), "a plan's part is a plan")
            return p
        if h == "pure" and n == 2:
            self.sub(work, [v[1]], lambda ps: Plan(("pure", ps[0])))
        elif h == "invoke" and n == 3:
            name = _str(v[1], "a command name")
            _need(name != "", "a command name is non-empty")

            def inv(ps):
                _need(type(ps[0]) is dict, "an invocation's arguments are a record")
                return Plan(("invoke", name, ps[0]))
            self.sub(work, [v[2]], inv)
        elif h in ("map", "bind") and n == 3:
            def mb(ps, h=h):
                _need(is_fn(ps[1]), f"a {h} node's continuation is a function")
                return Plan((h, plan(ps[0]), ps[1]))
            self.sub(work, [v[1], v[2]], mb)
        elif h == "all" and n == 2 and type(v[1]) is list:
            self.sub(work, v[1], lambda ps: Plan(("all", [plan(p) for p in ps])))
        elif h == "attempt" and n == 2:
            self.sub(work, [v[1]], lambda ps: Plan(("attempt", plan(ps[0]))))
        elif h == "check" and n == 4:
            label = _str(v[3], "a check's label")

            def ck(ps):
                _need(isinstance(ps[0], T.Type), "a check node's type is a type")
                return Plan(("check", ps[0], plan(ps[1]), label))
            self.sub(work, [{"$type": v[1]}, v[2]], ck)
        else:
            raise bad(f"a malformed plan node {str(h)[:40]!r}")

    def m_type(self, x, v, vals, work):
        self.only(x, ["$type"], "$type")
        self.type_desc(v, vals, work)

    def type_desc(self, d, vals, work):
        """A type descriptor: its type parts are descriptors (decoded as $type), its function parts values."""
        from .stdlib import is_fn

        def guard(build):
            def go(ps):
                try:
                    return build(ps)
                except Fault as f:
                    if f.code == "bad_value":
                        raise
                    raise bad(f"a malformed type descriptor: {f.message}")
            return go

        def ty(ds, build):
            work.append((EXIT, guard(build), len(ds)))
            work.extend((ENTER, {"$type": y}, None) for y in reversed(ds))

        def fn(f, what):
            _need(is_fn(f), f"{what} is a function")
            return f
        if type(d) is str:
            _need(d in PRIMS, f"an unknown type {d[:40]!r}")
            vals.append(T.PRIM[d])
            return
        _need(type(d) is list and d and type(d[0]) is str, "a type descriptor is a name or [ctor, ...]")
        c, a = d[0], d[1:]
        try:
            if c in UNARY and len(a) == 1 or c == "Result" and len(a) == 2:
                ty(a, lambda ps, c=c: T.Type(c, ps))
            elif c in ("Tuple", "Union") and type(a) is list and (c == "Tuple" or a):
                ty(a, lambda ps, c=c: T.Type(c, ps))
            elif c == "Record" and len(a) == 2 and type(a[0]) is dict and type(a[1]) is dict:
                keys = sorted(a[0])
                for k in keys:
                    _str(k, "a field name")
                opts = a[1]
                _need(set(opts) == {"optional", "open"}, "a Record descriptor's options are optional and open")
                _need(type(opts["optional"]) is list and opts["optional"] == sorted(set(opts["optional"])),
                      "a Record's optional fields are listed once, in order")
                ty([a[0][k] for k in keys], lambda ps: T._record([dict(zip(keys, ps)), opts]))
            elif c == "Tag" and len(a) in (1, 2):
                name = _str(a[0], "a tag name")
                ty(a[1:], lambda ps: T._tag([name] + ps))
            elif c == "Fn" and len(a) == 2 and type(a[0]) is list:
                k = len(a[0])
                ty(a[0] + [a[1]], lambda ps: T.Type("Fn", (tuple(ps[:k]), ps[k])))
            elif c == "Refine" and len(a) == 2:
                work.append((EXIT, lambda ps: T.Type("Refine", (ps[0], fn(ps[1], "a refinement's predicate"))), 2))
                work.append((ENTER, a[1], None))
                work.append((ENTER, {"$type": a[0]}, None))
            elif c == "Lazy" and len(a) == 1:
                self.sub(work, [a[0]], lambda ps: T.Type("Lazy", (fn(ps[0], "a Lazy type's thunk"),)))
            elif c == "Nominal" and len(a) == 2:
                ident = _str(a[0], "a nominal identity")
                _need(ident != "", "a nominal identity is non-empty")
                ty([a[1]], lambda ps: T.NominalType("Nominal", (ident, ps[0])))
            elif c == "Ref" and len(a) <= 1:
                if not a:
                    vals.append(T.Type("Ref", (None, frozenset())))
                    return
                iface = _str(a[0], "an interface name")
                ctor = self.host_values.get("Ref")
                _need(ctor is not None, "a Ref type needs a host that declares a reference domain")
                vals.append(ctor.build([iface]))
            else:
                raise bad(f"a malformed type descriptor {c[:40]!r}")
        except Fault as f:
            if f.code == "bad_value":
                raise
            raise bad(f"a malformed type descriptor: {f.message}")

    # the end ------------------------------------------------------------------------------------------------

    def finish(self):
        """Fill in the closures' captures (which may reach more closures), then check the brands."""
        while self.deferred:
            vars_, caps = self.deferred.pop()
            for k in sorted(caps):
                vars_[k] = yield from self.run(caps[k])
        if self.brands and self.machine is None:
            raise bad("a branded value can only be decoded by a runtime (its representation is checked)")
        for b in self.brands:
            b.value = self.machine.call(T.CHECK, [b.value, b.type.args[1], b.type.args[0]])


def decode_gen(j, base, host_values=None, machine=None):
    _need(type(j) is dict and "value" in j and set(j) <= {"lisse", "value", "shared"},
          "an encoded value is {lisse: 1, value, shared?}")
    _need(_whole(j.get("lisse")) == VERSION, f"unsupported value format version "
                                                                  f"{str(j.get('lisse'))[:20]} (this is {VERSION})")
    shared = j.get("shared", [])
    _need(type(shared) is list, "shared is a list")
    d = _Dec(shared, base, host_values, machine)
    try:
        v = yield from d.run(j["value"])
        yield from d.finish()
    except Fault:
        raise
    except RecursionError:
        raise bad("a value nested too deeply")
    except (TypeError, ValueError, KeyError, IndexError, AttributeError) as e:
        raise bad(f"a malformed encoding ({type(e).__name__})")
    return v


def decode(j, base, host_values=None, machine=None, poll=None):
    return drive(decode_gen(j, base, host_values, machine), poll)



# ------------------------------------------------------------------------------------------------- the library

from . import stdlib as S  # noqa: E402
from .machine import Call  # noqa: E402


@S.native("encode", "value")
def b_encode(value):
    """The value's encoding (spec/values.md), as Lisse data: {lisse: 1, value, shared?}."""
    return (yield from encode_gen(value, lambda: Call(S._TICK, [])))
