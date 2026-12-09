"""The cross-runtime conformance suite (conformance/*.json, tools/conformance.py), through the Python
implementation: each source still lowers to its frozen canonical AST, and each case still gives its frozen result
(value encoding, fault code, trace). tests/test_js.py runs the same files through the JavaScript implementation."""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools"))
import conformance as C  # noqa: E402


class Conformance(unittest.TestCase):
    def test_cases(self):
        n = 0
        for path in C.files():
            d = C.load(path)
            for case in d["cases"]:
                n += 1
                with self.subTest(f"{os.path.basename(path)}: {C.label(case)}"):
                    self.assertEqual(C.check_case(case, d.get("hosts") or {}), [])
        self.assertGreater(n, 500)

    def test_every_file_has_cases(self):
        for path in C.files():
            self.assertTrue(C.load(path)["cases"], path)


if __name__ == "__main__":
    unittest.main()
