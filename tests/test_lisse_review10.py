"""Second review of the modules, encoding and params_of commits (0f288d3, eae6f4b, 55cad63): regressions, each in
Python and JavaScript."""

import json
import os
import shutil
import subprocess
import time
import unittest

import lisse
from lisse import Fault, Runtime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NODE = shutil.which("node")
JS_HEAD = """
const L = require(%s);
const V = L.values;
const out = [];
const fault = f => { try { f(); return null; } catch (e) { if (!(e instanceof V.Fault)) throw e; return [e.code, e.message]; } };
""" % json.dumps(os.path.join(ROOT, "js", "lisse.js"))


def node(body, **data):
    """Run JS (data given as JSON constants) and return what it put in `out`."""
    consts = "".join(f"const {k} = {json.dumps(v)};\n" for k, v in data.items())
    p = subprocess.run([NODE, "-e", JS_HEAD + consts + body + "\nconsole.log(JSON.stringify(out));"],
                       capture_output=True, text=True, timeout=300)
    if p.returncode:
        raise AssertionError(p.stderr[-3000:])
    return json.loads(p.stdout)


def ast(src):
    return lisse.dumps(lisse.parse(src))


def fault(f):
    try:
        f()
    except Fault as e:
        return [e.code, e.message]
    return None


LAZY_BRAND = 'let P = refine(Int, x => x > 0); let N = nominal("N", Lazy(() => Fn([P], P))); N(x => x)'
BLAME = 'let g = check(x => x, Fn([Int], Int), "xs[0]"); check([g, g], List(Fn([Int], Int)), "xs")'
NESTED = ('letrec go = (f, i) => if i == 0 then f else go(check(f, Fn([Int], Int), "L" + str(i)), i - 1); '
          'go(x => x, 20000)')


class Review10(unittest.TestCase):
    # 1. a brand whose representation is a Lazy giving an Fn over a refinement: decoding re-checks the brand, which
    # forces the thunk and builds a new Fn([P], P); that is the same contract (same constructor, the very same P), so
    # the function is not wrapped again and the encoding is stable
    def test_1_lazy_fn_brand_encoding_is_stable(self):
        rt = Runtime()
        e = rt.encode(rt.run(LAZY_BRAND))
        cur = e
        for _ in range(3):
            cur = rt.encode(rt.decode(cur))
            self.assertEqual(cur, e)

    @unittest.skipIf(NODE is None, "node is not installed")
    def test_1_js_lazy_fn_brand_encoding_is_stable(self):
        r = node("""
          const rt = new L.runtime.Runtime(null, {});
          const e = V.dumps(rt.encode(rt.evaluate(V.loads(a))));
          let cur = e;
          for (let i = 0; i < 3; i++) { cur = V.dumps(rt.encode(rt.decode(V.loads(cur)))); out.push(cur === e); }
          out.push(e);""", a=ast(LAZY_BRAND))
        self.assertEqual(r[:3], [True] * 3)
        self.assertEqual(json.loads(r[3]), Runtime().encode(Runtime().run(LAZY_BRAND)))

    SAME = [
        # [f, g]: is g f itself (the same contract, so not wrapped again)?
        ('let P = refine(Int, x => x > 0); let f = check(x => x, Fn([P], P), "L"); [f, check(f, Fn([P], P), "L")]',
         True),
        ('let f = check(x => x, Fn([{a: Int}], Tag("t", Str)), "L"); [f, check(f, Fn([{a: Int}], Tag("t", Str)), "L")]',
         True),
        # a refinement is the same only as the very same one; other types differ by any part
        ('let f = check(x => x, Fn([refine(Int, x => x > 0)], Int), "L"); '
         '[f, check(f, Fn([refine(Int, x => x > 0)], Int), "L")]', False),
        ('let f = check(x => x, Fn([Int], Int), "L"); [f, check(f, Fn([Num], Int), "L")]', False),
        ('let f = check(x => x, Fn([{a: Int}], Int), "L"); [f, check(f, Fn([{b: Int}], Int), "L")]', False),
        ('let f = check(x => x, Fn([Record({a: Int}, {optional: ["a"]})], Int), "L"); '
         '[f, check(f, Fn([{a: Int}], Int), "L")]', False),
        ('let f = check(x => x, Fn([Tag("a")], Int), "L"); [f, check(f, Fn([Tag("b")], Int), "L")]', False),
        ('let f = check(x => x, Fn([Int], Int), "L"); [f, check(f, Fn([Int], Int), "M")]', False),
    ]

    def test_1_same_contract_is_exactly_the_same_type(self):
        rt = Runtime()
        for src, same in self.SAME:
            with self.subTest(src=src):
                f, g = rt.run(src)
                self.assertIs(f is g, same)
                if not same:
                    self.assertIs(g.fn, f)          # wrapped again: both contracts are enforced
        f, g = rt.run(self.SAME[0][0])
        self.assertEqual(fault(lambda: rt.call(g, -1))[0], "contract")
        f, g = rt.run(self.SAME[3][0])
        self.assertEqual(fault(lambda: rt.call(g, 1.5))[0], "contract")     # Num lets it in, Int (inner) refuses

    @unittest.skipIf(NODE is None, "node is not installed")
    def test_1_js_same_contract_is_exactly_the_same_type(self):
        r = node("""
          const rt = new L.runtime.Runtime(null, {});
          for (const a of asts) {
            const [f, g] = rt.evaluate(V.loads(a));
            out.push([f === g, g.fn === f]);
          }""", asts=[ast(s) for s, _ in self.SAME])
        self.assertEqual([x[0] for x in r], [s for _, s in self.SAME])
        self.assertTrue(all(x[1] for x, (_, s) in zip(r, self.SAME) if not s))

    # 2. a function already wrapped with the label "xs[0]", met at xs[0] and again at xs[1]: the second is blamed as
    # xs[1] (the memo no longer reuses a result that depends on the path)
    def test_2_shared_function_is_blamed_at_its_own_position(self):
        rt = Runtime()
        ys = rt.run(BLAME)
        self.assertIn("xs[0]", fault(lambda: rt.call(ys[0], "a"))[1])
        msg = fault(lambda: rt.call(ys[1], "a"))[1]
        self.assertIn("xs[1]", msg)
        self.assertNotIn("xs[0]", msg)

    @unittest.skipIf(NODE is None, "node is not installed")
    def test_2_js_shared_function_is_blamed_at_its_own_position(self):
        r = node("""
          const rt = new L.runtime.Runtime(null, {});
          const ys = rt.evaluate(V.loads(a));
          out.push(fault(() => rt.call(ys[0], ["a"]))[1], fault(() => rt.call(ys[1], ["a"]))[1]);""", a=ast(BLAME))
        self.assertIn("xs[0]", r[0])
        self.assertIn("xs[1]", r[1])
        self.assertNotIn("xs[0]", r[1])

    def test_2_shared_data_is_still_checked_once(self):
        # a DAG of 2^60 paths under a non-plain type: linear only if (value, type) results are reused
        rt = Runtime(poll=_capped(200))
        src = ('letrec T = Union(refine(Int, x => x > 0), List(Lazy(() => T))); '
               'check(reduce(range(60), [1], (a, i) => [a, a]), T)')
        v = rt.run(src)
        self.assertEqual(type(v), list)

    # 3. the names inside a type are made well-formed like any host string (the decoder refuses lone surrogates)
    SURR = [("nominal(s, Int)(1)", {"s": "\ud800"}), ("Tag(s)", {"s": "\ud800"}),
            ("Record(r)", {"r": {"\ud800": None, "a": None}}),
            ("Record(r, {optional: [s]})", {"s": "\ud800", "r": {"\ud800": None}}),
            ("[Record(r)]", {"r": {"\ud800": None, "\udc00": None}})]

    def test_3_type_names_are_encoded_well_formed(self):
        self.py_type_names()

    def py_type_names(self):
        rt = Runtime()
        got = []
        for src, vals in self.SURR:
            with self.subTest(src=src):
                try:
                    e = rt.encode(rt.run(src, vals))
                except Fault as f:
                    got.append(f.code)
                    continue
                self.assertNotIn("\\ud8", lisse.dumps(e))
                self.assertEqual(rt.encode(rt.decode(e)), e)
                got.append(lisse.dumps(e))
        self.assertIn("�", got[0])
        self.assertEqual(got[4], "unencodable")         # two fields that are one name once well-formed
        return got

    @unittest.skipIf(NODE is None, "node is not installed")
    def test_3_js_type_names_are_encoded_well_formed(self):
        want = self.py_type_names()
        r = node("""
          const rt = new L.runtime.Runtime(null, {});
          const host = v => v !== null && typeof v === "object" && !Array.isArray(v)
            ? new Map(Object.entries(v).map(([k, x]) => [k, host(x)])) : Array.isArray(v) ? v.map(host) : v;
          for (const [a, vals] of cases) {
            try {
              const e = rt.encode(rt.evaluate(V.loads(a), host(vals)));
              const d = V.dumps(e);
              out.push(V.dumps(rt.encode(rt.decode(e))) === d ? d : "unstable");
            } catch (e) {
              if (!(e instanceof V.Fault)) throw e;
              out.push(e.code);
            }
          }""", cases=[[ast(s), v] for s, v in self.SURR])
        self.assertEqual(r, want)

    # 4. N layers of Fn contracts with distinct labels: each layer's parameters are computed once, so building and
    # calling are linear (N=20000 took 84 s to build and 67 s per call)
    def test_4_nested_contracts_are_linear(self):
        n = [0]

        def poll():
            n[0] += 1
        rt = Runtime(poll=poll)
        t = time.time()
        g = rt.run(NESTED)
        n[0] = 0
        self.assertEqual(rt.call(g, 1), 1)
        self.assertGreater(n[0], 10)                    # the call through 20000 layers polls
        self.assertLess(time.time() - t, 15)
        self.assertTrue(fault(lambda: rt.call(g, "a"))[1].startswith("L1: "))     # the outermost

    @unittest.skipIf(NODE is None, "node is not installed")
    def test_4_js_nested_contracts_are_linear(self):
        r = node("""
          let n = 0;
          const rt = new L.runtime.Runtime(null, {poll: () => { n++; }});
          const t = Date.now();
          const g = rt.evaluate(V.loads(a));
          n = 0;
          out.push(rt.call(g, [1]), n, Date.now() - t, fault(() => rt.call(g, ["a"]))[1]);""", a=ast(NESTED))
        self.assertEqual(r[0], 1)
        self.assertGreater(r[1], 10)
        self.assertLess(r[2], 15000)
        self.assertTrue(r[3].startswith("L1: "))

    # 7a. a shared $type entry that only refers to another entry (an alias): the encoder never writes one
    ALIAS = {"lisse": 1, "shared": [
        {"$type": ["Refine", "Int", {"$fn": {"body": ["gt", "x", 0], "captures": {}, "params": ["x"]}}]},
        {"$type": {"$shared": 0}}], "value": [{"$shared": 0}, {"$shared": 1}]}

    def test_7a_shared_type_alias_is_refused(self):
        self.assertEqual(fault(lambda: Runtime().decode(self.ALIAS))[0], "bad_value")

    @unittest.skipIf(NODE is None, "node is not installed")
    def test_7a_js_shared_type_alias_is_refused(self):
        r = node("out.push(fault(() => new L.runtime.Runtime(null, {}).decode(V.loads(j)))[0]);",
                 j=json.dumps(self.ALIAS))
        self.assertEqual(r, ["bad_value"])

    # 7b. host data that contains itself can't be encoded (spec/values.md §2), not an internal fault
    def test_7b_cyclic_host_data_is_unencodable(self):
        a, d = [], {}
        a.append(a)
        d["x"] = [d]
        for v in (a, d, [1, a]):
            self.assertEqual(fault(lambda: Runtime().encode(v))[0], "unencodable")

    @unittest.skipIf(NODE is None, "node is not installed")
    def test_7b_js_cyclic_host_data_is_unencodable(self):
        r = node("""
          const rt = new L.runtime.Runtime(null, {});
          const a = []; a.push(a);
          const m = new Map(); m.set("x", [m]);
          for (const v of [a, m, [1, a]]) out.push(fault(() => rt.encode(v))[0]);""")
        self.assertEqual(r, ["unencodable"] * 3)


def _capped(n):
    calls = [0]

    def poll():
        calls[0] += 1
        if calls[0] > n:
            raise Fault("cancelled", "the test's poll cap")
    return poll


if __name__ == "__main__":
    unittest.main()
