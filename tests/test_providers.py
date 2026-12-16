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


def _outcome(f):
    """f()'s value, or the Fault it raised."""
    try:
        return f()
    except Fault as e:
        return e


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
            t = threading.Thread(target=lambda: out.append(_outcome(lambda: rt.execute(m, context=ctx))),
                                 daemon=True)
            t.start()
            t.join(10)
            self.assertFalse(t.is_alive(), "deadlocked")
            # the reentrant call is refused with the fatal `internal`: the execution stops (fail closed), and the
            # refusal is never a value a policy could branch on
            self.assertEqual(out[0].code, "internal")
            self.assertIn("callback", out[0].message)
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
        self.addCleanup(err.close)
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
            ts = [threading.Thread(target=lambda m=m: out.append(_outcome(lambda: rt.execute(m, context=ctx))),
                                   daemon=True)
                  for m in ms]
            for t in ts:
                t.start()
            for t in ts:
                t.join(10)
            self.assertEqual([t.is_alive() for t in ts], [False, False])
            self.assertEqual([f.code for f in out], ["internal", "internal"])   # refused, fatal: fail closed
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
            with self.assertRaises(Fault) as cm:
                rt.execute(rt.run('do Extension { s <- extension.pure(y => y); <- rw.echo({x: s}) }'), context=ctx)
            self.assertEqual(cm.exception.code, "type")
            # a stream is no longer unsendable to a version-1 provider: it crosses as a host handle
            # (spec/composition.md §3), and the provider handing it back gives the caller that same stream
            v = rt.execute(rt.run('do Extension { r <- rw.source({}); a <- attempt(rw.echo({x: r})); '
                       'n <- rw.count({}); <- Extension.pure([match a { ok(_) => "ok", err(e) => e.code }, n]) }'),
                       context=ctx)
            self.assertEqual(v, ["ok", 0])                       # and the next call works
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


class Async(unittest.TestCase):
    """execute_async with provider processes (docs/PROTOCOL.md "Cancellation"): exchanges run off the event loop,
    a task cancelled while it waits cancels its request, and the provider isn't left wedged."""

    POLICY = ('r => if r.action == "content.read" && len(r.resources) > 0 && r.resources[0].ref == "secret" '
              'then auth.deny else auth.allow')

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lisse-async-")
        self.log = os.path.join(self.tmp, "log")
        open(self.log, "w").close()
        self.provs = []
        self.rt = lisse.Runtime()
        self.slow = self.start("slow")
        self.ctx = self.rt.create_context("agent", self.POLICY)

    def tearDown(self):
        for p in self.provs:
            p.close()
        shutil.rmtree(self.tmp)

    def start(self, ns, **kw):
        p = _provider("slowprov.py", self.log, ns, **kw)
        self.provs.append(p)
        self.rt.register(p)
        return p

    def go(self, src):
        import asyncio
        import time
        t = time.monotonic()
        v = asyncio.run(self.rt.execute_async(self.rt.run(src), context=self.ctx))
        return v, time.monotonic() - t

    def logged(self, line, wait=2.0):
        import time
        end = time.monotonic() + wait
        while time.monotonic() < end:
            with open(self.log) as f:
                got = f.read().splitlines()
            if line in got:
                return got
            time.sleep(0.02)
        return got

    def test_a_timeout_bounds_a_slow_call_and_cancels_it(self):
        v, took = self.go('attempt(async.timeout(slow.wait({seconds: 3}), 0.3))')
        self.assertEqual((v.tag, v.value["code"]), ("err", "timeout"))
        self.assertLess(took, 1.5)                              # it took 3 s: the call blocked the event loop
        self.assertIn("cancelled wait", self.logged("cancelled wait"))    # the provider was told, and stopped
        v, took = self.go('slow.wait({seconds: 0.05})')        # and it is free again at once
        self.assertEqual(v, "waited")
        self.assertLess(took, 1.0)

    def test_a_spawned_call_doesnt_freeze_other_tasks(self):
        v, took = self.go('async.race([slow.wait({seconds: 3}), Extension.map(async.sleep(0.2), _ => "slept")])')
        self.assertEqual(v, "slept")
        self.assertLess(took, 1.5)

    def test_two_providers_work_at_once(self):
        self.start("other")
        v, took = self.go('async.all([slow.wait({seconds: 0.8}), other.wait({seconds: 0.8})])')
        self.assertEqual(v, ["waited", "waited"])
        self.assertLess(took, 1.4)                              # one after the other: 1.6 s

    def test_a_target_is_canonicalized_without_holding_the_event_loop(self):
        # the Doc reference is canonicalized by the provider, which is busy: the timer must still fire
        v, took = self.go('do Extension { t <- async.spawn(slow.wait({seconds: 3})); _ <- async.sleep(0.05); '
                          'r <- attempt(async.timeout(slow.read_doc({of: ref("Doc", "/a")}), 0.3)); _ <- t.cancel(); '
                          '<- Extension.pure(r) }')
        self.assertEqual((v.tag, v.value["code"]), ("err", "timeout"))
        self.assertLess(took, 1.5)
        v, _ = self.go('slow.read_doc({of: ref("Doc", "/a/")})')
        self.assertEqual(v, "text of a")

    def test_a_cancelled_read_abandons_the_stream(self):
        v, took = self.go('do Extension { r <- slow.ticks({seconds: 3}); a <- attempt(async.timeout(r.read(), 0.2)); '
                          'b <- attempt(r.read()); <- Extension.pure([a, b]) }')
        self.assertEqual([x.value["code"] for x in v], ["timeout", "closed"])
        self.assertIn("abandoned", v[1].value["message"])       # never an item lost silently
        self.assertLess(took, 1.5)
        self.assertIn("closed ticks", self.logged("closed ticks"))

    def test_callbacks_are_answered_by_the_policy(self):
        # allows/allows_each of an exchange run on the worker thread are answered by the context's policy on the
        # event loop's thread, while a pure function of the same provider is called meanwhile (no deadlock: the
        # provider is busy, so the pure call is refused at once rather than wait: the fatal `internal`, which the
        # attempt can't catch: the execution stops)
        import threading
        out = []
        t = threading.Thread(target=lambda: out.append(_outcome(lambda: self.go(
            'async.all([slow.search({query: "q"}), attempt(Extension.map(async.sleep(0.05), _ => slow.shout("a")))])'))),
            daemon=True)
        t.start()
        t.join(10)
        self.assertFalse(t.is_alive(), "deadlocked")
        self.assertEqual(out[0].code, "internal")
        self.assertIn("busy", out[0].message)
        self.assertEqual(self.go('Extension.pure(slow.shout("b"))')[0], "B")     # free again: it runs
        self.assertEqual(self.rt.execute(self.rt.run('slow.search({query: "q"})'), context=self.ctx), ["a", "b"])

    def test_a_policy_calling_the_provider_mid_callback_is_refused_not_deadlocked(self):
        import threading
        out = []
        src = ('extension.restrict(r => if len(r.resources) == 0 then auth.allow else '
               '(if slow.shout("a") == "A" then auth.allow else auth.deny), slow.search({query: "q"}))')
        t = threading.Thread(target=lambda: out.append(_outcome(lambda: self.go(src))), daemon=True)
        t.start()
        t.join(10)
        self.assertFalse(t.is_alive(), "deadlocked")
        self.assertEqual(out[0].code, "internal")               # refused, fatal: the execution stops (fail closed)

    def test_a_provider_ignoring_a_cancel_is_stopped_after_the_grace(self):
        import time
        stub = self.start("stub", cancel_grace=0.3)
        v, took = self.go('attempt(async.timeout(stub.stubborn({seconds: 5}), 0.1))')
        self.assertEqual(v.value["code"], "timeout")
        self.assertLess(took, 1.0)
        time.sleep(0.6)
        self.assertIsNotNone(stub.proc.poll())                  # killed: it didn't answer within the grace
        v, _ = self.go('attempt(stub.wait({seconds: 0}))')
        self.assertEqual(v.value["code"], "failed")             # out of step for good: never a wrong answer
        self.assertIn("was stopped", v.value["message"])
        self.assertEqual(self.go('slow.wait({seconds: 0})')[0], "waited")     # other providers are unaffected

    def test_a_cancelled_call_that_finishes_anyway_is_discarded(self):
        # within the grace, an answer to a cancelled request is read and thrown away: the connection stays in step
        v, _ = self.go('attempt(async.timeout(slow.stubborn({seconds: 0.4}), 0.1))')
        self.assertEqual(v.value["code"], "timeout")
        self.assertEqual(self.go('slow.wait({seconds: 0})')[0], "waited")
        self.assertIn("done stubborn", self.logged("done stubborn"))

    def test_the_synchronous_path_is_unchanged(self):
        self.assertEqual(self.rt.execute(self.rt.run('slow.wait({seconds: 0})'), context=self.ctx), "waited")
        v = self.rt.execute(self.rt.run('do Extension { r <- slow.ticks({seconds: 0}); a <- r.read(); '
                                        'b <- r.read(); <- Extension.pure([a, b]) }'), context=self.ctx)
        self.assertEqual([(x.tag, x.value) for x in v], [("some", 1), ("some", 2)])


class Review3(unittest.TestCase):
    """The third review of the protocol: regressions."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lisse-rev3-")
        self.log = os.path.join(self.tmp, "log")
        open(self.log, "w").close()

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_1_a_value_nested_too_deeply_is_a_fault_before_anything_is_sent(self):
        rw = _provider("wprov.py")
        try:
            rt = lisse.Runtime()
            rt.register(rw)
            ctx = rt.create_context("agent", "auth.allow_all")
            with self.assertRaises(Fault) as cm:
                rt.execute(rt.run('letrec nest = n => if n == 0 then 1 else [nest(n - 1)]; rw.echo({x: nest(600)})'),
                           context=ctx)
            self.assertEqual(cm.exception.code, "type")
            self.assertEqual(rt.execute(rt.run('rw.echo({x: [[1]]})'), context=ctx), [[1]])    # still in step
        finally:
            rw.close()

    def test_2_a_python_writer_whose_write_failed_never_commits(self):
        p = _provider("slowprov.py", self.log)
        try:
            rt = lisse.Runtime()
            rt.register(p)
            ctx = rt.create_context("agent", "auth.allow_all")
            v = rt.execute(rt.run('do Extension { w <- slow.sink({}); _ <- w.write("a"); b <- attempt(w.write("bad")); '
                                  'c <- attempt(w.write("c")); d <- attempt(w.close()); <- Extension.pure([b, c, d]) }'),
                           context=ctx)
            self.assertEqual([x.tag for x in v], ["err", "err", "err"])
        finally:
            p.close()
        with open(self.log) as f:
            self.assertEqual(f.read().splitlines(), ["abort"])        # aborted at the failed write, never committed

    def test_5_an_asynchronous_writer_left_open_is_aborted(self):
        import asyncio
        ev = []

        class W(lisse.extension.Writer):
            async def write(self, x):
                ev.append(("write", x))

            async def close(self):
                ev.append("commit")

            async def abort(self):
                await asyncio.sleep(0)
                ev.append("abort")
        prov = lisse.extension.Provider("org.example.a", namespace="a")
        prov.effect(output="Any", authorization={"action": "w"})(lambda ctx: W())
        prov.effects["sink"] = prov.effects.pop("<lambda>")
        rt = lisse.Runtime()
        rt.register(prov)
        v = asyncio.run(rt.execute_async(rt.run('do Extension { w <- a.sink({}); _ <- w.write("x"); '
                                                '<- Extension.pure(1) }'),
                                         context=rt.create_context("agent", "auth.allow_all")))
        self.assertEqual(v, 1)
        self.assertEqual(ev, [("write", "x"), "abort"])

    def test_6_an_enormous_frame_is_refused_not_allocated(self):
        import time
        t = time.monotonic()
        with self.assertRaises(Fault) as cm:
            _provider("hugeframe.py")
        self.assertEqual(cm.exception.code, "failed")
        self.assertLess(time.monotonic() - t, 5)

    def test_7_python_serve_matches_the_protocol(self):
        import io
        import types
        rw = _provider("wprov.py")
        try:
            for method in ("close", "abort"):                   # an unknown stream: null, like the Rust SDK
                self.assertEqual(rw._call({"method": method, "stream": 99}, None), ("result", None))
        finally:
            rw.close()
        # a truncated frame ends the connection, and the writers still open are aborted (never committed)
        got = []

        class W(lisse.extension.Writer):
            def write(self, x):
                got.append(x)

            def close(self):
                got.append("commit")

            def abort(self):
                got.append("abort")
        prov = lisse.extension.Provider("org.example.t", namespace="t")
        prov.effect(output="Any", authorization={"action": "w"})(lambda ctx: W())
        prov.effects["sink"] = prov.effects.pop("<lambda>")
        from lisse.sdk import serve
        inp = io.BytesIO(b'{"id": 1, "method": "invoke", "operation": "sink", "args": {}}\n'
                         b'{"id": 2, "method": "write", "stream": 1, "bytes": 10}\nabc')
        out = io.BytesIO()
        serve(prov, inp, out)
        self.assertEqual(got, ["abort"])
        # allows_each from a Python provider
        from lisse.sdk import _WireContext
        conn = types.SimpleNamespace(ask=lambda m, raw=None: ({"result": [True, False]}, None)
                                     if m["method"] == "allows_each" else (None, None))
        self.assertEqual(_WireContext(conn, None).allows_each("read", "Doc", ["a", "b"]), [True, False])


class AsyncReview(unittest.TestCase):
    """The second review of asynchronous executions and cancellation (docs/PROTOCOL.md): regressions."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lisse-arev-")
        self.log = os.path.join(self.tmp, "log")
        open(self.log, "w").close()
        self.provs = []
        self.rt = lisse.Runtime()
        self.ctx = None

    def tearDown(self):
        for p in self.provs:
            p.close()
        shutil.rmtree(self.tmp)

    def start(self, ns="slow", **kw):
        p = _provider("slowprov.py", self.log, ns, **kw)
        self.provs.append(p)
        self.rt.register(p)
        return p

    def context(self):
        if self.ctx is None:
            self.ctx = self.rt.create_context("agent", "auth.allow_all")
        return self.ctx

    async def timed(self, src):
        import time
        t = time.monotonic()
        try:
            v = await self.rt.execute_async(self.rt.run(src), context=self.context())
        except Fault as f:
            v = f
        return v, time.monotonic() - t

    def logged(self, line, wait=3.0):
        import time
        end = time.monotonic() + wait
        while time.monotonic() < end:
            with open(self.log) as f:
                got = f.read().splitlines()
            if line in got:
                return got
            time.sleep(0.02)
        return got

    def test_1_a_pure_call_to_a_busy_provider_never_holds_the_event_loop(self):
        import asyncio
        self.start()
        loc = lisse.extension.Provider("org.example.loc", namespace="loc")

        @loc.effect(output="Bool", authorization={"action": "r"})
        def check(ctx):       # canonicalizes a Doc of the busy provider, synchronously
            return ctx.allows("content.read", ("Doc", "/a"))
        self.rt.register(loc)

        async def main():
            return await asyncio.gather(
                self.timed('do Extension { t <- async.spawn(attempt(async.timeout(slow.wait({seconds: 3}), 0.5))); '
                           '_ <- async.sleep(0.1); c <- loc.check({}); '
                           'p <- attempt(Extension.map(Extension.pure(0), _ => slow.shout("a"))); '
                           '<- Extension.pure([p, c]) }'),
                self.timed('attempt(async.timeout(async.sleep(10), 0.3))'))
        (a, ta), (b, tb) = asyncio.run(main())
        self.assertEqual(b.value["code"], "timeout")
        self.assertLess(tb, 1.0)                    # an unrelated timer: it fired after 3 s (the loop was held)
        # the pure call is refused at once, and fatally (the attempt doesn't catch it: never a value to branch on)
        self.assertEqual(a.code, "internal")
        self.assertIn("busy", a.message)
        self.assertLess(ta, 1.5)
        v, _ = asyncio.run(self.timed('do Extension { t <- async.spawn(attempt(async.timeout(slow.wait({seconds: 3}), '
                                      '0.5))); _ <- async.sleep(0.1); <- loc.check({}) }'))
        # protocol version 1: a provider answers canonicalize at any time, even busy (docs/PROTOCOL.md), so the
        # canonicalization is done (version 0 refused it, failing closed, since it couldn't be done)
        self.assertIs(v, True)
        v, _ = asyncio.run(self.timed('do Extension { _ <- slow.wait({seconds: 0}); '
                                      '<- Extension.pure(slow.shout("b")) }'))
        self.assertEqual(v, "B")                    # free again (and right after an answer): it runs
        v, _ = asyncio.run(self.timed('do Extension { r <- slow.ticks({seconds: 0}); _ <- r.close(); '
                                      '<- Extension.pure(slow.shout("c")) }'))
        self.assertEqual(v, "C")                    # a closed reader's release was awaited: not busy with it

    def test_2_python_serve_survives_an_answer_with_no_json_form(self):
        import io
        from lisse.sdk import serve
        prov = lisse.extension.Provider("org.example.t", namespace="t")
        prov.effect(output="Any", authorization={"action": "r"})(lambda ctx: {"a", "b"})
        prov.effects["tags"] = prov.effects.pop("<lambda>")
        prov.effect(output="Any", authorization={"action": "r"})(lambda ctx: "ok")
        prov.effects["quick"] = prov.effects.pop("<lambda>")
        inp = io.BytesIO(b'{"id":1,"method":"invoke","operation":"tags","args":{}}\n'
                         b'{"id":2,"method":"invoke","operation":"quick","args":{}}\n')
        out = io.BytesIO()
        serve(prov, inp, out)
        import json
        got = [json.loads(x) for x in out.getvalue().splitlines()]
        self.assertEqual([m["id"] for m in got], [1, 2])
        self.assertEqual(got[0]["error"]["code"], "failed")
        self.assertEqual(got[1]["result"], "ok")

    def test_3_a_stale_cancel_never_uncancels_the_current_request(self):
        import io
        import json
        import time
        from lisse.sdk import serve
        prov = lisse.extension.Provider("org.example.t", namespace="t")

        def wait(ctx):
            for _ in range(300):
                if ctx.cancelled:
                    raise Fault("cancelled", "stopped")
                time.sleep(0.01)
            return "not cancelled"
        prov.effect(output="Any", authorization={"action": "r"})(wait)
        inp = io.BytesIO(b'{"id":1,"method":"invoke","operation":"wait","args":{}}\n{"cancel":1}\n{"cancel":0}\n')
        out = io.BytesIO()
        t = time.monotonic()
        serve(prov, inp, out)
        self.assertLess(time.monotonic() - t, 2)
        self.assertEqual(json.loads(out.getvalue())["error"]["code"], "cancelled")

    def test_3_the_host_sends_cancels_in_order(self):
        import asyncio
        import time
        slow = self.start()
        sent, seen, send = [], [], slow._send

        def slowly(msg, raw=None):           # the first cancel's write is slow: a later one must not overtake it
            if isinstance(msg, dict) and "cancel" in msg:
                seen.append(msg["cancel"])
                if len(seen) == 1:
                    time.sleep(0.3)
                sent.append(msg["cancel"])
            return send(msg, raw)
        slow._send = slowly
        v, _ = asyncio.run(self.timed('do Extension { a <- attempt(async.timeout(slow.stubborn({seconds: 0.1}), 0.02)); '
                                      'b <- attempt(async.timeout(slow.stubborn({seconds: 0.4}), 0.2)); '
                                      '<- Extension.pure([a, b]) }'))
        self.assertEqual([x.value["code"] for x in v], ["timeout", "timeout"])
        end = time.monotonic() + 3
        while len(sent) < 2 and time.monotonic() < end:
            time.sleep(0.02)
        self.assertEqual(len(sent), 2)              # the second, cancelled while the first was being written
        self.assertEqual(sent, sorted(sent))        # it was written first

    def test_4_cancels_dont_cost_threads(self):
        import asyncio
        import threading
        import time
        self.start()
        peak, stop = [0], []

        def sample():
            while not stop:
                peak[0] = max(peak[0], threading.active_count())
                time.sleep(0.005)
        threading.Thread(target=sample, daemon=True).start()
        src = ('letrec go = n => if n == 0 then Extension.pure(0) else do Extension { '
               '_ <- attempt(async.timeout(slow.wait({seconds: 0.05}), 0.003)); <- go(n - 1) }; go(100)')
        asyncio.run(self.timed(src))
        stop.append(1)
        self.assertLess(peak[0], 15)                # two threads a cancel, the timer living cancel_grace

    def test_4_a_provider_stopped_after_the_grace_is_reaped(self):
        import asyncio
        import time
        stub = self.start("stub", cancel_grace=0.2)
        asyncio.run(self.timed('attempt(async.timeout(stub.stubborn({seconds: 5}), 0.05))'))
        end = time.monotonic() + 3
        while stub._broken is None and time.monotonic() < end:
            time.sleep(0.02)
        time.sleep(0.1)
        self.assertIsNotNone(stub.proc.returncode)  # killed and waited for: no zombie

    def test_5_a_copy_whose_source_close_fails_still_closes_the_writer(self):
        import asyncio
        self.start()
        src = lisse.extension.Provider("org.example.src", namespace="src")

        class R(lisse.extension.Reader):
            def __init__(self):
                self.items = ["x", "y"]

            def read(self):
                return self.items.pop(0) if self.items else lisse.extension.END

            def close(self):
                raise Fault("failed", "source close failed")
        src.effect(output="Any", authorization={"action": "r"})(lambda ctx: R())
        src.effects["open"] = src.effects.pop("<lambda>")
        self.rt.register(src)
        v, _ = asyncio.run(self.timed('do Extension { r <- src.open({}); w <- slow.sink({}); '
                                      '<- attempt(stream.copy(r, w)) }'))
        self.assertEqual((v.tag, v.value["message"]), ("err", "source close failed"))
        self.assertIn("commit ['x', 'y']", self.logged("commit ['x', 'y']"))   # the close was sent (never dropped)

    def test_5_a_synchronous_copy_whose_close_would_wait_aborts_the_writer(self):
        ev = []

        class W(lisse.extension.Writer):
            def write(self, x):
                ev.append(x)

            async def close(self):
                ev.append("commit")

            def abort(self):
                ev.append("abort")
        class R(lisse.extension.Reader):
            def __init__(self):
                self.items = [1]

            def read(self):
                return self.items.pop(0) if self.items else lisse.extension.END

            def close(self):
                pass
        prov = lisse.extension.Provider("org.example.a", namespace="a")
        prov.effect(output="Any", authorization={"action": "w"})(lambda ctx: W())
        prov.effects["sink"] = prov.effects.pop("<lambda>")
        prov.effect(output="Any", authorization={"action": "r"})(lambda ctx: R())
        prov.effects["source"] = prov.effects.pop("<lambda>")
        self.rt.register(prov)
        with self.assertRaises(Fault) as cm:
            self.rt.execute(self.rt.run('do Extension { r <- a.source({}); w <- a.sink({}); <- stream.copy(r, w) }'),
                            context=self.context())
        self.assertEqual(cm.exception.code, "unsupported")
        self.assertEqual(ev, [1, "abort"])          # it reported success, the writer neither committed nor aborted

    def test_5_the_end_of_an_execution_never_holds_the_loop_on_a_slow_release(self):
        import asyncio
        import time
        self.start()

        async def timer():
            t = time.monotonic()
            await asyncio.sleep(0.3)
            return time.monotonic() - t

        async def main():
            return await asyncio.gather(
                self.timed('do Extension { w <- slow.slow_sink({}); _ <- w.write("x"); <- Extension.pure(1) }'),
                timer())
        (v, _), late = asyncio.run(main())
        self.assertEqual(v, 1)
        self.assertLess(late, 1.0)                  # the writer's abort (1.5 s) ran on the event loop's thread
        self.assertIn("slow abort", self.logged("slow abort"))

    # final review ---------------------------------------------------------------------------------------------

    def _secret_provider(self):
        loc = lisse.extension.Provider("org.example.loc", namespace="loc")

        @loc.effect(output="Str", authorization={"action": "secret"})
        def secret(ctx):
            return "SECRET"
        self.rt.register(loc)

    def test_6_another_client_keeping_a_provider_busy_never_decides_a_policy(self):
        # B's policy consults the provider's pure function; A keeps the provider busy. The refusal must not become
        # B's denial (a value B's program branches on): it is fatal, B's execution stops
        import asyncio
        self.start()
        self._secret_provider()
        a = self.rt.create_context("a", "auth.allow_all")
        b = self.rt.create_context("b", 'r => if slow.shout("ok") == "OK" then auth.allow else auth.deny')

        async def run(src, ctx):
            try:
                return await self.rt.execute_async(self.rt.run(src), context=ctx)
            except Fault as f:
                return f

        async def main():
            t = asyncio.create_task(run('slow.wait({seconds: 1})', a))
            await asyncio.sleep(0.2)
            v = await run('attempt(loc.secret({}))', b)
            return v, await t
        v, w = asyncio.run(main())
        self.assertEqual(w, "waited")
        self.assertIsInstance(v, Fault)             # it was #err(denied): A decided B's authorization
        self.assertEqual(v.code, "internal")
        self.assertIn("busy", v.message)
        self.assertEqual(asyncio.run(run('attempt(loc.secret({}))', b)).value, "SECRET")    # free: it runs

    def test_7_a_fail_open_policy_isnt_bypassed_by_keeping_its_provider_busy(self):
        # a deny-list written with attempt: a failed check reads as "not listed". The client keeps the provider busy
        # with its own task at the moment of the decision: the check must not fail as a value (it allowed)
        import asyncio
        self.start()
        self._secret_provider()
        ctx = self.rt.create_context("c", 'r => if r.action == "secret" && '
                                          'attempt(() => slow.shout("blocked")) == ok("BLOCKED") '
                                          'then auth.deny else auth.allow')
        go = lambda src: asyncio.run(self.rt.execute_async(self.rt.run(src), context=ctx))
        self.assertEqual(go('attempt(loc.secret({}))').value["code"], "denied")
        with self.assertRaises(Fault) as cm:
            go('do Extension { t <- async.spawn(slow.wait({seconds: 1})); _ <- async.sleep(0.1); '
               'r <- attempt(loc.secret({})); <- Extension.pure(r) }')
        self.assertEqual(cm.exception.code, "internal")     # it was #ok("SECRET")

    def test_8_discover_awaits_a_busy_providers_canonicalization(self):
        # under execute_async, an implementation whose target a busy provider process canonicalizes was dropped
        # (the synchronous canonicalization was refused): it must be awaited, as an invocation's is
        import asyncio
        self.start()
        a = self.rt.create_context("a", "auth.allow_all")
        b = self.rt.create_context("b", 'r => if r.resources == [ref("Doc", "a")] then auth.allow else auth.deny')
        q = self.rt.run('Extension.map(interfaces.discover("x:Readable", {of: ref("Doc", "/a/")}), ds => len(ds))')

        async def main():
            t = asyncio.create_task(self.rt.execute_async(self.rt.run('slow.wait({seconds: 0.6})'), context=a))
            await asyncio.sleep(0.2)
            v = await self.rt.execute_async(q, context=b)
            return v, await t
        self.assertEqual(asyncio.run(main()), (1, "waited"))     # it was 0: dropped while A kept the provider busy
        self.assertEqual(asyncio.run(self.rt.execute_async(q, context=b)), 1)
        self.assertEqual(self.rt.execute(q, context=b), 1)

    def test_9_a_cancelled_copy_runs_an_asynchronous_writers_abort(self):
        # cancelled while the source's close is awaited: the writer's close never runs, so it is aborted. An abort
        # that is itself asynchronous was closed unrun (the writer neither committed nor aborted)
        import asyncio
        ev = []

        class W(lisse.extension.Writer):
            def write(self, x):
                ev.append(x)

            async def close(self):
                ev.append("commit")

            async def abort(self):
                await asyncio.sleep(0.05)
                ev.append("abort")

        class R(lisse.extension.Reader):
            def __init__(self):
                self.items = [1]

            def read(self):
                return self.items.pop(0) if self.items else lisse.extension.END

            async def close(self):
                await asyncio.sleep(1)
        prov = lisse.extension.Provider("org.example.a", namespace="a")
        prov.effect(output="Any", authorization={"action": "w"})(lambda ctx: W())
        prov.effects["sink"] = prov.effects.pop("<lambda>")
        prov.effect(output="Any", authorization={"action": "r"})(lambda ctx: R())
        prov.effects["source"] = prov.effects.pop("<lambda>")
        self.rt.register(prov)
        v, _ = asyncio.run(self.timed('do Extension { r <- a.source({}); w <- a.sink({}); '
                                      '<- attempt(async.timeout(stream.copy(r, w), 0.2)) }'))
        self.assertEqual(v.value["code"], "timeout")
        self.assertEqual(ev, [1, "abort"])          # awaited by the end of the execution, never left unrun


class ServeStreams(unittest.TestCase):
    """A provider's failed read drops its reader (closed; later requests fail `closed`), in both SDKs: the same
    sequence as the Rust SDK's a_failed_read_drops_the_reader (sdk/rust/src/lib.rs)."""

    def serve(self, reader):
        import io
        import json
        from lisse.sdk import serve
        p = lisse.extension.Provider("org.example.t", namespace="t")
        p.effect(output="Any", authorization={"action": "r"})(lambda ctx: reader)
        p.effects["src"] = p.effects.pop("<lambda>")
        lines = [{"id": 1, "method": "invoke", "operation": "src", "args": {}}] + \
            [{"id": i, "method": "read", "stream": 1} for i in range(2, 5)]
        out = io.BytesIO()
        serve(p, io.BytesIO(b"".join(json.dumps(m).encode() + b"\n" for m in lines)), out)
        return [json.loads(x) for x in out.getvalue().splitlines()]

    def test_a_failed_read_drops_the_reader(self):
        closed = []

        class R(lisse.extension.Reader):
            def __init__(self):
                self.items = ["first", "boom", "third"]

            def read(self):
                x = self.items.pop(0)
                if x == "boom":
                    raise RuntimeError("crash in read")
                return x

            def close(self):
                closed.append(1)
        out = self.serve(R())
        self.assertEqual(out[1]["item"], "first")
        self.assertEqual(out[2]["error"]["code"], "failed")
        self.assertEqual(out[3]["error"]["code"], "closed")     # it was "third": the stream was kept
        self.assertEqual(closed, [1])                           # released

    def test_an_item_with_no_json_form_drops_the_reader(self):
        class R(lisse.extension.Reader):
            def __init__(self):
                self.items = [{"a"}, "second", "third"]

            def read(self):
                return self.items.pop(0)
        out = self.serve(R())
        self.assertEqual(out[1]["error"]["code"], "failed")
        self.assertEqual([m["error"]["code"] for m in out[2:]], ["closed", "closed"])


if __name__ == "__main__":
    unittest.main()
