"""fail and intrinsics (spec/composition.md §7.1, §7.2): a program's own faults (origin "program", reserved codes),
the namespace `intrinsic`, digests, the regular expression engine (against Python's re on random patterns: the same
matches and captures; linear time on patterns that make backtracking engines exponential), globs, split_lines, and
the JavaScript implementation agreeing with Python (with and without Node's crypto). The shared cases are in
conformance/intrinsics.json and conformance/fail.json."""

import fnmatch
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import time
import unittest
import zlib

import lisse
from lisse import Fault, Runtime, MockHost, DictLoader, Bytes
from lisse.parser import parse_module
from lisse.runtime import host_fault
from lisse.intrinsics import compile_regex, RegexError, _glob, INTRINSICS, SIGNATURES

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
NODE = shutil.which("node")


def fault(fn, *args):
    try:
        fn(*args)
    except Fault as f:
        return f
    raise AssertionError("no fault")


def run(src, **values):
    return Runtime().run(src, values or None)


class Fail(unittest.TestCase):
    def test_attempt_marks_a_programs_fault(self):
        r = run('attempt(() => fail({code: "mine", message: "m"}))')
        self.assertEqual((r.tag, r.value), ("err", {"code": "mine", "message": "m", "origin": "program"}))

    def test_other_faults_keep_their_record(self):
        r = run("attempt(() => 1 / 0)")
        self.assertEqual(sorted(r.value), ["code", "message"])

    def test_the_embedder_sees_the_origin(self):
        f = fault(run, 'fail({code: "mine"})')
        self.assertEqual((f.code, f.message, f.origin), ("mine", "", "program"))
        self.assertIsNone(fault(run, "1 / 0").origin)
        self.assertIsNone(Fault("x", "y").origin)

    def test_reserved_codes_are_arg(self):
        for c in ("denied", "cancelled", "effects", "internal", "bad_core"):
            f = fault(run, 'fail({code: "%s"})' % c)
            self.assertEqual((f.code, f.origin), ("arg", None), c)

    def test_malformed(self):
        for src in ('fail(1)', 'fail({})', 'fail({code: 1})', 'fail({code: "x", message: 1})'):
            self.assertEqual(fault(run, src).code, "type", src)
        self.assertEqual(fault(run, 'fail({code: ""})').code, "arg")

    def test_in_a_plan_continuation(self):
        rt = Runtime()
        p = rt.run('attempt(do { x <- Extension.pure(1); <- fail({code: "p", message: "m"}) })')
        r = rt.execute(p)
        self.assertEqual(r.value, {"code": "p", "message": "m", "origin": "program"})
        f = fault(rt.execute, rt.run('do { x <- Extension.pure(1); <- fail({code: "p"}) }'))
        self.assertEqual((f.code, f.origin), ("p", "program"))

    def test_a_host_fault_never_has_the_programs_origin(self):
        own = Fault("mine", "re-raised", "program")
        own.lisse_own = True
        for f in (Fault("mine", "re-raised", "program"), own):
            g = host_fault(f)
            self.assertEqual((g.code, g.message, g.origin), ("mine", "re-raised", None))
        plain = Fault("x", "y")
        plain.lisse_own = True
        self.assertIs(host_fault(plain), plain)

        def handler(call):
            raise Fault("mine", "from the host", "program")
        h = MockHost({"u": ["*"]})
        h.command("h.go", "{}", "Any", handler)
        rt = Runtime(h)
        r = rt.execute(rt.run("attempt(h.go())"), "u")
        self.assertEqual(r.value, {"code": "mine", "message": "from the host"})
        self.assertIsNone(fault(rt.execute, rt.run("h.go()"), "u").origin)

    def test_a_module_keeps_the_origin(self):
        mods = {"m": {"lisse": 1, "module": parse_module('let x = fail({code: "init"});')}}
        f = fault(Runtime(modules=DictLoader(mods)).run, "m.x")
        self.assertEqual((f.code, f.origin), ("init", "program"))


class Namespace(unittest.TestCase):
    def test_catalogue(self):
        names = run("intrinsic.names()")
        self.assertEqual(names, sorted(SIGNATURES))
        self.assertEqual(names, ["bytes.split_lines", "digest.bytes", "digest.hex", "digest.new", "digest.update",
                                 "glob.match", "regex.find", "regex.test", "regex.valid"])
        for n in names:
            self.assertEqual(run("intrinsic.signature(n)", n=n).value, SIGNATURES[n])
            self.assertIs(run("intrinsic.require(n)", n=n), INTRINSICS[n])
        self.assertEqual(run('intrinsic.get("x")').tag, "none")
        self.assertEqual(fault(run, 'intrinsic.require("x")').code, "unsupported")

    def test_checked_against_the_declared_type(self):
        self.assertEqual(fault(run, 'intrinsic.require("regex.test")(1, "a")').code, "contract")
        self.assertEqual(fault(run, 'intrinsic.require("digest.hex")("x")').code, "contract")
        self.assertEqual(fault(run, 'intrinsic.require("bytes.split_lines")("x")').code, "contract")
        self.assertEqual(fault(run, 'intrinsic.require("regex.find")("a", "a", 1.5)').code, "contract")


def digest(alg, *chunks):
    rt = Runtime()
    return rt.run('let n = intrinsic.require("digest.new"); let u = intrinsic.require("digest.update"); '
                  'intrinsic.require("digest.hex")(reduce(cs, n(alg), u))',
                  {"alg": alg, "cs": [Bytes(c) for c in chunks]})


class Digests(unittest.TestCase):
    def test_against_hashlib_and_zlib(self):
        R = random.Random(1)
        for _ in range(30):
            chunks = [bytes(R.randrange(256) for _ in range(R.randrange(40))) for _ in range(R.randrange(4))]
            data = b"".join(chunks)
            self.assertEqual(digest("sha256", *chunks), hashlib.sha256(data).hexdigest())
            self.assertEqual(digest("sha1", *chunks), hashlib.sha1(data).hexdigest())
            self.assertEqual(digest("crc32", *chunks), format(zlib.crc32(data), "08x"))

    def test_states_are_immutable_opaque_values(self):
        rt = Runtime()
        a, b, h = rt.run('let n = intrinsic.require("digest.new"); let u = intrinsic.require("digest.update"); '
                         'let a = n("sha256"); [a, u(a, x), intrinsic.require("digest.hex")]', {"x": Bytes(b"abc")})
        self.assertEqual(rt.call(h, a), hashlib.sha256(b"").hexdigest())
        self.assertEqual(rt.call(h, b), hashlib.sha256(b"abc").hexdigest())
        self.assertEqual(lisse.show(a), "<digest sha256>")
        self.assertEqual(fault(rt.encode, a).code, "unencodable")
        self.assertEqual(fault(rt.run, "d == d", {"d": a}).code, "no_equality")
        self.assertEqual(fault(rt.run, "d == 1", {"d": a}).code, "no_equality")
        self.assertEqual(fault(rt.run, 'intrinsic.require("digest.new")("md5")').code, "arg")


def py_re(p):
    return re.compile(p.replace("$", r"\Z"), re.ASCII)


class Regex(unittest.TestCase):
    ATOMS = ["a", "b", ".", "[ab]", "[^a]", r"\d", r"\w", r"\s", "x", "^", "$", "[a-c]", "", "é"]

    def gen(self, R, d=0):
        k = R.random()
        if d > 4 or k < 0.35:
            return R.choice(self.ATOMS)
        if k < 0.55:
            return self.gen(R, d + 1) + self.gen(R, d + 1)
        if k < 0.7:
            return self.gen(R, d + 1) + "|" + self.gen(R, d + 1)
        if k < 0.85:
            return R.choice(["(", "(?:"]) + self.gen(R, d + 1) + ")"
        return R.choice(["(" + self.gen(R, d + 1) + ")", "(?:" + self.gen(R, d + 1) + ")", "a", "[ab]", "."]) + \
            R.choice(["*", "+", "?", "{2}", "{1,3}", "{0,}", "{2,}"]) + R.choice(["", "?"])

    def test_same_matches_and_captures_as_python_re(self):
        R = random.Random(7)
        n = 0
        for _ in range(3000):
            p = self.gen(R)
            r, pr = compile_regex(p), py_re(p)
            for _ in range(4):
                t = "".join(R.choice("abx1 \né") for _ in range(R.randint(0, 12)))
                st = R.randint(0, len(t))
                caps, m = r.search(t, st), pr.search(t, st)
                mine = None if caps is None else (caps[0], caps[1], tuple(
                    t[caps[2 * g]:caps[2 * g + 1]] if caps[2 * g] >= 0 else None for g in range(1, r.groups + 1)))
                theirs = None if m is None else (m.start(), m.end(), m.groups())
                self.assertEqual(mine, theirs, (p, t, st))
                n += 1
        self.assertEqual(n, 12000)

    def test_linear_time(self):
        for p, t in [("(a*)*b", "a" * 3000), ("(a|aa)*c", "a" * 3000), ("((a+)+)+b", "a" * 3000),
                     ("(x+x+)+y", "x" * 3000), ("(?:a?){50}a{50}", "a" * 50)]:
            t0 = time.time()
            compile_regex(p).search(t, 0)
            self.assertLess(time.time() - t0, 5, p)

    def test_syntax(self):
        for p in ("a(b", "a)b", "*a", "a**", "a{2", "a{3,1}", "a{1001}", "[a", "[z-a]", r"[\d-z]", "\\", r"\q",
                  r"\1", "(?=a)", "^*", "(?:a{1000}){1000}", "(?:(?:a?){1000}){12}b"):
            self.assertRaises(RegexError, compile_regex, p)
        self.assertEqual(run('intrinsic.require("regex.valid")("a{2,1}")').value, "bad repetition at 1")
        self.assertEqual(fault(run, 'intrinsic.require("regex.find")("(", "", 0)').code, "arg")

    def test_find_positions_are_code_points(self):
        r = run('intrinsic.require("regex.find")("(😀)b", "é😀b", 0)').value
        self.assertEqual((r["start"], r["end"], r["groups"][0].value), (1, 3, "😀"))


class Globs(unittest.TestCase):
    def test_against_fnmatch(self):
        R = random.Random(3)
        for _ in range(20000):
            p = "".join(R.choice("ab*?[]!c") for _ in range(R.randint(0, 7)))
            t = "".join(R.choice("abc]!") for _ in range(R.randint(0, 6)))
            self.assertEqual(_glob(p, t), fnmatch.fnmatchcase(t, p), (p, t))

    def test_escapes_and_whole_strings(self):
        g = INTRINSICS["glob.match"]
        rt = Runtime()
        self.assertTrue(rt.call(g, r"\*.md", "*.md"))
        self.assertFalse(rt.call(g, r"\*.md", "a.md"))
        self.assertTrue(rt.call(g, "*.md", "a/b.md"))
        self.assertFalse(rt.call(g, "a", "ab"))


class SplitLines(unittest.TestCase):
    def test_split(self):
        rt = Runtime()
        for data in (b"", b"a", b"a\n", b"a\nb", b"\n\n", b"a\r\nb\n\xff"):
            r = rt.call(INTRINSICS["bytes.split_lines"], Bytes(data))
            parts = data.split(b"\n")
            self.assertEqual([x.data for x in r["lines"]], parts[:-1])
            self.assertEqual(r["rest"].data, parts[-1])


JS_DIFF = r'''
const L = require(process.argv[1] + "/js/lisse.js"); const I = L.intrinsics;
const cases = JSON.parse(require("fs").readFileSync(0, "utf8"));
console.log(JSON.stringify(cases.map(([p, t, st]) => {
  let r;
  try { r = I.compile_regex(p); } catch (e) { return ["err", e.text, I._glob(p, t)]; }
  const ch = Array.from(t), c = r.search(ch.map(x => x.codePointAt(0)), st);
  if (c === null) return [null, I._glob(p, t)];
  const g = [];
  for (let i = 1; i <= r.groups; i++) g.push(c[2 * i] >= 0 ? ch.slice(c[2 * i], c[2 * i + 1]).join("") : null);
  return [[c[0], c[1], g], I._glob(p, t)];
})));
'''

JS_NO_CRYPTO = r'''
const vm = require("vm"), fs = require("fs");
const ctx = { TextEncoder, TextDecoder };
vm.createContext(ctx);           // a browser-like global: no require, so no crypto
vm.runInContext(fs.readFileSync(process.argv[1] + "/js/lisse.bundle.js", "utf8"), ctx);
const L = ctx.Lisse;
const run = src => { try { return L.show(L.evaluate(L.parse(src))); } catch (f) { return "fault " + f.code; } };
console.log(JSON.stringify([L.intrinsics.has_crypto(), run("intrinsic.names()"),
  run('intrinsic.require("digest.new")("sha256")'), run('intrinsic.require("digest.new")("sha1")'),
  run('intrinsic.require("digest.new")("crc32")'), run('intrinsic.require("digest.new")("md5")')]));
'''

JS_FAULTS = r'''
const L = require(process.argv[1] + "/js/lisse.js");
const out = [];
try { L.evaluate(L.parse('fail({code: "mine"})')); } catch (f) { out.push([f.code, f.origin]); }
try { L.evaluate(L.parse('1 / 0')); } catch (f) { out.push([f.code, f.origin]); }
const own = new L.values.Fault("mine", "m", "program");
own.lisse_own = true;
for (const f of [own, new L.values.Fault("mine", "m", "program")]) {
  const g = L.runtime.host_fault(f);
  out.push([g.code, g.origin]);
}
console.log(JSON.stringify(out));
'''


@unittest.skipIf(NODE is None, "node is not installed")
class JavaScript(unittest.TestCase):
    def node(self, script, stdin=""):
        p = subprocess.run([NODE, "-e", script, ROOT], input=stdin, capture_output=True, text=True, timeout=300)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def test_same_engine_as_python(self):
        R = random.Random(11)
        atoms = Regex.ATOMS + ["😀", "[😀-😂]", r"\.", "{", "(?", ")", "[", "\\", "*"]
        cases = []
        for _ in range(4000):
            p = "".join(R.choice(atoms) for _ in range(R.randint(0, 6)))
            if R.random() < 0.5:
                p = Regex().gen(R)
            t = "".join(R.choice("ab1 \né😀x[]*") for _ in range(R.randint(0, 12)))
            cases.append([p, t, R.randint(0, len(t))])
        for (p, t, st), j in zip(cases, self.node(JS_DIFF, json.dumps(cases))):
            try:
                r = compile_regex(p)
            except RegexError as e:
                self.assertEqual(j, ["err", e.text, _glob(p, t)], p)
                continue
            c = r.search(t, st)
            mine = None if c is None else [c[0], c[1], [t[c[2 * g]:c[2 * g + 1]] if c[2 * g] >= 0 else None
                                                         for g in range(1, r.groups + 1)]]
            self.assertEqual(j, [mine, _glob(p, t)], (p, t, st))

    def test_without_crypto(self):
        self.assertEqual(self.node(JS_NO_CRYPTO), [
            False, '["bytes.split_lines", "digest.bytes", "digest.hex", "digest.new", "digest.update", "glob.match", '
            '"regex.find", "regex.test", "regex.valid"]', "fault unsupported", "fault unsupported", "<digest crc32>",
            "fault arg"])

    def test_fault_origin(self):
        self.assertEqual(self.node(JS_FAULTS), [["mine", "program"], ["div_zero", None], ["mine", None],
                                                ["mine", None]])


if __name__ == "__main__":
    unittest.main()
