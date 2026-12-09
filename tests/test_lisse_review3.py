"""Regressions from the stage-2 review (each fails on 70bd0f6)."""

import time
import unittest

from lisse import Fault, evaluate, parse


def ev(src, **kw):
    return evaluate(parse(src), **kw)


def fault(src):
    try:
        ev(src)
    except Fault as f:
        return f.code
    raise AssertionError(f"no fault: {src}")


class Review3(unittest.TestCase):
    def test_1_wrapped_functions_are_functions(self):
        self.assertEqual(ev("let ap = (g: Fn<Int, Int>) => g(1); let ap2 = (g: Fn<Int, Int>) => ap(g); ap2(x => x)"),
                         1)
        self.assertEqual(ev("let ap = (g: Fn<Int, Int>) => g(1); let p = ap @ {g: x => x}; p()"), 1)
        self.assertIs(ev("let g = check(x => x, Fn([Int], Int)); conforms(g, Int)"), False)
        self.assertEqual(fault("let g = check(x => x, Fn([Int], Int)); check(g, Fn([Str], Str))(\"a\")"), "contract")
        self.assertEqual(fault("let g = check(x => x, Fn([Int], Int)); g == g"), "no_equality")

    def test_2_lazy_thunk_faults_propagate(self):
        self.assertEqual(fault("conforms(1, Lazy(() => check(1, Str)))"), "contract")
        self.assertEqual(fault("let f = (x: Int) => Int; conforms(1, Union(Lazy(() => f(\"s\")), Int))"), "contract")

    def test_3_bind_uses_checked_dependencies(self):
        f = ("let bad = g => match attempt(() => g(\"x\")) { #err(e) => true, _ => false }; "
             "let f = (g: Fn<Int, Int>, n: refine(Int, k => bad(g))) => n; ")
        self.assertEqual(ev(f + "[f(x => x, 1), (f @ {g: x => x, n: 1})(), (f @ {n: 1} @ {g: x => x})()]"),
                         [1, 1, 1])

    def test_4_deep_checks_are_not_quadratic(self):
        import tracemalloc
        src = "letrec T = Lazy(() => List(T)); conforms(d, T)"
        deep = []
        for _ in range(10000):
            deep = [deep]
        tracemalloc.start()
        try:
            self.assertIs(ev(src, values={"d": deep}), True)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 60e6)      # linear: ~27 MB; the quadratic paths took ~160 MB

    def test_5_type_helpers_iterative(self):
        deep = []
        for _ in range(100000):
            deep = [deep]
        self.assertEqual(ev("[conforms(d, Type), conforms(1, d)]", values={"d": deep}), [True, False])
        self.assertEqual(ev("type_name(reduce(range(100000), Int, (acc, i) => List(acc))) |> len"), 600003)
        self.assertIs(ev("conforms(true, reduce(range(20000), Int, (acc, i) => Union(acc, Str)))"), False)

    def test_6_recursive_unions_linear(self):
        t = time.time()
        self.assertIs(ev("letrec T = Lazy(() => Union(Int, [T, Str], [T, Int])); "
                         "conforms(reduce(range(60), 0, (acc, i) => [acc, 1]), T)"), True)
        self.assertLess(time.time() - t, 5)

    def test_7_nominal_brand_includes_representation(self):
        self.assertEqual(ev('let N = nominal("a", Int); let M = nominal("a", Str); '
                            '[conforms(N(1), M), conforms(N(1), nominal("a", Int))]'), [False, True])

    def test_8_types_holding_functions_have_no_equality(self):
        for src in ["List(refine(Int, f)) == Map(refine(Int, f))",
                    "Union(Int, refine(Int, f)) == Union(Str, refine(Int, f))", "refine(Int, f) == 3"]:
            self.assertEqual(fault("let f = x => true; " + src), "no_equality", src)
        self.assertEqual(ev("[List == List<Any>, List == Map]"), [True, False])
        # a record of types compared with == is a record: value equality stops at the first difference
        self.assertIs(ev("let f = x => true; {a: refine(Int, f)} == {b: refine(Int, f)}"), False)

    def test_9_capitalised_comparison(self):
        self.assertIs(ev("let N = 3; let M = 4; N<M"), True)
        self.assertIs(ev("let N = 3; N<4"), True)
        self.assertIs(ev("let A = 1; let B = 2; A<B && B>A"), True)
        self.assertEqual(ev("type_name(List<Int>)"), "List<Int>")

    def test_10_bind_on_wrapped_functions_checks(self):
        self.assertEqual(fault("let g = check((a, b) => a + b, Fn([Int, Str], Int)); g @ {b: 1}"), "contract")

    def test_11_nonproductive_lazy(self):
        self.assertEqual(fault("letrec T = Lazy(() => T); conforms(1, T)"), "type")
        self.assertEqual(fault("letrec T = Lazy(() => Union(T, Int)); conforms(1, T)"), "type")


if __name__ == "__main__":
    unittest.main()
