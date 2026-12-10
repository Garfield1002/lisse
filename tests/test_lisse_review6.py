"""Regressions from the second review of stage 3 (each fails on 3f91c99)."""

import time
import unittest

from lisse import Fault, evaluate, parse
from lisse import ParseError


def ev(src, **kw):
    return evaluate(parse(src), **kw)


class Review6(unittest.TestCase):
    def test_1_null_operation_is_absent(self):
        d = "let O = {pure: x => some(x), flat_map: (m, f) => flat_map(m, f), sequence: null}; "
        self.assertIs(ev(d + '[sequence([some(1)], O), operation(O, "sequence")([some(1)])] == [some([1]), some([1])]'),
                      True)
        with self.assertRaises(Fault) as cm:
            ev("sequence([some(1)], {pure: some, flat_map: (m, f) => flat_map(m, f), sequence: 5})")
        self.assertEqual(cm.exception.code, "context")
        self.assertIn("sequence", cm.exception.message)

    def test_2_do_blocks_of_a_few_hundred_statements(self):
        st = " ".join(f"x{i} <- some({i});" for i in range(200))
        self.assertEqual(ev("do Option { " + st + " x0 + x199 }").value, 199)
        with self.assertRaises(ParseError) as cm:
            parse("do Option { " + " ".join(f"x{i} <- some({i});" for i in range(400)) + " x0 }")
        self.assertIn("250 statements", str(cm.exception))

    def test_3_host_stack_parse_errors_have_a_position(self):
        self.assertEqual(ev(" + ".join(["1"] * 5000)), 5000)      # a long chain is a loop, not nesting
        with self.assertRaises(ParseError) as cm:
            parse("(" * 5000 + "1" + ")" * 5000)
        self.assertNotEqual((cm.exception.line, cm.exception.col), (0, 0))

    def test_4_list_sequence_linear_in_lists(self):
        t = time.time()
        self.assertEqual(ev("len(sequence(map(range(40000), i => [i]))[0])"), 40000)
        self.assertLess(time.time() - t, 1.5)          # was 1.9s, quadratic


if __name__ == "__main__":
    unittest.main()
