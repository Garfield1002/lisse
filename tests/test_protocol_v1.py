"""Protocol version 1 (docs/PROTOCOL.md "Version 1", spec/composition.md §1-§4) between the Python host and Python
provider processes: structured ids and parents over the wire, conversions whose provider reads the source through
the host, nested and reentrant calls, concurrency, host streams as arguments and results, cells, runtime
resources, provider authority, secondary accesses and cancellation of nested calls."""

import asyncio
import os
import sys
import time
import unittest

import lisse
from lisse import Provider, RefValue, Reader, Writer, END
from lisse.sdk import ProcessProvider
from lisse.values import Fault

HERE = os.path.dirname(os.path.abspath(__file__))


def _proc(ns, concurrent=False):
    argv = [sys.executable, os.path.join(HERE, "providers", "v1prov.py"), ns] + (["concurrent"] if concurrent else [])
    return ProcessProvider(argv)


def _files():
    """An in-process provider: Docs (Readable), a byte source, and a sink that records what it gets."""
    f = Provider("org.test.files", namespace="files")
    f.resource_type("Doc")
    f.got = []

    @f.effect(input="{of: Ref<Doc>}", output="Str", authorization={"action": "content.read", "target": "of"})
    def read(ctx, of):
        return "text of " + of.ref

    class Src(Reader):
        def __init__(self, chunks):
            self.chunks = list(chunks)

        def read(self):
            return self.chunks.pop(0) if self.chunks else END

    class Sink(Writer):
        def __init__(self):
            self.parts = []

        def write(self, x):
            self.parts.append(bytes(x))

        def close(self):
            f.got.append(b"".join(self.parts))

    @f.effect(input="{n: Int}", output="Any", authorization={"action": "content.read"})
    def source(ctx, n):
        return Src([b"abc"] * n)

    @f.effect(input="{}", output="Any", authorization={"action": "content.write"})
    def sink(ctx):
        return Sink()
    f.implements("Doc", "std.content:Readable", {"get": "read"})
    return f


class V1(unittest.TestCase):
    def setUp(self):
        self.audit = []
        self.rt = lisse.Runtime(audit=self.audit.append)
        self.provs = []
        self.files = _files()
        self.rt.register(self.files)
        self.ctx = self.rt.create_context("alice", "auth.allow_all")

    def tearDown(self):
        for p in self.provs:
            p.close()

    def start(self, ns, concurrent=False):
        p = _proc(ns, concurrent)
        self.provs.append(p)
        self.rt.register(p)
        return p

    def run_(self, src, ctx=None):
        return self.rt.execute(self.rt.run(src), context=ctx or self.ctx)

    def arun(self, src, ctx=None):
        t = time.monotonic()
        v = asyncio.run(self.rt.execute_async(self.rt.run(src), context=ctx or self.ctx))
        return v, time.monotonic() - t

    # §1: references --------------------------------------------------------------------------------------------
    def test_parents_over_the_wire_and_policies_on_locations(self):
        self.start("v1")
        self.assertEqual(repr(self.run_('resource.ancestors(ref("Node", "a//b/c"))')),
                         repr([RefValue("Node", "a/b"), RefValue("Node", "a")]))
        ctx = self.rt.create_context("bob", 'auth.rules([[auth.any_under(ref("Node", "a/secret")), auth.deny], '
                                            '[_ => true, auth.allow]])')
        self.assertEqual(self.run_('v1.node_get({of: ref("Node", "a/pub/x")})', ctx), "node a/pub/x")
        with self.assertRaises(Fault) as cm:
            self.run_('v1.node_get({of: ref("Node", "a/secret/deep/x")})', ctx)
        self.assertEqual(cm.exception.code, "denied")

    def test_a_parent_asked_during_a_callback_keeps_the_request_being_served(self):
        # regression (found by cu-fs following links): a provider that isn't concurrent asks allows twice in one
        # request; deciding the first asks the provider for parents (the policy reads locations). That pure
        # exchange took the request slot and cleared it, so the second allows was answered "no such request"
        # (closed) and read as a refusal
        self.start("v1")
        ctx = self.rt.create_context("bob", 'auth.rules([[auth.any_under(ref("Node", "elsewhere")), auth.deny], '
                                            '[_ => true, auth.allow]])')
        self.assertEqual(self.run_('v1.walk({of: ref("Node", "t/u")})', ctx), [True, True])

    def test_a_conversion_reads_its_source_through_the_host(self):
        self.start("v1")
        # the source is another provider's (in process): the process provider reads it with a nested call
        self.assertEqual(self.run_('do Extension { u <- resource.convert(ref("Doc", "d"), "Upper"); '
                                   'd <- interfaces.resolve("std.content:Readable", u); <- d.get() }'), "TEXT OF D")
        nested = [a for a in self.audit if a["operation"] == "files.read"]
        self.assertEqual(nested[-1]["provenance"], [{"operation": "v1.upper_get", "principal": "alice",
                                                     "provider": "org.test.v1"}])
        # its location is under its source: a policy on the source covers the converted resource
        ctx = self.rt.create_context("bob", 'auth.rules([[auth.any_under(ref("Doc", "d")), auth.deny], '
                                            '[_ => true, auth.allow]])')
        with self.assertRaises(Fault) as cm:
            self.run_('do Extension { u <- resource.convert(ref("Doc", "d"), "Upper"); <- v1.upper_get({of: u}) }',
                      ctx)
        self.assertEqual(cm.exception.code, "denied")

    def test_structured_ids_cross_the_wire(self):
        # (a concurrent provider: the nested call canonicalizes the provider's own type while it serves the call)
        self.start("cc", concurrent=True)
        v = self.run_('cc.call({operation: "cc.upper_get", args: {of: ref("cc_Upper", {of: ref("Doc", "x")})}})')
        self.assertEqual(v, "TEXT OF X")
        v, _ = self.arun('cc.call({operation: "cc.upper_get", args: {of: ref("cc_Upper", {of: ref("Doc", "x")})}})')
        self.assertEqual(v, "TEXT OF X")

    # §3: nested, reentrant, concurrent ---------------------------------------------------------------------------
    def test_a_reentrant_call_needs_a_concurrent_provider(self):
        self.start("v1")
        with self.assertRaises(Fault) as cm:
            self.run_('v1.depth({n: 2})')
        self.assertEqual(cm.exception.code, "failed")
        self.start("cc", concurrent=True)
        self.assertEqual(self.run_('cc.depth({n: 5})'), 5)
        v, _ = self.arun('cc.depth({n: 5})')
        self.assertEqual(v, 5)

    def test_nested_calls_are_decided_for_the_caller(self):
        self.start("v1")
        ctx = self.rt.create_context("bob", 'r => if r.operation == "files.read" then auth.deny else auth.allow')
        with self.assertRaises(Fault) as cm:
            self.run_('v1.call({operation: "files.read", args: {of: ref("Doc", "d")}})', ctx)
        self.assertEqual(cm.exception.code, "denied")
        # a restriction the provider states can only remove authority
        with self.assertRaises(Fault):
            self.run_('v1.call({operation: "files.read", args: {of: ref("Doc", "d")}, '
                      'authority: {restrict: {actions: ["tree.*"]}}})')
        self.assertEqual(self.run_('v1.call({operation: "files.read", args: {of: ref("Doc", "d")}, '
                                   'authority: {restrict: {actions: ["content.*"]}}})'), "text of d")
        self.assertEqual([a["authority"] for a in self.audit if a["operation"] == "files.read"][-2:],
                         ["delegated", "delegated"])

    def test_restriction_references_cross_the_wire(self):
        # references in a restriction are wire values (`$ref`); a concurrent provider may call itself
        self.start("cc", concurrent=True)
        under = 'authority: {restrict: {under: [ref("cc_Node", "a")]}}'
        self.assertEqual(self.run_('cc.call({operation: "cc.node_get", args: {of: ref("cc_Node", "a/b")}, %s})'
                                   % under), "node a/b")
        with self.assertRaises(Fault) as cm:
            self.run_('cc.call({operation: "cc.node_get", args: {of: ref("cc_Node", "z")}, %s})' % under)
        self.assertEqual(cm.exception.code, "denied")

    def test_provider_authority_is_explicit_and_never_the_callers(self):
        p = self.start("v1")
        ctx = self.rt.create_context("bob", 'r => if r.operation == "files.read" then auth.deny else auth.allow')
        src = 'v1.call({operation: "files.read", args: {of: ref("Doc", "creds")}, authority: "provider"})'
        with self.assertRaises(Fault) as cm:                      # no grant
            self.run_(src, ctx)
        self.assertEqual(cm.exception.code, "denied")
        self.rt.grant(p.id, "call", 'r => if r.operation == "files.read" then auth.allow else auth.deny')
        self.assertEqual(self.run_(src, ctx), "text of creds")    # the caller couldn't, the provider can
        last = [a for a in self.audit if a["operation"] == "files.read"][-1]
        self.assertEqual((last["principal"], last["authority"]), ("provider:org.test.v1", "provider"))
        # never propagated: the grant doesn't let the provider act for the caller without asking for it
        with self.assertRaises(Fault):
            self.run_('v1.call({operation: "files.read", args: {of: ref("Doc", "creds")}})', ctx)
        self.rt.revoke(p.id, "call")
        with self.assertRaises(Fault):
            self.run_(src, ctx)

    def test_secondary_accesses_carry_via(self):
        self.start("v1")
        ctx = self.rt.create_context("bob", 'r => if r.secondary && len(r.via) == 1 && '
                                            'ends_with(r.resources[0].ref, "secret") then auth.deny else auth.allow')
        self.assertEqual(self.run_('v1.walk({of: ref("Node", "top")})', ctx), [True, False])

    def test_concurrent_requests_overlap(self):
        self.start("cc", concurrent=True)
        v, took = self.arun('async.all([cc.sleep({seconds: 0.6}), cc.sleep({seconds: 0.6})])')
        self.assertEqual(v, ["slept", "slept"])
        self.assertLess(took, 1.1)

    def test_cancelling_a_call_cancels_what_it_called(self):
        self.start("v1")
        self.start("other")
        v, took = self.arun('attempt(async.timeout(v1.call({operation: "other.sleep", args: {seconds: 5}}), 0.2))')
        self.assertEqual(v.value["code"], "timeout")
        self.assertLess(took, 2.5)
        v, _ = self.arun('other.sleep({seconds: 0})')             # in step, free
        self.assertEqual(v, "slept")

    # host streams, cells, runtime resources ---------------------------------------------------------------------
    def test_host_streams_as_arguments_and_results(self):
        self.start("v1")
        self.assertEqual(self.run_('do Extension { s <- files.source({n: 4}); <- v1.count({src: s}) }'), 12)
        self.assertEqual(self.run_('do Extension { s <- files.source({n: 2}); t <- v1.hand_back({src: s}); '
                                   '<- Extension.map(stream.collect(t), bytes.concat) }').data, b"abcabc")
        self.assertEqual(self.run_('do Extension { s <- files.source({n: 2}); t <- v1.upper_stream({src: s}); '
                                   '<- Extension.map(stream.collect(t), bytes.concat) }').data, b"ABCABC")
        self.assertEqual(self.run_('do Extension { s <- files.source({n: 3}); w <- files.sink({}); '
                                   '<- v1.pipe({src: s, dst: w}) }'), 3)
        self.assertEqual(self.files.got[-1], b"abcabcabc")

    def test_a_stream_of_another_execution_is_not_visible(self):
        self.start("v1")
        with self.assertRaises(Fault) as cm:
            self.rt.execute(self.rt.run('v1.count({src: {"$stream": 1}})'), context=self.ctx)
        self.assertIn(cm.exception.code, ("closed", "type", "failed"))

    def test_cells_cross_the_protocol(self):
        self.start("v1")
        v, _ = self.arun('do Extension { w <- v1.counter({n: 5}); '
                         '<- (letrec go = s => if s.value >= 5 then Extension.pure(s.value) '
                         'else Extension.flat_map(watch.next(w, s.revision), go); '
                         'Extension.flat_map(watch.snapshot(w), go)) }')
        self.assertEqual(v, 5)

    def test_runtime_resources_belong_to_their_execution(self):
        self.start("v1")
        j = self.run_('v1.start({})')
        with self.assertRaises(Fault) as cm:                       # the execution that made it has ended
            self.run_(f'v1.job({{of: ref("Job", {j.ref})}})')
        self.assertEqual(cm.exception.code, "denied")
        for _ in range(50):
            if j.ref in self.run_('v1.released({})'):
                break
            time.sleep(0.02)
        self.assertIn(j.ref, self.run_('v1.released({})'))
        # promoted: it lives with the context, and another principal can't use it unless shared
        j2 = self.run_('do Extension { j <- v1.start({}); _ <- handle.promote(j); <- Extension.pure(j) }')
        self.assertEqual(self.run_(f'v1.job({{of: ref("Job", {j2.ref})}})'), "running")
        bob = self.rt.create_context("bob", "auth.allow_all")
        with self.assertRaises(Fault):
            self.run_(f'v1.job({{of: ref("Job", {j2.ref})}})', bob)
        self.run_(f'handle.share(ref("Job", {j2.ref}), "bob")')
        self.assertEqual(self.run_(f'v1.job({{of: ref("Job", {j2.ref})}})', bob), "running")


if __name__ == "__main__":
    unittest.main()
