"""Encoding round trips (SPEC §15): values, closures, partials and plans survive encode -> JSON text -> decode,
behave the same, and encode identically again."""

import json
import unittest

import twig
from twig import encode, decode, dumps, pack, Fault
from twig.host import fixture_host
from tests.test_conformance import FILES

with open([f for f in FILES if f.endswith("plans.json")][0]) as _f:
    HOSTSPEC = json.load(_f)["hosts"]["demo"]


def roundtrip(v, host=None):
    text = json.dumps(encode(v))
    return decode(json.loads(text), host)


class RoundTrip(unittest.TestCase):
    def test_data(self):
        for src in ['[1, 2.5, "s", null, true]', '{a: {b: [1]}}', '{"$x": 1, y: {"$err": 2}}', "#t", "#t([1, #u])",
                    "some(none)", "ok(err(1))", "unknown({reason: \"r\"})", "Option", 'ref("doc:document", "a/b")']:
            v = twig.evaluate(src)
            w = roundtrip(v)
            self.assertEqual(dumps(encode(v)), dumps(encode(w)), src)
            self.assertTrue(twig.evaluate("a == b", values={"a": v, "b": w}) if src != "Option" else True, src)

    def test_closures(self):
        cases = [("let k = 3; let unused = [1]; x => x + k", [4], 7),
                 ("let a = 2; let f = x => x * a; let g = y => f(y) + 1; g", [5], 11),
                 ("(x: Int, n: Int = 10): Int => x + n", [1], 11),
                 ("let m = {a: [1, 2]}; ({a}) => a.map(_ * 2)", [{"a": [3]}], [6]),
                 ("compose(_ + 1, _ * 2)", [5], 11),
                 ("let add = (a, b) => a - b; add @ {b: 1}", [10], 9),
                 ("map @ {f: x => x + 1}", [[1, 2]], [2, 3]),
                 ("let f = (g: Fn<Int, Int>) => g; f(x => x + 1)", [1], 2)]
        for src, args, want in cases:
            f = twig.evaluate(src)
            g = roundtrip(f)
            self.assertEqual(dumps(encode(f)), dumps(encode(g)), src)
            got = twig.evaluate("f(...)".replace("...", ", ".join(f"a{i}" for i in range(len(args)))),
                                values={"f": g}, env={**{f"a{i}": a for i, a in enumerate(args)}})
            self.assertEqual(encode(got), want, src)

    def test_only_free_locals_are_captured(self):
        f = twig.evaluate("let secret = \"s\"; let k = 1; x => x + k")
        self.assertEqual(encode(f)["$fn"]["env"], {"k": 1})

    def test_plans(self):
        srcs = ['let copy = (s, d) => do { r <- content.get({of: s}); <- content.new({of: d, from: r.content}) }; copy("a", "c")',
                'traverse(["a", "b"], p => content.get({of: p}).map(_.content))',
                'do { names <- content.list(); <- traverse(names, n => content.get({of: n}), Plan) }',
                'attempt(content.get({of: "zzz"}))',
                '(session.send @ {session: "t2"})({text: "hi"})',
                'let p = (x: Plan<{content: Str}>) => x; p(content.get({of: "a"}))']
        for src in srcs:
            h1, h2 = fixture_host(HOSTSPEC), fixture_host(HOSTSPEC)
            p = twig.evaluate(src, host=h1)
            q = roundtrip(p, h2)
            self.assertEqual(dumps(encode(p)), dumps(encode(q)), src)
            r1 = twig.execute(p, h1, "user")
            r2 = twig.execute(q, h2, "user")
            self.assertEqual(dumps(encode(r1)), dumps(encode(r2)), src)
            self.assertEqual([t["cmd"] for t in h1.trace], [t["cmd"] for t in h2.trace], src)

    def test_command_signature_comes_from_the_decoding_host(self):
        h = fixture_host(HOSTSPEC)
        f = decode({"$partial": {"fn": {"$cmd": "session.send"}, "bound": {"session": "t1"}}}, h)
        self.assertEqual(twig.evaluate("sig(f).params.map(_.name)", values={"f": f}, host=h), ["text"])

    def test_authority_flag(self):
        from twig.values import Handle
        f = twig.evaluate("x => [x, s]", values={"s": Handle("stream", "abc")})
        self.assertTrue(pack(f)["authority"])
        self.assertFalse(pack(twig.evaluate("x => x"))["authority"])
        self.assertFalse(pack(twig.evaluate('ref("grovy:page", "p")'))["authority"], "a ref is a name, not authority")

    def test_bad_encodings_are_refused(self):
        for j in [{"$fn": {"params": [], "ret": None, "body": ["nope"], "env": {}}},
                  {"$fn": {"params": [["a", None, None], ["a", None, None]], "ret": None, "body": "a", "env": {}}},
                  {"$builtin": "__import__"}, {"$plan": ["exec", "x"]}, {"$tag": 1}, {"$weird": 1},
                  {"$context": "IO"}, {"$tag": "a", "value": 1, "other": 2}]:
            with self.assertRaises(Fault, msg=j):
                decode(j)

    def test_canonical_text(self):
        v = twig.evaluate('{b: 1, a: [0.5, 1e21, "é"], "$c": #t}')
        self.assertEqual(dumps(encode(v)), '{"$record":{"$c":{"$tag":"t"},"a":[0.5,1e+21,"é"],"b":1}}')


if __name__ == "__main__":
    unittest.main()
