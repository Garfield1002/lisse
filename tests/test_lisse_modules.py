"""Stage 5: modules (spec/modules.md)."""

import os
import tempfile
import unittest

import lisse
from lisse import Fault, MockHost, Runtime, DictLoader, DirectoryLoader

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


if __name__ == "__main__":
    unittest.main()
