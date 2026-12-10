"""Stage 5 review, differential pass (Python against JavaScript): regressions."""

import json
import shutil
import subprocess
import unittest

import lisse
from lisse.host import fixture_host

ROOT = __import__("os").path.dirname(__import__("os").path.dirname(__import__("os").path.abspath(__file__)))


def js_eval(ast):
    code = ("const L=require('./js/lisse.js');const a=JSON.parse(require('fs').readFileSync(0,'utf8'));"
            "try{console.log(JSON.stringify(L.values.dumps(new L.runtime.Runtime(null,{}).evaluate(a))))}"
            "catch(e){console.log(JSON.stringify('fault:'+(e.code||String(e))))}")
    r = subprocess.run(["node", "-e", code], input=json.dumps(ast), capture_output=True, text=True, cwd=ROOT)
    return json.loads(r.stdout)


class Review9(unittest.TestCase):
    def test_1_nested_fn_contracts_dont_recurse(self):
        # distinct labels: 8000 real layers (with one label, checking an already wrapped function again is a no-op)
        src = 'let d = reduce(range(8000), x => x, (a, i) => check(a, Fn([Any], Any), "L" + str(i))); d(1)'
        self.assertEqual(lisse.Runtime().run(src), 1)
        if shutil.which("node"):
            self.assertEqual(js_eval(lisse.parse(src)), "1")

    def test_2_grant_conditions_read_numbers_and_lists_as_lisse_writes_them(self):
        spec = {"commands": {"a.f": {"input": "{n: Any}", "output": "Any", "returns": 1}},
                "grants": {"u": ["a.f(n=0.00001)", "a.f(n=[1,2])"]}}
        rt = lisse.Runtime(fixture_host(spec))
        for src, ok in (("a.f({n: 0.00001})", True), ("a.f({n: [1, 2]})", True), ("a.f({n: 10000000000000000})", False)):
            m = rt.run(src)
            if ok:
                self.assertEqual(rt.execute(m, context="u"), 1, src)
            else:
                with self.assertRaises(lisse.Fault):
                    rt.execute(m, context="u")


if __name__ == "__main__":
    unittest.main()
