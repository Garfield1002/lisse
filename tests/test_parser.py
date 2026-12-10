"""lisse/parser.py: fixes found by the JavaScript port's differential test (tests/test_js_parser.py)."""

import unittest

from lisse import ParseError, parse


class ParserFixes(unittest.TestCase):
    def test_huge_integers_are_too_large_not_a_crash(self):
        for text in ["2" * 309, "9" * 400]:                    # were OverflowError (math.isfinite on a big int)
            with self.assertRaises(ParseError) as cm:
                parse(text)
            self.assertIn("number too large", cm.exception.message)

    def test_every_recursion_counts_toward_the_nesting_limit(self):
        for src in ["!" * 150 + "x", "-" * 150 + "1", " ?? ".join(["a"] * 150), "a ? b : " * 150 + "c"]:
            with self.subTest(src=src[:20]):
                with self.assertRaises(ParseError) as cm:     # were limited only by the host's stack
                    parse(src)
                self.assertEqual(cm.exception.message, "nested too deeply")
        self.assertEqual(parse("!" * 99 + "x")[0], "not")


class ParserReview(unittest.TestCase):
    """The parser review's findings (each failed on the code before)."""

    def timed(self, src, bound=1.0):
        import time
        t = time.time()
        try:
            parse(src)
        except ParseError:
            pass
        self.assertLess(time.time() - t, bound, src[:40])

    def test_no_exponential_or_quadratic_inputs(self):
        def chain(n, f, s="0"):
            for _ in range(n):
                s = f(s)
            return s
        self.timed("(x: f(" * 60 + "1" + "))" * 60)                             # 18 levels took 9.5 s
        self.timed(chain(60, lambda s: f"c ? (x): f({s})"))                      # 12 levels took 26 s
        self.timed(chain(60, lambda s: f"(get = {s}) => 0"))                     # doubled per level
        self.timed("A<" * 32767 + "A", 3)                                       # took 214 s
        self.timed("[" + ", ".join(["letrec a = o.let; 1"] * 3000) + "]")        # took 8 s
        self.timed("[" + ",".join(["c?(a):X<Y"] * 6553) + "]")                  # took 2.7 s

    def test_library_names_the_parser_writes_are_hygienic(self):
        from lisse import Runtime
        rt = Runtime()
        self.assertIsNone(rt.run("let Null = Int; let x: null = null; x"))
        self.assertEqual(rt.run('let Any = Int; let f = (x: List) => x; f(["a"])'), ["a"])

    def test_a_pattern_binds_a_name_once(self):
        for src in ["let [a, a] = [1, 2]; a", "let x = 5; match {a: 1} { {a: x, a: y} => x }",
                    "({a: x, a: _}) => x", "let r: {a: Int, a: Str} = {a: 1}; r"]:
            with self.subTest(src=src), self.assertRaises(ParseError):
                parse(src)

    def test_lambda_heads_report_their_own_errors(self):
        for src, msg in [("(a, a) => a", "bound twice"), ("(a = g(_)) => a", "parameter's default")]:
            with self.assertRaises(ParseError) as cm:
                parse(src)
            self.assertIn(msg, cm.exception.message)

    def test_a_failed_lambda_reading_changes_nothing(self):
        self.assertEqual(parse("c ? (a): x<y>=z"), ["if", "c", "a", ["gte", ["lt", "x", "y"], "z"]])

    def test_placeholders_never_escape_a_type(self):
        for src in ["(x: f(_)) => x", "let x: f(_) = 1; x"]:
            with self.assertRaises(ParseError) as cm:
                parse(src)
            self.assertIn("in a type", cm.exception.message)
        parse("(x: refine(Int, _ > 0)) => x")                 # a function inside a type is fine

    def test_nesting_limit_is_the_documented_one(self):
        cases = {"calls": ("f(", "1", ")"), "records": ("{a: ", "1", "}"), "not": ("!", "x", ""),
                 "if": ("if c then ", "1", " else 2"), "defaults": ("(a = ", "0", ") => 0")}
        for name, (open_, mid, close) in cases.items():
            with self.subTest(name):
                parse(open_ * 95 + mid + close * 95)          # Python's own stack ran out near 71
                with self.assertRaises(ParseError) as cm:
                    parse(open_ * 150 + mid + close * 150)
                self.assertEqual(cm.exception.message, "nested too deeply")


class SecondPass(unittest.TestCase):
    """The second review's findings on the first fixes (each failed on the code before)."""

    def test_a_field_named_let_hides_no_letrec_name(self):
        from lisse import Runtime
        self.assertEqual(Runtime().run("letrec f = (o) => o.let + 1 and add = (a, b) => 42; f({let: 1})"), 2)

    def test_parenthesized_ternary_branches(self):
        self.assertEqual(parse("c ? (a + 1) : y => y"), ["if", "c", ["add", "a", 1], ["fn", ["y"], "y"]])
        for src in ["c ? (a + 1) : (y) => y", "c ? (f(a)) : (y) => y", "c ? (a.b) : (y) => y",
                    "map(xs, c ? (a + 1) : y => y)"]:
            parse(src)

    def test_return_types_and_typed_parameters(self):
        self.assertEqual(parse("(x): m?.T => x")[3], {"returns": ["get_opt", "m", ["quote", "T"]]})
        self.assertEqual(parse("(g: Fn<Int, Int>) => g")[1][0]["name"], "g")


if __name__ == "__main__":
    unittest.main()
