"""js/lisse.bundle.js (tools/js_bundle.py): current, loadable as a plain browser script, and `show` the same in
JavaScript as in Python. Skipped when node is missing."""

import json
import os
import shutil
import subprocess
import sys
import unittest

import lisse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NODE = shutil.which("node")
SOURCES = [
    '[1, some(2), {a: "x", "b c": none, "if": 1}, #t, #c(3), null, 1.5, 1e21, -0.5, x => x]',
    '{a: Int, b?: Str}', 'List<Int>', 'refine(Int, n => n > 0)', 'Option<Str>', 'Extension.pure(1)',
    '"tab\\there \\u{1F600} \\"q\\" \\u0001"', 'err({code: "x"})', 'unknown("offline")', 'known([])',
    '{"": 1, "1a": 2, _b: 3}', '[[[[]]]]', '123456789012345', '0.1 + 0.2', '1 / 3', 'range(0, 5)',
    '[tag("a b", 1), tag("a b"), {"_": 1}, some(#x)]', '["😀😀😀😀😀", {"é": "😀"}]',
    'letrec t = (n, x) => if n == 0 then x else t(n - 1, Fn([x], x)); t(30, Int)',
    'letrec s = (n, x) => if n == 0 then x else s(n - 1, x + x); [s(22, "ab"), {"😀😀😀": 1}]',
    'letrec f = (n, v) => if n == 0 then v else f(n - 1, [v, v]); f(26, 1)',
]
LIMITS = [None, 40, 7, 1]


@unittest.skipUnless(NODE, "node is not installed")
class Bundle(unittest.TestCase):
    def test_bundle_is_current(self):
        r = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "js_bundle.py"), "--check"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_a_plain_script_without_require_or_module(self):
        code = ("const vm = require('vm'); const fs = require('fs');"
                "const ctx = {TextEncoder, TextDecoder, console}; vm.createContext(ctx);"
                "vm.runInContext(fs.readFileSync('js/lisse.bundle.js', 'utf8'), ctx);"
                "vm.runInContext('globalThis.out = Lisse.show(new Lisse.Runtime().run(\"[1, 2] |> map(_ * 3)\"))', ctx);"
                "console.log(ctx.out)")
        r = subprocess.run([NODE, "-e", code], cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.stdout.strip(), "[3, 6]", r.stderr[-2000:])

    def test_show_is_the_same_in_both_languages(self):
        code = ("const L = require('./js/lisse.bundle.js'); const rt = new L.Runtime();"
                "console.log(JSON.stringify(JSON.parse(require('fs').readFileSync(0, 'utf8'))"
                ".map(s => [null, 40, 7, 1].map(n => n === null && s.startsWith('letrec') ? null : L.show(rt.run(s), n)))))")
        r = subprocess.run([NODE, "-e", code], cwd=ROOT, input=json.dumps(SOURCES), capture_output=True, text=True,
                           timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        rt = lisse.Runtime()
        self.assertEqual(json.loads(r.stdout), [[None if n is None and s.startswith("letrec") else
                                                  lisse.show(rt.run(s), n) for n in LIMITS] for s in SOURCES])
        self.assertEqual(lisse.show(rt.run(SOURCES[-5])), SOURCES[-5])     # the source form parses back

    def test_show_stops_at_its_limit(self):
        import time
        for src in SOURCES[-3:]:      # a type, a string, a list: texts of 2^22 characters and more
            t = time.time()
            self.assertLess(len(lisse.show(lisse.Runtime().run(src), 1000)), 1200, src)
            self.assertLess(time.time() - t, 2, src)


if __name__ == "__main__":
    unittest.main()
