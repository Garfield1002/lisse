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
`execute_async` is cooperative: every `slice` seconds of work (default 0.01; None: never) it lets the event loop run.
"""

import inspect
import time

from .values import Fault
from . import stdlib as S
from . import types as T
from .plans import steps, Invocation, from_host, to_host, SLICE
from .host import Host, HostCall
from .machine import Env
from .hosting import Hosting


class Runtime(Hosting):
    """host: a Host (or None: no commands). Its environment (namespaces, domain) is read once, here."""

    def __init__(self, host=None, poll=None, modules=None, audit=None, slice=SLICE, clock=time.time):
        """modules: a loader, name -> module source (str), module envelope or None (spec/modules.md); e.g.
        lisse.DirectoryLoader(path) or lisse.DictLoader({...}). Without one, there are no modules. slice: the
        seconds of work an execute_async (and each task it spawns) does before letting the event loop run (None:
        it never pauses); an attribute, changeable at any time (spec/embedding.md §5). clock: what time.now reads,
        a function giving seconds since 1970 (default the system's, time.time; a fixed one for tests and
        reproducible runs); an attribute too."""
        import lisse
        if host is not None and not isinstance(host, Host):
            raise TypeError("host must be a lisse.Host")
        self.poll = poll
        if slice is not None and not (isinstance(slice, (int, float)) and not isinstance(slice, bool) and slice >= 0):
            raise TypeError("slice must be a non-negative number of seconds, or None")
        self.slice = slice
        if not callable(clock):
            raise TypeError("clock must be a function giving seconds since 1970")
        self.clock = clock
        self._hosting_init(host)
        self.host = host
        self.audit = audit
        self._env = host.values() if host is not None else {}
        for ns, rec in self._std_env.items():
            if ns in self._env:
                raise ValueError(f"the host's {ns!r} is a standard namespace of the extension library")
            self._env[ns] = rec
        from .hosting import _info_native
        self._env["resource"] = dict(self._env["resource"], info=_info_native(self))
        self.machine = lisse.machine(self._env, poll)
        self.modules = None if modules is None else self._new_modules(modules, self._t)

    def _new_modules(self, loader, t):
        """The modules of tables t: names reserved by t's environment, evaluated on t's machine."""
        from .modules import Modules
        return Modules(loader, lambda name: self._reserved_in(t, name),
                       lambda e, bindings: t.machine.run(e, Env(bindings, t.machine.globals, top=True)
                                                         if bindings else None), self.poll)

    @staticmethod
    def _reserved_in(t, name):
        return name in t.env or name in S.LIB or name.startswith("lisse:")

    def _reserved(self, name):
        return self._reserved_in(self._t, name)

    def load_module(self, name):
        """The record of module `name` (loading it, and what it needs, once per runtime). Fault module if it can't
        be found or loaded (no such module, a parse error, a dependency cycle, a conflict: a module above it, as
        `a` is for `a.b`, is a conflict here as it is in a program reading `a.b.x`)."""
        from .modules import valid_name, module_fault
        t = self._t
        if t.modules is None:
            raise module_fault("this runtime has no module loader")
        if not valid_name(name) or self._reserved_in(t, name.split(".")[0]):
            raise module_fault(f"not a module name: {str(name)[:100]!r}")
        with t.modules.lock:
            rec = t.modules.module(name)
        return to_host(rec, self.poll)

    def module_dependencies(self):
        """{name: [module names it reads]} for the modules loaded so far."""
        mods = self.modules
        if mods is None:
            return {}
        with mods.lock:
            return {k: list(v) for k, v in mods.deps.items()}

    # ----------------------------------------------------------------------------------------------- pure steps

    def parse(self, src):
        """Surface source -> canonical AST (raises lisse.ParseError)."""
        import lisse
        return lisse.parse(src)

    def evaluate(self, expr, values=None):
        """Evaluate a canonical expression (a record expression is a record, even one with a `lisse` key). Pure: a
        plan it produces is only a description. values: extra free names (Lisse values)."""
        return self._evaluate_in(self._t, expr, values)

    def _evaluate_in(self, t, expr, values):
        """evaluate with tables t (the published ones, or those a registration is building)."""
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
        mods = t.modules
        if mods is not None:
            with mods.lock:             # each module loaded once, even when several threads need it at once
                plans, needed = mods.plan(e, exclude=bind)
                mods.load(needed)
                bind.update(mods.bindings(plans))
        machine = t.machine
        return to_host(machine.run(e, Env(bind, machine.globals, top=True) if bind else None), self.poll)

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

HOST_FATAL_OK = {"cancelled"}     # the only fatal code a host may raise (it stops the plan); the others are Lisse's


def host_fault(f):
    """A fault from host code, rebuilt as a plain Fault of Lisse data: its code a non-empty Str (else `failed`), its
    message a Str. A host may raise `cancelled`; Lisse's own fatal codes (internal, effects, bad_core) become
    `failed`. The rebuilt fault has no origin: only a program's own fail() marks a fault "program"
    (spec/composition.md §7.1), never host code, even one re-raising a program's fault."""
    from .values import well_formed, FATAL
    if getattr(f, "lisse_own", False) and type(f) is Fault and f.origin is None:
        return f        # (a fault of host code never keeps origin "program": rebuilt below without it)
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
