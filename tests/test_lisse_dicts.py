"""Lisse stage 3: computational dictionaries are ordinary values; derived operations; do and sequence over a user's
dictionary; functor/applicative/monad laws over the standard dictionaries and user ones."""

import unittest

from lisse import Fault, evaluate, parse


def ev(src, **kw):
    return evaluate(parse(src), **kw)


STATE = ("let State = {pure: x => s => [x, s], flat_map: (m, f) => s => match m(s) { [x, t] => f(x)(t) }}; "
         "let get_s = s => [s, s]; let put = n => _ => [null, n]; let modify = f => s => [null, f(s)]; ")

# A law-checking function written in Lisse: every law for one computation m, as a list of Bools.
LAWS = """
let laws = (C, eq, m, a, f, g) => [
  eq(map(m, x => x, C), m),
  eq(map(m, x => (x + 1) * 3, C), map(map(m, x => x + 1, C), x => x * 3, C)),
  eq(flat_map(pure(C, a), f, C), f(a)),
  eq(flat_map(m, x => pure(C, x), C), m),
  eq(flat_map(flat_map(m, f, C), g, C), flat_map(m, x => flat_map(f(x), g, C), C)),
  eq(apply(pure(C, x => x * 2), m, C), map(m, x => x * 2, C)),
  eq(product(m, f(a), C), flat_map(m, x => map(f(a), y => [x, y], C), C)),
];
"""

CASES = {
    "Option": ("Option", "(p, q) => p == q", ["some(1)", "some(7)", "none"], "x => if x > 3 then none else some(x * 2)",
               "x => some(x - 1)"),
    "Result": ("Result", "(p, q) => p == q", ["ok(1)", "ok(9)", 'err("e")'],
               'x => if x > 3 then err("big") else ok(x + 1)', "x => ok(x * 5)"),
    "Known": ("Known", "(p, q) => p == q", ["known(2)", 'unknown("why")'], 'x => if x > 3 then unknown("n") else known(x)',
              "x => known(x + 10)"),
    "List": ("List", "(p, q) => p == q", ["[1, 2]", "[]", "[5]"], "x => [x, x * 10]", "x => if x > 5 then [] else [x + 1]"),
    "State": ("State", "(p, q) => [0, 1, 5] |> map(s => p(s) == q(s)) |> reduce(true, (a, b) => a && b)",
              ["get_s", "s => [s * 2, s + 1]", "State.pure(4)"], "x => s => [x + s, s * 2]", "x => s => [x, s - x]"),
    # a user dictionary with only pure and flat_map: map, product and apply are derived by the prelude
    "MinimalOption": ("Mini", "(p, q) => p == q", ["some(1)", "none"], "x => if x > 3 then none else some(x * 2)",
                      "x => some(x - 1)"),
}


class Laws(unittest.TestCase):
    def test_laws(self):
        for name, (ctx, eq, ms, f, g) in CASES.items():
            for m in ms:
                for a in (1, 4):
                    src = (STATE + "let Mini = {pure: some, flat_map: Option.flat_map}; " + LAWS +
                           f"laws({ctx}, {eq}, {m}, {a}, {f}, {g})")
                    with self.subTest(dictionary=name, m=m, a=a):
                        self.assertEqual(ev(src), [True] * 7)


class UserDictionaries(unittest.TestCase):
    def test_state_in_do(self):
        self.assertEqual(ev(STATE + "let counter = do State { n <- get_s; _ <- put(n + 1); n * 10 }; counter(5)"),
                         [50, 6])

    def test_state_in_sequence_and_traverse(self):
        self.assertEqual(ev(STATE + "sequence([get_s, put(3), get_s], State)(1)"), [[1, None, 3], 3])
        self.assertEqual(ev(STATE + "traverse([1, 2], x => (s => [x + s, s + 1]), State)(10)"), [[11, 13], 12])
        self.assertEqual(ev(STATE + "sequence([], State)(7)"), [[], 7])

    def test_derived_operations(self):
        self.assertEqual(ev(STATE + "map(get_s, x => x + 1, State)(4)"), [5, 4])
        self.assertEqual(ev(STATE + "apply(State.pure(x => x * 2), State.pure(21), State)(0)"), [42, 0])
        self.assertEqual(ev(STATE + "product(get_s, modify(s => s + 1), State)(3)"), [[3, None], 4])
        self.assertEqual(ev("operation(Option, \"map\")(some(1), x => x + 1)").value, 2)
        with self.assertRaises(Fault) as cm:
            ev("map(1, x => x, {pure: x => x})")
        self.assertEqual(cm.exception.code, "context")

    def test_counter_example(self):
        prog = STATE + """
            let tick = do State { n <- get_s; _ <- put(n + 1); n };
            let label = name => do State { i <- tick; name + "#" + str(i) };
            traverse(["a", "b", "c"], label, State)(0)
        """
        self.assertEqual(ev(prog), [["a#0", "b#1", "c#2"], 3])

    def test_user_dictionary_shadowing_library_names(self):
        # the prelude's functions are closed over the library: a user's `map` or `pure` doesn't leak into them
        self.assertEqual(ev(STATE + "let map = 0; let pure = 0; sequence([get_s], State)(2)"), [[2], 2])

    def test_prelude_helpers(self):
        self.assertIs(ev("[flatten_m(some(some(1))), flatten_m([[1], [2, 3]]), lift2((a, b) => a + b, some(1), "
                         "some(2)), fold_m([1, 2, 3], 0, (a, x) => if x > 5 then none else some(a + x), Option)] "
                         "== [some(1), [1, 2, 3], some(3), some(6)]"), True)
        self.assertEqual(ev(STATE + "fold_m([1, 2], 0, (a, x) => s => [a + x * s, s + 1], State)(10)"), [32, 12])


class EmptyTraverse(unittest.TestCase):
    """traverse and sequence over an empty list without a dictionary give a Pure: pure([]) in a context not known
    yet, resolved by whatever dictionary it meets (spec/dictionaries.md §2)."""

    def test_resolved_by_the_dictionary_it_meets(self):
        self.assertIs(ev("[Option.map(traverse([], x => some(x)), len), List.flat_map(sequence([]), x => [x, x]), "
                         "Result.product(sequence([]), ok(1)), Known.flat_map(sequence([]), xs => known(xs))] == "
                         "[some(0), [[], []], ok([[], 1]), known([])]"), True)
        self.assertEqual(ev(STATE + "map(sequence([]), len, State)(7)"), [0, 7])
        self.assertEqual(ev(STATE + "sequence([get_s, traverse([], x => x)], State)(7)"), [[7, []], 7])
        # a function's result too (a continuation that ends in an empty traverse)
        self.assertEqual(ev("Option.flat_map(some(1), _ => sequence([]))").value, [])
        self.assertEqual(ev("List.flat_map([1, 2], _ => sequence([]))"), [[], []])

    def test_generic_operations_follow_the_laws(self):
        # with no context anywhere: map(pure x, f) = pure(f x), flat_map(pure x, f) = f x, product = pure pair
        self.assertIs(ev("[flat_map(map(sequence([]), len), n => some(n + 1)), "
                         "flat_map(product(sequence([]), sequence([])), p => [p]), "
                         "flat_map(apply(map(sequence([]), _ => x => x + 1), map(sequence([]), len)), n => ok(n)), "
                         "sequence([sequence([]), some(2)]), product(some(1), traverse([], f => f))] == "
                         "[some(1), [[[], []]], ok(1), some([[], 2]), some([1, []])]"), True)
        # in every standard dictionary, resolving commutes with the operations (the law tests' shape)
        for ctx, f in (("Option", "x => some(len(x))"), ("Result", "x => ok(len(x))"), ("List", "x => [len(x), 1]"),
                       ("Known", "x => known(len(x))")):
            with self.subTest(ctx=ctx):
                self.assertEqual(ev(f"[flat_map(sequence([]), {f}, {ctx}) == ({f})([]), "
                                    f"map(sequence([]), len, {ctx}) == pure({ctx}, 0), "
                                    f"sequence([], {ctx}) == pure({ctx}, [])]"), [True] * 3)

    def test_do_blocks(self):
        self.assertEqual(ev("do Option { xs <- traverse([], x => some(x)); y <- some(2); [xs, y] }").value, [[], 2])
        self.assertEqual(ev("do { y <- some(2); xs <- traverse([], x => some(x)); <- sequence([]) }").value, [])
        self.assertEqual(ev("do List { x <- [1, 2]; <- sequence([]) }"), [[], []])
        with self.assertRaises(Fault) as cm:          # the first binding fixes the block's context: a Pure has none
            ev("do { xs <- traverse([], x => some(x)); some(1) }")
        self.assertEqual(cm.exception.code, "context")
        self.assertIn("do Extension", cm.exception.message)

    def test_not_silent(self):
        # a Pure is not a list, a tag or any other computation: data uses of it fail, they don't guess
        self.assertEqual(ev("match sequence([]) { [] => 1, _ => 2 }"), 2)
        for src, code in (("sequence([]) + [1]", "type"), ("check(sequence([]), Option<List<Int>>)", "contract"),
                          ("len(traverse([], x => x))", "type")):
            with self.subTest(src=src):
                with self.assertRaises(Fault) as cm:
                    ev(src)
                self.assertEqual(cm.exception.code, code)
        # a user's dictionary called directly receives it unresolved (pass the dictionary to traverse instead)
        with self.assertRaises(Fault):
            ev(STATE + "(do State { xs <- sequence([]); xs })(7)")
        self.assertEqual(ev(STATE + "(do State { xs <- sequence([], State); xs })(7)"), [[], 7])

    def test_equality(self):
        self.assertEqual(ev("[sequence([]) == sequence([]), sequence([]) == sequence([sequence([])])]"), [True, False])


class Regressions(unittest.TestCase):
    def test_null_default_is_a_default(self):
        # the surface tree used None both for "no default" and for a `null` default (fails on 7399f85)
        self.assertEqual(ev("let f = (a, b = null) => b; [f(1), f(1, 2)]"), [None, 2])


if __name__ == "__main__":
    unittest.main()
