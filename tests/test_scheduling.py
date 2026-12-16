"""Cooperative scheduling (spec/embedding.md §5): an asynchronous execution lets other work run every `slice` seconds
of pure work, in Python (asyncio) and JavaScript (macrotasks); a synchronous one never pauses."""

import asyncio
import json
import os
import shutil
import subprocess
import time
import unittest

import lisse
from lisse import Fault
from lisse.machine import Paused

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NODE = shutil.which("node")

# a long pure computation inside a continuation (a native loop calling back into Lisse, and a Lisse recursion)
LONG = ('do Extension { x <- Extension.pure(0); '
        '<- Extension.pure(reduce(map(range(0, 150000), i => i * 2), 0, (a, b) => a + b) + '
        'len(sort_by(range(0, 20000), i => 0 - i))) }')
LONG_VALUE = 2 * sum(range(150000)) + 20000
# a short effect sequence: two invocations that answer at once, then a timer
SHORT = ('do Extension { r <- stream.of_list([1, 2, 3]); xs <- stream.collect(r); _ <- async.sleep(0.001); '
         '<- Extension.pure(len(xs) + 39) }')
SPIN = ('letrec spin = n => spin(n + 1); '
        'Extension.flat_map(Extension.pure(0), _ => Extension.pure(spin(0)))')
# faults, attempt, matches, generator natives and contracts, all through pauses
MIXED = ('letrec fib = n => if n < 2 then n else fib(n - 1) + fib(n - 2); '
         'do Extension { a <- attempt(Extension.flat_map(Extension.pure(0), _ => '
         '    Extension.pure(len(map(range(0, 30000), i => i)) + "x"))); '
         '  b <- Extension.pure(map(range(0, 3000), i => match i { 0 => "z", n => n * fib(5) })); '
         '  c <- Extension.pure(sort_by(range(0, 5000), i => 0 - i)); '
         '  <- Extension.pure({a: match a { #ok(_) => "ok", #err(e) => e.code }, b: b[2999], c: c[0], f: fib(18)}) }')


def _rt(**kw):
    rt = lisse.Runtime(**kw)
    return rt, rt.create_context("alice", "auth.allow_all")


class Python(unittest.TestCase):
    def test_a_short_execution_finishes_while_a_long_pure_one_runs(self):
        rt, ctx = _rt()
        order = []

        async def run(name, src):
            v = await rt.execute_async(rt.run(src), context=ctx)
            order.append(name)
            return v

        async def timer():
            await asyncio.sleep(0.002)
            order.append("timer")

        async def main():
            return await asyncio.gather(run("long", LONG), run("short", SHORT), timer())

        t = time.monotonic()
        long_v, short_v, _ = asyncio.run(main())
        self.assertEqual((long_v, short_v), (LONG_VALUE, 42))
        self.assertEqual(order[-1], "long", order)          # the short one and the timer didn't wait for it
        self.assertLess(time.monotonic() - t, 60)

    def test_without_slicing_the_long_one_blocks_the_rest(self):
        rt, ctx = _rt(slice=None)
        order = []

        async def run(name, src):
            await rt.execute_async(rt.run(src), context=ctx)
            order.append(name)

        async def main():
            await asyncio.gather(run("long", LONG), run("short", SHORT))

        asyncio.run(main())
        self.assertEqual(order, ["long", "short"])

    def test_pausing_at_every_check_changes_no_result(self):
        rt, ctx = _rt(slice=0)
        pauses = []
        orig = asyncio.sleep

        async def counting_sleep(s, *a):
            if s == 0:
                pauses.append(1)
            return await orig(s, *a)
        src = MIXED
        sync = rt.execute(rt.run(src), context=ctx)
        asyncio.sleep = counting_sleep
        try:
            got = asyncio.run(rt.execute_async(rt.run(src), context=ctx))
        finally:
            asyncio.sleep = orig
        self.assertEqual(got, sync)
        self.assertEqual(got["a"], "type")
        self.assertEqual(got["f"], 2584)
        self.assertGreater(len(pauses), 20)                 # it did pause, many times

    def test_a_fault_out_of_a_paused_computation_ends_the_execution(self):
        rt, ctx = _rt(slice=0)
        src = 'do Extension { x <- Extension.pure(0); <- Extension.pure(len(map(range(0, 20000), i => i)) + "x") }'
        with self.assertRaises(Fault) as c:
            asyncio.run(rt.execute_async(rt.run(src), context=ctx))
        self.assertEqual(c.exception.code, "type")

    def test_the_embedder_can_cancel_a_pure_loop(self):
        # before slicing, wait_for could never fire: the loop never let the event loop run
        rt, ctx = _rt()
        with self.assertRaises(asyncio.TimeoutError):
            asyncio.run(asyncio.wait_for(rt.execute_async(rt.run(SPIN), context=ctx), 0.05))

    def test_async_timeout_stops_a_spawned_pure_loop(self):
        rt, ctx = _rt()
        src = SPIN.split("; ", 1)[0] + "; " + f'async.timeout({SPIN.split("; ", 1)[1]}, 0.02)'
        with self.assertRaises(Fault) as c:
            asyncio.run(asyncio.wait_for(rt.execute_async(rt.run(src), context=ctx), 30))
        self.assertEqual(c.exception.code, "timeout")

    def test_a_cancelled_paused_run_closes_its_native_generators(self):
        rt = lisse.Runtime()
        m = rt.machine
        f = rt.run('xs => map(xs, x => x + 1)')
        r = m.call_sliced(f, [list(range(5000))], 0)
        self.assertIs(type(r), Paused)
        gens = [fr.gen for fr in r.stack if hasattr(fr, "gen")]
        self.assertTrue(gens)
        r.close()
        for g in gens:
            self.assertIsNone(g.gi_frame)                   # closed
        with self.assertRaises(Fault):
            m.resume(r, None)

    def test_sliced_calls_resume_to_the_same_result(self):
        rt = lisse.Runtime()
        m = rt.machine
        f = rt.run('n => reduce(range(0, n), 0, (a, b) => a + b * b)')
        r = m.call_sliced(f, [20000], 0)
        n = 0
        while type(r) is Paused:
            n += 1
            r = m.resume(r, 0)
        self.assertEqual(r, m.call(f, [20000]))
        self.assertGreater(n, 10)

    def test_sync_execute_and_run_never_pause(self):
        rt, ctx = _rt(slice=0)
        self.assertEqual(rt.execute(rt.run(LONG), context=ctx), LONG_VALUE)
        self.assertEqual(rt.run('reduce(range(0, 50000), 0, (a, b) => a + b)'), sum(range(50000)))

    def test_slice_is_checked(self):
        for bad in (-1, "0.1", True):
            with self.assertRaises(TypeError):
                lisse.Runtime(slice=bad)


JS = r'''
const L = require("./js/lisse.js");
const { LONG, SHORT, SPIN, MIXED } = JSON.parse(require("fs").readFileSync(0, "utf8"));
const out = {};
const plain = v => v instanceof Map ? Object.fromEntries([...v].map(([k, x]) => [k, plain(x)]))
  : Array.isArray(v) ? v.map(plain) : v;
async function interleave(slice) {
  const rt = new L.Runtime(null, { slice }), ctx = rt.create_context("alice", "auth.allow_all");
  const order = [];
  const run = (name, src) => rt.execute_async(rt.run(src), ctx).then(v => { order.push(name); return v; });
  const timer = new Promise(r => setTimeout(() => { order.push("timer"); r(null); }, 2));
  const vs = await Promise.all([run("long", LONG), run("short", SHORT), timer]);
  return { order, vs: vs.slice(0, 2) };
}
(async () => {
  out.sliced = await interleave(0.01);
  out.unsliced = await interleave(null);
  const rt = new L.Runtime(null, { slice: 0 }), ctx = rt.create_context("alice", "auth.allow_all");
  const immediate = global.setImmediate;
  let pauses = 0;
  global.setImmediate = (f, ...a) => { pauses++; return immediate(f, ...a); };
  out.mixed = [rt.execute(rt.run(MIXED), ctx), await rt.execute_async(rt.run(MIXED), ctx)].map(plain);
  global.setImmediate = immediate;
  out.pauses = pauses;
  const rt2 = new L.Runtime(), ctx2 = rt2.create_context("alice", "auth.allow_all");
  const src = SPIN.split("; ")[0] + "; async.timeout(" + SPIN.split("; ").slice(1).join("; ") + ", 0.02)";
  try { await rt2.execute_async(rt2.run(src), ctx2); out.timeout = "no fault"; } catch (f) { out.timeout = f.code; }
  const ac = new AbortController();
  setTimeout(() => ac.abort(), 30);
  try { await rt2.execute_async(rt2.run(SPIN), ctx2, null, { signal: ac.signal }); out.abort = "no fault"; }
  catch (f) { out.abort = f.code; }
  const m = rt2.machine, f = rt2.run("n => reduce(range(0, n), 0, (a, b) => a + b * b)");
  let r = m.call_sliced(f, [20000], 0), n = 0;
  while (r !== null && typeof r === "object" && r.constructor.name === "Paused") { n++; r = m.resume(r, 0); }
  out.resumed = [r, m.call(f, [20000]), n > 10];
  try { new L.Runtime(null, { slice: -1 }); out.bad = "accepted"; } catch (e) { out.bad = e.constructor.name; }
  console.log(JSON.stringify(out));
})().catch(e => { console.error(e); process.exit(1); });
'''


@unittest.skipIf(NODE is None, "node is not installed")
class JavaScript(unittest.TestCase):
    def test_javascript_schedules_cooperatively_too(self):
        src = MIXED
        data = {"LONG": LONG, "SHORT": SHORT, "SPIN": SPIN, "MIXED": src}
        p = subprocess.run([NODE, "-e", JS], input=json.dumps(data), capture_output=True, text=True, timeout=120,
                           cwd=ROOT)
        self.assertEqual(p.returncode, 0, p.stderr[-3000:])
        out = json.loads(p.stdout)
        self.assertEqual(out["sliced"]["vs"], [LONG_VALUE, 42])
        self.assertEqual(out["sliced"]["order"][-1], "long", out["sliced"])
        self.assertEqual(out["unsliced"]["order"][0], "long", out["unsliced"])
        sync, asyn = out["mixed"]
        self.assertEqual(sync, asyn)
        self.assertEqual(sync["a"], "type")
        rt, ctx = _rt()
        self.assertEqual(rt.execute(rt.run(src), context=ctx), sync)        # and Python agrees
        self.assertGreater(out["pauses"], 20)
        self.assertEqual(out["timeout"], "timeout")
        self.assertEqual(out["abort"], "cancelled")
        a, b, many = out["resumed"]
        self.assertEqual(a, b)
        self.assertTrue(many)
        self.assertEqual(out["bad"], "TypeError")


if __name__ == "__main__":
    unittest.main()
