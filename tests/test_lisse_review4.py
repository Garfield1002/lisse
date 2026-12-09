"""Regressions from the second review of stage 2 (each fails on 9a76290)."""

import time
import unittest

from lisse import Fault, evaluate, parse
from lisse.syntax import ParseError


def ev(src, **kw):
    return evaluate(parse(src), **kw)


def fault(src):
    try:
        ev(src)
    except Fault as f:
        return f.code, f.message
    raise AssertionError(f"no fault: {src}")


class Review4(unittest.TestCase):
    def test_1_no_exponential_parse(self):
        src = "let A = 1; let f = x => x; " + "A<f(" * 22 + "2" + ")" * 22
        t = time.time()
        parse(src)
        self.assertLess(time.time() - t, 2)

    def test_2_builtin_type_syntax_errors_are_parse_errors(self):
        for src in ["check([1], List<Int)", "check([1], List<Option<Int>)", "let T = Result<Int, Str; T"]:
            with self.assertRaises(ParseError, msg=src) as cm:
                parse(src)
            self.assertIn("'>'", str(cm.exception))
        self.assertEqual(ev("let Box = T => {v: T}; check({v: 1}, Box<refine(Int, x => x > 0)>)"), {"v": 1})
        self.assertIs(ev("let List = 3; List<4"), True)                # shadowed: a comparison

    def test_3_wrapped_results_blame_their_position(self):
        self.assertIn("value.b:", fault('let g = x => x; let T = Fn<Int, Int>; '
                                        'check({a: g, b: g}, {a: T, b: T}).b("s")')[1])
        self.assertIn("value[1]:", fault('let g = x => x; check([g, g], List(Fn<Int, Int>))[1]("s")')[1])

    def test_4_bind_checks_transitive_dependents(self):
        f = "let f = (a: Int, b: refine(Int, k => k > a), c: refine(Int, k => k > b)) => c; "
        self.assertEqual(fault(f + "f @ {b: 5, c: 1} @ {a: 0}")[0], "contract")
        self.assertEqual(fault(f + "f @ {b: 5, c: 1, a: 0}")[0], "contract")

    def test_5_shared_structure_linear(self):
        t = time.time()
        self.assertIs(ev("let T = reduce(range(60), Int, (acc, i) => [acc, acc]); T == T"), True)
        self.assertEqual(ev("let d = reduce(range(60), [], (a, i) => [a, a]); [conforms(d, Type), d == d]"),
                         [True, True])
        self.assertIs(ev("let d = reduce(range(60), 1, (a, i) => [a, a]); "
                         "conforms(d, reduce(range(60), Int, (acc, i) => [acc, acc]))"), True)
        self.assertLess(time.time() - t, 5)
        self.assertLessEqual(ev("type_name(reduce(range(60), Int, (acc, i) => Fn([acc], acc))) |> len"), 1000001)

    def test_6_constructor_needing_arguments_described(self):
        self.assertIn("got type constructor", fault("let f = (C: Type) => C; f(Union)")[1])


if __name__ == "__main__":
    unittest.main()
