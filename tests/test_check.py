"""The static checker's three verdicts (SPEC §3.3). The checker lives with the parser (Python only)."""

import unittest

import twig
from twig.check import check

H = twig.demo_host()

# (source, refuted messages expected (substrings), residual count or None, strict)
CASES = [
    ("let double = x => x * 2; double(21)", [], 0, False),
    ('let double = (x: Int) => x * 2; double("a")', ["parameter x: expected Int, got Str"], None, False),
    ("let double = (x: Int) => x * 2; double(1.5)", [], 1, False),          # Num -> Int: a runtime check
    ('"a" * 2', ["can't apply to Str and Int"], None, False),
    ("{a: 1, map: 2}.mpa", ["no field mpa", "did you mean map"], None, False),
    ("{a: 1}?.b ?? 0", [], 0, False),                                         # ?. makes a missing field none
    ("{a: 1}.b ?? 0", ["no field b"], None, False),                           # ?? doesn't catch errors
    ("[1, 2].5", ["no element 5"], None, False),
    ("let add = (a, b) => a + b; add @ {c: 1}", ["no parameter c"], None, False),
    ("let add = (a, b) => a + b; add @ {a: 1} @ {a: 2}", ["already bound"], None, False),
    ('session.send @ {sesion: "t1"}', ["no parameter sesion"], None, False),
    ('session.send({session: "t1"})', ["missing argument text"], None, False),
    ('(session.send @ {session: "t1"})({text: "x"})', [], 0, False),
    ('content.get({of: 1})', ["argument of: expected Str, got Int"], None, False),
    ("do { x <- some(1); y <- ok(2); x }", ["a Result in a do block over Option"], None, False),
    ("do { x <- some(1); 5; x }", ["needs a computation"], None, False),
    ("let f = (r: {a: Int}) => r.a; f({a: 1, b: 2})", ["expected {a: Int}"], None, False),
    ("let f = (r: {a: Int, ...}) => r.a; f({a: 1, b: 2})", [], 0, False),
    ("let f = (o: Option<Int>) => o ?? 0; f(some(\"s\"))", ["expected Option<Int>"], None, False),
    ("1 == \"a\"", ["never equal"], None, False),
    ("(x => x(x))(x => x(x))", [], None, False),                              # terminates
    ("x => x + 1", [], 1, False),                                             # unapplied: checked as declared
    ("(x: Int) => x.foo", [".foo on Int"], None, False),
    ("(x: Int): Str => x + 1", ["the function's result: expected Str, got Int"], None, False),
    ("strict ((x) => x + 1)(y)", ["unknown name y"], 1, False),               # strict: residuals are errors
    ('strict (let copy = (s: Str, d: Str) => do { r <- content.get({of: s}); '
     '<- content.new({of: d, from: r.content}) }; copy("a", "b"))', [], 0, False),
    ('let copy = (s, d) => do { r <- content.get({of: s}); <- content.new({of: d, from: r.contnt}) }; copy("a", "b")',
     ["no field contnt"], None, False),
]


class Checker(unittest.TestCase):
    def test_cases(self):
        for src, refuted, residual, strict in CASES:
            with self.subTest(src):
                ds = check(src, host=H, strict=strict)
                errs = [d["message"] for d in ds if d["verdict"] == "refuted"]
                for want in refuted:
                    self.assertTrue(any(want in e for e in errs), f"{src}: {want!r} not in {errs}")
                if not refuted:
                    self.assertEqual(errs, [], src)
                if residual is not None:
                    self.assertEqual(sum(1 for d in ds if d["verdict"] == "residual"), residual, f"{src}: {ds}")

    def test_strict_makes_residuals_errors(self):
        src = "let double = (x: Int) => x * 2; double(y)"
        gradual = check(src, env_types={"y": "Any"})
        strict = check(src, env_types={"y": "Any"}, strict=True)
        self.assertEqual([d["severity"] for d in gradual], ["info"])
        self.assertEqual([d["severity"] for d in strict], ["error"])
        # and the runtime contract still runs either way
        with self.assertRaises(twig.Fault):
            twig.evaluate(src, env={"y": "s"})

    def test_positions(self):
        ds = check('let x = 1;\n"a" * 2')
        self.assertEqual((ds[0]["line"], ds[0]["col"]), (2, 5))

    def test_never_refutes_valid_programs(self):
        """Every conformance case that evaluates without a fault has no refutation."""
        import json
        from tests.test_conformance import FILES, run_case
        from twig.host import fixture_host
        for path in FILES:
            with open(path) as f:
                data = json.load(f)
            for case in data["cases"]:
                if "src" not in case or "expect" not in case or case.get("execute"):
                    continue
                host = fixture_host(data["hosts"][case["host"]]) if "host" in case else None
                env = {k: "Any" for k in case.get("env", {})}
                ds = check(case["src"], host=host, env_types=env)
                errs = [d["message"] for d in ds if d["severity"] == "error"]
                with self.subTest(case["src"]):
                    self.assertEqual(errs, [], case["src"])


if __name__ == "__main__":
    unittest.main()
