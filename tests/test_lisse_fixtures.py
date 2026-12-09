"""Twig 2's conformance fixtures, run through Lisse (sources only: Lisse lowers them with its own desugaring).

Cases that rely on fuel or resource limits are dropped (Lisse has no fuel). Cases that need a later stage, or whose
behaviour Lisse changes on purpose, are listed in lisse_pending.json with the reason; each must still fail, so the
list shrinks as stages land and can't hide a regression.
"""

import glob
import json
import os
import unittest

import lisse
from lisse.syntax import ParseError
from lisse.values import Tagged, NOPAY, Plan
from lisse.host import RefValue, fixture_host

HERE = os.path.dirname(os.path.abspath(__file__))
FILES = sorted(glob.glob(os.path.join(HERE, "..", "conformance", "*.json")))
LIMIT_FAULTS = {"fuel", "limit", "depth", "deadline"}
with open(os.path.join(HERE, "lisse_pending.json")) as f:
    PENDING = json.load(f)


def enc(v):
    """Twig's encoding of plain data and tagged values (enough to compare results until stage 5)."""
    if isinstance(v, Plan) and v.node[0] in ("pure", "invoke"):
        return {"$plan": [v.node[0]] + [enc(x) for x in v.node[1:]]}
    if isinstance(v, RefValue):
        return {"$ref": {"type": v.type, "ref": v.ref}}
    if isinstance(v, Tagged):
        return {"$tag": v.tag} if v.value is NOPAY else {"$tag": v.tag, "value": enc(v.value)}
    if isinstance(v, list):
        return [enc(x) for x in v]
    if isinstance(v, dict):
        r = {k: enc(x) for k, x in v.items()}
        return {"$record": r} if any(k.startswith("$") for k in v) else r
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    return {"$opaque": type(v).__name__}


def twig_source(src, namespaces=()):
    """Read a Twig 2 source: Twig's parser, with each library method call `x.f(a)` (Twig's sugar for the built-in
    `f(x, a)`) turned into that call (unless the receiver is one of the host's namespaces), then Lisse's desugaring. A test-harness bridge only: Lisse has no library
    methods (the user's decision), and `twig/` goes away when the fixtures are rewritten in Lisse (stage 5)."""
    import twig.syntax as T
    from lisse.desugar import Desugar

    def conv(e):
        contexts = ("Option", "Result", "Known", "List", "Plan")    # Twig: a context's member, as in Lisse
        if isinstance(e, list) and e and e[0] == "method" and e[2] in T.BUILTINS and e[1] not in contexts \
                and not (isinstance(e[1], str) and e[1] in namespaces):
            return ["call", e[2], conv(e[1])] + [conv(a) for a in e[3:]]
        if isinstance(e, list) and e and e[0] == "method":
            return ["call", [".", conv(e[1]), e[2]]] + [conv(a) for a in e[3:]]
        if isinstance(e, list) and e and e[0] == "lit":
            return e
        if isinstance(e, list):
            return [conv(a) if isinstance(a, list) else a for a in e]
        return e
    try:
        tree = T.parse(src)
    except T.ParseError as ex:
        raise ParseError(ex.message, ex.line, ex.col)
    return Desugar().expr(conv(tree[2]), frozenset(), None)


def run(case, hosts=None):
    host = fixture_host(hosts[case["host"]]) if "host" in case else None
    namespaces = {n.split(".")[0] for n in host.commands} if host else ()
    try:
        ast = twig_source(case["src"], namespaces)
    except ParseError as e:
        return ("parse_error", e.message)
    steps = [0]

    def poll():
        steps[0] += 1
        if steps[0] > 2000:
            raise lisse.Fault("cancelled", "the test's step cap")
    trace = None
    try:
        vals = {k: lisse.loads(json.dumps(v)) for k, v in (case.get("env") or {}).items()}
        if host is None:
            return ("ok", enc(lisse.evaluate(ast, vals, poll=poll)))
        rt = lisse.Runtime(host, poll=poll)
        v = rt.evaluate(ast, vals)
        if case.get("execute"):
            try:
                v = rt.execute(v, case.get("caller"), max_effects=case.get("effects"))
            finally:
                trace = [[t["cmd"], "ok" if t["ok"] else t["result"]] for t in host.trace]
        return ("ok", enc(v), trace)
    except lisse.Fault as f:
        return ("fault", f.code, f.message, trace)


def passes(case, out):
    if "trace" in case and (len(out) < 3 or out[-1] != case["trace"]):
        return False
    if "expect" in case:
        return out[0] == "ok" and lisse.dumps(out[1]) == lisse.dumps(case["expect"])
    if "fault" in case:
        return out[:2] == ("fault", case["fault"])
    return out[0] == "parse_error" and case["parse_error"] in out[1]


def cases():
    for path in FILES:
        with open(path) as f:
            data = json.load(f)
        for case in data["cases"]:
            if "src" not in case or "fuel" in case or case.get("fault") in LIMIT_FAULTS:
                continue
            yield os.path.basename(path), case, data.get("hosts")


class TwigFixturesInLisse(unittest.TestCase):
    def test_cases(self):
        n = 0
        for name, case, hosts in cases():
            n += 1
            out = run(case, hosts)
            with self.subTest(f"{name}: {case['src']}"):
                if case["src"] in PENDING:
                    self.assertFalse(passes(case, out), f"now passes: remove it from lisse_pending.json "
                                     f"({PENDING[case['src']]})")
                else:
                    self.assertTrue(passes(case, out), f"got {out}")
        self.assertGreater(n, 200)


if __name__ == "__main__":
    unittest.main()
