"""Composition (spec/composition.md): the handle table (§2), nested invocations from providers (§3), authority modes
and grants (§4), and the standard operations of the `resource` and `handle` modules. Mixed into Hosting.

Everything here is trusted host code. A provider reaches it through its EffectContext (in process) or the protocol's
callbacks (lisse/sdk.py); Lisse code through the standard modules' `native` records."""

import asyncio
import copy
import fnmatch
import inspect

from .values import Fault, Tagged, NONE, Extension, describe, well_formed, norm
from . import types as T
from . import refs as R
from .plans import Invocation, State, as_plan, steps, to_host
from .extension import (Context, Execution, Operation, StreamHandle, Watch, Promise, Handle, Bytes, END, _then)
from .hosting import (_std, STD_OPS, HANDLE_TYPE, refusal, _iface_id, _op_read, _op_write, _op_close, _op_pipe,
                      _op_snapshot, _op_next, _op_discover, _State)


def _principal(ctx):
    return ctx.principal if isinstance(ctx, Context) else (ctx if type(ctx) is str else None)


# --------------------------------------------------------------------------------------------- the handle table

class Entry:
    """A handle the host tracks: a provider's runtime resource or an exported live handle. Lifetime, ownership and
    access are independent (spec/composition.md §2)."""
    __slots__ = ("kind", "ref", "obj", "provider", "owner", "owner_principal", "lifetime", "shared", "released")

    def __init__(self, kind, ref, obj, provider, owner, lifetime):
        self.kind, self.ref, self.obj, self.provider = kind, ref, obj, provider
        self.owner, self.owner_principal = owner, _principal(owner)
        self.lifetime, self.shared, self.released = lifetime, set(), False

    def accessible(self, ctx):
        if self.released:
            return False
        self._claim(ctx)
        if self.owner is not None and ctx is self.owner:
            return True
        p = _principal(ctx)
        return p is not None and p in self.shared

    def _claim(self, ctx):
        """A transferred handle is owned by the first context of the new owner to use it (C3)."""
        if self.owner is None and isinstance(ctx, Context) and not ctx.closed and ctx.principal == self.owner_principal:
            self.owner = ctx
            if self.lifetime[0] == "context" and self.lifetime[1] is None:
                self.lifetime = ("context", ctx)

    def is_owner(self, ctx):
        if self.released:
            return False
        self._claim(ctx)
        return self.owner is not None and self.owner is ctx

    def info(self):
        return {"kind": self.kind, "lifetime": self.lifetime[0], "owner": self.owner_principal or "",
                "shared": sorted(self.shared)}


class HandleTable:
    """The runtime's handles, shared by its executions (which may run on several threads): every change and every
    walk is under its lock, so an execution ending on one thread never sees the table change size under it."""

    def __init__(self):
        import threading
        self.entries, self.seq = {}, 0
        self.lock = threading.Lock()

    @staticmethod
    def _key(ref):
        return (ref.type, R.key(ref.ref))

    def next_id(self):
        """A fresh number for an exported handle (unique even when two threads export at once)."""
        with self.lock:
            self.seq += 1
            return self.seq

    def get(self, ref):
        e = self.entries.get(self._key(ref))
        return None if e is None or e.released else e

    def add(self, e):
        with self.lock:
            self.entries[self._key(e.ref)] = e
        return e

    def take(self, pred):
        """Remove and give the entries pred(entry) holds for."""
        with self.lock:
            out = [e for e in self.entries.values() if pred(e)]
            for e in out:
                self.entries.pop(self._key(e.ref), None)
        return out

    def ending(self, lifetime):
        """Remove and give the entries whose lifetime is `lifetime` (kind, owner object, compared by identity)."""
        return self.take(lambda e: e.lifetime[0] == lifetime[0] and e.lifetime[1] is lifetime[1])

    def remove(self, e):
        with self.lock:
            self.entries.pop(self._key(e.ref), None)


# --------------------------------------------------------------------------------------------- host data <-> Lisse

def _host_in(x, ex, depth=0):
    """A provider's argument (host data, possibly holding live handles it was given) as a Lisse value."""
    from .host import RefValue
    if depth > 256:
        raise Fault("limit", "an argument nests too deeply")
    t = type(x)
    if x is None or t is bool:
        return x
    if t is str:
        return well_formed(x)
    if t is int or t is float:
        return norm(x)
    if t is list or t is tuple:
        return [_host_in(y, ex, depth + 1) for y in x]
    if t is dict:
        return {well_formed(k): _host_in(v, ex, depth + 1) for k, v in x.items()}
    if t is bytes or t is bytearray:
        return Bytes(x)
    if t is Bytes:
        return x
    if t is RefValue:
        return RefValue(x.type, R.from_host(x.ref, "a reference"))
    if t is Tagged:
        return Tagged(x.tag, _host_in(x.value, ex, depth + 1)) if x.has_value else x
    if isinstance(x, Handle):
        if not ex.sees(x):
            raise Fault("closed", "a live handle of another execution")
        if isinstance(x, StreamHandle):
            from .hosting import std_env
            return ex.rt.machine.call(std_env()["stream"]["reader_of" if x.direction == "reader" else "writer_of"],
                                      [x])
        return x
    raise Fault("type", f"a provider passed a Python {t.__name__}, not Lisse data")


def _out_host(v):
    """A Lisse value for a provider: a stream dictionary is its handle; the rest is a host copy."""
    if type(v) is dict and isinstance(v.get("handle"), StreamHandle):
        return v["handle"]
    if type(v) is list:
        return [_out_host(x) for x in v]
    if type(v) is dict:
        return {k: _out_host(x) for k, x in v.items()}
    if isinstance(v, (Bytes, Handle)):
        return v
    return to_host(v)


# --------------------------------------------------------------------------------------------- the mixin

class Composition:

    # administration ---------------------------------------------------------------------------------------------
    def grant(self, provider_id, operation, policy):
        """Give a provider operation authority of its own (spec/composition.md §4.1): used only by invocations that
        operation makes with authority "provider", decided by `policy` alone (Lisse source, function or callable)."""
        if isinstance(policy, str):
            policy = self.run(policy)
        with self._admin:
            if provider_id not in self.providers:
                raise ValueError(f"no provider {provider_id!r}")
            p = self.providers[provider_id]
            if operation not in p.effects and operation not in getattr(p, "composites", {}):
                raise ValueError(f"{provider_id} has no operation {operation!r}")
            ctx = Context(self, f"provider:{provider_id}", policy)
            ctx.grant = (provider_id, operation)
            old = self.grants.get((provider_id, operation))
            if old is not None:
                old.set_policy(_deny_all)
            self.grants[(provider_id, operation)] = ctx
            return ctx

    def revoke(self, provider_id, operation):
        """Withdraw a grant: from the next decision, also for invocations in flight and handles obtained with it."""
        with self._admin:
            ctx = self.grants.pop((provider_id, operation), None)
        if ctx is not None:
            ctx.set_policy(_deny_all)

    def _close_context(self, ctx):
        for e in self.table.ending(("context", ctx)):
            for r in self._release_entry(e):
                if hasattr(r, "close"):
                    r.close()

    # the handle table -------------------------------------------------------------------------------------------
    def _runtime_types(self, provider_id):
        return {t for t, i in self.rinfo.items() if i.get("runtime") and i.get("provider") == provider_id}

    def _adopt(self, provider_id, v, ex, state):
        """Record the runtime resources of provider_id a result holds (made now: owned by the deciding context,
        for this execution)."""
        types = self._runtime_types(provider_id)
        if not types:
            return
        from .host import RefValue
        owner = self._authority(ex, state)
        work = [v]
        while work:
            x = work.pop()
            t = type(x)
            if t is list:
                work.extend(x)
            elif t is dict:
                work.extend(x.values())
            elif t is Tagged and x.has_value:
                work.append(x.value)
            elif t is RefValue:
                if x.type in types and self.table.get(x) is None:
                    self.table.add(Entry("resource", x, None, provider_id, owner, ("execution", ex)))
                work.extend(R.nested(x.ref))

    def _release_entry(self, e, tables=None):
        """End a handle: a runtime resource's provider is told; a live handle is closed (a writer aborted).
        Gives awaitables of asynchronous releases. tables: the tables to read the resource type's release and names
        from (unregister gives the ones its provider was registered with; default: the current ones)."""
        e.released = True
        out = []
        try:
            if e.kind == "resource":
                t = self._t if tables is None else tables
                info = t.rinfo.get(e.ref.type, {})
                f, pid = info.get("release"), info.get("provider")
                r = f(t.names.to_local(pid, R.to_host(e.ref.ref)) if type(e.ref.ref) is not str else e.ref.ref) \
                    if f is not None else None
            else:
                h = e.obj
                r = None
                if isinstance(h, StreamHandle) and not h.closed:
                    h.closed = True
                    r = (getattr(h.end, "abort", None) or (lambda: None))() if h.direction == "writer" \
                        else h.end.close()
                elif isinstance(h, Watch) and not h.closed:
                    h.release()
                    h.closed = True
                elif isinstance(h, _State):
                    h.closed = True
            if inspect.isawaitable(r):
                out.append(r)
        except Exception:
            pass
        return out

    # authority ----------------------------------------------------------------------------------------------------
    def _nested_state(self, ectx, authority, enter=True):
        st = ectx._state if ectx._state is not None else State()
        frame = {"provider": ectx._op.provider, "operation": ectx._op.name, "principal": ectx.principal}
        if authority is None or authority == "caller":
            return st.enter(frame) if enter else st
        frames = st.frames + ((frame,) if enter else ())
        if authority == "provider":
            g = self.grants.get((ectx._op.provider, ectx._op.local))
            if g is None:
                raise Fault("denied", f"{ectx._op.name} has no authority of its own (the administrator grants it "
                            "with runtime.grant)")
            return State((), (), g, frames, "provider")
        if type(authority) is dict and set(authority) == {"restrict"}:
            pol = self._grant_policy(authority["restrict"])
            base = st.enter(frame) if enter else st
            return base.restrict(pol, "delegated")
        raise Fault("arg", "authority is \"caller\", \"provider\" or {\"restrict\": {actions?, resources?, under?}}")

    def _grant_policy(self, g):
        """A restriction stated as data (spec/composition.md §4.1): a Python policy."""
        from .host import RefValue
        if type(g) is not dict or not set(g) <= {"actions", "resources", "under"}:
            raise Fault("arg", "a restriction is {actions?: [glob], resources?: [Ref], under?: [Ref]}")
        actions = g.get("actions")
        if actions is not None and not (type(actions) is list and all(type(a) is str for a in actions)):
            raise Fault("arg", "a restriction's actions are a list of globs")

        def refs(k):
            v = g.get(k)
            if v is None:
                return None
            if type(v) is not list or not all(isinstance(r, RefValue) for r in v):
                raise Fault("arg", f"a restriction's {k} is a list of references")
            out = set()
            for r in v:
                try:
                    c = self._canonical(r)
                except Fault:
                    continue            # a reference that isn't valid allows nothing
                out.add((c.type, R.key(c.ref)))
            return out
        resources, under = refs("resources"), refs("under")

        def policy(request):
            if actions is not None and not any(fnmatch.fnmatchcase(request["action"], a) for a in actions):
                return "deny"
            for r, chain in zip(request["resources"], request["locations"]):
                if resources is not None and (r.type, R.key(r.ref)) not in resources:
                    return "deny"
                if under is not None and not any((c.type, R.key(c.ref)) in under for c in chain):
                    return "deny"
            if (resources is not None or under is not None) and not request["resources"]:
                return "deny"
            return "allow"
        return policy

    # nested calls -------------------------------------------------------------------------------------------------
    def _ctx_allows(self, ectx, action, ref, args, via, authority):
        from .host import RefValue
        ex, op = ectx._exec, ectx._op
        t = self._t                     # one registration's tables throughout
        try:
            if not isinstance(ref, RefValue):
                ref = RefValue(ref[0], R.from_host(ref[1], "a reference"))
            ref = t.names.from_local(op.provider, ref)       # its own short names: its own types
            st = self._nested_state(ectx, authority, enter=False)
            own = t.rtypes.get(ref.type, (None,))[0] == op.provider and not R.nested(ref.ref)
            if own and ref.type not in t.rtypes:
                return False
            ref = ref if own else self._canonical(ref)
            self._usable(ref, self._authority(ex, st))
            vias = []
            for v in via or ():
                v = t.names.from_local(op.provider, v if isinstance(v, RefValue) else RefValue(v[0], v[1]))
                mine = t.rtypes.get(v.type, (None,))[0] == op.provider and not R.nested(v.ref)
                vias.append(v if mine else self._canonical(v))     # its own references as it gives them (E7)
        except Fault as f:
            if f.fatal:
                raise
            return False
        d = self._decide(ex, st, op, args if args is not None else {}, [ref], action, secondary=bool(via), via=vias)
        return d == "allow"

    def _run_ext(self, ex, m, st):
        m = as_plan(m)
        if type(m) is not Extension:
            raise Fault("type", f"expected an Extension, got {describe(m)}")
        if ex.is_async:
            return self._drive_async(steps(self.machine, m, st), ex)
        return self._drive_sync(steps(self.machine, m, st), ex)

    def _nested_invoke(self, ectx, name, args, authority):
        ex = ectx._exec
        if ex.done:
            raise Fault("cancelled", "the execution has ended")
        if type(name) is not str:
            raise Fault("type", "an operation is named by its full name (\"ns.op\")")
        st = self._nested_state(ectx, authority)
        ex.rt = self
        t = self._t
        vals = _host_in(t.names.from_local(ectx._op.provider, args), ex)
        op = t.ops.get(name)
        if op is not None and op.command is None:            # a composite: a Lisse function of one argument
            ns, local = name.rsplit(".", 1)
            fn = t.env[ns][local]           # given the record, as a native operation is (spec/extension.md §4.2)
            r = self._run_ext(ex, t.machine.call(fn, [vals]), st)
        else:
            if name in STD_OPS or op is None:
                raise Fault("no_command", f"this host has no provider operation {name}")
            r = self._request(Invocation(name, vals, st), ex)
        return _then(r, lambda v: t.names.to_local(ectx._op.provider, _out_host(v)))

    def _nested_resolve(self, ectx, interface, ref):
        from .host import RefValue
        iface = _iface_id(interface)
        if not isinstance(ref, RefValue):
            raise Fault("type", f"resolve: expected a Ref, got {describe(ref)}")
        t = self._t
        found = t.registry.find(iface, t.names.resolve(t.names.from_local(ectx._op.provider, ref).type)
                                or ref.type)
        if found is None:
            raise Fault("no_implementation", f"nothing implements {iface} for {ref.type}")
        out = {}
        for k, opname in sorted(found[1].items()):
            op = t.ops[opname]
            bind = {"of": ref} if op.command is None else ({op.targets[0]: ref} if op.targets else {})
            out[k] = {"operation": opname, "bind": bind}
        return out

    def _nested_discover(self, ectx, interface, args):
        ex = ectx._exec
        ex.rt = self
        st = ectx._state.enter({"provider": ectx._op.provider, "operation": ectx._op.name,
                                "principal": ectx.principal}) if ectx._state is not None else State()
        r = _op_discover(self, ex, st, {"interface": interface,
                                        "args": _host_in(self.names.from_local(ectx._op.provider, args), ex)})
        by_handler = {id(o.handler): n for n, o in self.ops.items() if o.command is None}

        def names(ds):
            return [{k: (v.name if hasattr(v, "field_types") else by_handler.get(id(v), "")) for k, v in d.items()}
                    for d in ds]
        return _then(r, names)

    def _nested_std(self, ectx, name, args):
        ex = ectx._exec
        ex.rt = self
        st = ectx._state.enter({"provider": ectx._op.provider, "operation": ectx._op.name,
                                "principal": ectx.principal}) if ectx._state is not None else State()
        std = STD_OPS[name]
        pid = ectx._op.provider
        a = self.machine.call(T.CHECK, [_host_in(self.names.from_local(pid, args), ex), std.command.input,
                                        f"{name}: input"])
        return _then(std.handler(self, ex, st, a), lambda v: self.names.to_local(pid, _out_host(v)))

    def _stream_of(self, ex, h):
        if type(h) is dict and isinstance(h.get("handle"), StreamHandle):
            h = h["handle"]
        if not isinstance(h, StreamHandle) or not ex.sees(h):
            raise Fault("closed", "not a stream of this execution")
        return h

    def _nested_stream(self, ectx, method, h, other=None):
        ex = ectx._exec
        h = self._stream_of(ex, h)
        st = ectx._state
        if method == "read":
            def item(o):
                if o is NONE:
                    return END
                return o.value if isinstance(o.value, Bytes) else self.names.to_local(ectx._op.provider,
                                                                                         _out_host(o.value))
            return _then(_op_read(self, ex, st, {"stream": h}), item)
        if method == "write":
            ex.rt = self
            return _op_write(self, ex, st, {"stream": h,
                                            "item": _host_in(self.names.from_local(ectx._op.provider, other), ex)})
        if method == "close":
            return _op_close(self, ex, st, {"stream": h})
        if method == "abort":
            if h.closed:
                return None
            h.closed = True
            f = getattr(h.end, "abort", None) if h.direction == "writer" else h.end.close
            return f() if f is not None else None
        if method == "pipe":
            return _op_pipe(self, ex, st, {"source": h, "sink": self._stream_of(ex, other)})
        raise Fault("arg", f"no stream method {method}")

    def _nested_watch(self, ectx, w, after):
        ex = ectx._exec
        if not isinstance(w, Watch) or not ex.sees(w):
            raise Fault("closed", "not a watch of this execution")
        out = lambda v: self.names.to_local(ectx._op.provider, _out_host(v))     # noqa: E731
        if after is None:
            return out(_op_snapshot(self, ex, ectx._state, {"watch": w}))
        return _then(_op_next(self, ex, ectx._state, {"watch": w, "after": after}), out)

    # composites and provider authority in Lisse ---------------------------------------------------------------
    def _composite(self, src, provider_id, local, full, t):
        """A composite operation's function: its source is evaluated with an `extension.as_provider` bound to a token
        only the host holds (so only the composite's own code reaches its grant, lexically: a callback the caller
        gives it was made outside and never does), and wrapped so what it gives runs one invocation deeper in the
        provenance."""
        from .hosting import std_env
        tok = _FrameToken(provider_id, local, full)
        ext = std_env()["extension"]
        mine = dict(t.env["extension"])
        mine["as_provider"] = t.machine.call(ext["_as_provider_of"], [tok, STD_OPS["extension.as_provider"].command])
        values = {"extension": mine}
        fn = self._evaluate_in(t, self.parse(src) if isinstance(src, str) else src, values)
        return t.machine.call(ext["_framed"], [fn, tok, STD_OPS["std.frame"].command])

    def _implements(self, rtype, iface):
        info = self.rinfo.get(rtype)
        return (iface, rtype) in self.registry.impls or (info is not None and iface in info.get("interfaces", ()))

    def _value_g(self, ex, g):
        """A generator of _canon_g's kind run now, or (under execute_async) as a coroutine."""
        if ex.is_async:
            return self._adrive_g(g)
        return self._drive_g(g)


FRAME_DEPTH_MAX = 64        # composite operations running inside one another (each holds the host's stack)


class _FrameToken(Handle):
    DESCRIBE = "Frame"

    def __init__(self, provider, local, full):
        self.provider, self.local, self.full = provider, local, full


def _deny_all(request):
    return "deny"


# --------------------------------------------------------------------------------------------- standard operations

@_std("std.frame", "{token: Any, computation: Any}")
def _op_frame(rt, ex, st, a):
    tok = a["token"]
    if not isinstance(tok, _FrameToken):
        raise Fault("type", "a frame needs the host's token")
    if st is not None and len(st.frames) >= FRAME_DEPTH_MAX:
        raise Fault("limit", f"{tok.full}: composite operations nested more than {FRAME_DEPTH_MAX} deep")
    ctx = rt._authority(ex, st)
    if st is not None and st.restrictions and (tok.provider, tok.local) in rt.grants:
        # a composite with a grant of its own may act outside the restrictions around it (extension.as_provider
        # drops them: authorities never merge), so they decide its entry, as an operation (its declared readonly
        # and action); without a grant every invocation it makes is decided under them anyway
        op = rt._t.ops.get(tok.full)
        if op is None or rt._decide(ex, st, op, {}, [], restrictions_only=True) != "allow":
            raise Fault("denied", f"{tok.full} is denied by a restriction around it (it has authority of its own)")
    frame = {"provider": tok.provider, "operation": tok.full, "principal": _principal(ctx), "token": tok}
    return rt._run_ext(ex, a["computation"], (st or State()).enter(frame))


@_std("extension.as_provider", "{computation: Any, token: Any}")
def _op_as_provider(rt, ex, st, a):
    tok = a["token"]
    if not isinstance(tok, _FrameToken):
        raise Fault("denied", "extension.as_provider: only a provider's composite operation has authority of its own")
    if st is None or not any(f.get("token") is tok for f in st.frames):
        raise Fault("denied", f"extension.as_provider: {tok.full}'s authority is used only while it runs")
    g = rt.grants.get((tok.provider, tok.local))
    if g is None:
        raise Fault("denied", f"{tok.full} has no authority of its own (the administrator grants it with "
                    "runtime.grant)")
    return rt._run_ext(ex, a["computation"], State((), (), g, st.frames, "provider"))


def _ref_arg(v, what):
    from .host import RefValue
    if not isinstance(v, RefValue):
        raise Fault("type", f"{what}: expected a Ref, got {describe(v)}")
    return v


def _std_located(rt, ex, ref, then):
    def g():
        c, chain = yield from rt._locate_g(ref)
        rt._usable(c, rt._authority(ex, None))
        return then(c, chain)
    return rt._value_g(ex, g())


@_std("resource.parent", "{ref: Any}")
def _op_parent(rt, ex, st, a):
    return _std_located(rt, ex, _ref_arg(a["ref"], "resource.parent"),
                        lambda c, chain: Tagged("some", chain[1]) if len(chain) > 1 else NONE)


@_std("resource.ancestors", "{ref: Any}")
def _op_ancestors(rt, ex, st, a):
    return _std_located(rt, ex, _ref_arg(a["ref"], "resource.ancestors"), lambda c, chain: list(chain[1:]))


@_std("resource.within", "{ref: Any, root: Any}")
def _op_within(rt, ex, st, a):
    ref, root = _ref_arg(a["ref"], "resource.within"), _ref_arg(a["root"], "resource.within")

    def g():
        c, chain = yield from rt._locate_g(ref)
        r = yield from rt._canon_g(root)
        k = (r.type, R.key(r.ref))
        return any((x.type, R.key(x.ref)) == k for x in chain)
    return rt._value_g(ex, g())


def _conversions_for(rt, c):
    return sorted(to for to, cands in rt.conv.items()
                  if any(src == c.type or rt._implements(c.type, src) for _, src in cands))


@_std("resource.convert", "{ref: Any, to: Str}")
def _op_convert(rt, ex, st, a):
    from .host import RefValue
    ref, to = _ref_arg(a["ref"], "resource.convert"), rt._tname(a["to"])

    def g():
        c = yield from rt._canon_g(ref)
        cands = [(pid, src) for pid, src in rt.conv.get(to, ()) if src == c.type or rt._implements(c.type, src)]
        if len(cands) > 1:
            want = next((w for t in rt.names.spellings(to) for w in [rt.registry.preferred("convert:" + t, c.type)]
                         if w is not None), None)
            cands = [x for x in cands if x[0] == want]
            if len(cands) != 1:
                raise Fault("ambiguous", f"several conversions of {c.type} to {to} and no preference")
        if not cands:
            raise Fault("no_implementation", f"nothing converts {c.type} to {to}")
        return (yield from rt._canon_g(RefValue(to, {"of": c})))
    return rt._value_g(ex, g())


@_std("resource.conversions", "{ref: Any}")
def _op_conversions(rt, ex, st, a):
    ref = _ref_arg(a["ref"], "resource.conversions")

    def g():
        c = yield from rt._canon_g(ref)
        return _conversions_for(rt, c)
    return rt._value_g(ex, g())


# handles --------------------------------------------------------------------------------------------------------

def _handle_op(rt, ex, st, name, action, ref, args, owner_only=True):
    """A decided standard operation on a handle: the entry, after the owner/access rule and the policy."""
    ctx = rt._authority(ex, st)
    op = Operation(name, "std", action, ("ref",), False, None, None)
    ref = type(ref)(rt._tname(ref.type), ref.ref)          # a qualified spelling names the same handle
    e = rt.table.get(ref) if ref.type in rt.rinfo and rt.rinfo[ref.type].get("runtime") else None
    if e is None or not (e.is_owner(ctx) if owner_only else e.accessible(ctx)):
        raise Fault("denied", refusal(op, "deny"))
    rt._check(ex, st, op, dict(args, ref=ref), [e.ref])
    return e, ctx


@_std("handle.promote", "{ref: Any, lifetime: Str}")
def _op_promote(rt, ex, st, a):
    ref = _ref_arg(a["ref"], "handle.promote")
    if a["lifetime"] != "context":
        raise Fault("arg", "handle.promote: the lifetime is \"context\"")
    e, ctx = _handle_op(rt, ex, st, "handle.promote", "handle.promote", ref, {"lifetime": a["lifetime"]})
    if not isinstance(ctx, Context):
        raise Fault("unsupported", "handle.promote: the execution has no context")
    rt.table.remove(e)
    e.lifetime = ("context", ctx)
    rt.table.add(e)
    if e.kind == "live":
        e.obj.promoted = True
    return None


@_std("handle.share", "{ref: Any, principal: Str}")
def _op_share(rt, ex, st, a):
    e, _ = _handle_op(rt, ex, st, "handle.share", "handle.share", _ref_arg(a["ref"], "handle.share"),
                      {"principal": a["principal"]})
    e.shared.add(a["principal"])
    return None


@_std("handle.unshare", "{ref: Any, principal: Str}")
def _op_unshare(rt, ex, st, a):
    e, _ = _handle_op(rt, ex, st, "handle.unshare", "handle.share", _ref_arg(a["ref"], "handle.unshare"),
                      {"principal": a["principal"]})
    e.shared.discard(a["principal"])
    return None


@_std("handle.transfer", "{ref: Any, principal: Str}")
def _op_transfer(rt, ex, st, a):
    e, ctx = _handle_op(rt, ex, st, "handle.transfer", "handle.transfer", _ref_arg(a["ref"], "handle.transfer"),
                        {"principal": a["principal"]})
    rt.table.remove(e)
    e.owner, e.owner_principal = None, a["principal"]
    e.shared.discard(a["principal"])
    e.lifetime = ("context", None)          # the receiving principal's context that claims it (C3)
    if e.kind == "live":
        e.obj = _moved(e.obj)
    rt.table.add(e)
    return None


def _moved(h):
    """A transferred live handle: the new owner's object over the same stream end, cell or state; the old owner's
    object is closed (without ending what it held), so the old owner loses it, as with a resource handle."""
    new = copy.copy(h)
    new.promoted = True                     # its lifetime is the new owner's context's
    h.promoted, h.closed = True, True       # never closed, released or aborted by its old execution's end
    return new


@_std("handle.release", "{ref: Any}")
def _op_hrelease(rt, ex, st, a):
    e, _ = _handle_op(rt, ex, st, "handle.release", "handle.release", _ref_arg(a["ref"], "handle.release"), {})
    rt.table.remove(e)
    waits = rt._release_entry(e)
    if waits and ex.is_async:
        async def fin():
            for w in waits:
                try:
                    await w
                except Exception:
                    pass
        return fin()
    for w in waits:
        if hasattr(w, "close"):
            w.close()
    return None


@_std("handle.info", "{ref: Any}")
def _op_hinfo(rt, ex, st, a):
    e, _ = _handle_op(rt, ex, st, "handle.info", "handle.read", _ref_arg(a["ref"], "handle.info"), {},
                      owner_only=False)
    return e.info()


@_std("handle.export", "{handle: Any}")
def _op_export(rt, ex, st, a):
    from .host import RefValue
    h = a["handle"]
    if type(h) is dict and isinstance(h.get("handle"), StreamHandle):
        h = h["handle"]
    if isinstance(h, Promise):
        raise Fault("unsupported", "handle.export: a promise belongs to its execution")
    if not isinstance(h, (StreamHandle, Watch, _State)) or not ex.sees(h):
        raise Fault("type", f"handle.export: expected a live handle of this execution, got {describe(h)}")
    if getattr(h, "closed", False):
        raise Fault("closed", "handle.export: the handle is closed")
    ctx = rt._authority(ex, st)
    ref = RefValue(HANDLE_TYPE, rt.table.next_id())
    op = Operation("handle.export", "std", "handle.export", ("ref",), False, None, None)
    rt._check(ex, st, op, {"ref": ref}, [ref])
    rt.table.add(Entry("live", ref, h, None, ctx, ("execution", ex)))
    return ref


@_std("handle.import", "{ref: Any}")
def _op_import(rt, ex, st, a):
    from .hosting import std_env
    e, _ = _handle_op(rt, ex, st, "handle.import", "handle.import", _ref_arg(a["ref"], "handle.import"), {},
                      owner_only=False)
    if e.kind != "live":
        raise Fault("type", "handle.import: not a live handle (use the resource's operations)")
    h = e.obj
    if getattr(h, "closed", False):
        raise Fault("closed", "handle.import: the handle is closed")
    if not ex.sees(h):
        ex.imported.append(h)
    if isinstance(h, StreamHandle):
        return rt.machine.call(std_env()["stream"]["reader_of" if h.direction == "reader" else "writer_of"], [h])
    return h


__all__ = ["Composition", "HandleTable", "Entry"]
