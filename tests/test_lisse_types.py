"""Lisse stage 2: types as values, contracts, nominal and refinement types, dependent contracts and partial
application (the spec's §14-§20 examples)."""

import unittest

import lisse
from lisse import Fault, evaluate, parse
from lisse.values import Tagged


def ev(src, **kw):
    return evaluate(parse(src), **kw)


def fault(src):
    try:
        ev(src)
    except Fault as f:
        return f.code
    raise AssertionError(f"no fault: {src}")


VECTOR = "let Vector = (n: Int, T: Type) => refine(List<T>, xs => len(xs) == n); "
DEST = ("let Destination = replace => if replace then {new: Int, set: Int} else {new: Int}; "
        "let transfer = (replace: Bool, source, destination: Destination(replace)) => destination; ")


class TypeValues(unittest.TestCase):
    def test_types_are_values(self):
        self.assertEqual(ev("let T = List<Int>; let R = Result<T, Str>; check(ok([1]), R)").tag, "ok")
        self.assertEqual(ev("[Int, Str] |> map(type_name)"), ["Int", "Str"])
        self.assertEqual(ev("type_name(List)"), "List<Any>")                 # a constructor = its default
        self.assertEqual(ev("check([1, 'a'], List)"), [1, "a"])

    def test_canonical_type_expressions(self):
        self.assertEqual(evaluate(["check", ["list", 1, 2], ["List", "Int"]]), [1, 2])
        self.assertEqual(evaluate(["check", {"x": 1}, {"x": "Int"}]), {"x": 1})

    def test_structural_records(self):
        self.assertIs(ev("let Point = {x: Int, y: Int}; let Position = {x: Int, y: Int}; Point == Position"), True)
        self.assertEqual(fault("check({x: 1, y: 2, z: 3}, {x: Int, y: Int})"), "contract")   # closed by default
        self.assertEqual(ev("check({x: 1, z: 3}, {x: Int, ...})"), {"x": 1, "z": 3})
        self.assertEqual(ev("check({x: 1}, {x: Int, y?: Int})"), {"x": 1})

    def test_check_returns_or_faults(self):
        self.assertEqual(ev("check(3, Int)"), 3)
        self.assertEqual(fault("check(3.5, Int)"), "contract")
        self.assertIs(ev("conforms(3.5, Int)"), False)

    def test_nominal(self):
        prog = 'let SessionId = nominal("grovy:session-id", Str); let ProjectId = nominal("grovy:project-id", Str); '
        self.assertEqual(ev(prog + '[conforms(SessionId("a"), SessionId), conforms(SessionId("a"), ProjectId), '
                                   'conforms("a", SessionId)]'), [True, False, False])
        self.assertEqual(fault(prog + "SessionId(1)"), "contract")
        self.assertEqual(ev(prog + 'unbrand(SessionId("a"))'), "a")
        self.assertIs(ev(prog + 'SessionId("a") == SessionId("a")'), True)
        self.assertIs(ev(prog + 'SessionId("a") == ProjectId("a")'), False)
        self.assertIs(ev(prog + 'SessionId("a") == "a"'), False)

    def test_refinement(self):
        self.assertEqual(ev("let Positive = refine(Int, _ > 0); [conforms(3, Positive), conforms(-3, Positive), "
                            "conforms(\"a\", Positive)]"), [True, False, False])
        self.assertIs(ev("let Port = refine(Int, x => x >= 1 && x <= 65535); conforms(80, Port)"), True)

    def test_predicate_failure_is_not_a_mismatch(self):
        self.assertEqual(fault("conforms(0, refine(Int, x => 1 / x > 0))"), "div_zero")
        self.assertEqual(fault("conforms(1, refine(Int, x => 1))"), "type")      # must give a Bool
        # a contract that fails *inside* a predicate is the predicate failing, not a mismatch
        self.assertEqual(fault("conforms(1, refine(Int, x => check(\"s\", Int) == \"s\"))"), "contract")

    def test_refinement_equality(self):
        self.assertEqual(fault("refine(Int, _ > 0) == refine(Int, _ > 0)"), "no_equality")
        self.assertEqual(fault("let A = refine(Int, _ > 0); A == A"), "no_equality")

    def test_recursive_types(self):
        tree = "letrec Tree = T => Union({leaf: T}, {children: List<Lazy(() => Tree(T))>}); "
        self.assertIs(ev(tree + "conforms({children: [{leaf: 1}, {children: [{leaf: 2}]}]}, Tree(Int))"), True)
        self.assertIs(ev(tree + "conforms({children: [{leaf: \"a\"}]}, Tree(Int))"), False)

    def test_recursive_type_over_deep_data(self):
        tree = "letrec Tree = T => Union({leaf: T}, {children: List<Lazy(() => Tree(T))>}); "
        deep = {"leaf": 1}
        for _ in range(3000):
            deep = {"children": [deep]}
        self.assertIs(evaluate(parse(tree + "conforms(d, Tree(Int))"), values={"d": deep}), True)

    def test_deep_plain_data(self):
        deep = 1
        for _ in range(50000):
            deep = [deep]
        self.assertIs(evaluate(parse("conforms(d, List)"), values={"d": deep}), True)


class DependentContracts(unittest.TestCase):
    def test_vector(self):
        self.assertEqual(ev(VECTOR + "[conforms([1, 2, 3], Vector(3, Int)), conforms([1, 2], Vector(3, Int)), "
                                     "conforms([1, 2, \"a\"], Vector(3, Int))]"), [True, False, False])

    def test_parameterised_refinements(self):
        self.assertIs(ev("let NonEmpty = T => refine(List<T>, xs => len(xs) > 0); conforms([], NonEmpty(Int))"),
                      False)
        self.assertIs(ev("let BoundedInt = (min, max) => refine(Int, x => x >= min && x <= max); "
                         "conforms(11, BoundedInt(1, 10))"), False)

    def test_argument_contract_depends_on_an_argument(self):
        f = VECTOR + "let first_n = (n: Int, xs: Vector(n, Int)) => xs; "
        self.assertEqual(ev(f + "first_n(2, [1, 2])"), [1, 2])
        self.assertEqual(fault(f + "first_n(2, [1])"), "contract")

    def test_return_contract_depends_on_inputs(self):
        rep = VECTOR + "let replicate = (T: Type, n: Int, x: T): Vector(n, T) => range(n) |> map(_ => x); "
        self.assertEqual(ev(rep + "replicate(Int, 3, 7)"), [7, 7, 7])
        self.assertEqual(fault(rep + "replicate(Int, 2, \"a\")"), "contract")
        bad = VECTOR + "let replicate = (T: Type, n: Int, x: T): Vector(n, T) => [x]; "
        self.assertEqual(fault(bad + "replicate(Int, 2, 7)"), "contract")

    def test_dependent_partial_application(self):
        sig = ev(DEST + "sig(transfer @ {replace: false})")
        self.assertEqual([p["name"] for p in sig["params"]], ["source", "destination"])
        self.assertEqual(lisse.stdlib.LIB["type_name"].impl(sig["params"][1]["type"]), "{new: Int}")
        unresolved = ev(DEST + "sig(transfer)")["params"][2]["type"]
        self.assertEqual((unresolved.tag, unresolved.value), ("unresolved", {"needs": ["replace"]}))

    def test_partial_application_checks_when_dependencies_arrive(self):
        self.assertEqual(ev(DEST + "(transfer @ {replace: false})(1, {new: 3})"), {"new": 3})
        self.assertEqual(fault(DEST + "(transfer @ {replace: false})(1, {new: 3, set: 4})"), "contract")
        self.assertEqual(fault(DEST + "transfer @ {destination: {new: 1}} @ {replace: true}"), "contract")
        ev(DEST + "transfer @ {destination: {new: 1}}")                # incomplete: not rejected
        self.assertEqual(fault("let f = (x: Int, y) => x; f @ {x: \"s\"}"), "contract")


class HigherOrder(unittest.TestCase):
    def test_function_contracts_wrap(self):
        self.assertEqual(fault("let ap = (g: Fn<Int, Int>) => g(\"s\"); ap(x => x)"), "contract")
        self.assertEqual(fault("let ap = (g: Fn<Int, Int>) => g(1); ap(x => \"s\")"), "contract")
        self.assertEqual(ev("let ap = (g: (Int, Int) -> Int) => g(1, 2); ap((a, b) => a + b)"), 3)
        self.assertEqual(fault("let ap = (g: (Int, Int) -> Int) => 0; ap(x => x)"), "contract")   # arity

    def test_wrapped_functions_can_be_bound(self):
        self.assertEqual(ev("let w = check((a, b) => a - b, Fn([Int, Int], Int)); (w @ {b: 1})(5)"), 4)

    def test_sig(self):
        s = ev("sig((x: Int, n: Int = 1): Int => x * n)")
        self.assertEqual([(p["name"], p["required"]) for p in s["params"]], [("x", True), ("n", False)])


class Surface(unittest.TestCase):
    def test_if_then_else_and_letrec(self):
        self.assertEqual(ev("letrec factorial = n => if n == 0 then 1 else n * factorial(n - 1); factorial(5)"), 120)
        self.assertEqual(ev("letrec even = n => if n == 0 then true else odd(n - 1) "
                            "and odd = n => if n == 0 then false else even(n - 1); [even(10), odd(7)]"), [True, True])

    def test_comparison_still_parses(self):
        self.assertIs(ev("let a = 1; let b = 2; a < b"), True)
        self.assertIs(ev("let A = 1; let b = 2; A < b"), True)            # spaced: a comparison

    def test_record_type_sugar_in_expressions(self):
        self.assertEqual(ev("type_name({a: Int, b?: Str, ...})"), "{a: Int, b?: Str, ...}")


if __name__ == "__main__":
    unittest.main()
