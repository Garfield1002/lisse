"""Runs every conformance/*.json case through the Python evaluator (the JS one will run the same files)."""

import glob
import json
import os
import unittest

import twig
from twig import Fault, ParseError, encode, Budget
from twig.host import fixture_host
from twig.values import decode_json

HERE = os.path.dirname(os.path.abspath(__file__))
FILES = sorted(glob.glob(os.path.join(HERE, "..", "conformance", "*.json")))


def run_case(case, hosts):
    """-> ("ok", encoded) | ("fault", code) | ("parse_error", message), plus the trace when executed."""
    host = fixture_host(hosts[case["host"]]) if "host" in case else None
    budget = Budget(fuel=case.get("fuel", 1_000_000), effects=case.get("effects", 1000))
    try:
        src = case.get("src", case.get("core"))
        v = twig.evaluate(src, env=case.get("env"), host=host, budget=budget)
        if case.get("execute"):
            v = twig.execute(v, host, case["caller"], budget=budget)
        out = ("ok", encode(v))
    except ParseError as e:
        out = ("parse_error", e.message)
    except Fault as e:
        out = ("fault", e.code, e.message)
    trace = [[t["cmd"], t["result"] if isinstance(t["result"], str) and t["result"] in
              ("denied", "not_found", "failed", "conflict") else "ok"] for t in host.trace] if host else None
    return out, trace


def same(a, b):
    return twig.dumps(a) == twig.dumps(b)


class Conformance(unittest.TestCase):
    def test_files(self):
        self.assertTrue(FILES)
        total = 0
        for path in FILES:
            with open(path) as f:
                data = json.load(f)
            hosts = data.get("hosts", {})
            for i, case in enumerate(data["cases"]):
                total += 1
                label = f"{os.path.basename(path)}#{i}: {case.get('src', case.get('core'))!s:.120}"
                with self.subTest(label):
                    if "src" in case and "core" in case:
                        self.assertEqual(twig.parse(case["src"]), case["core"],
                                         f"{label}: stale core: run python3 tools/freeze.py")
                    out, trace = run_case(case, hosts)
                    if "expect" in case:
                        self.assertEqual(out[0], "ok", f"{label}: got {out}")
                        self.assertTrue(same(out[1], case["expect"]),
                                        f"{label}:\n  got    {twig.dumps(out[1])}\n  expect {twig.dumps(case['expect'])}")
                    elif "fault" in case:
                        self.assertEqual(out[:2], ("fault", case["fault"]), label)
                    elif "parse_error" in case:
                        self.assertEqual(out[0], "parse_error", f"{label}: got {out}")
                        self.assertIn(case["parse_error"], out[1], label)
                    else:
                        self.fail(f"{label}: a case needs expect, fault or parse_error")
                    if "trace" in case:
                        self.assertEqual(trace, case["trace"], label)
        print(f"\n{total} conformance cases")


if __name__ == "__main__":
    unittest.main()
