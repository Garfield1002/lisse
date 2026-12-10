"""Stage 5: runtime value encoding (spec/values.md)."""

import json
import os
import random
import shutil
import subprocess
import unittest

import lisse
from lisse import Fault, MockHost, Runtime
from lisse.values import Tagged, Extension, Closure

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
NODE = shutil.which("node")
JS_PRELUDE = """
const L = require(%s);
const V = L.values;
const rt = new L.runtime.Runtime(null, {});
const out = [];
function attempt(f) {
  try { return {ok: f()}; } catch (e) { if (!(e instanceof V.Fault)) throw e; return {fault: e.code}; }
}
""" % json.dumps(os.path.join(ROOT, "js", "lisse.js"))


def node(script):
    """Run JS (after JS_PRELUDE, which loads the implementation as L) and return what it put in `out`."""
    p = subprocess.run([NODE, "-e", JS_PRELUDE + script + "\nconsole.log(JSON.stringify(out));"],
                       capture_output=True, text=True, timeout=300)
    if p.returncode:
        raise AssertionError(p.stderr[-3000:])
    return json.loads(p.stdout)


def capped(n):
    """A poll that cancels after n calls: a test that would loop forever fails instead."""
    calls = [0]

    def poll():
        calls[0] += 1
        if calls[0] > n:
            raise Fault("cancelled", "the test's poll cap")
    poll.calls = calls
    return poll


def js_encodings(asts, n_polls=1000):
    """[{ok: canonical text of the encoding} | {fault: code}] for canonical ASTs evaluated by JS, and the same encoded,
    decoded and encoded again under "again"."""
    return node("""
const asts = %s;
for (const a of asts) {
  let n = 0;
  const r = new L.runtime.Runtime(null, {poll: () => { if (++n > %d) throw new V.Fault("cancelled", "cap"); }});
  const first = attempt(() => V.dumps(r.encode(r.evaluate(V.loads(a)))));
  const again = first.ok === undefined ? null : attempt(() => V.dumps(r.encode(r.decode(V.loads(first.ok)))));
  out.push({first, again});
}""" % (json.dumps([lisse.dumps(a) for a in asts]), n_polls))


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
        _, e, d = self.trip("[map, Option.flat_map, List, Extension.pure]")
        self.assertEqual(e["value"], [{"$lib": "map"}, {"$lib": "Option.flat_map"}, {"$lib": "List"},
                                      {"$lib": "Extension.pure"}])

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
                    "Option", "refine(Int, x => x > 0)", "Extension<Int>"]:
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
        _, e, d = self.trip("Extension.pure(1) |> Extension.flat_map(x => Extension.pure(x + 1))")
        self.assertEqual(e["value"]["$extension"][0], "bind")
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
            {"$extension": ["nope"]}, {"$extension": ["map", {"$extension": ["pure", 1]}, 1]}, {"$extension": ["attempt", 1]},
            {"$extension": ["invoke", "c", 1]}, {"$extension": ["all", [1]]},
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
        f = {"$fn": {"params": [], "body": 1, "captures": {}}}
        v = self.rt.decode({"lisse": 1.0, "value": [{"$shared": 0.0}, {"$shared": 0}], "shared": [f]})
        self.assertIs(v[0], v[1])
        self.bad({"lisse": 1, "value": {"$shared": 0.5}, "shared": [f]})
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
        p = rt.run("reduce(range(20000), Extension.pure(0), (p, i) => p |> Extension.map(x => x + 1))")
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


def py_encoding(src_or_ast, n_polls=1000):
    """The same as js_encodings, from Python."""
    rt = Runtime(poll=capped(n_polls))
    try:
        v = rt.run(src_or_ast) if type(src_or_ast) is str else rt.evaluate(src_or_ast)
        first = {"ok": lisse.dumps(rt.encode(v))}
    except Fault as f:
        return {"first": {"fault": f.code}, "again": None}
    try:
        again = {"ok": lisse.dumps(rt.encode(rt.decode(lisse.loads(first["ok"]))))}
    except Fault as f:
        again = {"fault": f.code}
    return {"first": first, "again": again}


class LetrecGen:
    """Random letrec programs whose values share functions, plans and data in every way: closures read any name
    (cycles), data reads earlier names (sharing through data), contracts and plans hold functions."""

    def __init__(self, rnd):
        self.r = rnd

    def expr(self, names, depth=0):
        r = self.r.random()
        if depth > 2 or r < 0.25:
            return self.r.choice(names + ["1", '"s"'])
        if r < 0.45:
            return "[" + ", ".join(self.expr(names, depth + 1) for _ in range(self.r.randint(1, 3))) + "]"
        if r < 0.6:
            return "{" + ", ".join(f"k{i}: {self.expr(names, depth + 1)}" for i in range(self.r.randint(1, 3))) + "}"
        if r < 0.85:
            return "(() => " + self.expr(names, depth + 1) + ")"
        if r < 0.92:
            return f"check((() => {self.expr(names, depth + 1)}), Fn([], Any))"
        return f"Extension.pure({self.expr(names, depth + 1)})"

    def program(self):
        names = [f"v{i}" for i in range(self.r.randint(1, 4))]
        binds = []
        for i, name in enumerate(names):
            body = self.expr(names, 1)
            earlier = self.expr(names[:i] or ["1"], 2)
            init = self.r.choice([f"(() => {body})", f"[{earlier}, (() => {body})]",
                                  f"{{a: (() => {body}), b: {earlier}}}"])
            binds.append(f"{name} = {init}")
        return "letrec " + " and ".join(binds) + f"; {self.expr(names, 0)}"


class Sharing(unittest.TestCase):
    """Every function, plan or type without equality reached more than once, by any path, is written once; every
    cycle is cut; identity survives a round trip."""

    CYCLES = ["letrec api = {get: () => cfg, put: () => cfg} and cfg = {api: api}; () => api",
              "letrec u = [() => w, () => w] and w = [u]; u",
              "letrec a = [() => b, () => b, () => b] and b = {x: a, y: [a, a]}; [a, b]"]

    def test_cycles_through_data_reached_twice_terminate(self):
        # used to loop forever (and grow without bound) in both implementations
        for src in self.CYCLES:
            with self.subTest(src=src):
                r = py_encoding(src)
                self.assertIn("ok", r["first"], r)
                self.assertEqual(r["again"], r["first"])        # and stable
        rt = Runtime(poll=capped(1000))
        e = rt.run("letrec u = [() => w, () => w] and w = [u]; encode(u)")
        self.assertEqual(e["value"], [{"$shared": 0}, {"$shared": 1}])

    @unittest.skipIf(NODE is None, "node is not installed")
    def test_cycles_through_data_reached_twice_terminate_in_js(self):
        srcs = self.CYCLES + ["letrec u = [() => w, () => w] and w = [u]; encode(u)"]
        got = js_encodings([lisse.parse(s) for s in srcs])
        for src, j in zip(srcs, got):
            with self.subTest(src=src):
                self.assertEqual(j, py_encoding(src))

    def test_a_function_reached_through_shared_data_is_written_once(self):
        rt = Runtime()
        a = rt.encode(rt.run("let f = x => x; let d = [f]; [d, d]"))
        self.assertEqual(a, rt.encode(rt.run("let f = x => x; [[f], [f]]")))
        self.assertEqual(a["value"], [[{"$shared": 0}], [{"$shared": 0}]])
        d = rt.decode(a)
        self.assertIs(d[0][0], d[1][0])

    def test_stable_through_a_closure_reached_twice(self):
        rt = Runtime()
        for e in [rt.run("letrec v0 = {a: () => v1} and v1 = () => [v0, v0]; encode(v0)"),
                  rt.encode(rt.run("letrec v0 = {a: () => v1} and v1 = () => [v0, v0]; v0"))]:
            self.assertEqual(rt.encode(rt.decode(e)), e)
            self.assertEqual(e["value"], {"a": {"$shared": 0}})

    def test_a_nominal_type_without_equality_keeps_its_identity(self):
        rt = Runtime()
        v = rt.run('let N = nominal("N", refine(Int, x => x > 0)); {N: N, mk: () => N(3)}')
        self.assertTrue(rt.run("conforms(r.mk(), r.N)", {"r": v}))
        e = rt.encode(v)
        self.assertEqual(e["value"]["N"], {"$shared": 0})
        self.assertEqual(e["shared"][0]["$type"][0], "Nominal")
        d = rt.decode(e)
        self.assertTrue(rt.run("conforms(r.mk(), r.N)", {"r": d}))
        self.assertEqual(rt.encode(d), e)

    def test_types_with_equality_are_data(self):
        rt = Runtime()
        e = rt.encode(rt.run('let N = nominal("N", Int); let T = List<Int>; [N, N, T, T]'))
        self.assertNotIn("shared", e)
        # a shared type part in a descriptor position: {"$shared": i}
        e = rt.encode(rt.run("let P = refine(Int, x => x > 0); let g = check(x => x, Fn([P], P)); [g, P]"))
        self.assertEqual(e["value"][0]["$contract"]["type"], ["Fn", [{"$shared": 0}], {"$shared": 0}])
        d = rt.decode(e)
        self.assertIs(d[0].type.args[1], d[1])
        self.assertEqual(rt.encode(d), e)
        with self.assertRaises(Fault) as c:
            rt.call(d[0], -1)
        self.assertEqual(c.exception.code, "contract")

    def test_random_letrec_programs_are_stable(self):
        # encode, decode, encode again gives the same: identity is kept however a value is reached
        gen = LetrecGen(random.Random(20261210))
        progs = [gen.program() for _ in range(300)]
        n_ok = 0
        for src in progs:
            with self.subTest(src=src):
                r = py_encoding(src)
                if "ok" in r["first"]:
                    n_ok += 1
                    self.assertEqual(r["again"], r["first"])
        self.assertGreater(n_ok, 200)

    @unittest.skipIf(NODE is None, "node is not installed")
    def test_random_letrec_programs_encode_the_same_in_js(self):
        gen = LetrecGen(random.Random(20261211))
        srcs = [gen.program() for _ in range(150)]
        got = js_encodings([lisse.parse(s) for s in srcs])
        for src, j in zip(srcs, got):
            with self.subTest(src=src):
                self.assertEqual(j, py_encoding(src))

    def test_shared_entries_are_numbered_fn_first_in_a_partial(self):
        # spec §5: a partial's function comes before its bound values
        rt = Runtime()
        e = rt.encode(rt.run("let f = (a, b) => a; let g = x => x; [f @ {a: g}, g, f]"))
        self.assertEqual(e["value"][0], {"$partial": {"bound": {"a": {"$shared": 1}}, "fn": {"$shared": 0}}})
        self.assertEqual(e["shared"][0]["$fn"]["params"], ["a", "b"])


class Names(unittest.TestCase):
    SHADOWED = 'let add = "shadow"; x => x + 1'
    CANONICAL = ["fn", ["xs"], ["lisse:map", "xs", ["fn", ["x"], ["lisse:add", "x", 1]]]]

    def test_lisse_names_are_never_captured(self):
        rt = Runtime()
        e = rt.encode(rt.run(self.SHADOWED))
        self.assertEqual(e["value"]["$fn"]["captures"], {})
        self.assertEqual(rt.call(rt.decode(e), 2), 3)
        e = rt.encode(rt.evaluate(self.CANONICAL))
        self.assertEqual(e["value"]["$fn"]["captures"], {})
        self.assertEqual(rt.call(rt.decode(e), [1, 2]), [2, 3])

    @unittest.skipIf(NODE is None, "node is not installed")
    def test_lisse_names_are_never_captured_in_js(self):
        asts = [lisse.parse(self.SHADOWED), self.CANONICAL]
        self.assertEqual(js_encodings(asts), [py_encoding(a) for a in asts])
        got = node("""
const f = rt.decode(rt.encode(rt.evaluate(V.loads(%s))));
out.push(rt.call(f, [[1, 2]]));""" % json.dumps(lisse.dumps(self.CANONICAL)))
        self.assertEqual(got, [[2, 3]])

    def test_free_names_resolve_in_the_decoding_runtime(self):
        # spec §2: a name unbound where the function was made is not captured; the decoded function finds it in the
        # decoding runtime, if that runtime has it
        e = Runtime().encode(Runtime().run("x => content.get({of: x})"))
        self.assertEqual(e["value"]["$fn"]["captures"], {})
        h, rt = rt_with_host()
        self.assertEqual(rt.execute(rt.call(rt.decode(e), "z"), context="u"), "text of z")


class Brands(unittest.TestCase):
    SRC = 'let N = nominal("N", Fn([Int], Int)); N(x => x)'

    def test_a_function_brand_is_not_wrapped_again_when_decoded(self):
        rt = Runtime()
        e = rt.encode(rt.run(self.SRC))
        e2 = rt.encode(rt.decode(e))
        self.assertEqual(e2, e)
        self.assertEqual(rt.encode(rt.decode(e2)), e)
        d = rt.decode(e)
        self.assertEqual(rt.run("unbrand(n)(4)", {"n": d}), 4)
        with self.assertRaises(Fault) as c:
            rt.run('unbrand(n)("a")', {"n": d})
        self.assertEqual(c.exception.code, "contract")

    def test_a_forged_function_brand_is_wrapped(self):
        rt = Runtime()
        e = rt.encode(rt.run(self.SRC))
        e["value"]["$brand"]["value"] = {"$fn": {"params": ["x"], "body": ["quote", "s"], "captures": {}}}
        d = rt.decode(e)
        with self.assertRaises(Fault) as c:
            rt.run("unbrand(n)(4)", {"n": d})
        self.assertEqual(c.exception.code, "contract")

    def test_check_does_not_wrap_twice_in_the_same_contract(self):
        rt = Runtime()
        e = rt.encode(rt.run('let T = Fn([Int], Int); check(check(x => x, T, "l"), T, "l")'))
        self.assertEqual(e["value"]["$contract"]["fn"], {"$fn": {"body": "x", "captures": {}, "params": ["x"]}})
        e = rt.encode(rt.run('let T = Fn([Int], Int); check(check(x => x, T, "l"), T, "m")'))
        self.assertIn("$contract", e["value"]["$contract"]["fn"])

    @unittest.skipIf(NODE is None, "node is not installed")
    def test_a_function_brand_is_not_wrapped_again_in_js(self):
        a = lisse.parse(self.SRC)
        self.assertEqual(js_encodings([a]), [py_encoding(a)])
        self.assertEqual(py_encoding(a)["again"], py_encoding(a)["first"])


class Canonical(unittest.TestCase):
    """The decoder refuses what the encoder never writes."""

    F = {"$fn": {"params": [], "body": 1, "captures": {}}}
    CASES = [
        {"lisse": 1, "value": 1, "shared": [F]},                                         # unreferenced
        {"lisse": 1, "value": {"$shared": 0}, "shared": [F, F]},
        {"lisse": 1, "value": {"$shared": 0}, "shared": [[1]]},                          # data
        {"lisse": 1, "value": {"$shared": 0}, "shared": [{"a": 1}]},
        {"lisse": 1, "value": {"$shared": 0}, "shared": [{"$tag": "a"}]},
        {"lisse": 1, "value": {"$shared": 0}, "shared": [{"$lib": "map"}]},
        {"lisse": 1, "value": {"$shared": 0}, "shared": [{"$type": "Int"}]},             # a type with equality
        {"lisse": 1, "value": {"$type": ["List", {"$shared": 0}]}, "shared": [F]},       # not a type
        {"lisse": 1, "value": {"$type": ["List", {"$shared": 0, "x": 1}]}, "shared": [F]},
        {"lisse": 1, "value": {"$lib": "Option."}},
        {"lisse": 1, "value": {"$lib": "Option.flat_map."}},
    ]

    def test_refused(self):
        rt = Runtime()
        for j in self.CASES:
            with self.subTest(j=j):
                with self.assertRaises(Fault) as c:
                    rt.decode(j)
                self.assertEqual(c.exception.code, "bad_value")

    def test_no_exponential_blowup(self):
        # 40 chained data entries used to decode to a value whose encoding has 2^40 parts
        shared = [[{"$shared": i + 1}, {"$shared": i + 1}] for i in range(40)] + [[1]]
        with self.assertRaises(Fault) as c:
            Runtime(poll=capped(100)).decode({"lisse": 1, "value": {"$shared": 0}, "shared": shared})
        self.assertEqual(c.exception.code, "bad_value")

    def test_a_shared_refined_type_is_fine(self):
        rt = Runtime()
        p = {"$type": ["Refine", "Int", {"$fn": {"params": ["x"], "body": ["gt", "x", 0], "captures": {}}}]}
        d = rt.decode({"lisse": 1, "value": [{"$shared": 0}, {"$type": ["List", {"$shared": 0}]}], "shared": [p]})
        self.assertIs(d[0], d[1].args[0])

    @unittest.skipIf(NODE is None, "node is not installed")
    def test_refused_in_js(self):
        got = node("""
for (const j of %s) out.push(attempt(() => { rt.decode(j); return "decoded"; }));""" % json.dumps(self.CASES))
        self.assertEqual(got, [{"fault": "bad_value"}] * len(self.CASES))


class HostRef(unittest.TestCase):
    def host(self):
        h = MockHost({"u": ["*"]})          # no reference domain, but a command namespace named ref
        h.command("ref.get", "{}", "Str", lambda call: "x")
        return h

    def test_host_ref_needs_a_domain(self):
        rt = Runtime(self.host())
        for j in [{"$host": "ref"}, {"$host": "Ref"}, {"$type": ["Ref", "content"]}]:
            with self.subTest(j=j):
                with self.assertRaises(Fault) as c:
                    rt.decode({"lisse": 1, "value": j})
                self.assertEqual(c.exception.code, "bad_value")
        h, rt = rt_with_host()
        self.assertIs(rt.decode({"lisse": 1, "value": {"$host": "ref"}}), rt.run("ref"))

    @unittest.skipIf(NODE is None, "node is not installed")
    def test_host_ref_needs_a_domain_in_js(self):
        got = node("""
const h = new L.host.MockHost(new Map([["u", ["*"]]]));
h.command("ref.get", {$type: ["Record", {}, {open: false, optional: []}]}, {$type: "Str"}, call => "x");
const r = new L.runtime.Runtime(h, {});
for (const j of [{$host: "ref"}, {$host: "Ref"}]) out.push(attempt(() => { r.decode({lisse: 1, value: j}); return 1; }));""")
        self.assertEqual(got, [{"fault": "bad_value"}] * 2)


class Polling(unittest.TestCase):
    SRC = "let xs = range(100000); %s"

    def polls(self, expr):
        poll = capped(10 ** 9)
        Runtime(poll=poll).run(self.SRC % expr)
        return poll.calls[0]

    def test_the_library_encode_polls_every_poll_every_parts(self):
        from lisse.machine import POLL_EVERY
        extra = self.polls("let e = encode(xs); 1") - self.polls("1")
        self.assertGreaterEqual(extra, 100_000 // POLL_EVERY)

    @unittest.skipIf(NODE is None, "node is not installed")
    def test_the_library_encode_polls_in_js(self):
        got = node("""
const count = src => {
  let n = 0;
  const r = new L.runtime.Runtime(null, {poll: () => { n++; }});
  r.evaluate(V.loads(src));
  return n;
};
out.push(count(%s) - count(%s));""" % (json.dumps(lisse.dumps(lisse.parse(self.SRC % "let e = encode(xs); 1"))),
                                    json.dumps(lisse.dumps(lisse.parse(self.SRC % "1")))))
        self.assertGreaterEqual(got[0], 100_000 // 1024)


class HostData(unittest.TestCase):
    def test_keys_that_are_not_strings(self):
        rt = Runtime()
        for v in [{1: 2}, {"a": 1, 2: 3}, [{None: 1}]]:
            with self.subTest(v=v):
                with self.assertRaises(Fault) as c:
                    rt.encode(v)
                self.assertEqual(c.exception.code, "unencodable")

    def test_lone_surrogates_are_made_well_formed(self):
        rt = Runtime()
        self.assertEqual(rt.encode("a\ud800")["value"], "a�")
        self.assertEqual(rt.encode({"k\udc00": ["\ud800"]})["value"], {"k�": ["�"]})
        self.assertEqual(rt.encode(Tagged("t\ud800", 1))["value"], {"$tag": "t�", "value": 1})
        json.dumps(rt.encode({"\ud800": 1}), ensure_ascii=False).encode("utf-8")
        with self.assertRaises(Fault) as c:
            rt.encode({"\ud800": 1, "\udc00": 2})
        self.assertEqual(c.exception.code, "unencodable")

    @unittest.skipIf(NODE is None, "node is not installed")
    def test_host_data_in_js(self):
        got = node("""
out.push(attempt(() => V.dumps(rt.encode(new Map([[1, 2]])))));
out.push(attempt(() => V.dumps(rt.encode("a\\ud800"))));
out.push(attempt(() => V.dumps(rt.encode(new Map([["k\\udc00", ["\\ud800"]]])))));""")
        self.assertEqual(got, [{"fault": "unencodable"}, {"ok": lisse.dumps({"lisse": 1, "value": "a�"})},
                               {"ok": lisse.dumps({"lisse": 1, "value": {"k�": ["�"]}})}])


if __name__ == "__main__":
    unittest.main()
