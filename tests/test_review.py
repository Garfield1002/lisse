"""Regressions for the first adversarial review (2026-12-09). Each test is the review's reproduction."""

import json
import time
import unittest

import twig
from twig import Fault, Budget, decode, encode, demo_host
from twig.check import check


def code(f, *a, **kw):
    try:
        f(*a, **kw)
    except Fault as e:
        return e.code
    return None


def chain(n, step):
    src = 'let p0 = content.get({of: "a"}); '
    for i in range(n):
        src += f"let p{i + 1} = {step(i)}; "
    return src


class Review(unittest.TestCase):
    # 1. exponential uncharged work hidden in shared plans and closures
    def test_shared_plans_and_closures_are_measured(self):
        h = demo_host()
        for src in [chain(30, lambda i: f"product(p{i}, p{i})") + "p30",
                    chain(30, lambda i: f"product(p{i}, p{i})") + "len(describe(p30))",
                    "let f0 = () => 1; " + "".join(f"let f{i + 1} = (let a = f{i}; let b = f{i}; () => [a, b]); "
                                                   for i in range(30)) + "f30",
                    'let big = range(1000); ' + "let r0 = ref(\"t\", big); " +
                    "".join(f"let r{i + 1} = [r{i}, r{i}]; " for i in range(20)) + "r20",
                    'let big = range(1000); let p0 = id @ {x: big}; ' +
                    "".join(f"let p{i + 1} = [p{i}, p{i}]; " for i in range(20)) + "p20"]:
            t = time.monotonic()
            r = twig.run(src, host=h)
            self.assertLess(time.monotonic() - t, 2.0, src[:60])
            self.assertEqual(r.get("fault", {}).get("code"), "limit", src[:60])

    def test_encode_has_its_own_cap(self):
        v = twig.evaluate("range(10)")
        from twig.encoding import Flags
        with self.assertRaises(Fault):
            encode(v, Flags(max_nodes=5))

    # 2. Python exceptions escaping decode/execute
    def test_decode_refuses_malformed_encodings_with_faults(self):
        for j in [{"$contract": {"type": ["List", "Int"], "fn": {"$builtin": "id"}}},
                  {"$contract": {"type": "Int", "fn": {"$builtin": "id"}}},
                  {"$contract": {"type": ["Fn", ["Int"], "Int"], "fn": 3}},
                  {"$partial": {"fn": 1, "bound": {}}},
                  json.loads('{"$plan": ' + '["attempt", ' * 2000 + '["pure",1]' + ']' * 2000 + '}'),
                  {"$plan": ["invoke", "session.send", [1, 2]]},
                  {"$tag": "\ud800"} if False else {"$tag": ""}]:
            self.assertIsNotNone(code(decode, j, demo_host()), str(j)[:60])

    # 3. decoded plans skip the input contract
    def test_execution_rechecks_input_contracts(self):
        h = demo_host()
        p = decode({"$plan": ["invoke", "session.send", {"session": "t1", "text": {"$tag": "x", "value": 1}}]}, h)
        self.assertEqual(code(twig.execute, p, h, "user"), "contract")
        self.assertEqual(h.sent, [])

    # 4. Fn contracts and @
    def test_fn_contracts_follow_names_through_partial_application(self):
        g = "let g: (Int, Str) -> Any = (a, b) => [a, b]; "
        self.assertEqual(twig.run(g + '(g @ {a: 1})("x")'), {"ok": [1, "x"]})
        self.assertEqual(twig.run(g + "(g @ {a: 1})(2)")["fault"]["code"], "contract")
        self.assertEqual(twig.run(g + '(g @ {b: "y"})(1)'), {"ok": [1, "y"]})
        self.assertEqual(twig.run(g + 'g @ {b: 2}')["fault"]["code"], "contract")
        h = demo_host()
        c = "let c: Fn<{session: Str, text: Str}, Plan<Any>> = session.send; "
        self.assertIn("ok", twig.run(c + 'c @ {session: "t1"}', host=h))
        r = twig.run(c + '(c @ {text: "x"})({session: "t1"})', host=h)
        self.assertEqual(r["ok"]["$plan"][2], {"session": "t1", "text": "x"})
        self.assertEqual(twig.run(c + 'c @ {session: 1}', host=h)["fault"]["code"], "contract")

    # 5-6. contains / unique: charged, and cross-kind comparison faults (fails closed)
    def test_contains_is_charged_and_fails_closed(self):
        r = twig.run('let xs = range(100000); range(2000).map(_ => contains(xs, -1)).len()', budget=Budget(fuel=2_000_000))
        self.assertEqual(r["fault"]["code"], "fuel")
        # (decided 2026-12-09: cross-kind == is false; conditions use decide(), which fails closed)
        self.assertEqual(twig.run('contains(["busy"], unknown("timeout"))'), {"ok": False})
        u = {"s": twig.evaluate('unknown("t")')}
        # plain equality can't know the state is unknown: the condition must propagate it (SPEC §13.1)
        self.assertEqual(twig.decide('contains(["busy"], s)', values=u), "false")
        self.assertEqual(twig.decide('do { x <- s; contains(["busy"], x) }', values=u), "indeterminate")
        self.assertEqual(twig.decide('do { x <- s; x == "busy" }', values={"s": twig.evaluate('known("busy")')}), "true")
        self.assertEqual(twig.run('[1, "a"].unique()'), {"ok": [1, "a"]})
        self.assertEqual(twig.run('contains([null, 1], null)'), {"ok": True})

    # 7-10. checker false refutations
    def test_checker_no_longer_refutes_running_programs(self):
        h = demo_host()
        for src in ["[1, 2].map(_ * 2)", "[{a: 1}].map(_.a)",
                    'let r: {...} = {of: "a"}; content.get(r)',
                    "let r: {a: Int, ...} = {a: 1, b: 2}; let s: {a: Int, b: Int} = r; s.b",
                    "[content].map(n => n.list())",
                    "let o: Option<{a: Int}> = none; o?.a ?? 0",
                    "let o: Option<{a: Int}> = none; do { x <- o; x.b }",
                    'let r = {a: 1}; has(r, "b") ? r.b : 0']:
            self.assertIn("ok", twig.run(src, host=h), src)
            errs = [d for d in check(src, host=h) if d["severity"] == "error"]
            self.assertEqual(errs, [], src)

    def test_dead_code_refutations_are_warnings_but_errors_when_strict(self):
        src = 'let r = {a: 1}; has(r, "b") ? r.b : 0'
        self.assertEqual([d["severity"] for d in check(src) if d["verdict"] == "refuted"], ["warning"])
        self.assertEqual([d["severity"] for d in check(src, strict=True) if d["verdict"] == "refuted"], ["error"])

    # 11. core numbers
    def test_core_numbers_are_normalised(self):
        self.assertEqual(twig.run(["twig", 2, ["==", 9007199254740993, 9007199254740992]]), {"ok": True})
        self.assertEqual(twig.run(["twig", 2, ["call", "str", 9007199254740993]]), {"ok": "9007199254740992"})
        self.assertEqual(twig.run(["twig", 2, ["index", ["list", 1, 2], 1.0]]), {"ok": 2})

    # 12. lone surrogates
    def test_lone_surrogates_never_get_out(self):
        r = twig.run(["twig", 2, ["lit", "\ud800"]])
        twig.dumps(r["ok"]).encode("utf-8")
        self.assertEqual(twig.run(["twig", 2, ["record", ["\ud800", 1]]])["fault"]["code"], "bad_core")
        self.assertEqual(code(decode, {"$tag": "\ud800"}), None)
        self.assertEqual(decode({"$tag": "\ud800"}).tag, "�")

    # 13. literals decoded once
    def test_literals_are_decoded_once(self):
        lit = ["lit", list(range(100000))]
        core = ["twig", 2, ["call", "len", ["call", "map", ["call", "range", 2000], ["fn", [["i", None, None]], None, ["call", "len", lit]]]]]
        t = time.monotonic()
        self.assertEqual(twig.run(core, budget=Budget(fuel=10_000_000)), {"ok": 2000})
        self.assertLess(time.monotonic() - t, 3.0)

    # 14. malformed tags, forged handles, nested partials
    def test_malformed_tags_are_not_computations(self):
        self.assertEqual(twig.run("map(#some, x => x)")["fault"]["code"], "context")
        self.assertEqual(twig.run("product(#some, some(1))")["fault"]["code"], "context")
        self.assertEqual(twig.run("map(#none(1), x => x)")["fault"]["code"], "context")

    def test_handles_need_a_host_that_vouches(self):
        self.assertEqual(code(decode, {"$handle": {"kind": "stream", "id": "victim"}}), "denied")
        self.assertEqual(code(decode, {"$handle": {"kind": "stream", "id": "victim"}}, demo_host()), "denied")

    def test_nested_partials_cant_rebind(self):
        j = {"$partial": {"fn": {"$partial": {"fn": {"$builtin": "take"}, "bound": {"n": 1}}}, "bound": {"n": 2}}}
        self.assertEqual(code(decode, j), "arg")
        j = {"$partial": {"fn": {"$partial": {"fn": {"$builtin": "take"}, "bound": {"n": 1}}}, "bound": {}}}
        f = decode(j)
        self.assertEqual(twig.evaluate("f([5, 6])", values={"f": f}), [5])


if __name__ == "__main__":
    unittest.main()


class SecondReview(unittest.TestCase):
    """Regressions for the second review (of the fixes)."""

    def test_making_closures_costs_their_body_once(self):
        body = "[" + ",".join(["1"] * 25000) + "]"
        src = f"len(filter(range(10000), i => (let f = x => {body}; true)))"
        t = time.monotonic()
        self.assertEqual(twig.run(src), {"ok": 10000})
        self.assertLess(time.monotonic() - t, 3.0)

    def test_no_global_cache_keeps_bodies_alive(self):
        import twig.eval as E
        self.assertFalse(hasattr(E, "_FREE"))

    def test_types_count_toward_size_and_encoding(self):
        fields = ", ".join(f"f{i}: Int" for i in range(4000))
        src = f"let g: ({{{fields}}}) -> Any = x => x; map(range(2000), i => g)"
        t = time.monotonic()
        self.assertEqual(twig.run(src)["fault"]["code"], "limit")
        self.assertLess(time.monotonic() - t, 3.0)
        r = twig.run(f"let g: ({{{fields}}}) -> Any = x => x; len(encode(map(range(200), i => g)))",
                     budget=Budget(fuel=50_000))
        self.assertIn(r["fault"]["code"], ("fuel", "limit"))

    def test_decode_never_leaks_python_exceptions(self):
        for env in [{"x": {"$builtin": []}}, {"x": {"$contract": {"type": ["Fn", [], "Any"]}}},
                    {"x": {"$fn": {"params": 5, "ret": None, "body": "x", "env": {}}}}]:
            self.assertIn("fault", twig.run("x", env=env), env)
        self.assertEqual(code(decode, {1: 2}), "arg")

    def test_nested_contracts_over_commands(self):
        h = demo_host()
        pre = 'let g: ({of: Str}) -> Plan<Any> = content.get; let h: ({of: Str}) -> Plan<Any> = g; '
        self.assertEqual(twig.run(pre + '(h @ {of: "a"})()', host=h)["ok"]["$plan"], ["invoke", "content.get", {"of": "a"}])
        r = twig.run('let g: ({of: Str}) -> Plan<Any> = content.get; let f = (c: ({of: Str}) -> Plan<Any>) => '
                     '(c @ {of: "a"})(); f(g)', host=h)
        self.assertEqual(r["ok"]["$plan"][0], "invoke")

    def test_refutation_in_always_running_code_is_an_error_whatever_the_order(self):
        for src in ['let f = x => x * "a"; let y = (false ? f(1) : 0); f(2)',
                    'let f = x => x * "a"; [f(2), true ? f(1) : 0]']:
            sev = [d["severity"] for d in check(src) if d["verdict"] == "refuted"]
            self.assertEqual(sev, ["error"], src)

    def test_execution_check_does_not_rewrap(self):
        from twig.host import MockHost
        seen = []
        h = MockHost({"k.run": {"input": "{step: (Int) -> Int, after: Plan<Int>}",
                                "run": lambda a: seen.append(encode(a)) or 1}}, {"u": ["*"]})
        p = twig.evaluate("k.run({step: x => x, after: Plan.pure(1)})", host=h)
        built = encode(p.node[2])
        twig.execute(p, h, "u")
        self.assertEqual(seen, [built])

    def test_contract_arity_is_checked_when_applied(self):
        self.assertEqual(twig.run("let g: (Int) -> Any = (a, b) => [a, b]; g")["fault"]["code"], "contract")
        r = twig.run("let g: (Int) -> Any = (a, b = 2) => [a, b]; sig(g @ {a: 5})")
        self.assertEqual(r["ok"]["params"], [])
        self.assertEqual(twig.run("let g: (Int) -> Any = (a, b = 2) => [a, b]; g @ {b: 1}")["fault"]["code"], "arg")
        h = demo_host()
        r = twig.run('let h: ({session: Str, text: Str}) -> Plan<Any> = session.send @ {session: "s"}; h', host=h)
        self.assertEqual(r["fault"]["code"], "contract")
        r = twig.run('let h: ({text: Str}) -> Plan<Any> = session.send @ {session: "s"}; h({text: "hi"})', host=h)
        self.assertEqual(r["ok"]["$plan"][2], {"session": "s", "text": "hi"})

    def test_malformed_tags_are_plain_values_everywhere(self):
        for src, want in [("#none(5) ?? 1", {"$tag": "none", "value": 5}), ("#err ?? 1", {"$tag": "err"}),
                          ("#some ?? 1", {"$tag": "some"}), ("#ok ?? 1", {"$tag": "ok"}),
]:
            self.assertEqual(twig.run(src), {"ok": want}, src)
        self.assertEqual(twig.run("to_option(#ok)")["fault"]["code"], "type")
        self.assertEqual(twig.run("#some?.a")["fault"]["code"], "type")     # not a computation: plain .a

    def test_describe_pays_for_what_it_writes(self):
        s = "x" * 300_000
        r = twig.run("let p = Plan.pure(s); range(300).map(i => len(describe(p))).len()", env={"s": s},
                     budget=Budget(fuel=1_000_000))
        self.assertEqual(r["fault"]["code"], "fuel")
