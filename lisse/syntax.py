"""Lexer and parser: Twig source text -> core (SPEC §4, §5). The core is the language; this is one way to write it.

The lexer and literal rules are v1's (Grovy grovylib/twig.py); the grammar adds tags, types, `@`, `do` and `strict`.
"""

import math

from .values import SAFE, MAX_FLOAT_INT, norm

VERSION = 2
MAX_SOURCE = 65536
MAX_DEPTH = 100
MAX_STATEMENTS = 250       # do statements nested (they nest the rest of the block), across nested blocks

# Built-in names known to the parser (for the `_` rule and `|>`); the evaluator defines each (a test checks).
BUILTINS = {
    "some", "none", "ok", "err", "known", "unknown", "ref",
    "map", "flat_map", "product", "apply", "pure", "sequence", "traverse", "attempt", "effects", "describe",
    "context_of", "to_result", "to_option",
    "filter", "reduce", "sort_by", "sort", "reverse", "take", "drop", "zip", "any", "all", "count", "sum", "min",
    "max", "group_by", "unique", "range", "len", "find", "first", "last", "concat",
    "keys", "values", "entries", "merge", "pick", "omit", "has", "get",
    "lower", "upper", "trim", "split", "join", "contains", "starts_with", "ends_with", "replace", "str",
    "round", "floor", "ceil", "abs", "clamp",
    "sig", "id", "compose", "encode",
    "Option", "Result", "Known", "List", "Plan",
}
# a built-in's function parameters, by position (the receiver / piped value is 0): `_` expands there
FN_PARAMS = {"map": (1,), "filter": (1,), "flat_map": (1,), "sort_by": (1,), "any": (1,), "all": (1,),
             "count": (1,), "group_by": (1,), "find": (1,), "reduce": (2,), "traverse": (1,), "compose": (0, 1)}
TAG_HELPERS = {"some", "ok", "err", "known", "unknown"}   # name(p) in a pattern is a tag pattern; `none` too
TYPE_NAMES = {"Type", "Any", "Null", "Bool", "Num", "Int", "Str", "List", "Map", "Option", "Result", "Known", "Fn",
              "Callable", "Plan", "Ref", "Watch", "Promise", "Stream"}
KEYWORDS = {"let", "letrec", "and", "if", "then", "else", "match", "is", "true", "false", "null", "do", "strict"}


class ParseError(ValueError):
    def __init__(self, message, line, col):
        super().__init__(f"{line}:{col}: {message}")
        self.message, self.line, self.col = message, line, col


# ------------------------------------------------------------------------------------------------------- the lexer

_ESC = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "/": "/", "\\": "\\", '"': '"', "'": "'", "0": "\0"}
PUNCT3 = {"..."}
PUNCT2 = {"=>", "==", "!=", "<=", ">=", "&&", "||", "??", "?.", "|>", "<-", "->"}
PUNCT1 = set("()[]{},:;.?+-*/%<>!=@|")


class Tok:
    __slots__ = ("kind", "value", "line", "col", "space")

    def __init__(self, kind, value, line, col, space=False):
        self.kind, self.value, self.line, self.col, self.space = kind, value, line, col, space

    def __repr__(self):
        return f"{self.kind}:{self.value!r}@{self.line}:{self.col}"


def _ident_start(c):
    return c == "_" or ("a" <= c <= "z") or ("A" <= c <= "Z")


def _ident_char(c):
    return _ident_start(c) or (c.isascii() and c.isdigit())


def lex(src):
    toks = []
    i, line, ls, n = 0, 1, 0, len(src)

    def err(msg, at=None):
        at = i if at is None else at
        raise ParseError(msg, line, at - ls + 1)

    while True:
        before = i
        while i < n:
            c = src[i]
            if c == "\n":
                i += 1
                line, ls = line + 1, i
            elif c in " \t\r":
                i += 1
            elif src.startswith("//", i):
                while i < n and src[i] != "\n":
                    i += 1
            else:
                break
        space = i > before
        if i >= n:
            toks.append(Tok("eof", None, line, i - ls + 1, space))
            return toks
        c, start, col = src[i], i, i - ls + 1
        member = toks and toks[-1].kind == "op" and toks[-1].value in (".", "?.")
        if c.isascii() and c.isdigit():
            while i < n and src[i].isascii() and src[i].isdigit():
                i += 1
            if i - start > 400:
                err("number too large", start)
            if member:   # after a member '.', only an integer: t.0.1 is two fields
                if int(src[start:i]) > SAFE:
                    err("number too large", start)
                toks.append(Tok("num", int(src[start:i]), line, col, space))
                continue
            isfloat = False
            if i + 1 < n and src[i] == "." and src[i + 1].isascii() and src[i + 1].isdigit():
                isfloat = True
                i += 1
                while i < n and src[i].isascii() and src[i].isdigit():
                    i += 1
            if i < n and src[i] in "eE":
                j = i + 1
                if j < n and src[j] in "+-":
                    j += 1
                if j < n and src[j].isascii() and src[j].isdigit():
                    isfloat = True
                    i = j
                    while i < n and src[i].isascii() and src[i].isdigit():
                        i += 1
            text = src[start:i]
            if len(text) > 400:
                err("number too large", start)
            if isfloat:
                v = float(text)
                if not math.isfinite(v):
                    err("number too large", start)
                toks.append(Tok("num", norm(v), line, col, space))
            else:
                if int(text) >= MAX_FLOAT_INT:
                    err("number too large", start)
                toks.append(Tok("num", norm(int(text)), line, col, space))
            continue
        if c == "#":
            i += 1
            if i >= n or not _ident_start(src[i]):
                err("a tag is # followed by a name", start)
            while i < n and _ident_char(src[i]):
                i += 1
            toks.append(Tok("tag", src[start + 1:i], line, col, space))
            continue
        if _ident_start(c):
            while i < n and _ident_char(src[i]):
                i += 1
            text = src[start:i]
            toks.append(Tok("under" if text == "_" else "name", text, line, col, space))
            continue
        if c in "\"'":
            q = c
            i += 1
            out = []
            while True:
                if i >= n or src[i] == "\n":
                    err("unterminated string", start)
                c = src[i]
                if c == q:
                    i += 1
                    break
                if c != "\\":
                    out.append(c)
                    i += 1
                    continue
                if i + 1 >= n:
                    err("unterminated string", start)
                e = src[i + 1]
                if e in _ESC:
                    out.append(_ESC[e])
                    i += 2
                elif e == "u":
                    at = i
                    cp, i = _lex_u(src, i, err)
                    if 0xD800 <= cp <= 0xDBFF and src.startswith("\\u", i):
                        lo, j = _lex_u(src, i, err)
                        if 0xDC00 <= lo <= 0xDFFF:
                            cp, i = 0x10000 + ((cp - 0xD800) << 10) + (lo - 0xDC00), j
                    if 0xD800 <= cp <= 0xDFFF:
                        err("a lone surrogate in a string", at)
                    out.append(chr(cp))
                else:
                    err(f"unknown escape \\{e}", i)
            toks.append(Tok("str", "".join(out), line, col, space))
            continue
        for size, table in ((3, PUNCT3), (2, PUNCT2), (1, PUNCT1)):
            if src[i:i + size] in table:
                toks.append(Tok("op", src[i:i + size], line, col, space))
                i += size
                break
        else:
            err(f"unexpected character {c!r}")


def _lex_u(src, i, err):
    if src.startswith("{", i + 2):
        j = src.find("}", i + 3)
        h = src[i + 3:j] if j > 0 else ""
        if not (1 <= len(h) <= 6 and all(c in "0123456789abcdefABCDEF" for c in h)) or int(h, 16) > 0x10FFFF:
            err("bad \\u{...} escape", i)
        return int(h, 16), j + 1
    h = src[i + 2:i + 6]
    if len(h) != 4 or not all(c in "0123456789abcdefABCDEF" for c in h):
        err("bad \\u escape", i)
    return int(h, 16), i + 6


# ------------------------------------------------------------------------------------------------------ the parser

# binary operators: token -> (precedence, core head); higher binds tighter
_BIN = {"||": (3, "or"), "&&": (4, "and"), "==": (5, "=="), "!=": (5, "!="), "<": (6, "<"), "<=": (6, "<="),
        ">": (6, ">"), ">=": (6, ">="), "??": (7, "??"), "+": (8, "+"), "-": (8, "-"), "*": (9, "*"),
        "/": (9, "/"), "%": (9, "%")}
_P_IS = 5


class _Frame:
    """A place `_` may expand at. kind: "boundary" (wraps into `_ => ...` if used), "bound" (an explicit `_ =>`
    body: `_` is the parameter) or a blocking kind ("lambda", "let", "do", "default") where `_` is an error."""
    __slots__ = ("kind", "used")

    def __init__(self, kind):
        self.kind, self.used = kind, False


_BLOCK_MSG = {
    "lambda": "`_` inside `x => ...`: name the outer value instead of `_`",
    "let": "`_` in a let's value: write the function out (x => ...)",
    "do": "`_` as a placeholder inside a do block: name it (x => ...); `_ <- m` ignores a result",
    "default": "`_` in a parameter's default",
}


class Parser:
    def __init__(self, src):
        if len(src) > MAX_SOURCE:
            raise ParseError(f"the source is over {MAX_SOURCE} characters", 1, 1)
        self.toks = lex(src)
        self.i = 0
        self.frames = []
        self.scopes = [set()]
        self.tmp = 0
        self.depth = 0
        self.statements = 0
        self.pos = {}      # id(core node) -> (line, col), for the checker's messages

    def mark(self, node, tok):
        if isinstance(node, list):
            self.pos.setdefault(id(node), (tok.line, tok.col))
        return node

    # -- tokens
    @property
    def tok(self):
        return self.toks[self.i]

    def peek(self, k=1):
        return self.toks[min(self.i + k, len(self.toks) - 1)]

    def err(self, msg, tok=None):
        t = tok or self.tok
        raise ParseError(msg, t.line, t.col)

    def at(self, value, kind="op"):
        t = self.tok
        return t.kind == kind and t.value == value

    def at_name(self, value):
        return self.tok.kind == "name" and self.tok.value == value

    def eat(self, value, kind="op"):
        if self.at(value, kind):
            self.i += 1
            return True
        return False

    def expect(self, value, what=None):
        if not self.eat(value):
            got = "the end" if self.tok.kind == "eof" else repr(self.tok.value)
            self.err(f"expected {what or repr(value)}, got {got}")

    def name(self, what="a name"):
        t = self.tok
        if t.kind != "name" or t.value in KEYWORDS:
            self.err(f"expected {what}")
        self.i += 1
        return t.value

    def fresh(self):
        self.tmp += 1
        return f"${self.tmp}"

    def enter(self):
        self.depth += 1
        if self.depth > MAX_DEPTH:
            self.err("nested too deeply")

    def leave(self):
        self.depth -= 1

    # -- scopes (to know whether a name is a built-in or a local shadowing it)
    def is_builtin(self, name):
        return name in BUILTINS and not any(name in s for s in self.scopes)

    def builtin_type(self, name):
        return name in TYPE_NAMES and not any(name in sc for sc in self.scopes)

    ANGLE_OPS = {",", "<", ">", ">=", "(", ")", "[", "]", "{", "}", ":", "?", "|", "->", "...", "."}

    def angle_closes(self, i):
        """Does the '<' at token i close with a matching '>' (or '>='), with only tokens a type may contain between?"""
        toks, angle, nest = self.toks, 0, 0
        while i < len(toks):
            t = toks[i]
            if nest > 0 and t.kind != "eof":          # inside brackets anything goes (refine(Int, x => x > 0))
                if t.kind == "op" and t.value in ("(", "[", "{"):
                    nest += 1
                elif t.kind == "op" and t.value in (")", "]", "}"):
                    nest -= 1
                i += 1
                continue
            if t.kind == "op":
                v = t.value
                if v not in self.ANGLE_OPS:
                    return False
                if v == "<":
                    angle += 1
                elif v in (">", ">="):
                    if nest == 0:
                        angle -= 1
                        if angle == 0:
                            return True
                elif v in ("(", "[", "{"):
                    nest += 1
                elif v in (")", "]", "}"):
                    nest -= 1
                    if nest < 0:
                        return False
            elif t.kind not in ("name", "str", "num", "tag"):
                return False
            elif t.kind == "name" and t.value in KEYWORDS and t.value != "null":
                return False
            i += 1
        return False

    def push_scope(self, names):
        self.scopes.append(set(names))

    def pop_scope(self):
        self.scopes.pop()

    # -- the `_` frames
    def boundary(self, parse, bare_passes=False):
        """Parse with a boundary frame; wrap into `_ => e` if `_` was used inside."""
        f = _Frame("boundary")
        self.frames.append(f)
        start = self.i
        try:
            e = parse()
        finally:
            self.frames.pop()
        if f.used:
            if e == "_" and bare_passes and self.frames:
                # f(_) = x => f(x): a bare `_` belongs to the boundary outside
                self._use_under(self.toks[start])
                return "_"
            if e == "_":
                self.err("a bare `_` where a function is expected: write the function (x => ...)", self.toks[start])
            return ["fn", [["_", None, None]], None, e]
        return e

    def blocked(self, kind, parse):
        f = _Frame(kind)
        self.frames.append(f)
        try:
            return parse()
        finally:
            self.frames.pop()

    def _use_under(self, tok):
        for f in reversed(self.frames):
            if f.kind == "boundary":
                f.used = True
                return
            if f.kind == "bound":
                return
            self.err(_BLOCK_MSG[f.kind], tok)
        self.err("`_` outside any expression", tok)

    # -- entry
    def program(self):
        e = self.boundary(self.expr)
        if self.tok.kind != "eof":
            self.err(f"unexpected {self.tok.value!r}")
        if e == "_":
            self.err("a bare `_` is not an expression: write `x => x`")
        return ["program", VERSION, e]

    def module(self):
        """A module (spec/modules.md): top-level `let` / `letrec` declarations, each ending with `;`, and nothing
        else. -> ["module", [decl...]], decl ["let", pat, type, value] or ["letrec", [[name, type, value]...]].
        Read as a flat list: a module may have any number of declarations."""
        decls, scopes = [], 0
        f = _Frame("boundary")
        self.frames.append(f)
        try:
            while self.tok.kind != "eof":
                if self.at_name("let"):
                    self.i += 1
                    pat = self.pattern()
                    ty = self.type_ann()
                    self.expect("=")
                    value = self.blocked("let", self.expr)
                    self.expect(";", "';' after a let's value")
                    decls.append(["let", pat, ty, value])
                    names = pattern_names(pat)
                elif self.at_name("letrec"):
                    self.i += 1
                    binds, names = [], []
                    while True:
                        name = self.name("a name")
                        if name in KEYWORDS or name == "_":
                            self.err(f"can't bind {name!r}")
                        if name in names:
                            self.err(f"{name} is bound twice")
                        names.append(name)
                        self.push_scope([name])
                        scopes += 1
                        ty = self.type_ann()
                        self.expect("=")
                        binds.append([name, ty, self.blocked("let", self.expr)])
                        if not self.at_name("and"):
                            break
                        self.i += 1
                    self.expect(";", "';' after a letrec's value")
                    decls.append(["letrec", binds])
                else:
                    self.err(f"a module holds only `let` and `letrec` declarations, got {self.tok.value!r}")
                self.push_scope(names)
                scopes += 1
        finally:
            self.frames.pop()
            for _ in range(scopes):
                self.pop_scope()
        return ["module", decls]

    # -- expressions
    def expr(self):
        self.enter()
        try:
            return self._expr()
        finally:
            self.leave()

    def _expr(self):
        t = self.tok
        if t.kind == "name" and t.value == "let":
            return self.let()
        if t.kind == "name" and t.value == "letrec":
            return self.letrec()
        if t.kind == "name" and t.value == "do":
            return self.do()
        if t.kind == "name" and t.value == "strict":
            self.i += 1
            return ["strict", self.expr()]
        lam = self.try_lambda()
        if lam is not None:
            return lam
        return self.pipe()

    def let(self):
        self.i += 1
        pat = self.pattern()
        ty = self.type_ann()
        self.expect("=")
        value = self.blocked("let", self.expr)
        self.expect(";", "';' after a let's value")
        self.push_scope(pattern_names(pat))
        try:
            body = self.expr()
        finally:
            self.pop_scope()
        return ["let", pat, ty, value, body]

    def letrec(self):
        """letrec f = e and g = e; body: recursive bindings (names only); every name is in scope everywhere."""
        self.i += 1
        binds, names = [], []
        scopes = 0
        try:
            while True:
                name = self.name("a name")
                if name in KEYWORDS or name == "_":
                    self.err(f"can't bind {name!r}")
                if name in names:
                    self.err(f"{name} is bound twice")
                names.append(name)
                self.push_scope([name])
                scopes += 1
                ty = self.type_ann()
                self.expect("=")
                value = self.blocked("let", self.expr)
                binds.append([name, ty, value])
                if self.at_name("and"):
                    self.i += 1
                    continue
                break
            self.expect(";", "';' after a letrec's value")
            body = self.expr()
        finally:
            for _ in range(scopes):
                self.pop_scope()
        return ["letrec", binds, body]

    def type_ann(self):
        if self.eat(":"):
            return self.type()
        return None

    def try_lambda(self):
        """x => e, _ => e, (params): T => e. Returns None (position restored) when this isn't a lambda."""
        t = self.tok
        if t.kind in ("name", "under") and self.peek().kind == "op" and self.peek().value == "=>":
            if t.kind == "name" and t.value in KEYWORDS:
                return None
            self.i += 2
            return self.lambda_body([[t.value, None, None]], None)
        if not self.at("("):
            return None
        save = self.i
        try:
            params, ret = self.lambda_head()
        except ParseError:
            self.i = save
            return None
        if not self.at("=>"):
            self.i = save
            return None
        if any(p[0] == "_" for p in params) and len(params) > 1:
            self.err("`_` is the placeholder's parameter: name the parameters", self.toks[save])
        self.i += 1
        return self.lambda_body(params, ret)

    def lambda_head(self):
        self.expect("(")
        params = []
        names = set()
        while not self.at(")"):
            pat = self.pattern(allow_under=True)
            for nm in pattern_names(pat):
                if nm in names:
                    self.err(f"{nm} is bound twice")
                names.add(nm)
            ty = self.type_ann()
            default = None
            if self.eat("="):
                default = self.blocked("default", self.pipe)
                if default is None:
                    default = ["lit", None]       # `= null`: a default, not "no default" (None)
            params.append([pat, ty, default])
            if not self.eat(","):
                break
        self.expect(")")
        ret = self.type_ann()
        return params, ret

    def lambda_body(self, params, ret):
        names = [n for p in params for n in pattern_names(p[0])]
        self.push_scope(names)
        try:
            if len(params) == 1 and params[0][0] == "_":
                f = _Frame("bound")
                self.frames.append(f)
                try:
                    body = self.expr()
                finally:
                    self.frames.pop()
            else:
                body = self.blocked("lambda", self.expr)
        finally:
            self.pop_scope()
        return ["fn", params, ret, body]

    def pipe(self):
        left = self.ternary()
        while self.at("|>"):
            self.i += 1
            lam = self.try_lambda()
            if lam is not None:
                left = ["call", lam, left]
                continue
            t, nxt = self.tok, self.peek()
            if (t.kind == "name" and self.is_builtin(t.value) and nxt.kind == "op" and nxt.value == "("):
                # xs |> take(5): the piped value is the built-in's first argument
                self.i += 1
                left = self.postfix(["call", t.value, left] + self.args(t.value, offset=1))
            else:
                # x |> g(a, b) is g(x, a, b); x |> g is g(x)
                rhs = self.boundary(lambda: self.postfix(self.primary()))
                if isinstance(rhs, list) and rhs and rhs[0] == "call":
                    left = ["call", rhs[1], left] + rhs[2:]
                else:
                    left = ["call", rhs, left]
        return left

    def ternary(self):
        c = self.binary(0)
        if self.eat("?"):
            a = self.pipe_or_lambda()
            self.expect(":", "':' in c ? a : b")
            b = self.pipe_or_lambda()
            return ["if", c, a, b]
        return c

    def pipe_or_lambda(self):
        lam = self.try_lambda()
        return lam if lam is not None else self.ternary()

    def binary(self, minp):
        left = self.unary()
        while True:
            t = self.tok
            if t.kind == "name" and t.value == "is":
                if _P_IS < minp:
                    break
                self.i += 1
                left = ["is", left, self.tag_name()]
                continue
            if t.kind != "op" or t.value not in _BIN:
                if t.kind == "op" and t.value == "<-":
                    self.err("`<-` outside a do block (for a comparison write `a < -1`)")
                break
            p, head = _BIN[t.value]
            if p < minp:
                break
            self.i += 1
            if head == "??":   # right-associative
                right = self.binary(p)
            else:
                right = self.binary(p + 1)
            left = self.mark([head, left, right], t)
        return left

    def tag_name(self):
        t = self.tok
        if t.kind == "tag":
            self.i += 1
            return t.value
        if t.kind == "name" and (t.value in TAG_HELPERS or t.value == "none"):
            self.i += 1
            return t.value
        self.err("expected a tag after `is` (#name, some, none, ok, err, known, unknown)")

    def unary(self):
        t = self.tok
        return self.mark(self._unary(), t)

    def _unary(self):
        if self.eat("!"):
            return ["not", self.unary()]
        if self.at("-"):
            self.i += 1
            e = self.unary()
            if isinstance(e, (int, float)) and not isinstance(e, bool):
                return norm(-e) if e != 0 else 0
            return ["neg", e]
        return self.postfix(self.primary())

    def args(self, callee_builtin=None, offset=0):
        """Arguments of a call. callee_builtin: the built-in's name (its FN_PARAMS are boundaries, other arguments
        transparent), or None (every argument is a boundary; a bare `_` passes outward)."""
        self.expect("(")
        out = []
        while not self.at(")"):
            pos = len(out) + offset
            if callee_builtin is not None:
                if pos in FN_PARAMS.get(callee_builtin, ()):
                    out.append(self.boundary(self.expr))
                else:
                    out.append(self.expr())
            else:
                out.append(self.boundary(self.expr, bare_passes=True))
            if not self.eat(","):
                break
        self.expect(")")
        return out

    def postfix(self, e):
        while True:
            t = self.tok
            if isinstance(e, list):
                self.mark(e, t)
            if t.kind != "op":
                return e
            if t.value == "." and self.peek().kind in ("name", "num", "under"):
                self.i += 1
                f = self.tok
                self.i += 1
                if f.kind == "num":
                    e = [".", e, f.value]
                    continue
                e = [".", e, f.value]       # Lisse: no library methods; r.f(x) reads the field, then calls it
                continue
            if t.value == "?.":
                self.i += 1
                f = self.tok
                if f.kind not in ("name", "num") or (f.kind == "name" and f.value in KEYWORDS):
                    self.err("expected a field after ?.")
                self.i += 1
                e = ["?.", e, f.value]
                continue
            if t.value == "[":
                self.i += 1
                i = self.expr()
                self.expect("]")
                e = ["index", e, i]
                continue
            if t.value == "(" and not t.space:
                b = e if isinstance(e, str) and self.is_builtin(e) else None
                e = ["call", e] + self.args(b)
                continue
            if t.value == "@":
                self.i += 1
                e = ["partial", e, self.primary()]
                continue
            return e

    def primary(self):
        t = self.tok
        if t.kind == "num":
            self.i += 1
            return t.value
        if t.kind == "str":
            self.i += 1
            return ["lit", t.value]
        if t.kind == "under":
            self.i += 1
            self._use_under(t)
            return "_"
        if t.kind == "tag":
            self.i += 1
            if self.at("(") and not self.tok.space:
                self.i += 1
                v = self.expr()
                self.expect(")")
                return ["tag", t.value, v]
            return ["tag", t.value]
        if t.kind == "name":
            if t.value == "true":
                self.i += 1
                return True
            if t.value == "false":
                self.i += 1
                return False
            if t.value == "null":
                self.i += 1
                return None
            if t.value == "match":
                return self.match()
            nxt = self.peek()
            if (t.value in TYPE_NAMES or t.value[:1].isupper()) and nxt.kind == "op" and nxt.value == "<" \
                    and not nxt.space and (self.builtin_type(t.value) or self.angle_closes(self.i + 1)):
                # List<Int> (a built-in type name: always a type), Tree<T> (a matching '>' with only type tokens
                # between); otherwise `N<M` is a comparison. Decided by looking ahead: nothing is parsed twice.
                return ["type", self.type_atom()]
            if t.value == "if":
                self.i += 1
                c = self.pipe()
                if not self.at_name("then"):
                    self.err("expected 'then' after the condition of if")
                self.i += 1
                a = self.expr()
                if not self.at_name("else"):
                    self.err("expected 'else' (if c then a else b)")
                self.i += 1
                return ["if", c, a, self.expr()]
            if t.value in ("let", "letrec", "do", "strict"):
                return self.expr()
            if t.value in KEYWORDS:
                self.err(f"unexpected {t.value!r}")
            self.i += 1
            return t.value
        if t.kind == "op":
            if t.value == "(":
                lam = self.try_lambda()
                if lam is not None:
                    return lam
                self.i += 1
                e = self.expr()
                self.expect(")")
                return e
            if t.value == "[":
                self.i += 1
                items = []
                while not self.at("]"):
                    items.append(self.expr())
                    if not self.eat(","):
                        break
                self.expect("]")
                return ["list"] + items
            if t.value == "{":
                return self.record()
        if t.kind == "eof":
            self.err("unexpected end of input")
        self.err(f"unexpected {t.value!r}")

    def record(self):
        self.expect("{")
        fields = []
        seen = set()
        optional, open_ = [], False
        while not self.at("}"):
            if self.eat("..."):          # {a: Int, ...}: an open record type
                open_ = True
                break
            t = self.tok
            if t.kind == "str":
                k = t.value
                self.i += 1
            elif t.kind == "name":
                k = t.value
                self.i += 1
            else:
                self.err("expected a field name")
            if k in seen:
                self.err(f"field {k} given twice", t)
            seen.add(k)
            if self.at("?") and self.peek().kind == "op" and self.peek().value == ":":
                self.i += 1               # b?: T, an optional field of a record type
                optional.append(k)
            if self.eat(":"):
                fields.append([k, self.expr()])
            else:
                if t.kind != "name" or k in KEYWORDS:
                    self.err("a shorthand field is a name", t)
                fields.append([k, k])
            if not self.eat(","):
                break
        self.expect("}")
        if optional or open_:
            return ["type", ["Record", {k: ["expr", v] for k, v in fields}, optional, open_]]
        return ["record"] + fields

    def match(self):
        self.i += 1
        e = self.expr()
        self.expect("{")
        arms = []
        while not self.at("}"):
            pat = self.pattern(refutable=True)
            self.expect("=>")
            self.push_scope(pattern_names(pat))
            try:
                body = self.expr()
            finally:
                self.pop_scope()
            arms.append([pat, body])
            if not self.eat(","):
                break
        self.expect("}")
        if not arms:
            self.err("a match needs at least one arm")
        return ["match", e] + arms

    # -- do blocks
    def do(self):
        self.i += 1
        ctx = None
        if self.tok.kind == "name" and not self.at("{"):
            ctx = self.name("a context (Option, Result, Known, List, Plan)")
        elif self.at("("):
            self.i += 1
            ctx = self.expr()
            if ctx is None:
                ctx = ["lit", None]          # do (null) { ... }: a (bad) dictionary, not "none named"
            self.expect(")")
        self.expect("{")
        if self.at("}"):
            self.err("an empty do block: its value and context are unknown")
        body = self.blocked("do", lambda: self.do_stmts(ctx is not None))
        self.expect("}")
        return ["do", ctx, body]

    def do_stmts(self, has_ctx):
        stmts = []   # (kind, pattern, type, expr)
        scopes = depth = 0
        try:
            while True:
                self.statements += 1         # each statement nests the rest of the block
                depth += 1
                if self.statements > MAX_STATEMENTS:
                    self.err(f"a do block of more than {MAX_STATEMENTS} statements (split it into functions)")
                if self.eat("<-"):
                    e = self.expr()
                    if not self.at("}"):
                        self.err("`<- e` ends a do block")
                    stmts.append(("cont", None, None, e))
                    break
                if self.at_name("let"):
                    self.i += 1
                    pat = self.pattern()
                    ty = self.type_ann()
                    self.expect("=")
                    e = self.expr()
                    self.expect(";", "';' after a let in a do block")
                    stmts.append(("let", pat, ty, e))
                    self.push_scope(pattern_names(pat))
                    scopes += 1
                    continue
                bind = self.try_bind_head()
                if bind is not None:
                    pat, ty = bind
                    e = self.expr()
                    self.expect(";", "';' after a binding (a do block ends with an expression)")
                    stmts.append(("bind", pat, ty, e))
                    self.push_scope(pattern_names(pat))
                    scopes += 1
                    continue
                e = self.expr()
                if self.eat(";"):
                    if self.at("}"):
                        self.err("a do block ends with an expression, not ';'")
                    stmts.append(("seq", None, None, e))
                    continue
                if not self.at("}"):
                    self.err("expected ';' or '}' in a do block")
                stmts.append(("pure", None, None, e))
                break
        finally:
            for _ in range(scopes):
                self.pop_scope()
            self.statements -= depth
        if not has_ctx and not any(s[0] in ("bind", "seq", "cont") for s in stmts):
            self.err("this do block binds nothing, so its context is unknown: name it (do Option { ... })")
        node = None
        for kind, pat, ty, e in reversed(stmts):
            if kind in ("pure", "cont"):
                node = [kind, e]
            elif kind == "seq":
                node = ["seq", e, node]
            else:
                node = [kind, pat, ty, e, node]
        return node

    def try_bind_head(self):
        save = self.i
        try:
            pat = self.pattern(refutable=True)
            ty = self.type_ann()
        except ParseError:
            self.i = save
            return None
        if self.eat("<-"):
            return pat, ty
        self.i = save
        return None

    # -- patterns
    def pattern(self, allow_under=True, refutable=True):
        self.enter()
        try:
            return self._pattern(allow_under, refutable)
        finally:
            self.leave()

    def _pattern(self, allow_under, refutable):
        t = self.tok
        if t.kind == "under":
            self.i += 1
            return "_"
        if t.kind == "tag":
            self.i += 1
            if self.at("(") and not self.tok.space:
                self.i += 1
                p = self.pattern()
                self.expect(")")
                return ["tag", t.value, p]
            return ["tag", t.value]
        if t.kind == "name":
            if t.value in TAG_HELPERS and self.peek().kind == "op" and self.peek().value == "(":
                self.i += 2
                p = self.pattern()
                self.expect(")")
                return ["tag", t.value, p]
            if t.value == "none":
                self.i += 1
                return ["tag", "none"]
            if t.value in ("true", "false", "null"):
                self.i += 1
                return ["lit", {"true": True, "false": False, "null": None}[t.value]]
            return self.name("a name or a pattern")
        if t.kind in ("num", "str"):
            self.i += 1
            return ["lit", t.value]
        if t.kind == "op" and t.value == "-" and self.peek().kind == "num":
            self.i += 2
            return ["lit", norm(-self.toks[self.i - 1].value)]
        if self.eat("["):
            items = []
            while not self.at("]"):
                items.append(self.pattern())
                if not self.eat(","):
                    break
            self.expect("]")
            return ["tuple"] + items
        if self.eat("{"):
            fields = []
            while not self.at("}"):
                k = self.tok
                if k.kind not in ("name", "str"):
                    self.err("expected a field name")
                self.i += 1
                if self.eat(":"):
                    fields.append([k.value, self.pattern()])
                else:
                    if k.kind != "name":
                        self.err("a shorthand field is a name", k)
                    fields.append([k.value, k.value])
                if not self.eat(","):
                    break
            self.expect("}")
            return ["fields"] + fields
        self.err("expected a pattern")

    # -- types
    def type(self):
        self.enter()
        try:
            parts = [self.type_atom()]
            while self.at("|"):
                self.i += 1
                parts.append(self.type_atom())
            return parts[0] if len(parts) == 1 else ["Union"] + parts
        finally:
            self.leave()

    def close_angle(self):
        t = self.tok
        if t.kind == "op" and t.value == ">=":   # List<Int>= ...: split the token
            self.toks[self.i] = Tok("op", "=", t.line, t.col + 1)
            return
        if t.kind == "op" and t.value == "->":
            self.err("expected '>'")
        self.expect(">")

    def type_args(self):
        if not self.at("<") or self.tok.space:
            return None
        self.i += 1
        out = [self.type_or_iface()]
        while self.eat(","):
            out.append(self.type_or_iface())
        self.close_angle()
        return out

    def type_or_iface(self):
        t = self.tok
        if t.kind == "str":
            self.i += 1
            return ["lit", t.value]
        if t.kind == "name" and t.value not in TYPE_NAMES and self.peek().kind == "op" and self.peek().value == ":":
            self.i += 2
            return ["lit", t.value + ":" + self.name("an interface name")]
        return self.type()

    def type_atom(self):
        t = self.tok
        if t.kind == "tag":
            self.i += 1
            if self.at("(") and not self.tok.space:
                self.i += 1
                p = self.type()
                self.expect(")")
                return ["Tag", t.value, p]
            return ["Tag", t.value, None]
        if t.kind == "name" and t.value == "null":
            self.i += 1
            return "Null"
        if t.kind == "name":
            nxt = self.peek()
            if t.value in KEYWORDS:
                self.err(f"unexpected {t.value!r} in a type")
            if nxt.kind == "op" and nxt.value == "(" and not nxt.space:
                return ["expr", self.postfix(self.primary())]        # Vector(n, T), Record({...}), refine(...)
            if t.value not in TYPE_NAMES:
                if nxt.kind == "op" and nxt.value == "<" and not nxt.space:
                    self.i += 1
                    return ["App", t.value, self.type_args()]        # Tree<T>: a user's type constructor
                return ["expr", self.postfix(self.primary())]        # Port, T, content.new, ...
            self.i += 1
            args = self.type_args() or []
            return _type_ctor(self, t, args)
        if self.eat("["):
            items = []
            while not self.at("]"):
                items.append(self.type())
                if not self.eat(","):
                    break
            self.expect("]")
            return ["Tuple"] + items
        if self.eat("{"):
            props, optional, open_ = {}, [], False
            while not self.at("}"):
                if self.eat("..."):
                    open_ = True
                    break
                k = self.tok
                if k.kind not in ("name", "str"):
                    self.err("expected a field name")
                self.i += 1
                if self.eat("?"):
                    optional.append(k.value)
                self.expect(":")
                props[k.value] = self.type()
                if not self.eat(","):
                    break
            self.expect("}")
            return ["Record", props, optional, open_]
        if self.eat("("):
            items = []
            while not self.at(")"):
                items.append(self.type())
                if not self.eat(","):
                    break
            self.expect(")")
            if self.eat("->"):
                return ["Fn", items, self.type()]
            if len(items) == 1:
                return items[0]
            self.err("expected '->' after a parameter list type")
        self.err("expected a type")


def _type_ctor(p, t, args):
    name = t.value
    arity = {"Type": 0, "Any": 0, "Null": 0, "Bool": 0, "Num": 0, "Int": 0, "Str": 0, "Stream": 0, "List": 1, "Map": 1,
             "Option": 1, "Known": 1, "Plan": 1, "Watch": 1, "Promise": 1, "Ref": 1, "Result": 2, "Fn": 2,
             "Callable": 2}[name]
    if len(args) > arity:
        p.err(f"{name} takes {arity} type parameter{'s' if arity != 1 else ''}", t)
    args = args + ["Any"] * (arity - len(args))
    if arity == 0:
        return name
    if name == "Ref":
        a = args[0]
        if isinstance(a, list) and a[0] in ("lit", "expr") and isinstance(a[1], str):     # Ref<doc:file>, Ref<content>
            return ["Ref", a[1]]
        return ["Ref", "Any" if a == "Any" else p.err("Ref<...> takes an interface name (Ref<content>) or Any", t)]
    if name == "Fn":
        return ["Fn", [args[0]], args[1]]
    if name == "Callable":
        return ["Fn", [args[0]], ["Plan", args[1]]]
    return [name] + args


def pattern_names(p):
    if isinstance(p, str):
        return [] if p == "_" else [p]
    head = p[0]
    if head == "tuple":
        return [n for q in p[1:] for n in pattern_names(q)]
    if head == "fields":
        return [n for _, q in p[1:] for n in pattern_names(q)]
    if head == "tag":
        return pattern_names(p[2]) if len(p) > 2 else []
    return []


def parse(src):
    """Source -> the surface tree ["program", VERSION, expr] (desugar.py lowers it). Raises ParseError."""
    return Parser(src).program()


def parse_positions(src):
    """(core, positions): positions maps id(node) -> (line, col) for the nodes of that core."""
    p = Parser(src)
    core = p.program()
    return core, p.pos


def parse_type(src):
    p = Parser(src)
    t = p.type()
    if p.tok.kind != "eof":
        p.err(f"unexpected {p.tok.value!r}")
    return t
