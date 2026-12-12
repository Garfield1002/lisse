"""Runtime values <-> JSON (spec/values.md).

    encode(v)  ->  {"lisse": 1, "value": V}            (and "shared": [V, ...] when the value has a cycle or shares a
                                                        function or plan: {"$shared": i} stands for entry i)

Data (null, booleans, numbers, strings, lists, records, tagged values, types, references, branded values) is
written as a tree: equal data encodes equally, whatever sharing the implementation had. Functions, plans and types
that hold a function (a refinement or a Lazy part) have no equality, so they keep their identity: one that occurs
more than once in the written tree, however it is reached, is written once, in `shared`. That is also how a
recursive closure is written (a `letrec` function captures itself), and every cycle a Lisse value can have passes
through a closure's captures (bindings are immutable, so only a function, which reads its names later, can see
itself).

Both directions are iterative (no host recursion, whatever the depth) and call `tick` every POLL_EVERY parts, so an
embedder's poll can stop them. Decoding validates everything and rebuilds values through the same checks the
language applies: a malformed encoding is the fault `bad_value`, never another exception. Values that can't be
written (an interpreter-internal function, a host object) are the fault `unencodable`.
"""

from .values import (Fault, Tagged, NOPAY, Closure, Native, Partial, Extension, ABSENT, norm, describe, well_formed)
from .core import Global, CoreError, prepare, free_vars, _ident, VERSION
from .machine import Env, UNINIT, make_closure, POLL_EVERY
from . import types as T

ENTER, EXIT = 0, 1
SHARABLE = (Closure, Partial, T.Contracted, Extension)        # values with identity (no equality)
MARKERS = ("$record", "$tag", "$shared", "$fn", "$lib", "$host", "$command", "$ref", "$partial", "$contract",
           "$type", "$brand", "$extension")
PRIMS = frozenset(T.PRIMS)
UNARY = ("List", "Map", "Option", "Known", "Extension")
SHARED_MARKERS = ("$fn", "$partial", "$contract", "$extension", "$type")     # what an entry of `shared` may be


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
    name, dot, op = path.partition(".")
    v = S.LIB.get(name) if not name.startswith("lisse:") and not (dot and not op) else None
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
        if x is None or x is True or x is False:
            return x
        t = type(x)
        if t is str:
            return well_formed(x)        # as for any string from the host: a lone surrogate becomes U+FFFD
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
            from .refs import encode as _id_encode
            return {"$ref": {"ref": _id_encode(x.ref), "type": well_formed(x.type)}}
        if k == "function" and hasattr(x, "field_types"):
            return {"$command": x.name}
        return None

    def parts(self, x):
        """The parts of a value with parts, in the order build() consumes them."""
        t = type(x)
        if t is dict:
            return [x[k] for k in _keys(x)]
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
        if t is Extension:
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
            if h == "attempt" or h == "sudo":
                return [n[1]]
            if h == "restrict":
                return [n[1], n[2]]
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
                if S.LIB.get(name, ABSENT) is v or name.startswith("lisse:"):
                    continue            # the standard library's own (lisse:NAME always is): the decoder has it
                got.append((str.__str__(name), v))     # a plain string (free_vars gives Global markers)
            self.captures[id(c)] = got
            self.keep.append(c)
        return got

    def build(self, x, ps):
        t = type(x)
        if t is dict:
            r = dict(zip(map(well_formed, _keys(x)), ps))
            return {"$record": r} if any(k.startswith("$") for k in r) else r
        if t is list:
            return ps
        if t is Tagged:
            return {"$tag": well_formed(x.tag), "value": ps[0]} if ps else {"$tag": well_formed(x.tag)}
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
            return {"$contract": {"fn": ps[0], "label": well_formed(x.label), "type": _desc(ps[1])}}
        if isinstance(x, T.Type):
            return {"$type": _type_build(x, ps)}
        if t is T.Branded:
            return {"$brand": {"type": _desc(ps[0]), "value": ps[1]}}
        if t is Extension:
            n = x.node
            h = n[0]
            if h == "pure":
                return {"$extension": ["pure", ps[0]]}
            if h == "invoke":
                return {"$extension": ["invoke", n[1], ps[0]]}
            if h in ("map", "bind"):
                return {"$extension": [h, ps[0], ps[1]]}
            if h == "all":
                return {"$extension": ["all", ps]}
            if h == "attempt":
                return {"$extension": ["attempt", ps[0]]}
            if h == "restrict":
                return {"$extension": ["restrict", ps[0], ps[1]]}
            if h == "sudo":
                return {"$extension": ["sudo", ps[0]]}
            return {"$extension": ["check", _desc(ps[0]), ps[1], well_formed(n[3])]}
        raise Fault("internal", f"can't build {type(x).__name__}")


def _keys(r):
    """A record's keys, in code-point order. A record from the host may have keys that aren't strings."""
    if not all(isinstance(k, str) for k in r):
        raise Fault("unencodable", "a record whose keys aren't all strings can't be encoded")
    keys = sorted(r)
    if any(well_formed(k) is not k for k in keys):
        keys = sorted(r, key=well_formed)
        if len({well_formed(k) for k in keys}) != len(keys):
            raise Fault("unencodable", "a record with two keys that are the same string once made well-formed "
                                       "(lone surrogates) can't be encoded")
    return keys


def _desc(p):
    """A type part's encoding as a descriptor: {"$type": D} is D; a shared type ({"$shared": i}) stays as it is."""
    return p["$type"] if type(p) is dict and len(p) == 1 and "$type" in p else p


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
        return [a[0][k] for k in _keys(a[0])]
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
    d = [_desc(p) for p in ps]
    if c in PRIMS:
        return c
    if c == "Ref":
        return ["Ref"] if a[0] is None else ["Ref", well_formed(a[0])]
    # the names in a type, as any string from the host: a lone surrogate becomes U+FFFD (fields that are then the same
    # name can't be encoded)
    if c == "Record":
        return ["Record", dict(zip(map(well_formed, _keys(a[0])), d)),
                {"open": a[2], "optional": sorted(map(well_formed, a[1]))}]
    if c == "Tag":
        return ["Tag", well_formed(a[0])] + d
    if c == "Fn":
        return ["Fn", d[:-1], d[-1]]
    if c == "Refine":
        return ["Refine", d[0], ps[1]]
    if c == "Lazy":
        return ["Lazy", ps[0]]
    if c == "Nominal":
        return ["Nominal", well_formed(a[0]), d[0]]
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


def identity(x):
    """Does x have identity rather than equality? Functions and plans, and types that hold a function (a refinement or
    a Lazy part, also inside a nominal type): those have no equality, so only the very same value is the same."""
    t = type(x)
    return t in SHARABLE or isinstance(x, T.Type) and x.has_fn


def encode_gen(v, tick):
    """The envelope of v. A generator: it yields what tick() returns every POLL_EVERY parts (a request for the
    machine, from a native) and returns the envelope."""
    enc = _Enc(tick)
    # Pass 1: the value graph. Its nodes are the values with parts (numbered in the order found), each with its parts
    # (the node numbers of those with parts, None for the others).
    num, nodes, parts, kids = {}, [], [], []

    def node(x):
        if x is None or enc.leaf(x) is not None:
            return None
        i = num.get(id(x))
        if i is None:
            i = num[id(x)] = len(nodes)
            nodes.append(x)
            parts.append(None)
            kids.append(None)
            todo.append(i)
        return i
    todo = []
    root = node(v)
    while todo:
        i = todo.pop()
        ps = parts[i] = enc.parts(nodes[i])
        ks = []
        for p in ps:
            r = enc.step()
            if r is not None:
                yield r
            ks.append(node(p))
        kids[i] = ks

    # Pass 2: how often each node occurs in the written tree. Data is written where it occurs and a value with
    # identity once (inline, or as an entry of `shared` when it occurs more than once), so a node occurs once per path
    # to it that starts at the root or at a part of a value with identity and passes through data only. Counted up to
    # 2, over the data-to-node edges in topological order (data has no cycle of its own: every cycle passes through a
    # closure's captures). A cycle always has a value with identity on it that occurs at least twice (where the path
    # from the root enters it, it is reached a second time), so writing shared values once terminates.
    n = len(nodes)
    ident = [identity(x) for x in nodes]
    occurs, indeg = [0] * n, [0] * n
    if root is not None:
        occurs[root] = 1
    for i in range(n):
        for k in kids[i]:
            if k is not None:
                if ident[i]:
                    occurs[k] = min(2, occurs[k] + 1)
                else:
                    indeg[k] += 1
    ready = [i for i in range(n) if indeg[i] == 0]
    done = 0
    while ready:
        i = ready.pop()
        done += 1
        r = enc.step()
        if r is not None:
            yield r
        if ident[i]:
            continue
        for k in kids[i]:
            if k is not None:
                occurs[k] = min(2, occurs[k] + occurs[i])
                indeg[k] -= 1
                if indeg[k] == 0:
                    ready.append(k)
    if done != n:
        # Lisse data is immutable, so it has no cycle of its own: host data that contains itself
        raise Fault("unencodable", "a value that contains itself through data only (host data with a cycle) can't "
                                   "be encoded")

    # Pass 3: write. Data is written where it occurs (each node once: the JSON shares it); a value with identity that
    # occurs more than once is written in `shared`, in the order first met, and referred to by index.
    index, bodies, memo, busy = {}, [], {}, set()

    def write(root, top):
        vals = []
        work = [(ENTER, root, top)]
        while work:
            op, x, top = work.pop()
            if op == EXIT:
                i = num[id(x)]
                busy.discard(i)
                k = len(parts[i])
                got = vals[len(vals) - k:] if k else []
                del vals[len(vals) - k:]
                j = enc.build(x, got)
                if not top:
                    memo[i] = j
                vals.append(j)
                continue
            r = enc.step()
            if r is not None:
                yield r
            lf = enc.leaf(x)
            if lf is not None or x is None:
                vals.append(lf)
                continue
            i = num[id(x)]
            if not top and ident[i] and occurs[i] > 1:
                s = index.get(i)
                if s is None:
                    s = index[i] = len(bodies)
                    bodies.append(x)
                vals.append({"$shared": s})
                continue
            if not top and i in memo:
                vals.append(memo[i])
                continue
            if i in busy:       # the analysis above makes this impossible: never loop
                raise Fault("internal", "the encoder met a value inside itself")
            busy.add(i)
            work.append((EXIT, x, top))
            work.extend((ENTER, k, False) for k in reversed(parts[i]))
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
        # only what the encoder shares: a function, a plan, or a type without equality (data is written in place)
        _need(type(body) is dict and len(body) == 1 and next(iter(body)) in SHARED_MARKERS,
              "an entry of shared is a function, a plan or a type that holds a function")
        _need(type(body.get("$type")) is not dict, "an entry of shared is a type, not an alias of another entry")
        if "$fn" in body:
            c = self.closure(body["$fn"])        # allocated now, completed later: a cycle through it closes
            self.memo[v] = c
            vals.append(c)
            return
        self.busy.add(v)

        def done(ps, v=v):
            _need(not isinstance(ps[0], T.Type) or ps[0].has_fn,
                  "an entry of shared is a type only if it holds a function (other types are written in place)")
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
        from .host import REF
        _need(v in ("ref", "Ref"), "$host is ref or Ref")
        f = self.host_values.get(v)
        _need(f is REF if v == "ref" else type(f) is T.TypeCtor and f.name == "Ref",
              f"{v} needs a host that declares a reference domain")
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
        from .refs import decode as _id_decode

        def bad(msg):
            _need(False, msg)
        vals.append(RefValue(v["type"], _id_decode(v["ref"], bad)))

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

    def m_extension(self, x, v, vals, work):
        from .stdlib import is_fn
        self.only(x, ["$extension"], "$extension")
        _need(type(v) is list and v and type(v[0]) is str, "a $extension is a node [head, ...]")
        h, n = v[0], len(v)

        def plan(p):
            _need(isinstance(p, Extension), "a plan's part is a plan")
            return p
        if h == "pure" and n == 2:
            self.sub(work, [v[1]], lambda ps: Extension(("pure", ps[0])))
        elif h == "invoke" and n == 3:
            name = _str(v[1], "a command name")
            _need(name != "", "a command name is non-empty")

            def inv(ps):
                _need(type(ps[0]) is dict, "an invocation's arguments are a record")
                return Extension(("invoke", name, ps[0]))
            self.sub(work, [v[2]], inv)
        elif h in ("map", "bind") and n == 3:
            def mb(ps, h=h):
                _need(is_fn(ps[1]), f"a {h} node's continuation is a function")
                return Extension((h, plan(ps[0]), ps[1]))
            self.sub(work, [v[1], v[2]], mb)
        elif h == "all" and n == 2 and type(v[1]) is list:
            self.sub(work, v[1], lambda ps: Extension(("all", [plan(p) for p in ps])))
        elif h == "attempt" and n == 2:
            self.sub(work, [v[1]], lambda ps: Extension(("attempt", plan(ps[0]))))
        elif h == "sudo" and n == 2:            # a request for elevation: approval is the host's, never encoded
            self.sub(work, [v[1]], lambda ps: Extension(("sudo", plan(ps[0]))))
        elif h == "restrict" and n == 3:        # a policy can only remove authority
            def rs(ps):
                _need(is_fn(ps[0]), "a restrict node's policy is a function")
                return Extension(("restrict", ps[0], plan(ps[1])))
            self.sub(work, [v[1], v[2]], rs)
        elif h == "check" and n == 4:
            label = _str(v[3], "a check's label")

            def ck(ps):
                _need(isinstance(ps[0], T.Type), "a check node's type is a type")
                return Extension(("check", ps[0], plan(ps[1]), label))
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
        if type(d) is dict:             # a shared type (one without equality): {"$shared": i}
            _need(set(d) == {"$shared"}, "a type descriptor is a name, [ctor, ...] or {$shared: i}")

            def is_type(ps):
                _need(isinstance(ps[0], T.Type), "a $shared type descriptor names a type")
                return ps[0]
            self.sub(work, [d], is_type)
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
                _need(type(ctor) is T.TypeCtor and ctor.name == "Ref",
                      "a Ref type needs a host that declares a reference domain")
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
        _need(len(self.memo) == len(self.shared), "an entry of shared that nothing refers to")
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


class _PollNow:
    """A call target that calls the machine's poll at once. A native's Call costs the machine a step or two, and the
    machine polls every POLL_EVERY steps: a tick per POLL_EVERY parts would poll once per million parts."""
    __slots__ = ()

    def apply(self, machine, args, named):
        if machine.poll is not None:
            machine.poll()


_POLL_NOW = _PollNow()


@S.native("encode", "value")
def b_encode(value):
    """The value's encoding (spec/values.md), as Lisse data: {lisse: 1, value, shared?}."""
    return (yield from encode_gen(value, lambda: Call(_POLL_NOW, [])))
