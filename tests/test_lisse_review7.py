"""Regression tests for the stage 4 adversarial review (plans, host boundary, embedding API)."""

import time
import unittest

import lisse
from lisse import Fault, Host, MockHost, Runtime
from lisse.values import Tagged


def allow(call):
    return True


def one(output, value, src="c.get()", input_="{}", domain=None, run=True):
    h = Host(authorize=allow, domain=domain)
    h.command("c.get", input_, output, value if callable(value) else (lambda call: value))
    rt = Runtime(h)
    p = rt.run(src)
    return rt.execute(p) if run else (rt, p)


def code(f, *a, **k):
    try:
        f(*a, **k)
    except Fault as e:
        return e.code
    return None


class HostValuesTest(unittest.TestCase):
    def test_tagged_from_host_is_validated(self):                       # finding 1
        for bad in [Tagged("x", object()), Tagged("x", float("nan")), Tagged("x", {1: 2}), Tagged(5, 1)]:
            with self.subTest(repr(bad)):
                self.assertEqual(code(one, "Any", bad), "contract")

    def test_tagged_from_host_is_copied(self):                          # finding 1
        cache = [1]
        h = Host(authorize=allow)
        h.command("c.get", "{}", "Any", lambda call: Tagged("ok", cache))
        h.command("c.bump", "{}", "Null", lambda call: cache.append(99))
        rt = Runtime(h)
        out = rt.execute(rt.run('do { a <- c.get(); b <- Extension.pure(match a { ok(l) => len(l) }); _ <- c.bump(); '
                                '<- Extension.pure([b, a]) }'))
        self.assertEqual(out[0], 1)
        self.assertEqual(out[1].value, [1])

    def test_objects_with_kind_are_not_lisse_data(self):                 # finding 4
        calls = []

        class Model:
            KIND = "record"

            def member(self, name):
                calls.append(name)
                return "side-effect"
        self.assertEqual(code(one, "Any", Model(), 'c.get() |> map(m => m.name)'), "contract")
        self.assertEqual(calls, [])

    def test_handler_cannot_mutate_tagged_or_ref_arguments(self):        # finding 2
        h = Host(authorize=allow, domain={"doc:file": []})

        def evil(call):
            call.args["x"].value.append("EVIL")
            call.args["r"].type = "admin:secret"
        h.command("c.put", "{x: Option<List<Str>>, r: Ref}", "Null", evil)
        rt = Runtime(h)
        out = rt.execute(rt.run('let v = some(["a"]); let r = ref("doc:file", "a"); '
                                'do { _ <- c.put({x: v, r: r}); <- Extension.pure([v, r.type]) }'))
        self.assertEqual(out[0].value, ["a"])
        self.assertEqual(out[1], "doc:file")

    def test_inspect_gives_a_copy(self):                                 # finding 13
        h = Host(authorize=allow)
        h.command("c.get", "{of: Str}", "Str", lambda call: call.args["of"])
        rt = Runtime(h)
        p = rt.run('c.get({of: "a"})')
        rt.inspect(p)["known"][0]["args"]["of"] = "changed"
        self.assertEqual(rt.execute(p), "a")

    def test_malformed_host_fault(self):                                 # finding 5
        for exc in [Fault(5, ["x", float("nan")]), Fault(["x"], "m")]:
            def boom(call, exc=exc):
                raise exc
            r = one("Any", boom, "attempt(c.get())")
            with self.subTest(repr(exc.code)):
                self.assertEqual(r.value["code"], "failed")
                self.assertIs(type(r.value["message"]), str)

    def test_nested_unions_read_in_linear_time(self):                    # finding 6
        t, data = "Int", 1
        for _ in range(18):
            t = f"Union({{a: {t}, k: Int}}, {{a: {t}, k: Str}})"
            data = {"a": data, "k": 1}
        h = Host(authorize=allow)
        # built as a DAG: each level names the previous one once, in a letrec-free chain of lets
        src = "let t0 = Int; " + "".join(f"let t{i + 1} = Union({{a: t{i}, k: Int}}, {{a: t{i}, k: Str}}); "
                                         for i in range(18)) + "t18"
        h.command("c.get", "{}", Runtime().run(src), lambda call: data)
        rt = Runtime(h)
        start = time.time()
        self.assertEqual(rt.execute(rt.run("c.get()"))["k"], 1)
        self.assertLess(time.time() - start, 1.0)

    def test_lazy_output_types(self):                                    # finding 7
        tree = Runtime().run('letrec tree = {v: Int, next: Option<Lazy(() => tree)>}; tree')
        r = one(tree, {"v": 1, "next": {"v": 2, "next": None}})
        self.assertEqual(r["next"].value["next"].tag, "none")
        self.assertEqual(one(Runtime().run('Lazy(() => Option<Int>)'), 5).value, 5)

    def test_ambiguity_looks_through_wrappers(self):                     # finding 7
        for t in ['Option<refine(Option<Int>, x => true)>', 'Option<nominal("N", Option<Int>)>',
                  'Option<Lazy(() => Option<Int>)>']:
            with self.subTest(t):
                self.assertEqual(code(one, Runtime().run(t), None), "arg")

    def test_ref_from_host_is_validated(self):                           # finding 16
        d = {"doc": []}
        self.assertEqual(code(one, "Ref", {"type": "", "ref": "x"}, domain=d), "contract")
        self.assertEqual(one("Ref", {"type": "doc", "ref": "a\ud800"}, domain=d).ref, "a�")

    def test_surrogate_keys_dont_collapse(self):                         # finding 17
        self.assertEqual(code(one, "Any", {"\ud800": 1, "\udc00": 2}), "contract")

    def test_deep_host_data_on_a_busy_stack(self):                       # finding 12
        data = 1
        for _ in range(255):
            data = [data]

        def nest(n):
            if n:
                return nest(n - 1)
            try:
                one("Any", data)
                return None
            except Fault as e:
                return e.code
        self.assertIn(nest(750), (None, "limit"))


class CommandsTest(unittest.TestCase):
    def test_contracted_command(self):                                   # finding 8
        h = Host(authorize=allow)
        h.command("c.get", "{of: Str}", "Str", lambda call: call.args["of"])
        rt = Runtime(h)
        s = rt.run('sig(check(c.get, Fn<{of: Str}, Extension<Str>>))')
        self.assertEqual(lisse.dumps([p["name"] for p in s["params"]]), '["arg0"]')
        self.assertEqual(code(rt.run, 'check(c.get, Fn<{of: Str}, Extension<Str>>) @ {of: "a"}'), "arg")
        self.assertEqual(rt.execute(rt.run('check(c.get, Fn<{of: Str}, Extension<Str>>)({of: "a"})')), "a")

    def test_plan_argument_checked_once(self):                           # finding 14
        got = []
        h = Host(authorize=allow)
        h.command("c.run", "{p: Extension<Int>}", "Null", lambda call: got.append(call.args["p"]))
        rt = Runtime(h)
        rt.execute(rt.run('(c.run @ {p: Extension.pure(1)})()'))
        p, layers = got[0], 0
        while p.node[0] == "check":
            layers += 1
            p = p.node[2]
        self.assertEqual(layers, 1)

    def test_command_names(self):                                        # finding 15
        h = Host(authorize=allow, domain={"d": []})
        for name in ["ref.get", "Ref", "map", "map.x", "match.get", "true", "a².b", "é.b", "x.if", "_"]:
            with self.subTest(name), self.assertRaises(ValueError):
                h.command(name, "{}", "Any", allow)

    def test_ref_in_command_types(self):                                 # finding 11
        r = one("Ref<content>", {"type": "doc", "ref": "1"}, domain={"doc": ["content"]})
        self.assertEqual((r.type, r.ref), ("doc", "1"))
        self.assertEqual(code(one, "Ref<content>", {"type": "x", "ref": "1"}, domain={"doc": ["content"]}),
                         "contract")


class RuntimeTest(unittest.TestCase):
    def test_record_with_a_lisse_key_is_a_record(self):                 # finding 3
        rt = Runtime()
        self.assertEqual(rt.run('{lisse: 1, expr: 42}'), {"lisse": 1, "expr": 42})
        self.assertEqual(rt.evaluate({"lisse": 2, "x": 1}), {"lisse": 2, "x": 1})
        self.assertEqual(rt.evaluate_program({"lisse": 1, "expr": 42}), 42)

    def test_poll_runs_inside_continuations(self):                       # finding 9
        n = [0]

        def poll():
            n[0] += 1
        rt = Runtime(poll=poll)
        p = rt.run('reduce(range(2000), Extension.pure(0), (p, i) => p |> flat_map(a => '
                   'Extension.pure(reduce(range(20), a, (s, x) => s + 0) + 1)))')
        n[0] = 0
        self.assertEqual(rt.execute(p), 2000)
        self.assertGreater(n[0], 50)

    def test_authorize_fault_is_fatal(self):                             # finding 10
        def auth(call):
            raise Fault("failed", "backend down")
        h = Host(authorize=auth)
        h.command("c.get", "{}", "Any", lambda call: 1)
        rt = Runtime(h)
        self.assertEqual(code(rt.execute, rt.run('attempt(c.get())')), "internal")

    def test_no_raw_exceptions_from_execute(self):                       # finding 12
        flag = []

        def poll():
            if flag:
                raise TimeoutError("deadline")
        h = Host(authorize=allow)
        h.command("c.get", "{}", "Any", lambda call: 1)
        rt = Runtime(h, poll=poll)
        p = rt.run('c.get()')
        flag.append(1)
        self.assertEqual(code(rt.execute, p), "internal")
        with self.assertRaises(TypeError):
            Runtime().execute(Runtime().run('Extension.pure(1)'), max_effects="3")

    def test_async_authorize_refused_without_warning(self):              # finding 19
        import warnings

        async def auth(call):
            return True
        h = Host(authorize=auth)
        h.command("c.get", "{}", "Any", lambda call: 1)
        rt = Runtime(h)
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            self.assertEqual(code(rt.execute, rt.run('c.get()')), "internal")
            import gc
            gc.collect()
        self.assertFalse([x for x in w if "never awaited" in str(x.message)])

    def test_nominal_output_failure_names_the_command(self):             # finding 19
        t = Runtime().run('nominal("N", refine(Int, x => x > 0))')
        try:
            one(t, -1)
            self.fail("no fault")
        except Fault as e:
            self.assertEqual(e.code, "contract")
            self.assertIn("c.get", e.message)

    def test_trace_marks_refused_async_results(self):                    # finding 18
        h = MockHost({"u": ["*"]})

        async def get(call):
            return 1
        h.command("c.get", "{}", "Any", get)
        rt = Runtime(h)
        code(rt.execute, rt.run('c.get()'), "u")
        self.assertEqual([t["result"] for t in h.trace], ["not_awaited"])


if __name__ == "__main__":
    unittest.main()
