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
from lisse.values import Tagged, NOPAY

HERE = os.path.dirname(os.path.abspath(__file__))
FILES = sorted(glob.glob(os.path.join(HERE, "..", "conformance", "*.json")))
LIMIT_FAULTS = {"fuel", "limit", "depth", "deadline", "effects"}
with open(os.path.join(HERE, "lisse_pending.json")) as f:
    PENDING = json.load(f)


def enc(v):
    """Twig's encoding of plain data and tagged values (enough to compare results until stage 5)."""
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


def run(case):
    try:
        ast = lisse.parse(case["src"])
    except ParseError as e:
        return ("parse_error", e.message)
    steps = [0]

    def poll():
        steps[0] += 1
        if steps[0] > 2000:
            raise lisse.Fault("cancelled", "the test's step cap")
    try:
        vals = {k: lisse.loads(json.dumps(v)) for k, v in (case.get("env") or {}).items()}
        return ("ok", enc(lisse.evaluate(ast, vals, poll=poll)))
    except lisse.Fault as f:
        return ("fault", f.code, f.message)


def passes(case, out):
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
            if "src" not in case or "host" in case or "fuel" in case or case.get("fault") in LIMIT_FAULTS:
                continue
            yield os.path.basename(path), case


class TwigFixturesInLisse(unittest.TestCase):
    def test_cases(self):
        n = 0
        for name, case in cases():
            n += 1
            out = run(case)
            with self.subTest(f"{name}: {case['src']}"):
                if case["src"] in PENDING:
                    self.assertFalse(passes(case, out), f"now passes: remove it from lisse_pending.json "
                                     f"({PENDING[case['src']]})")
                else:
                    self.assertTrue(passes(case, out), f"got {out}")
        self.assertGreater(n, 200)


if __name__ == "__main__":
    unittest.main()
