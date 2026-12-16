"""The documentation site (tools/site_build.py): the generated pages are current, every runnable sample gives the
value it shows, and every link between pages leads somewhere."""

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import unittest

import lisse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("site_build", os.path.join(ROOT, "tools", "site_build.py"))
site = importlib.util.module_from_spec(spec)
spec.loader.exec_module(site)


def run_lisse(code, client=None):
    """A sample's value as Lisse text (or "fault CODE"): in a plain runtime, or in the tour's demo as client."""
    from examples.tour import demo
    rt, clients = demo.runtime() if client else (lisse.Runtime(), {})
    try:
        v = rt.run(code)
        if client and isinstance(v, lisse.values.Extension):
            v = rt.execute(v, context=clients[client])
        return lisse.show(v)
    except lisse.Fault as f:
        return f"fault {f.code}"


class Site(unittest.TestCase):
    def test_pages_are_current(self):
        for out, page in site.pages():
            with open(os.path.join(site.OUT, out), encoding="utf-8") as f:
                self.assertEqual(f.read(), page, f"site/{out} is not current: run python3 tools/site_build.py")

    def test_samples_give_what_they_show(self):
        n = 0
        for page, lang, code, expected, client in site.samples():
            n += 1
            with self.subTest(page=page, code=code[:60]):
                if lang == "lisse":
                    self.assertEqual(run_lisse(code, client), expected)
                    continue
                if lang == "js" and not shutil.which("node"):
                    continue
                cmd = [sys.executable, "-c", code] if lang == "python" else ["node", "-e", code]
                r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=60,
                                   env=dict(os.environ, PYTHONPATH=ROOT))
                self.assertEqual(r.returncode, 0, r.stderr[-2000:])
                self.assertEqual(r.stdout.splitlines(), expected)
        self.assertGreater(n, 10)

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_demo_samples_agree_in_javascript(self):
        """The playground runs the tour's demo in JavaScript (examples/tour/demo.js): every demo sample gives
        there what it shows."""
        cases = [(code, client, expected) for _, lang, code, expected, client in site.samples()
                 if lang == "lisse" and client]
        self.assertGreater(len(cases), 5)
        script = """
const L = require("./js/lisse.bundle.js"), { runtime } = require("./examples/tour/demo.js");
const out = [];
for (const [code, client] of JSON.parse(require("fs").readFileSync(0, "utf8"))) {
  const [rt, clients] = runtime(L);
  try {
    let v = rt.run(code);
    if (v instanceof L.values.Extension) v = rt.execute(v, clients[client]);
    out.push(L.show(v));
  } catch (e) { out.push(e instanceof L.values.Fault ? "fault " + e.code : "error " + e); }
}
console.log(JSON.stringify(out));
"""
        r = subprocess.run(["node", "-e", script], cwd=ROOT, input=json.dumps([c[:2] for c in cases]),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        for (code, client, expected), got in zip(cases, json.loads(r.stdout)):
            with self.subTest(code=code[:60]):
                self.assertEqual(got, expected)

    def test_links_lead_somewhere(self):
        for out, page in site.pages():
            for href in re.findall(r'href="([^"#]+)', page):
                if href.startswith(("http://", "https://")):
                    continue
                with self.subTest(page=out, href=href):
                    self.assertTrue(os.path.exists(os.path.join(site.OUT, href)), href)

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_the_repl_runs_its_examples(self):
        """repl.html's script, in Node with a tiny fake DOM, the tour's demo loaded: every example button gives a
        value, except the one that shows a refusal (the fault denied)."""
        with open(os.path.join(site.OUT, "repl.html"), encoding="utf-8") as f:
            page = f.read()
        script = re.findall(r"<script>(.*?)</script>", page, re.S)[-1]
        harness = """
const vm = require("vm"), fs = require("fs");
const els = {};
class El {
  constructor() { this.children = []; this.value = ""; this.textContent = ""; this.className = ""; }
  append(...c) { this.children.push(...c); } prepend(c) { this.children.unshift(c); }
  replaceChildren() { this.children = []; } addEventListener() {} focus() {}
}
const document = { getElementById: id => els[id] || (els[id] = new El()), createElement: () => new El() };
const ctx = { document, location: { hash: "", href: "" }, history: { replaceState() {} }, navigator: {},
  performance, TextEncoder, TextDecoder, btoa, atob, console };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync("js/lisse.bundle.js", "utf8"), ctx);
vm.runInContext(fs.readFileSync("examples/tour/demo.js", "utf8"), ctx);
vm.runInContext(fs.readFileSync(0, "utf8"), ctx);
const out = [];
for (const b of els.examples.children) {
  b.onclick();
  const e = els.history.children[0];
  out.push([b.textContent, e.children[1].className, e.children[1].textContent]);
}
console.log(JSON.stringify(out));
"""
        r = subprocess.run(["node", "-e", harness], cwd=ROOT, input=script, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        results = json.loads(r.stdout)
        self.assertGreater(len(results), 3)
        for name, cls, text in results:
            if name == "refused":
                self.assertTrue(cls == "out fault" and text.startswith("denied:"), text)
            else:
                self.assertEqual(cls, "out", f"{name}: {text}")
        self.assertIn('[ref("Note", "q3")]', dict((n, t) for n, _, t in results)["hidden"])

    def test_markdown_edge_cases(self):
        import signal
        signal.alarm(5)                                 # these used to loop forever
        try:
            for text in ["#red is a tag", "The tag\n#red is shown", "##### deep"]:
                self.assertIn("#red" if "red" in text else "#####", site.markdown(text))
        finally:
            signal.alarm(0)
        self.assertEqual(site.inline("[`x`](why.md)"), '<a href="why.html"><code>x</code></a>')
        self.assertEqual(site.inline("`a[0](b)` and `[x](y.md)`"), "<code>a[0](b)</code> and <code>[x](y.md)</code>")
        self.assertNotIn('"onmouseover', site.inline('[x](a"onmouseover=y)'))
        self.assertIn("&lt;&lt;&lt; nothing", site.markdown("```\n<<< nothing\n```"))


if __name__ == "__main__":
    unittest.main()
