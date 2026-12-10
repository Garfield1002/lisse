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


if __name__ == "__main__":
    unittest.main()
