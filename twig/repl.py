"""A minimal REPL: python3 -m twig [--fuel N] (or pipe a program in).

  EXPR                 evaluate (a Plan is shown, not run)
  let NAME = EXPR      keep NAME for the session
  :run EXPR            execute a Plan against the demo host, as `user`
  :as CALLER EXPR      execute as CALLER (the demo grants: user = everything, agent = content.get and
                       session.send(session=t2), nobody = nothing)
  :check EXPR          the static checker's verdicts     :strict EXPR   the same, strict
  :core EXPR           the core                          :encode EXPR   the value's JSON encoding
  :trace               the demo host's trace             :help, :quit
"""

import json
import sys

from . import evaluate, execute, encode, parse, Fault, ParseError, Budget, demo_host, dumps
from .values import Tagged, Closure, Builtin, Command, Partial, Contracted, Plan, Context, Namespace, Ref, Handle
from .values import numstr, is_num
from .eval import signature
from .check import check


def show(v, depth=0):
    """A value in Twig notation."""
    if depth > 8:
        return "…"
    d = depth + 1
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if is_num(v):
        return numstr(v)
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, list):
        return "[" + ", ".join(show(x, d) for x in v) + "]"
    if isinstance(v, dict):
        return "{" + ", ".join(f"{k if k.isidentifier() else json.dumps(k)}: {show(x, d)}" for k, x in v.items()) + "}"
    if isinstance(v, Tagged):
        helper = v.tag in ("some", "ok", "err", "known", "unknown", "none")
        name = v.tag if helper else "#" + v.tag
        return name if not v.has_value else f"{name}({show(v.value, d)})"
    if isinstance(v, Plan):
        return "<plan " + _plan(v, d) + ">"
    if isinstance(v, (Closure, Builtin, Command, Partial, Contracted)):
        s = signature(v)
        ps = ", ".join((p["name"] or "_") + ("" if p["type"] == "Any" else ": " + p["type"])
                       + ("" if p["required"] else "?") for p in s["params"])
        what = {Command: "command " + getattr(v, "name", ""), Builtin: "built-in " + getattr(v, "name", "")}.get(type(v), "fn")
        if isinstance(v, Partial):
            what = "partial " + show(v.fn, d).strip("<>").split(" (")[0]
        return f"<{what} ({ps}) -> {s['returns']}>"
    if isinstance(v, Context):
        return v.name
    if isinstance(v, Namespace):
        return f"<namespace {v.prefix}>"
    if isinstance(v, Ref):
        return f"ref({json.dumps(v.type)}, {show(v.ref, d)})"
    if isinstance(v, Handle):
        return f"<{v.kind} {v.id}>"
    return repr(v)


def _plan(p, d):
    n = p.node
    h = n[0]
    if h == "pure":
        return f"pure {show(n[1], d)}"
    if h == "invoke":
        return f"{n[1]} {show(n[2], d)}"
    if h in ("map", "bind"):
        return f"{_plan(n[1], d)} {'|> map' if h == 'map' else '>>= …'}"
    if h == "all":
        return "all[" + ", ".join(_plan(q, d) for q in n[1]) + "]"
    if h == "attempt":
        return f"attempt({_plan(n[1], d)})"
    return f"check({_plan(n[2], d)})"


class Session:
    def __init__(self, fuel=1_000_000, out=print):
        self.host = demo_host({"user": ["*"], "agent": ["content.get", "session.send(session=t2)"], "nobody": []})
        self.values = {}
        self.fuel = fuel
        self.out = out

    def eval(self, src):
        return evaluate(src, host=self.host, values=self.values, budget=Budget(fuel=self.fuel))

    def line(self, text):
        text = text.strip()
        if not text or text.startswith("//"):
            return True
        try:
            return self._line(text)
        except ParseError as e:
            self.out(f"parse error {e.line}:{e.col}: {e.message}")
        except Fault as e:
            self.out(f"fault {e.code}: {e.message}")
        return True

    def _line(self, text):
        if text in (":quit", ":q"):
            return False
        if text == ":help":
            self.out(__doc__.strip())
        elif text == ":trace":
            for t in self.host.trace:
                self.out(f"  {t['caller']}: {t['cmd']} {show(t['args'])} -> {t['result'] if isinstance(t['result'], str) else show(t['result'])}")
        elif text.startswith(":run ") or text.startswith(":as "):
            if text.startswith(":run "):
                caller, src = "user", text[5:]
            else:
                caller, _, src = text[4:].strip().partition(" ")
            p = self.eval(src)
            b = Budget(fuel=self.fuel)
            r = execute(p, self.host, caller, budget=b)
            self.out(show(r))
        elif text.startswith(":check ") or text.startswith(":strict "):
            strict = text.startswith(":strict ")
            src = text.split(" ", 1)[1]
            ds = check(src, host=self.host, env_types={k: "Any" for k in self.values}, strict=strict)
            if not ds:
                self.out("ok: nothing refuted, nothing left to runtime checks")
            for d in ds:
                at = f"{d['line']}:{d['col']} " if "line" in d else ""
                self.out(f"{d['severity']} ({d['verdict']}) {at}{d['message']}")
        elif text.startswith(":core "):
            self.out(json.dumps(parse(text[6:])[2]))
        elif text.startswith(":encode "):
            self.out(dumps(encode(self.eval(text[8:]))))
        elif text.startswith("let ") and self._session_let(text):
            name, _, src = text[4:].partition("=")
            name = name.strip()
            self.values[name] = self.eval(src)
            self.out(f"{name} = {show(self.values[name])}")
        else:
            self.out(show(self.eval(text)))
        return True


def _is_session_let(text):
    """`let NAME = EXPR` with no body: keep NAME for the session."""
    name, eq, src = text[4:].partition("=")
    if not eq or not name.strip().isidentifier():
        return False
    try:
        parse(text)
        return False
    except ParseError:
        try:
            parse(src)
            return True
        except ParseError:
            return False


Session._session_let = staticmethod(_is_session_let)


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="twig", description="Twig v2 REPL")
    ap.add_argument("--fuel", type=int, default=1_000_000)
    ap.add_argument("-e", "--expr", help="evaluate one expression and exit")
    a = ap.parse_args(argv)
    s = Session(a.fuel)
    if a.expr is not None:
        s.line(a.expr)
        return
    interactive = sys.stdin.isatty()
    if interactive:
        print("twig v2 — :help for commands")
    while True:
        try:
            text = input("twig> " if interactive else "")
        except EOFError:
            break
        if not s.line(text):
            break
