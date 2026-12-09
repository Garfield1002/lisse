"""Host JSON read by the declared type (SPEC §12.2): legacy untagged forms, nothing invented."""

import unittest

import twig
from twig import Fault, encode, from_host, parse_type as T


def read(j, t):
    return encode(from_host(j, T(t) if isinstance(t, str) and not t.isalpha() else t))


class Boundary(unittest.TestCase):
    def test_known(self):
        self.assertEqual(read("idle", "Known<Str>"), {"$tag": "known", "value": "idle"})
        self.assertEqual(read({"$unknown": {"reason": "stale"}}, "Known<Str>"),
                         {"$tag": "unknown", "value": {"reason": "stale"}})

    def test_option_and_result(self):
        self.assertEqual(read(None, "Option<Str>"), {"$tag": "none"})
        self.assertEqual(read("x", "Option<Str>"), {"$tag": "some", "value": "x"})
        self.assertEqual(read({"$err": {"code": "x"}}, "Result<Int, {code: Str}>"),
                         {"$tag": "err", "value": {"code": "x"}})
        self.assertEqual(read(3, "Result<Int, Any>"), {"$tag": "ok", "value": 3})

    def test_nested_in_records_and_lists(self):
        t = "{state: Known<Str>, branch: Option<Str>, tasks: List<Known<Int>>}"
        j = {"state": {"$unknown": {"reason": "r"}}, "branch": None, "tasks": [1, {"$unknown": {"reason": "q"}}]}
        self.assertEqual(read(j, t), {"state": {"$tag": "unknown", "value": {"reason": "r"}}, "branch": {"$tag": "none"},
                                      "tasks": [{"$tag": "known", "value": 1},
                                                {"$tag": "unknown", "value": {"reason": "q"}}]})

    def test_any_keeps_plain_json(self):
        self.assertEqual(read({"a": None, "b": [1, "x"]}, "Any"), {"a": None, "b": [1, "x"]})
        self.assertEqual(read({"$unknown": {"reason": "r"}}, "Any"), {"$tag": "unknown", "value": {"reason": "r"}})
        self.assertEqual(read({"$tag": "some", "value": 1}, "Any"), {"$tag": "some", "value": 1})

    def test_nothing_is_invented(self):
        for j, t in [(None, "Option<Option<Int>>"), (None, "Option<Null>"), (None, "Option<Int | Null>"),
                     ({"$unknown": {}}, "Known<Known<Int>>"), ({"$err": 1}, "Result<Result<Int, Any>, Any>")]:
            with self.assertRaises(Fault, msg=(j, t)) as c:
                read(j, t)
            self.assertIn("ambiguous", c.exception.message)
        # an explicit encoding says which: no ambiguity
        self.assertEqual(read({"$tag": "some", "value": {"$tag": "none"}}, "Option<Option<Int>>"),
                         {"$tag": "some", "value": {"$tag": "none"}})
        self.assertEqual(read(5, "Option<Option<Int>>"), {"$tag": "some", "value": {"$tag": "some", "value": 5}})

    def test_unions(self):
        self.assertEqual(read(3, "Int | Str"), 3)
        with self.assertRaises(Fault):
            read(None, "Option<Int> | Null")        # none or null? ambiguous

    def test_executor_reads_outputs_by_type(self):
        h = twig.MockHost({"s.get": {"input": "{}", "output": "{state: Known<Str>}",
                                     "run": lambda a: {"state": {"$unknown": {"reason": "stale"}}}}}, {"u": ["*"]})
        p = twig.evaluate('s.get().map(r => do { x <- r.state; x == "busy" })', host=h)
        r = twig.execute(p, h, "u")
        self.assertEqual(encode(r), {"$tag": "unknown", "value": {"reason": "stale"}})


if __name__ == "__main__":
    unittest.main()
