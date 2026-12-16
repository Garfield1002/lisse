"""The JavaScript implementation (js/): the conformance suite through it (js/check.js), the generated prelude being
current, and a seeded differential test against Python on random canonical cores. Skipped when node is missing.
Intentional differences would be listed in docs/PORTABILITY.md and in KNOWN; there are none."""

import json
import os
import random
import shutil
import subprocess
import sys
import unittest

import lisse
from lisse import Fault

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
NODE = shutil.which("node")
CHECK = os.path.join(ROOT, "js", "check.js")

SEED = 20261209
N_CASES = 2000
STEP_CAP = 2000          # polls of POLL_EVERY steps: a case past it is "slow" on both sides and skipped

KNOWN = {}               # docs/PORTABILITY.md entries: name -> predicate(core, python result, js result)


class Gen:
    """Random canonical cores over the special forms and the library. Variables come from the names in scope, so
    many cases evaluate; type, arity and contract faults are frequent and welcome (codes are compared)."""

    STRS = ["", "a", "ab", "héllo", "x,y", "A b", "😀z", "  t ", "Σσ", "ß", "İ", "é́"]
    UNARY = ["len", "sort", "reverse", "sum", "min", "max", "unique", "first", "last", "keys", "values", "entries",
             "str", "round", "floor", "ceil", "abs", "lower", "upper", "trim", "neg", "not", "to_option", "concat",
             "id", "range", "some", "ok", "err", "known", "unknown", "context_of", "encode", "type_name", "list"]
    BINARY = ["add", "sub", "mul", "div", "mod", "eq", "neq", "lt", "lte", "gt", "gte", "take", "drop", "zip",
              "contains", "split", "join", "starts_with", "ends_with", "get", "get_opt", "has", "merge", "pick",
              "omit", "to_result", "range", "is_tag", "or_else", "conforms", "check", "clamp", "list"]
    HOF = ["map", "filter", "flat_map", "any", "all", "count", "find", "sort_by", "group_by", "traverse"]
    TYPES = ["Int", "Num", "Str", "Bool", "Null", "Any", ["List", "Int"], ["Option", "Str"], {"a": "Int"},
             ["Union", "Int", "Str"], ["Result", "Int", "Str"], ["Tuple", "Int", "Str"]]

    def __init__(self, rnd):
        self.r = rnd
        self.n = 0

    def name(self):
        self.n += 1
        return f"v{self.n}"

    def lit(self):
        r = self.r
        k = r.randrange(10)
        if k == 0:
            return r.choice([0, 1, 2, 3, -1, 10, 100, 9007199254740991, -7])
        if k == 1:
            return r.choice([0.5, 2.5, -2.5, 0.1, 1e21, 1e-7, 3.75, -0.5, 1.5])
        if k == 2:
            return ["quote", r.choice(self.STRS)]
        if k == 3:
            return r.choice([True, False, None])
        if k == 4:
            return ["quote", r.choice([[1, 2, 3], [3, 1, 2], ["b", "a"], [], {"a": 1, "b": [2]}, {"$x": 1},
                                       ["😀", "z", "é"], [1, "a", None, True]])]
        if k == 5:
            return "none" if r.random() < 0.3 else [r.choice(["some", "ok", "err", "known", "unknown"]),
                                                    r.choice([1, ["quote", "e"]])]
        if k == 6:
            return r.choice(["Option", "Result", "Known", "List"])
        if k == 7:
            return ["range", r.choice([0, 3, 10, 50])]
        if k == 8:
            return {"a": r.randrange(5), "b": ["quote", r.choice(self.STRS)]}
        return r.randrange(-5, 20)

    def fn(self, scope, depth, arity=1):
        params, inner = [], list(scope)
        for _ in range(arity):
            n = self.name()
            ty = self.r.choice([None, None, None, "Int", "Num", "Str", ["List", "Any"], ["Option", "Int"]])
            p = n if ty is None else {"name": n, "type": ty}
            if self.r.random() < 0.15:
                p = {"name": n, "default": self.lit()} if ty is None else {**p, "default": self.lit()}
            params.append(p)
            inner.append(n)
        return ["fn", params, self.expr(inner, depth + 1)]

    def pattern(self, scope):
        r = self.r
        k = r.randrange(7)
        if k == 0:
            n = self.name()
            return n, [n]
        if k == 1:
            return "_", []
        if k == 2:
            n = self.name()
            return ["tag", r.choice(["some", "ok", "err", "none"]), n], [n]
        if k == 3:
            return ["quote", r.choice([1, "a", None, True, [1]])], []
        if k == 4:
            a, b = self.name(), self.name()
            return ["list", a, b], [a, b]
        if k == 5:
            n = self.name()
            return {"a": n}, [n]
        n = self.name()
        return ["check", r.choice(self.TYPES), n], [n]

    def expr(self, scope, depth=0):
        r = self.r
        if depth > 4 or r.random() < 0.25:
            return r.choice(scope) if scope and r.random() < 0.5 else self.lit()
        k = r.randrange(12)
        d = depth + 1
        if k == 0:
            n = self.name()
            return ["let", {n: self.expr(scope, d)}, self.expr(scope + [n], d)]
        if k == 1:
            return ["if", self.expr(scope, d) if r.random() < 0.3 else [r.choice(["lt", "eq", "gt"]),
                                                                         self.expr(scope, d), self.lit()],
                    self.expr(scope, d), self.expr(scope, d)]
        if k == 2:
            arms = []
            for _ in range(r.randrange(1, 4)):
                p, names = self.pattern(scope)
                arms.append([p, self.expr(scope + names, d)])
            return ["match", self.expr(scope, d)] + arms
        if k == 3:
            return [self.fn(scope, d, r.randrange(0, 3))] + [self.expr(scope, d) for _ in range(r.randrange(0, 3))]
        if k == 4:
            return [r.choice(self.UNARY), self.expr(scope, d)]
        if k == 5:
            return [r.choice(self.BINARY), self.expr(scope, d), self.expr(scope, d)]
        if k == 6:
            return [r.choice(self.HOF), self.expr(scope, d), self.fn(scope, d)]
        if k == 7:
            return ["reduce", self.expr(scope, d), self.lit(), self.fn(scope, d, 2)]
        if k == 8:
            return ["attempt", ["fn", [], self.expr(scope, d)]]
        if k == 9:
            f = self.name()
            n = self.name()
            body = ["if", ["lte", n, 0], self.expr(scope, d), [f, ["sub", n, 1]]]
            return ["letrec", {f: ["fn", [n], body]}, [f, r.choice([0, 1, 5, 20])]]
        if k == 10:
            return ["check", self.expr(scope, d), r.choice(self.TYPES)]
        return {r.choice(["a", "b", "$c", "é"]): self.expr(scope, d), "z": self.expr(scope, d)}


class SlowCase(Exception):
    pass


def py_result(core):
    polls = [0]

    def poll():
        polls[0] += 1
        if polls[0] > STEP_CAP:
            raise Fault("cancelled", "the test's step cap")     # fatal: nothing in Lisse catches it
    rt = lisse.Runtime(poll=poll)
    try:
        v = rt.evaluate(core)
        return {"value": rt.encode(v)}
    except Fault as f:
        if f.code == "cancelled":
            raise SlowCase()
        return {"fault": f.code}


def strip_messages(j):
    """err({code, message}) values: messages aren't normative."""
    work = [j]
    while work:
        x = work.pop()
        if isinstance(x, dict):
            if set(x) == {"code", "message"}:
                x["message"] = "…"
            work.extend(x.values())
        elif isinstance(x, list):
            work.extend(x)
    return j


def node(args, stdin=None, timeout=600):
    return subprocess.run([NODE, CHECK] + args, input=stdin, capture_output=True, text=True, timeout=timeout,
                          cwd=ROOT)


@unittest.skipIf(NODE is None, "node is not installed")
class JavaScript(unittest.TestCase):
    def test_prelude_is_current(self):
        p = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "js_prelude.py"), "--check"],
                           capture_output=True, text=True, cwd=ROOT)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_conformance(self):
        p = node([])
        self.assertEqual(p.returncode, 0, p.stdout[-4000:] + p.stderr[-4000:])

    def test_differential(self):
        rnd = random.Random(SEED)
        cores, py = [], []
        while len(cores) < N_CASES:
            core = Gen(rnd).expr([])
            try:
                res = py_result(core)
            except SlowCase:
                continue
            cores.append(core)
            py.append(res)
        p = node(["--batch", "--cap", str(STEP_CAP)], stdin=json.dumps([{"core": c} for c in cores]))
        self.assertEqual(p.returncode, 0, p.stderr[-4000:])
        js = json.loads(p.stdout)
        bad, known, ok, faults = [], 0, 0, 0
        for core, a, b in zip(cores, py, js):
            if b.get("slow"):
                bad.append((core, a, b))
                continue
            if lisse.dumps(strip_messages(a)) == lisse.dumps(strip_messages(b)):
                ok += "value" in a
                faults += "fault" in a
                continue
            hit = [k for k, pred in KNOWN.items() if pred(core, a, b)]
            if hit:
                known += 1
            else:
                bad.append((core, a, b))
        print(f"\ndifferential: {len(cores)} cores, {ok} values, {faults} faults, {len(bad)} disagreements, "
              f"{known} known gaps", file=sys.stderr)
        self.assertEqual(bad[:5], [], f"{len(bad)} disagreements")

    def test_provider_union_types_and_empty_traverse(self):
        """A JavaScript provider declares `A | B` in its type strings (an optional pure argument left out is absent);
        an empty traverse runs as an Extension."""
        p = subprocess.run([NODE, "-e", PROVIDER_JS, os.path.join(ROOT, "js", "lisse.js")], capture_output=True,
                           text=True, timeout=120)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout), [[None, "x", "y"], ["a"], None] + ["fault contract"] * 4 + [[], [[], []]])


PROVIDER_JS = r"""
const L = require(process.argv[1]);
const { Provider, Runtime } = L;
const p = new Provider("org.example.opt", { namespace: "opt" });
p.pure("pick", { input: "{a: Str | Null, b?: Int | Null}", output: "Str | Null" }, a => a.get("a"));
p.effect("keep", { input: "{names: List<Str | Null>}", output: "List<Str> | Null" }, (ctx, a) => {
  const r = a.get("names").filter(n => n !== null); return r.length ? r : null; });
const rt = new Runtime();
rt.register(p);
const ctx = rt.create_context("agent", "r => auth.allow");
const out = [];
const t = f => { try { out.push(f()); } catch (e) { out.push("fault " + e.code); } };
t(() => rt.run('[opt.pick(null), opt.pick("x", null), opt.pick("y", 2)]'));
t(() => rt.execute(rt.run('opt.keep({names: ["a", null]})'), ctx));
t(() => rt.execute(rt.run('opt.keep({names: [null]})'), ctx));
for (const s of ["opt.pick(1)", 'opt.pick("x", "2")', "opt.keep({names: [1]})", "opt.keep({})"]) t(() => rt.run(s));
t(() => rt.execute(rt.run('traverse([], x => opt.keep({names: [x]}))'), ctx));
t(() => rt.execute(rt.run('do Extension { xs <- traverse([], x => opt.keep({names: [x]})); <- Extension.map(sequence([]), ys => [xs, ys]) }'), ctx));
console.log(JSON.stringify(out));
"""

if __name__ == "__main__":
    unittest.main()
