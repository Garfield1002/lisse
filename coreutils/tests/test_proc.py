"""cu-proc (coreutils/providers/proc) driven from Lisse: the generic consumers of lib/cu.lis (written once, against
interfaces only) on a running program's output, the process table under policies (a process the policy refuses is
never revealed), stopping only processes these tests started, and pid reuse. Findings: coreutils/findings/proc.md.

Needs cargo and Linux (/proc)."""

import asyncio
import os
import shutil
import signal
import subprocess
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
CU = os.path.dirname(HERE)
ROOT = os.path.dirname(CU)
sys.path.insert(0, ROOT)

import lisse                                   # noqa: E402
from lisse import Fault                        # noqa: E402
from lisse.sdk import ProcessProvider          # noqa: E402

BIN = os.path.join(CU, "target", "debug")


def build(*crates):
    if shutil.which("cargo") is None or not os.path.isdir("/proc/self"):
        raise unittest.SkipTest("needs cargo and /proc")
    args = ["cargo", "build", "--quiet", "--manifest-path", os.path.join(CU, "Cargo.toml")]
    for c in crates:
        args += ["-p", c]
    r = subprocess.run(args, capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError("cargo build failed:\n" + r.stderr[-3000:])


def modules():
    lib = os.path.join(CU, "lib")
    with open(os.path.join(lib, "interfaces.lis")) as f:
        iface = f.read()
    with open(os.path.join(lib, "cu.lis")) as f:
        cu = f.read()
    return lisse.DictLoader({"iface": iface, "cu": cu})


def start_of(pid):
    with open(f"/proc/{pid}/stat", "rb") as f:
        st = f.read()
    return int(st[st.rindex(b")") + 2:].split()[19])


def owner_policy(extra=None):
    """Lisse policy: exec allowed; a job and its outputs only to the principal that started it; the process table
    and processes as `extra` says (default: refused)."""
    return '''r => if r.action == "proc.exec" then auth.allow
      else if len(r.resources) > 0 && all(r.resources, x => (x.type == "Exec" || x.type == "Output")
                                              && starts_with(x.ref, r.principal + "/")) then auth.allow
      else ''' + (extra or "auth.deny")


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build("cu-proc")

    def setUp(self):
        self.rt = lisse.Runtime(modules=modules())
        self.proc = ProcessProvider([os.path.join(BIN, "cu-proc")])
        self.rt.register(self.proc)
        self.started = []                       # processes this test started itself (and only these get stopped)
        self.ctx = self.rt.create_context("alice", "auth.allow_all")

    def tearDown(self):
        self.proc.close()                       # cu-proc stops the jobs it still runs when its host goes
        self.proc.proc.stdout.close()           # ProcessProvider.close leaves it open (findings/proc.md)
        for p in self.started:
            if p.poll() is None:
                p.kill()
                p.wait()

    def spawn(self, *argv):
        p = subprocess.Popen(list(argv), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.started.append(p)
        return p

    def go(self, src, ctx=None):
        return self.rt.execute(self.rt.run(src), context=ctx or self.ctx)

    def go_async(self, src, ctx=None):
        return asyncio.run(self.rt.execute_async(self.rt.run(src), context=ctx or self.ctx))

    def fault(self, src, ctx=None):
        with self.assertRaises(Fault) as cm:
            self.go(src, ctx)
        return cm.exception


class Output(Base):
    """A started program's output, through consumers that name no provider."""

    PRINTF = 'j <- proc.exec({argv: ["printf", "alpha beta\\ngamma\\ndelta epsilon zeta\\n"]})'

    def test_cat_head_grep_wc_tail_stat_zero_glue(self):
        v = self.go('do Extension { ' + self.PRINTF + '; a <- cu.cat(j.stdout); b <- cu.head(j.stdout, 2); '
                    'c <- cu.grep(j.stdout, "ta"); d <- cu.wc(j.stdout); e <- cu.tail(j.stdout, 1); '
                    'f <- cu.stat(j.stdout); <- Extension.pure([a, b, c, d, e, f]) }')
        a, b, c, d, e, f = v
        self.assertEqual(a, "alpha beta\ngamma\ndelta epsilon zeta\n")
        self.assertEqual(b, ["alpha beta", "gamma"])
        self.assertEqual([x["n"] for x in c], [1, 3])
        self.assertEqual(d, {"lines": 3, "words": 6, "chars": 36, "bytes": 36})
        self.assertEqual(e, ["delta epsilon zeta"])
        self.assertEqual((f["kind"], f["name"], f["size"].value), ("file", "stdout", 36))

    def test_the_job_itself_is_openable_and_listable(self):
        v = self.go('do Extension { ' + self.PRINTF + '; s <- proc.wait({of: j.exec, seconds: 10}); '
                    'a <- cu.wc(j.exec); b <- cu.ls(j.exec); c <- cu.stat(j.exec); d <- cu.du(j.exec); '
                    '<- Extension.pure([a.lines, map(b, x => x.name), c.kind, d]) }')
        self.assertEqual(v[0], 3)
        self.assertEqual(v[1], ["stderr", "stdout"])            # it has ended: its process is no longer a child
        self.assertEqual(v[2], "dir")
        self.assertEqual(v[3], {"bytes": 36, "files": 2, "unknown": 0})

    def test_cat_follows_a_running_program_until_it_closes_its_output(self):
        t = time.monotonic()
        v = self.go('do Extension { j <- proc.exec({argv: ["python3", "-c", '
                    '"import time; print(1, flush=True); time.sleep(0.5); print(2)"]}); <- cu.cat(j.stdout) }')
        self.assertEqual(v, "1\n2\n")
        self.assertGreaterEqual(time.monotonic() - t, 0.5)

    def test_head_of_an_endless_program_then_stop(self):
        v = self.go('do Extension { j <- proc.exec({argv: ["yes", "hello"]}); h <- cu.head(j.exec, 3); '
                    '_ <- cu.stop(j.exec); s <- proc.wait({of: j.exec, seconds: 10}); '
                    '<- Extension.pure([h, s.state, s.signal, s.signals_sent]) }')
        self.assertEqual(v[0], ["hello"] * 3)
        self.assertEqual(v[1], "exited")
        self.assertEqual(v[2].tag, "known")
        self.assertEqual(v[2].value, "TERM")
        self.assertEqual(v[3], ["TERM"])

    def test_stderr_and_exit_code(self):
        v = self.go('do Extension { j <- proc.exec({argv: ["sh", "-c", "echo oops >&2; exit 3"]}); '
                    'e <- cu.cat(j.stderr); o <- cu.cat(j.stdout); s <- proc.wait({of: j.exec, seconds: 10}); '
                    '<- Extension.pure([e, o, s.code]) }')
        self.assertEqual(v[:2], ["oops\n", ""])
        self.assertEqual((v[2].tag, v[2].value), ("known", 3))

    def test_argv_is_never_a_shell_line(self):
        v = self.go('do Extension { j <- proc.exec({argv: ["echo", "$HOME; rm -rf /tmp/nothing"]}); '
                    '<- cu.cat(j.stdout) }')
        self.assertEqual(v, "$HOME; rm -rf /tmp/nothing\n")

    def test_env_cwd_stdin(self):
        v = self.go('do Extension { j <- proc.exec({argv: ["sh", "-c", "echo $CU_X; pwd; cat"], '
                    'env: {CU_X: "x1"}, cwd: "/", stdin: "in"}); <- cu.cat(j.stdout) }')
        self.assertEqual(v, "x1\n/\nin")

    def test_readable_is_text_and_refuses_bytes_that_are_not(self):
        v = self.go('do Extension { j <- proc.exec({argv: ["printf", "\\\\377ok"]}); '
                    'a <- attempt(interfaces.resolve(iface.Readable, j.stdout) |> extension.flat_map(d => d.get())); '
                    'b <- cu.cat(j.stdout); <- Extension.pure([a, b]) }')
        self.assertEqual(v[0].tag, "err")
        self.assertEqual(v[0].value["code"], "failed")
        self.assertEqual(v[1], "�ok")                     # cu.cat reads bytes (Openable): lossy text

    def test_copy_one_program_into_another(self):
        # Output (Openable) -> Exec (Writable: its stdin), both this provider's: a pipe built from interfaces
        v = self.go('do Extension { a <- proc.exec({argv: ["printf", "one\\ntwo\\n"]}); '
                    'b <- proc.exec({argv: ["tr", "a-z", "A-Z"], pipe_stdin: true}); '
                    '_ <- cu.cp(a.stdout, b.exec); <- cu.cat(b.stdout) }')
        self.assertEqual(v, "ONE\nTWO\n")

    def test_a_program_not_reading_its_stdin_never_holds_the_provider(self):
        # writes past the pipe's buffer (64 KiB) to a program that never reads: they queue, the provider answers on
        # (a blocking write held it forever: every later request, from any program, waited behind it)
        def hung(*_):
            raise TimeoutError("the provider is held by a write")
        old = signal.signal(signal.SIGALRM, hung)
        signal.alarm(20)
        try:
            v = self.go('do Extension { a <- proc.exec({argv: ["head", "-c", "300000", "/dev/zero"]}); '
                        'b <- proc.exec({argv: ["sleep", "30"], pipe_stdin: true}); n <- cu.cp(a.stdout, b.exec); '
                        's <- proc.status({of: b.exec}); _ <- cu.stop(b.exec); <- Extension.pure([n > 1, s.state]) }')
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old)
        self.assertEqual(v, [True, "running"])

    def test_stdin_writer_once_and_only_when_piped(self):
        e = self.go('do Extension { j <- proc.exec({argv: ["true"]}); '
                    'w <- interfaces.resolve(iface.Writable, j.exec); <- attempt(w.create()) }')
        self.assertEqual(e.tag, "err")
        self.assertIn("pipe_stdin", e.value["message"])

    def test_output_past_what_is_kept_is_a_fault_not_an_end(self):
        v = self.go('do Extension { j <- proc.exec({argv: ["head", "-c", "17000000", "/dev/zero"]}); '
                    'r <- proc.out_open({of: j.stdout}); '
                    '<- attempt((letrec go = n => Extension.flat_map(r.read(), o => match o { '
                    '  some(b) => go(n + bytes.len(b)), none => Extension.pure(n) }); go(0))) }')
        self.assertEqual(v.tag, "err")
        self.assertEqual(v.value["code"], "failed")
        self.assertIn("kept", v.value["message"])

    def test_seekable_and_replayable(self):
        v = self.go('do Extension { ' + self.PRINTF + '; s <- proc.wait({of: j.exec, seconds: 10}); '
                    'sk <- interfaces.resolve(stream.Seekable, j.stdout); r <- sk.open_at({offset: 6}); '
                    'xs <- stream.collect(r); rp <- interfaces.resolve(stream.Replayable, j.stdout); '
                    'r1 <- rp.open(); a <- stream.collect(r1); r2 <- rp.open(); b <- stream.collect(r2); '
                    '<- Extension.pure([bytes.text(bytes.concat(xs)), a == b]) }')
        self.assertEqual(v, ["beta\ngamma\ndelta epsilon zeta\n", True])

    def test_retained_tail_without_follow_watches_without_holding_the_provider(self):
        # a generic follower over std.stream:Retained: polls with follow=false, sleeping in between, so the provider
        # is never held waiting (compare test_blocking_read_holds_the_whole_execution)
        v = self.go_async('''do Extension {
          j <- proc.exec({argv: ["python3", "-c", "import time\\nfor i in range(3):\\n print(i, flush=True); time.sleep(0.2)"]});
          rt <- interfaces.resolve(stream.Retained, j.stdout);
          <- (letrec poll = (off, acc, n) => if n == 0 then Extension.pure(acc) else do Extension {
              rd <- rt.tail({offset: off, follow: false});
              items <- stream.collect(rd);
              let got = reduce(items, {off: off, acc: acc},
                               (s, it) => {off: it.offset + bytes.len(it.data), acc: s.acc + bytes.text(it.data)});
              st <- proc.status({of: j.exec});
              _ <- async.sleep(0.15);
              <- if st.state == "exited" && len(items) == 0 then Extension.pure(got.acc) else poll(got.off, got.acc, n - 1)
            }; poll(0, "", 40))
        }''')
        self.assertEqual(v, "0\n1\n2\n")

    @unittest.expectedFailure
    def test_blocking_read_holds_the_whole_execution(self):
        # findings/proc.md "A blocking read freezes execute_async": a process provider's call runs on the event loop
        # thread, so a read waiting for output stops timers and every other task: async.timeout can't fire.
        t = time.monotonic()
        v = self.go_async('do Extension { j <- proc.exec({argv: ["sleep", "1.5"]}); '
                          '<- attempt(async.timeout(cu.cat(j.stdout), 0.2)) }')
        self.assertLess(time.monotonic() - t, 1.0)
        self.assertEqual(v.tag, "err")

    def test_remove_only_once_ended(self):
        v = self.go('do Extension { j <- proc.exec({argv: ["sleep", "30"]}); a <- attempt(cu.rm(j.exec)); '
                    '_ <- cu.stop(j.exec); _ <- proc.wait({of: j.exec, seconds: 10}); _ <- cu.rm(j.exec); '
                    'b <- attempt(cu.cat(j.stdout)); <- Extension.pure([a, b]) }')
        self.assertEqual(v[0].value["code"], "failed")
        self.assertEqual(v[1].value["code"], "not_found")

    def test_no_such_program(self):
        self.assertEqual(self.fault('proc.exec({argv: ["cu-no-such-program-xyz"]})').code, "not_found")

    def test_tree_crosses_into_the_process_table(self):
        v = self.go('do Extension { j <- proc.exec({argv: ["sleep", "30"]}); t <- cu.tree(j.exec); '
                    'ks <- cu.ls(j.exec); s <- cu.stat(ks[0].ref); _ <- cu.stop(j.exec); '
                    '<- Extension.pure([t, ks[0].ref.type, s.name]) }')
        self.assertEqual(v[0], ["process", "stderr", "stdout"])
        self.assertEqual(v[1:], ["Process", "sleep"])


class Jobs(Base):
    def test_a_job_is_its_starters_under_an_owner_policy(self):
        alice = self.rt.create_context("alice", owner_policy())
        bob = self.rt.create_context("bob", owner_policy())
        j = self.go('proc.exec({argv: ["echo", "secret"]})', alice)
        self.assertEqual(j["exec"].ref, "alice/1")
        self.assertEqual(self.go(f'cu.cat(ref("Output", "{j["stdout"].ref}"))', alice), "secret\n")
        for r in ('ref("Output", "alice/1/stdout")', 'ref("Exec", "alice/1")'):
            self.assertEqual(self.fault(f'cu.cat({r})', bob).code, "denied")
        # bob's own jobs are numbered by the same provider, but named for him
        self.assertEqual(self.go('proc.exec({argv: ["true"]})', bob)["exec"].ref, "bob/2")

    def test_a_policy_can_see_the_program_but_that_is_no_boundary(self):
        ctx = self.rt.create_context("alice", 'r => if r.action == "proc.exec" then '
                                     '(if r.args.argv[0] == "echo" then auth.allow else auth.deny) else auth.allow')
        self.assertEqual(self.go('Extension.flat_map(proc.exec({argv: ["echo", "hi"]}), j => cu.cat(j.stdout))', ctx),
                         "hi\n")
        self.assertEqual(self.fault('proc.exec({argv: ["sh", "-c", "echo hi"]})', ctx).code, "denied")
        # argv[0] is looked up on PATH by the provider: "echo" names whatever comes first there (findings/proc.md)

    def test_exec_denied_starts_nothing(self):
        ctx = self.rt.create_context("alice", 'r => if r.action == "proc.exec" then auth.deny else auth.allow')
        self.assertEqual(self.fault('proc.exec({argv: ["touch", "/tmp/never"]})', ctx).code, "denied")
        self.assertEqual(self.fault('proc.status({of: ref("Exec", "alice/1")})').code, "not_found")

    def test_invalid_ids_are_refused_like_a_deny(self):
        for r in ('ref("Exec", "../1")', 'ref("Exec", "alice/01")', 'ref("Exec", "alice")',
                  'ref("Output", "alice/1/stdin")', 'ref("Process", "abc")', 'ref("Process", "0")',
                  'ref("Process", "12@x")'):
            f = self.fault(f'cu.stat({r})')
            self.assertEqual(f.code, "denied", r)
            self.assertIn("denied by the policy, or needs approved elevation", f.message)


class Processes(Base):
    def test_a_refused_process_is_never_revealed(self):
        a, b = self.spawn("sleep", "30"), self.spawn("sleep", "30")
        mine = f"{a.pid}@{start_of(a.pid)}"
        asked = []

        def policy(r):
            if r["action"] in ("proc.tree.read",):
                return "allow"
            if r["action"] == "proc.entry.read":
                ids = [x.ref for x in r["resources"]]
                asked.extend(ids)
                return "allow" if ids == [mine] else "deny"
            return "deny"

        ctx = self.rt.create_context("alice", policy)
        for src in ('proc.ps({})', 'cu.ls(ref("Processes", "all"))', f'cu.ls(ref("Process", "{os.getpid()}"))'):
            asked.clear()
            got = self.go(src, ctx)
            self.assertEqual([x["ref"].ref for x in got], [mine], src)
            self.assertIn(f"{b.pid}@{start_of(b.pid)}", asked)         # asked, refused, so absent
        self.assertEqual(self.fault(f'cu.stat(ref("Process", "{b.pid}"))', ctx).code, "denied")
        # the domain operation itself is refused without its action
        ctx2 = self.rt.create_context("alice", 'r => if r.action == "proc.tree.read" then auth.deny else auth.allow')
        self.assertEqual(self.fault('proc.ps({})', ctx2).code, "denied")

    def test_stat_info_and_argv_have_separate_actions(self):
        p = self.spawn("sleep", "30.5")
        ctx = self.rt.create_context("alice", 'r => if r.action == "proc.argv.read" then auth.deny else auth.allow')
        st = self.go(f'cu.stat(ref("Process", "{p.pid}"))', ctx)
        self.assertEqual((st["kind"], st["name"]), ("other", "sleep"))
        self.assertEqual(st["size"].tag, "unknown")
        info = self.go(f'proc.info({{of: ref("Process", "{p.pid}")}})', ctx)
        self.assertEqual((info["pid"], info["parent"]), (p.pid, os.getpid()))
        self.assertEqual(self.fault(f'proc.argv({{of: ref("Process", "{p.pid}")}})', ctx).code, "denied")
        argv = self.go(f'proc.argv({{of: ref("Process", "{p.pid}")}})')
        self.assertEqual(argv.value, ["sleep", "30.5"])

    def test_the_policy_sees_the_canonical_pid_and_start(self):
        p = self.spawn("sleep", "30")
        seen = []
        ctx = self.rt.create_context("alice", lambda r: seen.extend(x.ref for x in r["resources"]) or "allow")
        self.go(f'cu.stat(ref("Process", "{p.pid}"))', ctx)
        self.assertEqual(seen, [f"{p.pid}@{start_of(p.pid)}"])

    def test_stop_a_process_this_test_started(self):
        p = self.spawn("sleep", "30")
        self.go(f'cu.stop(ref("Process", "{p.pid}"))')
        self.assertEqual(p.wait(timeout=10), -signal.SIGTERM)
        # it is gone: the same id is not_found now, never another process
        self.assertEqual(self.fault(f'cu.stop(ref("Process", "{p.pid}@{0}"))').code, "not_found")

    def test_a_reused_pid_is_not_the_process_named(self):
        p = self.spawn("sleep", "30")
        stale = f"{p.pid}@{start_of(p.pid) + 1}"              # the same pid, another start: another process
        for src in (f'cu.stop(ref("Process", "{stale}"))', f'cu.stat(ref("Process", "{stale}"))'):
            self.assertEqual(self.fault(src).code, "not_found")
        self.assertIsNone(p.poll())                            # untouched

    def test_search_like_pgrep_reveals_only_what_is_allowed(self):
        a, b = self.spawn("sleep", "30.25"), self.spawn("sleep", "30.75")
        mine = f"{a.pid}@{start_of(a.pid)}"
        ctx = self.rt.create_context("alice", lambda r: "allow" if r["action"] == "proc.search" or [
            x.ref for x in r["resources"]] == [mine] else "deny")
        self.assertEqual(self.go('Extension.map(cu.search("30.75"), hs => len(hs))', ctx), 0)
        hits = self.go('cu.search("30.25")', ctx)
        self.assertEqual([h["ref"].ref for h in hits], [mine])
        self.assertEqual(hits[0]["title"], f"{a.pid} sleep")

    def test_stop_needs_its_action(self):
        p = self.spawn("sleep", "30")
        ctx = self.rt.create_context("alice", 'r => if r.action == "proc.stop" then auth.deny else auth.allow')
        self.assertEqual(self.fault(f'cu.stop(ref("Process", "{p.pid}"))', ctx).code, "denied")
        self.assertIsNone(p.poll())


if __name__ == "__main__":
    unittest.main()
