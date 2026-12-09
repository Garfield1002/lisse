"""The best-effort static checker (SPEC §3.3).

Every property it looks at gets one of three verdicts:
  proven   - holds on every run: nothing reported;
  refuted  - can never hold: an error, in every mode;
  residual - depends on values it can't see: allowed in gradual mode (a runtime check enforces it), an error
             inside `strict` (or with strict=True).
It never runs code, terminates on every core (a step cap; lambdas are checked where applied, to a bounded depth),
and treats an unannotated parameter as Any. Runtime contracts run whatever it concludes.
"""

from .types import type_str, kinds_of, record_props
from .syntax import parse_positions, BUILTINS
from .core import validate, CoreError, pat_names

MAX_STEPS = 50_000
MAX_INLINE = 8
RANK = {"info": 0, "warning": 1, "error": 2}
ANY = "Any"


class Diagnostic(dict):
    """{verdict: refuted|residual, severity: error|warning|info, message, line?, col?}. A refutation is an error,
    or a warning in code that may not run (a branch, an arm, after a do bind, a ?. chain)."""


def check(src_or_core, host=None, env_types=None, strict=False):
    """Diagnostics for a program (source or core). host: a twig.Host (for command signatures)."""
    if isinstance(src_or_core, str):
        core, pos = parse_positions(src_or_core)
    else:
        core, pos = src_or_core, {}
    try:
        validate(core)
    except CoreError as e:
        return [Diagnostic(verdict="refuted", severity="error", message=f"bad core: {e}")]
    c = Checker(pos, host, strict)
    try:
        c.expr(core[2], dict(env_types or {}))
        c.unapplied()
    except _Stop:
        c.report("residual", None, "the checker stopped (too many steps): the rest is checked at runtime")
    return c.diags


class _Stop(Exception):
    pass


class Checker:
    def __init__(self, pos, host, strict):
        self.pos, self.host, self.strict = pos, host, strict
        self.diags = []
        self.steps = 0
        self.inline = 0
        self.seen = {}
        self.lambdas = {}      # id(fn node) -> (node, env, strict) for lambdas not (yet) applied
        self.cond = 0          # > 0 inside code that may not run (a branch, an arm, a ?. chain, a do continuation)

    def unapplied(self):
        """Lambdas never applied are checked once with their declared parameter types (Any if none)."""
        while self.lambdas:
            _, (lam, env, strict) = self.lambdas.popitem()
            saved = self.strict
            self.strict = strict
            try:
                self.apply_lambda(lam, ("lam", lam, env), [p[1] or ANY for p in lam[1] if p[2] is None],
                                  declared=True)
            finally:
                self.strict = saved

    # -- reporting
    def report(self, verdict, node, msg, strict=None, lint=False):
        """lint: a property that is refuted but doesn't fault at runtime (an always-false comparison): a warning,
        an error when strict."""
        strict = self.strict if strict is None else strict
        if verdict == "refuted":
            # what may not run can't be proven to fault: a warning (strict: still an error)
            sev = "warning" if (self.cond or lint) and not strict else "error"
        else:
            sev = "error" if strict else "info"
        d = Diagnostic(verdict=verdict, severity=sev, message=msg)
        at = self.pos.get(id(node)) if isinstance(node, list) else None
        if at:
            d["line"], d["col"] = at
        key = (verdict, msg, d.get("line"), d.get("col"))
        prev = self.seen.get(key)
        if prev is None:
            self.seen[key] = d
            self.diags.append(d)
        elif RANK[sev] > RANK[prev["severity"]]:
            prev["severity"] = sev      # met again where it always runs: the stronger verdict wins, whatever the order

    def need(self, node, actual, expected, what):
        """An obligation: actual must conform to expected."""
        v = compat(actual, expected)
        if v is False:
            self.report("refuted", node, f"{what}: expected {show(expected)}, got {show(actual)}")
        elif v is None:
            self.report("residual", node, f"{what}: {show(expected)} is checked at runtime (got {show(actual)})")

    def step(self):
        self.steps += 1
        if self.steps > MAX_STEPS:
            raise _Stop()

    # -- expressions
    def expr(self, e, env, soft=False):
        self.step()
        if isinstance(e, bool):
            return "Bool"
        if e is None:
            return "Null"
        if isinstance(e, int):
            return "Int"
        if isinstance(e, float):
            return "Num"
        if isinstance(e, str):
            return self.var(e, env)
        h = e[0]
        m = getattr(self, "e_" + {".": "field", "?.": "optchain", "??": "default"}.get(h, h), None)
        if m is not None:
            return m(e, env, soft) if h == "." or h == "index" else m(e, env)
        if h in ("+", "-", "*", "/", "%"):
            return self.arith(e, env)
        if h in ("<", "<=", ">", ">="):
            a, b = self.expr(e[1], env), self.expr(e[2], env)
            ka, kb = kinds(a), kinds(b)
            if ka and kb and not ((ka <= {"num"} and kb <= {"num"}) or (ka <= {"str"} and kb <= {"str"})):
                self.report("refuted", e, f"{h}: can't compare {show(a)} with {show(b)}")
            elif not (ka and kb):
                self.report("residual", e, f"{h}: operand types are checked at runtime")
            return "Bool"
        if h in ("==", "!="):
            a, b = self.expr(e[1], env), self.expr(e[2], env)
            ka, kb = kinds(a), kinds(b)
            if ka and kb and not (ka & kb) and "null" not in ka | kb:
                self.report("refuted", e, f"{h}: {show(a)} and {show(b)} are never equal "
                                          f"(always {'false' if h == '==' else 'true'})", lint=True)
            return "Bool"
        if h in ("and", "or", "not"):
            for i, x in enumerate(e[1:]):
                self.cond += i
                try:
                    self.need(x, self.expr(x, env), "Bool", h if h != "not" else "!")
                finally:
                    self.cond -= i
            return "Bool"
        if h == "neg":
            t = self.expr(e[1], env)
            self.need(e, t, "Num", "-")
            return t if t in ("Int", "Num") else "Num"
        for x in e[1:]:
            if isinstance(x, (list, str)):
                self.expr(x, env)
        return ANY

    def var(self, name, env):
        if name in env:
            return env[name]
        h = self.host
        if h is not None:
            if name in h.constants:
                return ANY
            if name in h.commands:
                return ("cmd", name, h.commands[name], frozenset())
            if name in h.prefixes:
                return ("ns", name)
        if name in BUILTINS or name == "none":
            if name == "none":
                return ["Option", ANY]
            if name in ("Option", "Result", "Known", "List", "Plan"):
                return ("ctx", name)
            return ("builtin", name)
        if h is not None:
            self.report("refuted", None, f"unknown name {name}")
        return ANY

    def e_lit(self, e, env):
        j = e[1]
        return {str: "Str", bool: "Bool", int: "Int", float: "Num"}.get(type(j), ANY) if j is not None else "Null"

    def e_list(self, e, env):
        return ["Tuple"] + [self.expr(x, env) for x in e[1:]] if len(e) > 1 else ["List", ANY]

    def e_record(self, e, env):
        props = {k: self.expr(x, env) for k, x in e[1:]}
        return ["Record", props, [], False]

    def e_tag(self, e, env):
        pay = self.expr(e[2], env) if len(e) == 3 else None
        return ["Tag", e[1], pay]

    def e_fn(self, e, env):
        self.lambdas.setdefault(id(e), (e, env, self.strict))
        return ("lam", e, env)

    def e_strict(self, e, env):
        saved = self.strict
        self.strict = True
        try:
            return self.expr(e[1], env)
        finally:
            self.strict = saved

    def e_context(self, e, env):
        return ("ctx", e[1])

    def e_field(self, e, env, soft=False):
        base = self.expr(e[1], env, soft)
        return self.field_of(e, base, e[2], soft)

    def field_of(self, node, base, f, soft):
        if isinstance(base, tuple) and base[0] == "ns":
            return self.var(base[1] + "." + str(f), {}) if self.host is not None else ANY
        if isinstance(base, tuple) and base[0] == "ctx":
            return ("builtin", f)
        rp = record_props(base)
        if rp is not None:
            props, optional, open_ = rp
            if f in props:
                if f in optional and not soft:
                    self.report("residual", node, f"field {f} is optional: test it with has() or default it with ??")
                return props[f]
            if not open_ and not soft:
                near = sorted(props, key=lambda k: _distance(k, str(f)))[:1]
                self.report("refuted", node, f"no field {f} in {show(base)}" + (f" (did you mean {near[0]}?)" if near else ""))
            return ANY
        if isinstance(base, list) and base[0] == "Tuple" and isinstance(f, int):
            if f >= len(base) - 1 and not soft:
                self.report("refuted", node, f"no element {f} in {show(base)}")
                return ANY
            return base[f + 1] if f < len(base) - 1 else ANY
        k = kinds(base)
        if k == {"ref"} and f in ("type", "ref"):
            return "Str" if f == "type" else ANY
        if k is not None and not (k & {"record", "list", "ref"}) and not soft:
            self.report("refuted", node, f".{f} on {show(base)}")
            return ANY
        if k is None:
            self.report("residual", node, f".{f}: the field is looked up at runtime")
        return ANY

    def e_index(self, e, env, soft=False):
        base = self.expr(e[1], env, soft)
        i = self.expr(e[2], env)
        if isinstance(e[2], list) and e[2][0] == "lit" and isinstance(e[2][1], str):
            return self.field_of(e, base, e[2][1], soft)
        return ANY

    def e_default(self, e, env):
        a = self.expr(e[1], env)
        self.cond += 1
        try:
            b = self.expr(e[2], env)
        finally:
            self.cond -= 1
        if isinstance(a, list) and a[0] in ("Option", "Known", "Result"):
            a = a[1]
        return join(a, b)

    def e_optchain(self, e, env):
        """e?.f: a missing field is none, not an error; a field of something that can't have fields still is."""
        base = self.expr(e[1], env)
        wrap = base[0] if isinstance(base, list) and base[0] in ("Option", "Known", "Result") else None
        inner = base[1] if wrap else base
        k = kinds(inner)
        rp = record_props(inner)
        if rp is not None:
            t = rp[0].get(e[2], ANY)
        elif k is not None and not (k & {"record", "list", "null", "ref", "namespace", "context"}):
            self.report("refuted", e, f"?.{e[2]} on {show(inner)}")
            t = ANY
        else:
            t = ANY
        if wrap in ("Known", "Result"):
            return [wrap, ["Option", t]] + base[2:]
        return ["Option", t]

    def arith(self, e, env):
        op = e[0]
        a, b = self.expr(e[1], env), self.expr(e[2], env)
        ka, kb = kinds(a), kinds(b)
        if ka is None or kb is None:
            self.report("residual", e, f"{op}: operand types are checked at runtime")
            return ANY if op == "+" else "Num"
        ok = (ka <= {"num"} and kb <= {"num"}) or (op == "+" and ((ka <= {"str"} and kb <= {"str"})
                                                                  or (ka <= {"list"} and kb <= {"list"})))
        if not ok:
            self.report("refuted", e, f"{op}: can't apply to {show(a)} and {show(b)}")
            return ANY
        if ka <= {"str"}:
            return "Str"
        if ka <= {"list"}:
            return ["List", ANY]
        return "Int" if a == b == "Int" and op in ("+", "-", "*", "%") else "Num"

    def e_if(self, e, env):
        self.need(e, self.expr(e[1], env), "Bool", "?:")
        self.cond += 1
        try:
            return join(self.expr(e[2], env), self.expr(e[3], env))
        finally:
            self.cond -= 1

    def e_let(self, e, env):
        t = self.expr(e[3], env)
        if e[2] is not None:
            self.need(e, t, e[2], f"let {e[1] if isinstance(e[1], str) else 'pattern'}")
            t = e[2]
        return self.expr(e[4], self.bind(e[1], t, env))

    def bind(self, p, t, env, param=False):
        env = dict(env)
        if isinstance(p, str):
            if p != "_" or param:      # a function's `_` parameter is the placeholder's, and is bound
                env[p] = t
            return env
        for n in pat_names(p):
            env[n] = ANY
        return env

    def e_match(self, e, env):
        self.expr(e[1], env)
        out = None
        self.cond += 1
        try:
            for p, body in e[2:]:
                t = self.expr(body, self.bind(p, ANY, env))
                out = t if out is None else join(out, t)
        finally:
            self.cond -= 1
        return out or ANY

    def e_is(self, e, env):
        self.expr(e[1], env)
        return "Bool"

    def e_partial(self, e, env):
        f = self.expr(e[1], env)
        r = self.expr(e[2], env)
        rp = record_props(r)
        if rp is None:
            if kinds(r) is not None and "record" not in kinds(r):
                self.report("refuted", e, f"@ needs a record of named arguments, got {show(r)}")
            return ("fn?",)
        names = set(rp[0])
        params, bound, open_ = self.params(f)
        if params is None:
            return ("fn?",)
        for k in sorted(names):
            if k in bound:
                self.report("refuted", e, f"@: {k} is already bound")
            elif k not in params and not open_:
                self.report("refuted", e, f"@: no parameter {k} (it takes {', '.join(n for n in params if n not in bound) or 'none'})")
            elif k in params:
                self.need(e, rp[0][k], params[k], f"binding {k}")
        if isinstance(f, tuple) and f[0] == "cmd":
            return ("cmd", f[1], f[2], f[3] | names)
        if isinstance(f, tuple) and f[0] == "lam":
            return ("lam", f[1], f[2], (f[3] if len(f) > 3 else frozenset()) | names)
        return ("fn?",)

    def params(self, f):
        """(named params {name: type}, already bound names, open) of a known function type, else (None, ...)."""
        if isinstance(f, tuple) and f[0] == "lam":
            node = f[1]
            ps = {p[0]: p[1] or ANY for p in node[1] if isinstance(p[0], str) and p[0] != "_"}
            return ps, (f[3] if len(f) > 3 else frozenset()), False
        if isinstance(f, tuple) and f[0] == "cmd":
            rp = record_props(f[2].get("input", ANY))
            if rp is None:
                return {}, f[3], True
            return dict(rp[0]), f[3], rp[2]
        return None, frozenset(), True

    def e_call(self, e, env):
        f = self.expr(e[1], env)
        args = [self.expr(x, env) for x in e[2:]]
        return self.apply(e, f, args, e[2:], env)

    def e_method(self, e, env):
        recv = self.expr(e[1], env)
        args = [self.expr(x, env) for x in e[3:]]
        if isinstance(recv, tuple) and recv[0] in ("ns", "ctx"):
            f = self.field_of(e, recv, e[2], False)
            return self.apply(e, f, args, e[3:], env)
        if e[2] not in BUILTINS:
            k = kinds(recv)
            if k is None or k & {"namespace", "context"}:
                self.report("residual", e, f".{e[2]}(...): a member of a namespace or context, looked up at runtime")
            else:
                self.report("refuted", e, f"no method {e[2]} on {show(recv)} (a function in a field: (r.f)(x))")
            return ANY
        return self.apply(e, ("builtin", e[2]), [recv] + args, [e[1]] + list(e[3:]), env)

    def apply(self, node, f, args, arg_nodes, env):
        if isinstance(f, tuple) and f[0] == "lam":
            return self.apply_lambda(node, f, args)
        if isinstance(f, list) and f[0] == "Fn":
            if len(args) != len(f[1]):
                self.report("refuted", node, f"expected {len(f[1])} arguments, got {len(args)}")
            for a, t, n in zip(args, f[1], arg_nodes):
                self.need(n, a, t, "argument")
            return f[2]
        if isinstance(f, tuple) and f[0] == "cmd":
            return self.apply_command(node, f, args)
        if isinstance(f, tuple) and f[0] == "builtin":
            return self.apply_builtin(node, f[1], args)
        k = kinds(f)
        if k is not None and "function" not in k and not isinstance(f, tuple):
            self.report("refuted", node, f"{show(f)} is not a function")
        return ANY

    def apply_lambda(self, node, f, args, declared=False):
        lam, cenv = f[1], f[2]
        self.lambdas.pop(id(lam), None)
        bound = f[3] if len(f) > 3 else frozenset()
        params = [p for p in lam[1] if not (isinstance(p[0], str) and p[0] in bound)]
        required = sum(1 for p in params if p[2] is None)
        if not declared and (len(args) > len(params) or len(args) < required):
            self.report("refuted", node, f"the function takes {required}" + (f" to {len(params)}" if len(params) != required else "")
                        + f" argument{'s' if len(params) != 1 else ''}, got {len(args)}")
        if self.inline >= MAX_INLINE:
            return lam[2] or ANY
        env = dict(cenv)
        for p, a in zip(params, args + [ANY] * (len(params) - len(args))):
            if p[1] is not None:
                self.need(node, a, p[1], f"parameter {p[0] if isinstance(p[0], str) else ''}".strip())
            env = self.bind(p[0], p[1] or a, env, param=True)
        for p in lam[1]:
            if isinstance(p[0], str) and p[0] in bound:
                env[p[0]] = p[1] or ANY
        self.inline += 1
        try:
            t = self.expr(lam[3], env)
        finally:
            self.inline -= 1
        if lam[2] is not None:
            self.need(node, t, lam[2], "the function's result")
            return lam[2]
        return t

    def apply_command(self, node, f, args):
        name, sig, bound = f[1], f[2], f[3]
        if len(args) > 1:
            self.report("refuted", node, f"{name} takes one record of arguments")
        rp = record_props(sig.get("input", ANY))
        if args and rp is not None:
            arp = record_props(args[0])
            if arp is not None:
                props, optional, open_ = rp
                for k, t in arp[0].items():
                    if k in bound:
                        self.report("refuted", node, f"{name}: {k} is already bound")
                    elif k not in props:
                        if not open_:
                            self.report("refuted", node, f"{name} has no argument {k} (it takes {', '.join(props)})")
                    else:
                        self.need(node, t, props[k], f"{name} argument {k}")
                for k in props:
                    if k not in optional and k not in arp[0] and k not in bound:
                        if arp[2]:
                            self.report("residual", node, f"{name}: argument {k} is checked at runtime")
                        else:
                            self.report("refuted", node, f"{name}: missing argument {k}")
            elif kinds(args[0]) is not None and "record" not in kinds(args[0]):
                self.report("refuted", node, f"{name} takes a record of arguments, got {show(args[0])}")
        elif not args and rp is not None:
            missing = [k for k in rp[0] if k not in rp[1] and k not in bound]
            if missing:
                self.report("refuted", node, f"{name}: missing argument {missing[0]}")
        return ["Plan", sig.get("output", ANY)]

    def apply_builtin(self, node, name, args):
        if name in ("some", "known") and args:
            return ["Option" if name == "some" else "Known", args[0]]
        if name == "ok" and args:
            return ["Result", args[0], ANY]
        if name == "err" and args:
            return ["Result", ANY, args[0]]
        if name == "unknown":
            return ["Known", ANY]
        if name in ("len", "count"):
            return "Int"
        if name in ("str", "lower", "upper", "trim", "join", "replace"):
            return "Str"
        if name in ("has", "any", "all", "contains", "starts_with", "ends_with"):
            return "Bool"
        if name == "range":
            return ["List", "Int"]
        return ANY

    def e_do(self, e, env):
        ctx = None
        if e[1] is not None:
            t = self.expr(e[1], env)
            if isinstance(t, tuple) and t[0] == "ctx":
                ctx = t[1]
        saved = self.cond
        try:
            return self.stmts(e[2], env, ctx, e)
        finally:
            self.cond = saved

    def stmts(self, s, env, ctx, node):
        while True:
            self.step()
            h = s[0]
            if h == "let":
                t = self.expr(s[3], env)
                if s[2] is not None:
                    self.need(node, t, s[2], "let")
                env = self.bind(s[1], s[2] or t, env)
                s = s[4]
                continue
            if h == "pure":
                t = self.expr(s[1], env)
                return [ctx, t] if ctx in ("Option", "Known", "Plan", "List") else ANY
            m = self.expr(s[1] if h in ("seq", "cont") else s[3], env)
            c = context_of_type(m)
            if c is False:
                self.report("refuted", s[1] if h in ("seq", "cont") else s[3],
                            f"a do statement needs a computation, got {show(m)}")
            elif c is not None:
                if ctx is None:
                    ctx = c
                elif c != ctx:
                    self.report("refuted", s[1] if h in ("seq", "cont") else s[3], f"a {c} in a do block over {ctx}")
            if h == "cont":
                return m
            self.cond += 1          # what follows a bind may never run (none, err, [], a failed command)
            if h == "seq":
                s = s[2]
                continue
            payload = m[1] if isinstance(m, list) and len(m) > 1 and m[0] in ("Option", "Known", "Result", "Plan", "List") else ANY
            if s[2] is not None:
                self.need(node, payload, s[2], f"binding {s[1] if isinstance(s[1], str) else 'pattern'}")
            env = self.bind(s[1], s[2] or payload, env)
            s = s[4]


# ------------------------------------------------------------------------------------------------------- helpers

def kinds(t):
    if isinstance(t, tuple):
        return {"function"} if t[0] in ("lam", "cmd", "builtin", "fn?") else ({"namespace"} if t[0] == "ns" else {"context"})
    return kinds_of(t)


def show(t):
    if isinstance(t, tuple):
        return {"lam": "a function", "cmd": f"the command {t[1]}" if len(t) > 1 else "a command",
                "builtin": f"the built-in {t[1]}" if len(t) > 1 else "a built-in", "fn?": "a function",
                "ns": "a namespace", "ctx": "a context"}[t[0]]
    return type_str(t)


def context_of_type(t):
    """The context a type is in: a name, None (unknown) or False (certainly not a computation)."""
    if isinstance(t, list):
        if t[0] in ("Option", "Known", "Result", "Plan", "List"):
            return t[0]
        if t[0] == "Tuple":
            return "List"
        if t[0] == "Tag":
            return {"some": "Option", "none": "Option", "ok": "Result", "err": "Result", "known": "Known",
                    "unknown": "Known"}.get(t[1], False)
    k = kinds(t)
    if k is None:
        return None
    return None if k & {"list", "tagged", "plan"} else False


def join(a, b):
    if a == b:
        return a
    if {a, b} == {"Int", "Num"} if isinstance(a, str) and isinstance(b, str) else False:
        return "Num"
    return ANY


def compat(actual, expected):
    """True (proven), False (refuted) or None (needs a runtime check)."""
    if expected is None or expected == ANY:
        return True
    if actual == ANY or (isinstance(actual, tuple) and actual[0] == "fn?"):
        return None
    if isinstance(expected, list) and expected[0] == "Union":
        rs = [compat(actual, t) for t in expected[1:]]
        return True if True in rs else (False if all(r is False for r in rs) else None)
    ka, ke = kinds(actual), kinds(expected)
    if ka is not None and ke is not None and not (ka & ke):
        return False
    if actual == expected:
        return True
    if isinstance(expected, str) and isinstance(actual, str):
        if expected == "Num" and actual == "Int":
            return True
        return None if expected == "Int" and actual == "Num" else actual == expected
    erp, arp = record_props(expected), record_props(actual)
    if erp is not None and arp is not None:
        props, optional, open_ = erp
        actual_open = arp[2]           # an open record type may have fields it doesn't list
        out = True
        for k in props:
            if k not in arp[0]:
                if k not in optional:
                    if not actual_open:
                        return False
                    out = _and(out, None)
                continue
            out = _and(out, compat(arp[0][k], props[k]))
        if not open_ and any(k not in props for k in arp[0]):
            return False
        if not open_ and actual_open:
            out = _and(out, None)
        return out
    if isinstance(expected, list) and expected[0] == "List" and isinstance(actual, list):
        if actual[0] == "List":
            return compat(actual[1], expected[1])
        if actual[0] == "Tuple":
            out = True
            for t in actual[1:]:
                out = _and(out, compat(t, expected[1]))
            return out
    if isinstance(expected, list) and isinstance(actual, list) and expected[0] == actual[0] == "Tuple":
        if len(expected) != len(actual):
            return False
        out = True
        for a, t in zip(actual[1:], expected[1:]):
            out = _and(out, compat(a, t))
        return out
    if isinstance(expected, list) and isinstance(actual, list) and expected[0] == actual[0] and expected[0] in ("Option", "Known", "Plan"):
        return compat(actual[1], expected[1])
    if isinstance(expected, list) and expected[0] in ("Option", "Known", "Result") and isinstance(actual, list) and actual[0] == "Tag":
        tags = {"Option": ("some", "none"), "Known": ("known", "unknown"), "Result": ("ok", "err")}[expected[0]]
        return None if actual[1] in tags else False
    return None


def _and(a, b):
    if a is False or b is False:
        return False
    if a is None or b is None:
        return None
    return True


def _distance(a, b):
    if sorted(a) == sorted(b):
        return 0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]
