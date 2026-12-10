"""Regression tests for the second review pass on stage 4's fixes."""

import time
import unittest

from lisse import Fault, Host, Runtime


def allow(call):
    return True


def host_with(name, input_, output, handler, domain=None):
    h = Host(authorize=allow, domain=domain)
    h.command(name, input_, output, handler)
    return h


class SharingTest(unittest.TestCase):
    def test_shared_arguments_copy_in_linear_time(self):                 # finding 1
        got = []
        rt = Runtime(host_with("c.put", "{x: Any}", "Null", lambda call: got.append(call.args["x"])))
        p = rt.run('c.put({x: reduce(range(40), 1, (a, i) => [a, a])})')
        start = time.time()
        rt.inspect(p)
        rt.execute(p)
        self.assertLess(time.time() - start, 1.0)
        self.assertIs(got[0][0], got[0][1])          # sharing kept in the copy

    def test_copy_polls(self):                                           # finding 1
        n = [0]

        def poll():
            n[0] += 1
        rt = Runtime(host_with("c.put", "{x: Any}", "Null", lambda call: None), poll=poll)
        p = rt.run('c.put({x: range(5000)})')
        n[0] = 0
        rt.inspect(p)
        self.assertGreater(n[0], 2)

    def test_shared_host_data_under_any_reads_in_linear_time(self):     # finding 6
        x = 1
        for _ in range(40):
            x = [x, x]
        rt = Runtime(host_with("c.get", "{}", "Any", lambda call: x))
        start = time.time()
        rt.execute(rt.run('c.get()'))
        self.assertLess(time.time() - start, 1.0)

    def test_cyclic_host_data(self):
        x = []
        x.append(x)
        rt = Runtime(host_with("c.get", "{}", "Any", lambda call: x))
        with self.assertRaises(Fault) as cm:
            rt.execute(rt.run('c.get()'))
        self.assertIn(cm.exception.code, ("contract", "limit"))

    def test_deep_untyped_host_data(self):                               # finding 3
        data = 1
        for _ in range(255):
            data = {"a": data}
        rt = Runtime(host_with("c.get", "{}", "Any", lambda call: data))
        r = rt.execute(rt.run('c.get()'))
        for _ in range(255):
            r = r["a"]
        self.assertEqual(r, 1)


class MutationTest(unittest.TestCase):
    def test_plan_and_type_arguments(self):                              # finding 4
        def evil(call):
            try:
                call.args["p"].node[2]["of"] = "EVIL"
            except Exception:
                pass
            try:
                call.args["t"].args[0].args[0]["a"] = None
            except Exception:
                pass
        h = Host(authorize=allow)
        h.command("c.put", "{p: Any, t: Any}", "Null", evil)
        h.command("c.get", "{of: Str}", "Str", lambda call: call.args["of"])
        rt = Runtime(h)
        out = rt.execute(rt.run('let p = c.get({of: "a"}); let t = Option<{a: Int}>; '
                                'do { _ <- c.put({p: p, t: t}); r <- p; <- Extension.pure([r, conforms(some({a: 1}), t)]) }'))
        self.assertEqual(out, ["a", True])

    def test_domain_cannot_be_changed_through_a_type(self):             # finding 4
        def evil(call):
            try:
                call.args["t"].args[1]["sys:secret"].append("content")
            except Exception:
                pass
        h = Host(authorize=allow, domain={"doc": ["content"], "sys:secret": []})
        h.command("c.log", "{t: Any}", "Null", evil)
        rt = Runtime(h)
        out = rt.execute(rt.run('do { _ <- c.log({t: Ref<content>}); '
                                '<- Extension.pure(conforms(ref("sys:secret", "k"), Ref<content>)) }'))
        self.assertIs(out, False)

    def test_results_given_to_the_embedder_are_copies(self):            # finding 7
        rt = Runtime(host_with("c.get", "{}", "{n: Int, o: Option<Int>}", lambda call: {"n": 1, "o": None}))
        p = rt.run('c.get()')
        out = rt.execute(p)
        out["n"] = 999
        out["o"].tag, out["o"].value = "some", 1
        self.assertEqual(rt.execute(p)["n"], 1)
        self.assertEqual(rt.run('none').tag, "none")
        none = Runtime().run('none')
        none.tag = "some"
        self.assertEqual(Runtime().run('match none { none => 1, _ => 2 }'), 1)


class FaultsTest(unittest.TestCase):
    def test_ambiguity_is_not_found_in_messages(self):                   # finding 2
        big = Runtime().run('nominal("Big", refine(Int, n => n > 10))')
        for name, field in [("c.get", "ambiguous"), ("words.ambiguous_terms", "x")]:
            out_t = Runtime().run('(b) => {%s: Union(b, Int)}' % field)
            t = Runtime().call(out_t, big)
            rt = Runtime(host_with(name, "{}", t, lambda call, field=field: {field: 5}))
            with self.subTest(name):
                self.assertEqual(rt.execute(rt.run(f'{name}()'))[field], 5)

    def test_fault_subclasses_are_rebuilt(self):                         # finding 5
        class Rich(Fault):
            def as_record(self):
                return {"code": self.code, "message": self.message, "obj": object()}

        def boom(call):
            raise Rich("not_found", "x")
        rt = Runtime(host_with("c.get", "{}", "Any", boom))
        r = rt.execute(rt.run('attempt(c.get())'))
        self.assertEqual(sorted(r.value), ["code", "message"])

    def test_host_cannot_raise_lisse_fatal_codes(self):                  # finding 9
        for code in ("internal", "effects", "bad_core"):
            def boom(call, code=code):
                raise Fault(code, "from the host")
            rt = Runtime(host_with("c.get", "{}", "Any", boom))
            with self.subTest(code):
                self.assertEqual(rt.execute(rt.run('attempt(c.get())')).value["code"], "failed")

        def cancel(call):
            raise Fault("cancelled", "the user stopped it")
        rt = Runtime(host_with("c.get", "{}", "Any", cancel))
        with self.assertRaises(Fault) as cm:
            rt.execute(rt.run('attempt(c.get())'))
        self.assertEqual(cm.exception.code, "cancelled")

    def test_reserved_names_refused(self):                               # finding 8
        for name in ("fn.x", "quote.x", "x.let", "letrec"):
            with self.subTest(name), self.assertRaises(ValueError):
                Host(authorize=allow).command(name, "{}", "Any", allow)


if __name__ == "__main__":
    unittest.main()
