"""Text, regular expressions, number and JSON parsing, civil time (spec/text.md): the standard namespaces `text`,
`regex` and `time`, and the library functions parse_num, parse_int and parse_json. All pure, all portable:
js/lisse/textlib.js is the same, function for function, and conformance/text.json holds the shared cases. Positions
and lengths are code points. The parser combinators (`parse`) are Lisse code, in lisse/prelude.lis.
"""

import inspect
import unicodedata

from .values import Fault, Tagged, NONE, NOPAY, Native, describe, is_num, is_int, norm, quote, SAFE, poll_now
from .machine import Call
from .stdlib import LIB, native, _str, _list, _nat
from .intrinsics import compile_regex, RegexError
from .plans import Command
from . import types as T


def _namespace(ns):
    """A decorator registering a native in the namespace record LIB[ns] (named "ns.name")."""
    record = LIB.setdefault(ns, {})

    def reg(name, params=""):
        spec = [(p.lstrip("?"), not p.startswith("?")) for p in params.split()]

        def deco(fn):
            record[name] = Native(f"{ns}.{name}", spec, fn, inspect.isgeneratorfunction(fn))
            return fn
        return deco
    return reg


def _int(what, v):
    if not is_int(v):
        raise Fault("type", f"{what}: expected an Int, got {describe(v)}")
    return v


def _pos(what, v):
    """A position argument: an Int, not negative (the fault arg otherwise)."""
    if _int(what, v) < 0:
        raise Fault("arg", f"{what}: a position is not negative, got {v}")
    return v


# ------------------------------------------------------------------------------------------------------ regex

regex = _namespace("regex")


def _rx(what, pattern, whole=False):
    _str(what, pattern)
    try:
        return compile_regex(pattern, True, whole)
    except RegexError as e:
        raise Fault("arg", f"{what}: {e.text}") from None


def _match(r, text, caps):
    """The match record: {start, end, text, groups, named}."""
    groups = []
    for g in range(1, r.groups + 1):
        a, b = caps[2 * g], caps[2 * g + 1]
        groups.append(Tagged("some", text[a:b]) if a >= 0 and b >= 0 else NONE)
    named = {name: groups[i - 1] for name, i in sorted(r.names.items())}
    return {"end": caps[1], "groups": groups, "named": named, "start": caps[0], "text": text[caps[0]:caps[1]]}


def _all(r, text):
    """Every non-overlapping match, left to right: [caps]. After an empty match at p, the next match may start at
    p only if it is not empty (Python's re since 3.7)."""
    out, pos, avoid, n = [], 0, False, len(text)
    while pos <= n:
        caps = r.search(text, pos, False, avoid)
        if caps is None:
            break
        out.append(caps)
        avoid = caps[0] == caps[1]
        pos = caps[1]
    return out


@regex("valid", "pattern")
def r_valid(pattern):
    try:
        compile_regex(_str("regex.valid", pattern), True)
    except RegexError as e:
        return Tagged("err", e.text)
    return Tagged("ok", None)


@regex("test", "pattern text")
def r_test(pattern, text):
    r = _rx("regex.test", pattern)
    return r.search(_str("regex.test", text), 0) is not None


@regex("search", "pattern text ?start")
def r_search(pattern, text, start):
    r = _rx("regex.search", pattern)
    _str("regex.search", text)
    start = 0 if start is NOPAY else _pos("regex.search", start)
    if start > len(text):
        return NONE
    caps = r.search(text, start)
    return NONE if caps is None else Tagged("some", _match(r, text, caps))


@regex("match", "pattern text")
def r_match(pattern, text):
    r = _rx("regex.match", pattern, whole=True)
    caps = r.search(_str("regex.match", text), 0)
    return NONE if caps is None else Tagged("some", _match(r, text, caps))


@regex("match_at", "pattern text pos")
def r_match_at(pattern, text, pos):
    r = _rx("regex.match_at", pattern)
    _str("regex.match_at", text)
    if _pos("regex.match_at", pos) > len(text):
        return NONE
    caps = r.search(text, pos, True)
    return NONE if caps is None else Tagged("some", _match(r, text, caps))


@regex("find_all", "pattern text")
def r_find_all(pattern, text):
    r = _rx("regex.find_all", pattern)
    return [_match(r, text, caps) for caps in _all(r, _str("regex.find_all", text))]


def _template(r, t):
    """A replacement text -> [str | group number]: $$ is $, $n (one digit) and ${n} / ${name} a group's text."""
    out, i, n = [], 0, len(t)
    lit = []
    while i < n:
        c = t[i]
        if c != "$":
            lit.append(c)
            i += 1
            continue
        nxt = t[i + 1] if i + 1 < n else ""
        if nxt == "$":
            lit.append("$")
            i += 2
            continue
        if "0" <= nxt <= "9":
            ref, i = nxt, i + 2
        elif nxt == "{":
            j = t.find("}", i + 2)
            if j < 0:
                raise Fault("arg", "regex.replace: an unclosed ${ in the replacement")
            ref, i = t[i + 2:j], j + 1
        else:
            raise Fault("arg", "regex.replace: a $ in the replacement is $$, $n, ${n} or ${name}")
        if ref.isascii() and ref.isdigit():
            g = int(ref)
            if g > r.groups:
                raise Fault("arg", f"regex.replace: no group {g}")
        elif ref in r.names:
            g = r.names[ref]
        else:
            raise Fault("arg", f"regex.replace: no group named {quote(ref)}")
        if lit:
            out.append("".join(lit))
            lit = []
        out.append(g)
    if lit:
        out.append("".join(lit))
    return out


@regex("replace", "pattern text with")
def r_replace(pattern, text, with_):
    r = _rx("regex.replace", pattern)
    _str("regex.replace", text)
    fn = not isinstance(with_, str)
    if not fn:
        tpl = _template(r, with_)
    out, last = [], 0
    for caps in _all(r, text):
        out.append(text[last:caps[0]])
        if fn:
            s = yield Call(with_, [_match(r, text, caps)])
            if type(s) is not str:
                raise Fault("type", f"regex.replace: the function must give a Str, got {describe(s)}")
            out.append(s)
        else:
            for part in tpl:
                if type(part) is str:
                    out.append(part)
                else:
                    a, b = caps[2 * part], caps[2 * part + 1]
                    if a >= 0 and b >= 0:
                        out.append(text[a:b])
        last = caps[1]
    out.append(text[last:])
    return "".join(out)


@regex("split", "pattern text")
def r_split(pattern, text):
    r = _rx("regex.split", pattern)
    _str("regex.split", text)
    out, last = [], 0
    for caps in _all(r, text):
        out.append(text[last:caps[0]])
        last = caps[1]
    out.append(text[last:])
    return out


_META = set("\\.^$|?*+()[]{}-")


@regex("escape", "text")
def r_escape(text):
    return "".join("\\" + c if c in _META else c for c in _str("regex.escape", text))


# ------------------------------------------------------------------------------------------------------- text

text_ns = _namespace("text")
FORMS = ("NFC", "NFD", "NFKC", "NFKD")


@text_ns("normalize", "s form")
def t_normalize(s, form):
    _str("text.normalize", s)
    if form not in FORMS:
        raise Fault("arg", f"text.normalize: the form is NFC, NFD, NFKC or NFKD, got {quote(str(form))}")
    return unicodedata.normalize(form, s)


def _fold_text(s):
    s = "".join(c.upper().lower() for c in unicodedata.normalize("NFKD", s))
    s = "".join(c for c in unicodedata.normalize("NFKD", s) if unicodedata.category(c) != "Mn")
    return unicodedata.normalize("NFC", s)


@text_ns("fold", "s")
def t_fold(s):
    """For comparing and searching: compatibility decomposition, each code point's full case mapping lower(upper(c))
    (no context: no final sigma), nonspacing marks (Mn) removed, then NFC."""
    return _fold_text(_str("text.fold", s))


def _class(c):
    cat = unicodedata.category(c)
    if cat in ("Lu", "Lt"):
        return "U"
    if cat == "Ll":
        return "L"
    if cat in ("Lm", "Lo"):
        return "O"
    if cat[0] == "N":
        return "D"
    if cat[0] == "M":
        return "M"
    return "X"


@text_ns("words", "s")
def t_words(s):
    """The words of an identifier or a phrase: runs of letters and numbers, split where letters and numbers meet,
    before an upper-case letter that follows a lower-case one (camelCase), and before the last upper-case letter of a
    run followed by a lower-case one (HTTPServer: HTTP, Server). Marks stay with the letter before them."""
    out, word, kinds = [], [], []
    for c in _str("text.words", s):
        k = _class(c)
        if k == "X" or (k == "M" and not word):
            if word:
                out.append("".join(word))
            word, kinds = [], []
            continue
        if k == "M":
            word.append(c)
            continue
        prev = kinds[-1] if kinds else None
        split = False
        if prev is not None:
            if (k == "D") != (prev == "D"):
                split = True
            elif k == "U" and prev == "L":
                split = True
            elif k == "L" and prev == "U" and len(kinds) > 1 and kinds[-2] == "U":
                # the run's last capital starts the next word: move it (and its marks) over
                i = len(word) - 1
                while _class(word[i]) == "M":
                    i -= 1
                out.append("".join(word[:i]))
                word, kinds = word[i:], ["U"]
        if split:
            out.append("".join(word))
            word, kinds = [], []
        word.append(c)
        kinds.append(k)
    if word:
        out.append("".join(word))
    return out


@text_ns("slice", "s start ?end")
def t_slice(s, start, end):
    """Code points start..end (end excluded); a negative index counts from the end; out of range is clamped."""
    _str("text.slice", s)
    _int("text.slice", start)
    return s[start:] if end is NOPAY else s[start:_int("text.slice", end)]


@text_ns("index_of", "s part ?from")
def t_index_of(s, part, from_):
    _str("text.index_of", s), _str("text.index_of", part)
    from_ = 0 if from_ is NOPAY else _pos("text.index_of", from_)
    i = s.find(part, from_) if from_ <= len(s) else -1
    return NONE if i < 0 else Tagged("some", i)


@text_ns("last_index_of", "s part")
def t_last_index_of(s, part):
    _str("text.last_index_of", s), _str("text.last_index_of", part)
    i = s.rfind(part)
    return NONE if i < 0 else Tagged("some", i)


@text_ns("codes", "s")
def t_codes(s):
    return [ord(c) for c in _str("text.codes", s)]


@text_ns("from_codes", "codes")
def t_from_codes(codes):
    out = []
    for c in _list("text.from_codes", codes):
        if not is_int(c) or not 0 <= c <= 0x10FFFF or 0xD800 <= c <= 0xDFFF:
            raise Fault("arg", f"text.from_codes: not a Unicode scalar value: {describe(c) if not is_int(c) else c}")
        out.append(chr(c))
    return "".join(out)


MAX_TEXT = 1 << 24          # code points text.repeat and text.pad_* may make


def _fill(what, fill):
    if fill is NOPAY:
        return " "
    if len(_str(what, fill)) != 1:
        raise Fault("arg", f"{what}: the fill is one code point")
    return fill


def _width(what, width):
    if _int(what, width) > MAX_TEXT:
        raise Fault("arg", f"{what}: the text would be longer than {MAX_TEXT}")
    return width


@text_ns("pad_start", "s width ?fill")
def t_pad_start(s, width, fill):
    _str("text.pad_start", s)
    width, fill = _width("text.pad_start", width), _fill("text.pad_start", fill)
    return fill * max(0, width - len(s)) + s


@text_ns("pad_end", "s width ?fill")
def t_pad_end(s, width, fill):
    _str("text.pad_end", s)
    width, fill = _width("text.pad_end", width), _fill("text.pad_end", fill)
    return s + fill * max(0, width - len(s))


@text_ns("repeat", "s n")
def t_repeat(s, n):
    _str("text.repeat", s)
    _nat("text.repeat", n)
    if len(s) * n > MAX_TEXT:
        raise Fault("arg", f"text.repeat: the text would be longer than {MAX_TEXT}")
    return s * n


# ---------------------------------------------------------------------------------------------- number parsing

def _num_syntax(s):
    """[+-]? (digits [. digits?] | . digits) ([eE] [+-]? digits)?, ASCII digits only: is_float or None."""
    i, n = 0, len(s)
    if i < n and s[i] in "+-":
        i += 1
    d0 = i
    while i < n and "0" <= s[i] <= "9":
        i += 1
    whole = i - d0
    frac = 0
    dot = False
    if i < n and s[i] == ".":
        dot = True
        i += 1
        f0 = i
        while i < n and "0" <= s[i] <= "9":
            i += 1
        frac = i - f0
    if whole == 0 and frac == 0:
        return None
    exp = False
    if i < n and s[i] in "eE":
        exp = True
        i += 1
        if i < n and s[i] in "+-":
            i += 1
        e0 = i
        while i < n and "0" <= s[i] <= "9":
            i += 1
        if i == e0:
            return None
    if i != n:
        return None
    return dot or exp


@native("parse_num", "s")
def b_parse_num(s):
    """A decimal number (spec/text.md §3): some(Num), or none for anything else or a number past the finite range."""
    kind = _num_syntax(_str("parse_num", s))
    if kind is None:
        return NONE
    try:
        return Tagged("some", norm(float(s) if kind else int(s)))
    except (Fault, OverflowError):
        return NONE


DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"


@native("parse_int", "s ?radix")
def b_parse_int(s, radix):
    """An integer in base radix (2..36, default 10; letters either case), optionally signed: some(Int), or none for
    anything else or past the safe integers."""
    _str("parse_int", s)
    radix = 10 if radix is NOPAY else _int("parse_int", radix)
    if not 2 <= radix <= 36:
        raise Fault("arg", f"parse_int: the radix is 2 to 36, got {radix}")
    i, neg = 0, False
    if s[:1] in ("+", "-"):
        neg, i = s[0] == "-", 1
    if i == len(s):
        return NONE
    v = 0
    for c in s[i:]:
        d = DIGITS.find(c.lower()) if c.isascii() else -1
        if d < 0 or d >= radix:
            return NONE
        v = v * radix + d
        if v > SAFE:
            return NONE
    return Tagged("some", -v if neg and v else v)


# ------------------------------------------------------------------------------------------------- JSON parsing

MAX_JSON_DEPTH = 256


class _JsonError(Exception):
    pass


class _Json:
    """A strict JSON reader (RFC 8259): objects become records (a duplicate key is an error, as in spec/core.md §1),
    arrays lists, numbers Lisse numbers (finite), strings without lone surrogates."""

    def __init__(self, s):
        self.s, self.i, self.n, self.steps = s, 0, len(s), 0

    def fail(self, what):
        raise _JsonError(f"{what} at {self.i}")

    def ws(self):
        s, n = self.s, self.n
        while self.i < n and s[self.i] in " \t\n\r":
            self.i += 1

    def value(self, depth):
        self.steps += 1
        if self.steps & 1023 == 0:
            poll_now()
        self.ws()
        if self.i >= self.n:
            self.fail("unexpected end")
        c = self.s[self.i]
        if c == "{" or c == "[":
            if depth >= MAX_JSON_DEPTH:
                self.fail("nested too deeply")
            return self.obj(depth) if c == "{" else self.arr(depth)
        if c == '"':
            return self.string()
        for word, v in (("true", True), ("false", False), ("null", None)):
            if self.s.startswith(word, self.i):
                self.i += len(word)
                return v
        return self.number()

    def obj(self, depth):
        self.i += 1
        out = {}
        self.ws()
        if self.s[self.i:self.i + 1] == "}":
            self.i += 1
            return out
        while True:
            self.ws()
            if self.s[self.i:self.i + 1] != '"':
                self.fail("expected a key")
            k = self.string()
            if k in out:
                self.fail(f"duplicate key {quote(k)}")
            self.ws()
            if self.s[self.i:self.i + 1] != ":":
                self.fail("expected :")
            self.i += 1
            out[k] = self.value(depth + 1)
            self.ws()
            c = self.s[self.i:self.i + 1]
            self.i += 1
            if c == "}":
                return dict(sorted(out.items()))
            if c != ",":
                self.i -= 1
                self.fail("expected , or }")

    def arr(self, depth):
        self.i += 1
        out = []
        self.ws()
        if self.s[self.i:self.i + 1] == "]":
            self.i += 1
            return out
        while True:
            out.append(self.value(depth + 1))
            self.ws()
            c = self.s[self.i:self.i + 1]
            self.i += 1
            if c == "]":
                return out
            if c != ",":
                self.i -= 1
                self.fail("expected , or ]")

    def string(self):
        s, n = self.s, self.n
        self.i += 1
        out = []
        while True:
            if self.i >= n:
                self.fail("unterminated string")
            c = s[self.i]
            if c == '"':
                self.i += 1
                return "".join(out)
            if c < " ":
                self.fail("a control character in a string")
            if c != "\\":
                out.append(c)
                self.i += 1
                continue
            e = s[self.i + 1:self.i + 2]
            simple = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
            if e in simple and e:
                out.append(simple[e])
                self.i += 2
                continue
            if e != "u":
                self.fail("a bad escape")
            u = self.hex4(self.i + 2)
            self.i += 6
            if 0xD800 <= u <= 0xDBFF and s[self.i:self.i + 2] == "\\u":
                lo = self.hex4(self.i + 2)
                if 0xDC00 <= lo <= 0xDFFF:
                    self.i += 6
                    u = 0x10000 + ((u - 0xD800) << 10) + (lo - 0xDC00)
            if 0xD800 <= u <= 0xDFFF:
                self.fail("a lone surrogate")
            out.append(chr(u))

    def hex4(self, j):
        h = self.s[j:j + 4]
        if len(h) != 4 or any(c not in "0123456789abcdefABCDEF" for c in h):
            self.fail("a bad \\u escape")
        return int(h, 16)

    def number(self):
        s, j = self.s, self.i
        i = j
        if s[i:i + 1] == "-":
            i += 1
        if s[i:i + 1] == "0":
            i += 1
        elif "1" <= s[i:i + 1] <= "9":
            while i < self.n and "0" <= s[i] <= "9":
                i += 1
        else:
            self.fail("unexpected character")
        is_float = False
        if s[i:i + 1] == ".":
            i += 1
            k = i
            while i < self.n and "0" <= s[i] <= "9":
                i += 1
            if i == k:
                self.fail("a bad number")
            is_float = True
        if s[i:i + 1] in ("e", "E") and s[i:i + 1]:
            i += 1
            if s[i:i + 1] in ("+", "-") and s[i:i + 1]:
                i += 1
            k = i
            while i < self.n and "0" <= s[i] <= "9":
                i += 1
            if i == k:
                self.fail("a bad number")
            is_float = True
        self.i = i
        text = s[j:i]
        try:
            return norm(float(text) if is_float else int(text))
        except (Fault, OverflowError):
            self.i = j
            self.fail("a number out of range")


@native("parse_json", "s")
def b_parse_json(s):
    """JSON text -> ok(value) or err(message) (spec/text.md §3)."""
    p = _Json(_str("parse_json", s))
    try:
        v = p.value(0)
        p.ws()
        if p.i != p.n:
            p.fail("trailing text")
    except _JsonError as e:
        return Tagged("err", str(e))
    return Tagged("ok", v)


# ------------------------------------------------------------------------------------------------------- time

time_ns = _namespace("time")
DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December")
MAX_OFFSET = 1439           # minutes east of UTC, either way


def _offset(what, offset):
    if offset is NOPAY:
        return 0
    if _int(what, offset) < -MAX_OFFSET or offset > MAX_OFFSET:
        raise Fault("arg", f"{what}: the offset is minutes east of UTC, at most {MAX_OFFSET} either way")
    return offset


def _civil_from_days(z):
    """Days since 1970-01-01 -> (year, month, day): Howard Hinnant's days_from_civil inverse (proleptic Gregorian)."""
    z += 719468
    era = z // 146097
    doe = z - era * 146097
    yoe = (doe - doe // 1460 + doe // 36524 - doe // 146096) // 365
    doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
    mp = (5 * doy + 2) // 153
    d = doy - (153 * mp + 2) // 5 + 1
    m = mp + 3 if mp < 10 else mp - 9
    return yoe + era * 400 + (1 if m <= 2 else 0), m, d


def _days_from_civil(y, m, d):
    y -= 1 if m <= 2 else 0
    era = y // 400
    yoe = y - era * 400
    doy = (153 * (m - 3 if m > 2 else m + 9) + 2) // 5 + d - 1
    doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
    return era * 146097 + doe - 719468


def _leap(y):
    return y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)


def _month_days(y, m):
    return (31, 29 if _leap(y) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)[m - 1]


MAX_TIME = 8_640_000_000_000        # seconds: ±100 million days (as JavaScript's Date)


def _seconds(what, t):
    if not is_num(t):
        raise Fault("type", f"{what}: expected a Num (seconds since 1970), got {describe(t)}")
    if not -MAX_TIME <= t <= MAX_TIME:
        raise Fault("arg", f"{what}: the time is out of range (±{MAX_TIME} seconds)")
    return int(t // 1) if type(t) is float else t


def _civil(t, offset):
    s = t + offset * 60
    days, r = s // 86400, s % 86400
    y, m, d = _civil_from_days(days)
    return {"day": d, "hour": r // 3600, "minute": r // 60 % 60, "month": m, "second": r % 60,
            "weekday": (days + 3) % 7 + 1, "year": y, "yday": days - _days_from_civil(y, 1, 1) + 1}


@time_ns("civil", "t ?offset")
def tm_civil(t, offset):
    """seconds since 1970-01-01T00:00Z (floored to a second) -> the civil date and time at offset minutes east of
    UTC: {year, month, day, hour, minute, second, weekday (1 = Monday .. 7), yday (1 = January 1st)}."""
    return dict(sorted(_civil(_seconds("time.civil", t), _offset("time.civil", offset)).items()))


@time_ns("from_civil", "date ?offset")
def tm_from_civil(date, offset):
    """{year, month, day, hour?, minute?, second?} at offset minutes east of UTC -> seconds since 1970 (an Int)."""
    what = "time.from_civil"
    if type(date) is not dict:
        raise Fault("type", f"{what}: expected a Record, got {describe(date)}")
    offset = _offset(what, offset)
    vals = {}
    for k, lo, hi, req in (("year", -271820, 275759, True), ("month", 1, 12, True), ("day", 1, 31, True),
                           ("hour", 0, 23, False), ("minute", 0, 59, False), ("second", 0, 59, False)):
        if k not in date:
            if req:
                raise Fault("arg", f"{what}: the date has no {k}")
            vals[k] = 0
            continue
        v = _int(what, date[k])
        if not lo <= v <= hi:
            raise Fault("arg", f"{what}: {k} {v} is out of range")
        vals[k] = v
    if vals["day"] > _month_days(vals["year"], vals["month"]):
        raise Fault("arg", f"{what}: day {vals['day']} is past the end of the month")
    days = _days_from_civil(vals["year"], vals["month"], vals["day"])
    return days * 86400 + vals["hour"] * 3600 + vals["minute"] * 60 + vals["second"] - offset * 60


def _z(n, width):
    return ("-" if n < 0 else "") + str(abs(n)).rjust(width, "0")


def _zone(offset, colon=True):
    sign = "-" if offset < 0 else "+"
    return f"{sign}{abs(offset) // 60:02d}{':' if colon else ''}{abs(offset) % 60:02d}"


ISO = "%Y-%m-%dT%H:%M:%S%Z"


@time_ns("format", "t ?pattern ?offset")
def tm_format(t, pattern, offset):
    """strftime-like, in English: %Y %y %m %d %e %H %I %p %M %S %j %u %a %A %b %B %s %z (+hh:mm) %Z (Z at UTC, else
    +hh:mm) %%. Default: ISO 8601, "%Y-%m-%dT%H:%M:%S%Z"."""
    what = "time.format"
    t = _seconds(what, t)
    pattern = ISO if pattern is NOPAY else _str(what, pattern)
    offset = _offset(what, offset)
    c = _civil(t, offset)
    out, i, n = [], 0, len(pattern)
    while i < n:
        ch = pattern[i]
        if ch != "%":
            out.append(ch)
            i += 1
            continue
        d = pattern[i + 1:i + 2]
        i += 2
        h12 = c["hour"] % 12 or 12
        if d == "Y":
            out.append(_z(c["year"], 4))
        elif d == "y":
            out.append(f"{c['year'] % 100:02d}")
        elif d == "m":
            out.append(f"{c['month']:02d}")
        elif d == "d":
            out.append(f"{c['day']:02d}")
        elif d == "e":
            out.append(f"{c['day']:2d}")
        elif d == "H":
            out.append(f"{c['hour']:02d}")
        elif d == "I":
            out.append(f"{h12:02d}")
        elif d == "p":
            out.append("AM" if c["hour"] < 12 else "PM")
        elif d == "M":
            out.append(f"{c['minute']:02d}")
        elif d == "S":
            out.append(f"{c['second']:02d}")
        elif d == "j":
            out.append(f"{c['yday']:03d}")
        elif d == "u":
            out.append(str(c["weekday"]))
        elif d == "a":
            out.append(DAYS[c["weekday"] - 1][:3])
        elif d == "A":
            out.append(DAYS[c["weekday"] - 1])
        elif d == "b":
            out.append(MONTHS[c["month"] - 1][:3])
        elif d == "B":
            out.append(MONTHS[c["month"] - 1])
        elif d == "s":
            out.append(str(t))
        elif d == "z":
            out.append(_zone(offset))
        elif d == "Z":
            out.append("Z" if offset == 0 else _zone(offset))
        elif d == "%":
            out.append("%")
        else:
            raise Fault("arg", f"time.format: unknown directive %{d}")
    return "".join(out)


def _digits(s, i, k):
    """k ASCII digits at i -> int, or None."""
    part = s[i:i + k]
    if len(part) != k or not all("0" <= c <= "9" for c in part):
        return None
    return int(part)


@time_ns("parse", "s")
def tm_parse(s):
    """ISO 8601 / RFC 3339: YYYY-MM-DD, optionally followed by T (or t, or a space) hh:mm[:ss[.fraction]] and a zone
    (Z, z, +hh:mm, +hhmm; none is UTC) -> some(seconds since 1970) (a Num: the fraction kept), or none."""
    _str("time.parse", s)
    y, mo, d = _digits(s, 0, 4), _digits(s, 5, 2), _digits(s, 8, 2)
    if y is None or mo is None or d is None or s[4:5] != "-" or s[7:8] != "-":
        return NONE
    i, h, mi, sec, frac, off = 10, 0, 0, 0, "", 0
    if i < len(s) and s[i] in "Tt ":
        h, mi = _digits(s, i + 1, 2), _digits(s, i + 4, 2)
        if h is None or mi is None or s[i + 3:i + 4] != ":":
            return NONE
        i += 6
        if s[i:i + 1] == ":":
            sec = _digits(s, i + 1, 2)
            if sec is None:
                return NONE
            i += 3
            if s[i:i + 1] in (".", ","):
                j = i + 1
                while j < len(s) and "0" <= s[j] <= "9":
                    j += 1
                frac = s[i + 1:j]
                if not 1 <= len(frac) <= 9:
                    return NONE
                i = j
        if i < len(s) and s[i] in "Zz":
            i += 1
        elif i < len(s) and s[i] in "+-":
            oh = _digits(s, i + 1, 2)
            colon = s[i + 3:i + 4] == ":"
            om = _digits(s, i + 4 if colon else i + 3, 2)
            if oh is None or om is None or oh > 23 or om > 59:
                return NONE
            off = (oh * 60 + om) * (-1 if s[i] == "-" else 1)
            i += 6 if colon else 5
    if i != len(s) or not (1 <= mo <= 12 and 1 <= d <= _month_days(y, mo) and h <= 23 and mi <= 59 and sec <= 59):
        return NONE
    t = _days_from_civil(y, mo, d) * 86400 + h * 3600 + mi * 60 + sec - off * 60
    if frac:
        return Tagged("some", norm(t + int(frac) / 10 ** len(frac)))
    return Tagged("some", t)


# time.now: a standard operation (the runtime performs it, judged by the policy: lisse/hosting.py _op_now), not a native
LIB["time"]["now"] = Command("time.now", T.Type("Record", ({}, frozenset(), False)), T.PRIM["Num"])
_t = sorted(LIB["time"].items())
LIB["time"].clear()
LIB["time"].update(_t)              # a Lisse record's keys are sorted
del _t
