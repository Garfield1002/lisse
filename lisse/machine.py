"""The evaluator: a CEK-style machine over the canonical AST (spec/core.md §evaluation).

The continuation is an explicit stack of frames, so
  * a call in tail position replaces the current state instead of growing the stack (proper tail calls);
  * non-tail recursion is limited by memory, never by Python's call stack.

Natives that need to call Lisse functions (map, filter, attempt, check, ...) are Python generators: they yield
Call(f, args) or Eval(expr, env) requests and receive the result; the machine keeps the suspended generator in a
frame. A fault unwinds the stack; each suspended generator on the way gets it thrown in (that is how attempt
catches). A generator, or a plain native, may finish with TailCall/TailEval to continue in tail position.

There is no fuel: termination is not guaranteed. An embedder may pass `poll`, a function called every POLL_EVERY
steps, which may raise Fault("cancelled", ...) (fatal: nothing catches it) to stop an evaluation.

A run may also be sliced (call_sliced, resume): at the same points, once the clock passes the run's deadline, the
machine stops and gives a Paused, its whole state (the stack is explicit), which resume continues later. That is how
an asynchronous executor lets other work run during long pure computations (cooperative scheduling, spec/embedding.md
§5). Only the outermost run of a call_sliced pauses: a run nested inside a native (machine.call from host code) runs
to completion, since the host frames above it can't be suspended.
"""

from time import monotonic

from .values import _RUNNING, Fault, Tagged, Closure, Native, Partial, Param, NOPAY, ABSENT, describe, quote
from .core import Global

POLL_EVERY = 1024


class Paused:
    """A sliced run stopped at its deadline: the loop's registers and stack, continued by Machine.resume."""
    __slots__ = ("regs", "stack")

    def __init__(self, regs, stack):
        self.regs, self.stack = regs, stack

    def close(self):
        """Abandon the run: close its suspended generators, innermost first (their cleanups run now)."""
        stack, self.stack = self.stack or [], None
        for fr in reversed(stack):
            if type(fr) is GenF:
                try:
                    fr.gen.close()
                except Exception:
                    pass


class Env:
    """A scope frame. top: the frame where Global identifiers (names no local binder binds) are looked up: a frame
    made with top=True (the host's and the run's environments) is its own; a local frame inherits its parent's, so
    a closure resolves globals in the environment it was made in, lexically."""
    __slots__ = ("vars", "parent", "top")

    def __init__(self, vars_, parent, top=False):
        self.vars, self.parent = vars_, parent
        self.top = self if (top or parent is None) else parent.top


UNINIT = object()     # a letrec name before its initializer has returned


def lookup(env, name):
    while env is not None:
        vs = env.vars
        if name in vs:
            v = vs[name]
            if v is UNINIT:
                raise Fault("uninitialized", f"{quote(name)} is read before its recursive definition is complete")
            return v
        env = env.parent
    raise Fault("unbound", f"unbound name {quote(name)}")


# ------------------------------------------------------------------------------------------------------- requests

class Call:
    __slots__ = ("fn", "args", "named")

    def __init__(self, fn, args, named=None):
        self.fn, self.args, self.named = fn, args, named


class Eval:
    __slots__ = ("expr", "env")

    def __init__(self, expr, env):
        self.expr, self.env = expr, env


class TailCall(Call):
    __slots__ = ()


class TailEval(Eval):
    __slots__ = ()


# --------------------------------------------------------------------------------------------------------- frames

class AppF:
    __slots__ = ("e", "env", "vals")

    def __init__(self, e, env):
        self.e, self.env, self.vals = e, env, []


class RecF:
    __slots__ = ("e", "keys", "env", "acc", "i")

    def __init__(self, e, keys, env):
        self.e, self.keys, self.env, self.acc, self.i = e, keys, env, {}, 0


class IfF:
    __slots__ = ("e", "env")

    def __init__(self, e, env):
        self.e, self.env = e, env


class LetF:
    __slots__ = ("e", "keys", "env", "acc", "i")

    def __init__(self, e, keys, env):
        self.e, self.keys, self.env, self.acc, self.i = e, keys, env, {}, 0


class LetrecF:
    __slots__ = ("e", "keys", "env", "i")

    def __init__(self, e, keys, env):
        self.e, self.keys, self.env, self.i = e, keys, env, 0


class MatchF:
    __slots__ = ("e", "env")

    def __init__(self, e, env):
        self.e, self.env = e, env


class GenF:
    __slots__ = ("gen",)

    def __init__(self, gen):
        self.gen = gen


EVAL, RET, APPLY = 0, 1, 2


def make_closure(e, env):
    params = []
    for p in e[1]:
        if isinstance(p, str):
            params.append(Param(p))
        else:
            params.append(Param(p["name"], p.get("type", ABSENT), p.get("default", ABSENT)))
    ret = e[3].get("returns", ABSENT) if len(e) == 4 else ABSENT
    return Closure(params, e[2], ret, env, e)


def fn_name(f):
    if isinstance(f, Native):
        return f.name
    if isinstance(f, Partial):
        return fn_name(f.fn)
    name = getattr(f, "name", None)          # a host command
    return name if type(name) is str else "function"


def native_args(f, pos, named):
    """Arrange a native's arguments by its parameter list (positional fill the unbound parameters in order)."""
    params = f.params
    if named:
        names = {n for n, _ in params}
        for k in named:
            if k not in names:
                raise Fault("arg", f"{f.name} has no parameter {quote(k)}")
    out, i = [], 0
    for name, required in params:
        if named and name in named:
            out.append(named[name])
        elif i < len(pos):
            out.append(pos[i])
            i += 1
        elif required:
            raise Fault("arity", f"{f.name}: missing argument {name}")
        else:
            out.append(NOPAY)
    if i < len(pos):
        if f.rest:
            out.append(list(pos[i:]))
            return out
        raise Fault("arity", f"{f.name}: too many arguments ({len(pos)} given)")
    if f.rest:
        out.append([])
    return out


class Machine:
    """One evaluation context: the global environment (standard library under the host's names) and hooks.
    check(value, type, label) is the contract function, conforms(value, type) the matching predicate: both natives
    supplied by the standard library."""

    def __init__(self, globals_env, poll=None):
        self.globals = globals_env
        self.poll = poll
        self.check = None
        self.conforms = None
        self.steps = 0              # evaluation steps so far (all runs): poll is called every POLL_EVERY

    # ------------------------------------------------------------------------------------------- the main loop

    def run(self, expr, env=None):
        """Evaluate a prepared expression. Raises Fault."""
        # the run's own top frame: free names resolve here (then in env and above), never in another run's scope
        top = Env({}, env or self.globals, top=True)
        try:
            return self._run(EVAL, expr, top, None, None)
        except Fault:
            raise
        except RecursionError:
            raise Fault("internal", "host stack exhausted (a bug: evaluation must not recurse)")
        except Exception as ex:     # only faults leave the evaluator
            raise Fault("internal", f"internal error ({type(ex).__name__}: {ex})") from ex

    def call(self, f, args, named=None):
        """Apply a Lisse function to arguments (from the host)."""
        try:
            return self._run(APPLY, None, None, f, (list(args), named))
        except Fault:
            raise
        except Exception as ex:
            raise Fault("internal", f"internal error ({type(ex).__name__}: {ex})") from ex

    def call_sliced(self, f, args, deadline):
        """call, stopping once time.monotonic() passes `deadline` (checked every POLL_EVERY steps): gives the result,
        or a Paused to pass to resume."""
        try:
            return self._run(APPLY, None, None, f, (list(args), None), deadline=deadline)
        except Fault:
            raise
        except Exception as ex:
            raise Fault("internal", f"internal error ({type(ex).__name__}: {ex})") from ex

    def resume(self, paused, deadline):
        """Continue a Paused run until it ends (its result) or passes the new deadline (a Paused again)."""
        stack, paused.stack = paused.stack, None
        if stack is None:
            raise Fault("internal", "this paused run was already resumed")
        mode, e, env, fn, args, named, val = paused.regs
        try:
            return self._run(mode, e, env, fn, (args, named), stack, val, deadline)
        except Fault:
            raise
        except Exception as ex:
            raise Fault("internal", f"internal error ({type(ex).__name__}: {ex})") from ex

    def _run(self, mode, e, env, fn, argpack, stack=None, val=None, deadline=None):
        prev = getattr(_RUNNING, "poll", None)
        _RUNNING.poll = self.poll
        try:
            return self._loop(mode, e, env, fn, argpack, stack, val, deadline)
        finally:
            _RUNNING.poll = prev

    def _loop(self, mode, e, env, fn, argpack, stack=None, val=None, deadline=None):
        if stack is None:
            stack = []
        args, named = argpack if argpack else (None, None)
        steps = self.steps          # shared by every run of this machine: short runs (continuations) still poll
        poll = self.poll
        # the next check point (a multiple of POLL_EVERY), or never: one comparison per step
        check = steps - steps % POLL_EVERY + POLL_EVERY if (poll is not None or deadline is not None) else -1
        while True:
            try:
                while True:
                    steps += 1
                    if steps == check:
                        check += POLL_EVERY
                        if poll is not None:
                            poll()
                        if deadline is not None and monotonic() >= deadline:
                            self.steps = steps
                            return Paused((mode, e, env, fn, args, named, val), stack)
                    if mode == EVAL:
                        t = type(e)
                        if t is Global:
                            val = lookup(env.top, e)
                            mode = RET
                        elif t is str:
                            val = lookup(env, e)
                            mode = RET
                        elif t is list:
                            h = e[0]
                            if h == "quote":
                                val = e[1]
                                mode = RET
                            elif h == "if":
                                stack.append(IfF(e, env))
                                e = e[1]
                            elif h == "fn":
                                val = make_closure(e, env)
                                mode = RET
                            elif h == "let":
                                keys = list(e[1])
                                if keys:
                                    stack.append(LetF(e, keys, env))
                                    e = e[1][keys[0]]
                                else:
                                    e = e[2]
                            elif h == "letrec":
                                keys = list(e[1])
                                env = Env({k: UNINIT for k in keys}, env)
                                if keys:
                                    stack.append(LetrecF(e, keys, env))
                                    e = e[1][keys[0]]
                                else:
                                    e = e[2]
                            elif h == "match":
                                stack.append(MatchF(e, env))
                                e = e[1]
                            else:
                                # fast path: every part is a name or a scalar (no frame needed)
                                vals = []
                                for x in e:
                                    tx = type(x)
                                    if tx is Global:
                                        vals.append(lookup(env.top, x))
                                    elif tx is str:
                                        vals.append(lookup(env, x))
                                    elif tx is list or tx is dict:
                                        vals = None
                                        break
                                    else:
                                        vals.append(x)
                                if vals is None:
                                    stack.append(AppF(e, env))
                                    e = h
                                else:
                                    fn, args, named = vals[0], vals[1:], None
                                    mode = APPLY
                        elif t is dict:
                            if e:
                                keys = list(e)
                                stack.append(RecF(e, keys, env))
                                e = e[keys[0]]
                            else:
                                val = {}
                                mode = RET
                        else:
                            val = e
                            mode = RET
                    elif mode == RET:
                        if not stack:
                            self.steps = steps
                            return val
                        fr = stack[-1]
                        t = type(fr)
                        if t is AppF:
                            vals = fr.vals
                            vals.append(val)
                            n = len(vals)
                            if n < len(fr.e):
                                e, env = fr.e[n], fr.env
                                mode = EVAL
                            else:
                                stack.pop()
                                fn, args, named = vals[0], vals[1:], None
                                mode = APPLY
                        elif t is RecF:
                            fr.acc[fr.keys[fr.i]] = val
                            fr.i += 1
                            if fr.i < len(fr.keys):
                                e, env = fr.e[fr.keys[fr.i]], fr.env
                                mode = EVAL
                            else:
                                stack.pop()
                                val = fr.acc
                        elif t is IfF:
                            stack.pop()
                            if val is True:
                                e = fr.e[2]
                            elif val is False:
                                e = fr.e[3]
                            else:
                                raise Fault("type", f"if: the condition must be a Bool, got {describe(val)}")
                            env = fr.env
                            mode = EVAL
                        elif t is LetF:
                            fr.acc[fr.keys[fr.i]] = val
                            fr.i += 1
                            if fr.i < len(fr.keys):
                                e, env = fr.e[1][fr.keys[fr.i]], fr.env
                            else:
                                stack.pop()
                                e, env = fr.e[2], Env(fr.acc, fr.env)
                            mode = EVAL
                        elif t is LetrecF:
                            fr.env.vars[fr.keys[fr.i]] = val
                            fr.i += 1
                            if fr.i < len(fr.keys):
                                e = fr.e[1][fr.keys[fr.i]]
                            else:
                                stack.pop()
                                e = fr.e[2]
                            env = fr.env
                            mode = EVAL
                        elif t is MatchF:
                            stack.pop()
                            gen = self._match(val, fr.e, fr.env)
                            stack.append(GenF(gen))
                            mode, e, env, fn, args, named, val = self._resume(stack, gen, None)
                        elif t is GenF:
                            mode, e, env, fn, args, named, val = self._resume(stack, fr.gen, val)
                        else:
                            raise Fault("internal", f"unknown frame {t.__name__}")
                    else:   # APPLY
                        t = type(fn)
                        if t is Closure:
                            if fn.simple and not named:
                                ps = fn.params
                                if len(args) != len(ps):
                                    raise Fault("arity", f"expected {len(ps)} argument{'s' if len(ps) != 1 else ''}, "
                                                f"got {len(args)}")
                                vs = {}
                                for p, a in zip(ps, args):
                                    if p.name != "_":
                                        vs[p.name] = a
                                e, env = fn.body, Env(vs, fn.env)
                                mode = EVAL
                            else:
                                gen = self._bind(fn, args, named)
                                stack.append(GenF(gen))
                                mode, e, env, fn, args, named, val = self._resume(stack, gen, None)
                        elif t is Native:
                            argv = args if (not named and not fn.rest and len(args) == len(fn.params)) \
                                else native_args(fn, args, named)
                            if fn.gen:
                                gen = fn.impl(*argv)
                                stack.append(GenF(gen))
                                mode, e, env, fn, args, named, val = self._resume(stack, gen, None)
                            else:
                                mode, e, env, fn, args, named, val = self._result(fn.impl(*argv))
                        elif t is Partial:
                            if named:
                                for k in named:
                                    if k in fn.bound:
                                        raise Fault("rebind", f"{quote(k)} is already bound")
                                named = {**fn.bound, **named}
                            else:
                                named = fn.bound
                            fn = fn.fn
                        else:
                            ap = getattr(fn, "apply", None)
                            if ap is None:
                                raise Fault("type", f"can't call {describe(fn)}")
                            mode, e, env, fn, args, named, val = self._result(ap(self, args, named))
            except Fault as fault:
                self.steps = steps
                if fault.fatal:
                    raise
                # unwind to the nearest suspended generator that handles the fault
                while True:
                    if not stack:
                        raise fault
                    fr = stack.pop()
                    if type(fr) is not GenF:
                        continue
                    stack.append(fr)
                    try:
                        mode, e, env, fn, args, named, val = self._resume(stack, fr.gen, None, fault)
                        break
                    except Fault as f2:
                        if f2.fatal:
                            raise
                        fault = f2       # _resume has popped the generator's frame

    # ---------------------------------------------------------------------------------------- generator frames

    @staticmethod
    def _result(r):
        t = type(r)
        if t is TailCall:
            return APPLY, None, None, r.fn, list(r.args), r.named, None
        if t is TailEval:
            return EVAL, r.expr, r.env, None, None, None, None
        return RET, None, None, None, None, None, r

    def _resume(self, stack, gen, value, fault=None):
        """Send a value (or throw a fault) into the generator on top of the stack; act on what it does next."""
        try:
            req = gen.throw(fault) if fault is not None else gen.send(value)
        except StopIteration as stop:
            stack.pop()
            return self._result(stop.value)
        except Fault:
            stack.pop()
            raise
        t = type(req)
        if t is Call:
            return APPLY, None, None, req.fn, list(req.args), req.named, None
        if t is Eval:
            return EVAL, req.expr, req.env, None, None, None, None
        raise Fault("internal", f"a native yielded {type(req).__name__}")

    # ---------------------------------------------------------------------------------------- calls and match

    def _bind(self, f, pos, named):
        """Apply a closure with defaults, contracts or named arguments: bind parameters left to right, each default
        and type evaluated in the closure's scope extended with the earlier parameters."""
        params = f.params
        named = named or {}
        names = {p.name for p in params if p.name != "_"}
        for k in named:
            if k not in names:
                raise Fault("arg", f"no parameter {quote(k)}")
        free = sum(1 for p in params if p.name not in named or p.name == "_")
        if len(pos) > free:
            raise Fault("arity", f"expected at most {free} argument{'s' if free != 1 else ''}, got {len(pos)}")
        env = Env({}, f.env)
        i = 0
        for p in params:
            if p.name != "_" and p.name in named:
                v = named[p.name]
            elif i < len(pos):
                v = pos[i]
                i += 1
            elif p.default is not ABSENT:
                v = yield Eval(p.default, env)
            else:
                raise Fault("arity", f"missing argument {p.name}")
            if p.type is not ABSENT:
                t = yield Eval(p.type, env)
                v = yield Call(self.check, [v, t, f"parameter {p.name}"])
            if p.name != "_":
                env.vars[p.name] = v
        if f.ret is ABSENT:
            return TailEval(f.body, env)
        r = yield Eval(f.body, env)
        t = yield Eval(f.ret, env)
        return (yield Call(self.check, [r, t, "the result"]))

    def _match(self, v, e, env):
        from .values import equal, kind
        for pat, body in e[2:]:
            binds = {}
            work = [(pat, v)]
            ok = True
            while work and ok:
                p, x = work.pop()
                tp = type(p)
                if tp is str:
                    if p != "_":
                        binds[p] = x
                elif tp is dict:
                    if type(x) is not dict or any(k not in x for k in p):
                        ok = False
                    else:
                        work.extend(reversed([(p[k], x[k]) for k in p]))
                elif tp is list:
                    h = p[0]
                    if h == "quote":
                        ok = _data_equal(p[1], x)
                    elif h == "list":
                        if type(x) is not list or len(x) != len(p) - 1:
                            ok = False
                        else:
                            work.extend(reversed(list(zip(p[1:], x))))
                    elif h == "tag":
                        if type(x) is not Tagged or x.tag != p[1]:
                            ok = False
                        elif len(p) == 3:
                            if not x.has_value:
                                ok = False
                            else:
                                work.append((p[2], x.value))
                    elif h == "check":
                        t = yield Eval(p[1], env)
                        r = yield Call(self.conforms, [x, t])
                        if r is True:
                            work.append((p[2], x))
                        else:
                            ok = False
                    else:   # as
                        binds[p[1]] = x
                        work.append((p[2], x))
                else:       # a scalar literal
                    ok = kind(p) == kind(x) and equal(p, x)
            if ok:
                return TailEval(body, Env(binds, env) if binds else env)
        raise Fault("no_match", f"no pattern matches {describe(v)}")


def _data_equal(d, x):
    """A quoted datum against a value: equal, or not (a function or plan inside x is simply not equal)."""
    from .values import equal
    try:
        return equal(d, x)
    except Fault as f:
        if f.code == "no_equality":
            return False
        raise
