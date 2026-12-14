"""A provider process, a pattern or a program that misbehaves fails its own request, within its bounds: never a
hung host, an unbounded thread or stack, a leaked process, or a deadline that can't stop it."""

import asyncio
import os
import subprocess
import sys
import time
import unittest

import lisse
from lisse import Provider, Fault
from lisse import sdk
from lisse.sdk import ProcessProvider

HERE = os.path.dirname(os.path.abspath(__file__))
HOSTILE = os.path.join(HERE, "providers", "hostile.py")


def _hostile(mode, *args, stderr=None):
    return ProcessProvider([sys.executable, HOSTILE, mode, *args], stderr=stderr)


class Wire(unittest.TestCase):
    def go(self, p, src="h.go({})", asyn=False):
        rt = lisse.Runtime()
        rt.register(p)
        ctx = rt.create_context("alice", "auth.allow_all")
        if asyn:
            return asyncio.run(rt.execute_async(rt.run(src), context=ctx))
        return rt.execute(rt.run(src), context=ctx)

    def test_ids_that_arent_numbers_or_strings_break_the_connection_not_the_reader(self):
        for mode in ("listid", "listcell"):
            p = _hostile(mode)
            try:
                with self.assertRaises(Fault) as c:
                    self.go(p)
                self.assertEqual(c.exception.code, "failed")
                with self.assertRaises(Fault):          # out of step from now on, answered at once
                    self.go(p)
            finally:
                p.close()

    def test_a_call_for_a_list_request_is_refused(self):
        p = _hostile("listin")
        try:
            self.assertEqual(self.go(p), "still served")
        finally:
            p.close()

    def test_a_malformed_manifest_leaves_no_process(self):
        before = set(subprocess.run(["pgrep", "-f", HOSTILE], capture_output=True, text=True).stdout.split())
        with self.assertRaises(ValueError):
            _hostile("badman")
        time.sleep(0.1)
        after = set(subprocess.run(["pgrep", "-f", HOSTILE], capture_output=True, text=True).stdout.split())
        self.assertEqual(after - before, set())

    def test_a_message_line_is_bounded(self):
        old = sdk.LINE_MAX
        sdk.LINE_MAX = 4096
        p = _hostile("bigline", "100000")
        try:
            with self.assertRaises(Fault) as c:
                self.go(p)
            self.assertEqual(c.exception.code, "failed")
        finally:
            sdk.LINE_MAX = old
            p.close()

    def test_a_cancelled_request_answered_by_a_cell_is_unwatched(self):
        r, w = os.pipe()
        p = _hostile("cell", stderr=w)
        os.close(w)
        try:
            with self.assertRaises(Fault) as c:
                self.go(p, "async.timeout(h.go({}), 0.05)", asyn=True)
            self.assertEqual(c.exception.code, "timeout")
            time.sleep(0.4)                     # the answer arrives after the cancel
            deadline = time.time() + 3
            while p._mux.cells and time.time() < deadline:
                time.sleep(0.05)
            self.assertEqual(p._mux.cells, {})
        finally:
            p.close()
            with os.fdopen(r) as f:
                self.assertIn("unwatch 1", f.read())


LOOP = '''
import sys
sys.path.insert(0, %r)
from lisse import Provider
from lisse.sdk import serve
p = Provider("org.test.loop", namespace="lp")
p.concurrent = True
@p.effect(input="{}", output="Any", authorization={"action": "lp.loop"})
def loop(ctx):
    return ctx.invoke("lp.loop", {})
serve(p)
''' % os.path.dirname(HERE)


class Nesting(unittest.TestCase):
    def test_provider_calls_nest_to_a_limit(self):
        for asyn in (False, True):
            p = ProcessProvider([sys.executable, "-c", LOOP])
            try:
                rt = lisse.Runtime()
                rt.register(p)
                ctx = rt.create_context("alice", "auth.allow_all")
                with self.assertRaises(Fault) as c:
                    if asyn:
                        asyncio.run(rt.execute_async(rt.run("lp.loop({})"), context=ctx))
                    else:
                        rt.execute(rt.run("lp.loop({})"), context=ctx)
                self.assertEqual(c.exception.code, "limit")
            finally:
                p.close()

    def test_composites_nest_to_a_limit(self):
        p = Provider("org.test.rec", namespace="rec")
        p.composites = {"down": "n => if n == 0 then extension.pure(0) else rec.down(n - 1)"}
        rt = lisse.Runtime()
        rt.register(p)                      # a provider with only composites
        ctx = rt.create_context("alice", "auth.allow_all")
        self.assertEqual(rt.execute(rt.run("rec.down(10)"), context=ctx), 0)
        with self.assertRaises(Fault) as c:
            rt.execute(rt.run("rec.down(1000)"), context=ctx)
        self.assertEqual(c.exception.code, "limit")


class Deadlines(unittest.TestCase):
    def test_a_poll_stops_a_long_match(self):
        progs = [
            'let re = intrinsic.require("regex.test"); let p = join(map(range(0, 500), _ => "(a?)"), "") + "b"; '
            're(p, join(map(range(0, 2000), _ => "a"), ""))',
            'let g = intrinsic.require("glob.match"); g("*" + join(map(range(0, 3000), _ => "a"), "") + "b", '
            'join(map(range(0, 60000), _ => "a"), ""))',
        ]
        for src in progs:
            t0 = [None]

            def poll():
                if t0[0] is not None and time.time() - t0[0] > 0.3:
                    raise Fault("cancelled", "deadline")
            rt = lisse.Runtime(poll=poll)
            t0[0] = time.time()
            with self.assertRaises(Fault) as c:
                rt.run(src)
            self.assertEqual(c.exception.code, "cancelled")
            self.assertLess(time.time() - t0[0], 3)


class Transfer(unittest.TestCase):
    def test_the_old_owner_loses_a_transferred_live_handle(self):
        rt = lisse.Runtime()
        p = Provider("org.test.mail", namespace="mail")

        class Inbox(lisse.Reader):
            n = 0

            def read(self):
                Inbox.n += 1
                return f"m{Inbox.n}"

        @p.effect(input="{}", output="Any", authorization={"action": "mail.open"})
        def open_inbox(ctx):
            return Inbox()
        rt.register(p)
        alice = rt.create_context("alice", "auth.allow_all")
        bob = rt.create_context("bob", "auth.allow_all")
        r = rt.execute(rt.run('do { s <- mail.open_inbox({}); x <- s.read(); r <- handle.export(s); '
                              '_ <- handle.transfer(r, "bob"); y <- attempt(s.read()); [x, y] }'), context=alice)
        self.assertEqual(r[0].value, "m1")
        self.assertEqual(r[1].tag, "err")
        self.assertEqual(r[1].value["code"], "closed")
        got = rt.execute(rt.run('do { s <- handle.import(resource.ref("std:Handle", 1)); a <- s.read(); [a] }'),
                         context=bob)
        self.assertEqual(got[0].value, "m2")


if __name__ == "__main__":
    unittest.main()
