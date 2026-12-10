"""Surface syntax -> canonical AST (spec/language.md §desugaring).

The parser (syntax.py, kept from Twig 2) builds a surface tree; this pass lowers it to the canonical AST. Desugaring
preserves semantics and does nothing else: no folding, no inlining.

Hygiene:
  * names the desugaring introduces start with `%` (`%x1`, `%C2`), which surface code can't write, so they never
    capture or shadow a user's names;
  * operators become standard-library calls (`x + 1` -> ["add", "x", 1]); where the user has shadowed such a name
    (`let add = ...; x + 1`), the call is written with the unshadowable alias `lisse:add` instead.
"""

from .syntax import Parser, ParseError
from .core import SPECIAL

BINOPS = {"+": "add", "-": "sub", "*": "mul", "/": "div", "%": "mod", "==": "eq", "!=": "neq", "<": "lt",
          "<=": "lte", ">": "gt", ">=": "gte"}
STD_PREFIX = "lisse:"


def parse(src):
    """Source -> canonical expression. Raises ParseError."""
    p = Parser(src)
    try:
        tree = p.program()
    except RecursionError:       # a guard short of the parser's own limits: report where it was
        t = p.tok
        raise ParseError("nested too deeply for the parser (the host stack ran out)", t.line, t.col) from None
    try:
        return Desugar().expr(tree[2], frozenset(), None)
    except RecursionError:
        raise ParseError("nested too deeply to desugar (the host stack ran out)", 1, 1) from None


def parse_module(src):
    """Module source -> the canonical module expression: nested lets ending in the record of every top-level name
    (spec/modules.md). Raises ParseError."""
    p = Parser(src)
    try:
        tree = p.module()
    except RecursionError:
        t = p.tok
        raise ParseError("nested too deeply for the parser (the host stack ran out)", t.line, t.col) from None
    try:
        return Desugar().module(tree[1])
    except RecursionError:
        raise ParseError("nested too deeply to desugar (the host stack ran out)", 1, 1) from None


class _TopScope:
    """The names bound before a module's declaration i (first[name] < i), shared by all the declarations, so a
    module's scopes cost O(1) each instead of a copy of every name before them. Supports what desugaring asks of a
    scope: `name in scope` and `scope | names` (local names on top, kept in a small frozenset)."""
    __slots__ = ("first", "i", "extra")

    def __init__(self, first, i, extra=frozenset()):
        self.first, self.i, self.extra = first, i, extra

    def __contains__(self, name):
        return name in self.extra or self.first.get(name, self.i) < self.i

    def __or__(self, names):
        return _TopScope(self.first, self.i, self.extra | frozenset(names))


class Desugar:
    def __init__(self):
        self.n = 0

    def fresh(self, base):
        self.n += 1
        return f"%{base}{self.n}"

    @staticmethod
    def lib(name, scope):
        """A reference to the standard library's `name` that no local binding can capture."""
        return STD_PREFIX + name if name in scope else name

    @staticmethod
    def bindable(name):
        if name in SPECIAL or name.startswith(STD_PREFIX):
            raise ParseError(f"{name!r} is reserved: choose another name", 0, 0)
        return name

    # ------------------------------------------------------------------------------------------------ expressions

    def module(self, decls):
        """Declarations -> nested let/letrec ending in {name: name, ...}: built from the last declaration back, so
        a module may have any number of them."""
        from .syntax import pattern_names
        first = {}           # name -> the index of the first declaration binding it
        scopes = []
        for i, d in enumerate(decls):
            scopes.append(_TopScope(first, i))
            names = pattern_names(d[1]) if d[0] == "let" else [n for n, _, _ in d[1]]
            for n in names:
                if n != "_":
                    first.setdefault(self.bindable(n), i)
        body = {n: n for n in sorted(first)}
        for d, sc in reversed(list(zip(decls, scopes))):
            if d[0] == "let":
                body = self.let(d[1], d[2], self.expr(d[3], sc, None), lambda _sc, b=body: b, sc, None)
            else:
                inner = sc | {self.bindable(n) for n, _, _ in d[1]}
                binds = {}
                for n, ty, v in d[1]:
                    val = self.expr(v, inner, None)
                    if ty is not None:
                        val = [self.lib("check", inner), val, self.type(ty, inner, None)]
                    binds[n] = val
                body = ["letrec", binds, body]
        return body

    def expr(self, e, scope, under):
        """scope: the names bound locally here; under: the hygienic name `_` stands for (inside a placeholder
        lambda), or None."""
        L = self.lib
        if isinstance(e, str):
            if e == "_":
                if under is None:
                    raise ParseError("`_` outside a placeholder lambda", 0, 0)
                return under
            if e in SPECIAL:
                raise ParseError(f"{e!r} is reserved: choose another name", 0, 0)
            return e
        if not isinstance(e, list):
            return e                       # numbers, true, false, null
        h = e[0]
        x = lambda sub: self.expr(sub, scope, under)   # noqa: E731
        if h == "lit":
            v = e[1]
            return v if v is None or isinstance(v, (bool, int, float)) else ["quote", v]
        if h == "list":
            return [L("list", scope)] + [x(a) for a in e[1:]]
        if h == "record":
            return {k: x(v) for k, v in e[1:]}
        if h == "tag":
            return [L("tag", scope), ["quote", e[1]]] + ([x(e[2])] if len(e) == 3 else [])
        if h == "fn":
            return self.fn(e, scope, under)
        if h == "call":
            return [x(a) for a in e[1:]]
        if h == "partial":
            return [L("bind", scope), x(e[1]), x(e[2])]
        if h in (".", "?."):
            key = ["quote", e[2]] if isinstance(e[2], str) else e[2]
            return [L("get" if h == "." else "get_opt", scope), x(e[1]), key]
        if h == "index":
            return [L("get", scope), x(e[1]), x(e[2])]
        if h == "??":
            return [L("or_else", scope), x(e[1]), ["fn", [], x(e[2])]]
        if h == "and":
            return ["if", x(e[1]), ["if", x(e[2]), True, False], False]
        if h == "or":
            return ["if", x(e[1]), True, ["if", x(e[2]), True, False]]
        if h in ("not", "neg"):
            return [L(h, scope), x(e[1])]
        if h in BINOPS:
            return [L(BINOPS[h], scope), x(e[1]), x(e[2])]
        if h == "if":
            return ["if", x(e[1]), x(e[2]), x(e[3])]
        if h == "is":
            return [L("is_tag", scope), x(e[1]), ["quote", e[2]]]
        if h == "let":
            return self.let(e[1], e[2], x(e[3]), lambda sc: self.expr(e[4], sc, under), scope, under)
        if h == "letrec":
            inner = scope | {self.bindable(n) for n, _, _ in e[1]}
            binds = {}
            for n, ty, v in e[1]:
                val = self.expr(v, inner, under)
                if ty is not None:
                    val = [self.lib("check", inner), val, self.type(ty, inner, under)]
                binds[n] = val
            return ["letrec", binds, self.expr(e[2], inner, under)]
        if h == "type":
            return self.type(e[1], scope, under)
        if h == "match":
            subject = x(e[1])
            arms = []
            for pat, body in e[2:]:
                p, names = self.pattern(pat, scope, under)
                arms.append([p, self.expr(body, scope | names, under)])
            return ["match", subject] + arms
        if h == "do":
            return self.do(e[1], e[2], scope, under)
        if h == "strict":
            raise ParseError("`strict` is not available yet (static checking returns in a later stage)", 0, 0)
        raise ParseError(f"internal: unknown surface form {h!r}", 0, 0)

    def type(self, t, scope, under):
        """A Twig type core (annotations) -> a type expression."""
        L = self.lib
        if t is None:
            return None
        if isinstance(t, str):
            return t
        h = t[0]
        if h == "lit":
            return ["quote", t[1]]
        if h == "expr":
            return self.expr(t[1], scope, under)
        if h == "App":
            return [self.expr(t[1], scope, under)] + [self.type(a, scope, under) for a in t[2]]
        if h == "Record":
            props = {k: self.type(v, scope, under) for k, v in t[1].items()}
            if not t[2] and not t[3]:
                return props
            return [L("Record", scope), props, {"optional": ["quote", list(t[2])], "open": bool(t[3])}]
        if h == "Fn":
            return [L("Fn", scope), [L("list", scope)] + [self.type(a, scope, under) for a in t[1]],
                    self.type(t[2], scope, under)]
        if h == "Tag":
            return [L("Tag", scope), ["quote", t[1]]] + ([self.type(t[2], scope, under)] if t[2] is not None else [])
        if h == "Ref":
            return [L("Ref", scope), t[1] if t[1] == "Any" else ["quote", t[1]]]
        return [L(h, scope)] + [self.type(a, scope, under) for a in t[1:]]

    # ------------------------------------------------------------------------------------------ binding forms

    def fn(self, e, scope, under):
        params, ret, body = e[1], e[2], e[3]
        if len(params) == 1 and params[0][0] == "_":          # x => ... written `_ => ...` or a placeholder
            u = self.fresh("x")
            p = params[0]
            param = self.param(u, p[1], p[2], scope, under)
            out = ["fn", [param], self.expr(body, scope, u)]
            if ret is not None:
                out.append({"returns": self.type(ret, scope, u)})
            return out
        # Types and defaults read only earlier parameters, but a library name used by an operator in them must not
        # resolve to *any* parameter of this function (the core refuses reading a later one), so for hygiene the
        # whole parameter list counts as shadowing.
        all_names = scope | {p[0] for p in params if isinstance(p[0], str) and p[0] != "_"}
        out_params, own, matches = [], set(), []
        for pat, ty, default in params:
            if isinstance(pat, str):
                name = pat if pat == "_" else self.bindable(pat)
                out_params.append(self.param(name, ty, default, all_names, under))
                if name != "_":
                    own.add(name)
            else:
                tmp = self.fresh("p")
                out_params.append(self.param(tmp, ty, default, all_names, under))
                matches.append((tmp, pat))
        inner = scope | own          # never a copy of scope as a set: it may be a module's top level (_TopScope)
        # destructuring parameters: the body matches each one, left to right
        names_all = inner
        pats = []
        for tmp, pat in matches:
            p, names = self.pattern(pat, names_all, under)
            pats.append((tmp, p))
            names_all = names_all | names
        b = self.expr(body, names_all, under)
        for tmp, p in reversed(pats):
            b = ["match", tmp, [p, b]]
        out = ["fn", out_params, b]
        if ret is not None:
            out.append({"returns": self.type(ret, inner, under)})
        return out

    def param(self, name, ty, default, scope, under):
        if ty is None and default is None:
            return name
        p = {"name": name}
        if ty is not None:
            p["type"] = self.type(ty, scope, under)
        if default is not None:
            p["default"] = self.expr(default, scope, under)
        return p

    def let(self, pat, ty, value, body_fn, scope, under):
        """let pat [: ty] = value; body. body_fn(scope) desugars the body in the extended scope."""
        if ty is not None:
            value = [self.lib("check", scope), value, self.type(ty, scope, under)]
        if isinstance(pat, str):
            if pat == "_":
                return ["let", {self.fresh("_"): value}, body_fn(scope)]
            name = self.bindable(pat)
            return ["let", {name: value}, body_fn(scope | {name})]
        p, names = self.pattern(pat, scope, under)
        return ["match", value, [p, body_fn(scope | names)]]

    def pattern(self, p, scope, under):
        """-> (canonical pattern, names it binds)."""
        names = set()

        def go(q):
            if isinstance(q, str):
                if q != "_":
                    names.add(self.bindable(q))
                return q
            h = q[0]
            if h == "tuple":
                return ["list"] + [go(s) for s in q[1:]]
            if h == "fields":
                return {k: go(s) for k, s in q[1:]}
            if h == "tag":
                return ["tag", q[1]] + ([go(q[2])] if len(q) == 3 else [])
            if h == "lit":
                v = q[1]
                return v if v is None or isinstance(v, (bool, int, float)) else ["quote", v]
            raise ParseError(f"internal: unknown pattern {h!r}", 0, 0)
        return go(p), frozenset(names)

    # --------------------------------------------------------------------------------------------------- do

    def do(self, ctx, stmts, scope, under):
        """do [C] { ... }: the block's dictionary is held in a hygienic variable (C, or the context of the first
        computation bound), and every step calls it, so the context is the same throughout the block."""
        c = self.fresh("C")
        if ctx is not None:
            return ["let", {c: [self.lib("as_dictionary", scope), self.expr(ctx, scope, under)]},
                    self.stmts(stmts, c, scope, under, True)]
        return self.stmts(stmts, c, scope, under, False)

    def stmts(self, s, c, scope, under, known):
        """known: whether the dictionary variable c is bound yet (else the first computation fixes it)."""
        L = self.lib
        h = s[0]
        x = lambda sub, sc=scope: self.expr(sub, sc, under)   # noqa: E731

        def step(m, k):
            """flat_map in the block's dictionary; the first one binds it."""
            if known:
                return [[L("get", scope), c, ["quote", "flat_map"]], m, k]
            mv = self.fresh("m")
            return ["let", {mv: m}, ["let", {c: [L("context_for", scope), mv]},
                                     [[L("get", scope), c, ["quote", "flat_map"]], mv, k]]]

        if h == "pure":
            return [[L("get", scope), c, ["quote", "pure"]], x(s[1])]
        if h == "cont":
            return [L("in_context", scope), c, x(s[1])] if known else x(s[1])
        if h == "seq":
            k = ["fn", ["_"], self.stmts(s[2], c, scope, under, True)]
            return step(x(s[1]), k)
        if h == "let":
            return self.let(s[1], s[2], x(s[3]), lambda sc: self.stmts(s[4], c, sc, under, known), scope, under)
        if h == "bind":
            pat, ty, m, rest = s[1], s[2], s[3], s[4]
            if isinstance(pat, str):
                name = pat if pat == "_" else self.bindable(pat)
                inner = scope | ({name} if name != "_" else set())
                k = ["fn", [self.param(name, ty, None, inner, under)], self.stmts(rest, c, inner, under, True)]
            else:
                tmp = self.fresh("p")
                p, names = self.pattern(pat, scope, under)
                k = ["fn", [self.param(tmp, ty, None, scope, under)],
                     ["match", tmp, [p, self.stmts(rest, c, scope | names, under, True)]]]
            return step(x(m), k)
        raise ParseError(f"internal: unknown do statement {h!r}", 0, 0)
