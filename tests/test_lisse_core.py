"""Lisse stage 1: the canonical core, evaluated directly (no parser), and surface programs desugared to it."""

import json
import time
import unittest

import lisse
from lisse import Fault, CoreError, evaluate, parse
from lisse.values import Tagged, NONE


def ev(ast, **kw):
    return evaluate(ast, **kw)


def fault(ast, **kw):
    try:
        evaluate(ast, **kw)
    except Fault as f:
        return f.code
    raise AssertionError(f"no fault for {ast}")


class CanonicalJson(unittest.TestCase):
    def test_scalars_self_evaluate(self):
        for v in (1, 2.5, True, False, None):
            self.assertEqual(ev(v), v)
        self.assertIsInstance(ev(1.0), int)          # one representation per number

    def test_strings_are_identifiers(self):
        self.assertEqual(fault("x"), "unbound")
        self.assertEqual(ev("x", values={"x": 3}), 3)

    def test_records_evaluate_their_values(self):
        r = ev(["let", {"x": 10}, {"value": "x", "double": ["mul", "x", 2], "name": ["quote", "x"]}])
        self.assertEqual(r, {"value": 10, "double": 20, "name": "x"})
        self.assertEqual(ev({}), {})

    def test_record_values_evaluate_in_key_order(self):
        # "a" < "b" by code point: a's fault is the one seen, whatever the JSON order
        ast = lisse.loads('{"b": ["div", 1, 0], "a": ["get", {}, ["quote", "k"]]}')
        self.assertEqual(fault(ast), "no_field")

    def test_quote(self):
        self.assertEqual(ev(["quote", "hello"]), "hello")
        self.assertEqual(ev(["quote", {"name": "Grovy", "version": 2}]), {"name": "Grovy", "version": 2})
        self.assertEqual(ev(["quote", ["add", 1, 2]]), ["add", 1, 2])
        self.assertEqual(ev(["quote", {"x": "y"}]), {"x": "y"})       # values not evaluated

    def test_empty_list(self):
        self.assertEqual(ev(["list"]), [])
        self.assertEqual(ev(["quote", []]), [])
        self.assertEqual(fault([]), "bad_core")

    def test_application(self):
        self.assertEqual(ev([["fn", ["x"], ["mul", "x", 2]], 21]), 42)
        make_adder = ["fn", ["n"], ["fn", ["x"], ["add", "x", "n"]]]
        self.assertEqual(ev(["let", {"make_adder": make_adder}, [["make_adder", 5], 10]]), 15)

    def test_arguments_left_to_right(self):
        self.assertEqual(fault(["add", ["div", 1, 0], ["get", {}, ["quote", "k"]]]), "div_zero")

    def test_no_currying(self):
        self.assertEqual(fault([["fn", ["a", "b"], "a"], 1]), "arity")

    def test_validation(self):
        for bad in (["let", {"if": 1}, 1], ["fn", ["quote"], 1], ["fn", ["x", "x"], 1], ["if", 1, 2],
                    ["let", {"lisse:add": 1}, 1], ["match", 1], ["fn", [{"name": "x", "kind": 1}], 1],
                    ["match", 1, [["list", "a", "a"], 1]], float("inf")):
            with self.subTest(bad=bad):
                self.assertRaises(CoreError, lisse.prepare, bad)
        self.assertRaises(ValueError, lisse.loads, '{"a": 1, "a": 2}')     # duplicate keys
        self.assertRaises(ValueError, lisse.loads, '[NaN]')

    def test_program_envelope(self):
        e = lisse.load_program({"lisse": 1, "expr": ["add", 1, 2]})
        self.assertEqual(lisse.machine().run(e), 3)
        self.assertRaises(CoreError, lisse.load_program, {"lisse": 99, "expr": 1})


class Bindings(unittest.TestCase):
    def test_let_binds_after_evaluation(self):
        self.assertEqual(ev(["let", {"x": 10}, ["let", {"x": ["add", "x", 1]}, "x"]]), 11)
        self.assertEqual(fault(["let", {"f": ["fn", ["n"], ["f", "n"]]}, ["f", 1]]), "unbound")

    def test_let_group_is_parallel(self):
        self.assertEqual(ev(["let", {"x": 1}, ["let", {"x": 2, "y": "x"}, "y"]]), 1)

    def test_letrec(self):
        fact = ["letrec", {"factorial": ["fn", ["n"], ["if", ["eq", "n", 0], 1,
                                                       ["mul", "n", ["factorial", ["sub", "n", 1]]]]]},
                ["factorial", 5]]
        self.assertEqual(ev(fact), 120)

    def test_mutual_recursion(self):
        ast = ["letrec", {"even": ["fn", ["n"], ["if", ["eq", "n", 0], True, ["odd", ["sub", "n", 1]]]],
                          "odd": ["fn", ["n"], ["if", ["eq", "n", 0], False, ["even", ["sub", "n", 1]]]]},
               ["list", ["even", 10], ["odd", 7]]]
        self.assertEqual(ev(ast), [True, True])

    def test_uninitialized(self):
        self.assertEqual(fault(["letrec", {"a": "b", "b": 1}, "a"]), "uninitialized")
        self.assertEqual(ev(["letrec", {"a": 1, "b": "a"}, "b"]), 1)      # key order: a is ready for b
        self.assertEqual(fault(["letrec", {"x": ["add", "x", 1]}, "x"]), "uninitialized")

    def test_deep_recursion_does_not_use_the_host_stack(self):
        f = ["letrec", {"f": ["fn", ["n"], ["if", ["eq", "n", 0], 0, ["add", 1, ["f", ["sub", "n", 1]]]]]},
             ["f", 100000]]
        self.assertEqual(ev(f), 100000)

    def test_tail_calls_run_in_constant_space(self):
        loop = ["letrec", {"go": ["fn", ["n"], ["if", ["eq", "n", 0], ["quote", "done"], ["go", ["sub", "n", 1]]]]},
                ["go", 300000]]
        self.assertEqual(ev(loop), "done")

    def test_deep_ast(self):
        e = "x"
        for _ in range(19999):
            e = ["let", {"x": ["add", 1, "x"]}, e]
        e = ["let", {"x": 0}, e]
        self.assertEqual(ev(e), 19999)
        self.assertEqual(lisse.free_vars(e), {"add"})

    def test_deep_data_equality(self):
        a, b = 1, 1
        for _ in range(50000):
            a, b = [a], [b]
        self.assertIs(ev(["eq", "a", "b"], values={"a": a, "b": b}), True)


class Control(unittest.TestCase):
    def test_if_needs_a_bool(self):
        self.assertEqual(fault(["if", ["list"], 1, 0]), "type")
        self.assertEqual(fault(["if", None, 1, 0]), "type")

    def test_match(self):
        m = lambda v, *arms: ev(["match", v] + list(arms))   # noqa: E731
        self.assertEqual(m(["some", 3], [["tag", "none"], 0], [["tag", "some", "x"], ["add", "x", 1]]), 4)
        self.assertEqual(m(["list", 1, 2], [["list", "a"], 0], [["list", "a", "b"], ["add", "a", "b"]]), 3)
        self.assertEqual(m({"a": 1, "b": 2}, [{"a": "x"}, "x"]), 1)                  # at least those fields
        self.assertEqual(m(["quote", "hi"], [["quote", "ho"], 0], [["quote", "hi"], 1]), 1)
        self.assertEqual(m(2, [1, ["quote", "one"]], [2, ["quote", "two"]]), "two")
        w = m(["some", 1], [["as", "w", ["tag", "some", "_"]], "w"])
        self.assertEqual((w.tag, w.value), ("some", 1))
        self.assertEqual(fault(["match", 3, [4, 0]]), "no_match")

    def test_literal_pattern_never_faults_on_functions(self):
        self.assertEqual(ev(["match", ["fn", [], 1], [1, 0], [["quote", [1]], 0], ["_", 2]]), 2)

    def test_attempt(self):
        self.assertEqual(ev(["attempt", ["fn", [], ["div", 1, 0]]]).value["code"], "div_zero")
        self.assertEqual(ev(["attempt", ["fn", [], 5]]).value, 5)

    def test_attempt_inside_deep_recursion(self):
        f = ["letrec", {"f": ["fn", ["n"], ["if", ["eq", "n", 0], ["div", 1, 0], ["add", 1, ["f", ["sub", "n", 1]]]]]},
             ["attempt", ["fn", [], ["f", 50000]]]]
        self.assertEqual(ev(f).tag, "err")

    def test_cancellation_is_not_catchable(self):
        def poll():
            raise Fault("cancelled", "stop")
        loop = ["letrec", {"go": ["fn", [], ["go"]]}, ["attempt", "go"]]
        with self.assertRaises(Fault) as cm:
            evaluate(loop, poll=poll)
        self.assertEqual(cm.exception.code, "cancelled")


class Functions(unittest.TestCase):
    def test_defaults_see_earlier_parameters(self):
        f = ["fn", ["x", {"name": "n", "default": ["add", "x", 1]}], ["mul", "x", "n"]]
        self.assertEqual(ev([f, 3]), 12)
        self.assertEqual(ev([f, 3, 2]), 6)

    def test_forward_dependencies_are_rejected(self):
        self.assertRaises(CoreError, lisse.prepare, ["fn", [{"name": "a", "default": "b"}, "b"], 1])
        self.assertRaises(CoreError, lisse.prepare, ["fn", [{"name": "a", "default": "a"}], 1])
        lisse.prepare(["fn", [{"name": "a", "default": ["fn", ["a"], "a"]}], 1])     # a bound inside: fine

    def test_bind(self):
        add = ["fn", ["a", "b"], ["sub", "a", "b"]]
        self.assertEqual(ev([["bind", add, {"a": 10}], 3]), 7)
        self.assertEqual(ev([["bind", add, {"b": 10}], 3]), -7)
        self.assertEqual(fault(["bind", ["bind", add, {"a": 1}], {"a": 2}]), "rebind")
        self.assertEqual(fault(["bind", add, {"c": 1}]), "arg")
        self.assertEqual(ev([["bind", ["bind", add, {"a": 1}], {"b": 2}]]), -1)
        self.assertEqual(ev([["bind", "sub", {"b": 1}], 5]), 4)                # natives too

    def test_dot_call_is_field_then_call(self):
        self.assertEqual(ev(parse("let r = {f: x => x + 1}; r.f(1)")), 2)
        self.assertEqual(fault(parse("{map: 1}.map(x => x)")), "type")       # a field, never the library's map
        self.assertEqual(fault(parse("[3, 1].sort()")), "type")               # no library methods
        self.assertEqual(ev(parse("[3, 1] |> sort")), [1, 3])

    def test_pipe_inserts_the_first_argument(self):
        self.assertEqual(ev(parse("let g = (a, b) => a - b; 10 |> g(3)")), 7)
        self.assertEqual(ev(parse("[1, 2, 3] |> filter(_ > 1) |> map(_ * 10)")), [20, 30])
        self.assertEqual(ev(parse("5 |> (x => x + 1)")), 6)


SURFACE = [
    ("let x = 10; let x = x + 1; x", 11),
    ("let calculate = (let helper = x => x * 2; x => helper(x) + 1); calculate(20)", 41),
    ("let add = (a, b) => a + b; let increment = add @ {a: 1}; increment(10)", 11),
    ("[1, 2, 3] |> map(_ * 2)", [2, 4, 6]),
    ("let x = 10; [1] |> map(_ + x)", [11]),
    ("let add = (a, b) => a - b; 1 + add(5, 3)", 3),         # a local `add` doesn't capture `+`
    ("let get = 0; {a: 1}.a + get", 1),                       # nor does a local `get` capture `.a`
    ("do { x <- some(5); y <- some(2); x + y }", "some(7)"),
    ("do { x <- some(5); some(x) }", "some(some(5))"),
    ("do { x <- some(5); <- some(x) }", "some(5)"),
    ("do Option { 42 }", "some(42)"),
    ("do Option { some(42) }", "some(some(42))"),
    ("do { _ <- some(1); 42 }", "some(42)"),
    ("let r = {a: {b: 5}}; r?.a?.b ?? 0", 5),
    ("true || 1 / 0", True),
    ("let {a, b} = {a: 1, b: 2}; a + b", 3),
    ("(([x, y]) => x * y)([6, 7])", 42),
    ("match [1, 2] { [a, b] => a + b }", 3),
    ("compose(x => x + 1, x => x * 2)(5)", 11),        # a library closure over its own (private) scope
]


def show(v):
    if isinstance(v, Tagged):
        return v.tag + ("" if not v.has_value else f"({show(v.value)})")
    return v


class SurfaceAgreesWithCanonical(unittest.TestCase):
    def test_surface_programs(self):
        for src, want in SURFACE:
            with self.subTest(src=src):
                ast = parse(src)
                lisse.prepare(json.loads(json.dumps(ast)))                 # the canonical AST is plain JSON
                self.assertEqual(show(evaluate(ast)), want)
                self.assertEqual(show(evaluate(json.loads(json.dumps(ast)))), want)   # round-trip unchanged

    def test_desugared_names_are_hygienic(self):
        ast = parse("let x = 1; [2] |> map(_ + x)")
        text = json.dumps(ast)
        self.assertNotIn('"_"', text)
        self.assertIn('"%x', text)

    def test_reserved_names(self):
        for src in ("let quote = 1; quote", "let fn = 1; fn", "(match) => 1"):
            with self.subTest(src=src):
                with self.assertRaises(Exception):
                    parse(src)

    def test_short_circuit_keeps_strict_booleans(self):
        self.assertEqual(fault(parse("1 && true")), "type")
        self.assertEqual(fault(parse("true && 1")), "type")
        self.assertIs(evaluate(parse("false && 1")), False)


class Speed(unittest.TestCase):
    def test_loop_is_not_pathological(self):
        loop = ["letrec", {"go": ["fn", ["n", "a"], ["if", ["eq", "n", 0], "a", ["go", ["sub", "n", 1], ["add", "a", 1]]]]},
                ["go", 100000, 0]]
        t = time.time()
        self.assertEqual(ev(loop), 100000)
        self.assertLess(time.time() - t, 10)


if __name__ == "__main__":
    unittest.main()
