"""Stage 5: modules (spec/modules.md)."""

import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest

import lisse
from lisse import Fault, MockHost, Runtime, DictLoader, DirectoryLoader
from lisse.modules import valid_name

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
NODE = shutil.which("node")
JS_HEAD = """
const L = require(%s);
const Fault = L.values.Fault;
const code = f => { try { f(); return null; } catch (e) { return e instanceof Fault ? e.code : "js:" + e.constructor.name; } };
const fault = f => { try { f(); return null; } catch (e) { return e instanceof Fault ? [e.code, e.message] : ["js:" + e.constructor.name, String(e.message)]; } };
const env = m => ({lisse: 1, module: m});
const out = (() => {
"""


def js(body):
    """Run body (JavaScript returning a JSON-able value) against js/lisse.js; its result."""
    src = JS_HEAD % json.dumps(os.path.join(ROOT, "js", "lisse.js")) + body + "\n})();\nconsole.log(JSON.stringify(out));"
    p = subprocess.run([NODE, "-e", src], capture_output=True, text=True, timeout=300)
    if p.returncode != 0:
        raise AssertionError(p.stderr[-3000:])
    return json.loads(p.stdout)


def chain(root, keys):
    """The canonical `root.k1.k2...` (keys may be any strings)."""
    e = root
    for k in keys:
        e = ["get", e, ["quote", k]]
    return e

FOO = """
let foo = x => x * 2;

let bar = x => foo(x) + 1;

let Number = Int;
"""

BAR = """
let foo = foo.foo;

let result = foo(21);
"""


def rt(mods, host=None, counts=None):
    def loader(name):
        if counts is not None:
            counts[name] = counts.get(name, 0) + 1
        return mods.get(name)
    return Runtime(host, modules=loader)


def code(fn):
    try:
        fn()
    except Fault as f:
        return f.code
    return None


class SpecExamples(unittest.TestCase):
    """Spec §34–§37."""

    def test_modules_are_records(self):
        r = rt({"foo": FOO, "bar": BAR})
        self.assertEqual(r.run("bar.result"), 42)
        self.assertEqual(sorted(r.load_module("foo")), ["Number", "bar", "foo"])
        self.assertEqual(sorted(r.load_module("bar")), ["foo", "result"])      # the alias is exported too

    def test_aliases_and_modules_as_values(self):
        r = rt({"foo": FOO})
        self.assertEqual(r.run("let operations = foo; let double = operations.foo; double(4)"), 8)
        self.assertTrue(r.run("let T = foo.Number; conforms(3, T)"))

    def test_encapsulation_by_lexical_scope(self):
        r = rt({"m": "let calculate = (\n  let helper = x => x * 2;\n  x => helper(x) + 1\n);"})
        self.assertEqual(list(r.load_module("m")), ["calculate"])
        self.assertEqual(r.run("m.calculate(5)"), 11)

    def test_recursion_within_a_module(self):
        r = rt({"m": "letrec even = n => n == 0 || odd(n - 1) and odd = n => n != 0 && even(n - 1);\n"
                     "letrec fact = n => if n == 0 then 1 else n * fact(n - 1);"})
        self.assertIs(r.run("m.even(10)"), True)
        self.assertEqual(r.run("m.fact(10)"), 3628800)

    def test_patterns_at_top_level(self):
        r = rt({"m": "let {a, b} = {a: 1, b: 2};\nlet [x, _] = [3, 4];"})
        self.assertEqual(r.load_module("m"), {"a": 1, "b": 2, "x": 3})

    def test_empty_module(self):
        self.assertEqual(rt({"m": ""}).load_module("m"), {})


class Resolution(unittest.TestCase):
    def test_qualified_names_and_namespaces(self):
        mods = {"a.b": "let f = x => x + 1;", "a.c.d": "let g = x => x * 10;"}
        r = rt(mods)
        # a namespace is a record of the modules under it that the program names by a literal path
        self.assertEqual(r.run("[a.b.f(1) + a.c.d.g(2), keys(a)]"), [22, ["b", "c"]])

    def test_a_namespace_used_only_by_value_is_unbound(self):
        r = rt({"a.b": "let f = 1;"})
        self.assertEqual(code(lambda: r.run("let m = a; m.b.f")), "unbound")

    def test_conflicts_are_refused(self):
        r = rt({"a": "let b = {f: 1};", "a.b": "let f = 2;"})
        self.assertEqual(code(lambda: r.run("a.b.f")), "module")

    def test_cycles_are_refused(self):
        r = rt({"x": "let v = y.v;", "y": "let v = x.v;"})
        self.assertEqual(code(lambda: r.run("x.v")), "module")
        r = rt({"x": "let v = x.w;"})
        self.assertEqual(code(lambda: r.run("x.v")), "module")

    def test_each_module_loads_once_per_runtime(self):
        counts = {}
        r = rt({"foo": FOO, "bar": BAR, "baz": "let f = foo.foo;"}, counts=counts)
        a = r.run("[foo, bar.result, baz.f(1)]")
        b = r.run("foo")
        self.assertEqual(counts["foo"], 1)
        self.assertEqual(a[2], 2)
        self.assertIs(r.modules.loaded["foo"], r.modules.loaded["foo"])
        self.assertEqual(sorted(b), ["Number", "bar", "foo"])
        self.assertEqual(r.module_dependencies(), {"foo": [], "bar": ["foo"], "baz": ["foo"]})

    def test_an_unknown_name_is_unbound_only_when_reached(self):
        r = rt({})
        self.assertEqual(r.run("if true then 1 else nope"), 1)
        self.assertEqual(code(lambda: r.run("nope")), "unbound")

    def test_host_library_and_values_come_first(self):
        h = MockHost()
        h.command("content.get", "{of: Str}", "Str", lambda c: "")
        counts = {}
        r = rt({"content": "let x = 1;", "map": "let x = 1;", "v": "let x = 1;"}, host=h, counts=counts)
        r.run("[content.get, map, v]", {"v": 3})
        self.assertEqual(counts, {})
        self.assertEqual(code(lambda: r.load_module("map")), "module")

    def test_loading_is_pure(self):
        calls = []
        h = MockHost({"u": ["*"]})
        h.command("log.write", "{text: Str}", "Null", lambda c: calls.append(c.args))
        r = rt({"m": 'let p = log.write({text: "hi"});\nlet q = do { <- log.write({text: "x"}) };'}, host=h)
        p = r.run("m.p")
        self.assertEqual(calls, [])
        r.execute(p, context="u")
        self.assertEqual(calls, [{"text": "hi"}])

    def test_faults_name_the_module(self):
        r = rt({"m": "let x = 1 / 0;", "p": "let x = ;", "q": "1 + 1"})
        with self.assertRaises(Fault) as c:
            r.run("m.x")
        self.assertEqual(c.exception.code, "div_zero")
        self.assertIn("module m", c.exception.message)
        self.assertEqual(code(lambda: r.run("p.x")), "module")
        self.assertEqual(code(lambda: r.run("q")), "module")

    def test_envelopes(self):
        r = rt({"m": {"lisse": 1, "module": {"x": 1}}, "m2": {"lisse": 1.0, "module": {"x": 2}},
                "bad3": {"lisse": True, "module": {}}, "bad": {"lisse": 2, "module": {}},
                "bad2": {"lisse": 1, "module": ["fn"]}, "notrec": {"lisse": 1, "module": 5}})
        self.assertEqual(r.run("m.x + m2.x"), 3)          # 1.0 is 1 (JSON and JavaScript can't tell them apart)
        for n in ("bad", "bad2", "bad3", "notrec"):
            with self.subTest(n=n):
                self.assertEqual(code(lambda: r.load_module(n)), "module")

    def test_no_loader_no_modules(self):
        self.assertEqual(code(lambda: Runtime().run("foo.x")), "unbound")
        self.assertEqual(code(lambda: Runtime().load_module("foo")), "module")


class Scale(unittest.TestCase):
    def test_many_declarations(self):
        src = "\n".join(f"let v{i} = {i};" for i in range(3000)) + "\nlet total = v2999 + v1;"
        m = rt({"m": src}).load_module("m")
        self.assertEqual(m["total"], 3000)

    def test_long_dependency_chain(self):
        n = 3000
        mods = {f"m{i}": f"let v = m{i + 1}.v + 1;" for i in range(n)}
        mods[f"m{n}"] = "let v = 0;"
        self.assertEqual(rt(mods).run("m0.v"), n)


class Loaders(unittest.TestCase):
    def test_directory_loader(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "root", "a"))
            with open(os.path.join(d, "root", "foo.lis"), "w") as f:
                f.write(FOO)
            with open(os.path.join(d, "root", "a", "b.lis"), "w") as f:
                f.write("let x = 7;")
            with open(os.path.join(d, "secret.lis"), "w") as f:
                f.write("let s = 1;")
            os.symlink(os.path.join(d, "secret.lis"), os.path.join(d, "root", "leak.lis"))
            L = DirectoryLoader(os.path.join(d, "root"))
            self.assertEqual(L("foo"), FOO)
            self.assertEqual(L("a.b"), "let x = 7;")
            for name in ("leak", "..secret", "../secret", "a/b", "", "a..b", "if", "a.b.", "/etc/passwd"):
                with self.subTest(name=name):
                    self.assertIsNone(L(name))
            r = Runtime(modules=L)
            self.assertEqual(r.run("foo.bar(1) + a.b.x"), 10)
            self.assertEqual(code(lambda: r.run("leak.s")), "unbound")

    def test_dict_loader_and_bad_loaders(self):
        self.assertEqual(Runtime(modules=DictLoader({"m": "let x = 1;"})).run("m.x"), 1)
        with self.assertRaises(TypeError):
            Runtime(modules=5)
        with self.assertRaises(TypeError):
            Runtime(modules=lambda n: 5).run("m")


class ReviewFixes(unittest.TestCase):
    """Regressions for the module system review (2026-12-10)."""

    # 1. JS: no spread of an unbounded array into arguments
    @unittest.skipIf(NODE is None, "node is not installed")
    def test_js_big_nodes_dont_overflow_the_argument_limit(self):
        r = js("""
          const big = ["list"]; for (let i = 0; i < 200000; i++) big.push(i);
          const nulls = ["list"]; for (let i = 0; i < 200000; i++) nulls.push(null);
          const lists = ["list"]; for (let i = 0; i < 200000; i++) lists.push(["list"]);
          const rt = new L.runtime.Runtime(null, {modules: n => null});
          return [rt.evaluate(big).length, rt.evaluate(["conforms", nulls, "Type"]),
                  rt.evaluate(["conforms", ["list"], lists])];""")
        rt = Runtime(modules=lambda n: None)
        py = [len(rt.evaluate(["list"] + list(range(200000)))),
              rt.evaluate(["conforms", ["list"] + [None] * 200000, "Type"]),
              rt.evaluate(["conforms", ["list"], ["list"] + [["list"]] * 200000])]
        self.assertEqual(py, [200000, True, False])
        self.assertEqual(r, py)

    # 2. a long field path is planned in near-linear time, and planning polls
    def test_long_paths_plan_quickly(self):
        asked = []
        rt = Runtime(modules=lambda n: asked.append(n))
        t = time.time()
        self.assertEqual(code(lambda: rt.evaluate(chain("a", ["b"] * 1600))), "unbound")
        self.assertLess(time.time() - t, 3)
        # a name stops at 1024 characters: "a", "a.b", ... up to 511 segments after a
        self.assertEqual(len(asked), 512)
        self.assertEqual(len(set(asked)), 512)
        self.assertEqual(max(map(len, asked)), 1023)
        asked.clear()
        t = time.time()
        rt = Runtime(modules=lambda n: asked.append(n))
        self.assertEqual(code(lambda: rt.evaluate(chain("a", ["b"] * 100000))), "unbound")
        self.assertLess(time.time() - t, 10)
        self.assertEqual(len(asked), 512)

    @unittest.skipIf(NODE is None, "node is not installed")
    def test_js_long_paths_plan_quickly(self):
        r = js("""
          let e = "a"; for (let i = 0; i < 1600; i++) e = ["get", e, ["quote", "b"]];
          const asked = [];
          const rt = new L.runtime.Runtime(null, {modules: n => { asked.push(n); return null; }});
          const t = Date.now();
          const c = code(() => rt.evaluate(e));
          return [c, Date.now() - t, asked.length, Math.max(0, ...asked.slice(0, 1000).map(n => n.length))];""")
        self.assertEqual(r[0], "unbound")
        self.assertLess(r[1], 3000)
        self.assertEqual(r[2:], [512, 1023])

    # Planning polls on its own, not only before each call to the loader: counted on a second plan of the same
    # program, when every name is already known (no loader call, so no poll from exists()). free_paths ticks at least
    # once per node (3 per `a.k`: the get, its chain step, its head) and the trie walk once per trie node.
    PLAN_N = 30000

    def test_planning_polls(self):
        from lisse.core import prepare
        from lisse.machine import POLL_EVERY
        n, asked = [0], []

        def poll():
            n[0] += 1
        rt = Runtime(poll=poll, modules=lambda name: asked.append(name))
        e = prepare(["list"] + list(range(self.PLAN_N)))            # free_paths only: no free name, no trie
        rt.modules.plan(e)
        self.assertEqual(asked, [])
        self.assertGreaterEqual(n[0], self.PLAN_N // POLL_EVERY - 1)
        e = prepare(["list"] + [chain("a", [f"k{i}"]) for i in range(self.PLAN_N)])
        n[0] = 0
        rt.modules.plan(e)
        self.assertEqual(len(asked), self.PLAN_N + 1)
        self.assertGreaterEqual(n[0], len(asked))                  # at least once per call to the loader
        n[0] = 0
        rt.modules.plan(e)                                         # no loader call now: free_paths and the trie walk
        self.assertEqual(len(asked), self.PLAN_N + 1)
        self.assertGreaterEqual(n[0], (3 * self.PLAN_N + self.PLAN_N) // POLL_EVERY - 1)

    @unittest.skipIf(NODE is None, "node is not installed")
    def test_js_planning_polls(self):
        r = js("""
          const N = %d, res = [];
          let n = 0;
          const asked = [];
          const rt = new L.runtime.Runtime(null, {poll: () => { n++; }, modules: k => { asked.push(k); return null; }});
          const ints = ["list"]; for (let i = 0; i < N; i++) ints.push(i);
          rt.modules.plan(L.core.prepare(ints));
          res.push(asked.length, n);
          const e = ["list"]; for (let i = 0; i < N; i++) e.push(["get", "a", ["quote", "k" + i]]);
          const p = L.core.prepare(e);
          n = 0;
          rt.modules.plan(p);
          res.push(asked.length, n);
          n = 0;
          rt.modules.plan(p);
          res.push(asked.length, n);
          return res;""" % self.PLAN_N)
        every = 1024
        self.assertEqual(r[0], 0)
        self.assertGreaterEqual(r[1], self.PLAN_N // every - 1)
        self.assertEqual(r[2], self.PLAN_N + 1)
        self.assertGreaterEqual(r[3], r[2])
        self.assertEqual(r[4], self.PLAN_N + 1)
        self.assertGreaterEqual(r[5], (3 * self.PLAN_N + self.PLAN_N) // every - 1)

    # 3. a path stops at the first key that is no name segment
    def test_paths_stop_at_a_key_that_is_no_name(self):
        mods = {"a.b c": "let f = 2;", "a.": "let f = 3;", "a.b": "let g = 1;", "a.b.x.y": "let h = 1;"}
        cases = [(chain("a", ["b c", "f"]), ["a"]), (chain("a", ["", "f"]), ["a"]),
                 (chain("a", ["../../etc/passwd"]), ["a"]), (chain("a", ["x\0y", "f"]), ["a"]),
                 (chain("a", ["b.c", "f"]), ["a"]), (chain("a", ["if", "f"]), ["a"]),
                 (chain("a", ["b", "x.y", "h"]), ["a", "a.b"])]
        for e, want in cases:
            with self.subTest(e=e):
                asked = []
                rt = Runtime(modules=lambda n: asked.append(n) or mods.get(n))
                try:
                    rt.evaluate(e)
                except Fault:
                    pass
                self.assertEqual(asked, want)
                self.assertTrue(all(valid_name(n) for n in asked))
        rt = Runtime(modules=DictLoader(mods))
        self.assertEqual(code(lambda: rt.evaluate(chain("a", ["b c", "f"]))), "unbound")
        self.assertEqual(code(lambda: rt.evaluate(chain("a", ["b", "x.y"]))), "no_field")

    @unittest.skipIf(NODE is None, "node is not installed")
    def test_js_paths_stop_at_a_key_that_is_no_name(self):
        r = js("""
          const ch = (r, ks) => ks.reduce((e, k) => ["get", e, ["quote", k]], r);
          const res = [];
          for (const ks of [["b c", "f"], ["", "f"], ["x\\u0000y"], ["b.c", "f"], ["b", "x.y", "h"]]) {
            const asked = [];
            const rt = new L.runtime.Runtime(null, {modules: n => { asked.push(n);
              return n === "a.b c" || n === "a." || n === "a.b" ? env({f: 2}) : null; }});
            res.push([code(() => rt.evaluate(ch("a", ks))), asked]);
          }
          return res;""")
        self.assertEqual(r, [["unbound", ["a"]], ["unbound", ["a"]], ["unbound", ["a"]], ["unbound", ["a"]],
                             ["no_field", ["a", "a.b"]]])

    # 4. loader failures are the fault `module`, without host details
    def test_directory_loader_read_failures(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "bad.lis"), "wb") as f:
                f.write(b"let x = \xff\xfe;")
            with open(os.path.join(d, "noperm.lis"), "w") as f:
                f.write("let x = 1;")
            os.chmod(os.path.join(d, "noperm.lis"), 0)
            rt = Runtime(modules=DirectoryLoader(d))
            names = ["bad"] + ([] if os.geteuid() == 0 else ["noperm"])
            for n in names:
                with self.subTest(n=n):
                    with self.assertRaises(Fault) as c:
                        rt.run(f"{n}.x")
                    self.assertEqual(c.exception.code, "module")
                    self.assertNotIn(d, c.exception.message)
                    self.assertIn(n, c.exception.message)
                    with self.assertRaises(Fault) as c:
                        DirectoryLoader(d)(n)
                    self.assertEqual(c.exception.code, "module")
                    self.assertNotIn(d, c.exception.message)

    def test_loader_exceptions_are_module_faults(self):
        def bad(n):
            raise OSError(f"/secret/place/{n}")
        for loader in (bad, lambda n: 1 / 0, lambda n: {}["k"]):
            rt = Runtime(modules=loader)
            with self.assertRaises(Fault) as c:
                rt.run("m.x")
            self.assertEqual(c.exception.code, "module")
            self.assertNotIn("/secret", c.exception.message)
            self.assertEqual(code(lambda: rt.load_module("m")), "module")

        def other_fault(n):
            raise Fault("div_zero", "x")

        def cancel(n):
            raise Fault("cancelled", "stop")
        self.assertEqual(code(lambda: Runtime(modules=other_fault).run("m.x")), "module")
        self.assertEqual(code(lambda: Runtime(modules=cancel).run("m.x")), "cancelled")

    @unittest.skipIf(NODE is None, "node is not installed")
    def test_js_loader_exceptions_are_module_faults(self):
        r = js("""
          const mk = f => new L.runtime.Runtime(null, {modules: f});
          return [fault(() => mk(n => { throw new Error("/secret/" + n); }).evaluate(["get", "m", ["quote", "x"]])),
                  code(() => mk(n => { throw "str"; }).load_module("m")),
                  code(() => mk(n => { throw new Fault("div_zero", "x"); }).evaluate("m")),
                  code(() => mk(n => { throw new Fault("cancelled", "x"); }).evaluate("m"))];""")
        self.assertEqual(r[0][0], "module")
        self.assertNotIn("/secret", r[0][1])
        self.assertEqual(r[1:], ["module", "module", "cancelled"])

    # 5. DirectoryLoader reads no more than the source limit allows
    def test_directory_loader_reads_at_most_the_limit(self):
        from lisse.syntax import MAX_SOURCE
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "huge.lis"), "w") as f:
                f.write("let x = 1;" + " " * (MAX_SOURCE * 4))
            self.assertEqual(len(DirectoryLoader(d)("huge")), MAX_SOURCE + 1)
            self.assertEqual(code(lambda: Runtime(modules=DirectoryLoader(d)).run("huge.x")), "module")

    # 6. linear costs: declarations in a module, a long dependency chain, a wide namespace
    def test_many_declarations_desugar_linearly(self):
        from lisse.syntax import Parser
        from lisse.desugar import Desugar
        decls = []
        for part in range(4):
            src = "".join(f"let v{part}_{i} = {i};" for i in range(3000))
            decls += Parser(src).module()[1]
        t = time.time()
        e = Desugar().module(decls)
        self.assertLess(time.time() - t, 3)
        self.assertEqual(len(e[1]), 1)
        self.assertEqual(len(rt({}).evaluate(e)), 12000)

    def test_long_dependency_chain_is_linear(self):
        p = "m" + "x" * 1000
        name = lambda i: f"{p}{i:06d}"        # noqa: E731 (long names sharing a prefix: costly to compare)
        n = 15000
        mods = {name(i): {"lisse": 1, "module": {"x": ["get", name(i + 1), ["quote", "x"]]}} for i in range(n)}
        mods[name(n)] = {"lisse": 1, "module": {"x": 0}}
        r = Runtime(modules=DictLoader(mods))
        t = time.time()
        self.assertEqual(r.load_module(name(0)), {"x": 0})
        self.assertLess(time.time() - t, 6)        # about 1 s; quadratic, it was 18 s

    def test_wide_namespace_is_linear(self):
        n = 8000
        envl = {"lisse": 1, "module": {"x": 1}}
        r = Runtime(modules=lambda name: envl if name.startswith("n.m") and name.count(".") == 1 else None)
        t = time.time()
        self.assertEqual(len(r.evaluate(["list"] + [chain("n", [f"m{i}", "x"]) for i in range(n)])), n)
        self.assertLess(time.time() - t, 2.5)

    @unittest.skipIf(NODE is None, "node is not installed")
    def test_js_wide_namespace_and_long_chain_are_linear(self):
        r = js("""
          let n = 20000;
          const e = ["list"]; for (let i = 0; i < n; i++) e.push(["get", ["get", "n", ["quote", "m" + i]], ["quote", "x"]]);
          let rt = new L.runtime.Runtime(null, {modules: nm => nm.startsWith("n.m") && nm.split(".").length === 2
            ? env({x: 1}) : null});
          let t = Date.now();
          const len = rt.evaluate(e).length;
          const t_ns = Date.now() - t;
          n = 25000;
          const P = "m" + "x".repeat(1000), nm = i => P + String(i).padStart(6, "0");
          const mods = {}; for (let i = 0; i < n; i++) mods[nm(i)] = env({x: ["get", nm(i + 1), ["quote", "x"]]});
          mods[nm(n)] = env({x: 0});
          rt = new L.runtime.Runtime(null, {modules: L.modules.DictLoader(mods)});
          t = Date.now();
          const x = rt.load_module(nm(0)).get("x");
          return [len, t_ns, x, Date.now() - t];""")
        self.assertEqual([r[0], r[2]], [20000, 0])
        self.assertLess(r[1], 4000)      # about 0.5 s; pairwise, it was 10 s
        self.assertLess(r[3], 3000)      # under 1 s; a list for the active path, it was 6 s

    # 7a. module_dependencies reports only modules that loaded
    def test_dependencies_only_of_loaded_modules(self):
        r = rt({"a": "let x = b.x; let y = 1 / 0;", "b": "let x = 1;", "c": "let x = d.x;", "d": "let x = 1 / 0;"})
        self.assertEqual(code(lambda: r.run("a.x")), "div_zero")
        self.assertEqual(code(lambda: r.run("c.x")), "div_zero")
        self.assertEqual(r.module_dependencies(), {"b": []})

    @unittest.skipIf(NODE is None, "node is not installed")
    def test_js_dependencies_only_of_loaded_modules(self):
        r = js("""
          const mods = {a: env({x: ["get", "b", ["quote", "x"]], y: ["div", 1, 0]}), b: env({x: 1})};
          const rt = new L.runtime.Runtime(null, {modules: L.modules.DictLoader(mods)});
          return [code(() => rt.evaluate(["get", "a", ["quote", "x"]])), Array.from(rt.module_dependencies().keys())];""")
        self.assertEqual(r, ["div_zero", ["b"]])

    # 7b. load_module reports the conflict a program reading the path gets
    def test_load_module_reports_conflicts(self):
        r = rt({"a": "let x = 1;", "a.b": "let y = 1;", "c": "let x = 1;"})
        self.assertEqual(code(lambda: r.run("a.b.y")), "module")
        self.assertEqual(code(lambda: r.load_module("a.b")), "module")
        self.assertEqual(r.load_module("a"), {"x": 1})            # as the program `a.x`: no conflict
        self.assertEqual(code(lambda: r.load_module("c.d")), "module")      # no module c.d (c is no conflict)

    @unittest.skipIf(NODE is None, "node is not installed")
    def test_js_load_module_reports_conflicts(self):
        r = js("""
          const rt = new L.runtime.Runtime(null, {modules: L.modules.DictLoader({a: env({x: 1}), "a.b": env({y: 1})})});
          return [code(() => rt.load_module("a.b")), Array.from(rt.load_module("a").keys())];""")
        self.assertEqual(r, ["module", ["x"]])

    # 7c. (spec/modules.md §3) a namespace holds the modules the program names, so other fields are no_field
    def test_namespace_fields_not_named_are_no_field(self):
        m = {"a.b": "let f = 1;"}
        self.assertEqual(code(lambda: rt(m).run("[a.b.f, a.x]")), "no_field")
        self.assertEqual(code(lambda: rt(m).run("a.x")), "unbound")


if __name__ == "__main__":
    unittest.main()
