"""Lisse's surface syntax: source text -> the canonical AST (spec/syntax.md: the grammar; spec/core.md: the AST).

One pass writes canonical nodes directly, hygienically: names it introduces start with `%`, which source can't
write, and an operator is a library call (`a + b` is ["add", a, b]) written `lisse:add` where a local binding
shadows `add`. A `_` placeholder makes a function of the argument around it: `map(xs, _ + 1)` is
`map(xs, %x1 => %x1 + 1)` (see `boundary`). js/lisse/parser.js is the same program.
"""

import math
import re
import sys

from .core import SPECIAL
from .values import SAFE, MAX_FLOAT_INT, norm

MAX_SOURCE, MAX_DEPTH, MAX_STATEMENTS = 65536, 100, 250
# built-ins: `_` in an argument expands only at their function parameters (FN_PARAMS, by position), and
# `xs |> take(5)` passes xs first; a local binding of the name turns both off
BUILTINS = set("""some none ok err known unknown ref map flat_map product apply pure sequence traverse attempt effects
  describe context_of to_result to_option filter reduce sort_by sort reverse take drop zip any all count sum min max
  group_by unique range len find first last concat keys values entries merge pick omit has get lower upper trim split
  join contains starts_with ends_with replace str round floor ceil abs clamp sig id compose encode Option Result Known
  List Extension""".split())
FN_PARAMS = {"map": (1,), "filter": (1,), "flat_map": (1,), "sort_by": (1,), "any": (1,), "all": (1,),
             "count": (1,), "group_by": (1,), "find": (1,), "reduce": (2,), "traverse": (1,), "compose": (0, 1)}
TAG_HELPERS = {"some", "ok", "err", "known", "unknown"}
ARITY = {"Type": 0, "Any": 0, "Null": 0, "Bool": 0, "Num": 0, "Int": 0, "Str": 0, "Stream": 0, "List": 1, "Map": 1,
         "Option": 1, "Known": 1, "Extension": 1, "Watch": 1, "Promise": 1, "Ref": 1, "Result": 2, "Fn": 2}
TYPE_NAMES = set(ARITY)
KEYWORDS = {"let", "letrec", "and", "if", "then", "else", "match", "is", "true", "false", "null", "do", "strict"}
CONSTANTS = {"true": True, "false": False, "null": None}
BINARY = {"||": 3, "&&": 4, "==": 5, "!=": 5, "<": 6, "<=": 6, ">": 6, ">=": 6, "|": 7, "??": 8, "+": 9, "-": 9,
          "*": 10, "/": 10, "%": 10}
LIB = {"+": "add", "-": "sub", "*": "mul", "/": "div", "%": "mod", "==": "eq", "!=": "neq", "<": "lt",
       "<=": "lte", ">": "gt", ">=": "gte"}
BLOCKED = {"lambda": "`_` inside `x => ...`: name the outer value instead of `_`",
           "type": "`_` in a type: write the function out (x => ...)",
           "let": "`_` in a let's value: write the function out (x => ...)",
           "do": "`_` as a placeholder inside a do block: name it (x => ...); `_ <- m` ignores a result",
           "default": "`_` in a parameter's default"}
TYPE_TOKENS = {",", "<", ">", ">=", "(", ")", "[", "]", "{", "}", ":", "?", "|", "->", "...", "."}
OPENERS, CLOSERS = ("(", "[", "{"), (")", "]", "}")
MAX_RETURN_TYPE = 64            # tokens (a bracket group counts one): how far a lambda's return type is looked for
NO = object()                   # no default (a default may be null)


class ParseError(ValueError):
    def __init__(self, message, line, col):
        super().__init__(f"{line}:{col}: {message}")
        self.message, self.line, self.col = message, line, col


# ------------------------------------------------------------------------------------------------------- the lexer

TOKEN = re.compile(r"""(?P<space>(?:[ \t\r\n]|//[^\n]*)+) | (?P<num>[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)
  | (?P<tag>\#[A-Za-z_][A-Za-z0-9_]*) | (?P<name>[A-Za-z_][A-Za-z0-9_]*) | (?P<str>"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*')
  | (?P<op>\.\.\.|=>|==|!=|<=|>=|&&|\|\||\?\?|\?\.|\|>|<-|->|[()\[\]{},:;.?+\-*/%<>!=@|])""", re.X)
ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "/": "/", "\\": "\\", '"': '"', "'": "'", "0": "\0"}
U_ESCAPE = re.compile(r"\\u(?:\{([0-9a-fA-F]{1,6})\}|([0-9a-fA-F]{4}))")


class Tok:
    __slots__ = ("kind", "value", "line", "col", "space")     # space: whitespace before it (f (x) isn't a call)

    def __init__(self, kind, value, line, col, space):
        self.kind, self.value, self.line, self.col, self.space = kind, value, line, col, space


def lex(src):
    toks, i, line, ls, space = [], 0, 1, 0, False
    while i < len(src):
        m = TOKEN.match(src, i)

        def err(msg, at=i):
            raise ParseError(msg, line, at - ls + 1)
        if m is None:
            err("unterminated string" if src[i] in "\"'" else "a tag is # followed by a name" if src[i] == "#"
                else f"unexpected character {src[i]!r}")
        kind, text = m.lastgroup, m.group()
        if kind == "space":
            if "\n" in text:
                line, ls = line + text.count("\n"), i + text.rindex("\n") + 1
            i, space = m.end(), True
            continue
        if kind == "num" and toks and toks[-1].kind == "op" and toks[-1].value in (".", "?."):
            text = re.match("[0-9]+", text).group()                     # t.0.1 is two fields
            value = int(text) if len(text) <= 400 and int(text) <= SAFE else err("number too large")
        elif kind == "num":
            value = float(text) if set(text) & set(".eE") else int(text) if len(text) <= 400 else math.inf
            if len(text) > 400 or type(value) is int and value >= MAX_FLOAT_INT or not math.isfinite(value):
                err("number too large")
            value = norm(value)
        elif kind == "str":
            value = unescape(text[1:-1], lambda msg, k: err(msg, i + 1 + k))
        else:
            value, kind = text[1:] if kind == "tag" else text, "under" if text == "_" else kind
        toks.append(Tok(kind, value, line, i - ls + 1, space))
        i, space = i + len(text), False
    return toks + [Tok("eof", None, line, i - ls + 1, space)]


def unescape(s, err):
    out, i = [], 0
    while (j := s.find("\\", i)) >= 0:
        out.append(s[i:j])
        if s[j + 1] != "u":
            out.append(ESCAPES.get(s[j + 1]) or err(f"unknown escape \\{s[j + 1]}", j))
            i = j + 2
            continue
        m = U_ESCAPE.match(s, j) or err("bad \\u escape", j)
        cp, i = int(m.group(1) or m.group(2), 16), m.end()
        lo = U_ESCAPE.match(s, i) if 0xD800 <= cp <= 0xDBFF else None
        if lo and 0xDC00 <= int(lo.group(1) or lo.group(2), 16) <= 0xDFFF:     # a surrogate pair
            cp, i = 0x10000 + ((cp - 0xD800) << 10) + (int(lo.group(1) or lo.group(2), 16) - 0xDC00), lo.end()
        if cp > 0x10FFFF or 0xD800 <= cp <= 0xDFFF:
            err("bad \\u escape" if cp > 0x10FFFF else "a lone surrogate in a string", j)
        out.append(chr(cp))
    return "".join(out) + s[i:]


def structure(toks):
    """-> (match, closes): match maps each bracket token's index to its partner's; closes maps each '<' that closes
    as type arguments to its '>': one with only tokens a type may hold between, at the same bracket level (inside a
    nested bracket anything goes: `Tree<refine(Int, x => x > 0)>`). One pass, so no lookahead is ever repeated."""
    match, closes, opened, levels = {}, {}, [], [[]]
    for k, t in enumerate(toks):
        v = t.value if t.kind == "op" else None
        if v in OPENERS:
            opened.append(k)
            levels.append([])
        elif v in CLOSERS:
            if opened and toks[opened[-1]].value == OPENERS[CLOSERS.index(v)]:
                o = opened.pop()
                match[o], match[k] = k, o
                levels.pop()                     # its pending '<' never close
            else:
                levels[-1] = []                  # a stray closer ends this level
        elif v == "<":
            levels[-1].append(k)
        elif v in (">", ">="):
            if levels[-1]:
                closes[levels[-1].pop()] = k
        elif v not in TYPE_TOKENS and v is not None or v is None and (
                t.kind not in ("name", "str", "num", "tag") or t.kind == "name" and t.value in KEYWORDS - {"null"}):
            levels[-1] = []                      # not a type token: the pending '<' at this level are comparisons
    return match, closes


# ------------------------------------------------------------------------------------------------------ the parser

class Frame:
    """Where a `_` may stand: a "boundary" (becomes `%x => ...` once used), "bound" (`_ => ...`: `_` is its
    parameter) or a kind in BLOCKED, where `_` is an error."""
    __slots__ = ("kind", "name")

    def __init__(self, kind, name=None):
        self.kind, self.name = kind, name


class Parser:
    def __init__(self, src):
        if len(src) > MAX_SOURCE:
            raise ParseError(f"the source is over {MAX_SOURCE} characters", 1, 1)
        self.toks, self.i, self.frames, self.n, self.depth, self.statements = lex(src), 0, [], 0, 0, 0
        self.pair, self.closes = structure(self.toks)
        self.lambdas = {}           # token index of a '(' -> whether it starts a lambda (see lambda_at)
        self.bound = {}             # name -> how many local bindings of it are in scope
        self.extra = frozenset()    # names about to be bound, in scope for library references only: a function's
                                    # parameters in its types and defaults, a letrec's names in all its values

    # -- tokens
    tok = property(lambda self: self.toks[self.i])
    next = property(lambda self: self.toks[min(self.i + 1, len(self.toks) - 1)])

    def at(self, value, kind="op"):
        return self.tok.kind == kind and self.tok.value == value

    def peek(self, value, glued=False):     # the next token is the operator value (glued: with no space before)
        return self.next.kind == "op" and self.next.value == value and not (glued and self.next.space)

    def eat(self, value, kind="op"):
        if self.at(value, kind):
            self.i += 1
            return True
        return False

    def err(self, msg, t=None):
        t = t or self.tok
        raise ParseError(msg, t.line, t.col)

    def expect(self, value, what=None, kind="op"):
        if not self.eat(value, kind):
            self.err(what or f"expected {value!r}, got {'the end' if self.tok.kind == 'eof' else repr(self.tok.value)}")

    def name(self, what="a name"):
        t = self.tok
        if t.kind != "name" or t.value in KEYWORDS:
            self.err(f"expected {what}")
        self.i += 1
        return self.bindable(t.value, t)

    def bindable(self, name, t=None):
        if name in SPECIAL:
            self.err(f"{name!r} is reserved: choose another name", t)
        return name

    def fresh(self, base):
        self.n += 1
        return f"%{base}{self.n}"

    def nested(self, parse, *a):
        self.depth += 1
        if self.depth > MAX_DEPTH:
            self.err("nested too deeply")
        try:
            return parse(*a)
        finally:
            self.depth -= 1

    def items(self, open_, close, parse):
        self.expect(open_)
        out = []
        while not self.at(close):
            out.append(parse())
            if not self.eat(","):
                break
        self.expect(close)
        return out

    def paren(self, parse):
        self.expect("(")
        e = parse()
        self.expect(")")
        return e

    # -- scope: local names shadow BUILTINS, TYPE_NAMES and the library names operators use
    def local(self, name):
        return self.bound.get(name, 0) > 0

    def bind(self, names, delta=1):
        for n in names:
            self.bound[n] = self.bound.get(n, 0) + delta

    def scoped(self, names, parse, *a):
        self.bind(names)
        try:
            return parse(*a)
        finally:
            self.bind(names, -1)

    def lib(self, name):
        """The library's `name`, which no local binding can capture."""
        return "lisse:" + name if self.local(name) or name in self.extra else name

    def extended(self, names, parse, *a):
        """parse() with names in scope for library references only."""
        extra, self.extra = self.extra, self.extra | set(names)
        try:
            return parse(*a)
        finally:
            self.extra = extra

    def skip(self, k):
        """The index after token k, a bracket group skipped whole."""
        return self.pair.get(k, k) + 1 if self.toks[k].kind == "op" and self.toks[k].value in OPENERS else k + 1

    # -- `_` placeholders
    def boundary(self, parse, passes=False):
        """parse(), made `%x => ...` if a `_` inside stands for its parameter. A bare `_` argument of a call passes
        outward (passes): `map(xs, f(_))` is `map(xs, %x => f(%x))`."""
        f, start = Frame("boundary"), self.tok
        e = self.within(f, parse)
        if f.name is None:
            return e
        if e != f.name:
            return ["fn", [f.name], e]
        if passes and self.frames:
            return self.placeholder(start)
        self.err("a bare `_` where a function is expected: write the function (x => ...)", start)

    def within(self, frame, parse, *a):
        self.frames.append(frame)
        try:
            return parse(*a)
        finally:
            self.frames.pop()

    def placeholder(self, t):
        for f in reversed(self.frames):
            if f.kind == "boundary":
                f.name = f.name or self.fresh("x")
            if f.kind in ("boundary", "bound"):
                return f.name
            self.err(BLOCKED[f.kind], t)
        self.err("`_` outside any expression", t)

    # -- programs and modules
    def program(self):
        e = self.boundary(self.expr)
        if self.tok.kind != "eof":
            self.err(f"unexpected {self.tok.value!r}")
        return e

    def module(self):
        """let and letrec declarations ending with `;` -> nested lets ending in the record of the names bound."""
        wraps, names = [], []
        self.frames.append(Frame("boundary"))
        while self.tok.kind != "eof":
            if not self.at("let", "name") and not self.at("letrec", "name"):
                self.err(f"a module holds only `let` and `letrec` declarations, got {self.tok.value!r}")
            own, wrap = self.let_head()
            self.expect(";", "expected ';' after a declaration")
            wraps.append(wrap)
            self.bind(own)
            names += own
        body = {n: n for n in sorted(set(names))}
        for wrap in reversed(wraps):
            body = wrap(body)
        return body

    # -- expressions
    def expr(self):
        return self.nested(self._expr)

    def _expr(self):
        t = self.tok
        if t.kind == "name" and t.value in ("let", "letrec"):
            own, wrap = self.let_head()
            self.expect(";", "expected ';' after a let's value")
            return wrap(self.scoped(own, self.expr))
        if t.kind == "name" and t.value in ("do", "strict"):
            return self.do() if t.value == "do" else self.err("`strict` is not available yet")
        lam = self.try_lambda()
        return lam if lam is not None else self.pipe()

    def let_head(self):
        """`let pat [: T] = e` or `letrec f [: T] = e and ...` -> (names bound, wrap(body))."""
        if self.eat("letrec", "name"):
            binds = self.extended(self.letrec_names(), self.letrec_binds)
            return list(binds), lambda body: ["letrec", binds, body]
        self.i += 1
        pat, own = self.pattern()
        return own, self.let_value(pat)

    def let_value(self, pat, block=True):
        """`[: T] = value` -> wrap(body), with `_ =` binding nothing."""
        ty = self.type() if self.eat(":") else None
        self.expect("=")
        v = self.within(Frame("let"), self.expr) if block else self.expr()
        v = v if ty is None else [self.lib("check"), v, ty]
        if pat == "_":
            return lambda body, k=self.fresh("_"): ["let", {k: v}, body]
        return (lambda body: ["let", {pat: v}, body]) if isinstance(pat, str) else lambda body: ["match", v, [pat, body]]

    def letrec_names(self):
        """The names a letrec binds, read ahead (each value may use them all): the first, and each after an `and`
        of this letrec, not of a let or letrec inside a value (each of those ends at its own `;`)."""
        k, names, inner = self.i, [], 0
        if self.toks[k].kind == "name":
            names.append(self.toks[k].value)
        while self.toks[k].kind != "eof" and not (self.toks[k].kind == "op" and self.toks[k].value in CLOSERS):
            t = self.toks[k]
            if self.toks[k - 1].kind == "op" and self.toks[k - 1].value in (".", "?."):
                pass                                # a field: o.let, o.and
            elif t.kind == "name" and t.value in ("let", "letrec"):
                inner += 1
            elif t.kind == "op" and t.value == ";":
                if not inner:
                    break
                inner -= 1
            elif t.kind == "name" and t.value == "and" and not inner and self.toks[k + 1].kind == "name":
                names.append(self.toks[k + 1].value)
            k = self.skip(k)
        return names

    def letrec_binds(self):
        names, out = [], {}                 # every name is in scope in every value (see letrec_names)
        try:
            while True:
                t, name = self.tok, self.name()
                if name in names:
                    self.err(f"{name} is bound twice", t)
                names.append(name)
                self.bind([name])
                out[name] = self.let_value(name)(None)[1][name]
                if not self.eat("and", "name"):
                    return out
        finally:
            self.bind(names, -1)

    def try_lambda(self):
        """x => e, _ => e, (params) [: T] => e; None (nothing read) if this isn't a lambda. A `(` starts one when its
        `)` is followed by `=>`, or by `:` and a return type then `=>`: decided by looking, never by trying."""
        t = self.tok
        if t.kind in ("name", "under") and self.peek("=>") and t.value not in KEYWORDS:
            self.i += 2
            return self.lambda_body([[t.value, [self.bindable(t.value, t)] if t.value != "_" else [], None, NO]], None)
        if not (self.at("(") and self.lambda_at(self.i)):
            return None
        head = self.extended(self.param_names(self.i), self.lambda_head)
        self.expect("=>")
        if len(head[0]) > 1 and any(p[0] == "_" for p in head[0]):
            self.err("`_` is the placeholder's parameter: name the parameters", t)
        return self.lambda_body(*head)

    def lambda_at(self, i):
        """Does the '(' at token i start a lambda: a group of parameters, then `=>`, or `:` a return type `=>`?"""
        if i not in self.lambdas:
            self.lambdas[i] = self._lambda_at(i)
        return self.lambdas[i]

    def _lambda_at(self, i):
        j = self.pair.get(i)
        if j is None or not self.params_at(i, j) or self.toks[j + 1].kind != "op":
            return False
        if self.toks[j + 1].value == "=>":
            return True
        if self.toks[j + 1].value != ":":
            return False
        k, angle = j + 2, 0                     # a return type (what a type may hold), then =>
        for _ in range(MAX_RETURN_TYPE):
            t = self.toks[k]
            v = t.value if t.kind == "op" else None
            if v == "=>":
                return angle == 0
            if v in OPENERS:
                if k not in self.pair:
                    return False
            elif v == "<":
                angle += 1
            elif v in (">", ">="):
                angle -= 1
                if angle < 0:
                    return False
            elif v is not None:
                if v not in ((".", "?.", "@", "|", "->") if angle == 0 else (",", ":", ".", "|", "->")):
                    return False
            elif not (t.kind in ("str", "num", "tag") or t.kind == "name" and (t.value not in KEYWORDS or
                                                                                t.value == "null")):
                return False
            k = self.skip(k)
        return False

    def skip_type(self, k):
        """skip(k), and a `<...>` that closes as type arguments skipped whole: `(g: Fn<Int, Int>)`."""
        return self.closes[k] + 1 if k in self.closes else self.skip(k)

    def params_at(self, i, j):
        """Do the tokens between the '(' at i and the ')' at j read as parameters: patterns, each with an optional
        `: T` or `= d`? (`(a + 1)` and `(f(a))` don't.)"""
        toks, k = self.toks, i + 1
        while k < j:
            t = toks[k]
            v = t.value if t.kind == "op" else None
            if t.kind == "name" and (t.value not in KEYWORDS or t.value in CONSTANTS):
                k += 1
                if t.value in TAG_HELPERS and toks[k].kind == "op" and toks[k].value == "(":
                    k = self.skip(k)
            elif t.kind in ("under", "num", "str"):
                k += 1
            elif v == "-" and toks[k + 1].kind == "num":
                k += 2
            elif t.kind == "tag":
                k += 1
                if toks[k].kind == "op" and toks[k].value == "(" and not toks[k].space:
                    k = self.skip(k)
            elif v in ("[", "{"):
                k = self.skip(k)
            else:
                return False
            if toks[k].kind == "op" and toks[k].value in (":", "="):
                while k < j and not (toks[k].kind == "op" and toks[k].value == ","):
                    k = self.skip_type(k)
            if k < j and not (toks[k].kind == "op" and toks[k].value == ","):
                return False
            k += 1
        return True

    def param_names(self, i):
        """The names of a lambda's plain parameters (`(a, b: T = d)`), read ahead: each is in scope in every
        parameter's type and default."""
        names, k, j = [], i + 1, self.pair[i]
        while k < j:
            t, n = self.toks[k], self.toks[k + 1]
            if t.kind == "name" and t.value not in KEYWORDS and n.kind == "op" and n.value in (":", "=", ",", ")"):
                names.append(t.value)
            while k < j and not (self.toks[k].kind == "op" and self.toks[k].value == ","):
                k = self.skip(k)
            k += 1
        return names

    def lambda_head(self):
        """-> ([[pattern, names, type, default]...], return type)."""
        seen = set()

        def param():
            t, (pat, own) = self.tok, self.pattern()
            if seen & set(own):
                self.err(f"{min(seen & set(own))} is bound twice", t)
            seen.update(own)
            ty = self.type() if self.eat(":") else None
            return [pat, own, ty, self.within(Frame("default"), self.nested, self.pipe) if self.eat("=") else NO]
        params = self.items("(", ")", param)
        return params, self.type() if self.eat(":") else None

    def lambda_body(self, params, ret):
        """["fn", params, body]: a destructuring parameter is a fresh name the body matches."""
        if len(params) == 1 and params[0][0] == "_":
            u = self.fresh("x")
            out = ["fn", [param(u, *params[0][2:])], self.within(Frame("bound", u), self.expr)]
        else:
            body = self.scoped([n for p in params for n in p[1]], self.within, Frame("lambda"), self.expr)
            names = [p[0] if isinstance(p[0], str) else self.fresh("p") for p in params]
            for name, p in reversed(list(zip(names, params))):
                body = body if name is p[0] else ["match", name, [p[0], body]]
            out = ["fn", [param(name, *p[2:]) for name, p in zip(names, params)], body]
        return out + [{"returns": ret}] if ret is not None else out

    def pipe(self):
        left = self.ternary()
        while self.eat("|>"):
            lam, t = self.try_lambda(), self.tok
            if lam is not None:
                left = [lam, left]
            elif t.kind == "name" and t.value in BUILTINS and not self.local(t.value) and self.peek("(", True):
                self.i += 1                                   # xs |> take(5): xs is the built-in's first argument
                left = self.postfix([t.value, left] + self.args(t.value, 1))
            else:                                             # x |> g(a) is g(x, a); x |> g is g(x)
                seen = []
                rhs = self.boundary(lambda: seen.append(self.postfix(self.primary())) or seen[0])
                left = [rhs[0], left] + rhs[1:] if rhs is seen[0] and self.called else [rhs, left]
        return left

    def ternary(self):
        c = self.binary(0)
        if not self.eat("?"):
            return c
        a = self.try_lambda() or self.nested(self.ternary)
        self.expect(":", "expected ':' in c ? a : b")
        return ["if", c, a, self.try_lambda() or self.nested(self.ternary)]

    def binary(self, minp):
        left, union = self.unary(), None       # union: the Union(...) node `A | B` built here, extended by `| C`
        while True:
            t = self.tok
            if t.kind == "name" and t.value == "is" and minp <= 5:
                tag = self.next
                if not (tag.kind == "tag" or tag.kind == "name" and tag.value in TAG_HELPERS | {"none"}):
                    self.err("expected a tag after `is` (#name, some, none, ok, err, known, unknown)", tag)
                self.i += 2
                left = [self.lib("is_tag"), left, ["quote", tag.value]]
                continue
            if self.at("<-"):
                self.err("`<-` outside a do block (for a comparison write `a < -1`)")
            if t.kind != "op" or BINARY.get(t.value, -1) < minp:
                return left
            self.i += 1
            right = self.nested(self.binary, BINARY[t.value] + (t.value != "??"))     # ?? is right-associative
            if t.value == "|":                  # A | B | C is Union(A, B, C), as in a type
                if left is union:
                    union.append(right)
                else:
                    left = union = [self.lib("Union"), left, right]
            elif t.value in ("&&", "||"):
                right = ["if", right, True, False]
                left = ["if", left, right, False] if t.value == "&&" else ["if", left, True, right]
            else:
                left = [self.lib("or_else"), left, ["fn", [], right]] if t.value == "??" else \
                    [self.lib(LIB[t.value]), left, right]

    def unary(self):
        if self.eat("!"):
            return [self.lib("not"), self.nested(self.unary)]
        if not self.eat("-"):
            return self.postfix(self.primary())
        e = self.nested(self.unary)
        if isinstance(e, (int, float)) and not isinstance(e, bool):
            return norm(-e) if e != 0 else 0
        return [self.lib("neg"), e]

    def args(self, builtin=None, offset=0):
        """A call's arguments: each a boundary, but a built-in's only at its function parameters."""
        def arg():
            if builtin is None:
                return self.boundary(self.expr, True)
            return self.boundary(self.expr) if len(out) + offset in FN_PARAMS.get(builtin, ()) else self.expr()
        out = []
        return self.items("(", ")", lambda: out.append(arg()) or out[-1])

    def postfix(self, e):
        self.called = False                     # whether the last suffix was a call (for `|>`)
        while True:
            t, f = self.tok, self.next
            if t.kind != "op" or t.value not in (".", "?.", "[", "(", "@") or t.value == "(" and t.space or \
                    t.value == "." and f.kind not in ("name", "num", "under"):
                return e
            self.called, self.i = t.value == "(", self.i + 1
            if t.value in (".", "?."):
                if f.kind not in ("name", "num") and t.value == "?." or f.value in KEYWORDS and t.value == "?.":
                    self.err("expected a field after ?.", f)
                self.i += 1
                e = [self.lib("get" if t.value == "." else "get_opt"), e, f.value if f.kind == "num" else ["quote", f.value]]
            elif t.value == "[":
                e = [self.lib("get"), e, self.expr()]
                self.expect("]")
            elif t.value == "(":
                self.i -= 1
                e = [e] + self.args(e if isinstance(e, str) and e in BUILTINS and not self.local(e) else None)
                self.called = True
            else:
                e = [self.lib("bind"), e, self.primary()]

    def primary(self):
        t = self.tok
        if t.kind in ("num", "str", "under", "tag") or t.kind == "name" and t.value in ("true", "false", "null", "match", "if"):
            self.i += 1
        if t.kind in ("num", "str"):
            return t.value if t.kind == "num" else ["quote", t.value]
        if t.kind == "under":
            return self.placeholder(t)
        if t.kind == "tag":
            return [self.lib("tag"), ["quote", t.value]] + ([self.paren(self.expr)] if self.at("(") and not self.tok.space else [])
        if t.kind == "name" and t.value in CONSTANTS:
            return CONSTANTS[t.value]
        if t.kind == "name" and t.value == "match":
            return self.match()
        if t.kind == "name" and t.value == "if":
            c = self.nested(self.pipe)
            self.expect("then", "expected 'then' after the condition of if", "name")
            a = self.expr()
            self.expect("else", "expected 'else' (if c then a else b)", "name")
            return ["if", c, a, self.expr()]
        if t.kind == "name" and t.value in ("let", "letrec", "do", "strict"):
            return self.expr()
        if t.kind == "name" and t.value not in KEYWORDS:
            if (t.value in TYPE_NAMES or t.value[:1].isupper()) and self.peek("<", True) and \
                    (t.value in TYPE_NAMES and not self.local(t.value) or self.angle_closes(self.i + 1)):
                return self.type_atom()                       # List<Int>, Tree<T>; but N<M is a comparison
            return self.name()
        if self.at("("):
            lam = self.try_lambda()
            return lam if lam is not None else self.paren(self.expr)
        if self.at("["):
            return [self.lib("list")] + self.items("[", "]", self.expr)
        if self.at("{"):
            return self.record()
        self.err("unexpected end of input" if t.kind == "eof" else f"unexpected {t.value!r}")

    def record(self, typed=False):
        """{a: e, b, "c d": e}; with `b?: T` or `...` (or typed) a record type."""
        fields, optional, open_ = {}, [], []

        def field():
            t = self.tok
            if self.eat("..."):
                return open_.append(True)
            if t.kind not in ("name", "str"):
                self.err("expected a field name")
            if t.value in fields:
                self.err(f"field {t.value} given twice")
            self.i += 1
            if self.at("?") and (typed or self.peek(":")):
                self.i += 1
                optional.append(t.value)
            if typed or self.at(":"):
                self.expect(":")
                fields[t.value] = self.type() if typed else self.expr()
            elif t.kind != "name" or t.value in KEYWORDS:
                self.err("a shorthand field is a name", t)
            else:
                fields[t.value] = self.bindable(t.value, t)
        self.items("{", "}", lambda: None if open_ else field())
        if not optional and not open_:
            return fields
        return [self.lib("Record"), fields, {"optional": ["quote", optional], "open": bool(open_)}]

    def match(self):
        subject = self.expr()

        def arm():
            pat, own = self.pattern()
            self.expect("=>")
            return [pat, self.scoped(own, self.expr)]
        arms = self.items("{", "}", arm)
        return ["match", subject] + arms if arms else self.err("a match needs at least one arm")

    # -- do blocks: every step calls the block's dictionary, held in a fresh name (C, or the first computation's)
    def do(self):
        self.i += 1
        c = self.fresh("C")
        ctx = self.name("a context (Option, Result, Known, List, Extension)") if self.tok.kind == "name" else \
            self.paren(self.expr) if self.at("(") else NO
        self.expect("{")
        if self.at("}"):
            self.err("an empty do block: its value and context are unknown")
        head = None if ctx is NO else ["let", {c: [self.lib("as_dictionary"), ctx]}]
        body = self.within(Frame("do"), self.statements_of, c, head is not None)
        self.expect("}")
        return body if head is None else head + [body]

    def statements_of(self, c, known):
        steps, own, depth, binds = [], [], 0, known      # binds: whether the block's context is known
        try:
            while True:
                self.statements, depth = self.statements + 1, depth + 1
                if self.statements > MAX_STATEMENTS:
                    self.err(f"a do block of more than {MAX_STATEMENTS} statements (split it into functions)")
                get, names = self.lib("get"), []
                if self.eat("<-"):
                    e = self.expr()
                    steps.append(lambda _, e=e, k=known, ic=self.lib("in_context"): [ic, c, e] if k else e)
                    binds = self.at("}") or self.err("`<- e` ends a do block")
                    break
                if self.eat("let", "name"):
                    pat, names = self.pattern()
                    steps.append(self.let_value(pat, block=False))
                    self.expect(";", "expected ';' after a let in a do block")
                else:
                    bind = self.try_bind_head()
                    e = self.expr()
                    if bind is None and not self.at(";"):
                        if not self.at("}"):
                            self.err("expected ';' or '}' in a do block")
                        steps.append(lambda _, e=e, g=get: [[g, c, ["quote", "pure"]], e])
                        break
                    self.expect(";", "expected ';' after a binding (a do block ends with an expression)")
                    if bind is None and self.at("}"):
                        self.err("a do block ends with an expression, not ';'")
                    pat, names, ty = bind or ("_", [], None)
                    steps.append(self.step(c, known, get, e, pat, ty))
                    known = binds = True
                self.bind(names)
                own += names
        finally:
            self.bind(own, -1)
            self.statements -= depth
        if not binds:
            self.err("this do block binds nothing, so its context is unknown: name it (do Option { ... })")
        node = None
        for wrap in reversed(steps):
            node = wrap(node)
        return node

    def step(self, c, known, get, m, pat, ty):
        """-> wrap(rest): `flat_map(m, pat => rest)` in the block's dictionary; the first step binds it."""
        tmp, cf = pat if isinstance(pat, str) else self.fresh("p"), None if known else self.lib("context_for")

        def wrap(rest):
            k = ["fn", [param(tmp, ty, NO)], rest if tmp is pat else ["match", tmp, [pat, rest]]]
            if known:
                return [[get, c, ["quote", "flat_map"]], m, k]
            mv = self.fresh("m")
            return ["let", {mv: m}, ["let", {c: [cf, mv]}, [[get, c, ["quote", "flat_map"]], mv, k]]]
        return wrap

    def try_bind_head(self):
        """`pat [: T] <-` -> (pattern, names, type), or None (nothing read): a statement binds when `<-` comes before
        its `;` (outside brackets `<-` means nothing else), decided by looking, never by trying."""
        k = self.i
        while not (self.toks[k].kind == "eof" or self.toks[k].kind == "op" and self.toks[k].value in (";", "<-") or
                   self.toks[k].kind == "op" and self.toks[k].value in CLOSERS):
            k = self.skip(k)
        if not (self.toks[k].kind == "op" and self.toks[k].value == "<-"):
            return None
        pat, own = self.pattern()
        ty = self.extended(own if isinstance(pat, str) else [], self.type) if self.eat(":") else None   # it sees the name
        self.expect("<-")
        return pat, own, ty

    # -- patterns -> (canonical pattern, the names it binds)
    def pattern(self):
        own, t = [], self.tok
        pat = self.nested(self._pattern, own)
        if len(set(own)) < len(own):
            self.err(f"{next(n for n in own if own.count(n) > 1)} is bound twice in this pattern", t)
        return pat, own

    def _pattern(self, own):
        t = self.tok
        self.i += 1
        if t.kind == "under":
            return "_"
        if t.kind == "tag" or t.kind == "name" and t.value in TAG_HELPERS and self.at("("):
            sub = self.at("(") and (t.kind == "name" or not self.tok.space)        # some (x), but #t (x) is #t
            return ["tag", t.value] + ([self.paren(lambda: self.nested(self._pattern, own))] if sub else [])
        if t.kind == "name" and t.value in ("none", "true", "false", "null"):
            return ["tag", "none"] if t.value == "none" else CONSTANTS[t.value]
        if t.kind in ("num", "str"):
            return t.value if t.kind == "num" else ["quote", t.value]
        if t.kind == "op" and t.value == "-" and self.tok.kind == "num":
            self.i += 1
            return norm(-self.toks[self.i - 1].value)
        self.i -= 1
        if t.kind == "name":
            own.append(self.name("a name or a pattern"))
            return own[-1]
        if self.at("["):
            return ["list"] + self.items("[", "]", lambda: self.nested(self._pattern, own))
        if self.at("{"):
            fields = self.items("{", "}", lambda: self.field_pattern(own))
            if len({k for k, _ in fields}) < len(fields):
                self.err("a field is matched twice in this pattern", t)
            return dict(fields)
        self.err("expected a pattern")

    def field_pattern(self, own):
        k = self.tok
        if k.kind not in ("name", "str"):
            self.err("expected a field name")
        self.i += 1
        if self.eat(":"):
            return k.value, self.nested(self._pattern, own)
        if k.kind != "name":
            self.err("a shorthand field is a name", k)
        own.append(self.bindable(k.value, k))
        return k.value, k.value

    # -- types: canonical type expressions
    def type(self):
        return self.within(Frame("type"), self._type)      # a `_` never escapes a type

    def _type(self):
        parts = [self.nested(self.type_atom)]
        while self.eat("|"):
            parts.append(self.nested(self.type_atom))
        return parts[0] if len(parts) == 1 else [self.lib("Union")] + parts

    def angle_closes(self, i):
        """Does the '<' at token i close with a '>', with only tokens a type may hold between? (see structure)"""
        return i in self.closes

    def type_args(self):
        """<T, ...>; a `>=` after it is split: List<Int>= ..."""
        self.i += 1
        out = [self.type_or_interface()]
        while self.eat(","):
            out.append(self.type_or_interface())
        t = self.tok
        if t.kind == "op" and t.value == ">=":
            self.toks[self.i] = Tok("op", "=", t.line, t.col + 1, False)
        else:
            self.expect(">")
        return out

    def type_or_interface(self):
        t = self.tok
        if t.kind == "str" or t.kind == "name" and t.value not in TYPE_NAMES and self.peek(":"):
            self.i += 1 if t.kind == "str" else 2
            return ["quote", t.value if t.kind == "str" else t.value + ":" + self.name("an interface name")]
        return self.type()

    def type_atom(self):
        t = self.tok
        if t.kind == "tag":
            self.i += 1
            return [self.lib("Tag"), ["quote", t.value]] + ([self.paren(self.type)] if self.at("(") and not self.tok.space else [])
        if t.kind == "name" and t.value in KEYWORDS - {"null"}:
            self.err(f"unexpected {t.value!r} in a type")
        if t.kind == "name" and (t.value == "null" or t.value in TYPE_NAMES and not self.peek("(", True)):
            self.i += 1
            return self.lib("Null") if t.value == "null" else self.type_ctor(t, self.type_args() if self.at("<") and not self.tok.space else [])
        if t.kind == "name" and not self.peek("(", True) and self.peek("<", True):
            self.i += 1
            return [self.bindable(t.value, t)] + self.type_args()             # Tree<T>: a user's type constructor
        if t.kind == "name":
            return self.postfix(self.primary())                               # Vector(n, T), Port, content.new
        if self.at("["):
            return [self.lib("Tuple")] + self.items("[", "]", self.type)
        if self.at("{"):
            return self.record(typed=True)
        if not self.at("("):
            self.err("expected a type")
        items = self.items("(", ")", self.type)
        if self.eat("->"):
            return [self.lib("Fn"), [self.lib("list")] + items, self.type()]
        return items[0] if len(items) == 1 else self.err("expected '->' after a parameter list type")

    def type_ctor(self, t, args):
        arity = ARITY[t.value]
        if len(args) > arity:
            self.err(f"{t.value} takes {arity} type parameter{'s' if arity != 1 else ''}", t)
        args += [self.lib("Any")] * (arity - len(args))     # List is List<Any>
        if t.value == "Ref":                    # Ref<Any>, Ref<File>, Ref<"doc:file">, Ref<doc:file>
            a = args[0]
            if a not in ("Any", self.lib("Any")) and not (isinstance(a, list) and a[0] == "quote"):
                a = ["quote", a] if isinstance(a, str) and a not in TYPE_NAMES else \
                    self.err("Ref<...> takes an interface name (Ref<content>) or Any", t)
            return [self.lib("Ref"), a]
        if t.value == "Fn":
            return [self.lib("Fn"), [self.lib("list"), args[0]], args[1]]
        return [self.lib(t.value)] + args if arity else t.value


def param(name, ty, default):
    if ty is None and default is NO:
        return name
    return {"name": name, **({"type": ty} if ty is not None else {}), **({"default": default} if default is not NO else {})}


def _run(src, read):
    p = Parser(src)
    if sys.getrecursionlimit() < 20000:         # MAX_DEPTH levels need about 20 Python frames each; raised, never
        sys.setrecursionlimit(20000)            # lowered again (another thread may be deep in a parse)
    try:
        return read(p)
    except RecursionError:
        p.err("nested too deeply for the parser (the host stack ran out)")


def parse(src):
    """Source -> canonical expression. Raises ParseError."""
    return _run(src, Parser.program)


def parse_module(src):
    """Module source -> the canonical module expression (spec/modules.md). Raises ParseError."""
    return _run(src, Parser.module)
