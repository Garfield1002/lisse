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
        self.assertEqual(sorted(rust.effects), ["create", "open", "read", "search"])
        self.assertEqual(rust.effects["read"]["targets"], ["of"])
        py = lisse.Provider("x.y")

        @py.effect(input="{of: Ref<Note>}", output="Str", authorization={"action": "content.read", "target": "of"})
        def read(ctx, of):
            return ""
        a = {k: v for k, v in py.manifest()["operations"][0].items() if k != "doc"}
        rust_read = [o for o in _describe(rust) if o["name"] == "read"][0]
        self.assertEqual({k: rust_read[k] for k in a}, a)          # the same portable description


    def test_rust_writer_commits_on_close(self):
        n = self.go('do Extension { r <- notes.open({of: ref("Note", "pub-big"), chunk: 4096}); '
                    'w <- notes.create({of: ref("Note", "pub-copy")}); <- stream.copy(r, w) }')
        self.assertEqual(n, 25)
        with open(os.path.join(self.notes, "pub-copy")) as f:
            self.assertEqual(f.read(), "x" * 100000)
        self.assertEqual(self.go('notes.read({of: ref("Note", "pub-copy")})'), "x" * 100000)
        self.assertFalse([n for n in os.listdir(self.notes) if n.endswith(".tmp")])     # renamed in place

    def test_rust_writer_failed_commit_is_the_close_fault(self):
        os.makedirs(os.path.join(self.notes, "pub-dir", "inside"))        # can't be replaced by a file
        with self.assertRaises(Fault) as cm:
            self.go('do Extension { w <- notes.create({of: ref("Note", "pub-dir")}); _ <- w.write("text"); '
                    '<- w.close() }')
        self.assertEqual(cm.exception.code, "failed")
        self.assertIn("wasn't saved", cm.exception.message)
        self.assertFalse([n for n in os.listdir(self.notes) if n.endswith(".tmp")])     # cleaned up
        v = self.go('do Extension { w <- notes.create({of: ref("Note", "pub-dir")}); _ <- w.write("text"); '
                    '<- attempt(w.close()) }')
        self.assertEqual(v.tag, "err")                                      # catchable

    def test_rust_sdk_unit_tests(self):
        r = subprocess.run(["cargo", "test", "--offline", "--quiet", "--lib"], cwd=RUST,
                           env=dict(os.environ, CARGO_TARGET_DIR=os.path.join(tempfile.gettempdir(),
                                                                              "lisse-rust-target")),
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout[-3000:] + r.stderr[-3000:])


def _describe(pp):
    kind, man = pp._call({"method": "describe"}, None)
    return man["operations"]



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


def _provider(*args, **kw):
    return ProcessProvider([sys.executable, os.path.join(HERE, "providers", args[0])] + list(args[1:]), **kw)


class Review2(unittest.TestCase):
    """The second review of the extension library: protocol regressions."""

    def test_1_a_cancelled_callback_leaves_the_provider_in_step(self):
        import time
        deadline = [None]

        def poll():
            if deadline[0] and time.time() > deadline[0]:
                raise Fault("cancelled", "time budget")
        err = tempfile.TemporaryFile("w+")
        store = _provider("purgeprov.py", stderr=err)
        try:
            rt = lisse.Runtime(poll=poll)
            rt.register(store)
            agent = rt.create_context("agent", 'r => if r.action == "delete" then (if r.resources[0].ref == "a" '
                                      'then auth.allow else auth.deny) else auth.allow')
            admin = rt.create_context("admin", "auth.allow_all")
            m = rt.run('extension.restrict(r => if r.action == "delete" then (letrec spin = n => spin(n + 1); '
                       'spin(0)) else auth.allow, store.purge({names: ["a", "b"]}))')
            deadline[0] = time.time() + 0.3
            with self.assertRaises(Fault) as cm:
                rt.execute(m, context=agent)
            self.assertEqual(cm.exception.code, "cancelled")
            deadline[0] = None
            self.assertEqual(rt.execute(rt.run('store.purge({names: []})'), context=admin), [])
        finally:
            store.close()
        err.seek(0)
        self.assertNotIn("DELETED b", err.read())          # never under another context's authority

    def test_2_no_deadlock_across_two_providers(self):
        import threading
        a, b = _provider("vprov.py", "va"), _provider("vprov.py", "vb")
        try:
            rt = lisse.Runtime()
            rt.register(a)
            rt.register(b)
            ctx = rt.create_context("agent", "auth.allow_all")
            pol = lambda other: (f'r => if len(r.resources) == 0 then auth.allow else '
                                 f'(if {other}.shout("a") == "A" then auth.allow else auth.deny)')
            ms = [rt.run(f'extension.restrict({pol("vb")}, va.search({{query: "q"}}))'),
                  rt.run(f'extension.restrict({pol("va")}, vb.search({{query: "q"}}))')]
            out = []
            ts = [threading.Thread(target=lambda m=m: out.append(rt.execute(m, context=ctx)), daemon=True)
                  for m in ms]
            for t in ts:
                t.start()
            for t in ts:
                t.join(10)
            self.assertEqual([t.is_alive() for t in ts], [False, False])
            self.assertEqual(out, [[], []])                  # the cross-provider call is refused: deny
        finally:
            a.close()
            b.close()

    def test_3_remote_writers(self):
        rw = _provider("wprov.py")
        try:
            rt = lisse.Runtime()
            rt.register(rw)
            ctx = rt.create_context("agent", "auth.allow_all")
            self.assertEqual(rt.execute(rt.run('do Extension { a <- rw.source({}); b <- rw.sink({}); '
                                               '<- stream.copy(a, b) }'), context=ctx), 2)
            rt.execute(rt.run('do Extension { w <- rw.sink({}); <- w.write("x") }'), context=ctx)
            self.assertEqual(rt.execute(rt.run('rw.count({})'), context=ctx), 3)
        finally:
            rw.close()


class Writers(unittest.TestCase):
    """Writers in provider processes: a close can fail, binary writes are byte frames, a writer can be abandoned."""

    def test_a_writers_failed_close_is_a_fault(self):
        rw = _provider("wprov.py")
        try:
            rt = lisse.Runtime()
            rt.register(rw)
            ctx = rt.create_context("agent", "auth.allow_all")
            with self.assertRaises(Fault) as cm:
                rt.execute(rt.run('do Extension { w <- rw.bad_sink({}); _ <- w.write("x"); <- w.close() }'),
                           context=ctx)
            self.assertEqual((cm.exception.code, cm.exception.message), ("conflict", "the target changed meanwhile"))
            with self.assertRaises(Fault) as cm:                 # through stream.copy too
                rt.execute(rt.run('do Extension { a <- rw.source({}); b <- rw.bad_sink({}); <- stream.copy(a, b) }'),
                           context=ctx)
            self.assertEqual(cm.exception.code, "conflict")
        finally:
            rw.close()

    def test_binary_writes_are_byte_frames(self):
        tmp = tempfile.mkdtemp(prefix="lisse-raw-")
        try:
            for frames in (True, False):
                log = os.path.join(tmp, f"log{frames}")
                raw = _provider("rawprov.py", log, *(["frames"] if frames else []))
                try:
                    rt = lisse.Runtime()
                    rt.register(raw)
                    ctx = rt.create_context("agent", "auth.allow_all")
                    rt.execute(rt.run('do Extension { w <- raw.sink({}); _ <- w.write(bytes.from_text("h\u00e9\\nllo")); '
                                      '_ <- w.write("text"); <- w.close() }'), context=ctx)
                finally:
                    raw.close()
                with open(log) as f:
                    got = f.read().splitlines()
                if frames:
                    self.assertEqual(got, ["frame 7 h\u00e9", "llo", 'json "text"', "close"])
                else:                                            # a provider that didn't say it reads frames
                    self.assertEqual(got, ['json {"$bytes": "aMOpCmxsbw=="}', 'json "text"', "close"])
        finally:
            shutil.rmtree(tmp)

    def test_serve_reads_byte_frames_and_aborts(self):
        import types
        rw = _provider("wprov.py")
        try:
            self.assertTrue(rw.write_frames)
            rt = lisse.Runtime()
            rt.register(rw)
            ctx = rt.create_context("agent", "auth.allow_all")
            rt.execute(rt.run('do Extension { w <- rw.sink({}); _ <- w.write(bytes.from_text("caf\u00e9")); '
                              '_ <- w.write("plain"); <- w.close() }'), context=ctx)
            self.assertEqual(rt.execute(rt.run('rw.items({})'), context=ctx), ["caf\u00e9", "plain"])
            w = rw.effects["bad_sink"]["handler"](types.SimpleNamespace(principal=None))
            w.write(b"partial")
            w.abort()                                            # abandoned: the provider's abort, never its close
            self.assertEqual(rt.execute(rt.run('rw.items({})'), context=ctx), ["caf\u00e9", "plain", "partial",
                                                                               "aborted"])
        finally:
            rw.close()


class Transport(unittest.TestCase):
    def test_an_unsendable_argument_is_a_fault_and_leaves_the_provider_usable(self):
        rw = _provider("wprov.py")
        try:
            rt = lisse.Runtime()
            rt.register(rw)
            ctx = rt.create_context("agent", "auth.allow_all")
            for arg in ("y => y", "rw.source({})"):
                with self.assertRaises(Fault) as cm:
                    rt.execute(rt.run(f'do Extension {{ s <- extension.pure({arg}); <- rw.echo({{x: s}}) }}'),
                               context=ctx)
                self.assertEqual(cm.exception.code, "type")
            v = rt.execute(rt.run('do Extension { r <- rw.source({}); a <- attempt(rw.echo({x: r})); '
                       'n <- rw.count({}); <- Extension.pure([match a { ok(_) => "ok", err(e) => e.code }, n]) }'),
                       context=ctx)
            self.assertEqual(v, ["type", 0])                     # caught, and the next call works
            self.assertEqual(rt.execute(rt.run('rw.echo({x: [1, "a"]})'), context=ctx), [1, "a"])
        finally:
            rw.close()

    def test_a_providers_environment_is_the_hosts_choice(self):
        os.environ["LISSE_TEST_SECRET"] = "s3cret"
        try:
            for env, want in ((None, "s3cret"), ({"PATH": os.environ.get("PATH", "")}, None)):
                rw = _provider("wprov.py", env=env)
                try:
                    rt = lisse.Runtime()
                    rt.register(rw)
                    v = rt.execute(rt.run('rw.env_var({name: "LISSE_TEST_SECRET"})'),
                                   context=rt.create_context("agent", "auth.allow_all"))
                    self.assertEqual(v.value if v.tag == "some" else None, want)
                finally:
                    rw.close()
        finally:
            del os.environ["LISSE_TEST_SECRET"]
        with self.assertRaises(TypeError):
            ProcessProvider(["true"], env={"A": 1})

    def test_a_long_answer_isnt_read_a_byte_at_a_time(self):
        # the provider's output was an unbuffered pipe: readline made one system call per byte (5 s for 4 MB)
        import time
        big = _provider("bigprov.py", str(4 << 20))
        try:
            rt = lisse.Runtime()
            rt.register(big)
            t = time.perf_counter()
            v = rt.execute(rt.run("big.text({})"), context=rt.create_context("agent", "auth.allow_all"))
            self.assertEqual(len(v), 4 << 20)
            self.assertLess(time.perf_counter() - t, 2.0)
        finally:
            big.close()


if __name__ == "__main__":
    unittest.main()
