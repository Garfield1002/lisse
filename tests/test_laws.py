"""The laws of SPEC §16 as seeded property tests. Observation: the encoded result (or the fault code); for plans,
the result and the trace of (cmd, args, response) against a deterministic host."""

import random
import unittest

import twig
from twig import Fault, encode, dumps, Budget
from twig.host import MockHost

SEED, N = 20261209, 60


def observe(src, env, host=None):
    try:
        v = twig.evaluate(src, env=env, host=host)
        if isinstance(v, twig.values.Plan):
            h = deterministic_host()
            try:
                r = ("ok", dumps(encode(twig.execute(v, h, "user"))))
            except Fault as e:
                r = ("fault", e.code)
            return ("plan", r, dumps([[t["cmd"], encode(t["args"]), encode(t["result"])] for t in h.trace]))
        return ("ok", dumps(encode(v)))
    except Fault as e:
        return ("fault", e.code)


def deterministic_host():
    """Answers each `k.get {n}` with a value derived from n; `k.fail` fails. Deterministic, so traces compare."""
    return MockHost({
        "k.get": {"input": "{n: Int}", "run": lambda a: a["n"] * 3 + 1},
        "k.fail": {"input": "{n: Int}", "run": lambda a: (_ for _ in ()).throw(Fault("failed", "no"))},
    }, {"user": ["*"]})


HOST = deterministic_host()

# values of each context (as source), and functions a -> m b over integers
VALUES = {
    "Option": ["some(0)", "some(5)", "none", "some(-3)"],
    "Result": ["ok(1)", "err(\"a\")", "ok(7)", "err(\"b\")"],
    "Known": ["known(2)", "unknown(\"r\")", "known(9)"],
    "List": ["[]", "[1]", "[1, 2, 3]", "[4, 4]"],
    "Plan": ["Plan.pure(1)", "k.get({n: 2})", "k.get({n: 1}).map(_ * 2)",
             "do { x <- k.get({n: 1}); <- k.get({n: x}) }", "k.fail({n: 0})", "product(k.get({n: 4}), k.get({n: 5})).map(_.0)"],
}
KLEISLI = {
    "Option": ["x => x > 2 ? some(x * 2) : none", "x => some(x + 1)", "x => none"],
    "Result": ["x => x > 2 ? ok(x - 1) : err(\"small\")", "x => ok(x * x)", "x => err(\"e\" + str(x))"],
    "Known": ["x => x % 2 == 0 ? known(x / 2) : unknown(\"odd\")", "x => known(x + 10)"],
    "List": ["x => [x, x + 1]", "x => []", "x => range(x % 3)"],
    "Plan": ["x => k.get({n: x % 5})", "x => Plan.pure(x + 1)", "x => x > 3 ? k.fail({n: x}) : k.get({n: x})",
             "x => product(k.get({n: 1}), Plan.pure(x)).map(_.1)"],
}
PURE_FNS = ["x => x + 1", "x => x * 2", "x => [x]", "x => {v: x}", "x => x - 7"]


class Laws(unittest.TestCase):
    def check(self, lhs, rhs, env):
        a, b = observe(lhs, env, HOST), observe(rhs, env, HOST)
        self.assertEqual(a, b, f"\n  {lhs}\n  {rhs}\n  env {env}")

    def cases(self):
        rnd = random.Random(SEED)
        for _ in range(N):
            for ctx in VALUES:
                yield ctx, rnd

    def test_functor(self):
        for ctx, rnd in self.cases():
            m = rnd.choice(VALUES[ctx])
            f, g = rnd.choice(PURE_FNS), rnd.choice(PURE_FNS[:2] + PURE_FNS[4:])
            env = {}
            self.check(f"map({m}, x => x)", m, env)
            self.check(f"map(map({m}, {g}), {f})", f"map({m}, x => ({f})(({g})(x)))", env)

    def test_monad(self):
        for ctx, rnd in self.cases():
            m = rnd.choice(VALUES[ctx])
            f, g = rnd.choice(KLEISLI[ctx]), rnd.choice(KLEISLI[ctx])
            x = rnd.randint(-2, 6)
            self.check(f"flat_map({ctx}.pure({x}), {f})", f"({f})({x})", {})                      # left identity
            self.check(f"flat_map({m}, {ctx}.pure)", m, {})                                         # right identity
            self.check(f"flat_map(flat_map({m}, {f}), {g})",                                        # associativity
                       f"flat_map({m}, x => flat_map(({f})(x), {g}))", {})

    def test_do_desugars(self):
        for ctx, rnd in self.cases():
            m = rnd.choice(VALUES[ctx])
            f = rnd.choice(KLEISLI[ctx])
            self.check(f"do {{ x <- {m}; <- ({f})(x) }}", f"flat_map({m}, {f})", {})
            self.check(f"do {{ x <- {m}; x + 1 }}", f"flat_map({m}, x => {ctx}.pure(x + 1))", {})
            self.check(f"do {{ x <- {m}; x + 1 }}", f"map({m}, x => x + 1)", {})

    def test_applicative(self):
        for ctx, rnd in self.cases():
            a, b, c = (rnd.choice(VALUES[ctx]) for _ in range(3))
            x, y = rnd.randint(0, 5), rnd.randint(0, 5)
            self.check(f"product({ctx}.pure({x}), {ctx}.pure({y}))", f"{ctx}.pure([{x}, {y}])", {})
            self.check(f"map(product(product({a}, {b}), {c}), ([[x, y], z]) => [x, [y, z]])",
                       f"product({a}, product({b}, {c}))", {})
            # the applicative agrees with the monad
            self.check(f"product({a}, {b})", f"flat_map({a}, x => map({b}, y => [x, y]))", {})
            # sequence agrees with its derived definition (a fold of product)
            self.check(f"sequence([{a}, {b}, {c}])",
                       f"map(product({a}, product({b}, product({c}, {ctx}.pure([])))), "
                       f"([x, [y, [z, n]]]) => [x, y, z])", {})

    def test_partial_application(self):
        fns = ["(a, b, c) => [a, b, c]", "(a, b = 2, c) => a * 100 + b * 10 + c", "(a: Int, b, c: Int) => a - b - c"]
        rnd = random.Random(SEED)
        for _ in range(N):
            f = rnd.choice(fns)
            names = ["a", "b", "c"]
            rnd.shuffle(names)
            k = rnd.randint(0, 3)
            a = {n: rnd.randint(0, 9) for n in names[:k]}
            b = {n: rnd.randint(0, 9) for n in names[k:k + rnd.randint(0, 3 - k)]}
            rest = [rnd.randint(0, 9) for n in ["a", "b", "c"] if n not in a and n not in b]
            ra, rb = rec(a), rec(b)
            ab = rec({**a, **b})
            args = ", ".join(map(str, rest))
            env = {}
            self.check(f"(({f}) @ {{}})({', '.join(map(str, [1, 2, 3]))})", f"({f})(1, 2, 3)", env)
            self.check(f"((({f}) @ {ra}) @ {rb})({args})", f"(({f}) @ {ab})({args})", env)
            self.check(f"((({f}) @ {ra}) @ {rb})({args})", f"((({f}) @ {rb}) @ {ra})({args})", env)
            self.check(f"encode((({f}) @ {ra}) @ {rb})", f"encode(({f}) @ {ab})", env)

    def test_gradual_guarantee(self):
        """Removing annotations never changes a non-faulting result."""
        pairs = [("(x: Int, y: Int): Int => x * y", "(x, y) => x * y"),
                 ("(o: Option<Int>) => o ?? 0", "o => o ?? 0"),
                 ("(g: Fn<Int, Int>, x: Int) => g(x)", "(g, x) => g(x)"),
                 ("(r: {a: Num, ...}): Num => r.a", "r => r.a")]
        inputs = ["1, 2", "some(3)", "x => x + 1, 4", "{a: 1.5, b: 2}", "\"s\", 2", "none", "{a: 1}"]
        for typed, plain in pairs:
            for i in inputs:
                a, b = observe(f"({typed})({i})", {}), observe(f"({plain})({i})", {})
                if a[0] == "ok":
                    self.assertEqual(a, b, f"{typed} vs {plain} on {i}")


def rec(d):
    return "{" + ", ".join(f"{k}: {v}" for k, v in d.items()) + "}"


if __name__ == "__main__":
    unittest.main()
