"""Hosts (spec/embedding.md): what an embedder registers, and a mock host for tests and demos.

A `Host` is a table of commands (name, input record type, output type, handler) and an authorization hook. Lisse
code sees the commands as ordinary records of functions, nested by the dots of their names (`content.get` is the
field `get` of the record `content`). Calling one builds a plan; only `Runtime.execute` reaches the handler, and
only after `authorize(call)` allows it.

Resource references (`ref(type, id)`, `Ref<I>`) are host-provided too: a host that declares a domain (which resource
types implement which interfaces) gets them in its environment. The relation is an immutable snapshot taken when the
runtime is made; registration, conformance and implementation never grant authority.
"""

import fnmatch
import inspect

from .values import Fault, describe, quote
from . import types as T
from .plans import Command


class HostCall:
    """What a handler (and `authorize`) receives: the command's name, its checked arguments (plain data is a copy),
    and the execution context the embedder passed to `execute` (who the plan runs for), unchanged throughout."""
    __slots__ = ("name", "args", "context")

    def __init__(self, name, args, context):
        self.name, self.args, self.context = name, args, context

    def __repr__(self):
        return f"HostCall({self.name!r}, {self.args!r})"


class Host:
    """commands: register with `command(name, input=..., output=..., handler=...)` (or as a decorator). Types are
    Lisse type values or Lisse source text ("{of: Str}", "List<Str>"). input is a record type (default `{}`): a
    command takes one record. output defaults to Any.

    authorize(call) -> bool decides each actual invocation (spec §29). It is required: a host that authorizes in its
    handlers instead says so with `authorize=allow_all`, so forgetting it never means "allow everything"."""

    def __init__(self, *, authorize, domain=None):
        if not callable(authorize):
            raise TypeError("authorize must be a function of the call giving True or False (allow_all to opt out)")
        self.commands = {}           # name -> (Command, handler)
        self.authorize = authorize
        self.domain = self.ref_type = None
        if domain is not None:       # fixed when the host is made: command types may name Ref<I>
            self._set_domain(domain)

    # ---------------------------------------------------------------------------------------------- registration

    def command(self, name, input=None, output=None, handler=None):
        if handler is None:
            return lambda fn: (self.command(name, input, output, fn), fn)[1]
        if not callable(handler):
            raise TypeError("a command's handler must be callable")
        _check_name(name)
        from .stdlib import LIB
        top = name.split(".")[0]
        if top in LIB or top.startswith("lisse:"):
            raise ValueError(f"command {name!r}: {top!r} is a standard library name")
        if self.domain is not None and top in ("ref", "Ref"):
            raise ValueError(f"command {name!r}: {top!r} is this host's reference constructor (it has a domain)")
        for other in self.commands:
            if other.startswith(name + ".") or name.startswith(other + "."):
                raise ValueError(f"command {name!r} and {other!r}: a name can't be both a command and a namespace")
        if name in self.commands:
            raise ValueError(f"command {name!r} is already registered")
        env = {"ref": REF, "Ref": self.ref_type} if self.domain is not None else None
        it = read_type(input if input is not None else "{}", f"{name}: input", env)
        if it.ctor != "Record":
            raise ValueError(f"{name}: the input type must be a record type (a command takes one record), "
                             f"got {T.type_str(it, 100)}")
        ot = read_type(output if output is not None else "Any", f"{name}: output", env)
        self.commands[name] = (Command(name, it, ot), handler)
        return handler

    def _set_domain(self, domain):
        """domain: {resource_type: [interface, ...]} (what each resource type implements)."""
        if not isinstance(domain, dict) or not all(
                isinstance(k, str) and isinstance(v, (list, tuple)) and all(isinstance(i, str) for i in v)
                for k, v in domain.items()):
            raise ValueError("a domain is {resource_type: [interface, ...]} with string names")
        self.domain = {k: sorted(set(v)) for k, v in sorted(domain.items())}
        self.ref_type = ref_ctor({k: frozenset(v) for k, v in self.domain.items()})     # its own frozen snapshot

    # ------------------------------------------------------------------------------------------- what Lisse sees

    def values(self):
        """The host's environment: namespaces (records of commands), top-level commands, and ref/Ref if a domain
        was declared."""
        env = {}
        for name, (cmd, _) in sorted(self.commands.items()):
            *path, last = name.split(".")
            node = env
            for seg in path:
                node = node.setdefault(seg, {})
            node[last] = cmd
        if self.domain is not None:
            env["ref"] = REF
            env["Ref"] = self.ref_type
        return env

    # ------------------------------------------------------------------------------------------------ invocation

    def command_named(self, name):
        entry = self.commands.get(name)
        return None if entry is None else entry[0]

    def invoke(self, call):
        """Authorize, then run the handler. Returns its result (maybe awaitable) or raises Fault. A handler's own
        exception is the command failing (fault `failed`), never the interpreter's."""
        entry = self.commands.get(call.name)
        if entry is None:
            raise Fault("no_command", f"no command {quote(call.name)}")
        self.check(call)
        try:
            return entry[1](call)
        except Fault:
            raise
        except Exception as ex:
            raise Fault("failed", f"{call.name} failed: {type(ex).__name__}: {ex}") from ex

    def check(self, call):
        """Authorize one invocation (a command's, or a standard operation the host judges: time.now): nothing if
        `authorize` allows it, else the fault denied (internal if authorize fails or gives something else)."""
        try:
            ok = self.authorize(call)
        except Exception as ex:          # a failing authorizer (a Fault too) stops the plan: fatal, never an allow
            raise _own(Fault("internal", f"authorize failed: {type(ex).__name__}: {ex}")) from ex
        if ok is not True:
            if ok is not False:
                if inspect.isawaitable(ok) and hasattr(ok, "close"):
                    ok.close()
                raise _own(Fault("internal", f"authorize must give True or False, got {type(ok).__name__}"))
            raise Fault("denied", f"{call.name} is not allowed here")


def _own(f):
    f.lisse_own = True              # raised by Lisse's host machinery, not by host code: kept as it is
    return f


def allow_all(call):
    """An authorizer that allows every invocation: for hosts whose handlers do their own authorization."""
    return True


def _check_name(name):
    import re
    from .parser import KEYWORDS
    from .core import SPECIAL
    if not isinstance(name, str) or not all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", seg) and seg not in KEYWORDS
                                            and seg not in SPECIAL and seg != "_" for seg in name.split(".")):
        raise ValueError(f"a command name is dotted identifiers, none a keyword (content.get), got {name!r}")


def read_type(t, what, env=None):
    """A type given by the embedder: a Lisse type value, or Lisse source text evaluated in the standard library
    (plus env: the host's Ref when it has a domain)."""
    if isinstance(t, str):
        import lisse
        try:
            t = lisse.evaluate(lisse.parse(t), host_values=env)
        except (Fault, lisse.ParseError) as ex:
            raise ValueError(f"{what}: {t!r} is not a type ({ex})") from None
    try:
        return T.as_type(t)
    except Fault as ex:
        raise ValueError(f"{what}: not a type ({ex.message})") from None


# ------------------------------------------------------------------------------------------- resource references

class RefValue:
    """ref(type, id): the identity of a resource (a document, a session...). A reference is data: it grants
    nothing, and what it may be used for is decided where an effect runs."""
    KIND = "ref"
    DESCRIBE = "Ref"
    __slots__ = ("type", "ref")

    def __init__(self, type_, ref):
        self.type, self.ref = type_, ref

    def member(self, name):
        from .stdlib import MISSING
        return self.type if name == "type" else self.ref if name == "ref" else MISSING

    def equal_parts(self, other):
        return [(self.type, other.type), (self.ref, other.ref)]

    def __repr__(self):
        return f"ref({self.type!r}, {self.ref!r})"


def _ref(type, ref):
    from .refs import check_id
    if not isinstance(type, str) or not type:
        raise Fault("type", "ref(type, id): the resource type is a non-empty Str")
    return RefValue(type, check_id(ref))


from .values import Native  # noqa: E402

REF = Native("ref", [("type", True), ("ref", True)], _ref, False)


def ref_ctor(domain, names=None):
    """Ref (any reference) or Ref(I) (a reference whose type is I or implements I, by `domain`). names (a runtime's
    resource type names, spec/extension.md §5.1): I, when it spells a resource type, is read as its canonical name
    (an ambiguous short name is the fault `ambiguous`), and the accepted types are accepted under every spelling."""
    def build(args):
        if not args or args[0] is T.ANY or isinstance(args[0], T.Type) and args[0].ctor == "Any":
            return T.Type("Ref", (None, frozenset()))
        if not isinstance(args[0], str) or not args[0]:
            raise Fault("type", f"Ref takes an interface name, got {describe(args[0])}")
        i = args[0]
        if names is None:
            return T.Type("Ref", (i, frozenset(k for k, ifaces in domain.items() if i in ifaces)))
        i = names.resolve(i) or i
        kinds = [k for k, ifaces in domain.items() if i in ifaces]
        # the ambiguous short names of the accepted types: a reference spelled so is the fault `ambiguous`
        amb = frozenset((s, ", ".join(names.ambiguous[s]))
                        for s in (names.short_of(k) for k in kinds) if s is not None)
        acc = frozenset(s for k in kinds for s in names.spellings(k))
        return T.Type("Ref", (i, acc, amb) if amb else (i, acc))
    return T.TypeCtor("Ref", 0, 1, build, ["interface"])


# ----------------------------------------------------------------------------------------------------- mock host

class MockHost(Host):
    """A host for tests and demos. grants: {caller: [pattern, ...]}: the execution context is a caller name, allowed a
    command whose name matches a pattern (fnmatch), optionally `name(field=value)` to require an argument's value.
    Every invocation that reaches the host is recorded in `trace` as {caller, cmd, args, ok, result} (result: the
    value if ok, else the fault's code)."""

    def __init__(self, grants=None, domain=None):
        super().__init__(authorize=self._allowed, domain=domain)
        self.grants = grants if grants is not None else {}
        self.trace = []

    def _allowed(self, call):
        for pat in self.grants.get(call.context, ()):
            name, _, cond = pat.partition("(")
            if not fnmatch.fnmatchcase(call.name, name):
                continue
            if cond:
                field, _, want = cond.rstrip(")").partition("=")
                if not isinstance(call.args, dict) or cond_text(call.args.get(field)) != want:
                    continue
            return True
        return False

    def invoke(self, call):
        try:
            r = super().invoke(call)
        except Fault as f:
            self.trace.append({"caller": call.context, "cmd": call.name, "args": call.args, "ok": False,
                               "result": f.code})
            raise
        if inspect.isawaitable(r):
            return _Traced(self, call, r)
        self.trace.append({"caller": call.context, "cmd": call.name, "args": call.args, "ok": True, "result": r})
        return r

    async def traced(self, call, aw):
        try:
            r = await aw
        except Fault as f:
            self.trace.append({"caller": call.context, "cmd": call.name, "args": call.args, "ok": False,
                               "result": f.code})
            raise
        except Exception as ex:
            self.trace.append({"caller": call.context, "cmd": call.name, "args": call.args, "ok": False,
                               "result": "failed"})
            raise Fault("failed", f"{call.name} failed: {type(ex).__name__}: {ex}") from ex
        self.trace.append({"caller": call.context, "cmd": call.name, "args": call.args, "ok": True, "result": r})
        return r


class _Traced:
    """An awaitable handler result, traced when awaited; close() closes the handler's coroutine too (sync execute
    refuses an awaitable without awaiting it)."""

    def __init__(self, host, call, aw):
        self.host, self.call, self.aw = host, call, aw

    def __await__(self):
        return self.host.traced(self.call, self.aw).__await__()

    def close(self):
        if hasattr(self.aw, "close"):
            self.aw.close()
        self.host.trace.append({"caller": self.call.context, "cmd": self.call.name, "args": self.call.args,
                                "ok": False, "result": "not_awaited"})


def cond_text(v):
    """A grant condition's view of an argument (the same in JavaScript): None/True/False as Python writes them, a
    string as itself, a number as Lisse writes it (1e-05 is "0.00001"), anything else as canonical JSON."""
    from .values import numstr, norm, dumps
    if v is None:
        return "None"
    if v is True or v is False:
        return str(v)
    if isinstance(v, str):
        return v
    if isinstance(v, (int, float)):
        return numstr(norm(v))
    try:
        return dumps(v)
    except Exception:
        return str(v)


def fixture_host(spec):
    """A MockHost from a JSON description (conformance/plans.json "hosts"): each command answers from `responses`
    ([[args, result]...], matched by equality), else `returns`, else fails with `fails` [code, message]."""
    from .values import dumps
    domain = spec.get("domain")
    if domain is not None:
        domain = {k: v.get("implements", []) for k, v in domain.get("types", {}).items()}
    h = MockHost(spec.get("grants", {}), domain)

    def handler(c):
        table = {dumps(a): r for a, r in c.get("responses", [])}

        def run(call):
            key = dumps(call.args)
            if key in table:
                return table[key]
            if "returns" in c:
                return c["returns"]
            code, msg = c.get("fails", ["failed", "no response"])
            raise Fault(code, msg)
        return run

    for name, c in spec.get("commands", {}).items():
        h.command(name, c.get("input", "{}"), c.get("output", "Any"), handler(c))
    return h
