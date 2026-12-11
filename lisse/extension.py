"""The extension standard library's trusted side (spec/extension.md): execution contexts and policies, providers and
their operations (the Python SDK), interface registration, live handles (promises, watches, streams) and the
standard operations the runtime performs itself.

Trust: everything here is administrative or provider code (trusted). Lisse code reaches it only through Extension
values that a host executes, and every protected invocation is decided here, against the context the host gave
`execute`, never against anything a computation carries (a computation carries at most restrictions, which can only
remove authority, and requests for elevation, which the host's `approve` hook grants or refuses).
"""

import asyncio
import contextvars
import inspect
import itertools

from .values import Fault, Tagged, NONE, Extension, Partial, Native, describe, quote, well_formed
from . import types as T


# ----------------------------------------------------------------------------------------------------- decisions

ALLOW, ASK, DENY = Tagged("allow"), Tagged("ask"), Tagged("deny")
RANK = {"allow": 0, "ask": 1, "deny": 2}
NAMES = ("allow", "ask", "deny")


def decision_name(v):
    """A policy's answer -> "allow" | "ask" | "deny". Anything that isn't exactly one of the three (another tag, a
    payload, a string from Lisse, an error) is deny: policies fail closed."""
    if type(v) is Tagged and not v.has_value and v.tag in RANK:
        return v.tag
    return "deny"


def intersect(*names):
    """The intersection of decisions: deny wins, then ask, then allow (GROVY_PLAN §8)."""
    return NAMES[max((RANK[n] for n in names), default=0)]


# ------------------------------------------------------------------------------------------------------ contexts

class Context:
    """An execution context: who a computation runs for, the administrator's policy, and how elevation is approved.
    Opaque to Lisse: no Lisse value holds one, and none can be decoded (spec/extension.md E2). Made by
    `Runtime.create_context` (administrative). `set_policy` replaces the policy (revocation: it applies from the next
    decision, to handles already handed out too)."""
    __slots__ = ("principal", "_policy", "approve", "_runtime", "__weakref__")

    def __init__(self, runtime, principal, policy, approve=None):
        if not isinstance(principal, str) or not principal:
            raise TypeError("a context's principal is a non-empty str")
        if approve is not None and not callable(approve):
            raise TypeError("approve is a function (request -> bool) or None (elevation is never approved)")
        self._runtime, self.principal, self.approve = runtime, principal, approve
        self.set_policy(policy)

    def set_policy(self, policy):
        _check_policy(policy)
        self._policy = policy

    @property
    def policy(self):
        return self._policy

    def __repr__(self):
        return f"<context {self.principal}>"


def _check_policy(p):
    from .stdlib import is_fn
    if not (is_fn(p) or callable(p)):
        raise TypeError("a policy is a Lisse function or a Python callable: request -> allow | ask | deny")


def evaluate_policy(machine, policy, request):
    """One policy's decision on a request (a Lisse record), failing closed: a fault, an exception, or an answer that
    isn't a Decision is deny. Fatal faults (cancelled, ...) still stop the execution."""
    from .stdlib import is_fn
    try:
        if is_fn(policy):
            out = machine.call(policy, [request])
        else:                                                   # the administrator's Python policy
            out = policy(request)
            if isinstance(out, str) and out in RANK:
                out = Tagged(out)
    except Fault as f:
        if f.fatal:
            raise
        return "deny"
    except Exception:
        return "deny"
    return decision_name(out)


# ------------------------------------------------------------------------------------------------- live handles

class Handle:
    """A live, host-local value (a promise, a watch, a stream): identity, no structure, never encoded (encoding one
    is the fault unencodable). Equal only to itself."""
    KIND = "handle"
    DESCRIBE = "Handle"

    def equal_parts(self, other):
        return [] if other is self else False

    def __repr__(self):
        return f"<{self.DESCRIBE.lower()}>"


class Bytes:
    """Binary data (immutable). Lisse code mostly passes it along; providers move bulk data natively."""
    KIND = "bytes"
    DESCRIBE = "Bytes"
    __slots__ = ("data",)

    def __init__(self, data):
        self.data = bytes(data)

    def equal_parts(self, other):
        return [] if self.data == other.data else False

    def __repr__(self):
        return f"<bytes {len(self.data)}>"


class Promise(Handle):
    """One eventual outcome: ok (a value), err (a fault) or cancelled; settled at most once. Observation (await,
    poll) is the Lisse side's; settlement is the runtime's (the task)."""
    DESCRIBE = "Promise"

    def __init__(self, execution):
        self.execution, self.task, self.outcome = execution, None, None     # outcome: ("ok", v) ("err", f) ("cancelled",)

    def settle(self, outcome):
        if self.outcome is None:
            self.outcome = outcome


class Cell:
    """The publishing side of a Watch (held by a provider): a current value and a revision that grows with every
    change. Watchers see the latest value (changes may be coalesced); `publish` never blocks."""

    def __init__(self, value=None):
        self.value, self.revision = value, 0
        self._waiters = []

    def publish(self, value):
        self.value, self.revision = value, self.revision + 1
        waiters, self._waiters = self._waiters, []
        for fut in waiters:
            if not fut.done():
                fut.get_loop().call_soon_threadsafe(_resolve, fut)

    async def changed(self, after):
        while self.revision <= after:
            fut = asyncio.get_running_loop().create_future()
            self._waiters.append(fut)
            await fut


def _resolve(fut):
    if not fut.done():
        fut.set_result(None)


class Watch(Handle):
    """A watch handed to a computation: a cell, and the authorization it was obtained under (re-decided at every
    delivery: revocation and ended elevation stop it)."""
    DESCRIBE = "Watch"

    def __init__(self, cell, auth=None):
        self.cell, self.auth, self.closed = cell, auth, False


class Reader:
    """A provider's readable stream: `read()` gives the next item (a Lisse value, Bytes, or bytes) or `END`; may be
    async. `close()` releases it. Demand-driven: nothing is read until asked for."""
    def read(self):
        raise NotImplementedError

    def close(self):
        pass


class Writer:
    """A provider's writable stream: `write(item)`, `close()` (finish: commit what was written), `abort()` (release
    without committing: called instead of close for a writer its execution ended without closing, as when a copy
    failed half-way); any may be async."""
    def write(self, item):
        raise NotImplementedError

    def close(self):
        pass

    def abort(self):
        pass


END = object()


class RetainedLog:
    """A retained byte stream (a provider's): appended data, of which the last `retain` bytes are kept. Readers start
    at an offset and read {offset, data} items; data dropped before a reader got to it is reported as an item
    #gap({from, to}), never skipped silently. A following reader waits for appended data instead of ending."""

    def __init__(self, retain=1 << 20):
        if type(retain) is not int or retain < 1:
            raise ValueError("retain is a positive int (bytes)")
        self.retain, self.buf, self.start = retain, bytearray(), 0
        self.closed = False
        self._waiters = []

    @property
    def end(self):
        return self.start + len(self.buf)

    def append(self, data):
        self.buf += data
        over = len(self.buf) - self.retain
        if over > 0:
            del self.buf[:over]
            self.start += over
        self._wake()

    def close(self):
        """No more data: following readers end once they have read everything."""
        self.closed = True
        self._wake()

    def _wake(self):
        waiters, self._waiters = self._waiters, []
        for fut in waiters:
            if not fut.done():
                fut.get_loop().call_soon_threadsafe(_resolve, fut)

    async def _more(self, pos):
        while pos >= self.end and not self.closed:
            fut = asyncio.get_running_loop().create_future()
            self._waiters.append(fut)
            await fut

    def bounds(self):
        """{start, end}: the offsets of the oldest retained byte and of the next byte to be appended (what
        std.stream:Retained's bounds() gives)."""
        return {"end": self.end, "start": self.start}

    def reader(self, offset=None, follow=False, chunk=65536):
        """A Reader from offset (default: the oldest retained byte)."""
        return _RetainedReader(self, self.start if offset is None else offset, follow, chunk)


class _RetainedReader(Reader):
    def __init__(self, log, pos, follow, chunk):
        if type(pos) is not int or pos < 0:
            raise Fault("arg", "a retained stream's offset is a non-negative Int")
        self.log, self.pos, self.follow, self.chunk = log, pos, follow, chunk

    def _next(self):
        log = self.log
        if self.pos < log.start:
            gap = Tagged("gap", {"from": self.pos, "to": log.start})
            self.pos = log.start
            return gap
        if self.pos < log.end:
            i = self.pos - log.start
            data = bytes(log.buf[i:i + self.chunk])
            item = {"data": Bytes(data), "offset": self.pos}
            self.pos += len(data)
            return item
        return None

    def read(self):
        x = self._next()
        if x is not None:
            return x
        if not self.follow or self.log.closed:
            return END

        async def wait():
            while True:
                await self.log._more(self.pos)
                y = self._next()
                if y is not None:
                    return y
                if self.log.closed:
                    return END
        return wait()


class StreamHandle(Handle):
    """A live stream end handed to a computation, with the authorization it was obtained under and its lifetime
    (closed when the execution ends)."""
    DESCRIBE = "Stream"

    def __init__(self, end, auth=None, direction="reader"):
        self.end, self.auth, self.closed, self.direction = end, auth, False, direction


# --------------------------------------------------------------------------------------------- operation metadata

class Operation:
    """What the runtime knows of an operation besides its Command: who provides it, what it does (action), which
    arguments name the resources it targets, whether it is a domain operation, and its handler."""
    __slots__ = ("name", "provider", "action", "targets", "domain", "handler", "command", "version", "doc", "local")

    def __init__(self, name, provider, action, targets, domain, handler, command, version="", doc="", local=None):
        self.name, self.provider, self.action, self.targets = name, provider, action, tuple(targets)
        self.domain, self.handler, self.command, self.version, self.doc = domain, handler, command, version, doc
        self.local = local              # the name inside its provider


class Auth:
    """The authorization a live handle was obtained under: re-decided at each use."""
    __slots__ = ("op", "args", "state", "context")

    def __init__(self, op, args, state, context):
        self.op, self.args, self.state, self.context = op, args, state, context


# --------------------------------------------------------------------------------------------------- the SDK

class Provider:
    """A provider: a native library's operations, resource types and interface implementations, registered with a
    runtime by the administrator (`runtime.register(provider)`). id is a stable identity ("org.example.files");
    namespace is where its operations appear in Lisse (default: the id's last segment).

        files = Provider("org.example.files", namespace="files")

        @files.effect(input="{of: Ref<File>}", output="Str", authorization={"action": "content.read", "target": "of"})
        def read(ctx, of): ...

        files.resource_type("File", canonicalize=lambda path: os.path.normpath(path))
        files.implements("File", "std.content:Readable", {"get": "read"})
    """

    def __init__(self, id, namespace=None, version="0"):
        if not isinstance(id, str) or not id:
            raise TypeError("a provider id is a non-empty str")
        self.id, self.version = id, version
        self.namespace = namespace if namespace is not None else id.rsplit(".", 1)[-1]
        self.effects = {}           # local name -> dict(input, output, action, targets, domain, handler, doc)
        self.pures = {}             # local name -> dict(input, output, handler, doc)
        self.resource_types = {}    # name -> dict(canonicalize, interfaces)
        self.implementations = []   # (resource_type, interface_id, {op: local name})

    def effect(self, name=None, input="{}", output="Any", authorization=None, domain=False, doc=""):
        """An operation whose calls build Extensions; the handler `handler(ctx, **args)` runs only when an execution
        reaches the invocation and the context allows it. authorization: {"action": str, "target": arg name or list
        of them} (targets name the resources the operation acts on: they must be Refs, validated before any policy
        sees them). domain=True marks a domain operation: it receives ctx.allows to restrict itself."""
        def reg(fn):
            n = name or fn.__name__
            auth = dict(authorization or {})
            targets = auth.get("target", ())
            targets = [targets] if isinstance(targets, str) else list(targets)
            self._new(n)
            self.effects[n] = {"input": input, "output": output, "action": auth.get("action", f"{self.id}/{n}"),
                               "targets": targets, "domain": bool(domain), "handler": fn, "doc": doc}
            return fn
        return reg

    def pure(self, name=None, input="{}", output="Any", doc=""):
        """A pure native function, run during ordinary evaluation: handler(**args) -> data. The provider promises
        it has no effect (installed providers are trusted to keep it)."""
        def reg(fn):
            n = name or fn.__name__
            self._new(n)
            self.pures[n] = {"input": input, "output": output, "handler": fn, "doc": doc}
            return fn
        return reg

    def resource_type(self, name, canonicalize=None, interfaces=()):
        """A resource type this provider defines. canonicalize(id) -> the canonical id (raise to refuse it): what
        policies see and handlers receive, so `a/../b` and `b` can't be told apart by mistake."""
        if not isinstance(name, str) or not name:
            raise TypeError("a resource type is a non-empty str")
        self.resource_types[name] = {"canonicalize": canonicalize, "interfaces": list(interfaces)}

    def implements(self, resource_type, interface, operations):
        """Register an implementation of interface (its stable id, "std.content:Readable") for resource_type, which
        may be another provider's: operations maps the interface's operation names to this provider's."""
        if not isinstance(interface, str) or not interface:
            raise TypeError("an interface is named by its stable id (a non-empty str)")
        self.implementations.append((resource_type, interface, dict(operations)))

    def _new(self, n):
        if n in self.effects or n in self.pures:
            raise ValueError(f"{self.id}: {n!r} is already declared")

    def manifest(self):
        """The provider's portable description (the provider protocol's `describe`)."""
        return {"id": self.id, "version": self.version, "namespace": self.namespace,
                "operations": [{"name": n, "kind": "effect", "input": _src(e["input"]), "output": _src(e["output"]),
                                "action": e["action"], "targets": e["targets"], "domain": e["domain"], "doc": e["doc"]}
                               for n, e in sorted(self.effects.items())]
                + [{"name": n, "kind": "pure", "input": _src(e["input"]), "output": _src(e["output"]),
                    "doc": e["doc"]} for n, e in sorted(self.pures.items())],
                "resource_types": [{"name": n, "interfaces": r["interfaces"]}
                                   for n, r in sorted(self.resource_types.items())],
                "implements": [{"resource_type": r, "interface": i, "operations": ops}
                               for r, i, ops in self.implementations]}


def _src(t):
    return t if isinstance(t, str) else T.type_str(t, 10000)


class EffectContext:
    """What a handler receives (trusted, from the runtime, never from the caller): the principal, the operation,
    `allows(action, ref)` for a domain operation to restrict itself to the authorized domain, and `cancelled`."""

    def __init__(self, runtime, execution, op, state):
        self._rt, self._exec, self._op, self._state = runtime, execution, op, state
        self.principal = execution.context.principal if execution.context is not None else None
        self.operation = op.name

    def allows(self, action, ref, args=None):
        """Would the current context allow `action` on resource `ref` (a RefValue or (type, id))? A reference to a
        resource type of another provider is canonicalized first (anything that can't be validated is refused); a
        provider's own references are taken as it gives them (it is trusted, and it is the one that canonicalizes
        them). Under execute_async, a reference a busy provider process would canonicalize is refused (it never
        waits: docs/PROTOCOL.md)."""
        from .host import RefValue
        if not isinstance(ref, RefValue):
            ref = RefValue(*ref)
        try:
            own = self._rt.rtypes.get(ref.type, (None,))[0] == self._op.provider
            ref = ref if own else self._rt._canonical(ref)
            if own and ref.type not in self._rt.rtypes:
                return False
        except Fault:
            return False
        d = self._rt._decide(self._exec, self._state, self._op, args if args is not None else {}, [ref], action)
        return d == "allow"

    @property
    def cancelled(self):
        return self._exec.done


# Whether the code running now belongs to an asynchronous execution (execute_async): an operation that would block
# (a provider process's exchange) then returns an awaitable instead of blocking the event loop. Set by the runtime.
ASYNC_EXECUTION = contextvars.ContextVar("lisse_async_execution", default=False)


# ----------------------------------------------------------------------------------------------- executions

class Execution:
    """One run of `execute`: its context, its effect budget, its tasks and live handles (all ended with it)."""

    def __init__(self, context, max_effects):
        self.context, self.count, self.max = context, 0, max_effects
        self.tasks, self.handles, self.done = [], [], False
        self.waits = []             # asynchronous releases started during the execution, awaited at its end

    def own(self, h):
        self.handles.append(h)
        return h


# ------------------------------------------------------------------------------------------------ registry

class Registry:
    """Interface implementations: (interface id, resource type) -> [(provider id, {op: operation name})], and the
    administrator's preferences where there are several."""

    def __init__(self):
        self.impls, self.prefer = {}, {}

    def add(self, iface, rtype, provider, ops):
        self.impls.setdefault((iface, rtype), []).append((provider, ops))

    def find(self, iface, rtype):
        cands = self.impls.get((iface, rtype), [])
        if len(cands) > 1:
            want = self.prefer.get((iface, rtype))
            cands = [c for c in cands if c[0] == want]
            if len(cands) != 1:
                raise Fault("ambiguous", f"several implementations of {iface} for {rtype} and no preference "
                            "(the administrator chooses one with runtime.prefer)")
        return cands[0] if cands else None

    def all_of(self, iface):
        out = []
        for (i, r), cands in sorted(self.impls.items()):
            if i == iface:
                out.extend((r, p, ops) for p, ops in sorted(cands, key=lambda c: c[0]))
        return out


__all__ = ["ALLOW", "ASK", "DENY", "Context", "Provider", "EffectContext", "Cell", "Watch", "Reader", "Writer",
           "END", "Bytes", "RetainedLog", "Handle", "Promise", "StreamHandle", "Operation", "Registry", "Execution", "intersect",
           "decision_name", "evaluate_policy"]
