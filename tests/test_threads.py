"""Runtime.unregister (spec/extension.md §2.1) and a runtime used from several threads (spec/embedding.md §6)."""
import shutil
import threading
import time
import unittest

import lisse
from lisse import Provider
from lisse.host import RefValue


def counter(id_="t.count", ns="ctr", hook=None):
    """A provider with an operation, a pure function, a resource type and an interface implementation."""
    p = Provider(id_, namespace=ns)
    p.resource_type("Counter_" + ns)
    calls = []

    @p.effect(input="{n: Int}", output="Int", authorization={"action": ns + ".add"})
    def add(ctx, n):
        calls.append(n)
        if hook is not None:
            hook(ctx, n)
        return n + 1

    @p.effect(input="{of: Ref<Counter_%s>}" % ns, output="Str", authorization={"action": ns + ".read", "target": "of"})
    def read(ctx, of):
        return ns + ":" + of.ref

    @p.pure(input="{x: Int}", output="Int")
    def double(x):
        return 2 * x

    p.implements("Counter_" + ns, "t:Readable", {"read": "read"})
    p.calls = calls
    return p


def fresh(*providers):
    rt = lisse.Runtime()
    for p in providers:
        rt.register(p)
    return rt, rt.create_context("alice", "auth.allow_all")


class Unregister(unittest.TestCase):
    def test_everything_it_added_goes(self):
        p = counter()
        rt, ctx = fresh(p)
        rt.prefer("t:Readable", "Counter_ctr", "t.count")
        grant = rt.grant("t.count", "add", "auth.allow_all")
        self.assertEqual(rt.execute(rt.run("ctr.add({n: 1})"), context=ctx), 2)
        self.assertEqual(rt.run("ctr.double(4)"), 8)
        held = rt.run("ctr.double")                   # a value holding its pure function
        self.assertIs(rt.unregister("t.count"), p)
        self.assertEqual(rt.providers, {})
        with self.assertRaises(lisse.Fault) as f:
            rt.execute(rt.run("ctr.add({n: 1})"), context=ctx)
        self.assertIn(f.exception.code, ("no_command", "unbound"))
        self.assertNotIn("ctr", rt._env)
        self.assertNotIn("Counter_ctr", rt.rtypes)
        self.assertEqual(rt.registry.impls, {})
        self.assertEqual(rt.registry.prefer, {})
        self.assertEqual(rt.grants, {})
        self.assertEqual(_raises(lambda: rt.call(held, 3)).code, "no_command")
        self.assertEqual(grant.policy({"action": "x"}), "deny")         # its grant's context denies from now on
        # registered again (a new version): everything is back
        rt.register(counter())
        self.assertEqual(rt.execute(rt.run("ctr.add({n: 1})"), context=ctx), 2)

    def test_unknown_id(self):
        rt, _ = fresh(counter())
        with self.assertRaises(ValueError):
            rt.unregister("t.nothing")
        with self.assertRaises(ValueError):
            rt.unregister(None)

    def test_a_plan_built_before_faults_no_command(self):
        rt, ctx = fresh(counter())
        plan = rt.run("ctr.add({n: 1})")
        rt.unregister("t.count")
        self.assertEqual(_raises(lambda: rt.execute(plan, context=ctx)).code, "no_command")

    def test_refused_while_an_execution_that_used_it_runs(self):
        out = {}

        def hook(ectx, n):
            for pid in ("t.count", "t.other"):
                try:
                    rt.unregister(pid)
                    out[pid] = "ok"
                except ValueError as e:
                    out[pid] = str(e)
        rt, ctx = fresh(counter(hook=hook), counter("t.other", "other"))
        self.assertEqual(rt.execute(rt.run("ctr.add({n: 1})"), context=ctx), 2)
        self.assertIn("in use by 1 execution", out["t.count"])         # this execution invoked it
        self.assertEqual(out["t.other"], "ok")                         # this one never did
        self.assertEqual(list(rt.providers), ["t.count"])
        rt.unregister("t.count")                                       # the execution has ended
        self.assertEqual(rt.providers, {})

    def test_an_execution_that_used_it_and_failed_releases_it(self):
        rt, ctx = fresh(counter())
        self.assertEqual(_raises(lambda: rt.execute(rt.run('do Extension { x <- ctr.add({n: 1}); '
                                                             '<- Extension.pure(fail({code: "boom"})) }'), context=ctx)).code, "boom")
        rt.unregister("t.count")

    def test_atomic_when_another_provider_needs_it(self):
        p = counter()
        q = Provider("t.uses", namespace="uses")
        q.composites = {"twice": "let d = ctr.double; x => d(x)"}   # reads count at the top level
        rt, ctx = fresh(p, q)
        before = (dict(rt.providers), rt._t)
        with self.assertRaises(Exception):
            rt.unregister("t.count")
        self.assertEqual((dict(rt.providers), rt._t), before)          # nothing changed
        self.assertEqual(rt.execute(rt.run("ctr.add({n: 1})"), context=ctx), 2)

    def test_context_lifetime_handles_are_released(self):
        rt = lisse.Runtime()
        jobs = Provider("t.jobs", namespace="jobs")
        released = []
        jobs.resource_type("Job", runtime=True, release=released.append)

        @jobs.effect(input="{}", output="Ref<Job>", authorization={"action": "job.start"})
        def start(ctx):
            return RefValue("Job", 7)
        rt.register(jobs)
        ctx = rt.create_context("alice", "auth.allow_all")
        rt.execute(rt.run('do Extension { j <- jobs.start({}); <- handle.promote(j) }'), context=ctx)
        self.assertEqual(released, [])
        rt.unregister("t.jobs")
        self.assertEqual(released, [7])
        self.assertEqual(rt.table.entries, {})
        ctx.close()                                                     # nothing released twice
        self.assertEqual(released, [7])

    def test_modules_are_reset(self):
        rt = lisse.Runtime(modules=lisse.DictLoader({"m": "let x = ctr.double(2);"}))
        rt.register(counter())
        self.assertEqual(rt.load_module("m"), {"x": 4})
        rt.unregister("t.count")
        self.assertIn("in module m", _raises(lambda: rt.load_module("m")).message)   # read again: ctr is gone


def _raises(f):
    try:
        f()
    except lisse.Fault as e:
        return e
    raise AssertionError("no fault")


class Threads(unittest.TestCase):
    THREADS = 8
    ROUNDS = 60

    def _run_threads(self, work, n=None):
        errors, barrier = [], threading.Barrier(n or self.THREADS)

        def body(i):
            try:
                barrier.wait()
                work(i)
            except BaseException as e:      # noqa: BLE001 (reported below)
                errors.append(e)
        ts = [threading.Thread(target=body, args=(i,)) for i in range(n or self.THREADS)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(120)
        self.assertEqual(errors, [])

    def test_concurrent_runs_and_executions(self):
        p = counter()
        rt, ctx = fresh(p)
        rt.register(counter("t.other", "other"))
        src = ('do Extension { a <- ctr.add({n: %d}); b <- other.add({n: a}); '
               'r <- ctr.read({of: resource.ref("Counter_ctr", "k%d")}); '
               'xs <- sequence([ctr.add({n: 1}), ctr.add({n: 2})]); <- Extension.pure({b: b, r: r, xs: xs, '
               'd: ctr.double(b), s: sum(map(range(0, 200), i => i))}) }')

        def work(i):
            for k in range(self.ROUNDS):
                n = i * 1000 + k
                got = rt.execute(rt.run(src % (n, n)), context=ctx, max_effects=100)
                self.assertEqual(got, {"b": n + 2, "r": "ctr:k%d" % n, "xs": [2, 3], "d": 2 * (n + 2),
                                       "s": 19900})
        self._run_threads(work)
        self.assertEqual(len(p.calls), self.THREADS * self.ROUNDS * 3)
        self.assertEqual(rt._live, set())

    def test_concurrent_async_executions_on_several_loops(self):
        import asyncio
        rt, ctx = fresh(counter())

        def work(i):
            async def main():
                rs = await asyncio.gather(*[rt.execute_async(rt.run("ctr.add({n: %d})" % (i * 100 + k)),
                                                             context=ctx) for k in range(20)])
                self.assertEqual(rs, [i * 100 + k + 1 for k in range(20)])
            asyncio.run(main())
        self._run_threads(work)

    def test_modules_load_once_across_threads(self):
        asked = []

        def loader(name):
            asked.append(name)
            time.sleep(0.01)                # widen the window two threads would both load in
            return {"a": "let x = b.y + 1;", "b": "let y = 41;"}.get(name)
        rt = lisse.Runtime(modules=loader)

        def work(i):
            for _ in range(10):
                self.assertEqual(rt.run("a.x"), 42)
        self._run_threads(work)
        self.assertEqual(sorted(asked), sorted(set(asked)))          # each name asked of the loader once
        self.assertIn("a", asked)
        self.assertEqual(rt.module_dependencies(), {"a": ["b"], "b": []})

    def test_exported_handle_numbers_are_unique(self):
        rt, _ = fresh(counter())
        ids, lock = [], threading.Lock()

        def work(i):
            mine = [rt.table.next_id() for _ in range(20000)]
            with lock:
                ids.extend(mine)
        self._run_threads(work)
        self.assertEqual(len(set(ids)), len(ids))

    def test_promoted_handles_across_threads(self):
        rt = lisse.Runtime()
        jobs = Provider("t.jobs", namespace="jobs")
        released, n, lock = [], [0], threading.Lock()
        jobs.resource_type("Job", runtime=True, release=released.append)

        @jobs.effect(input="{}", output="Ref<Job>", authorization={"action": "job.start"})
        def start(ctx):
            with lock:
                n[0] += 1
                return RefValue("Job", n[0])
        rt.register(jobs)
        ctxs = [rt.create_context("u%d" % i, "auth.allow_all") for i in range(self.THREADS)]

        def work(i):
            for _ in range(30):
                rt.execute(rt.run('do Extension { j <- jobs.start({}); <- handle.promote(j) }'), context=ctxs[i])
                rt.execute(rt.run('jobs.start({})'), context=ctxs[i])          # released at its end
        self._run_threads(work)
        self.assertEqual(len(released), self.THREADS * 30)
        self.assertEqual(len(rt.table.entries), self.THREADS * 30)
        for c in ctxs:
            c.close()
        self.assertEqual(sorted(released), list(range(1, self.THREADS * 60 + 1)))

    def test_register_and_unregister_race_executions(self):
        """Executions of a stable provider on several threads while another thread registers and unregisters a
        second one (and others try to use it): every execution gives the right answer, or, for the moving provider,
        a clean no_command; unregister is refused only while an execution that used it runs."""
        stable = counter()
        rt, ctx = fresh(stable)
        stop = threading.Event()
        seen = {"refused": 0, "gone": 0, "ok": 0, "cycles": 0}
        lock = threading.Lock()

        def churn():
            while not stop.is_set():
                rt.register(counter("t.moving", "moving"))
                time.sleep(0.0005)
                while True:
                    try:
                        rt.unregister("t.moving")
                        break
                    except ValueError as e:
                        self.assertIn("in use", str(e))
                        with lock:
                            seen["refused"] += 1
                        time.sleep(0.0001)
                with lock:
                    seen["cycles"] += 1

        def work(i):
            for k in range(self.ROUNDS):
                n = i * 1000 + k
                self.assertEqual(rt.execute(rt.run("ctr.add({n: %d})" % n), context=ctx), n + 1)
                self.assertEqual(rt.run("ctr.double(%d)" % n), 2 * n)
                try:
                    r = rt.execute(rt.run("moving.add({n: %d})" % n), context=ctx)
                    self.assertEqual(r, n + 1)
                    with lock:
                        seen["ok"] += 1
                except lisse.Fault as f:
                    self.assertIn(f.code, ("no_command", "unbound"), f.message)
                    with lock:
                        seen["gone"] += 1
        t = threading.Thread(target=churn)
        t.start()
        try:
            self._run_threads(work)
        finally:
            stop.set()
            t.join(60)
        self.assertGreater(seen["cycles"], 0)
        self.assertEqual(seen["ok"] + seen["gone"], self.THREADS * self.ROUNDS)
        self.assertEqual(rt._live, set())
        self.assertEqual(list(rt.providers), ["t.count"])


if __name__ == "__main__":
    unittest.main()


JS_UNREGISTER = r'''
const L = require("./js/lisse.js");
const { Provider } = L;
const { RefValue } = L.host;
const T = JSON.parse(require("fs").readFileSync(0, "utf8"));
const out = {};
const code = f => { try { f(); return "none"; } catch (e) { return e.code || e.message; } };

function counter(id, ns, hook) {
  const p = new Provider(id, { namespace: ns });
  p.resource_type("C_" + ns);
  p.effect("add", { input: T["{n: Int}"], output: T["Int"], authorization: { action: ns + ".add" } }, (ctx, a) => {
    if (hook) hook();
    return a.get("n") + 1;
  });
  p.effect("read", { input: T["{of: Any}"], output: T["Str"], authorization: { action: ns + ".read" } },
    (ctx, a) => "x");
  p.pure("double", { input: T["{x: Int}"], output: T["Int"] }, a => 2 * a.get("x"));
  p.implements("C_" + ns, "t:Readable", { read: "read" });
  return p;
}

{
  const rt = new L.Runtime(), p = counter("t.ctr", "ctr");
  rt.register(p);
  const ctx = rt.create_context("alice", "auth.allow_all");
  rt.prefer("t:Readable", "C_ctr", "t.ctr");
  const g = rt.grant("t.ctr", "add", "auth.allow_all");
  out.before = rt.execute(rt.run("ctr.add({n: 1})"), ctx);
  const held = rt.run("ctr.double"), plan = rt.run("ctr.add({n: 1})");
  out.returned = rt.unregister("t.ctr") === p;
  out.plan = code(() => rt.execute(plan, ctx));
  out.held = code(() => rt.call(held, [3]));
  out.left = [rt.providers.size, rt.registry.prefer.size, rt.grants.size, rt.registry.impls.size,
              rt.rtypes.has("C_ctr"), rt._env.has("ctr")];
  out.grant = g.policy(null);
  out.unknown = code(() => rt.unregister("t.nothing"));
  rt.register(counter("t.ctr", "ctr"));
  out.again = rt.execute(rt.run("ctr.add({n: 1})"), ctx);
}
{
  const rt = new L.Runtime(), seen = {};
  const hook = () => { for (const id of ["t.ctr", "t.other"]) seen[id] = code(() => rt.unregister(id)); };
  rt.register(counter("t.ctr", "ctr", hook));
  rt.register(counter("t.other", "other"));
  const ctx = rt.create_context("alice", "auth.allow_all");
  out.inflight = [rt.execute(rt.run("ctr.add({n: 1})"), ctx), seen["t.ctr"], seen["t.other"],
                  Array.from(rt.providers.keys())];
  out.after = code(() => rt.unregister("t.ctr"));
}
{
  const rt = new L.Runtime();
  rt.register(counter("t.ctr", "ctr"));
  const q = new Provider("t.uses", { namespace: "uses" });
  q.composites = new Map([["twice", "let d = ctr.double; x => d(x)"]]);
  rt.register(q);
  const ctx = rt.create_context("alice", "auth.allow_all");
  const ops = rt.ops, machine = rt.machine;
  out.atomic = [code(() => rt.unregister("t.ctr")) !== "none", rt.providers.size, rt.ops === ops,
                rt.machine === machine, rt.execute(rt.run("ctr.add({n: 1})"), ctx)];
}
{
  const rt = new L.Runtime(), released = [];
  const jobs = new Provider("t.jobs", { namespace: "jobs" });
  jobs.resource_type("Job", { runtime: true, release: r => released.push(r) });
  jobs.effect("start", { output: T["Any"], authorization: { action: "job.start" } }, ctx => new RefValue("Job", 7));
  rt.register(jobs);
  const ctx = rt.create_context("alice", "auth.allow_all");
  rt.execute(rt.run("do Extension { j <- jobs.start({}); <- handle.promote(j) }"), ctx);
  const before = released.length;
  rt.unregister("t.jobs");
  out.released = [before, released, rt.table.entries.size];
}
(async () => {
  const rt = new L.Runtime();
  let release;
  const gate = new Promise(r => { release = r; });
  const p = new Provider("t.slow", { namespace: "slow" });
  p.effect("wait", { output: T["Int"], authorization: { action: "slow.wait" } }, async ctx => { await gate; return 1; });
  rt.register(p);
  const ctx = rt.create_context("alice", "auth.allow_all");
  const running = rt.execute_async(rt.run("slow.wait({})"), ctx);
  await new Promise(r => setTimeout(r, 10));
  const during = code(() => rt.unregister("t.slow"));
  release();
  const v = await running;
  out.async = [during, v, code(() => rt.unregister("t.slow"))];
  console.log(JSON.stringify(out));
})();
'''


@unittest.skipUnless(shutil.which("node"), "node not found")
class JSUnregister(unittest.TestCase):
    def test_unregister(self):
        import json
        import os
        import subprocess
        from lisse.encoding import encode
        from lisse.host import read_type
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        types = {s: encode(read_type(s, s, None))["value"] for s in ("{n: Int}", "Int", "{of: Any}", "Str", "{x: Int}",
                                                                     "Any")}
        p = subprocess.run([shutil.which("node"), "-e", JS_UNREGISTER], input=json.dumps(types), capture_output=True,
                           text=True, timeout=120, cwd=root)
        self.assertEqual(p.returncode, 0, p.stderr[-3000:])
        out = json.loads(p.stdout)
        self.assertEqual(out["before"], 2)
        self.assertTrue(out["returned"])
        self.assertEqual(out["plan"], "no_command")
        self.assertEqual(out["held"], "no_command")
        self.assertEqual(out["left"], [0, 0, 0, 0, False, False])
        self.assertEqual(out["grant"], "deny")
        self.assertIn("no provider", out["unknown"])
        self.assertEqual(out["again"], 2)
        self.assertEqual(out["inflight"][0], 2)
        self.assertIn("in use by 1 execution", out["inflight"][1])
        self.assertEqual(out["inflight"][2:], ["none", ["t.ctr"]])
        self.assertEqual(out["after"], "none")
        self.assertEqual(out["atomic"], [True, 2, True, True, 2])
        self.assertEqual(out["released"], [0, [7], 0])
        self.assertIn("in use", out["async"][0])
        self.assertEqual(out["async"][1:], [1, "none"])
