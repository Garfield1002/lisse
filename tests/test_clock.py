"""time.now (spec/text.md §7): a standard operation reading the runtime's clock, judged by policy (action time.read,
read-only). The same scenarios run in JavaScript (tests/js_clock.js) and must give the same observations."""

import asyncio
import json
import math
import os
import shutil
import subprocess
import time
import unittest

import lisse
from lisse import Fault, Host, MockHost, Runtime, allow_all

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NODE = shutil.which("node")
T0 = 1700000000.5           # 2023-11-14T22:13:20.5Z

READS_ONLY = "r => if r.readonly then auth.allow else auth.deny"           # lisse/std/ux.lis reads_only
WRITES_ONLY = "r => if r.readonly then auth.deny else auth.allow"

# name -> {host: none | mock | allow_all, policy (none: no context), principal, program, clock}. clock: a number
# (fixed), "count" (1, 2, ... per read), "raise", "str", "nan", "huge". The JavaScript twin reads this table.
SCENARIOS = {
    "allowed": {"policy": "auth.allow_all", "program": "time.now()"},
    "formats": {"policy": "auth.allow_all", "program": "Extension.map(time.now(), t => time.format(t))"},
    "civil": {"policy": "auth.allow_all", "program": "Extension.map(time.now(), t => time.civil(t, 60))"},
    "each_read": {"policy": "auth.allow_all", "clock": "count",
                  "program": "do { a <- time.now(); b <- time.now(); [a, b] }"},
    "integral": {"policy": "auth.allow_all", "clock": 0, "program": "time.now()"},
    "denied": {"policy": "auth.deny_all", "program": "time.now()"},
    "no_context": {"policy": None, "program": "time.now()"},
    "denied_caught": {"policy": "auth.deny_all",
                      "program": "Extension.map(attempt(time.now()), r => match r { err(e) => e.code, ok(_) => \"ok\" })"},
    "sees_action": {"policy": 'r => if r.action == "time.read" && r.operation == "time.now" && r.readonly '
                              '&& len(r.resources) == 0 then auth.allow else auth.deny',
                    "program": "time.now()"},
    "read_suffix": {"policy": 'r => if ends_with(r.action, ".read") then auth.allow else auth.deny',
                    "program": "time.now()"},
    "reproducible": {"policy": 'r => if r.action == "time.read" then auth.deny else auth.allow',
                     "program": "time.now()"},
    "read_only_restriction": {"policy": "auth.allow_all",
                              "program": f"extension.restrict({READS_ONLY}, time.now())"},
    "restriction_applies": {"policy": "auth.allow_all",
                            "program": f"extension.restrict({WRITES_ONLY}, time.now())"},
    "clock_raises": {"policy": "auth.allow_all", "clock": "raise", "program": "time.now()"},
    "clock_not_a_number": {"policy": "auth.allow_all", "clock": "str", "program": "time.now()"},
    "clock_nan": {"policy": "auth.allow_all", "clock": "nan", "program": "time.now()"},
    "clock_out_of_range": {"policy": "auth.allow_all", "clock": "huge", "program": "time.now()"},
    "mock_granted": {"host": "mock", "principal": "alice", "program": "time.now()"},
    "mock_not_granted": {"host": "mock", "principal": "bob", "program": "time.now()"},
    "host_allow_all": {"host": "allow_all", "principal": "anyone", "program": "time.now()"},
    "host_restricted": {"host": "allow_all", "principal": "anyone",
                        "program": f"extension.restrict({WRITES_ONLY}, time.now())"},
    "inspect": {"inspect": True, "program": "time.now()"},
}


def clock_of(spec):
    if spec == "count":
        n = [0]

        def count():
            n[0] += 1
            return n[0]
        return count
    if spec == "raise":
        def broken():
            raise OSError("no clock")
        return broken
    if spec == "str":
        return lambda: "noon"
    if spec == "nan":
        return lambda: math.nan
    if spec == "huge":
        return lambda: 1e20
    return lambda: spec


def make(sc, audit=None):
    clock = clock_of(sc.get("clock", T0))
    host = sc.get("host", "none")
    if host == "mock":
        rt = Runtime(MockHost({"alice": ["time.*"]}), clock=clock, audit=audit)
    elif host == "allow_all":
        rt = Runtime(Host(authorize=allow_all), clock=clock, audit=audit)
    else:
        rt = Runtime(clock=clock, audit=audit)
    if host != "none":
        ctx = sc["principal"]
    else:
        ctx = rt.create_context("agent", sc["policy"]) if sc.get("policy") else None
    return rt, ctx


def observe(sc):
    audit = []
    rt, ctx = make(sc, audit.append)
    plan = rt.run(sc["program"])
    if sc.get("inspect"):
        return {"inspect": rt.inspect(plan)}
    try:
        out = {"value": rt.execute(plan, ctx)}
    except Fault as f:
        out = {"fault": f.code}
    out["audit"] = [[a["operation"], a["action"], a["decision"]] for a in audit if a["operation"] == "time.now"]
    return out


def observations():
    return json.loads(json.dumps({name: observe(sc) for name, sc in SCENARIOS.items()}))


class Clock(unittest.TestCase):
    def obs(self, name):
        return observe(SCENARIOS[name])

    def test_allowed_reads_the_injected_clock(self):
        self.assertEqual(self.obs("allowed"), {"value": T0, "audit": [["time.now", "time.read", "allow"]]})
        self.assertEqual(self.obs("integral")["value"], 0)
        self.assertIs(type(self.obs("integral")["value"]), int)

    def test_formats_with_time_format(self):
        self.assertEqual(self.obs("formats")["value"], "2023-11-14T22:13:20Z")
        self.assertEqual(self.obs("civil")["value"]["hour"], 23)

    def test_each_invocation_reads_the_clock(self):
        self.assertEqual(self.obs("each_read")["value"], [1, 2])

    def test_denied_by_policy(self):
        self.assertEqual(self.obs("denied"), {"fault": "denied", "audit": [["time.now", "time.read", "deny"]]})
        self.assertEqual(self.obs("reproducible")["fault"], "denied")
        self.assertEqual(self.obs("denied_caught")["value"], "denied")

    def test_no_context_is_denied(self):
        self.assertEqual(self.obs("no_context")["fault"], "denied")

    def test_policy_sees_action_time_read(self):
        self.assertEqual(self.obs("sees_action")["value"], T0)
        self.assertEqual(self.obs("read_suffix")["value"], T0)

    def test_read_only_restriction_lets_it_through(self):
        self.assertEqual(self.obs("read_only_restriction")["value"], T0)
        self.assertEqual(self.obs("restriction_applies")["fault"], "denied")

    def test_plain_host_authorize_decides(self):
        self.assertEqual(self.obs("mock_granted")["value"], T0)
        self.assertEqual(self.obs("mock_not_granted")["fault"], "denied")
        self.assertEqual(self.obs("host_allow_all")["value"], T0)
        self.assertEqual(self.obs("host_restricted")["fault"], "denied")

    def test_a_broken_clock_fails(self):
        for name in ("clock_raises", "clock_not_a_number", "clock_nan", "clock_out_of_range"):
            with self.subTest(name):
                self.assertEqual(self.obs(name)["fault"], "failed")

    def test_inspect_shows_it(self):
        self.assertEqual(self.obs("inspect"), {"inspect": {"known": [{"cmd": "time.now", "args": {}}],
                                                           "dynamic": False}})

    def test_evaluation_reads_no_clock(self):
        reads = []
        rt = Runtime(clock=lambda: reads.append(1) or T0)
        plan = rt.run("time.now()")
        self.assertIsInstance(plan, lisse.values.Extension)
        self.assertEqual(reads, [])
        self.assertEqual(rt.execute(plan, rt.create_context("a", "auth.allow_all")), T0)
        self.assertEqual(reads, [1])

    def test_default_is_the_system_clock(self):
        rt = Runtime()
        before = time.time()
        t = rt.execute(rt.run("time.now()"), rt.create_context("a", "auth.allow_all"))
        self.assertTrue(before <= t <= time.time())

    def test_clock_is_an_attribute(self):
        rt = Runtime(clock=lambda: 1)
        rt.clock = lambda: 2
        self.assertEqual(rt.execute(rt.run("time.now()"), rt.create_context("a", "auth.allow_all")), 2)
        with self.assertRaises(TypeError):
            Runtime(clock=5)

    def test_async(self):
        rt = Runtime(clock=lambda: T0)
        ctx = rt.create_context("a", "auth.allow_all")
        self.assertEqual(asyncio.run(rt.execute_async(rt.run("time.now()"), ctx)), T0)

    def test_no_provider_may_take_the_namespace(self):
        p = lisse.Provider("org.example.time", namespace="time")
        with self.assertRaises(ValueError):
            Runtime().register(p)

    def test_mock_host_still_works(self):
        h = MockHost({"alice": ["notes.*"]})
        h.command("notes.get", input="{}", output="Str", handler=lambda c: "n")
        rt = Runtime(h)
        self.assertEqual(rt.execute(rt.run("notes.get({})"), "alice"), "n")
        with self.assertRaises(Fault):
            rt.execute(rt.run("notes.get({})"), "bob")


@unittest.skipIf(NODE is None, "node is not installed")
class ClockJavaScript(unittest.TestCase):
    def test_same_observations(self):
        p = subprocess.run([NODE, os.path.join(ROOT, "tests", "js_clock.js")],
                           input=json.dumps({"scenarios": SCENARIOS, "t0": T0}), capture_output=True, text=True,
                           timeout=120, cwd=ROOT)
        self.assertEqual(p.returncode, 0, p.stderr[-3000:])
        js, py = json.loads(p.stdout), observations()
        self.assertEqual(sorted(js), sorted(py))
        for name in py:
            with self.subTest(scenario=name):
                self.assertEqual(js[name], py[name])

    def test_js_runtime_options(self):
        js = r'''
const L = require("./js/lisse.js");
const out = {};
const rt = new L.Runtime();
const before = Date.now() / 1000, t = rt.execute(rt.run("time.now()"), rt.create_context("a", "auth.allow_all"));
out.system = before <= t && t <= Date.now() / 1000;
rt.clock = () => 2;
out.attribute = rt.execute(rt.run("time.now()"), rt.create_context("a", "auth.allow_all"));
try { new L.Runtime(null, { clock: 5 }); out.bad = "accepted"; } catch (e) { out.bad = e.constructor.name; }
let reads = 0;
const rt2 = new L.Runtime(null, { clock: () => { reads += 1; return 7; } });
rt2.run("time.now()");
out.pure_reads = reads;
rt2.execute_async(rt2.run("time.now()"), rt2.create_context("a", "auth.allow_all")).then(v => {
  out.async = v;
  console.log(JSON.stringify(out));
});'''
        p = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=60, cwd=ROOT)
        self.assertEqual(p.returncode, 0, p.stderr[-3000:])
        self.assertEqual(json.loads(p.stdout), {"system": True, "attribute": 2, "bad": "TypeError",
                                                "pure_reads": 0, "async": 7})


if __name__ == "__main__":
    unittest.main()
