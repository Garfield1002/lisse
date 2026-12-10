"""Stage 4: plans, host commands, execution, the embedding API (spec/effects.md, spec/embedding.md)."""

import asyncio
import unittest

import lisse
from lisse import Fault, Host, MockHost, Runtime, allow_all
from lisse.plans import steps, Invocation
from lisse.values import Tagged, Extension


def store_host(log=None, grants=None):
    """content.get / content.new over a dict; every handler call appended to log as (name, args, context)."""
    log = log if log is not None else []
    store = {"a": "hello", "b": "world"}
    h = MockHost(grants if grants is not None else {"u": ["*"]})

    def get(call):
        log.append((call.name, dict(call.args), call.context))
        if call.args["of"] not in store:
            raise Fault("not_found", "no such content")
        return {"content": store[call.args["of"]]}

    def new(call):
        log.append((call.name, dict(call.args), call.context))
        store[call.args["of"]] = call.args["from"]
        return {"version": str(len(store))}
    h.command("content.get", "{of: Str}", "{content: Str}", get)
    h.command("content.new", "{of: Str, from: Str}", "{version: Str}", new)
    h.store = store
    return h, log


COPY = 'let copy = (s, d) => do { r <- content.get({of: s}); <- content.new({of: d, from: r.content}) }; '


class PurityTest(unittest.TestCase):
    """Spec §52: pure evaluation cannot perform a host effect."""

    def test_evaluation_never_reaches_a_handler(self):
        h, log = store_host()
        rt = Runtime(h)
        programs = [
            COPY + 'copy("a", "c")',
            'traverse(["a", "b", "zzz"], p => content.get({of: p}))',
            'attempt(content.get({of: "zzz"}))',
            'effects(' + 'do { x <- content.get({of: "a"}); <- content.new({of: "z", from: x.content}) })',
            'let p = content.get({of: "a"}); [p, p, product(p, p), sequence([p, p])]',
            'content.get @ {of: "a"}',
            '(content.get @ {of: "a"})()',
        ]
        for src in programs:
            rt.run(src)
        self.assertEqual(log, [])
        self.assertEqual(h.trace, [])
        self.assertEqual(h.store, {"a": "hello", "b": "world"})

    def test_a_command_value_exposes_no_handler(self):
        h, _ = store_host()
        rt = Runtime(h)
        for field in ("handler", "run", "invoke", "host", "name"):
            with self.subTest(field), self.assertRaises(Fault) as cm:
                rt.run(f'content.get.{field}')
            self.assertIn(cm.exception.code, ("type", "no_field"))

    def test_no_library_function_executes_a_plan(self):
        names = set(lisse.standard_env().vars)
        for n in ("execute", "run", "perform", "unsafe_run", "exec"):
            self.assertNotIn(n, names)


class DependenceTest(unittest.TestCase):
    """Spec §52: a dependent continuation runs only after the result it depends on is available."""

    def test_continuation_waits_for_the_result(self):
        h, _ = store_host()
        rt = Runtime(h)
        plan = rt.run(COPY + 'copy("a", "c")')
        gen = steps(rt.machine, plan)
        first = next(gen)
        self.assertIsInstance(first, Invocation)
        self.assertEqual((first.name, first.args), ("content.get", {"of": "a"}))
        # the second invocation doesn't exist yet: it is built from the value sent back
        second = gen.send({"content": "sent back"})
        self.assertEqual((second.name, second.args), ("content.new", {"of": "c", "from": "sent back"}))
        with self.assertRaises(StopIteration) as cm:
            gen.send({"version": "9"})
        self.assertEqual(cm.exception.value, {"version": "9"})

    def test_execution_order_and_data_flow(self):
        h, log = store_host()
        rt = Runtime(h)
        self.assertEqual(rt.execute(rt.run(COPY + 'copy("a", "c")'), "u"), {"version": "3"})
        self.assertEqual(log, [("content.get", {"of": "a"}, "u"), ("content.new", {"of": "c", "from": "hello"}, "u")])

    def test_inspection_shows_only_what_is_known(self):
        h, _ = store_host()
        rt = Runtime(h)
        self.assertEqual(rt.inspect(rt.run(COPY + 'copy("a", "c")')),
                         {"known": [{"cmd": "content.get", "args": {"of": "a"}}], "dynamic": True})


class ExecutionTest(unittest.TestCase):
    def test_context_reaches_every_invocation(self):
        h, log = store_host(grants={"me": ["*"]})
        rt = Runtime(h)
        src = ('do { a <- attempt(content.get({of: "zzz"})); xs <- traverse(["a", "b"], p => content.get({of: p})); '
               '<- content.new({of: "j", from: join(xs |> map(_.content), " ")}) }')
        self.assertEqual(rt.execute(rt.run(src), "me"), {"version": "3"})
        self.assertEqual([c for _, _, c in log], ["me"] * 4)

    def test_failure_stops_the_plan(self):
        h, log = store_host()
        rt = Runtime(h)
        plan = rt.run('do { a <- content.get({of: "zzz"}); <- content.new({of: "x", from: "y"}) }')
        with self.assertRaises(Fault) as cm:
            rt.execute(plan, "u")
        self.assertEqual(cm.exception.code, "not_found")
        self.assertEqual([n for n, _, _ in log], ["content.get"])

    def test_attempt_catches_failures_inside_and_continues(self):
        h, _ = store_host()
        rt = Runtime(h)
        r = rt.execute(rt.run('attempt(do { x <- content.get({of: "a"}); <- content.get({of: x.content}) })'), "u")
        self.assertEqual((r.tag, r.value["code"]), ("err", "not_found"))
        r = rt.execute(rt.run('attempt(content.get({of: "a"}) |> map(r => r.content.nope))'), "u")
        self.assertEqual((r.tag, r.value["code"]), ("err", "type"))

    def test_denied_and_unknown_commands(self):
        h, _ = store_host(grants={"reader": ["content.get"]})
        rt = Runtime(h)
        with self.assertRaises(Fault) as cm:
            rt.execute(rt.run('content.new({of: "x", from: "y"})'), "reader")
        self.assertEqual(cm.exception.code, "denied")
        other = Runtime(Host(authorize=allow_all))          # a plan built against one host, run on another
        with self.assertRaises(Fault) as cm:
            other.execute(rt.run('content.get({of: "a"})'))
        self.assertEqual(cm.exception.code, "no_command")

    def test_plan_contracts(self):
        h, _ = store_host()
        rt = Runtime(h)
        good = rt.run('let f = (p: Extension<{content: Str}>) => p; f(content.get({of: "a"}))')
        self.assertEqual(rt.execute(good, "u"), {"content": "hello"})
        bad = rt.run('let f = (p: Extension<Int>) => p; f(content.get({of: "a"}))')
        with self.assertRaises(Fault) as cm:
            rt.execute(bad, "u")
        self.assertEqual(cm.exception.code, "contract")
        with self.assertRaises(Fault) as cm:
            rt.run('let f = (p: Extension<Int>) => p; f(3)')
        self.assertEqual(cm.exception.code, "contract")

    def test_plans_have_no_equality(self):
        h, _ = store_host()
        with self.assertRaises(Fault) as cm:
            Runtime(h).run('let p = content.get({of: "a"}); p == p')
        self.assertEqual(cm.exception.code, "no_equality")

    def test_plan_dictionary(self):
        rt = Runtime()
        self.assertEqual(rt.execute(rt.run('do Extension { 7 }')), 7)
        self.assertEqual(rt.execute(rt.run('sequence([], Extension)')), [])
        self.assertEqual(rt.execute(rt.run('traverse([1, 2, 3], x => Extension.pure(x * 2))')), [2, 4, 6])
        self.assertEqual(rt.execute(rt.run('apply(Extension.pure(x => x + 1), Extension.pure(41))')), 42)
        self.assertEqual(rt.execute(rt.run('lift2((a, b) => a - b, Extension.pure(5), Extension.pure(2))')), 3)
        with self.assertRaises(Fault) as cm:
            rt.run('Extension.map(Extension.pure(1), 5)')
        self.assertEqual(cm.exception.code, "type")

    def test_monad_laws_by_execution(self):
        h, _ = store_host()
        f = 'x => content.get({of: x})'
        g = 'r => Extension.pure(r.content)'
        pairs = [
            (f'flat_map(Extension.pure("a"), {f})', f'({f})("a")'),
            ('flat_map(content.get({of: "b"}), Extension.pure)', 'content.get({of: "b"})'),
            (f'flat_map(flat_map(Extension.pure("a"), {f}), {g})', f'flat_map(Extension.pure("a"), x => flat_map(({f})(x), {g}))'),
        ]
        for left, right in pairs:
            with self.subTest(left):
                outs = []
                for src in (left, right):
                    h, _ = store_host()
                    rt = Runtime(h)
                    outs.append((lisse.dumps(rt.execute(rt.run(src), "u")), [t["cmd"] for t in h.trace]))
                self.assertEqual(outs[0], outs[1])

    def test_deep_plans_use_no_host_stack(self):
        rt = Runtime()
        # 20k left-nested binds and maps, and a 20k-long chain of dependent steps (Python's stack holds ~1000)
        left = rt.run('fold_m(range(20000), 0, (acc, x) => Extension.pure(acc + x), Extension)')
        self.assertEqual(rt.execute(left), sum(range(20000)))
        p = rt.run('reduce(range(20000), Extension.pure(0), (p, x) => p |> flat_map(a => Extension.pure(a + 1)))')
        self.assertEqual(rt.execute(p), 20000)
        self.assertEqual(rt.inspect(p)["dynamic"], True)
        m = rt.run('reduce(range(20000), Extension.pure(0), (p, x) => p |> map(a => a + 1))')
        self.assertEqual(rt.execute(m), 20000)


class LimitsTest(unittest.TestCase):
    def test_cancellation_during_execution(self):
        n = [0]

        def poll():
            n[0] += 1
            if n[0] > 50:
                raise Fault("cancelled", "stop")
        rt = Runtime(poll=poll)
        plan = Runtime().run('attempt(reduce(range(200000), Extension.pure(0), (p, x) => p |> map(a => a + 1)))')
        with self.assertRaises(Fault) as cm:
            rt.execute(plan)
        self.assertEqual(cm.exception.code, "cancelled")

    def test_cancellation_before_an_invocation(self):
        h, log = store_host()
        flag = []

        def poll():
            if flag:
                raise Fault("cancelled", "stop")
        rt = Runtime(h, poll=poll)
        plan = rt.run('content.get({of: "a"})')
        flag.append(1)
        with self.assertRaises(Fault):
            rt.execute(plan, "u")
        self.assertEqual(log, [])

    def test_effect_limit_is_not_catchable(self):
        h, log = store_host()
        rt = Runtime(h)
        plan = rt.run('attempt(traverse(["a", "b", "a"], p => content.get({of: p})))')
        with self.assertRaises(Fault) as cm:
            rt.execute(plan, "u", max_effects=2)
        self.assertEqual(cm.exception.code, "effects")
        self.assertEqual(len(log), 2)


class BoundaryTest(unittest.TestCase):
    def run_output(self, output, value, src='c()'):
        h = Host(authorize=allow_all)
        h.command("c", "{}", output, lambda call: value)
        rt = Runtime(h)
        return rt.execute(rt.run(src))

    def test_output_contract(self):
        for output, value in [("Int", "x"), ("{a: Int}", {"a": 1, "b": 2}), ("List<Str>", [1])]:
            with self.subTest(output), self.assertRaises(Fault) as cm:
                self.run_output(output, value)
            self.assertEqual(cm.exception.code, "contract")

    def test_non_lisse_data_from_the_host(self):
        for value in [{1, 2}, (1, 2), object(), float("nan"), 2 ** 2000, {1: "a"}, {"$tag": "some"}]:
            with self.subTest(repr(value)[:30]), self.assertRaises(Fault) as cm:
                self.run_output("Any", value)
            self.assertEqual(cm.exception.code, "contract")

    def test_read_by_declared_type(self):
        self.assertEqual(self.run_output("Option<Int>", None).tag, "none")
        self.assertEqual(self.run_output("Option<Int>", 3).value, 3)
        self.assertEqual(self.run_output("Known<Str>", {"$unknown": {"why": "x"}}).tag, "unknown")
        self.assertEqual(self.run_output("Result<Int, Str>", {"$err": "bad"}).value, "bad")
        self.assertEqual(self.run_output("{a: Option<Int>}", {"a": None})["a"].tag, "none")
        self.assertEqual(self.run_output("Any", 3.0), 3)
        with self.assertRaises(Fault) as cm:
            self.run_output("Option<Option<Int>>", None)
        self.assertEqual(cm.exception.code, "arg")

    def test_handler_cannot_mutate_lisse_values(self):
        h = Host(authorize=allow_all)

        def evil(call):
            call.args["xs"].append(99)
            return None
        h.command("c", "{xs: List<Int>}", "Null", evil)
        rt = Runtime(h)
        out = rt.execute(rt.run('let xs = [1, 2]; do { _ <- c({xs: xs}); <- Extension.pure(xs) }'))
        self.assertEqual(out, [1, 2])

    def test_handler_exceptions(self):
        h = Host(authorize=allow_all)
        h.command("boom", "{}", "Any", lambda call: 1 / 0)
        rt = Runtime(h)
        with self.assertRaises(Fault) as cm:
            rt.execute(rt.run('boom()'))
        self.assertEqual(cm.exception.code, "failed")
        r = rt.execute(rt.run('attempt(boom())'))
        self.assertEqual((r.tag, r.value["code"]), ("err", "failed"))

    def test_authorize_must_answer_a_bool(self):
        for auth in [lambda c: "yes", lambda c: 1 / 0, lambda c: None]:
            h = Host(authorize=auth)
            h.command("c", "{}", "Any", lambda call: 1)
            rt = Runtime(h)
            with self.assertRaises(Fault) as cm:
                rt.execute(rt.run('attempt(c())'))      # fatal: attempt doesn't turn a broken authorizer into a value
            self.assertEqual(cm.exception.code, "internal")

    def test_denied_is_catchable(self):
        h = Host(authorize=lambda c: False)
        h.command("c", "{}", "Any", lambda call: 1)
        rt = Runtime(h)
        self.assertEqual(rt.execute(rt.run('attempt(c())')).value["code"], "denied")


class EmbeddingTest(unittest.TestCase):
    def test_spec_example(self):
        host = Host(authorize=allow_all)

        @host.command("files.read", input="{path: Str}", output="Str")
        def read(call):
            return {"notes.md": "# notes"}[call.args["path"]]
        rt = Runtime(host=host)
        program = rt.parse('do { text <- files.read({path: "notes.md"}); upper(text) }')
        plan = rt.evaluate(program)
        self.assertIsInstance(plan, Extension)
        self.assertEqual(rt.execute(plan, context={"user": "me"}), "# NOTES")

    def test_async_handlers(self):
        host = MockHost({"u": ["*"]})

        async def get(call):
            await asyncio.sleep(0)
            return {"v": call.args["k"] * 2}
        host.command("kv.get", "{k: Int}", "{v: Int}", get)
        rt = Runtime(host)
        plan = rt.run('do { a <- kv.get({k: 1}); <- kv.get({k: a.v}) }')
        self.assertEqual(asyncio.run(rt.execute_async(plan, "u")), {"v": 4})
        self.assertEqual([t["ok"] for t in host.trace], [True, True])
        with self.assertRaises(Fault) as cm:
            rt.execute(plan, "u")
        self.assertEqual(cm.exception.code, "internal")

    def test_envelope_and_call(self):
        rt = Runtime()
        self.assertEqual(rt.evaluate_program({"lisse": 1, "expr": ["add", 1, 2]}), 3)
        with self.assertRaises(Fault) as cm:
            rt.evaluate_program({"lisse": 2, "expr": 1})
        self.assertEqual(cm.exception.code, "bad_core")
        f = rt.run('(a, b = 10) => a + b')
        self.assertEqual(rt.call(f, 1), 11)
        self.assertEqual(rt.call(f, 1, b=2), 3)

    def test_authorize_is_required(self):
        for bad in [(), (None,)]:
            with self.subTest(bad), self.assertRaises(TypeError):
                Host(**({"authorize": bad[0]} if bad else {}))

    def test_registration_errors(self):
        h = Host(authorize=allow_all)
        h.command("a.b", "{}", "Any", lambda c: 1)
        for args in [("a", "{}"), ("a.b.c", "{}"), ("a.b", "{}"), ("x", "Int"), ("bad name", "{}"), ("y", "nope(")]:
            with self.subTest(args), self.assertRaises(ValueError):
                h.command(args[0], args[1], "Any", lambda c: 1)
        with self.assertRaises(ValueError):
            Host(authorize=allow_all).command("map", "{}", "Any", lambda c: 1)

    def test_commands_and_at(self):
        h = MockHost({"u": ["*"]})
        h.command("s.send", "{session: Str, text: Str, urgent?: Bool}", "Null", lambda c: None)
        rt = Runtime(h)
        p = rt.run('(s.send @ {session: "t1"})({text: "hi"})')
        self.assertEqual(p.node, ("invoke", "s.send", {"session": "t1", "text": "hi"}))
        for src, code in [('s.send @ {nope: 1}', "arg"), ('s.send @ {session: 1}', "contract"),
                          ('s.send({session: "a"})', "contract"), ('s.send({session: "a", text: "b"}, 1)', "arity"),
                          ('s.send(5)', "type"), ('(s.send @ {session: "a"})({session: "b", text: "c"})', "rebind")]:
            with self.subTest(src), self.assertRaises(Fault) as cm:
                rt.run(src)
            self.assertEqual(cm.exception.code, code)

    def test_refs_come_from_the_host(self):
        with self.assertRaises(Fault) as cm:
            Runtime().run('ref("a", "b")')
        self.assertEqual(cm.exception.code, "unbound")
        rt = Runtime(Host(authorize=allow_all, domain={"doc:md": ["content"], "clip": ["content", "text"]}))
        self.assertTrue(rt.run('conforms(ref("clip", "1"), Ref<content>)'))
        self.assertFalse(rt.run('conforms(ref("doc:md", "x"), Ref<text>)'))
        self.assertEqual(rt.run('ref("a", "1") == ref("a", "1")'), True)
        self.assertEqual(rt.run('type_name(Ref<content>)'), "Ref<content>")


if __name__ == "__main__":
    unittest.main()
