"""Plans (spec/effects.md): host commands as functions that build plans, inspection, and the executor.

Purity is structural. A `Command` value holds only a name and its declared types, never the host's handler, and the
standard library has no way to run a plan, so evaluating Lisse code can't perform an effect. Only `execute` (called
by the embedder, see runtime.py) interprets a plan, and every invocation goes through the host it is given.

The executor is a loop over an explicit stack of plan frames, written as a generator that yields each invocation to
a driver and receives its result (or has the fault thrown in). The sync and async drivers (runtime.py) share it.
Continuations (`map`, `flat_map`) are pure Lisse functions, run by the machine one at a time: so a plan of any
depth, or any number of dependent steps, never grows Python's stack.

Given a Turn (the asynchronous driver's time slice), the executor also yields PAUSE when the slice is spent, in a
continuation (the machine pauses it: Machine.call_sliced) or between plan steps; the driver lets other work run, then
resumes it. Without one (the sync driver), nothing pauses.
"""

from time import monotonic

from .values import Fault, Tagged, NONE, Extension, Pure, Native, describe, norm, quote, well_formed, equal
from .machine import Call, TailCall, Paused, POLL_EVERY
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
    return Extension(("invoke", cmd.name, full))


INVOKE = Native("invoke", [("command", True), ("args", True), ("named", True)], _invoke_gen, True)


class Composite:
    """A provider's composite operation (spec/extension.md §4.2) as a value: a Lisse function `fn` (framed: what it
    gives runs as the composite's invocation) called the way an operation is, with one record. Fields bound by `@`
    (an interface's `of`, by interfaces.resolve) merge into the record it is given, as a command's do, so a
    composite implementing an interface receives `{of, ...args}` exactly as a native operation would. Called with
    one argument and nothing bound, it gets that argument as it is (a composite of any one value); with none, `{}`.
    `input` (a record type, or None) is checked against the record; `output` (or None) against the result of the
    Extension it returns."""
    KIND = "function"
    __slots__ = ("name", "fn", "input", "output")
    open_record = True              # `@` binds any field name (its input is a record, maybe undeclared)

    def __init__(self, name, fn, input_=None, output=None):
        self.name, self.fn, self.input, self.output = name, fn, input_, output

    def apply(self, machine, args, named):
        return TailCall(COMPOSITE_CALL, [self, list(args), named or {}])

    def params_of(self):
        if self.input is None or getattr(self.input, "ctor", None) != "Record":
            return []
        fields, opt, _ = self.input.args
        return [(k, k not in opt) for k in fields]

    def __repr__(self):
        return f"<composite {self.name}>"


def _composite_gen(c, args, named):
    if len(args) > 1:
        raise Fault("arity", f"{c.name} takes one record ({len(args)} arguments given)")
    if named:
        rec = args[0] if args else {}
        if type(rec) is not dict:
            raise Fault("type", f"{c.name} takes a record, got {describe(rec)}")
        for k in rec:
            if k in named:
                raise Fault("rebind", f"{quote(k)} is already bound")
        arg = dict(sorted({**named, **rec}.items()))
    else:
        arg = args[0] if args else {}
    if c.input is not None:
        arg = yield Call(T.CHECK, [arg, c.input, f"{c.name}: input"])
    if c.output is None:
        return TailCall(c.fn, [arg])
    plan = as_plan((yield Call(c.fn, [arg])))
    if type(plan) is not Extension:
        raise Fault("type", f"{c.name}: a composite gives an Extension, got {describe(plan)}")
    return Extension(("check", c.output, plan, f"{c.name}: output"))


COMPOSITE_CALL = Native("composite", [("composite", True), ("args", True), ("named", True)], _composite_gen, True)


# ---------------------------------------------------------------------------------------------------- inspection

def as_plan(v):
    """v, or the Extension it stands for when it is a Pure (a pure value whose context is decided where it runs)."""
    return Extension(("pure", v.value)) if type(v) is Pure else v


SEALED = frozenset({"std.frame", "extension.as_provider"})     # invocations effects reports without their arguments


@S.native("effects", "m")
def b_effects(plan):
    """{known: [{cmd, args}...], dynamic}: the invocations visible without running anything, in execution order;
    dynamic is true when a continuation may add more (a flat_map: what it does depends on a result)."""
    plan = as_plan(plan)
    if type(plan) is not Extension:
        raise Fault("type", f"effects: expected an Extension, got {describe(plan)}")
    known, dynamic = [], False
    work, n, seen = [plan], 0, set()
    while work:
        node = work.pop().node
        h = node[0]
        n += 1
        if n % S.TICK_EVERY == 0:
            yield Call(S._TICK, [])
        if h == "invoke" and node[1] in SEALED:
            # a composite's invocation: what it runs holds its provider's token, so it isn't shown (it would let a
            # program run the composite's grant-bearing plans outside it); it may do anything
            known.append({"cmd": node[1], "args": {}})
            dynamic = True
        elif h == "invoke":
            known.append({"cmd": node[1], "args": node[2]})
            if not dynamic:             # an operation given computations (async.spawn, ...) may run anything
                scan = [node[2]]
                while scan and not dynamic:
                    x = scan.pop()
                    t = type(x)
                    if t is Extension:
                        dynamic = True
                    elif (t is dict or t is list or t is Tagged) and id(x) not in seen:
                        seen.add(id(x))         # shared across the whole walk: each container once (linear)
                        n += 1
                        if n % S.TICK_EVERY == 0:
                            yield Call(S._TICK, [])
                        scan.extend(x.values() if t is dict else x if t is list
                                    else ([x.value] if x.has_value else []))
        elif h == "map" or h == "attempt" or h == "sudo":
            work.append(node[1])
        elif h == "restrict":
            work.append(node[2])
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
    """What the executor asks its driver to perform: one invocation (input already checked), in `state` (the
    restrictions and elevation scopes around it: see extension.py)."""
    __slots__ = ("name", "args", "state")

    def __init__(self, name, args, state=None):
        self.name, self.args, self.state = name, args, state


SLICE = 0.01        # seconds of pure work an asynchronous execution does before it lets other work run (Runtime.slice)


class Turn:
    """The time slice of one asynchronous driver (spec/embedding.md §5): pure work stops at the first check after
    `deadline` (time.monotonic()); the driver calls reset() whenever it has let the event loop run."""
    __slots__ = ("slice", "deadline")

    def __init__(self, slice_):
        self.slice = slice_
        self.reset()

    def reset(self):
        self.deadline = monotonic() + self.slice

    def spent(self):
        return monotonic() >= self.deadline


class _Pause:
    """What the executor yields when its turn's slice is spent: the driver sends back None once other work ran."""
    __slots__ = ()

    def __repr__(self):
        return "PAUSE"


PAUSE = _Pause()


def _call(machine, f, args, turn):
    """machine.call(f, args), pausing (yield PAUSE) whenever the turn's slice is spent."""
    if turn is None:
        return machine.call(f, args)
    r = machine.call_sliced(f, args, turn.deadline)
    while type(r) is Paused:
        try:
            yield PAUSE
        except BaseException:           # closed (cancelled) or a fault thrown in while paused: the run is abandoned
            r.close()
            raise
        r = machine.resume(r, turn.deadline)
    return r


class Approval:
    """What the executor asks its driver when it reaches sudo(m): may m run elevated? The driver sends back True or
    False (anything else is False)."""
    __slots__ = ("plan", "state")

    def __init__(self, plan, state):
        self.plan, self.state = plan, state


class State:
    """The part of the execution context a computation itself changes: restrictions (policies pushed by restrict,
    innermost last) and elevation scopes (pushed by approved sudos). Immutable: restrict and sudo make new ones."""
    __slots__ = ("restrictions", "scopes", "authority", "frames", "mode")

    def __init__(self, restrictions=(), scopes=(), authority=None, frames=(), mode="context"):
        # authority: the context deciding (None: the execution's); frames: the provenance, outermost first (dicts
        # {provider, operation, principal} and, for composites, a "token"); mode: "context" | "delegated" | "provider"
        # (spec/composition.md §4)
        self.restrictions, self.scopes = restrictions, scopes
        self.authority, self.frames, self.mode = authority, frames, mode

    def restrict(self, policy, mode=None):
        return State(self.restrictions + (policy,), self.scopes, self.authority, self.frames, mode or self.mode)

    def elevate(self, scope):
        return State(self.restrictions, self.scopes + (scope,), self.authority, self.frames, self.mode)

    def enter(self, frame):
        """The same authority, one invocation deeper in the provenance."""
        return State(self.restrictions, self.scopes, self.authority, self.frames + (frame,), self.mode)

    def elevated(self):
        """True when an approved elevation scope encloses this point and hasn't ended."""
        return any(sc.active for sc in self.scopes)


class Scope:
    """An approved elevation. Active from approval until its sudo's computation completes, fails or is cancelled;
    whatever holds it afterwards (a task, a handle, a continuation run later) sees it ended."""
    __slots__ = ("active", "principal")

    def __init__(self, principal=None):
        self.active, self.principal = True, principal

    def end(self):
        self.active = False


def steps(machine, plan, state=None, turn=None):
    """Run a plan: yields Invocation and Approval requests; the driver sends back each result (an invocation's
    already read and checked against the command's output type) or throws its fault in. Returns the plan's result.
    A failure stops the plan at once (no rollback, no later effect) unless an `attempt` node encloses it. Every
    elevation scope opened here ends when its sudo node is left, however it is left (a result, a fault, the driver
    closing this generator). Given a turn, it also yields PAUSE when the turn's slice is spent (see Turn)."""
    plan = as_plan(plan)
    if type(plan) is not Extension:
        raise Fault("type", f"execute: expected an Extension, got {describe(plan)}")
    stack = []          # frames: ("map", f) ("bind", f) ("attempt", state) ("check", T, label) ["all", plans, i, acc]
    #                             ("ctx", saved_state, scope|None)
    cur = state if state is not None else State()
    p, val, running = plan, None, True
    poll = machine.poll
    try:
        while True:
            try:
                while True:
                    machine.steps += 1      # plan steps and continuation steps share the machine's poll counter
                    if (poll is not None or turn is not None) and machine.steps % POLL_EVERY == 0:
                        if poll is not None:
                            poll()
                        if turn is not None and turn.spent():
                            yield PAUSE
                    if running:
                        node = p.node
                        h = node[0]
                        if h == "pure":
                            val, running = node[1], False
                        elif h == "invoke":
                            val = yield Invocation(node[1], node[2], cur)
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
                            stack.append(("attempt", cur))
                            p = node[1]
                        elif h == "check":
                            stack.append(("check", node[1], node[3]))
                            p = node[2]
                        elif h == "restrict":
                            stack.append(("ctx", cur, None))
                            cur = cur.restrict(node[1])
                            p = node[2]
                        elif h == "sudo":
                            ok = yield Approval(node[1], cur)
                            if ok is not True:
                                raise Fault("denied", "elevation (sudo) was not approved")
                            scope = Scope()
                            stack.append(("ctx", cur, scope))
                            cur = cur.elevate(scope)
                            p = node[1]
                        else:
                            raise Fault("internal", f"unknown plan node {h}")
                        continue
                    if not stack:
                        return val
                    fr = stack.pop()
                    h = fr[0]
                    if h == "map":
                        val = yield from _call(machine, fr[1], [val], turn)
                    elif h == "bind":
                        q = as_plan((yield from _call(machine, fr[1], [val], turn)))
                        if type(q) is not Extension:
                            raise Fault("context", f"an Extension continuation gave {describe(q)}, not an Extension")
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
                    elif h == "ctx":
                        cur = fr[1]
                        if fr[2] is not None:
                            fr[2].end()
                    else:
                        val = yield from _call(machine, T.CHECK, [val, fr[1], fr[2] + " (when the plan ran)"], turn)
            except Fault as fault:
                if fault.fatal:
                    raise
                while stack and stack[-1][0] != "attempt":
                    fr = stack.pop()
                    if fr[0] == "ctx" and fr[2] is not None:
                        fr[2].end()
                if not stack:
                    raise
                cur = stack.pop()[1]
                val, running = Tagged("err", fault.as_record()), False
    finally:
        for fr in stack:                # however the generator ends: no scope outlives it
            if fr[0] == "ctx" and fr[2] is not None:
                fr[2].end()


# ------------------------------------------------------------------------------------------- host boundary codec

HOST_DEPTH = 256        # a codec limit on host JSON nesting (fault `limit`), not a language limit
ENCODED = ("$tag", "$record", "$fn", "$builtin", "$cmd", "$partial", "$contract", "$extension", "$context", "$namespace",
           "$ref", "$handle", "$type", "$brand")
_CLAIMS = {"Known": ("Known",), "Option": ("Option", "Null"), "Result": ("Result",)}


def to_host(v, poll=None):
    """A copy of a value for the host (a command's arguments, a result handed to the embedder): records, lists,
    tagged values, references, branded values and plans are rebuilt, so host code mutating them can't change a Lisse
    value or a plan. Functions and type values are passed as they are (type values hold no mutable state; a function
    is opaque to the host). Each shared part is copied once (sharing is kept: linear in the value's size), iteratively,
    calling poll every POLL_EVERY parts."""
    from .host import RefValue
    memo, vals, n = {}, [], 0
    work = [(True, v)]
    while work:
        enter, x = work.pop()
        t = type(x)
        if enter:
            n += 1
            if poll is not None and n % POLL_EVERY == 0:
                poll()
            if t is RefValue:
                from .refs import to_host as _id_copy
                vals.append(RefValue(x.type, _id_copy(x.ref)))
                continue
            kids = _parts(x, t)
            if kids is None:
                vals.append(x)
            elif id(x) in memo:
                vals.append(memo[id(x)])
            else:
                work.append((False, x))
                work.extend((True, k) for k in reversed(kids))
            continue
        k = len(_parts(x, t))
        parts = vals[len(vals) - k:] if k else []
        del vals[len(vals) - k:]
        if t is dict:
            c = dict(zip(x.keys(), parts))
        elif t is list:
            c = parts
        elif t is Tagged:
            c = Tagged(x.tag, parts[0]) if parts else Tagged(x.tag)
        elif t is T.Branded:
            c = T.Branded(x.type, parts[0])
        elif t is Extension:
            c = Extension(tuple(parts))
        memo[id(x)] = c
        vals.append(c)
    return vals[0]


def _parts(x, t):
    if t is dict:
        return list(x.values())
    if t is list:
        return x
    if t is Tagged:
        return [x.value] if x.has_value else []
    if t is T.Branded:
        return [x.value]
    if t is Extension:
        return list(x.node)          # its name, data, sub-plans, lists of plans; functions and types pass through
    return None


def from_host(machine, j, t, where):
    """Host data -> a new Lisse value, read by the declared type t (Twig decision 2, spec §41): under Option<T> null
    is none, under Known<T> {"$unknown": r} is unknown(r), under Result<T, E> {"$err": e} is err(e); the outer
    wrapper is added (some, known, ok) otherwise. Plain JSON under Any stays plain (legacy forms are read). Nothing is
    invented: JSON that could mean two things is the fault `arg` ("ambiguous"). Data that isn't Lisse data is the
    fault `contract`. Tagged values and references a host returns are read (validated and copied) like JSON; no other
    object is accepted. The result shares nothing with the host's data and is checked by the caller."""
    r = _Reader(machine, where)
    try:
        return r.read(j, t, where, 0)
    except RecursionError:
        raise Fault("limit", f"{where}: host data nested too deeply for this host's stack") from None


class _Reader:
    def __init__(self, machine, where):
        self.m = machine
        self.memo = {}          # (id(container), id(type)) -> value | Fault | BUSY: shared types read once per datum
        self.forced = {}        # id(Lazy type) -> its type
        self.keep = []          # keeps forced types alive (their ids stay theirs)
        self.anymemo = {}       # id(container) -> value read under Any

    def force(self, t):
        ft = self.forced.get(id(t))
        if ft is None:
            ft = T.as_type(self.m.call(t.args[0], []))
            self.forced[id(t)] = ft
            self.keep.append(t)
        return ft

    def read(self, j, t, where, d):
        if d > HOST_DEPTH:
            raise Fault("limit", f"{where}: host data nested deeper than {HOST_DEPTH}")
        tj = type(j)
        if tj is not dict and tj is not list and tj is not Tagged:
            return self._read(j, t, where, d)
        key = (id(j), id(t))
        hit = self.memo.get(key)
        if hit is not None:
            if hit is _BUSY:
                raise Fault("type", f"{where}: a recursive type that makes no progress")
            if isinstance(hit, Fault):
                raise hit
            return hit[0]
        self.memo[key] = _BUSY
        try:
            v = self._read(j, t, where, d)
        except Fault as f:
            if f.fatal:
                raise
            self.memo[key] = f
            raise
        self.memo[key] = (v,)
        return v

    def _read(self, j, t, where, d):
        c = t.ctor
        if c == "Lazy":
            return self.read(j, self.force(t), where, d + 1)
        if type(j) is dict and any(k in j for k in ENCODED):
            raise Fault("contract", f"{where}: the host sent an encoded value "
                        f"({', '.join(k for k in j if k in ENCODED)}); reading encodings from a host isn't supported yet")
        if c == "Any":
            return self.any(j, where, d)
        if c == "Known":
            if _legacy(j, "$unknown"):
                self.unambiguous(t.args[0], "Known", where)
                return Tagged("unknown", self.any(j["$unknown"], where, d + 1))
            if type(j) is Tagged:
                return self.tagged(j, where, d)
            return Tagged("known", self.read(j, t.args[0], where, d + 1))
        if c == "Option":
            if j is None:
                self.unambiguous(t.args[0], "Option", where)
                return NONE
            if type(j) is Tagged:
                return self.tagged(j, where, d)
            return Tagged("some", self.read(j, t.args[0], where, d + 1))
        if c == "Result":
            if _legacy(j, "$err"):
                self.unambiguous(t.args[0], "Result", where)
                return Tagged("err", self.read(j["$err"], t.args[1], where + ".error", d + 1))
            if type(j) is Tagged:
                return self.tagged(j, where, d)
            return Tagged("ok", self.read(j, t.args[0], where, d + 1))
        if c == "List" and type(j) is list:
            return [self.read(x, t.args[0], f"{where}[{i}]", d + 1) for i, x in enumerate(j)]
        if c == "Tuple" and type(j) is list and len(j) == len(t.args):
            return [self.read(x, t.args[i], f"{where}[{i}]", d + 1) for i, x in enumerate(j)]
        if c == "Map" and type(j) is dict:
            return self.record(j, lambda k: t.args[0], where, d)
        if c == "Record" and type(j) is dict:
            fields = t.args[0]
            return self.record(j, lambda k: fields.get(k, T.ANY), where, d)
        if c == "Refine":
            return self.read(j, t.args[0], where, d + 1)
        if c == "Nominal":
            v = self.read(j, t.args[1], where, d + 1)
            try:                                 # the host declared it: branded once its representation checks
                return self.m.call(T.BRAND, [t, v])
            except Fault as f:
                if f.code == "contract":
                    raise Fault("contract", f"{where} (the host's fault): {f.message}") from None
                raise
        if c == "Ref" and type(j) is dict and set(j) == {"type", "ref"}:
            return _ref_from(j["type"], j["ref"], where)
        if c == "Union":
            reads = []
            for alt in t.args:
                try:
                    v = self.read(j, alt, where, d + 1)
                except Fault as f:
                    if f.fatal or f.code == "limit" or getattr(f, "ambiguous", False):
                        raise
                    continue
                if self.m.call(T.CONFORMS, [v, alt]) is True and not any(_same(v, w) for w in reads):
                    reads.append(v)
            if len(reads) > 1:
                raise _ambiguous(f"{where}: ambiguous: the host's data reads as more than one of "
                                 f"{T.type_str(t, 200)}")
            if reads:
                return reads[0]
        return self.any(j, where, d)                    # the contract says what's wrong with it

    def record(self, j, field_type, where, d):
        out = {}
        for k, x in sorted(j.items(), key=_k):
            key = _key(k, where)
            if key in out:
                raise Fault("contract", f"{where}: two keys from the host are the same string once made "
                            "well-formed (lone surrogates)")
            out[key] = self.read(x, field_type(k), f"{where}.{key}", d + 1)
        return out

    def tagged(self, j, where, d):
        """A Tagged value from a host that speaks Lisse values: validated and copied, its payload read under Any."""
        if type(j.tag) is not str or not j.tag:
            raise Fault("contract", f"{where}: a tagged value from the host needs a non-empty Str tag")
        if not j.has_value:
            return NONE if j.tag == "none" else Tagged(well_formed(j.tag))
        return Tagged(well_formed(j.tag), self.any(j.value, where + ".value", d + 1))

    def unambiguous(self, inner, outer, where):
        if self.heads(inner) & set(_CLAIMS[outer]):
            raise _ambiguous(f"{where}: ambiguous: untagged data can't tell {outer}<{T.type_str(inner, 200)}>'s "
                             "outer variant from an inner one")

    def heads(self, t):
        """The constructors a type may stand for, looking through unions, refinements, nominal types and Lazy."""
        out, work, seen = set(), [t], set()
        while work:
            x = work.pop()
            if id(x) in seen:
                continue
            seen.add(id(x))
            c = x.ctor
            if c == "Union":
                work.extend(x.args)
            elif c == "Refine":
                work.append(x.args[0])
            elif c == "Nominal":
                work.append(x.args[1])
            elif c == "Lazy":
                work.append(self.force(x))
            else:
                out.add(c)
        return out

    def any(self, j, where, d):
        """Host data under Any: plain JSON stays plain, legacy forms are read, tagged values and refs are validated
        and copied. Iterative (any depth up to HOST_DEPTH, whatever the embedder's stack); shared parts read once;
        cyclic data is the fault `contract`."""
        memo, active, vals = self.anymemo, set(), []
        work = [(True, j, where, d)]
        while work:
            enter, x, w, dd = work.pop()
            if not enter:
                kind_, n, extra = w
                parts = vals[len(vals) - n:] if n else []
                del vals[len(vals) - n:]
                if kind_ == "record":
                    v = dict(zip(extra, parts))
                elif kind_ == "list":
                    v = parts
                else:                                   # a tag: its name in extra
                    v = Tagged(extra, parts[0]) if n else (NONE if extra == "none" else Tagged(extra))
                memo[id(x)] = v
                active.discard(id(x))
                vals.append(v)
                continue
            if dd > HOST_DEPTH:
                raise Fault("limit", f"{w}: host data nested deeper than {HOST_DEPTH}")
            tx = type(x)
            if tx is dict or tx is list or tx is Tagged:
                if id(x) in memo:
                    vals.append(memo[id(x)])
                    continue
                if id(x) in active:
                    raise Fault("contract", f"{w}: the host returned cyclic data")
                active.add(id(x))
                if tx is Tagged:
                    if type(x.tag) is not str or not x.tag:
                        raise Fault("contract", f"{w}: a tagged value from the host needs a non-empty Str tag")
                    kids = [(x.value, w + ".value")] if x.has_value else []
                    node = ("tag", len(kids), well_formed(x.tag))
                elif tx is list:
                    kids = [(y, f"{w}[{i}]") for i, y in enumerate(x)]
                    node = ("list", len(kids), None)
                elif any_encoded(x):
                    raise Fault("contract", f"{w}: the host sent an encoded value; reading encodings from a host "
                                "isn't supported yet")
                elif _legacy(x, "$unknown") or _legacy(x, "$err"):
                    k = next(iter(x))
                    kids = [(x[k], w)]
                    node = ("tag", 1, "unknown" if k == "$unknown" else "err")
                else:
                    keys = []
                    for k, y in sorted(x.items(), key=_k):
                        keys.append(_key(k, w))
                    if len(set(keys)) != len(keys):
                        raise Fault("contract", f"{w}: two keys from the host are the same string once made "
                                    "well-formed (lone surrogates)")
                    kids = [(y, f"{w}.{key}") for (k, y), key in zip(sorted(x.items(), key=_k), keys)]
                    node = ("record", len(kids), keys)
                work.append((False, x, node, dd))
                work.extend((True, y, yw, dd + 1) for y, yw in reversed(kids))
                continue
            vals.append(self.scalar(x, w))
        return vals[0]

    def scalar(self, j, where):
        tj = type(j)
        if j is None or j is True or j is False:
            return j
        if tj is str:
            return well_formed(j)
        if tj is int or tj is float:
            try:
                return norm(j)
            except Fault:
                raise Fault("contract", f"{where}: the host returned a number Lisse can't represent ({j!r})") from None
        from .host import RefValue
        if tj is RefValue:
            return _ref_from(j.type, j.ref, where)
        raise Fault("contract", f"{where}: the host returned a Python {tj.__name__}, not Lisse data")


def any_encoded(j):
    return any(k in j for k in ENCODED)


def _ambiguous(msg):
    f = Fault("arg", msg)
    f.ambiguous = True               # told apart by this mark, never by the message (which holds host-chosen names)
    return f


_BUSY = object()


def _ref_from(type_, ref, where):
    from .host import RefValue
    from .refs import from_host as _id_from_host
    if type(type_) is not str or not type_:
        raise Fault("contract", f"{where}: a reference from the host is {{type: non-empty Str, ref: reference data}}")
    return RefValue(well_formed(type_), _id_from_host(ref, where))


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


__all__ = ["Command", "INVOKE", "steps", "Invocation", "Approval", "State", "Scope", "from_host", "to_host"]
