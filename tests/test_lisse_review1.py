"""Regression tests for the stage 1 adversarial review (findings numbered as in the review)."""

import time
import unittest

import lisse
from lisse import Fault, CoreError, evaluate, parse
from lisse.machine import Env


def code(thunk):
    try:
        thunk()
    except Fault as f:
        return f.code
    return None


class Review1(unittest.TestCase):
    def test_1_unhashable_pattern_head_is_a_core_error(self):
        self.assertEqual(lisse.run(["match", 1, [[[]], 1]])["fault"]["code"], "bad_core")
        self.assertEqual(lisse.run(["match", 1, [[{"x": 1}], 1]])["fault"]["code"], "bad_core")
        self.assertRaises(CoreError, lisse.prepare, {1: 2, "a": 3})

    def test_2_private_helpers_fault_catchably(self):
        bad = "{product: (a, b) => 5, map: (m, f) => f(m)}"
        r = evaluate(parse(f"attempt(() => apply(1, 2, {bad}))"))
        self.assertEqual((r.tag, r.value["code"]), ("err", "context"))
        r = evaluate(parse("attempt(() => sequence([1], {pure: x => x, product: (a, b) => 5, map: (m, f) => f(m)}))"))
        self.assertEqual((r.tag, r.value["code"]), ("err", "context"))
        self.assertEqual(code(lambda: evaluate(["%snoc", ["list"]])), "unbound")       # not reachable as a global

    def test_3_operators_in_parameter_parts_stay_hygienic(self):
        self.assertEqual(evaluate(parse("let f = (b = 1 + 1, add) => b; (f @ {add: 0})()")), 2)
        self.assertEqual(evaluate(parse("let f = (b = [1], list) => b; (f @ {list: 0})()")), [1])
        self.assertEqual(evaluate(parse("let f = (list = [1]) => list; f()")), [1])

    def test_4_null_parameter_parts_are_expressions(self):
        self.assertIsNone(evaluate([["fn", [{"name": "x", "default": None}], "x"]]))
        self.assertEqual(lisse.stdlib.params_of(evaluate(["fn", [{"name": "x", "default": None}], "x"])),
                         [("x", False)])

    def test_5_globals_resolve_lexically(self):
        m = lisse.machine()
        clo = m.run(lisse.prepare(["fn", [], "k"]), Env({"k": 1}, m.globals, top=True))
        self.assertEqual(m.run(lisse.prepare(["f"]), Env({"f": clo, "k": 2}, m.globals, top=True)), 1)
        m.run(lisse.prepare(1))
        self.assertEqual(m.call(clo, []), 1)

    def test_6_values_cant_redefine_standard_names(self):
        self.assertEqual(code(lambda: evaluate(parse("1 + 2"), values={"add": 5})), "arg")
        self.assertEqual(code(lambda: evaluate(parse("let add = 0; 1 + 2"), values={"lisse:add": 5})), "arg")

    def test_7_prepare_is_linear_in_nesting(self):
        e = "x"
        for _ in range(16000):
            e = ["let", {"x": ["add", 1, "x"]}, e]
        e = ["let", {"x": 0}, e]
        t = time.time()
        lisse.prepare(e)
        self.assertLess(time.time() - t, 2.0)
        f = 1
        for i in range(3000):
            f = ["fn", [{"name": f"p{i}", "default": f}], 1]
        t = time.time()
        lisse.prepare(f)
        self.assertLess(time.time() - t, 2.0)
        deep = 1
        for _ in range(100000):
            deep = [deep]
        self.assertEqual(len(lisse.dumps(deep)), 200001)
        self.assertRaises(ValueError, lisse.loads, "[" * 100000 + "]" * 100000)

    def test_7b_forward_reference_still_refused(self):
        self.assertRaises(CoreError, lisse.prepare, ["fn", [{"name": "a", "default": "b"}, "b"], 1])
        self.assertRaises(CoreError, lisse.prepare, ["fn", [{"name": "a", "type": "a"}], 1])
        lisse.prepare(["fn", ["b", {"name": "a", "default": "b"}], 1])
        lisse.prepare(["fn", [{"name": "a", "default": ["fn", ["b"], "b"]}, "b"], 1])   # inner b is its own

    def test_8_version_must_be_the_number_1(self):
        # true is not 1. 1.0 is (stage 5: JSON and JavaScript can't tell them apart, and Lisse has one number 1)
        for v in (True, "1", 2):
            self.assertRaises(CoreError, lisse.load_program, {"lisse": v, "expr": 1})
        self.assertEqual(lisse.load_program({"lisse": 1.0, "expr": 1}), 1)


class Review2(unittest.TestCase):
    def test_1_prepare_is_linear_in_parameters(self):
        t = time.time()
        lisse.prepare(["fn", [{"name": f"p{i}", "default": 1} for i in range(8000)], 1])
        self.assertLess(time.time() - t, 1.5)
        self.assertRaises(CoreError, lisse.prepare, ["fn", [{"name": "a", "default": "b"}, "b"], 1])
        self.assertRaises(CoreError, lisse.prepare, ["fn", ["x", {"name": "a", "type": "a"}], 1])
        lisse.prepare(["fn", ["b", {"name": "a", "default": "b"}, {"name": "c", "type": ["fn", ["c"], "c"]}], 1])

    def test_2_values_keys(self):
        self.assertEqual(lisse.run(1, {1: 2})["fault"]["code"], "arg")
        self.assertEqual(evaluate("h", values={"h": 2}, host_values={"h": 1}), 2)


if __name__ == "__main__":
    unittest.main()
