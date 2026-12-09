"""Purity and authority boundaries (SPEC §13) and budgets shared across a whole computation (SPEC §14)."""

import json
import unittest

import twig
from twig import Fault, Budget
from twig.host import fixture_host
from tests.test_serialization import HOSTSPEC


def fault(src, **kw):
    try:
        twig.evaluate(src, **kw)
    except Fault as e:
        return e.code
    except twig.ParseError:
        return "parse"
    return None


class Purity(unittest.TestCase):
    def test_no_way_out_to_the_host_language(self):
        for src in ["__import__", "eval", "open", "exec", "globals", "getattr"]:
            self.assertEqual(fault(src), "unbound", src)
        for src in ['{}.__class__', '"s".__class__', '[].__len__()', '{a: 1}.items()', '"x".format()',
                    '(x => x).__code__', 'some(1).value', 'Option.__dict__', 'content.__init__']:
            self.assertIn(fault(src, host=fixture_host(HOSTSPEC)), ("no_field", "type", "parse"), src)

    def test_constructing_and_inspecting_perform_nothing(self):
        h = fixture_host(HOSTSPEC)
        src = ('let copy = (s, d) => do { r <- content.get({of: s}); <- content.new({of: d, from: r.content}) }; '
               'let p = traverse(["a", "b"], x => copy(x, x + "2")); [effects(p), describe(p), sig(content.new)]')
        twig.evaluate(src, host=h)
        self.assertEqual(h.trace, [])

    def test_the_base_host_executes_nothing(self):
        plain = twig.Host(HOSTSPEC["commands"])
        p = twig.evaluate('content.get({of: "a"})', host=plain)
        with self.assertRaises(Fault) as c:
            twig.execute(p, plain, "user")
        self.assertEqual(c.exception.code, "denied")

    def test_a_plan_carries_no_identity(self):
        """The caller is the executor's argument; nothing in a (decoded) plan can name another."""
        h = fixture_host(HOSTSPEC)
        p = twig.evaluate('(session.send @ {session: "t1"})({text: "x"})', host=h)
        enc = json.dumps(twig.encode(p))
        self.assertNotIn("user", enc)
        with self.assertRaises(Fault) as c:
            twig.execute(twig.decode(json.loads(enc), h), h, "agent")
        self.assertEqual(c.exception.code, "denied")

    def test_any_and_contracts_never_authorize(self):
        h = fixture_host(HOSTSPEC)
        p = twig.evaluate('let f = (c: Any) => c({text: "x"}); f(session.send @ {session: "t1"})', host=h)
        with self.assertRaises(Fault):
            twig.execute(p, h, "nobody")
        self.assertEqual([t["result"] for t in h.trace], ["denied"])

    def test_interface_conformance_is_explicit_metadata(self):
        h = fixture_host(HOSTSPEC)
        src = 'let f = (r: Ref<grovy:content>) => r; f(ref("x:thing", "1"))'
        self.assertEqual(fault(src, host=h), "contract")


class Budgets(unittest.TestCase):
    def test_continuations_share_the_budget(self):
        """Each continuation alone fits; together they don't: the budget never resets per continuation."""
        h = fixture_host(HOSTSPEC)
        src = 'traverse(range(20), i => content.list().map(xs => range(300).map(x => x)))'
        p = twig.evaluate(src, host=h)
        alone = Budget()
        twig.execute(twig.evaluate('content.list().map(xs => range(300).map(x => x))', host=h), h, "user", budget=alone)
        self.assertLess(alone.used, 2_000)
        with self.assertRaises(Fault) as c:
            b = Budget(fuel=10_000)
            twig.execute(p, h, "user", budget=b)
        self.assertEqual(c.exception.code, "fuel")

    def test_effects_budget(self):
        h = fixture_host(HOSTSPEC)
        p = twig.evaluate('traverse(range(10), i => push.notify({title: str(i)}))', host=h)
        with self.assertRaises(Fault) as c:
            twig.execute(p, h, "user", budget=Budget(effects=4))
        self.assertEqual(c.exception.code, "effects")
        self.assertEqual(len(h.trace), 4)

    def test_deadline(self):
        now = [0.0]
        h = fixture_host(HOSTSPEC)
        h.handlers["push.notify"] = lambda a: now.__setitem__(0, now[0] + 1.0)
        p = twig.evaluate('traverse(range(10), i => push.notify({title: str(i)}))', host=h)
        with self.assertRaises(Fault) as c:
            twig.execute(p, h, "user", budget=Budget(deadline=3.5, clock=lambda: now[0]))
        self.assertEqual(c.exception.code, "deadline")
        self.assertEqual(len(h.trace), 4)

    def test_fatal_faults_pass_attempt_in_plans(self):
        h = fixture_host(HOSTSPEC)
        p = twig.evaluate('attempt(traverse(range(10), i => push.notify({title: str(i)})))', host=h)
        with self.assertRaises(Fault) as c:
            twig.execute(p, h, "user", budget=Budget(effects=2))
        self.assertEqual(c.exception.code, "effects")

    def test_deep_plans_fault_cleanly(self):
        h = fixture_host(HOSTSPEC)
        p = twig.evaluate('range(3000).reduce(Plan.pure(0), (p, i) => p.map(_ + 1))', host=h)
        with self.assertRaises(Fault) as c:
            twig.execute(p, h, "user")
        self.assertEqual(c.exception.code, "depth")
        p = twig.evaluate('range(3000).reduce(Plan.pure(0), (p, i) => p.flat_map(x => Plan.pure(x + 1)))', host=h)
        with self.assertRaises(Fault) as c:
            twig.execute(p, h, "user")
        self.assertEqual(c.exception.code, "depth")

    def test_deeply_nested_source_is_a_parse_error(self):
        with self.assertRaises(twig.ParseError):
            twig.parse("(" * 500 + "1" + ")" * 500)
        with self.assertRaises(twig.ParseError):
            twig.parse("[" * 500 + "]" * 500)


if __name__ == "__main__":
    unittest.main()
