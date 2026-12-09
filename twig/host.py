"""A mock host (SPEC §12): a small command registry with handlers, grants per caller, and a trace."""

import fnmatch

from .values import Fault
from .eval import Host


class MockHost(Host):
    """commands: {name: {"input": T, "output": T, "run": fn(args) -> value}} (types as text or core).
    grants: {caller: [pattern, ...]}: a caller may run a command whose name matches one of its patterns
    (fnmatch), optionally `cmd(field=value)` to require an argument value. Every invoke is recorded in .trace."""

    def __init__(self, commands, grants=None, constants=None, domain=None):
        self.handlers = {n: c.get("run") for n, c in commands.items()}
        super().__init__({n: {k: v for k, v in c.items() if k != "run"} for n, c in commands.items()},
                         constants, domain)
        self.grants = grants if grants is not None else {}
        self.trace = []

    def allowed(self, caller, cmd, args):
        for pat in self.grants.get(caller, ()):
            name, _, cond = pat.partition("(")
            if not fnmatch.fnmatchcase(cmd, name):
                continue
            if cond:
                field, _, want = cond.rstrip(")").partition("=")
                if str(args.get(field)) != want:
                    continue
            return True
        return False

    def invoke(self, caller, cmd, args):
        if cmd not in self.commands:
            self.trace.append({"caller": caller, "cmd": cmd, "args": args, "result": "not_found"})
            raise Fault("not_found", f"no command {cmd}")
        if not self.allowed(caller, cmd, args):
            self.trace.append({"caller": caller, "cmd": cmd, "args": args, "result": "denied"})
            raise Fault("denied", f"{caller} may not run {cmd}")
        try:
            r = self.handlers[cmd](args)
        except Fault as e:
            self.trace.append({"caller": caller, "cmd": cmd, "args": args, "result": e.code})
            raise
        except Exception as e:   # a handler's own failure is the command failing, never the interpreter's
            self.trace.append({"caller": caller, "cmd": cmd, "args": args, "result": "failed"})
            raise Fault("failed", f"{cmd} failed: {e}")
        self.trace.append({"caller": caller, "cmd": cmd, "args": args, "result": r})
        return r


def demo_host(grants=None):
    """The host the REPL and the fixtures use: an in-memory content store, sessions, push notifications."""
    store = {"a": "hello", "b": "world", "notes.md": "# notes"}
    sent = []

    def content_get(args):
        k = args["of"]
        if k not in store:
            raise Fault("not_found", f"no content {k}")
        return {"content": store[k]}

    def content_new(args):
        k = args["of"]
        if k in store:
            raise Fault("conflict", f"{k} exists")
        store[k] = args["from"]
        return {"version": "1"}

    def session_send(args):
        sent.append(args)
        return {"queued": True}

    cmds = {
        "content.get": {"input": "{of: Str}", "output": "{content: Str}", "run": content_get},
        "content.new": {"input": "{of: Str, from: Str}", "output": "{version: Str}", "run": content_new},
        "content.list": {"input": "{}", "output": "List<Str>", "run": lambda a: sorted(store)},
        "session.send": {"input": "{session: Str, text: Str}", "output": "{queued: Bool}", "run": session_send},
        "push.notify": {"input": "{title: Str, text?: Str}", "output": "Null", "run": lambda a: None},
    }
    h = MockHost(cmds, grants if grants is not None else {"user": ["*"]})
    h.store, h.sent = store, sent
    return h


def fixture_host(spec):
    """A MockHost from a JSON description (conformance/plans.json "hosts"): each command answers from
    `responses` ([[args, result]...], matched by equality), else `returns`, else fails with `fails` [code, message]."""
    from .values import dumps

    def handler(c):
        table = {dumps(a): r for a, r in c.get("responses", [])}

        def run(args):
            key = dumps(_plain(args))
            if key in table:
                return table[key]
            if "returns" in c:
                return c["returns"]
            code, msg = c.get("fails", ["failed", "no response"])
            raise Fault(code, msg)
        return run

    cmds = {n: {"input": c.get("input", "Any"), "output": c.get("output", "Any"), "run": handler(c)}
            for n, c in spec.get("commands", {}).items()}
    return MockHost(cmds, spec.get("grants", {}), spec.get("constants"), spec.get("domain"))


def _plain(v):
    from .encoding import encode
    return encode(v)
