"""Stage 5: runtime value encoding (spec/values.md)."""

import json
import unittest

import lisse
from lisse import Fault, MockHost, Runtime
from lisse.values import Tagged, Plan, Closure


def rt_with_host():
    h = MockHost({"u": ["*"]}, domain={"doc": ["content"]})
    h.command("content.get", "{of: Str}", "Str", lambda call: "text of " + call.args["of"])
    return h, Runtime(h)


class RoundTrip(unittest.TestCase):
    def setUp(self):
        self.rt = Runtime()

    def trip(self, src):
        v = self.rt.run(src)
        e = self.rt.encode(v)
        json.dumps(e)                               # plain JSON
        self.assertEqual(lisse.loads(lisse.dumps(e)), e)
        d = self.rt.decode(e)
        self.assertEqual(self.rt.encode(d), e)      # stable
        return v, e, d

    def test_data(self):
        _, e, d = self.trip('[1, 2.5, "a", none, some({"$x": 1}), null, true, {b: 1, a: [ok(2)]}]')
        self.assertEqual(e["value"][4], {"$tag": "some", "value": {"$record": {"$x": 1}}})
        self.assertEqual(list(e["value"][7]), ["a", "b"])        # keys in code-point order
        self.assertEqual(d[3].tag, "none")

    def test_equal_data_encodes_equally_whatever_the_sharing(self):
        a = self.rt.encode(self.rt.run("let x = [1, 2]; [x, x]"))
        b = self.rt.encode(self.rt.run("[[1, 2], [1, 2]]"))
        self.assertEqual(a, b)
        self.assertNotIn("shared", a)

    def test_closure_captures_only_what_it_reads(self):
        _, e, d = self.trip("let k = 3; let unused = 9; x => x + k")
        self.assertEqual(e["value"], {"$fn": {"params": ["x"], "body": ["add", "x", "k"], "captures": {"k": 3}}})
        self.assertEqual(self.rt.call(d, 4), 7)

    def test_library_functions_are_named(self):
        _, e, d = self.trip("[map, Option.flat_map, List, Plan.pure]")
        self.assertEqual(e["value"], [{"$lib": "map"}, {"$lib": "Option.flat_map"}, {"$lib": "List"},
                                      {"$lib": "Plan.pure"}])

    def test_recursive_closure(self):
        _, e, d = self.trip("letrec fact = n => if n == 0 then 1 else n * fact(n - 1); fact")
        self.assertEqual(e["value"], {"$shared": 0})
        self.assertEqual(e["shared"][0]["$fn"]["captures"], {"fact": {"$shared": 0}})
        self.assertEqual(self.rt.call(d, 10), 3628800)

    def test_mutual_recursion_through_data(self):
        # x is a list holding a closure that reads x: the cycle passes through data
        _, e, d = self.trip("letrec xs = [() => len(xs)]; xs")
        self.assertEqual(self.rt.call(d[0]), 1)
        _, e, d = self.trip("letrec even = n => n == 0 || odd(n - 1) and odd = n => n != 0 && even(n - 1); "
                            "{even: even, odd: odd}")
        self.assertIs(self.rt.call(d["even"], 10), True)
        self.assertIs(self.rt.call(d["odd"], 7), True)

    def test_a_function_reached_twice_is_written_once(self):
        _, e, d = self.trip("let f = x => x; [f, f, {g: f}]")
        self.assertEqual(e["value"], [{"$shared": 0}, {"$shared": 0}, {"g": {"$shared": 0}}])
        self.assertIs(d[0], d[1])
        self.assertIs(d[0], d[2]["g"])

    def test_partials_contracts_types(self):
        _, e, d = self.trip("let add = (a, b) => a + b; add @ {a: 1}")
        self.assertEqual(e["value"]["$partial"]["bound"], {"a": 1})
        self.assertEqual(self.rt.call(d, 2), 3)
        _, e, d = self.trip("check(x => x + 1, Fn([Int], Int))")
        self.assertIn("$contract", e["value"])
        with self.assertRaises(Fault) as c:
            self.rt.call(d, "a")
        self.assertEqual(c.exception.code, "contract")
        for src in ["List<Int>", "{a: Int, b?: Str, ...}", "Result<Int, Str>", "Fn([Int, Str], Bool)",
                    "Tag(\"some\", Int)", "Tag(\"none\")", "[Int, Str]", "Union(Int, Str)", "Any", "Type",
                    "Option", "refine(Int, x => x > 0)", "Plan<Int>"]:
            with self.subTest(src=src):
                self.trip(src)

    def test_recursive_type(self):
        _, e, d = self.trip("letrec T = Lazy(() => Union(Null, {next: T})); T")
        self.assertTrue(self.rt.run("conforms({next: {next: null}}, T)", {"T": d}))
        self.assertFalse(self.rt.run("conforms({next: {next: 1}}, T)", {"T": d}))

    def test_brand_is_checked_again_when_decoded(self):
        _, e, d = self.trip('let N = nominal("N", refine(Int, x => x > 0)); N(3)')
        e["value"]["$brand"]["value"] = -1
        with self.assertRaises(Fault) as c:
            self.rt.decode(e)
        self.assertEqual(c.exception.code, "contract")

    def test_plans(self):
        _, e, d = self.trip("Plan.pure(1) |> Plan.flat_map(x => Plan.pure(x + 1))")
        self.assertEqual(e["value"]["$plan"][0], "bind")
        self.assertEqual(self.rt.execute(d), 2)

    def test_encode_in_lisse(self):
        r = self.rt.run("let k = 3; encode(x => x + k).value[\"$fn\"].captures")
        self.assertEqual(r, {"k": 3})
        self.assertTrue(self.rt.run("let add = (a, b) => a + b; encode(add @ {a: 1} @ {b: 2}) == "
                                    "encode(add @ {b: 2} @ {a: 1})"))
        self.assertEqual(self.rt.run("keys(encode(x => x).value[\"$fn\"])"), ["body", "captures", "params"])


class HostValues(unittest.TestCase):
    def test_commands_refs_and_ref_types(self):
        h, rt = rt_with_host()
        v = rt.run('let g = content.get; let r = ref("doc", "d1"); [g @ {of: "a"}, r, Ref<content>, '
                   'x => content.get({of: x})]')
        e = rt.encode(v)
        self.assertEqual(e["value"][0], {"$partial": {"bound": {"of": "a"}, "fn": {"$command": "content.get"}}})
        self.assertEqual(e["value"][1], {"$ref": {"ref": "d1", "type": "doc"}})
        self.assertEqual(e["value"][2], {"$type": ["Ref", "content"]})
        caps = e["value"][3]["$fn"]["captures"]
        self.assertEqual(caps, {"content": {"get": {"$command": "content.get"}}})
        d = rt.decode(e)
        self.assertEqual(rt.encode(d), e)
        self.assertEqual(rt.execute(rt.call(d[3], "z"), context="u"), "text of z")

    def test_a_command_needs_a_host_that_offers_it(self):
        _, rt = rt_with_host()
        e = rt.encode(rt.run("content.get"))
        for other in (Runtime(), Runtime(MockHost())):
            with self.assertRaises(Fault) as c:
                other.decode(e)
            self.assertEqual(c.exception.code, "bad_value")


class Malformed(unittest.TestCase):
    def setUp(self):
        self.rt = Runtime()

    def bad(self, j):
        with self.assertRaises(Fault) as c:
            self.rt.decode(j)
        self.assertEqual(c.exception.code, "bad_value", (j, c.exception))

    def test_envelope(self):
        for j in [None, [], {}, {"value": 1}, {"lisse": 2, "value": 1}, {"lisse": True, "value": 1},
                  {"lisse": 1, "value": 1, "extra": 0}, {"lisse": 1, "value": 1, "shared": {}}]:
            with self.subTest(j=j):
                self.bad(j)

    def test_values(self):
        cases = [
            {"$x": 1}, {"$tag": ""}, {"$tag": 1}, {"$tag": "a", "valu": 1}, {"$record": 1}, {"$record": {}, "a": 1},
            {"$shared": 0}, {"$lib": "nope"}, {"$lib": "Option.nope"}, {"$lib": "lisse:map"}, {"$lib": "%check"},
            {"$host": "ref"}, {"$command": "x"}, {"$ref": {"type": "", "ref": "a"}}, {"$ref": {"type": "a"}},
            {"$fn": {"params": ["x"], "body": ["fn"], "captures": {}}},
            {"$fn": {"params": ["x"], "body": "x", "captures": {"if": 1}}},
            {"$fn": {"params": ["x"], "body": "x", "captures": {"lisse:map": 1}}},
            {"$fn": {"params": ["x"], "body": "x"}},
            {"$partial": {"fn": 1, "bound": {"a": 1}}},
            {"$partial": {"fn": {"$lib": "map"}, "bound": {}}},
            {"$partial": {"fn": {"$lib": "map"}, "bound": {"nope": 1}}},
            {"$contract": {"fn": {"$lib": "map"}, "type": "Int", "label": "x"}},
            {"$type": "Nope"}, {"$type": ["List"]}, {"$type": ["Union"]}, {"$type": ["Record", {}, {}]},
            {"$type": ["Record", {"a": "Int"}, {"open": False, "optional": ["b"]}]},
            {"$type": ["Refine", "Int", 1]}, {"$type": ["Ref", "content"]}, {"$type": ["Nominal", "", "Int"]},
            {"$brand": {"type": "Int", "value": 1}},
            {"$plan": ["nope"]}, {"$plan": ["map", {"$plan": ["pure", 1]}, 1]}, {"$plan": ["attempt", 1]},
            {"$plan": ["invoke", "c", 1]}, {"$plan": ["all", [1]]},
            "\ud800", {"\ud800": 1}, float("inf"), 2 ** 2000, object(),
        ]
        for v in cases:
            with self.subTest(v=v):
                self.bad({"lisse": 1, "value": v})

    def test_data_cycles_are_refused(self):
        self.bad({"lisse": 1, "value": {"$shared": 0}, "shared": [[{"$shared": 0}]]})
        self.bad({"lisse": 1, "value": {"$shared": 0}, "shared": [{"$shared": 1}, {"$shared": 0}]})

    def test_whole_numbers_may_be_written_as_floats(self):
        # JSON (and JavaScript) can't tell 0 from 0.0: both runtimes read either
        v = self.rt.decode({"lisse": 1.0, "value": {"$shared": 0.0}, "shared": [[1]]})
        self.assertEqual(v, [1])
        self.bad({"lisse": 1, "value": {"$shared": 0.5}, "shared": [[1]]})
        self.bad({"lisse": 1.5, "value": 1})
        self.bad({"lisse": True, "value": 1})
        self.assertEqual(lisse.evaluate(lisse.load_program({"lisse": 1.0, "expr": 7})), 7)
        with self.assertRaises(lisse.CoreError):
            lisse.load_program({"lisse": True, "expr": 7})

    def test_a_cycle_through_a_closure_is_fine(self):
        f = self.rt.decode({"lisse": 1, "value": {"$shared": 0}, "shared": [
            {"$fn": {"params": ["n"], "body": ["if", ["eq", "n", 0], ["quote", "done"], ["f", ["sub", "n", 1]]],
                     "captures": {"f": {"$shared": 0}}}}]})
        self.assertEqual(self.rt.call(f, 3), "done")


class Unencodable(unittest.TestCase):
    def test_internal_values(self):
        rt = Runtime()
        for v in [object(), lisse.machine().globals]:
            with self.assertRaises(Fault) as c:
                rt.encode(v)
            self.assertEqual(c.exception.code, "unencodable")

    def test_attempt_catches_it(self):
        rt = Runtime()
        r = rt.run("attempt(() => encode(1))")
        self.assertEqual(r.tag, "ok")

    def test_uninitialized_capture(self):
        rt = Runtime()
        # () => x captures x before it is initialized: encoding it can't know the value
        with self.assertRaises(Fault) as c:
            rt.run("letrec x = encode(() => x); x")
        self.assertEqual(c.exception.code, "uninitialized")


class Deep(unittest.TestCase):
    def test_deep_list_and_plan_chain(self):
        rt = Runtime()
        n = 50_000
        j = 0
        for _ in range(n):
            j = [j]
        v = rt.decode({"lisse": 1, "value": j})
        e = rt.encode(v)
        x, depth = e["value"], 0
        while type(x) is list:
            x, depth = x[0], depth + 1
        self.assertEqual(depth, n)
        p = rt.run("reduce(range(20000), Plan.pure(0), (p, i) => p |> Plan.map(x => x + 1))")
        d = rt.decode(rt.encode(p))
        self.assertEqual(rt.execute(d), 20000)

    def test_poll_stops_encoding(self):
        calls = []

        def poll():
            calls.append(1)
            if len(calls) > 3:
                raise Fault("cancelled", "stop")
        rt = Runtime(poll=poll)
        v = list(range(100_000))
        with self.assertRaises(Fault) as c:
            rt.encode(v)
        self.assertEqual(c.exception.code, "cancelled")


if __name__ == "__main__":
    unittest.main()
