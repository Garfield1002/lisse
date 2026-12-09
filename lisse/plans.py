"""Plans (spec/effects.md): host commands as functions that build plans, inspection, and the executor.

Purity is structural. A `Command` value holds only a name and its declared types, never the host's handler, and the
standard library has no way to run a plan, so evaluating Lisse code can't perform an effect. Only `execute` (called
by the embedder, see runtime.py) interprets a plan, and every invocation goes through the host it is given.

The executor is a loop over an explicit stack of plan frames, written as a generator that yields each invocation to
a driver and receives its result (or has the fault thrown in). The sync and async drivers (runtime.py) share it.
Continuations (`map`, `flat_map`) are pure Lisse functions, run by the machine one at a time: so a plan of any
depth, or any number of dependent steps, never grows Python's stack.
"""

from .values import (Fault, Tagged, NONE, NOPAY, Plan, Native, FUNCTIONS, describe, kind, norm, quote, well_formed,
                     equal)
from .machine import Call, TailCall, POLL_EVERY
from . import stdlib as S
from . import types as T


# ------------------------------------------------------------------------------------------------------ commands

class Command:
    """A host command: a function of one record (its input) that returns the plan invoking it. Its parameters are
    the input record's fields, so `@` binds them by name (checked against their declared types when bound)."""
    KIND = "function"
    __slots__ = ("name", "input", "output")

    def __init__(self, name, input_, output):
        self.name, self.input, self.output = name, input_, output

    def apply(self, machine, args, named):
        return TailCall(INVOKE, [self, list(args), named or {}])

    def params_of(self):
        fields, opt, _ = self.input.args
        return [(k, k not in opt) for k in fields]

    def field_types(self):
        return self.input.args[0]

    def __repr__(self):
        return f"<command {self.name}>"


def _invoke_gen(cmd, args, named):
    if len(args) > 1:
        raise Fault("arity", f"{cmd.name} takes one record ({len(args)} arguments given)")
    rec = args[0] if args else {}
    if type(rec) is not dict:
        raise Fault("type", f"{cmd.name} takes a record, got {describe(rec)}")
    for k in rec:
        if k in named:
            raise Fault("rebind", f"{quote(k)} is already bound")
    full = dict(sorted({**named, **rec}.items()))
    full = yield Call(T.CHECK, [full, cmd.input, f"{cmd.name}: input"])
    return Plan(("invoke", cmd.name, full))


INVOKE = Native("invoke", [("command", True), ("args", True), ("named", True)], _invoke_gen, True)


# ---------------------------------------------------------------------------------------------------- inspection

@S.native("effects", "plan")
def b_effects(plan):
    """{known: [{cmd, args}...], dynamic}: the invocations visible without running anything, in execution order;
    dynamic is true when a continuation may add more (a flat_map: what it does depends on a result)."""
    if type(plan) is not Plan:
        raise Fault("type", f"effects: expected a Plan, got {describe(plan)}")
    known, dynamic = [], False
    work, n = [plan], 0
    while work:
        node = work.pop().node
        h = node[0]
        n += 1
        if n % S.TICK_EVERY == 0:
            yield Call(S._TICK, [])
        if h == "invoke":
            known.append({"cmd": node[1], "args": node[2]})
        elif h == "map" or h == "attempt":
            work.append(node[1])
        elif h == "check":
            work.append(node[2])
        elif h == "bind":
            dynamic = True
            work.append(node[1])
        elif h == "all":
            work.extend(reversed(node[1]))
    return {"known": known, "dynamic": dynamic}


# ------------------------------------------------------------------------------------------------------ executor

class Invocation:
    """What the executor asks its driver to perform: one command invocation (input already checked)."""
    __slots__ = ("name", "args")

    def __init__(self, name, args):
        self.name, self.args = name, args


def steps(machine, plan):
    """Run a plan: yields Invocation requests; the driver sends back each result (already read and checked against
    the command's output type) or throws its fault in. Returns the plan's result. A failure stops the plan at once
    (no rollback, no later effect) unless an `attempt` node encloses it."""
    if type(plan) is not Plan:
        raise Fault("type", f"execute: expected a Plan, got {describe(plan)}")
    stack = []          # frames: ("map", f) ("bind", f) ("attempt",) ("check", T, label) ["all", plans, i, acc]
    p, val, running = plan, None, True
    poll, n = machine.poll, 0
    while True:
        try:
            while True:
                n += 1
                if poll is not None and n % POLL_EVERY == 0:
                    poll()
                if running:
                    node = p.node
                    h = node[0]
                    if h == "pure":
                        val, running = node[1], False
                    elif h == "invoke":
                        val = yield Invocation(node[1], node[2])
                        running = False
                    elif h == "map" or h == "bind":
                        stack.append((h, node[2]))
                        p = node[1]
                    elif h == "all":
                        if node[1]:
                            stack.append(["all", node[1], 1, []])
                            p = node[1][0]
                        else:
                            val, running = [], False
                    elif h == "attempt":
                        stack.append(("attempt",))
                        p = node[1]
                    elif h == "check":
                        stack.append(("check", node[1], node[3]))
                        p = node[2]
                    else:
                        raise Fault("internal", f"unknown plan node {h}")
                    continue
                if not stack:
                    return val
                fr = stack.pop()
                h = fr[0]
                if h == "map":
                    val = machine.call(fr[1], [val])
                elif h == "bind":
                    q = machine.call(fr[1], [val])
                    if type(q) is not Plan:
                        raise Fault("context", f"a Plan continuation gave {describe(q)}, not a Plan")
                    p, running = q, True
                elif h == "all":
                    fr[3].append(val)
                    if fr[2] < len(fr[1]):
                        p, running = fr[1][fr[2]], True
                        fr[2] += 1
                        stack.append(fr)
                    else:
                        val = fr[3]
                elif h == "attempt":
                    val = Tagged("ok", val)
                else:
                    val = machine.call(T.CHECK, [val, fr[1], fr[2] + " (when the plan ran)"])
        except Fault as fault:
            if fault.fatal:
                raise
            while stack and stack[-1][0] != "attempt":
                stack.pop()
            if not stack:
                raise
            stack.pop()
            val, running = Tagged("err", fault.as_record()), False


# ------------------------------------------------------------------------------------------- host boundary codec

HOST_DEPTH = 256        # a codec limit on host JSON nesting (fault `limit`), not a language limit
ENCODED = ("$tag", "$record", "$fn", "$builtin", "$cmd", "$partial", "$contract", "$plan", "$context", "$namespace",
           "$ref", "$handle", "$type", "$brand")
_CLAIMS = {"Known": ("Known",), "Option": ("Option", "Null"), "Result": ("Result",)}


def to_host(v):
    """A command's arguments for the host: plain data copied (a handler can't change a Lisse value by mutating its
    arguments); other values passed as they are. Iterative."""
    if type(v) is not dict and type(v) is not list:
        return v
    root = [None]
    work = [(v, root, 0)]
    while work:
        x, parent, key = work.pop()
        if type(x) is dict:
            c = {}
            parent[key] = c
            work.extend((y, c, k) for k, y in x.items())
        elif type(x) is list:
            c = [None] * len(x)
            parent[key] = c
            work.extend((y, c, i) for i, y in enumerate(x))
        else:
            parent[key] = x
    return root[0]


def from_host(machine, j, t, where):
    """Host data -> a Lisse value, read by the declared type t (Twig decision 2, spec §41): under Option<T> null is
    none, under Known<T> {"$unknown": r} is unknown(r), under Result<T, E> {"$err": e} is err(e); the outer wrapper
    is added (some, known, ok) otherwise. Plain JSON under Any stays plain (legacy forms are read). Nothing is
    invented: JSON that could mean two things is the fault `arg` ("ambiguous"). A value that is not Lisse data (a
    Python object the host returned by mistake) is the fault `contract`. The result is checked by the caller."""
    return _read(machine, j, t, where, 0)


def _lisse_object(j):
    return type(j) is Tagged or isinstance(j, FUNCTIONS) or hasattr(type(j), "KIND")


def _read(m, j, t, where, d):
    if d > HOST_DEPTH:
        raise Fault("limit", f"{where}: host data nested deeper than {HOST_DEPTH}")
    if _lisse_object(j):
        return j                                         # a host that already speaks Lisse values
    if isinstance(j, dict) and any(k in j for k in ENCODED):
        raise Fault("contract", f"{where}: the host sent an encoded value ({', '.join(k for k in j if k in ENCODED)})"
                    "; reading encodings from a host is not supported yet")
    c = t.ctor
    if c == "Any":
        return _any(m, j, where, d)
    if c == "Known":
        if _legacy(j, "$unknown"):
            _unambiguous(t.args[0], "Known", where)
            return Tagged("unknown", _any(m, j["$unknown"], where, d + 1))
        return Tagged("known", _read(m, j, t.args[0], where, d + 1))
    if c == "Option":
        if j is None:
            _unambiguous(t.args[0], "Option", where)
            return NONE
        return Tagged("some", _read(m, j, t.args[0], where, d + 1))
    if c == "Result":
        if _legacy(j, "$err"):
            _unambiguous(t.args[0], "Result", where)
            return Tagged("err", _read(m, j["$err"], t.args[1], where + ".error", d + 1))
        return Tagged("ok", _read(m, j, t.args[0], where, d + 1))
    if c == "List" and type(j) is list:
        return [_read(m, x, t.args[0], f"{where}[{i}]", d + 1) for i, x in enumerate(j)]
    if c == "Tuple" and type(j) is list and len(j) == len(t.args):
        return [_read(m, x, t.args[i], f"{where}[{i}]", d + 1) for i, x in enumerate(j)]
    if c == "Map" and type(j) is dict:
        return {_key(k, where): _read(m, x, t.args[0], f"{where}.{k}", d + 1) for k, x in sorted(j.items(), key=_k)}
    if c == "Record" and type(j) is dict:
        fields = t.args[0]
        return {_key(k, where): _read(m, x, fields.get(k, T.ANY), f"{where}.{k}", d + 1)
                for k, x in sorted(j.items(), key=_k)}
    if c == "Refine":
        return _read(m, j, t.args[0], where, d + 1)
    if c == "Nominal":
        v = _read(m, j, t.args[1], where, d + 1)
        return machine_call(m, T.BRAND, [t, v])          # the host declared it: branded after its representation checks
    if c == "Ref" and type(j) is dict and set(j) == {"type", "ref"} and all(type(x) is str for x in j.values()):
        from .host import RefValue
        return RefValue(j["type"], j["ref"])
    if c == "Union":
        reads = []
        for alt in t.args:
            try:
                v = _read(m, j, alt, where, d + 1)
            except Fault as f:
                if f.fatal or f.code == "limit" or "ambiguous" in f.message:
                    raise
                continue
            if machine_call(m, T.CONFORMS, [v, alt]) is True and not any(_same(v, w) for w in reads):
                reads.append(v)
        if len(reads) > 1:
            raise Fault("arg", f"{where}: ambiguous: the host's JSON reads as more than one of "
                        f"{T.type_str(t, 200)}")
        if reads:
            return reads[0]
    return _any(m, j, where, d)                          # the contract says what's wrong with it


def machine_call(m, f, args):
    return m.call(f, args)


def _same(a, b):
    try:
        return equal(a, b)
    except Fault:
        return False


def _k(item):
    return item[0] if type(item[0]) is str else ""


def _key(k, where):
    if type(k) is not str:
        raise Fault("contract", f"{where}: a record key from the host is a string, got {type(k).__name__}")
    return well_formed(k)


def _legacy(j, key):
    return type(j) is dict and len(j) == 1 and key in j


def _heads(t):
    if t.ctor == "Union":
        out = set()
        for a in t.args:
            out |= _heads(a)
        return out
    return {t.ctor}


def _unambiguous(inner, outer, where):
    if _heads(inner) & set(_CLAIMS[outer]):
        raise Fault("arg", f"{where}: ambiguous: untagged JSON can't tell {outer}<{T.type_str(inner, 200)}>'s outer "
                    "variant from an inner one")


def _any(m, j, where, d):
    if d > HOST_DEPTH:
        raise Fault("limit", f"{where}: host data nested deeper than {HOST_DEPTH}")
    if _lisse_object(j):
        return j
    if isinstance(j, dict) and any(k in j for k in ENCODED):
        raise Fault("contract", f"{where}: the host sent an encoded value; reading encodings from a host is not "
                    "supported yet")
    if _legacy(j, "$unknown"):
        return Tagged("unknown", _any(m, j["$unknown"], where, d + 1))
    if _legacy(j, "$err"):
        return Tagged("err", _any(m, j["$err"], where, d + 1))
    tj = type(j)
    if tj is list:
        return [_any(m, x, f"{where}[{i}]", d + 1) for i, x in enumerate(j)]
    if tj is dict:
        return {_key(k, where): _any(m, x, f"{where}.{k}", d + 1) for k, x in sorted(j.items(), key=_k)}
    if j is None or j is True or j is False:
        return j
    if tj is str:
        return well_formed(j)
    if tj is int or tj is float:
        try:
            return norm(j)
        except Fault:
            raise Fault("contract", f"{where}: the host returned a number Lisse can't represent ({j!r})") from None
    raise Fault("contract", f"{where}: the host returned a Python {tj.__name__}, not Lisse data")


__all__ = ["Command", "INVOKE", "steps", "Invocation", "from_host", "to_host", "kind", "NOPAY"]
