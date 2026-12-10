"""Providers in other processes (lisse/sdk.py, docs/PROTOCOL.md): a Python provider served over the protocol and a
Rust one (sdk/rust, example `notes`), composed by generic consumers with in-process providers. Skipped without
cargo."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest

import lisse
from lisse import Fault
from lisse.sdk import ProcessProvider

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
RUST = os.path.join(ROOT, "sdk", "rust")

sys.path.insert(0, HERE)
from test_extension import files_provider, SEARCH      # noqa: E402

_built = {}


def notes_binary():
    if "path" not in _built:
        if os.environ.get("GROVY_FAST") or shutil.which("cargo") is None:
            _built["path"] = None
        else:
            target = os.path.join(tempfile.gettempdir(), "lisse-rust-target")
            r = subprocess.run(["cargo", "build", "--offline", "--quiet", "--example", "notes"], cwd=RUST,
                               env=dict(os.environ, CARGO_TARGET_DIR=target), capture_output=True, text=True)
            if r.returncode:
                raise RuntimeError("cargo build failed:\n" + r.stderr[-3000:])
            _built["path"] = os.path.join(target, "debug", "examples", "notes")
    return _built["path"]


POLICY = '''r => if r.provider == "org.example.mail.personal" then auth.deny
  else if r.provider == "org.example.mail.work" then auth.ask
  else if r.action == "content.read" then
    (if all(r.resources, x => starts_with(x.ref, "/public/") || starts_with(x.ref, "pub-")) then auth.allow
     else auth.deny)
  else auth.allow'''


class Interop(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.binary = notes_binary()
        if cls.binary is None:
            raise unittest.SkipTest("cargo not available (or GROVY_FAST)")

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lisse-prov-")
        self.notes = os.path.join(self.tmp, "notes")
        os.mkdir(self.notes)
        for name, text in {"pub-ideas": "research ideas", "pub-todo": "groceries", "priv-journal": "research private",
                           "pub-big": "x" * 100000}.items():
            with open(os.path.join(self.notes, name), "w") as f:
                f.write(text)
        self.rust_log = open(os.path.join(self.tmp, "rust.log"), "w+")
        self.mail_log = os.path.join(self.tmp, "mail.log")
        open(self.mail_log, "w").close()
        self.log = []
        self.tree = {"/public/a.md": "research notes", "/private/c.md": "research secret"}
        self.rt = lisse.Runtime()
        self.procs = [ProcessProvider([self.binary, self.notes], stderr=self.rust_log)]
        for account in ("work", "personal"):
            self.procs.append(ProcessProvider([sys.executable, os.path.join(HERE, "providers", "mail.py"), account,
                                               self.mail_log]))
        for p in self.procs:
            self.rt.register(p)
        self.rt.register(files_provider(self.tree, self.log))
        self.approved = []
        self.ctx = self.rt.create_context("agent", POLICY, approve=lambda r: self.approved.append(r) or True)

    def tearDown(self):
        for p in self.procs:
            p.close()
        self.rust_log.close()
        shutil.rmtree(self.tmp)

    def go(self, src):
        return self.rt.execute(self.rt.run(src), context=self.ctx)

    def opened(self):
        self.rust_log.flush()
        self.rust_log.seek(0)
        return [l.split(" ", 1)[1].strip() for l in self.rust_log if l.startswith("open ")]

    def searched(self):
        with open(self.mail_log) as f:
            return [l.split()[0] for l in f]

    def test_generic_search_across_languages(self):
        v = self.go(SEARCH + '("research")')
        self.assertEqual(sorted(r["title"] for r in v), ["/public/a.md", "pub-ideas"])
        self.assertNotIn("priv-journal", self.opened())             # the Rust domain operation restricted itself
        self.assertEqual(self.searched(), [])                       # neither mailbox ran
        v = self.go('extension.sudo(' + SEARCH + '("research"))')
        self.assertEqual(sorted(r["title"] for r in v), ["/public/a.md", "pub-ideas", "research plan"])
        self.assertEqual(self.searched(), ["mail.work.search"])     # personal never, even elevated
        self.assertNotIn("priv-journal", self.opened())
        self.assertEqual(len(self.approved), 1)

    def test_rust_operations_and_interfaces(self):
        self.assertEqual(self.go('notes.read({of: ref("Note", "pub-ideas")})'), "research ideas")
        self.assertEqual(self.go('do Extension { d <- interfaces.resolve("std.content:Readable", ref("Note", '
                                 '"pub-todo")); <- d.get() }'), "groceries")
        for bad in ('notes.read({of: ref("Note", "priv-journal")})', 'notes.read({of: ref("Note", "../etc")})'):
            with self.assertRaises(Fault) as cm:
                self.go(bad)
            self.assertEqual(cm.exception.code, "denied")
        self.assertNotIn("priv-journal", self.opened())
        with self.assertRaises(Fault) as cm:
            self.go('notes.read({of: ref("Note", "pub-missing")})')
        self.assertEqual(cm.exception.code, "not_found")              # a provider's own fault, catchable

    def test_rust_byte_stream_is_incremental_and_copies_natively(self):
        got = []

        class Sink(lisse.extension.Writer):
            def write(self, item):
                got.append(item)

        p = lisse.Provider("org.example.sink", namespace="sink")

        @p.effect(output="Any")
        def open(ctx):
            return Sink()
        self.rt.register(p)
        n = self.go('do Extension { r <- notes.open({of: ref("Note", "pub-big"), chunk: 4096}); s <- sink.open({}); '
                    '<- stream.copy(r, s) }')
        self.assertEqual(n, 25)
        self.assertTrue(all(isinstance(c, bytes) for c in got))
        self.assertEqual(sum(map(len, got)), 100000)
        # only what is read is produced: take 2 chunks of a big note
        v = self.go('do Extension { r <- notes.open({of: ref("Note", "pub-big"), chunk: 10}); t <- stream.take(r, 2);'
                    ' xs <- stream.collect(t); <- Extension.pure(map(xs, bytes.len)) }')
        self.assertEqual(v, [10, 10])

    def test_manifests_are_portable(self):
        rust = self.procs[0]
        self.assertEqual(rust.id, "org.example.notes")
        self.assertEqual(sorted(rust.effects), ["open", "read", "search"])
        self.assertEqual(rust.effects["read"]["targets"], ["of"])
        py = lisse.Provider("x.y")

        @py.effect(input="{of: Ref<Note>}", output="Str", authorization={"action": "content.read", "target": "of"})
        def read(ctx, of):
            return ""
        a = {k: v for k, v in py.manifest()["operations"][0].items() if k != "doc"}
        rust_read = [o for o in _describe(rust) if o["name"] == "read"][0]
        self.assertEqual({k: rust_read[k] for k in a}, a)          # the same portable description


def _describe(pp):
    kind, man = pp._call({"method": "describe"}, None)
    return man["operations"]


if __name__ == "__main__":
    unittest.main()


class Reentrancy(unittest.TestCase):
    def test_2_a_policy_calling_the_provider_mid_callback_doesnt_deadlock(self):
        import threading
        rt = lisse.Runtime()
        vault = ProcessProvider([sys.executable, os.path.join(HERE, "providers", "vault.py")])
        try:
            rt.register(vault)
            ctx = rt.create_context("agent", "auth.allow_all")
            m = rt.run('extension.restrict(r => if len(r.resources) == 0 then auth.allow else '
                       '(if vault.shout("a") == "A" then auth.allow else auth.deny), vault.search({query: "q"}))')
            out = []
            t = threading.Thread(target=lambda: out.append(rt.execute(m, context=ctx)), daemon=True)
            t.start()
            t.join(10)
            self.assertFalse(t.is_alive(), "deadlocked")
            self.assertEqual(out, [[]])          # the reentrant call failed: the policy denied, fail closed
            self.assertEqual(rt.execute(rt.run('vault.search({query: "q"})'), context=ctx), ["a", "b"])
        finally:
            vault.close()
