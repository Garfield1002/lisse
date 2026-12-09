"""The JavaScript evaluator (js/twig.js): the conformance fixtures (js/check.js) and a seeded differential test
against the Python evaluator. Skipped when node is missing. Disagreements that are spec gaps or Python bugs are
listed in docs/PORTABILITY.md and in KNOWN below."""

import json
import os
import random
import shutil
import subprocess
import unittest

import twig
from twig import Budget

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
NODE = shutil.which("node")
CHECK = os.path.join(ROOT, "js", "check.js")

SEED = 20261209
N_CASES = 2000

# docs/PORTABILITY.md entries a generated case may hit, as predicates on (core, python result, js result).
# Each one makes that case an expected failure instead of a failure.
KNOWN = {
    # P-pure-null: pure(null, v) is a fatal `internal` in Python (a KeyError), `type` in JS, as pure(5, v) is in both
    "P-pure-null": lambda c, a, b: a.get("message") == "internal error (KeyError)" and b.get("fault") == "type",
}


class Gen:
    """Random cores from a small grammar over the core forms. Variables are drawn from the names in scope, so most
    cases evaluate; type and context faults are frequent and welcome (codes and attempt messages are compared)."""

    STRS = ["", "a", "ab", "héllo", "x,y", "A b", "😀z", "", "  t ", "Σσ"]
    TAGS = ["some", "none", "ok", "err", "known", "unknown", "circle", "empty"]
    UNARY_BUILTINS = ["len", "sort", "reverse", "sum", "min", "max", "unique", "first", "last", "keys", "values",
                      "entries", "str", "round", "floor", "ceil", "abs", "lower", "upper", "trim", "context_of",
                      "to_option", "encode", "concat", "sig", "id", "range"]
    BINARY_BUILTINS = ["take", "drop", "zip", "product", "contains", "split", "join", "starts_with", "ends_with",
                       "get", "has", "merge", "pick", "omit", "to_result", "range", "sequence", "pure"]
    HOF = ["map", "filter", "flat_map", "any", "all", "count", "find", "sort_by", "group_by", "traverse"]
    CTX = ["Option", "Result", "Known", "List"]

    def __init__(self, rnd):
        self.r = rnd
        self.n = 0

    def name(self):
        self.n += 1
        return f"v{self.n}"

    def lit(self):
        r = self.r
        k = r.randrange(9)
        if k == 0:
            return r.choice([0, 1, 2, 3, -1, 10, 100, 9007199254740991])
        if k == 7 and r.random() < 0.3:
            return ["call", "range", r.choice([10, 50, 300])]
        if k == 1:
            return r.choice([0.5, 2.5, -2.5, 0.1, 1e21, 1e-7, 3.75])
        if k == 2:
            return ["lit", r.choice(self.STRS)]
        if k == 3:
            return r.choice([True, False, None])
        if k == 4:
            return ["lit", r.choice([[1, 2, 3], [3, 1, 2], ["b", "a"], [], {"a": 1, "b": [2]}, {"$x": 1}])]
        if k == 5:
            return ["tag", "none"] if r.random() < 0.3 else ["tag", r.choice(self.TAGS), r.choice([1, ["lit", "e"]])]
        if k == 6:
            return r.choice(self.CTX + ["Plan"]) if r.random() < 0.5 else "none"
        return r.randrange(-5, 20)

    def fn(self, scope, depth, arity=1):
        params = []
        inner = list(scope)
        for _ in range(arity):
            n = self.name()
            ty = self.r.choice([None, None, None, "Int", "Num", "Str", ["List", "Any"], ["Option", "Int"]])
            dflt = None
            if arity > 1 and self.r.random() < 0.2:
                dflt = self.lit()
            params.append([n, ty, dflt])
            inner.append(n)
        ret = self.r.choice([None, None, None, None, "Int", "Bool"])
        return ["fn", params, ret, self.expr(inner, depth + 1)]

    def pattern(self, depth):
        r = self.r
        k = r.randrange(6)
        if k == 0 and depth < 3:
            return ["tuple"] + [self.pattern(depth + 1) for _ in range(r.randrange(1, 3))]
        if k == 1 and depth < 3:
            return ["tag", r.choice(["some", "ok", "err", "circle"]), self.pattern(depth + 1)]
        if k == 2:
            return ["lit", r.choice([1, 2, "a", None, True])]
        if k == 3:
            return "_"
        if k == 4 and depth < 3:
            return ["fields", ["a", self.pattern(depth + 1)]]
        return self.name()

    @staticmethod
    def names(p):
        from twig.core import pat_names
        return pat_names(p)

    def stmts(self, scope, depth, left):
        r = self.r
        if left == 0:
            if r.random() < 0.5:
                return ["pure", self.expr(scope, depth + 1)]
            return ["cont", self.comp(scope, depth + 1)]
        k = r.randrange(4)
        if k == 0:
            n = self.name()
            return ["let", n, None, self.expr(scope, depth + 1), self.stmts(scope + [n], depth, left - 1)]
        if k == 1:
            return ["seq", self.comp(scope, depth + 1), self.stmts(scope, depth, left - 1)]
        p = self.name() if r.random() < 0.8 else self.pattern(1)
        ty = r.choice([None, None, None, "Int"])
        return ["bind", p, ty, self.comp(scope, depth + 1), self.stmts(scope + self.names(p), depth, left - 1)]

    def comp(self, scope, depth):
        """An expression likely to be a computation."""
        r = self.r
        k = r.randrange(5)
        if k == 0:
            return ["list"] + [self.expr(scope, depth + 1) for _ in range(r.randrange(0, 3))]
        if k == 1:
            return ["call", r.choice(["some", "ok", "known"]), self.expr(scope, depth + 1)]
        if k == 2:
            return r.choice([["tag", "none"], ["call", "err", ["lit", "e"]], ["call", "unknown", ["lit", "r"]]])
        if k == 3:
            return ["call", "range", r.choice([0, 1, 2, 3, 30, 200])]
        return self.expr(scope, depth + 1)

    def expr(self, scope, depth=0):
        r = self.r
        if depth >= 5 or r.random() < 0.18:
            if scope and r.random() < 0.6:
                return r.choice(scope)
            return self.lit()
        k = r.randrange(30)
        e = lambda: self.expr(scope, depth + 1)  # noqa: E731
        if k == 0:
            return ["list"] + [e() for _ in range(r.randrange(0, 4))]
        if k == 1:
            keys = r.sample(["a", "b", "c", "$d", "1"], r.randrange(0, 3))
            return ["record"] + [[key, e()] for key in keys]
        if k == 2:
            return ["tag", r.choice(self.TAGS), e()]
        if k in (3, 4):
            return [r.choice(["+", "-", "*", "/", "%", "+", "+"]), e(), e()]
        if k == 5:
            return [r.choice(["==", "!=", "<", "<=", ">", ">="]), e(), e()]
        if k == 6:
            return [r.choice(["and", "or"]), e(), e()] if r.random() < 0.5 else [r.choice(["not", "neg"]), e()]
        if k == 7:
            return ["if", e(), e(), e()]
        if k == 8:
            p = self.name() if r.random() < 0.7 else self.pattern(1)
            ty = r.choice([None, None, None, "Int", "Str", ["List", "Int"]])
            return ["let", p, ty, e(), self.expr(scope + self.names(p), depth + 1)]
        if k == 9:
            arity = r.randrange(0, 3)
            return ["call", self.fn(scope, depth, arity)] + [e() for _ in range(r.randrange(max(0, arity - 1), arity + 2))]
        if k == 10:
            return ["method", e(), r.choice(self.UNARY_BUILTINS)]
        if k == 11:
            return ["call", r.choice(self.BINARY_BUILTINS), e(), e()]
        if k in (12, 13):
            name = r.choice(self.HOF)
            args = [e(), self.fn(scope, depth, 1)]
            if name == "traverse" and r.random() < 0.3:
                args.append(r.choice(self.CTX))
            return ["method", args[0], name] + args[1:]
        if k == 14:
            return ["method", e(), "reduce", e(), self.fn(scope, depth, 2)]
        if k == 15:
            return ["call", "attempt", ["fn", [], None, e()]]
        if k == 16:
            return ["??", e(), e()]
        if k == 17:
            return [r.choice([".", "?."]), e(), r.choice(["a", "b", 0, 1])]
        if k == 18:
            return ["index", e(), e()]
        if k == 19:
            arms = [[self.pattern(1), None] for _ in range(r.randrange(1, 4))]
            if r.random() < 0.5:
                arms.append(["_", None])
            return ["match", e()] + [[p, self.expr(scope + self.names(p), depth + 1)] for p, _ in arms]
        if k == 20:
            return ["is", e(), r.choice(self.TAGS)]
        if k in (21, 22):
            ctx = r.choice([None, None, None, "Option", "List", "Result", "Known"])
            s = self.stmts(scope, depth + 1, r.randrange(0, 3))
            if ctx is None and not any(h in json.dumps(s) for h in ('"bind"', '"seq"', '"cont"')):
                ctx = "Option"
            return ["do", ctx, s]
        if k == 23:
            f = self.fn(scope, depth, 2)
            return ["partial", f, ["record", [f[1][r.randrange(2)][0], e()]] + ([["zz", e()]] if r.random() < 0.1 else [])]
        if k == 24:
            return ["call", ["partial", r.choice(["take", "map", "join", "range"]),
                             ["record", [r.choice(["n", "f", "sep", "b", "xs"]), e()]]], e()]
        if k == 25:
            return ["call", r.choice(["product", "apply", "flat_map", "map"]), self.comp(scope, depth + 1),
                    self.comp(scope, depth + 1) if r.random() < 0.5 else self.fn(scope, depth, 1)]
        if k == 26:
            return ["method", r.choice(self.CTX), r.choice(["pure", "map", "sequence"]), e()]
        if k == 27:
            return ["call", "encode", e()]
        if k == 28:
            return ["call", r.choice(["replace", "clamp", "sort_by"]), e(), e(), e()]
        return ["strict", e()]


def generate(seed=SEED, n=N_CASES):
    rnd = random.Random(seed)
    out = []
    for i in range(n):
        g = Gen(rnd)
        core = ["twig", 2, g.expr([], 0)]
        fuel = rnd.choice([30, 60, 100, 200, 400, 800, 2000, 5000, 20000])
        out.append({"core": json.loads(json.dumps(core)), "fuel": fuel})
    return out


def python_result(case):
    core = json.loads(json.dumps(case["core"]))      # fresh objects, as JSON.parse gives JS
    r = twig.run(core, budget=Budget(fuel=case["fuel"]))
    if "ok" in r:
        return {"ok": twig.dumps(r["ok"])}
    return {"fault": r["fault"]["code"], "message": r["fault"]["message"]}


def js_results(cases):
    p = subprocess.run([NODE, CHECK, "--batch"], input=json.dumps(cases), capture_output=True, text=True, timeout=600)
    if p.returncode != 0:
        raise AssertionError("node failed: " + p.stderr[-2000:])
    return json.loads(p.stdout)


def same(a, b):
    return a.get("ok") == b.get("ok") if "ok" in a or "ok" in b else a.get("fault") == b.get("fault")


@unittest.skipIf(NODE is None, "node is not installed")
class JavaScript(unittest.TestCase):
    def test_conformance_fixtures(self):
        p = subprocess.run([NODE, CHECK], capture_output=True, text=True, timeout=600)
        self.assertEqual(p.returncode, 0, p.stdout[-4000:] + p.stderr[-2000:])

    @unittest.expectedFailure
    def test_pure_null_is_a_type_fault_in_python_too(self):
        # docs/PORTABILITY.md P-pure-null: Python is wrong (an interpreter crash, fatal); JS gives `type`
        self.assertEqual(python_result({"core": ["twig", 2, ["call", "pure", None, 1]], "fuel": 1000})["fault"], "type")

    def test_pure_null_in_js(self):
        r = js_results([{"core": ["twig", 2, ["call", "pure", None, 1]], "fuel": 1000}])
        self.assertEqual(r[0]["fault"], "type")

    def test_differential(self):
        cases = generate()
        js = js_results(cases)
        self.assertEqual(len(js), len(cases))
        bad, known = [], 0
        for c, b in zip(cases, js):
            a = python_result(c)
            if same(a, b):
                continue
            if any(pred(c, a, b) for pred in KNOWN.values()):
                known += 1
                continue
            bad.append((c, a, b))
        oks = sum(1 for b in js if "ok" in b)
        print(f"\ndifferential: {len(cases)} cores, {oks} ok, {len(cases) - oks} faults, "
              f"{len(bad)} disagreements, {known} known gaps")
        self.assertEqual(bad[:5], [], f"{len(bad)} disagreements")


if __name__ == "__main__":
    unittest.main()
