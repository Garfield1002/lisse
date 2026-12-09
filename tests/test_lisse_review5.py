"""Regressions from the stage-3 review (each fails on 5a61da5)."""

import importlib
import time
import unittest

import lisse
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


class Review5(unittest.TestCase):
    def test_1_derived_sequence_linear(self):
        # the accumulator handed to product is constant-size (null or a [previous, x] chain link), not a list that
        # grows (and is copied) at every element: a product that sees a longer list gives none
        d = ("let O = {pure: x => some(x), flat_map: (m, f) => flat_map(m, f), "
             "product: (a, b) => flat_map(a, acc => match acc { [_, _] => map(b, y => [acc, y]), null => "
             "map(b, y => [acc, y]), _ => none })}; ")
        self.assertIs(ev(d + "sequence([some(1), some(2), some(3), some(4)], O) == some([1, 2, 3, 4])"), True)
        t = time.time()
        self.assertEqual(ev("let O = {pure: x => some(x), flat_map: (m, f) => flat_map(m, f)}; "
                            "match sequence(map(range(20000), i => some(i)), O) { #some(v) => [len(v), v[19999]] }"),
                         [20000, 19999])
        self.assertLess(time.time() - t, 10)

    def test_2_operation_apply_via_product(self):
        self.assertEqual(ev('let Ap = {pure: x => [x], map: (m, f) => [f(m[0])], product: (a, b) => [[a[0], b[0]]]}; '
                            '[operation(Ap, "apply")([x => x + 1], [2]), apply([x => x + 1], [2], Ap)]'), [[3], [3]])

    def test_3_own_sequence_for_empty_lists(self):
        self.assertEqual(ev("[sequence([], {sequence: ms => 7}), traverse([], x => x, {sequence: ms => 8})]"), [7, 8])

    def test_4_operation_sequence(self):
        self.assertIs(ev('operation(Option, "sequence")([some(1), some(2)]) == some([1, 2])'), True)

    def test_5_do_null_is_not_a_dictionary(self):
        self.assertEqual(fault("do (null) { x <- some(1); x }")[0], "type")

    def test_6_long_do_blocks_are_parse_errors(self):
        with self.assertRaises(ParseError):
            parse("do Option { " + " ".join(f"x{i} <- some({i});" for i in range(1000)) + " x0 }")
        with self.assertRaises(ParseError):
            parse("do Option { " + " ".join(f"let y{i} = {i};" for i in range(600)) + " y0 }")

    def test_7_do_checks_its_dictionary(self):
        self.assertIn("computational dictionary", fault("do Int { x <- 1; x }")[1])

    def test_8_has_must_give_a_bool(self):
        code, msg = fault("let D = {pure: x => x, flat_map: (m, f) => f(m), has: x => 1}; do D { x <- 1; <- 2 }")
        self.assertEqual(code, "type")
        self.assertIn("Bool", msg)

    def test_9_reimport(self):
        importlib.reload(lisse)
        lisse._load_prelude()
        self.assertEqual(lisse.evaluate(lisse.parse("lift2((a, b) => a + b, [1], [2])")), [3])

    def test_list_fast_paths_can_be_cancelled(self):
        polls = [0]

        def poll():
            polls[0] += 1
            if polls[0] > 3:
                raise Fault("cancelled", "stop")
        with self.assertRaises(Fault) as cm:
            evaluate(parse("sequence(map(range(21), i => [0, 1])) |> len"), poll=poll)
        self.assertEqual(cm.exception.code, "cancelled")


if __name__ == "__main__":
    unittest.main()
