"""Intrinsics (spec/composition.md §7.2): optional, typed, pure functions this executor provides, in the standard
namespace `intrinsic` (names, get, require, signature). Each is a native wrapped by a contract of its declared Fn
type, so it is checked at each call. js/lisse/intrinsics.js is the same catalogue, and the same regular expression
engine (a Pike VM: linear time, leftmost-first, captures as a backtracking engine gives them).
"""

import hashlib
import zlib

from .values import Fault, Tagged, NONE, Native, describe, quote, poll_now
from .extension import Bytes
from . import types as T
from .stdlib import LIB


# --------------------------------------------------------------------------------------------------------- digests

class Digest:
    """A digest state: opaque and immutable (update gives a new one). No equality, not encodable."""
    KIND = "digest"
    DESCRIBE = "Digest"
    __slots__ = ("algorithm", "state")

    def __init__(self, algorithm, state):
        self.algorithm, self.state = algorithm, state      # a hashlib object (never updated in place) or a crc32

    def __repr__(self):
        return f"<digest {self.algorithm}>"


ALGORITHMS = ("crc32", "sha1", "sha256")


def _alg(name, what):
    if type(name) is not str:
        raise Fault("type", f"{what}: the algorithm is a Str, got {describe(name)}")
    if name not in ALGORITHMS:
        raise Fault("arg", f"{what}: unknown algorithm {quote(name)} (crc32, sha1, sha256)")
    return name


def _new(algorithm):
    _alg(algorithm, "digest.new")
    return Digest(algorithm, 0 if algorithm == "crc32" else hashlib.new(algorithm))


def _update(d, data):
    if d.algorithm == "crc32":
        return Digest("crc32", zlib.crc32(data.data, d.state))
    h = d.state.copy()
    h.update(data.data)
    return Digest(d.algorithm, h)


def _hex(d):
    return format(d.state, "08x") if d.algorithm == "crc32" else d.state.copy().hexdigest()


def _digest_bytes(algorithm, data):
    return _hex(_update(_new(algorithm), data))


# ------------------------------------------------------------------------------------------- regular expressions
# The dialect (the same in js/lisse/intrinsics.js): literals; `.` (any code point but "\n"); classes [...] with
# ranges, negation [^...], a leading `]` literal, `-` literal first or last; \d \w \s \D \W \S (ASCII); escapes
# \n \t \r \f \v and \ before any character that is not an ASCII letter or digit; ^ $ (start and end of the text);
# groups (...) and (?:...); alternation; * + ? {m} {m,} {m,n} (m, n <= 1000) and their lazy forms (a trailing ?).
# Anything else is a syntax error: regex.valid's err(message), the fault arg for test and find.
#
# The extended dialect (the standard namespace `regex`, lisse/textlib.py; spec/text.md §2) adds, on the same machine:
# named groups (?<name>...) and (?P<name>...); scoped flags (?ims-ims:...) and leading flags (?ims) at the very
# start; \b \B (ASCII word boundaries), \A \z; the flags i (Unicode simple case folding, _fold_table), m (^ $ at
# lines) and s (. matches "\n"). The intrinsics keep the strict dialect above (cu-utils implements it natively).

MAX_REPEAT = 1000
MAX_PROGRAM = 50000         # instructions
MAX_STATE = 1 << 23         # instructions x slots: what one step of the machine may hold (a thread per instruction)
MAX_NEST = 100              # group nesting
MAX_CP = 0x10FFFF

_D = [(48, 57)]
_W = [(48, 57), (65, 90), (95, 95), (97, 122)]
_S = [(9, 13), (32, 32)]


def _complement(rs):
    out, lo = [], 0
    for a, b in rs:
        if a > lo:
            out.append((lo, a - 1))
        lo = b + 1
    if lo <= MAX_CP:
        out.append((lo, MAX_CP))
    return out


def _normal(rs):
    out = []
    for a, b in sorted(rs):
        if out and a <= out[-1][1] + 1:
            if b > out[-1][1]:
                out[-1] = (out[-1][0], b)
        else:
            out.append((a, b))
    return out


_CLASSES = {"d": _D, "w": _W, "s": _S, "D": _complement(_D), "W": _complement(_W), "S": _complement(_S)}
_SIMPLE = {"n": 10, "t": 9, "r": 13, "f": 12, "v": 11}


class RegexError(Exception):
    def __init__(self, message, pos=None):
        super().__init__(message)
        self.text = message if pos is None else f"{message} at {pos}"


def _ascii_alnum(c):
    return "0" <= c <= "9" or "a" <= c <= "z" or "A" <= c <= "Z"


_FOLD = None


def _fold_table():
    """[(code point, members of its case class)], sorted: the code points whose class (code points with the same
    simple fold, lower(upper(c)), each mapping taken only when it gives one code point) has two members or more.
    Built once, on the first case-insensitive pattern."""
    global _FOLD
    if _FOLD is None:
        classes = {}
        for c in range(0x20000):
            if 0xD800 <= c <= 0xDFFF:
                continue
            ch = chr(c)
            u = ch.upper()
            if len(u) != 1:
                u = ch
            low = u.lower()
            if len(low) != 1:
                low = u
            classes.setdefault(ord(low), []).append(c)
        table = []
        for members in classes.values():
            if len(members) > 1:
                ms = tuple(members)
                table.extend((m, ms) for m in members)
        table.sort()
        _FOLD = table
    return _FOLD


def _fold(ranges):
    """ranges (normal: sorted, disjoint) closed under case folding."""
    out, j, n = list(ranges), 0, len(ranges)
    for c, members in _fold_table():
        while j < n and ranges[j][1] < c:
            j += 1
        if j == n:
            break
        if ranges[j][0] <= c:
            out.extend((m, m) for m in members)
    return _normal(out)


_ASSERTIONS = ("bol", "eol", "bol_m", "eol_m", "wordb", "nwordb")
_FLAGS = "ims"


def _is_word(c):
    return 48 <= c <= 57 or 65 <= c <= 90 or c == 95 or 97 <= c <= 122


class _Parser:
    def __init__(self, src, extended=False):
        self.s, self.i, self.n, self.groups = src, 0, len(src), 0
        self.ext, self.names = extended, {}
        self.flags = set()
        if extended:
            self.leading_flags()

    def leading_flags(self):
        """(?ims) at the very start: the flags for the whole pattern."""
        j = 2
        if not self.s.startswith("(?"):
            return
        while j < self.n and self.s[j] in _FLAGS:
            j += 1
        if j > 2 and j < self.n and self.s[j] == ")":
            self.flags = self.read_flags(self.s[2:j], 0)
            self.i = j + 1

    def read_flags(self, text, at):
        out = set()
        for f in text:
            if f not in _FLAGS:
                raise RegexError("unknown flag", at)
            if f in out:
                raise RegexError("repeated flag", at)
            out.add(f)
        return out

    def group_head(self, at):
        """After "(?" in the extended dialect: ("name", name) or ("flags", flags)."""
        s = self.s
        if s[self.i:self.i + 2] == "P<" or s[self.i:self.i + 1] == "<":
            self.i += 2 if s[self.i] == "P" else 1
            j = self.i
            while self.i < self.n and (s[self.i] == "_" or _ascii_alnum(s[self.i])):
                self.i += 1
            name = s[j:self.i]
            if not name or "0" <= name[0] <= "9" or self.peek() != ">":
                raise RegexError("bad group name", at)
            if name in self.names:
                raise RegexError("repeated group name", at)
            self.i += 1
            return "name", name
        j = self.i
        while self.i < self.n and s[self.i] not in ":)":
            self.i += 1
        if self.peek() != ":":
            raise RegexError("unknown group syntax", at)
        on, _, off = s[j:self.i].partition("-")
        on, off = self.read_flags(on, at), self.read_flags(off, at)
        if on & off:
            raise RegexError("repeated flag", at)
        self.i += 1
        return "flags", (self.flags | on) - off

    def fold(self, ranges):
        return _fold(ranges) if "i" in self.flags else ranges

    def peek(self):
        return self.s[self.i] if self.i < self.n else None

    def alt(self, depth):
        branches = [self.cat(depth)]
        while self.peek() == "|":
            self.i += 1
            branches.append(self.cat(depth))
        return branches[0] if len(branches) == 1 else ("alt", branches)

    def cat(self, depth):
        items = []
        while self.i < self.n and self.s[self.i] not in "|)":
            items.append(self.quant(self.atom(depth)))
        return items[0] if len(items) == 1 else ("cat", items)

    def atom(self, depth):
        c, at = self.s[self.i], self.i
        if c == "(":
            if depth >= MAX_NEST:
                raise RegexError("groups nested too deeply", at)
            self.i += 1
            idx, outer = None, self.flags
            if self.peek() == "?":
                if self.ext:
                    self.i += 1
                    kind, v = self.group_head(at)
                    if kind == "name":
                        self.groups += 1
                        idx = self.groups
                        self.names[v] = idx
                    else:
                        self.flags = v
                elif self.s[self.i + 1:self.i + 2] != ":":
                    raise RegexError("unknown group syntax", at)
                else:
                    self.i += 2
            else:
                self.groups += 1
                idx = self.groups
            inner = self.alt(depth + 1)
            self.flags = outer
            if self.peek() != ")":
                raise RegexError("missing )", at)
            self.i += 1
            return ("group", idx, inner)
        if c in "*+?{":
            raise RegexError("nothing to repeat", at)
        if c == "[":
            return self.cls()
        self.i += 1
        if c == ".":
            return ("set", [] if "s" in self.flags else [(10, 10)], True)
        if c == "^":
            return ("bol_m",) if "m" in self.flags else ("bol",)
        if c == "$":
            return ("eol_m",) if "m" in self.flags else ("eol",)
        if c == "\\":
            e = self.s[self.i:self.i + 1]
            if self.ext and e and e in "bBAz":
                self.i += 1
                return ({"b": "wordb", "B": "nwordb", "A": "bol", "z": "eol"}[e],)
            self.i -= 1
            kind, v = self.escape()
            return ("set", self.fold(v), False) if kind == "set" else ("set", self.fold([(v, v)]), False)
        return ("set", self.fold([(ord(c), ord(c))]), False)

    def escape(self):
        """At a backslash: ("set", ranges) or ("one", code point)."""
        at = self.i
        if at + 1 >= self.n:
            raise RegexError("trailing \\", at)
        e = self.s[at + 1]
        self.i += 2
        if e in _CLASSES:
            return "set", _CLASSES[e]
        if e in _SIMPLE:
            return "one", _SIMPLE[e]
        if _ascii_alnum(e):
            raise RegexError("unknown escape \\" + e, at)
        return "one", ord(e)

    def number(self):
        v, j = 0, self.i
        while self.i < self.n and "0" <= self.s[self.i] <= "9":
            v = min(v * 10 + ord(self.s[self.i]) - 48, 100000)
            self.i += 1
        return v if self.i > j else None

    def quant(self, atom):
        c, at = self.peek(), self.i
        if c is None or c not in "*+?{":
            return atom
        if atom[0] in _ASSERTIONS:
            raise RegexError("nothing to repeat", at)
        self.i += 1
        if c == "*":
            lo, hi = 0, None
        elif c == "+":
            lo, hi = 1, None
        elif c == "?":
            lo, hi = 0, 1
        else:
            lo = self.number()
            if lo is None:
                raise RegexError("bad repetition", at)
            hi = lo
            if self.peek() == ",":
                self.i += 1
                hi = self.number()
            if self.peek() != "}":
                raise RegexError("bad repetition", at)
            self.i += 1
            if lo > MAX_REPEAT or (hi is not None and hi > MAX_REPEAT):
                raise RegexError(f"repetition count above {MAX_REPEAT}", at)
            if hi is not None and hi < lo:
                raise RegexError("bad repetition", at)
        greedy = True
        if self.peek() == "?":
            self.i += 1
            greedy = False
        if self.i < self.n and self.s[self.i] in "*+?{":
            raise RegexError("multiple repeat", self.i)
        return ("rep", atom, lo, hi, greedy)

    def cls(self):
        at = self.i
        self.i += 1
        neg = False
        if self.peek() == "^":
            neg = True
            self.i += 1
        ranges, first = [], True
        while True:
            if self.i >= self.n:
                raise RegexError("missing ]", at)
            if self.s[self.i] == "]" and not first:
                self.i += 1
                break
            first = False
            item_at = self.i
            lo = self.item()
            if lo[0] == "one" and self.peek() == "-" and self.i + 1 < self.n and self.s[self.i + 1] != "]":
                self.i += 1
                hi = self.item()
                if hi[0] != "one" or hi[1] < lo[1]:
                    raise RegexError("bad range", item_at)
                ranges.append((lo[1], hi[1]))
            elif lo[0] == "one":
                ranges.append((lo[1], lo[1]))
            else:
                if self.peek() == "-" and self.i + 1 < self.n and self.s[self.i + 1] != "]":
                    raise RegexError("bad range", item_at)       # [\\d-z]
                ranges.extend(lo[1])
        return ("set", self.fold(_normal(ranges)), neg)

    def item(self):
        if self.s[self.i] == "\\":
            return self.escape()
        self.i += 1
        return "one", ord(self.s[self.i - 1])


class _Compiler:
    def __init__(self, base):
        self.prog, self.encl, self.loops, self.slots = [], [], [], base

    def emit(self, ins):
        self.prog.append(ins)
        self.encl.append(tuple(self.loops))     # the slots of the repetitions this instruction is inside
        if len(self.prog) > MAX_PROGRAM:
            raise RegexError("pattern too large")
        return len(self.prog) - 1

    def node(self, x):
        k, prog = x[0], self.prog
        if k == "set":
            self.emit(["set", x[1], x[2]])
        elif k in _ASSERTIONS:
            self.emit([k])
        elif k == "cat":
            for y in x[1]:
                self.node(y)
        elif k == "alt":
            jumps, last = [], len(x[1]) - 1
            for i, b in enumerate(x[1]):
                if i < last:
                    split = self.emit(["split", len(prog) + 1, None])
                    self.node(b)
                    jumps.append(self.emit(["jmp", None]))
                    prog[split][2] = len(prog)
                else:
                    self.node(b)
            for j in jumps:
                prog[j][1] = len(prog)
        elif k == "group":
            if x[1] is None:
                self.node(x[2])
            else:
                self.emit(["save", 2 * x[1]])
                self.node(x[2])
                self.emit(["save", 2 * x[1] + 1])
        else:
            _, body, lo, hi, greedy = x
            for _ in range(lo):
                self.node(body)
            if hi == lo:
                return
            r = self.slots
            self.slots += 1
            self.loops.append(r)
            # An optional iteration records where it starts (mark); one that consumed nothing ends the repetition
            # (check), as a backtracking engine's zero-width check does: an empty loop always terminates.
            fix = []
            for _ in range(1 if hi is None else hi - lo):
                split = self.emit(["split", None, None])
                start = self.emit(["mark", r])
                self.node(body)
                fix.append((split, start, self.emit(["check", r, None])))
                if hi is None:
                    self.emit(["jmp", split])
            self.loops.pop()
            end = len(prog)
            for split, start, check in fix:
                prog[split][1:] = [start, end] if greedy else [end, start]
                prog[check][2] = end


class Regex:
    __slots__ = ("prog", "encl", "groups", "slots", "anchored", "names")

    def __init__(self, src, extended=False, whole=False):
        """extended: the dialect of the namespace `regex`; whole: a match must span the whole text (as if the
        pattern were \\A(?:pattern)\\z)."""
        p = _Parser(src, extended)
        tree = p.alt(0)
        if p.i < p.n:
            raise RegexError("unbalanced )", p.i)
        if whole:
            tree = ("cat", [("bol",), ("group", None, tree), ("eol",)])
        self.names = p.names
        c = _Compiler(2 * (p.groups + 1))
        c.emit(["save", 0])
        c.node(tree)
        c.emit(["save", 1])
        c.emit(["match"])
        if len(c.prog) * c.slots > MAX_STATE:
            raise RegexError("pattern too large")
        self.prog, self.encl, self.groups, self.slots = c.prog, c.encl, p.groups, c.slots
        first = (tree[1][0] if tree[1] else None) if tree[0] == "cat" else tree
        self.anchored = first is not None and first[0] == "bol"     # only a match at 0: no later start

    def search(self, text, start, sticky=False, avoid_empty=False):
        """The leftmost-first match at or after start: its slots, or None. A Pike VM: threads in priority order,
        one pass over the text, each thread's slots holding its captures and where its repetitions' current
        iterations began. Within one position, a thread reaching an instruction another (higher priority) thread
        has reached is dropped; for the instructions that don't consume, the state compared is the instruction and
        how many of its enclosing repetitions began their iteration at this position (that decides what follows).
        So the work per character is bounded by the program's size times its repetition nesting. sticky: only a
        match starting at start; avoid_empty: no empty match at start (after an empty match there, as Python's re
        finds the next one)."""
        prog, encl, n = self.prog, self.encl, len(text)
        anchored = self.anchored or sticky
        init = [-1] * self.slots
        work = [0]

        def add(lst, seen, pc, caps, pos):
            stack = [(pc, caps)]
            while stack:
                pc, caps = stack.pop()
                work[0] += 1
                if work[0] & 1023 == 0:
                    poll_now()      # a deadline stops a long search (the work is bounded, but may be large)
                ins = prog[pc]
                op = ins[0]
                if op == "set" or op == "match":
                    key = pc
                else:
                    k = 0
                    for r in encl[pc]:
                        if caps[r] == pos:
                            k += 1
                    key = (pc, k)
                if key in seen:
                    continue
                seen.add(key)
                if op == "jmp":
                    stack.append((ins[1], caps))
                elif op == "split":
                    stack.append((ins[2], caps))
                    stack.append((ins[1], caps))
                elif op == "save" or op == "mark":
                    caps = caps[:]
                    caps[ins[1]] = pos
                    stack.append((pc + 1, caps))
                elif op == "check":
                    stack.append((ins[2] if caps[ins[1]] == pos else pc + 1, caps))
                elif op == "bol":
                    if pos == 0:
                        stack.append((pc + 1, caps))
                elif op == "eol":
                    if pos == n:
                        stack.append((pc + 1, caps))
                elif op == "bol_m":
                    if pos == 0 or text[pos - 1] == "\n":
                        stack.append((pc + 1, caps))
                elif op == "eol_m":
                    if pos == n or text[pos] == "\n":
                        stack.append((pc + 1, caps))
                elif op == "wordb" or op == "nwordb":
                    at = (pos > 0 and _is_word(ord(text[pos - 1]))) != (pos < n and _is_word(ord(text[pos])))
                    if at == (op == "wordb"):
                        stack.append((pc + 1, caps))
                else:
                    lst.append((pc, caps))

        matched = None
        pos = start
        clist = []
        add(clist, set(), 0, init, pos)
        while True:
            nlist, seen = [], set()
            c = ord(text[pos]) if pos < n else -1
            for pc, caps in clist:
                ins = prog[pc]
                if ins[0] == "match":
                    if avoid_empty and caps[1] == start:
                        continue
                    matched = caps
                    break
                if c >= 0:
                    inside = False
                    for a, b in ins[1]:
                        if a <= c <= b:
                            inside = True
                            break
                    if inside != ins[2]:
                        add(nlist, seen, pc + 1, caps, pos + 1)
            if pos >= n:
                break
            pos += 1
            if matched is None and not anchored:
                add(nlist, seen, 0, init, pos)
            if not nlist and (matched is not None or anchored):
                break
            clist = nlist
        return matched


_CACHE = {}
CACHE_MAX = 256


def compile_regex(src, extended=False, whole=False):
    """-> a Regex, or raises RegexError."""
    key = (src, extended, whole)
    r = _CACHE.get(key)
    if r is None:
        r = Regex(src, extended, whole)
        if len(_CACHE) >= CACHE_MAX:
            _CACHE.clear()
        _CACHE[key] = r
    return r


def _regex(pattern, what):
    try:
        return compile_regex(pattern)
    except RegexError as e:
        raise Fault("arg", f"{what}: {e.text}") from None


def _valid(pattern):
    try:
        compile_regex(pattern)
    except RegexError as e:
        return Tagged("err", e.text)
    return Tagged("ok", None)


def _test(pattern, text):
    return _regex(pattern, "regex.test").search(text, 0) is not None


def _find(pattern, text, start):
    r = _regex(pattern, "regex.find")
    if start < 0:
        raise Fault("arg", "regex.find: the start is a non-negative Int")
    if start > len(text):
        return NONE
    caps = r.search(text, start)
    if caps is None:
        return NONE
    groups = []
    for g in range(1, r.groups + 1):
        a, b = caps[2 * g], caps[2 * g + 1]
        groups.append(Tagged("some", text[a:b]) if a >= 0 and b >= 0 else NONE)
    return Tagged("some", {"end": caps[1], "groups": groups, "start": caps[0]})


# ---------------------------------------------------------------------------------------------------------- globs

def _glob_tokens(p):
    """("lit", c) ("one",) ("star",) ("set", ranges, negated). An unclosed [ is a literal [; a trailing \\ itself."""
    toks, i, n = [], 0, len(p)
    while i < n:
        c = p[i]
        if c == "\\":
            toks.append(("lit", p[i + 1] if i + 1 < n else "\\"))
            i += 2
        elif c == "*":
            if not toks or toks[-1][0] != "star":
                toks.append(("star",))
            i += 1
        elif c == "?":
            toks.append(("one",))
            i += 1
        elif c == "[":
            j, neg, ranges, closed = i + 1, False, [], False
            if j < n and p[j] == "!":
                neg, j = True, j + 1
            first = True
            while j < n:
                if p[j] == "]" and not first:
                    closed, j = True, j + 1
                    break
                first = False
                lo, j = _glob_char(p, j)
                if j + 1 < n and p[j] == "-" and p[j + 1] != "]":
                    hi, j = _glob_char(p, j + 1)
                    ranges.append((ord(lo), ord(hi)))
                else:
                    ranges.append((ord(lo), ord(lo)))
            if closed:
                toks.append(("set", ranges, neg))
                i = j
            else:
                toks.append(("lit", "["))
                i += 1
        else:
            toks.append(("lit", c))
            i += 1
    return toks


def _glob_char(p, j):
    if p[j] == "\\" and j + 1 < len(p):
        return p[j + 1], j + 2
    return p[j], j + 1


def _glob_one(t, c):
    if t[0] == "one":
        return True
    if t[0] == "lit":
        return t[1] == c
    o = ord(c)
    return any(a <= o <= b for a, b in t[1]) != t[2]


def _glob(pattern, text):
    toks = _glob_tokens(pattern)
    ti = si = 0
    star, mark = -1, 0
    nt, ns = len(toks), len(text)
    work = 0
    while si < ns:
        work += 1
        if work & 4095 == 0:
            poll_now()
        if ti < nt and toks[ti][0] == "star":
            star, mark, ti = ti, si, ti + 1
        elif ti < nt and _glob_one(toks[ti], text[si]):
            ti, si = ti + 1, si + 1
        elif star >= 0:
            mark += 1
            ti, si = star + 1, mark
        else:
            return False
    while ti < nt and toks[ti][0] == "star":
        ti += 1
    return ti == nt


# ---------------------------------------------------------------------------------------------------------- bytes

def _split_lines(b):
    parts = b.data.split(b"\n")
    return {"lines": [Bytes(x) for x in parts[:-1]], "rest": Bytes(parts[-1])}


# ------------------------------------------------------------------------------------------------- the catalogue

def _is(cls):
    return Native(cls.DESCRIBE, [("value", True)], lambda v: isinstance(v, cls), False)


STR, INT, BOOL, NULL = (T.PRIM[n] for n in ("Str", "Int", "Bool", "Null"))
BYTES = T.Type("Refine", (T.ANY, _is(Bytes)))           # shows as refine(Any) in a contract's message
DIGEST = T.Type("Refine", (T.ANY, _is(Digest)))


def _fn_t(params, ret):
    return T.Type("Fn", (tuple(params), ret))


def _rec_t(fields):
    return T.Type("Record", (dict(sorted(fields.items())), frozenset(), False))


MATCH = _rec_t({"start": INT, "end": INT, "groups": T.Type("List", (T.Type("Option", (STR,)),))})

# name -> (parameter names, implementation, declared type, its source text)
CATALOGUE = {
    "digest.new": ("algorithm", _new, _fn_t([STR], DIGEST), "Fn<Str, Digest>"),
    "digest.update": ("digest data", _update, _fn_t([DIGEST, BYTES], DIGEST), "Fn<Digest, Bytes, Digest>"),
    "digest.hex": ("digest", _hex, _fn_t([DIGEST], STR), "Fn<Digest, Str>"),
    "digest.bytes": ("algorithm data", _digest_bytes, _fn_t([STR, BYTES], STR), "Fn<Str, Bytes, Str>"),
    "regex.valid": ("pattern", _valid, _fn_t([STR], T.Type("Result", (NULL, STR))), "Fn<Str, Result<Null, Str>>"),
    "regex.test": ("pattern text", _test, _fn_t([STR, STR], BOOL), "Fn<Str, Str, Bool>"),
    "regex.find": ("pattern text start", _find, _fn_t([STR, STR, INT], T.Type("Option", (MATCH,))),
                   "Fn<Str, Str, Int, Option<{start: Int, end: Int, groups: List<Option<Str>>}>>"),
    "glob.match": ("pattern text", _glob, _fn_t([STR, STR], BOOL), "Fn<Str, Str, Bool>"),
    "bytes.split_lines": ("data", _split_lines, _fn_t([BYTES], _rec_t({"lines": T.Type("List", (BYTES,)),
                                                                        "rest": BYTES})),
                          "Fn<Bytes, {lines: List<Bytes>, rest: Bytes}>"),
}

INTRINSICS = {}         # name -> the contracted function
SIGNATURES = {}
for _name, (_ps, _impl, _t, _sig) in sorted(CATALOGUE.items()):
    _native = Native(_name, [(p, True) for p in _ps.split()], _impl, False)
    INTRINSICS[_name] = T.Contracted(_native, _t, f"intrinsic {_name}")
    SIGNATURES[_name] = _sig


def _name(name, what):
    if type(name) is not str:
        raise Fault("type", f"intrinsic.{what}: the name is a Str, got {describe(name)}")
    return name


def _i_get(name):
    f = INTRINSICS.get(_name(name, "get"))
    return NONE if f is None else Tagged("some", f)


def _i_require(name):
    f = INTRINSICS.get(_name(name, "require"))
    if f is None:
        raise Fault("unsupported", f"this executor has no intrinsic {quote(name)}")
    return f


def _i_signature(name):
    s = SIGNATURES.get(_name(name, "signature"))
    return NONE if s is None else Tagged("some", s)


LIB["intrinsic"] = {
    "get": Native("intrinsic.get", [("name", True)], _i_get, False),
    "names": Native("intrinsic.names", [], lambda: sorted(INTRINSICS), False),
    "require": Native("intrinsic.require", [("name", True)], _i_require, False),
    "signature": Native("intrinsic.signature", [("name", True)], _i_signature, False),
}
