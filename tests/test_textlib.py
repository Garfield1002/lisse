"""The text library (spec/text.md): the namespace regex against Python's re (the extended dialect: flags, named
groups, word boundaries, find_all / split / replace and their empty matches), linear time, then text, the parsers
(parse_num, parse_int, parse_json) and time against Python's own (float, int, json, datetime), and the JavaScript
implementation against the Python one on random inputs. The shared cases are conformance/text.json."""

import datetime
import json
import os
import random
import re
import shutil
import subprocess
import time
import unittest

import lisse
from lisse import Fault
from lisse.intrinsics import compile_regex, RegexError

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
NODE = shutil.which("node")


def run(src, values=None):
    return lisse.evaluate(lisse.parse(src), values)


def fault(src, values=None):
    try:
        run(src, values)
    except Fault as f:
        return f.code
    return None


def unwrap(v):
    """Lisse values as plain JSON-ish Python (options as their payload or None)."""
    if isinstance(v, lisse.values.Tagged):
        return None if v.tag == "none" else unwrap(v.value)
    if isinstance(v, list):
        return [unwrap(x) for x in v]
    if isinstance(v, dict):
        return {k: unwrap(x) for k, x in v.items()}
    return v


# --------------------------------------------------------------------------------------------------- regex vs re

ATOMS = ["a", "b", "A", ".", "[ab]", "[^a]", r"\d", r"\w", r"\s", "x", "^", "$", "[a-c]", "", r"\b", r"\B", r"\A",
         r"\z", "\n"]


def gen(R, d=0):
    k = R.random()
    if d > 4 or k < 0.35:
        return R.choice(ATOMS)
    if k < 0.55:
        return gen(R, d + 1) + gen(R, d + 1)
    if k < 0.7:
        return gen(R, d + 1) + "|" + gen(R, d + 1)
    if k < 0.85:
        return R.choice(["(", "(?:", "(?P<g%d>" % R.randrange(1000), "(?i:", "(?-i:", "(?s:", "(?m:"]) + \
            gen(R, d + 1) + ")"
    return R.choice(["(" + gen(R, d + 1) + ")", "(?:" + gen(R, d + 1) + ")", "a", "[ab]", "."]) + \
        R.choice(["*", "+", "?", "{2}", "{1,3}", "{0,}", "{2,}"]) + R.choice(["", "?"])


def py_re(p, flags):
    """Python's re for a pattern of the dialect: ASCII classes, $ only at the end unless m, \\z as \\Z."""
    out = re.sub(r"\\.", lambda m: r"\Z" if m.group(0) == r"\z" else m.group(0), p)
    f = re.ASCII
    if "i" in flags:
        f |= re.IGNORECASE
    if "m" in flags:
        f |= re.MULTILINE
    if "s" in flags:
        f |= re.DOTALL
    return re.compile(out, f)


def dollar_ok(p, flags):
    """Python's $ (without m) also matches before a final "\\n": only compare patterns where that can't matter."""
    return "$" not in p or "m" in flags


class RegexAgainstPython(unittest.TestCase):
    def test_same_matches_as_re(self):
        R = random.Random(5)
        n = 0
        for _ in range(3000):
            flags = "".join(f for f in "ims" if R.random() < 0.3)
            p = gen(R)
            src = ("(?" + flags + ")" if flags else "") + p
            if not dollar_ok(src, flags):
                continue
            try:
                r = compile_regex(src, True)
            except RegexError:
                continue
            pr = py_re(src, "")
            for _ in range(4):
                # (Python's \B doesn't match an empty text before 3.14: ours does, as JavaScript's and 3.14's)
                t = "".join(R.choice("abAB x1\n_") for _ in range(R.randint(1, 10)))
                mine = []
                for caps in lisse.textlib._all(r, t):
                    mine.append((caps[0], caps[1], tuple(t[caps[2 * g]:caps[2 * g + 1]] if caps[2 * g] >= 0
                                                         else None for g in range(1, r.groups + 1))))
                theirs = [(m.start(), m.end(), m.groups()) for m in pr.finditer(t)]
                self.assertEqual(mine, theirs, (src, t))
                self.assertEqual(run("regex.split(p, t)", {"p": src, "t": t}), pr.split(t) if not pr.groups
                                 else [x for i, x in enumerate(pr.split(t)) if i % (pr.groups + 1) == 0])
                self.assertEqual(run('regex.replace(p, t, "<$0>")', {"p": src, "t": t}), pr.sub(r"<\g<0>>", t))
                n += 1
        self.assertGreater(n, 4000)

    def test_named_groups_and_whole_matches(self):
        m = unwrap(run(r'regex.match("(?<k>\\w+)=(?<v>\\w*)", "a=1")'))
        self.assertEqual((m["named"], m["groups"], m["text"]), ({"k": "a", "v": "1"}, ["a", "1"], "a=1"))
        self.assertIsNone(unwrap(run(r'regex.match("\\w+", "a b")')))
        # leftmost-first would stop at "a": a whole match finds "ab"
        self.assertEqual(unwrap(run('regex.match("a|ab", "ab")'))["end"], 2)

    def test_linear_time(self):
        for p, t in [("(?i)(a*)*b", "a" * 3000), ("(?s)(.|\n)*c", "a\n" * 1500), (r"(\b\w+\b\s*)*!", "ab " * 1000),
                     ("(?m)(^a$\n?)*b", "a\n" * 1500)]:
            t0 = time.time()
            self.assertEqual(run("regex.find_all(p, t)", {"p": p, "t": t}), [])
            self.assertLess(time.time() - t0, 10, p)

    def test_case_folding_is_unicode_simple_folding(self):
        for p, t, want in [("(?i)é", "É", True), ("(?i)σ", "ς", True), ("(?i)σ", "Σ", True), ("(?i)k", "\u212a", True),
                           ("(?i)ß", "ẞ", True), ("(?i)ß", "SS", False), ("(?i)[^é]", "É", False),
                           ("(?i)ǆ", "ǅ", True), ("é", "É", False)]:
            self.assertEqual(run("regex.test(p, t)", {"p": p, "t": t}), want, (p, t))

    def test_strict_dialect_unchanged(self):
        # the intrinsics (and cu-utils, which implements them natively) keep the dialect without these
        for p in (r"\b", "(?<n>a)", "(?i)a", "(?i:a)", r"\A"):
            self.assertRaises(RegexError, compile_regex, p)
            compile_regex(p, True)

    def test_errors(self):
        self.assertEqual(fault('regex.test("(", "")'), "arg")
        self.assertEqual(fault('regex.search("a", "a", -1)'), "arg")
        self.assertEqual(fault('regex.search("a", "a", 1.5)'), "type")
        self.assertEqual(fault('regex.replace("a", "a", m => null)'), "type")
        self.assertEqual(fault('regex.replace("a", "a", "${1")'), "arg")


# --------------------------------------------------------------------------------------------------------- text

class Text(unittest.TestCase):
    def test_slices_are_python_slices(self):
        R = random.Random(2)
        s = "aé😀b̃c"
        for _ in range(300):
            a, b = R.randint(-8, 8), R.randint(-8, 8)
            self.assertEqual(run("text.slice(s, a, b)", {"s": s, "a": a, "b": b}), s[a:b])
            self.assertEqual(unwrap(run("text.index_of(s, p, a)", {"s": s, "p": s[1:3], "a": abs(a)})),
                             None if s.find(s[1:3], abs(a)) < 0 else s.find(s[1:3], abs(a)))

    def test_words(self):
        self.assertEqual(run('text.words("getHTTPServer_v2-ok")'), ["get", "HTTP", "Server", "v", "2", "ok"])
        self.assertEqual(run('text.words("Ça_marche")'), ["Ça", "marche"])

    def test_fold_matches_accented_and_cased_text(self):
        self.assertTrue(run('text.fold("Résumé.PDF") == text.fold("resume.pdf")'))
        self.assertTrue(run('contains(text.fold("Crème Brûlée"), text.fold("BRULEE"))'))


# --------------------------------------------------------------------------------------------------- the parsers

class Parsers(unittest.TestCase):
    def test_parse_num_against_float(self):
        R = random.Random(3)
        num = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?\Z", re.ASCII)
        for _ in range(3000):
            s = "".join(R.choice("0123456789.eE+-x ") for _ in range(R.randint(0, 8)))
            got = unwrap(run("parse_num(s)", {"s": s}))
            if num.match(s) and abs(float(s)) != float("inf"):
                self.assertEqual(got, float(s), s)
            else:
                self.assertIsNone(got, s)

    def test_parse_int_against_int(self):
        R = random.Random(4)
        for _ in range(3000):
            radix = R.randint(2, 36)
            s = "".join(R.choice("0123456789abcdefzZ-+_ ") for _ in range(R.randint(0, 6)))
            got = unwrap(run("parse_int(s, r)", {"s": s, "r": radix}))
            try:
                want = int(s, radix) if "_" not in s and s.strip() == s else None
            except ValueError:
                want = None
            if want is not None and abs(want) > 2 ** 53 - 1:
                want = None
            self.assertEqual(got, want, (s, radix))

    def test_parse_json_against_json(self):
        R = random.Random(6)

        def doc(d=0):
            k = R.random()
            if d > 3 or k < 0.4:
                return R.choice([0, -1, 2.5, 1e100, "", "a\"\\é😀\n", True, False, None, 9007199254740991])
            if k < 0.7:
                return [doc(d + 1) for _ in range(R.randint(0, 3))]
            return {R.choice("abcé"): doc(d + 1) for _ in range(R.randint(0, 3))}
        for _ in range(500):
            v = doc()
            for text in (json.dumps(v), json.dumps(v, ensure_ascii=False, indent=1)):
                got = unwrap(run("parse_json(s)", {"s": text}))
                self.assertEqual(json.dumps(got, sort_keys=True), json.dumps(json.loads(text), sort_keys=True))
        for bad in ("[1,]", "{\"a\" 1}", "01", "1.", "-", "\"\\x\"", "[1] 2", "{\"a\": 1, \"a\": 1}", "nul", "\"\\ud800\""):
            self.assertEqual(run("parse_json(s)", {"s": bad}).tag, "err", bad)


# --------------------------------------------------------------------------------------------------------- time

class Time(unittest.TestCase):
    def test_against_datetime(self):
        R = random.Random(8)
        epoch = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)
        for _ in range(2000):
            t = R.randint(-62135596800, 253402300799)
            off = R.randint(-1439, 1439)
            dt = epoch + datetime.timedelta(seconds=t) + datetime.timedelta(minutes=off)
            c = run("time.civil(t, o)", {"t": t, "o": off})
            self.assertEqual((c["year"], c["month"], c["day"], c["hour"], c["minute"], c["second"], c["weekday"],
                              c["yday"]), (dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second, dt.isoweekday(),
                                           dt.timetuple().tm_yday))
            self.assertEqual(run("time.from_civil(c, o)", {"c": c, "o": off}), t)
            self.assertEqual(run('time.format(t, "%Y-%m-%d %H:%M:%S %a %b %j", o)', {"t": t, "o": off}),
                             f"{dt.year:04d}-" + dt.strftime("%m-%d %H:%M:%S %a %b %j"))
            iso = run("time.format(t)", {"t": t})
            self.assertEqual(unwrap(run("time.parse(s)", {"s": iso})), t)

    def test_parse_against_fromisoformat(self):
        for s in ("2025-12-15T12:00:00+05:30", "2024-02-29T00:00:00Z", "1970-01-01 00:00", "2025-06-01T23:59:59.5-01:00"):
            want = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
            if want.tzinfo is None:
                want = want.replace(tzinfo=datetime.timezone.utc)
            self.assertEqual(unwrap(run("time.parse(s)", {"s": s})), want.timestamp())


# ---------------------------------------------------------------------------------------------- JavaScript agrees

JS_RUN = r'''
const L = require(process.argv[1] + "/js/lisse.js");
const [src, cases] = JSON.parse(require("fs").readFileSync(0, "utf8"));
const ast = L.parse(src);
const plain = v => v instanceof L.values.Tagged ? (v.tag === "none" ? null : v.tag === "some" ? plain(v.value)
  : {tag: v.tag, value: plain(v.value)}) : Array.isArray(v) ? v.map(plain)
  : v instanceof Map ? Object.fromEntries([...v].map(([k, x]) => [k, plain(x)])) : v;
console.log(JSON.stringify(cases.map(c => {
  const rec = new Map(Object.keys(c).sort().map(k => [k, c[k]]));
  try { return plain(L.evaluate(ast, {c: rec})); } catch (f) { return "fault " + f.code; }
})));
'''

PROGRAM = r'''[
  attempt(() => regex.find_all(c.p, c.t) |> map(m => [m.start, m.end, m.groups, m.named])),
  attempt(() => regex.split(c.p, c.t)),
  attempt(() => regex.replace(c.p, c.t, "<$0>")),
  attempt(() => regex.match(c.p, c.t)),
  attempt(() => regex.match_at(c.p, c.t, c.i)),
  text.words(c.t), text.fold(c.t), text.normalize(c.t, "NFD"), text.normalize(c.t, "NFKC"),
  parse_num(c.n), parse_int(c.n, c.r), parse_json(c.t) |> is_tag("ok"),
  time.format(c.time, "%Y-%m-%dT%H:%M:%S%z %a %j", c.o), time.parse(c.n)
]'''


def py_plain(v):
    if isinstance(v, lisse.values.Tagged):
        if v.tag == "none":
            return None
        return py_plain(v.value) if v.tag == "some" else {"tag": v.tag, "value": py_plain(v.value)}
    if isinstance(v, list):
        return [py_plain(x) for x in v]
    if isinstance(v, dict):
        return {k: py_plain(x) for k, x in v.items()}
    return v


@unittest.skipIf(NODE is None, "node is not installed")
class JavaScriptAgrees(unittest.TestCase):
    def test_random_inputs(self):
        R = random.Random(9)
        # characters assigned before Unicode 15 (the two engines' Unicode data may differ on newer ones)
        pool = list("aAbBzZ09_- .\n") + ["é", "É", "e\u0301", "ß", "ẞ", "ﬁ", "İ", "ı", "Σ", "ς", "σ", "ǅ", "Ж", "ж",
                                          "東", "😀", "\u212a", "²", "١", "Ⅻ", "ﾊ", "\u0300", "\u0663"]
        cases = []
        for _ in range(600):
            p = gen(R) if R.random() < 0.7 else "".join(R.choice(ATOMS + ["(?i)", "(?<n>", ")", "[", "é"])
                                                       for _ in range(R.randint(0, 5)))
            t = "".join(R.choice(pool) for _ in range(R.randint(0, 10)))
            n = "".join(R.choice("0123456789.eE+-xaf:T Z") for _ in range(R.randint(0, 10)))
            if R.random() < 0.2:
                n = "2025-%02d-%02dT%02d:%02d:%02d%s" % (R.randint(0, 13), R.randint(0, 32), R.randint(0, 24),
                                                          R.randint(0, 60), R.randint(0, 60),
                                                          R.choice(["", "Z", "+01:30", ".25", ".123-0500"]))
            cases.append({"p": p, "t": t, "i": R.randint(0, 11), "n": n, "r": R.randint(2, 36),
                          "time": R.choice([R.randint(-10 ** 11, 10 ** 11), R.random() * 1e10]),
                          "o": R.randint(-1439, 1439)})
        ast = lisse.parse(PROGRAM)
        mine = []
        for c in cases:
            try:
                mine.append(py_plain(lisse.evaluate(ast, {"c": c})))
            except Fault as f:
                mine.append("fault " + f.code)
        p = subprocess.run([NODE, "-e", JS_RUN, ROOT], input=json.dumps([PROGRAM, cases]), capture_output=True,
                           text=True, timeout=600)
        self.assertEqual(p.returncode, 0, p.stderr)
        theirs = json.loads(p.stdout)
        for c, a, b in zip(cases, mine, theirs):
            self.assertEqual(json.dumps(a, sort_keys=True), json.dumps(b, sort_keys=True), c)


if __name__ == "__main__":
    unittest.main()
