"""The hosting API for the extension library (spec/extension.md): what `Runtime` does with providers, contexts,
interfaces, live handles and the standard operations. Mixed into Runtime (runtime.py).

    rt = Runtime()
    rt.register(files)                                   # administrative
    ctx = rt.create_context("agent", policy, approve=ask_the_user)
    m = rt.run('files.read({of: ref("File", "/notes/a.md")})')
    rt.execute(m, context=ctx)                           # every protected invocation decided by ctx
"""

import asyncio
import inspect
import os
import urllib.parse

from .values import Fault, Tagged, NONE, Extension, Partial, Native, describe, quote, well_formed
from . import types as T
from . import stdlib as S
from .plans import Command, Invocation, Approval, State, steps, from_host, to_host, _Reader
from .extension import (Context, Provider, EffectContext, Execution, Registry, Operation, Auth, Cell, Watch, Reader,
                        Writer, END, Bytes, Handle, Promise, StreamHandle, evaluate_policy, intersect,
                        ASYNC_EXECUTION)

CHAIN_MAX = 64          # locations above a resource a host follows (spec/composition.md §1.3)


def _RefValue():
    from .host import RefValue
    return RefValue


def _provenance(state):
    return [{"operation": f["operation"], "principal": f["principal"], "provider": f["provider"]}
            for f in (state.frames if state is not None else ())]


STD_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "std")
STD_NAMESPACES = ("extension", "auth", "bytes", "resource", "interfaces", "async", "watch", "stream", "handle", "ux")
HANDLE_TYPE = "std:Handle"          # references to exported live handles (spec/composition.md §2)


# --------------------------------------------------------------------------------------- standard operations

class StdOp:
    """An operation the runtime performs itself (trusted): handler(runtime, execution, state, args) -> a Lisse value
    or a coroutine giving one. Visible to Lisse only through the standard modules' `native` records."""
    __slots__ = ("command", "handler")

    def __init__(self, command, handler):
        self.command, self.handler = command, handler


STD_OPS = {}
_STD_DECL = []


def _std(name, input_):
    def reg(fn):
        _STD_DECL.append((name, input_, fn))
        return fn
    return reg


def _std_op_namespaces():
    """The namespaces of the runtime's own operations (std.frame, std.get, ...): invocations are routed to them by
    name before any provider's, so no provider may use one."""
    return {name.split(".", 1)[0] for name in _std_ops()}


def _std_ops():
    """Build the standard operations' commands (once: their types are parsed, which needs the whole library)."""
    if not STD_OPS:
        from .host import read_type
        for name, input_, fn in _STD_DECL:
            STD_OPS[name] = StdOp(Command(name, read_type(input_, name), T.ANY), fn)
    return STD_OPS


class _State(Handle):
    DESCRIBE = "State"

    def __init__(self, value):
        self.value, self.closed = value, False


def _handle(v, cls, what):
    if not isinstance(v, cls):
        raise Fault("type", f"{what}: expected a {cls.DESCRIBE}, got {describe(v)}")
    return v


@_std("std.state", "{initial: Any}")
def _op_state(rt, ex, st, a):
    return ex.own(_State(a["initial"]))


@_std("std.get", "{state: Any}")
def _op_get(rt, ex, st, a):
    return _live_state(a["state"], "get").value


def _live_state(v, what):
    h = _handle(v, _State, what)
    if h.closed:
        raise Fault("closed", f"{what}: the state ended with its execution")
    return h


@_std("std.put", "{state: Any, value: Any}")
def _op_put(rt, ex, st, a):
    _live_state(a["state"], "put").value = a["value"]
    return None


@_std("interfaces.resolve", "{interface: Any, ref: Any}")
def _op_resolve(rt, ex, st, a):
    from .host import RefValue
    iface = _iface_id(a["interface"])
    ref = a["ref"]
    if not isinstance(ref, RefValue):
        raise Fault("type", f"interfaces.resolve: expected a Ref, got {describe(ref)}")
    found = rt.registry.find(iface, ref.type)
    if found is None:
        raise Fault("no_implementation", f"nothing implements {iface} for {ref.type}")
    provider, ops = found
    out = {}
    for k, opname in sorted(ops.items()):
        op = rt.ops[opname]
        if op.command is None:          # a composite operation: a Lisse function, given the reference first
            out[k] = _bind_first(rt, op.handler, ref)
        elif op.targets:
            out[k] = Partial(op.command, {op.targets[0]: ref})
        else:
            out[k] = op.command
    return out


def _bind_first(rt, fn, ref):
    return rt.machine.call(rt._std_env["extension"]["_bind1"], [fn, ref])


def refusal(op, d):
    """The message of a refused invocation. For an operation with targets, deny, ask and a reference its provider
    refuses all read alike: else a context the policy refuses could tell which references are valid."""
    if op.targets:
        return f"{op.name} is denied by the policy, or needs approved elevation (sudo)"
    return f"{op.name} is denied by the policy" if d == "deny" else f"{op.name} needs approved elevation (sudo)"


@_std("interfaces.discover", "{interface: Any, args: Any}")
def _op_discover(rt, ex, st, a):
    iface = _iface_id(a["interface"])
    args = a["args"]
    if type(args) is not dict:
        raise Fault("type", f"interfaces.discover: the arguments are a record, got {describe(args)}")
    found = []                  # (the implementation's operations, [(op, its checked arguments)] the args fit)
    for rtype, provider, ops in rt.registry.all_of(iface):
        applicable = []         # judged: the operations these arguments fit; the others are left to their calls
        for k, opname in sorted(ops.items()):
            op = rt.ops[opname]
            if op.command is None:
                continue                # composite: decided invocation by invocation
            try:
                full = rt.machine.call(T.CHECK, [args, op.command.input, f"{op.name}: input"])
            except Fault as f:
                if f.fatal:
                    raise
                continue                # not applicable to these arguments
            applicable.append((op, full))
        if applicable:
            found.append((ops, applicable))

    def judge(known):
        out = []
        for ops, applicable in found:
            ok = True
            for op, full in applicable:
                try:
                    full, resources = rt._targets(op, full, known, rt._authority(ex, st))
                except Fault as f:      # applicable, and its target refused: as refused as by the policy (no
                    if f.fatal:         # oracle on which references are valid)
                        raise
                    ok = False
                    break
                if rt._decide(ex, st, op, full, resources) != "allow":
                    ok = False
                    break
            if ok:
                out.append({k: rt.ops[n].command if rt.ops[n].command is not None else rt.ops[n].handler
                            for k, n in sorted(ops.items())})
        return out
    if ex.is_async:
        # a provider process's canonicalization is awaited, as an invocation's is (_request): asked synchronously
        # under execute_async it would be refused whenever that provider is busy, and the implementation dropped
        pre = [x for _, applicable in found for op, full in applicable for x in rt._async_targets(op, full)]
        if pre:
            async def canonical_first():
                return judge(await rt._aknown(pre))
            return canonical_first()
    return judge(None)


@_std("ux.availability", "{effect: Any, plan?: Any}")
def _op_availability(rt, ex, st, a):
    """What the policy would decide now for an action, without running it (spec/ux.md §3): a domain decision, as
    discover's, audited as hypothetical. Without `plan`: the effect's operation with its bound arguments. With
    `plan` (the Extension the action would run, its inputs given): every invocation `effects(plan)` knows of.
    #unknown when it can't be judged before running."""
    from .host import RefValue
    unknown = Tagged("unknown")
    if "plan" in a:
        if not isinstance(a["plan"], Extension):
            return unknown
        try:
            effs = to_host(rt.machine.call(S.LIB["effects"], [a["plan"]]), rt.poll)
        except Fault as e:
            if e.fatal:
                raise
            return unknown
        calls = []
        for k in effs.get("known", []):
            op = rt.ops.get(k.get("cmd"))
            if op is None or op.command is None:
                return unknown          # a standard or composite operation: what it invokes is known once it runs
            calls.append((op, dict(k.get("args") or {}), False))
        dynamic = effs.get("dynamic") is True
    else:
        f = a["effect"]
        base, bound = (f.fn, f.bound) if isinstance(f, Partial) else (f, {})
        if not isinstance(base, Command):
            return unknown              # a Lisse function: what it invokes is known only once it runs
        op = rt.ops.get(base.name)
        if op is None or op.command is None or any(t not in bound for t in op.targets):
            return unknown              # a standard or composite operation, or a target still to be given
        calls = [(op, dict(bound), any(name not in bound for name, required in base.params_of() if required))]
        dynamic = False

    def judge(known):
        out = []
        for op, args, pending in calls:
            try:
                full, resources = rt._targets(op, args, known, rt._authority(ex, st))
            except Fault as e:          # a reference its provider refuses reads as refused (no validity oracle)
                if e.fatal:
                    raise
                out.append("denied")
                continue
            d = rt._decide(ex, st, op, full, resources, hypothetical=True)
            # a policy reading an input not given yet fails, and a failing policy denies: that deny says nothing
            out.append("allowed" if d == "allow" else "ask" if d == "ask" else "unknown" if pending else "denied")
        for d in ("denied", "unknown", "ask"):
            if d in out:
                return Tagged(d)
        return unknown if dynamic else Tagged("allowed")
    if ex.is_async:
        pre = [args[t] for op, args, _ in calls for t in op.targets if isinstance(args.get(t), RefValue)]
        if pre:
            async def canonical_first():
                return judge(await rt._aknown(pre))
            return canonical_first()
    return judge(None)


def _ux_natives():
    """The ux module's pure natives (its `native` record, not public)."""
    from .machine import TailCall
    from .values import FUNCTIONS

    def kind_of(v):
        if isinstance(v, Extension):
            return "extension"
        if isinstance(v, Watch) or (type(v) is Tagged and v.tag in ("watch_map", "watch_zip")):
            return "watch"
        base = v.fn if isinstance(v, Partial) else v
        if isinstance(base, Command):
            return "operation"
        if isinstance(v, FUNCTIONS) or isinstance(v, T.Contracted):
            return "function"
        return "value"

    def call(f, args):
        if type(args) is not list:
            raise Fault("type", f"ux: expected a list of arguments, got {describe(args)}")
        return TailCall(f, list(args))

    def record(entries):
        out = {}
        for e in entries if type(entries) is list else ():
            if type(e) is not list or len(e) != 2 or type(e[0]) is not str:
                raise Fault("type", f"ux: expected [key, value] pairs, got {describe(e)}")
            out[e[0]] = e[1]
        if type(entries) is not list:
            raise Fault("type", f"ux: expected a list of pairs, got {describe(entries)}")
        return out

    n = lambda name, params, fn: Native(name, [(p, True) for p in params.split()], fn, False)
    return {"kind_of": n("ux.kind_of", "v", kind_of), "call": n("ux.call", "f args", call),
            "record": n("ux.record", "entries", record)}


def _iface_id(i):
    if type(i) is str and i:
        return i
    if type(i) is dict and type(i.get("id")) is str and i["id"]:
        return i["id"]
    raise Fault("type", f"an interface is its id or a record {{id, shape}}, got {describe(i)}")


# streams ----------------------------------------------------------------------------------------------------

def _live_stream(v, what, direction=None):
    h = _handle(v, StreamHandle, what)
    if h.closed:
        raise Fault("closed", f"{what}: the stream is closed")
    if direction is not None and h.direction != direction:
        raise Fault("type", f"{what}: this stream is a {h.direction}, not a {direction}")
    return h


def _reauthorize(rt, h, what, st=None):
    """A live handle is used: decide again, under its context's current policy, the restrictions and scopes it was
    obtained under and those around this use (revocation, ended elevation and a later restrict all stop it)."""
    if getattr(h, "closed", False):
        raise Fault("closed", f"{what}: the handle ended with its execution")
    if h.auth is None:
        return
    au = h.auth
    s0 = au.state
    # the use is decided as the opening was: its authority, provenance and mode kept (spec/composition.md §4)
    state = s0 if st is None else State(tuple(s0.restrictions) + tuple(st.restrictions),
                                        tuple(s0.scopes) + tuple(st.scopes), s0.authority, s0.frames, s0.mode)
    d = rt._decide(au.context, state, au.op, au.args[0], au.args[1])
    if d != "allow":
        raise Fault("denied", f"{what}: no longer allowed ({'elevation ended or needed' if d == 'ask' else 'denied'})")


def _item_in(rt, x):
    """A stream item from a provider: Bytes (or bytes) and handles as they are, inside records and tags too (a
    retained stream's {offset, data}); other data read like any host data."""
    if isinstance(x, (bytes, bytearray)):
        return Bytes(x)
    if isinstance(x, (Bytes, Handle)):
        return x
    if type(x) is dict and any(isinstance(v, (bytes, bytearray, Bytes, Handle)) for v in x.values()):
        return {k: _item_in(rt, v) for k, v in sorted(x.items())}
    return from_host(rt.machine, x, T.ANY, "stream item")


def _item_out(x):
    """An item for a provider's writer: a host copy (to_host) with Bytes as bytes, at any depth (iterative)."""
    if isinstance(x, Bytes):
        return x.data
    out = to_host(x)
    work = [out]
    while work:
        y = work.pop()
        if type(y) is dict:
            for k, v in y.items():
                if isinstance(v, Bytes):
                    y[k] = v.data
                elif type(v) in (dict, list, Tagged):
                    work.append(v)
        elif type(y) is list:
            for i, v in enumerate(y):
                if isinstance(v, Bytes):
                    y[i] = v.data
                elif type(v) in (dict, list, Tagged):
                    work.append(v)
        elif type(y) is Tagged and y.has_value:
            if isinstance(y.value, Bytes):
                y.value = y.value.data
            elif type(y.value) in (dict, list, Tagged):
                work.append(y.value)
    return out


def _provider_call(what, f, *args):
    """Call a provider's stream method: its faults read as host faults, its exceptions as `failed`."""
    from .runtime import host_fault
    try:
        return f(*args)
    except Fault as e:
        raise host_fault(e) from None
    except Exception as e:
        raise Fault("failed", f"{what} failed: {type(e).__name__}: {e}") from e


async def _provider_await(what, r):
    from .runtime import host_fault
    try:
        return await r
    except Fault as e:
        raise host_fault(e) from None
    except Exception as e:
        raise Fault("failed", f"{what} failed: {type(e).__name__}: {e}") from e


def _maybe_await(ex, what, r, then):
    """then(result) now, or a coroutine doing it after awaiting r (an asynchronous provider). Under a synchronous
    execution an awaitable is refused (closed, never left pending)."""
    if inspect.isawaitable(r):
        if not ex.is_async:
            if hasattr(r, "close"):
                r.close()
            raise Fault("unsupported", f"{what} would wait: it needs an asynchronous execution (execute_async)")

        async def fin():
            return then(await _provider_await(what, r))
        return fin()
    return then(r)


@_std("stream.read", "{stream: Any}")
def _op_read(rt, ex, st, a):
    h = _live_stream(a["stream"], "read", "reader")
    _reauthorize(rt, h, "read", st)

    def done(x):
        _reauthorize(rt, h, "read", st)          # again after any wait: nothing is delivered after revocation
        return NONE if x is END else Tagged("some", _item_in(rt, x))
    return _maybe_await(ex, "read", _provider_call("read", h.end.read), done)


@_std("stream.write", "{stream: Any, item: Any}")
def _op_write(rt, ex, st, a):
    h = _live_stream(a["stream"], "write", "writer")
    _reauthorize(rt, h, "write", st)
    return _maybe_await(ex, "write", _provider_call("write", h.end.write, _item_out(a["item"])), lambda _: None)


@_std("stream.close", "{stream: Any}")
def _op_close(rt, ex, st, a):
    h = _handle(a["stream"], StreamHandle, "close")
    if h.closed:
        return None
    h.closed = True
    return _maybe_await(ex, "close", _provider_call("close", h.end.close), lambda _: None)


@_std("stream.pipe", "{source: Any, sink: Any}")
def _op_pipe(rt, ex, st, a):
    """Native copy between two host streams: items go from reader to writer without becoming Lisse values (Bytes as
    bytes). Every item is authorized after it is read and before it is written (revocation stops the copy). Closes
    both ends; gives the item count. A provider that waits needs an asynchronous execution."""
    src = _live_stream(a["source"], "copy", "reader")
    dst = _live_stream(a["sink"], "copy", "writer")

    def check():
        _reauthorize(rt, src, "copy", st)
        _reauthorize(rt, dst, "copy", st)

    def close_both():
        """Close both ends, each whatever the other does: (the ends' close results, possibly awaitables to be awaited
        whatever happened to the other end, the first synchronous failure or None)."""
        src.closed = dst.closed = True
        out, err = [], None
        for end in (src.end, dst.end):
            try:
                out.append((end, _provider_call("close", end.close)))
            except Fault as f:
                err = err or f
        return out, err

    def abort_unclosed():
        """The writer's close never ran (it would wait, or was cancelled before it started): abort it, without
        waiting (never left open and looking committed). An asynchronous abort runs as a task of its own, awaited
        by the end of the execution (execute_async); under the synchronous execute it can't run at all (no event
        loop): that writer is left neither committed nor aborted (docs/PROTOCOL.md)."""
        abort = getattr(dst.end, "abort", None)
        try:
            r = abort() if abort is not None else None
        except Exception:
            return
        if inspect.isawaitable(r):
            if ex.is_async:
                async def run():
                    try:
                        await r
                    except Exception:
                        pass
                ex.waits.append(asyncio.ensure_future(run()))
            elif hasattr(r, "close"):
                r.close()

    def step_sync():
        n = 0
        while True:
            check()
            if rt.poll is not None:
                rt.poll()
            x = _provider_call("copy", src.end.read)
            if inspect.isawaitable(x):
                if hasattr(x, "close"):
                    x.close()
                raise Fault("unsupported", "copy would wait: it needs an asynchronous execution (execute_async)")
            if x is END:
                break
            check()
            w = _provider_call("copy", dst.end.write, _item_out(x))
            if inspect.isawaitable(w):
                if hasattr(w, "close"):
                    w.close()
                raise Fault("unsupported", "copy would wait: it needs an asynchronous execution (execute_async)")
            n += 1
        out, err = close_both()
        for end, r in out:
            if inspect.isawaitable(r):
                # a close that would wait didn't happen: a writer is aborted (never left looking committed)
                if hasattr(r, "close"):
                    r.close()
                if end is dst.end:
                    abort_unclosed()
                err = err or Fault("unsupported", "copy would wait: it needs an asynchronous execution "
                                   "(execute_async)")
        if err is not None:
            raise err
        return n

    async def step_async():
        n = 0
        while True:
            check()
            if rt.poll is not None:
                rt.poll()
            x = _provider_call("copy", src.end.read)
            if inspect.isawaitable(x):
                x = await _provider_await("copy", x)
            if x is END:
                break
            check()
            w = _provider_call("copy", dst.end.write, _item_out(x))
            if inspect.isawaitable(w):
                await _provider_await("copy", w)
            n += 1
            await asyncio.sleep(0)               # let other tasks run between items
        out, err = close_both()
        for i, (_, r) in enumerate(out):        # await every close, whatever the others do
            if inspect.isawaitable(r):
                try:
                    await _provider_await("close", r)
                except Fault as f:
                    err = err or f
                except BaseException:
                    # cancelled: a close not started yet never runs, so its writer is aborted (never left open)
                    for end, later in out[i + 1:]:
                        if inspect.isawaitable(later) and hasattr(later, "close"):
                            later.close()
                            if end is dst.end:
                                abort_unclosed()
                    raise
        if err is not None:
            raise err
        return n
    return step_async() if ex.is_async else step_sync()


# watches -----------------------------------------------------------------------------------------------------

def _state_of(rt, w, what, st):
    _reauthorize(rt, w, what, st)
    return {"revision": w.cell.revision, "value": from_host(rt.machine, w.cell.value, T.ANY, what)}


@_std("watch.snapshot", "{watch: Any}")
def _op_snapshot(rt, ex, st, a):
    return _state_of(rt, _handle(a["watch"], Watch, "watch.snapshot"), "watch.snapshot", st)


@_std("watch.next", "{watch: Any, after: Int}")
def _op_next(rt, ex, st, a):
    w = _handle(a["watch"], Watch, "watch.next")
    _reauthorize(rt, w, "watch.next", st)
    if w.cell.revision > a["after"]:
        return _state_of(rt, w, "watch.next", st)
    if not ex.is_async:
        raise Fault("unsupported", "watch.next would wait: it needs an asynchronous execution (execute_async)")

    async def wait():
        await w.cell.changed(a["after"])
        return _state_of(rt, w, "watch.next", st)  # decided again at delivery: revocation stops buffered changes
    return wait()


@_std("watch.first_change", "{a: Any, b: Any}")
def _op_first_change(rt, ex, st, a):
    """Run two Extensions concurrently; the first to finish wins, the other is cancelled."""
    _need_async(ex, "watch.next on a zip")
    for k in ("a", "b"):
        if type(a[k]) is not Extension:
            raise Fault("type", f"watch.first_change: {k} is an Extension, got {describe(a[k])}")

    async def run():
        pa, pb = rt._spawn(ex, a["a"], st), rt._spawn(ex, a["b"], st)
        try:
            await asyncio.wait([pa.task, pb.task], return_when=asyncio.FIRST_COMPLETED)
        finally:
            for p in (pa, pb):
                p.task.cancel()
        return None
    return run()


# async ---------------------------------------------------------------------------------------------------------

def _need_async(ex, what):
    if not ex.is_async:
        raise Fault("unsupported", f"{what} needs an asynchronous execution (execute_async)")


@_std("async.spawn", "{computation: Any}")
def _op_spawn(rt, ex, st, a):
    _need_async(ex, "async.spawn")
    if type(a["computation"]) is not Extension:
        raise Fault("type", f"async.spawn: expected an Extension, got {describe(a['computation'])}")
    p = rt._spawn(ex, a["computation"], st)
    return {"cancel": Partial(STD_OPS["async.cancel"].command, {"promise": p}), "promise": p}


@_std("async.await", "{promise: Any}")
def _op_await(rt, ex, st, a):
    p = _handle(a["promise"], Promise, "async.await")
    _need_async(ex, "async.await")

    async def run():
        if p.outcome is None:
            await asyncio.wait([p.task])
        return _outcome(p)
    return run()


def _outcome(p):
    o = p.outcome
    if o is None or o[0] == "cancelled":
        raise Fault("task_cancelled", "the task was cancelled")
    if o[0] == "err":
        raise o[1]
    return o[1]


@_std("async.poll", "{promise: Any}")
def _op_poll(rt, ex, st, a):
    p = _handle(a["promise"], Promise, "async.poll")
    o = p.outcome
    if o is None:
        return Tagged("pending")
    if o[0] == "ok":
        return Tagged("ok", o[1])
    if o[0] == "err":
        return Tagged("err", o[1].as_record())
    return Tagged("cancelled")


@_std("async.cancel", "{promise: Any}")
def _op_cancel(rt, ex, st, a):
    p = _handle(a["promise"], Promise, "async.cancel")
    if p.outcome is None:
        p.settle(("cancelled",))
        if p.task is not None:
            p.task.cancel()
    return None


@_std("async.await_any", "{promises: List<Any>}")
def _op_await_any(rt, ex, st, a):
    ps = [_handle(p, Promise, "async.race") for p in a["promises"]]
    if not ps:
        raise Fault("arg", "async.race: no computations")
    _need_async(ex, "async.race")

    async def run():
        try:
            while not any(p.outcome is not None for p in ps):
                await asyncio.wait([p.task for p in ps], return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            _cancel_all(ps)
            raise
        return next(i for i, p in enumerate(ps) if p.outcome is not None)
    return run()


def _cancel_all(ps):
    for p in ps:
        if p.outcome is None:
            p.settle(("cancelled",))
            if p.task is not None:
                p.task.cancel()


@_std("async.join", "{promises: List<Any>}")
def _op_join(rt, ex, st, a):
    """Every promise's value, in order; the first failure (in time) cancels the others and is the result."""
    ps = [_handle(p, Promise, "async.all") for p in a["promises"]]
    _need_async(ex, "async.all")

    async def run():
        try:
            return await join()
        except asyncio.CancelledError:
            _cancel_all(ps)                     # cancelled itself (a timeout, a race): its tasks end with it
            raise

    async def join():
        pending = [p for p in ps if p.outcome is None]
        while pending:
            failed = next((p for p in ps if p.outcome is not None and p.outcome[0] != "ok"), None)
            if failed is not None:
                break
            await asyncio.wait([p.task for p in pending], return_when=asyncio.FIRST_COMPLETED)
            pending = [p for p in ps if p.outcome is None]
        failed = next((p for p in ps if p.outcome is not None and p.outcome[0] != "ok"), None)
        if failed is not None:
            for p in ps:
                if p.outcome is None:
                    p.settle(("cancelled",))
                    p.task.cancel()
            return _outcome(failed)
        return [_outcome(p) for p in ps]
    return run()


@_std("async.sleep", "{seconds: Num}")
def _op_sleep(rt, ex, st, a):
    _need_async(ex, "async.sleep")
    if a["seconds"] < 0:
        raise Fault("arg", "async.sleep: seconds can't be negative")
    return asyncio.sleep(a["seconds"])


@_std("async.fail", "{error: Any}")
def _op_fail(rt, ex, st, a):
    from .values import FATAL
    e = a["error"]
    if type(e) is dict and type(e.get("code")) is str and e["code"] and e["code"] not in FATAL:
        raise Fault(e["code"], e.get("message") if type(e.get("message")) is str else "")
    raise Fault("failed", "a task failed")


@_std("async.timeout", "{seconds: Num}")
def _op_timeout(rt, ex, st, a):
    raise Fault("timeout", f"the computation took more than {a['seconds']} s")


# --------------------------------------------------------------------------------------------- pure natives

def _p_len(b):
    return len(_bytes(b, "bytes.len").data)


def _bytes(b, what):
    if not isinstance(b, Bytes):
        raise Fault("type", f"{what}: expected Bytes, got {describe(b)}")
    return b


def _p_text(b):
    try:
        return _bytes(b, "bytes.text").data.decode("utf-8")
    except UnicodeDecodeError:
        raise Fault("arg", "bytes.text: not UTF-8") from None


def _p_from_text(s):
    if type(s) is not str:
        raise Fault("type", f"bytes.from_text: expected a Str, got {describe(s)}")
    return Bytes(s.encode("utf-8", "surrogatepass"))


def _p_concat(bs):
    if type(bs) is not list:
        raise Fault("type", f"bytes.concat: expected a list of Bytes, got {describe(bs)}")
    return Bytes(b"".join(_bytes(b, "bytes.concat").data for b in bs))


def _index(v, what):
    if type(v) is not int or v < 0:
        raise Fault("type", f"{what}: expected a non-negative Int, got {describe(v)}")
    return v


def _p_slice(b, start, end):
    """The bytes from start up to end (both clamped to the length; end before start: empty)."""
    data = _bytes(b, "bytes.slice").data
    return Bytes(data[_index(start, "bytes.slice"):_index(end, "bytes.slice")])


def _p_find(b, needle, start):
    """some(index) of needle's first occurrence at or after start, or none."""
    i = _bytes(b, "bytes.find").data.find(_bytes(needle, "bytes.find").data, _index(start, "bytes.find"))
    return NONE if i < 0 else Tagged("some", i)


def _p_to_list(b):
    return list(_bytes(b, "bytes.to_list").data)


def _p_from_list(xs):
    if type(xs) is not list:
        raise Fault("type", f"bytes.from_list: expected a list of Ints, got {describe(xs)}")
    for x in xs:
        if type(x) is not int or not 0 <= x <= 255:
            raise Fault("arg", f"bytes.from_list: a byte is an Int from 0 to 255, got {describe(x)}")
    return Bytes(bytes(xs))


def _p_text_lossy(b):
    """The text, each invalid UTF-8 sequence (maximal subpart) replaced by U+FFFD."""
    return _bytes(b, "bytes.text_lossy").data.decode("utf-8", "replace")


def _p_uri(text):
    """A URI's parts (pure): {scheme, authority, path, query, fragment}, or err(message). Naming isn't existence,
    validity or authority."""
    if type(text) is not str:
        raise Fault("type", f"resource.uri: expected a Str, got {describe(text)}")
    try:
        u = urllib.parse.urlsplit(text)
    except ValueError as ex:
        return Tagged("err", str(ex))
    if not u.scheme:
        return Tagged("err", "a URI needs a scheme (scheme://authority/path)")
    return Tagged("ok", {"authority": u.netloc, "fragment": u.fragment, "path": urllib.parse.unquote(u.path),
                         "query": u.query, "scheme": u.scheme.lower()})


def _natives():
    from .host import REF
    n = lambda name, params, fn: Native(name, [(p, True) for p in params.split()], fn, False)
    out = {ns: {} for ns in STD_NAMESPACES}
    out["bytes"] = {"len": n("bytes.len", "b", _p_len), "text": n("bytes.text", "b", _p_text),
                    "from_text": n("bytes.from_text", "s", _p_from_text), "concat": n("bytes.concat", "bs", _p_concat),
                    "slice": n("bytes.slice", "b start end", _p_slice),
                    "find": n("bytes.find", "b needle start", _p_find),
                    "to_list": n("bytes.to_list", "b", _p_to_list),
                    "from_list": n("bytes.from_list", "xs", _p_from_list),
                    "text_lossy": n("bytes.text_lossy", "b", _p_text_lossy)}
    out["resource"] = {"uri": n("resource.uri", "text", _p_uri), "ref": REF}
    return out


# --------------------------------------------------------------------------------------------- the std env

_STD_CACHE = {}


def std_env():
    """The standard extension namespaces (Lisse records): natives, plus the modules in lisse/std/*.lis, evaluated once
    per process (their values are immutable and hold no runtime)."""
    if "env" in _STD_CACHE:
        return _STD_CACHE["env"]
    import lisse
    from .parser import parse_module
    from .core import prepare
    from .machine import Env
    natives = _natives()
    _std_ops()
    prim = {}                                   # per namespace: its std operations (the `native` record)
    for name, op in STD_OPS.items():
        ns, local = name.split(".", 1)
        prim.setdefault({"std": "stream"}.get(ns, ns), {})[local] = op.command
    prim["stream"].update({k: STD_OPS["std." + k].command for k in ("state", "get", "put")})
    prim.setdefault("watch", {})["first_change"] = STD_OPS["watch.first_change"].command
    prim.setdefault("ux", {}).update(_ux_natives())
    env = {}
    for ns in STD_NAMESPACES:
        record = dict(natives.get(ns, {}))
        path = os.path.join(STD_DIR, ns + ".lis")
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                e = prepare(parse_module(fh.read()))
            m = lisse.machine(env)
            mod = m.run(e, Env({"native": prim.get(ns, {})}, m.globals, top=True))
            record.update(mod)
        env[ns] = record
    env["extension"]["_bind1"] = lisse.machine(env).run(prepare(lisse.parse("(f, x) => () => f(x)")))
    env["extension"]["_framed"] = lisse.machine(env).run(prepare(lisse.parse(
        "(f, t, frame) => x => frame({token: t, computation: f(x)})")))
    env["extension"]["_as_provider_of"] = lisse.machine(env).run(prepare(lisse.parse(
        "(t, cmd) => m => cmd({token: t, computation: m})")))
    _STD_CACHE["env"] = env
    return env


# -------------------------------------------------------------------------------------------- the mixin

def _info_native(rt):
    """resource.info(type): what the domain snapshot says of a resource type (spec/composition.md §1.2)."""
    def info(t):
        if type(t) is not str:
            raise Fault("type", f"resource.info: expected a resource type (Str), got {describe(t)}")
        i = rt.rinfo.get(t)
        if i is None:
            return NONE
        ifaces = sorted({iface for (iface, rtype) in rt.registry.impls if rtype == t} | set(i.get("interfaces", ())))
        return Tagged("some", {"hierarchical": i.get("parent") is not None or t in rt.conv,
                               "identity": i.get("identity", "location"), "interfaces": ifaces,
                               "provider": i.get("provider", ""), "runtime": bool(i.get("runtime"))})
    return Native("resource.info", [("type", True)], info, False)


from .composition import Composition, HandleTable  # noqa: E402  (after the standard operations it builds on)


class Hosting(Composition):
    """Providers, contexts and execution with policies. Runtime.__init__ calls _hosting_init."""

    def _hosting_init(self, host):
        self.providers, self.ops, self.registry, self.rtypes = {}, {}, Registry(), {}
        self.rinfo, self.conv = {}, {}          # type -> its declaration; target type -> [(provider, source)]
        self.grants = {}                        # (provider id, local operation) -> its Context (runtime.grant)
        self.table = HandleTable()
        self._canon_cache, self._chain_cache = {}, {}
        self.audit = None
        self._own_host = host is None
        self._std_env = std_env()

    # ----------------------------------------------------------------------------------- administration
    def register(self, provider):
        """Install a provider (trusted, administrative): its operations appear in its namespace, its resource types
        join the domain, its implementations join the registry. Registering resets loaded modules."""
        from .host import Host, allow_all
        if not isinstance(provider, Provider) and not hasattr(provider, "manifest"):
            raise TypeError("register takes a lisse.Provider (or a process provider)")
        if not self._own_host:
            raise TypeError("this runtime was made with its own Host: providers need Runtime() without one")
        if provider.id in self.providers:
            raise ValueError(f"provider {provider.id!r} is already registered")
        if provider.namespace in STD_NAMESPACES or provider.namespace in _std_op_namespaces():
            raise ValueError(f"provider {provider.id!r}: {provider.namespace!r} is a standard namespace")
        for p in self.providers.values():
            if p.namespace == provider.namespace:
                raise ValueError(f"providers {p.id!r} and {provider.id!r} both use the namespace {p.namespace!r}")
        for rt in provider.resource_types:
            if rt in self.rtypes:
                raise ValueError(f"resource type {rt!r} is already defined by {self.rtypes[rt][0]}")
        self.providers[provider.id] = provider
        try:
            self._rebuild()
        except Exception:
            del self.providers[provider.id]
            self._rebuild()
            raise

    def prefer(self, interface, resource_type, provider_id):
        """Where several providers implement interface for resource_type: use this one (administrative)."""
        self.registry.prefer[(interface, resource_type)] = provider_id

    def create_context(self, principal, policy, approve=None):
        """An execution context (administrative): principal (a str), policy (a Lisse function or a Python callable:
        request -> allow | ask | deny; Lisse source text is evaluated here), approve(request) -> bool asked when a
        computation reaches sudo (None: elevation is never approved)."""
        if isinstance(policy, str):
            policy = self.run(policy)
        return Context(self, principal, policy, approve)

    def _rebuild(self):
        from .host import Host, allow_all
        domain = {}
        for p in self.providers.values():
            for rt, info in p.resource_types.items():
                domain[rt] = sorted(set(info["interfaces"]) | {rt})
        for p in self.providers.values():
            for rtype, iface, _ in p.implementations:
                if rtype in domain:
                    domain[rtype] = sorted(set(domain[rtype]) | {iface})
        host = Host(authorize=allow_all, domain=domain or None)
        ops, rtypes, registry = {}, {}, Registry()
        registry.prefer = self.registry.prefer
        pure_env = {}
        rinfo, conv = {HANDLE_TYPE: {"provider": "std", "parent": None, "runtime": True, "release": None,
                                     "identity": "object", "canonicalize": None, "interfaces": []}}, {}
        rtypes[HANDLE_TYPE] = ("std", None)
        for p in sorted(self.providers.values(), key=lambda p: p.id):
            for rt, info in p.resource_types.items():
                rtypes[rt] = (p.id, info["canonicalize"])
                rinfo[rt] = dict(info, provider=p.id)
            for c in getattr(p, "conversions", ()):
                if c["to"] not in p.resource_types:
                    raise ValueError(f"{p.id}: a conversion to {c['to']!r}, which isn't one of its resource types")
                conv.setdefault(c["to"], []).append((p.id, c["source"]))
            for n, e in sorted(p.effects.items()):
                full = f"{p.namespace}.{n}"
                host.command(full, e["input"], e["output"], handler=_never)
                ops[full] = Operation(full, p.id, e["action"], e["targets"], e["domain"], e["handler"],
                                      host.command_named(full), p.version, e["doc"], local=n,
                                      readonly=e.get("readonly", False))
            for n, e in sorted(p.pures.items()):
                pure_env.setdefault(p.namespace, {})[n] = _pure_native(f"{p.namespace}.{n}", e, host)
        self.host, self.ops, self.rtypes, self.registry = host, ops, rtypes, registry
        self.rinfo, self.conv = rinfo, conv
        self._canon_cache, self._chain_cache = {}, {}
        self._env = host.values()
        for ns, fns in pure_env.items():
            self._env.setdefault(ns, {}).update(fns)
        for ns, rec in self._std_env.items():
            if ns in self._env:
                raise ValueError(f"{ns!r} is a standard namespace")
            self._env[ns] = rec
        self._env["resource"] = dict(self._env["resource"], info=_info_native(self))
        for p in self.providers.values():
            if getattr(p, "composites", None):
                self._env.setdefault(p.namespace, {})       # a provider with only composites: filled in below
        import lisse
        from .modules import Modules
        self.machine = lisse.machine(self._env, self.poll)
        if self.modules is not None:
            self.modules = Modules(self.modules.loader, self._reserved, self._eval_module)
        for p in sorted(self.providers.values(), key=lambda p: p.id):     # composites see the whole environment
            for n, src in sorted(getattr(p, "composites", {}).items()):
                full = f"{p.namespace}.{n}"
                fn = self._composite(src, p.id, n, full)
                self._env[p.namespace][n] = fn
                ops[full] = Operation(full, p.id, full, (), False, fn, None, p.version, "", local=n)
        for p in sorted(self.providers.values(), key=lambda p: p.id):
            for rtype, iface, opmap in p.implementations:
                resolved = {}
                for k, local in opmap.items():
                    full = f"{p.namespace}.{local}"
                    if full not in ops:
                        raise ValueError(f"{p.id}: implements {iface} with {local!r}, which it doesn't declare")
                    resolved[k] = full
                registry.add(iface, rtype, p.id, resolved)

    # ----------------------------------------------------------------------------------------- deciding
    # Canonicalization and location chains (spec/composition.md §1) are generators yielding (fn, argument) for each
    # provider function they need (a canonicalizer, a parent function) and receiving its answer: driven
    # synchronously (_drive_g) or, under execute_async, awaiting a provider process's functions (_adrive_g). Both
    # functions are pure, so answers are cached per runtime (cleared on register).

    def _canon_g(self, ref, depth=0):
        from .host import RefValue
        from . import refs as R
        if depth > R.ID_DEPTH:
            raise Fault("denied", "a reference nests too deeply")
        entry = self.rtypes.get(ref.type)
        if entry is None:
            raise Fault("denied", f"{quote(ref.type)} is not a resource type of this host")
        k = (ref.type, R.key(ref.ref))
        hit = self._canon_cache.get(k)
        if hit is not None:
            return hit
        nid = yield from self._nested_canon_g(ref.ref, depth)
        canon = entry[1]
        if canon is None:
            out = nid
        else:
            try:
                raw = yield (canon, R.to_host(nid) if type(nid) is not str else nid)
                out = R.from_host(raw, f"the canonical {ref.type}")
            except Fault as f:
                if f.fatal:
                    raise
                raise Fault("denied", f"the reference {R.text(ref.ref)[:200]} isn't a valid {ref.type}: "
                            f"{f.message}") from None
            except Exception as ex:
                raise Fault("denied", f"the reference {R.text(ref.ref)[:200]} isn't a valid {ref.type}: "
                            f"{ex}") from None
            if out is None and ref.ref is not None:
                raise Fault("denied", f"the reference {R.text(ref.ref)[:200]} has no canonical {ref.type}")
            if R.nested(out) and R.key(R.nested(out)) != R.key(R.nested(nid)):
                # a canonicalizer may rewrite its own part of an id, never the references inside it
                raise Fault("denied", f"the canonical {ref.type} changed the references inside the id")
        v = RefValue(ref.type, out)
        if len(self._canon_cache) > 4096:
            self._canon_cache.clear()
        self._canon_cache[k] = v
        return v

    def _nested_canon_g(self, x, depth):
        from .host import RefValue
        t = type(x)
        if t is list:
            out = []
            for y in x:
                out.append((yield from self._nested_canon_g(y, depth)))
            return out
        if t is dict:
            out = {}
            for k in sorted(x):
                out[k] = yield from self._nested_canon_g(x[k], depth)
            return out
        if t is RefValue:
            return (yield from self._canon_g(x, depth + 1))
        return x

    def _chain_g(self, cref):
        """[cref, its parent, ...] for a canonical reference (nearest first, at most CHAIN_MAX)."""
        from . import refs as R
        k = (cref.type, R.key(cref.ref))
        hit = self._chain_cache.get(k)
        if hit is not None:
            return hit
        chain, seen, cur = [cref], {k}, cref
        while True:
            info = self.rinfo.get(cur.type, {})
            pf = info.get("parent")
            if pf is not None:
                try:
                    p = yield (pf, R.to_host(cur.ref) if type(cur.ref) is not str else cur.ref)
                except Exception as ex:
                    if isinstance(ex, Fault) and ex.fatal:
                        raise
                    raise Fault("denied", f"the parent of a {cur.type} couldn't be found: {ex}") from None
                if p is not None:
                    from .host import RefValue
                    if not isinstance(p, RefValue):
                        raise Fault("denied", f"the parent of a {cur.type} is a reference or nothing")
                    p = RefValue(p.type, R.from_host(p.ref, f"the parent of a {cur.type}"))
            elif cur.type in self.conv and type(cur.ref) is dict and isinstance(cur.ref.get("of"), _RefValue()):
                p = cur.ref["of"]          # a converted reference's default parent: its source
            else:
                p = None
            if p is None:
                break
            p = yield from self._canon_g(p)
            pk = (p.type, R.key(p.ref))
            if pk in seen:
                raise Fault("denied", f"the locations above a {cref.type} form a cycle")
            if len(chain) >= CHAIN_MAX:
                raise Fault("limit", f"a {cref.type} is more than {CHAIN_MAX} locations deep")
            seen.add(pk)
            chain.append(p)
            cur = p
        if len(self._chain_cache) > 4096:
            self._chain_cache.clear()
        self._chain_cache[k] = chain
        return chain

    def _locate_g(self, ref):
        c = yield from self._canon_g(ref)
        chain = yield from self._chain_g(c)
        return c, chain

    @staticmethod
    def _drive_g(g):
        send, exc = None, None
        while True:
            try:
                req = g.throw(exc) if exc is not None else g.send(send)
            except StopIteration as stop:
                return stop.value
            send = exc = None
            fn, arg = req
            try:
                send = fn(arg)
            except Exception as e:
                exc = e

    @staticmethod
    async def _adrive_g(g):
        send, exc = None, None
        while True:
            try:
                req = g.throw(exc) if exc is not None else g.send(send)
            except StopIteration as stop:
                return stop.value
            send = exc = None
            fn, arg = req
            try:
                aio = getattr(fn, "acanon", None) or getattr(fn, "aio", None)
                send = (await aio(arg)) if aio is not None else fn(arg)
            except Exception as e:
                exc = e

    def _canonical(self, ref, known=None):
        """A reference's validated identity: its type a known resource type, its id (and every reference nested in
        it) what the types' providers say is canonical. Anything else is refused (fault denied: fail closed). known:
        answers already obtained asynchronously ((type, id key) -> the canonical reference, or the exception)."""
        from . import refs as R
        if known is not None:
            out = known.get((ref.type, R.key(ref.ref)))
            if out is not None:
                if isinstance(out, BaseException):
                    raise out
                return out
        return self._drive_g(self._canon_g(ref))

    def _chain(self, cref):
        return self._drive_g(self._chain_g(cref))

    async def _aknown(self, refs):
        """Canonicalize (and locate) refs off the event loop: (type, id key) -> canonical reference or exception."""
        from . import refs as R
        known = {}
        for v in refs:
            k = (v.type, R.key(v.ref))
            if k not in known:
                try:
                    c, _ = await self._adrive_g(self._locate_g(v))
                    known[k] = c
                except Exception as e:
                    known[k] = e
        return known

    def _async_targets(self, op, args):
        """The target references of an invocation (to be canonicalized and located before it is decided, off the
        event loop when a provider process answers)."""
        from .host import RefValue
        return [args[t] for t in op.targets if isinstance(args.get(t), RefValue)]

    def _targets(self, op, args, known=None, actx=None):
        """args with the operation's target references replaced by their canonical identities, and those identities
        (what a policy sees and the handler receives). A runtime resource the deciding context can't use is refused
        like an invalid reference."""
        from .host import RefValue
        if not op.targets:
            return args, []
        args = dict(args)
        out = []
        for t in op.targets:
            v = args.get(t)
            if not isinstance(v, RefValue):
                raise Fault("type", f"{op.name}: {t} names the resource it acts on: a Ref, got {describe(v)}")
            try:
                v = self._canonical(v, known)
                self._usable(v, actx)
            except Fault as f:      # said as a policy's refusal: a refused client can't tell valid from invalid ids
                if f.fatal or f.code != "denied":
                    raise
                raise Fault("denied", refusal(op, "deny")) from None
            args[t] = v
            out.append(v)
        return args, out

    def _usable(self, cref, actx):
        """A runtime resource (and any nested in the id) must be in the handle table, usable by actx."""
        from . import refs as R
        for r in [cref] + R.nested(cref.ref):
            info = self.rinfo.get(r.type)
            if info is not None and info.get("runtime"):
                e = self.table.get(r)
                if e is None or not e.accessible(actx):
                    raise Fault("denied", f"no such {r.type} here")

    def _authority(self, ex, state):
        if state is not None and state.authority is not None:
            return state.authority
        return ex.context if isinstance(ex, Execution) else ex

    def _decide(self, ex, state, op, args, resources, action=None, secondary=False, via=(),
                hypothetical=False):
        """allow | ask | deny for one actual invocation: every policy of the deciding context and every restriction
        around it, intersected (any failure is deny), then ask is allowed inside an approved, unended elevation
        scope. The request (spec/extension.md §3, spec/composition.md §4) carries the locations, authority mode,
        provenance and, for a secondary access, `via`. hypothetical: asked without invoking (ux.availability), so
        the audit can tell it from a decision on an actual invocation."""
        ctx = self._authority(ex, state)
        policies = ([ctx.policy] if isinstance(ctx, Context) else []) + list(state.restrictions if state else ())
        elevated = bool(state and state.elevated())
        principal = ctx.principal if isinstance(ctx, Context) else (ctx if type(ctx) is str else None)
        if isinstance(ctx, Context) and ctx.closed:
            return self._audited("deny", principal, op, action, resources, state, secondary, via, hypothetical)
        if self._own_host and not isinstance(ctx, Context):
            # a runtime with providers and no context (None, a name, a dict...): no policy to decide, so nothing is
            # allowed; allowing everything takes an explicit rt.create_context(name, "auth.allow_all"). (A plain
            # Host's runtime: its authorize hook decides, after the restrictions here.)
            return self._audited("deny", principal, op, action, resources, state, secondary, via, hypothetical)
        if not policies:
            return self._audited("allow", principal, op, action, resources, state, secondary, via, hypothetical)
        try:
            locations = [self._chain(r) for r in resources]
        except Fault as f:
            if f.fatal:
                raise
            return self._audited("deny", principal, op, action, resources, state, secondary, via, hypothetical)
        request = {"action": action or op.action, "args": args, "elevated": elevated, "operation": op.name,
                   "readonly": bool(getattr(op, "readonly", False)),
                   "principal": principal, "provider": op.provider, "resources": list(resources),
                   "locations": locations, "authority": state.mode if state else "context",
                   "provenance": _provenance(state), "secondary": bool(secondary), "via": list(via)}
        d = "allow"
        for p in policies:          # the context's own policy first: past a refusal, no restriction sees the request
            d = intersect(d, evaluate_policy(self.machine, p, request))
            if d == "deny" or (d == "ask" and not elevated):
                return self._audited(d, principal, op, action, resources, state, secondary, via, hypothetical)
        if d == "ask" and elevated:
            d = "allow"
        return self._audited(d, principal, op, action, resources, state, secondary, via, hypothetical)

    def _audited(self, d, principal, op, action, resources, state, secondary, via, hypothetical=False):
        if self.audit is not None:
            try:
                self.audit({"principal": principal, "operation": op.name, "action": action or op.action,
                            "resources": list(resources), "decision": d,
                            "authority": state.mode if state else "context", "provenance": _provenance(state),
                            "secondary": bool(secondary), "via": list(via), "hypothetical": bool(hypothetical)})
            except Exception:
                pass
        return d

    # ---------------------------------------------------------------------------------------- execution
    def execute(self, plan, context=None, max_effects=None):
        """Run an Extension for `context` (a Context from create_context, or, for a plain Host, any value passed to
        its authorize). Returns its result or raises the Fault that stopped it. Asynchronous operations and handlers
        need execute_async."""
        ex = self._execution(context, max_effects, False)
        mode = ASYNC_EXECUTION.set(False)
        try:
            return to_host(self._drive_sync(steps(self.machine, plan), ex), self.poll)
        finally:
            try:
                self._end(ex)
            finally:
                ASYNC_EXECUTION.reset(mode)

    async def execute_async(self, plan, context=None, max_effects=None):
        """execute, awaiting asynchronous handlers and operations (tasks spawned by the computation run concurrently;
        all of them end with the execution)."""
        ex = self._execution(context, max_effects, True)
        # operations that would block (a provider process's exchange) give awaitables run off the event loop; the
        # tasks spawned by this execution inherit the setting (a task copies its context when it is created)
        mode = ASYNC_EXECUTION.set(True)
        try:
            return to_host(await self._drive_async(steps(self.machine, plan), ex), self.poll)
        finally:
            ASYNC_EXECUTION.set(False)          # the end's releases never wait (a busy provider queues them)
            try:
                waits = self._end(ex)
            finally:
                ASYNC_EXECUTION.reset(mode)
            for r in waits:
                try:
                    await r
                except Exception:
                    pass
            pending = [p.task for p in ex.tasks if p.task is not None and not p.task.done()]
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            for r in [w for w in ex.waits if w not in waits]:      # started by a task's cancel (a copy's abort)
                try:
                    await r
                except Exception:
                    pass

    def _execution(self, context, max_effects, is_async):
        from .runtime import _limit
        if context is not None and isinstance(context, Context) and context._runtime is not self:
            raise TypeError("this context belongs to another runtime")
        if isinstance(context, Context) and context.closed:
            raise TypeError("this context was closed")
        ex = Execution(context, _limit(max_effects))
        ex.is_async = is_async
        ex.rt = self
        return ex

    def _end(self, ex):
        """End an execution: its tasks cancelled, its handles closed, its streams released (a writer left open
        aborted). Gives the awaitables of asynchronous releases (execute_async awaits them)."""
        ex.done = True
        waits = list(ex.waits)              # releases already started (a cancelled copy's abort)
        for p in ex.tasks:
            if p.outcome is None:
                p.settle(("cancelled",))
            if p.task is not None and not p.task.done():
                p.task.cancel()
        for e in self.table.ending(("execution", ex)):
            waits.extend(self._release_entry(e))
        for h in ex.handles:
            if getattr(h, "promoted", False):
                continue                    # its lifetime is its context's now (handle.promote)
            if not isinstance(h, StreamHandle):
                if isinstance(h, Watch) and not h.closed:
                    h.release()
                h.closed = True             # watches and state end with their execution too
            elif not h.closed:
                h.closed = True
                try:
                    # a writer the program didn't close wasn't finished (a copy failed half-way): abandon it, never
                    # commit it; a reader is just released
                    if h.direction == "writer":
                        abort = getattr(h.end, "abort", None)
                        r = abort() if abort is not None else None
                    else:
                        r = h.end.close()
                    if inspect.isawaitable(r):
                        if ex.is_async:
                            waits.append(r)     # awaited by execute_async: an asynchronous abort still runs
                        elif hasattr(r, "close"):
                            r.close()
                except Exception:
                    pass
        return waits

    def _spawn(self, ex, m, state):
        p = Promise(ex)
        ex.tasks.append(p)

        async def run():
            try:
                v = await self._drive_async(steps(self.machine, m, state), ex)
                p.settle(("ok", v))
            except Fault as f:
                p.settle(("err", f))
            except asyncio.CancelledError:
                p.settle(("cancelled",))
        p.task = asyncio.get_running_loop().create_task(run())
        return p

    def _drive_sync(self, gen, ex):
        from .runtime import _advance, _Done, _internal
        send = throw = None
        while True:
            req = _advance(gen, send, throw)
            if isinstance(req, _Done):
                return req.value
            send = throw = None
            try:
                try:
                    if isinstance(req, Approval):
                        r = self._approve(req, ex)
                    else:
                        r = self._request(req, ex)
                    if inspect.isawaitable(r):
                        if hasattr(r, "close"):
                            r.close()
                        raise Fault("unsupported", f"{getattr(req, 'name', 'sudo')} is asynchronous: use "
                                    "execute_async")
                    send = r
                except Fault:
                    raise
                except Exception as e:
                    raise _internal(e) from e
            except Fault as f:
                throw = f

    async def _drive_async(self, gen, ex):
        from .runtime import _advance, _Done, _internal
        send = throw = None
        try:
            while True:
                req = _advance(gen, send, throw)
                if isinstance(req, _Done):
                    return req.value
                send = throw = None
                try:
                    try:
                        if isinstance(req, Approval):
                            r = self._approve(req, ex)
                        else:
                            r = self._request(req, ex)
                        if inspect.isawaitable(r):
                            r = await r
                        send = r
                    except Fault:
                        raise
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        raise _internal(e) from e
                except Fault as f:
                    throw = f
        finally:
            gen.close()

    def _approve(self, req, ex):
        ctx = ex.context
        if not isinstance(ctx, Context) or ctx.approve is None:
            return False
        try:
            effects = to_host(self.machine.call(S.LIB["effects"], [req.plan]), self.poll)
        except Fault as f:
            if f.fatal:
                raise
            effects = {"known": [], "dynamic": True}
        request = {"principal": ctx.principal, "operation": "sudo", "effects": effects}
        try:
            r = ctx.approve(request)
        except Exception:
            return False
        if inspect.isawaitable(r):
            async def fin():
                try:
                    return (await r) is True
                except Exception:
                    return False
            return fin()
        return r is True

    def _request(self, req, ex):
        """One invocation: budget, poll, then a standard operation, a provider's operation (decided by the context)
        or a plain Host's command. Returns the result or a coroutine giving it."""
        from .runtime import host_fault
        from .host import HostCall
        if ex.done:
            raise Fault("cancelled", "the execution has ended")
        ex.count += 1
        if ex.max is not None and ex.count > ex.max:
            raise Fault("effects", f"the plan tried more than {ex.max} invocations (the embedder's limit)")
        if self.poll is not None:
            self.poll()
        std = STD_OPS.get(req.name)
        if std is not None:
            args = self.machine.call(T.CHECK, [req.args, std.command.input, f"{req.name}: input"])
            return std.handler(self, ex, req.state, args)
        cmd = self.host.command_named(req.name) if self.host is not None else None
        if cmd is None:
            raise Fault("no_command", f"this host has no command {req.name}")
        args = self.machine.call(T.CHECK, [req.args, cmd.input, f"{req.name}: input"])
        op = self.ops.get(req.name)
        if op is None:                                  # a plain Host's command
            op = Operation(req.name, "", req.name, (), False, None, cmd)
            from .host import RefValue
            resources = [v for _, v in sorted(args.items()) if isinstance(v, RefValue)]
            self._check(ex, req.state, op, args, resources)
            try:
                r = self.host.invoke(HostCall(req.name, to_host(args, self.poll), ex.context))
            except Fault as f:
                raise host_fault(f) from None
            return self._finish(cmd, r, req.name, None, ex)
        if op.command is None:
            raise Fault("no_command", f"{req.name} is a composite: call it as a function")
        if ex.is_async:
            pre = self._async_targets(op, args)
            if pre:
                async def canonical_first():
                    known = await self._aknown(pre)
                    r = self._invoke(ex, req, cmd, op, args, known)
                    return (await r) if inspect.isawaitable(r) else r
                return canonical_first()
        return self._invoke(ex, req, cmd, op, args)

    def _invoke(self, ex, req, cmd, op, args, known=None):
        from .runtime import host_fault
        args, resources = self._targets(op, args, known, self._authority(ex, req.state))
        self._check(ex, req.state, op, args, resources)
        kwargs = {k: v.data if isinstance(v, Bytes) else to_host(v, self.poll) for k, v in args.items()}
        auth = Auth(op, (args, resources), req.state, ex.context)
        ectx = EffectContext(self, ex, op, req.state)
        try:
            r = op.handler(ectx, **kwargs)
        except Fault as f:
            raise host_fault(f) from None
        except Exception as e:
            raise Fault("failed", f"{req.name} failed: {type(e).__name__}: {e}") from e
        return self._finish(cmd, r, req.name, (ex, auth), ex)

    def _check(self, ex, state, op, args, resources):
        d = self._decide(ex, state, op, args, resources)
        if d == "deny":
            raise Fault("denied", refusal(op, d))
        if d == "ask":
            raise Fault("denied", refusal(op, d))

    def _finish(self, cmd, r, name, live, ex):
        from .runtime import host_fault
        if inspect.isawaitable(r) and not ex.is_async:
            if hasattr(r, "close"):
                r.close()
            raise Fault("internal", f"{name}'s handler is asynchronous: use execute_async")
        if inspect.isawaitable(r):
            async def fin():
                try:
                    v = await r
                except Fault as f:
                    raise host_fault(f) from None
                except Exception as e:
                    raise Fault("failed", f"{name} failed: {type(e).__name__}: {e}") from e
                return self._result(cmd, v, live)
            return fin()
        return self._result(cmd, r, live)

    def _result(self, cmd, r, live):
        if live is not None:
            ex, auth = live
            if isinstance(r, StreamHandle):
                # a host stream given to the provider, handed back: the caller gets that stream (no copy)
                if not ex.sees(r):
                    raise Fault("contract", f"{cmd.name}: output (the host's fault): a stream it wasn't given")
                return self.machine.call(self._std_env["stream"]["reader_of" if r.direction == "reader" else
                                                                  "writer_of"], [r])
            if isinstance(r, Watch) and ex.sees(r):
                return r
            if isinstance(r, (Reader, Writer)):
                h = ex.own(StreamHandle(r, auth, "reader" if isinstance(r, Reader) else "writer"))
                fn = self._std_env["stream"]["reader_of" if isinstance(r, Reader) else "writer_of"]
                return self.machine.call(fn, [h])
            if isinstance(r, Cell):
                return ex.own(Watch(r, auth))
            if isinstance(r, (bytes, bytearray)):
                r = Bytes(r)
            if isinstance(r, Bytes):
                return self.machine.call(T.CHECK, [r, cmd.output, f"{cmd.name}: output (the host's fault)"])
        v = from_host(self.machine, r, cmd.output, f"{cmd.name}: output")
        v = self.machine.call(T.CHECK, [v, cmd.output, f"{cmd.name}: output (the host's fault)"])
        if live is not None:
            self._adopt(live[1].op.provider, v, live[0], live[1].state)
        return v


def _never(call):
    raise Fault("internal", "a provider's operation is run by the runtime, not through the Host")


def _pure_native(name, e, host):
    from .host import read_type
    env = {"ref": host.values().get("ref"), "Ref": host.values().get("Ref")} if host.domain else None
    it = read_type(e["input"], f"{name}: input", env)
    ot = read_type(e["output"], f"{name}: output", env)
    fn = e["handler"]
    fields = list(it.args[0]) if it.ctor == "Record" else []

    def gen(*args):
        from .machine import Call
        rec = dict(zip(fields, args))
        rec = yield Call(T.CHECK, [rec, it, f"{name}: input"])
        try:
            out = fn(**{k: to_host(v) for k, v in rec.items()})
        except Fault:
            raise
        except Exception as ex:
            raise Fault("failed", f"{name} failed: {type(ex).__name__}: {ex}") from ex
        v = _Reader(None, name).any(out, f"{name}: output", 0) if not isinstance(out, (bytes, Bytes)) else \
            (out if isinstance(out, Bytes) else Bytes(out))
        return (yield Call(T.CHECK, [v, ot, f"{name}: output"]))
    return Native(name, [(f, k not in it.args[1]) for f, k in zip(fields, fields)], gen, True)
