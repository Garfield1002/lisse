"""The embedding API (spec/embedding.md).

    from lisse import Runtime, Host

    host = Host(authorize=lambda call: call.context == "alice")      # decides every actual invocation

    @host.command("files.read", input="{path: Str}", output="Str")
    def read(call):
        return open(call.args["path"]).read()

    rt = Runtime(host)
    plan = rt.evaluate(rt.parse('do { t <- files.read({path: "notes.md"}); upper(t) }'))   # performs nothing
    rt.inspect(plan)                         # {"known": [{"cmd": "files.read", ...}], "dynamic": True}
    rt.execute(plan, context="alice")        # runs it: every invocation authorized for "alice"
    await rt.execute_async(plan, context="alice")      # the same, for handlers that are coroutines

Parsing, pure evaluation, inspection and execution are separate calls; only `execute` reaches a handler.
Cancellation and limits are the embedder's: `poll` is called regularly during evaluation and execution and may raise
`Fault("cancelled", ...)` (nothing in Lisse catches it); `max_effects` caps the invocations one execution performs
(fault `effects`, also uncatchable). There is no fuel: without a poll, a non-terminating program runs forever.
"""

import inspect

from .values import Fault
from . import stdlib as S
from . import types as T
from .plans import steps, Invocation, from_host, to_host
from .host import Host, HostCall
from .machine import Env


class Runtime:
    """host: a Host (or None: no commands). Its environment (namespaces, domain) is read once, here."""

    def __init__(self, host=None, poll=None, modules=None):
        """modules: a loader, name -> module source (str), module envelope or None (spec/modules.md); e.g.
        lisse.DirectoryLoader(path) or lisse.DictLoader({...}). Without one, there are no modules."""
        import lisse
        from .modules import Modules
        if host is not None and not isinstance(host, Host):
            raise TypeError("host must be a lisse.Host")
        self.host = host
        self.poll = poll
        self._env = host.values() if host is not None else {}
        self.machine = lisse.machine(self._env, poll)
        self.modules = None if modules is None else Modules(modules, self._reserved, self._eval_module, poll)

    def _reserved(self, name):
        return name in self._env or name in S.LIB or name.startswith("lisse:")

    def _eval_module(self, e, bindings):
        return self.machine.run(e, Env(bindings, self.machine.globals, top=True) if bindings else None)

    def load_module(self, name):
        """The record of module `name` (loading it, and what it needs, once per runtime). Fault module if it can't
        be found or loaded (no such module, a parse error, a dependency cycle, a conflict: a module above it, as
        `a` is for `a.b`, is a conflict here as it is in a program reading `a.b.x`)."""
        from .modules import valid_name, module_fault
        if self.modules is None:
            raise module_fault("this runtime has no module loader")
        if not valid_name(name) or self._reserved(name.split(".")[0]):
            raise module_fault(f"not a module name: {str(name)[:100]!r}")
        return to_host(self.modules.module(name), self.poll)

    def module_dependencies(self):
        """{name: [module names it reads]} for the modules loaded so far."""
        return {} if self.modules is None else {k: list(v) for k, v in self.modules.deps.items()}

    # ----------------------------------------------------------------------------------------------- pure steps

    def parse(self, src):
        """Surface source -> canonical AST (raises lisse.ParseError)."""
        import lisse
        return lisse.parse(src)

    def evaluate(self, expr, values=None):
        """Evaluate a canonical expression (a record expression is a record, even one with a `lisse` key). Pure: a
        plan it produces is only a description. values: extra free names (Lisse values)."""
        from .core import prepare, CoreError
        try:
            e = prepare(expr)
        except CoreError as ex:
            raise Fault("bad_core", str(ex))
        bind = {}
        if values:
            if not all(type(k) is str and k for k in values):
                raise Fault("arg", "value names are non-empty strings")
            clash = sorted(k for k in values if k in S.LIB or k.startswith("lisse:"))
            if clash:
                raise Fault("arg", f"values can't redefine standard names: {', '.join(clash[:5])}")
            bind.update(values)
        if self.modules is not None:
            plans, needed = self.modules.plan(e, exclude=bind)
            self.modules.load(needed)
            bind.update(self.modules.bindings(plans))
        return to_host(self.machine.run(e, Env(bind, self.machine.globals, top=True) if bind else None),
                       self.poll)

    def evaluate_program(self, program, values=None):
        """Evaluate a program envelope {"lisse": 1, "expr": ...} (fault bad_core if it isn't one)."""
        import lisse
        try:
            lisse.load_program(program)              # validates the envelope and the expression
        except lisse.CoreError as ex:
            raise Fault("bad_core", str(ex))
        return self.evaluate(program["expr"], values)

    def run(self, src, values=None):
        """parse + evaluate."""
        return self.evaluate(self.parse(src), values)

    def call(self, fn, *args, **named):
        """Apply a Lisse function value to arguments (Lisse values)."""
        return to_host(self.machine.call(fn, list(args), named or None), self.poll)

    def encode(self, value):
        """A Lisse value -> its encoding {"lisse": 1, "value": ..., "shared"?: [...]} (spec/values.md): plain JSON
        data. Faults unencodable for a value that can't be written (an interpreter-internal function)."""
        from .encoding import encode
        return encode(value, self.poll)

    def decode(self, envelope):
        """An encoding -> the Lisse value. Untrusted input is fine: anything malformed is the fault bad_value.
        Decoded closures resolve free names in this runtime's environment; $command needs this runtime's host
        to offer the command."""
        from .encoding import decode
        return decode(envelope, self.machine.globals, self._env, self.machine, self.poll)

    def inspect(self, plan):
        """{known: [{cmd, args}], dynamic}: the invocations a plan shows without running anything (a copy: changing
        it changes nothing that runs)."""
        return to_host(self.machine.call(S.LIB["effects"], [plan]), self.poll)

    # ----------------------------------------------------------------------------------------------- execution

    def execute(self, plan, context=None, max_effects=None):
        """Run a plan for `context` (passed unchanged to authorize and every handler). Returns its result or raises
        the Fault that stopped it. A handler that returns an awaitable needs execute_async."""
        gen, budget = steps(self.machine, plan), [0, _limit(max_effects)]
        send, throw = None, None
        while True:
            req = _advance(gen, send, throw)
            if not isinstance(req, Invocation):
                return to_host(req.value, self.poll)     # the embedder's copy
            send = throw = None
            try:
                try:
                    cmd, r = self._start(req, context, budget)
                    if inspect.isawaitable(r):
                        if hasattr(r, "close"):
                            r.close()
                        raise Fault("internal", f"{req.name}'s handler is asynchronous: use execute_async")
                    send = self._finish(cmd, r)
                except Fault:
                    raise
                except Exception as ex:
                    raise _internal(ex) from ex
            except Fault as f:
                throw = f

    async def execute_async(self, plan, context=None, max_effects=None):
        """execute, awaiting handlers that return awaitables (one invocation at a time, in plan order)."""
        gen, budget = steps(self.machine, plan), [0, _limit(max_effects)]
        send, throw = None, None
        while True:
            req = _advance(gen, send, throw)
            if not isinstance(req, Invocation):
                return to_host(req.value, self.poll)     # the embedder's copy
            send = throw = None
            try:
                try:
                    cmd, r = self._start(req, context, budget)
                    if inspect.isawaitable(r):
                        try:
                            r = await r
                        except Fault as f:
                            raise host_fault(f) from None
                        except Exception as ex:
                            raise Fault("failed", f"{req.name} failed: {type(ex).__name__}: {ex}") from ex
                    send = self._finish(cmd, r)
                except Fault:
                    raise
                except Exception as ex:
                    raise _internal(ex) from ex
            except Fault as f:
                throw = f

    def _start(self, req, context, budget):
        budget[0] += 1
        if budget[1] is not None and budget[0] > budget[1]:
            raise Fault("effects", f"the plan tried more than {budget[1]} invocations (the embedder's limit)")
        if self.poll is not None:
            self.poll()
        cmd = self.host.command_named(req.name) if self.host is not None else None
        if cmd is None:
            raise Fault("no_command", f"this host has no command {req.name}")
        # checked when the plan was built, and again here: a plan may come from elsewhere (a decoded encoding)
        args = self.machine.call(T.CHECK, [req.args, cmd.input, f"{req.name}: input"])
        try:
            return cmd, self.host.invoke(HostCall(req.name, to_host(args, self.poll), context))
        except Fault as f:
            raise host_fault(f) from None

    def _finish(self, cmd, r):
        v = from_host(self.machine, r, cmd.output, f"{cmd.name}: output")
        return self.machine.call(T.CHECK, [v, cmd.output, f"{cmd.name}: output (the host's fault)"])


HOST_FATAL_OK = {"cancelled"}     # the only fatal code a host may raise (it stops the plan); the others are Lisse's


def host_fault(f):
    """A fault from host code, rebuilt as a plain Fault of Lisse data: its code a non-empty Str (else `failed`), its
    message a Str. A host may raise `cancelled`; Lisse's own fatal codes (internal, effects, bad_core) become
    `failed`."""
    from .values import well_formed, FATAL
    if getattr(f, "lisse_own", False) and type(f) is Fault:
        return f
    code, msg = getattr(f, "code", None), getattr(f, "message", None)
    if type(code) is not str or not code:
        return Fault("failed", f"the host failed with a malformed fault ({type(code).__name__} code)")
    if code in FATAL and code not in HOST_FATAL_OK:
        return Fault("failed", f"the host raised {code}: {well_formed(str(msg))}")
    if type(msg) is not str:
        try:
            msg = str(msg)
        except Exception:
            msg = "(no message)"
    return Fault(well_formed(code), well_formed(msg))


def _limit(n):
    if n is not None and (type(n) is not int or n < 0):
        raise TypeError("max_effects is a non-negative int or None")
    return n


def _internal(ex):
    return Fault("internal", f"internal error ({type(ex).__name__}: {ex})")


class _Done:
    __slots__ = ("value",)

    def __init__(self, value):
        self.value = value


def _advance(gen, send, throw):
    try:
        return gen.throw(throw) if throw is not None else gen.send(send)
    except StopIteration as stop:
        return _Done(stop.value)
    except Fault:
        raise
    except Exception as ex:
        raise Fault("internal", f"internal error ({type(ex).__name__}: {ex})") from ex
