"""Composition between the real native providers (spec/composition.md §1-4), across provider boundaries: cu-archive
reaching sources only through Openable (served by cu-fs, cu-proc and itself), cu-fs following links as secondary
accesses, cu-proc jobs as host-managed runtime resources, cu-utils on top. Each test is a property the architecture
claims, checked on the real binaries:

* an indirect access (a link met while an archive provider reads its source) is decided for the caller, as a
  secondary access, and refused where the link leads somewhere refused;
* forged nested references don't reach anything a policy refuses, and the source is never read;
* a reentrant call (an archive inside an archive: cu-archive reading through itself) is decided for the caller at
  every level, with the provenance of each level;
* a converted reference whose source is a job's output lives exactly as long as, and is usable exactly where, the
  job is (handle lifetimes, promotion, sharing across contexts, close);
* a native utility (cu-utils) over all of it stays inside the caller's authority.

    python3 -m unittest coreutils/tests/test_composition_real.py
"""

import asyncio
import io
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
CU = os.path.dirname(HERE)
sys.path.insert(0, os.path.dirname(CU))
sys.path.insert(0, CU)

import lisse  # noqa: E402
from lsh import Extension  # noqa: E402
import lsh  # noqa: E402

BIN = os.path.join(CU, "target", "debug")
CRATES = ("cu-fs", "cu-archive", "cu-proc", "cu-utils")


def q(s):
    return lisse.show(s)


def tar_of(path, members):
    with tarfile.open(path, "w") as t:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))


class Real(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if shutil.which("cargo") is None:
            raise unittest.SkipTest("cargo not available")
        argv = ["cargo", "build", "--offline", "--quiet", "--manifest-path", os.path.join(CU, "Cargo.toml")]
        for c in CRATES:
            argv += ["-p", c]
        r = subprocess.run(argv, capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError("cargo build failed:\n" + r.stderr[-3000:])

    def setUp(self):
        self.d = os.path.realpath(tempfile.mkdtemp(prefix="cu-compose-"))
        d = self.d
        os.makedirs(f"{d}/pub")
        os.makedirs(f"{d}/secret")
        with open(f"{d}/pub/doc.txt", "wb") as f:
            f.write(b"public words\n")
        tar_of(f"{d}/secret/s.tar", {"x.txt": b"secret text\n"})
        tar_of(f"{d}/pub/ok.tar", {"x.txt": b"public text\n"})
        with open(f"{d}/pub/ok.tar", "rb") as f:
            tar_of(f"{d}/pub/nest.tar", {"inner/ok.tar": f.read()})
        os.symlink("../secret/s.tar", f"{d}/pub/link.tar")
        self.audit = []
        self.s = lsh.Session("allow-all", bin_dir=BIN, provider_args={"fs": [d]}, out=io.StringIO(),
                             err=io.StringIO(), provider_stderr=subprocess.DEVNULL)
        for ns in ("fs", "archive", "proc", "utils"):
            self.assertIn(ns, {p.namespace for p in self.s.rt.providers.values()}, self.s.skipped)
        self.s.rt.audit = self.audit.append
        self.secret_denied = (f'auth.rules([[auth.under(ref("File", {q(d + "/secret")})), auth.deny], '
                              f'[_ => true, auth.allow]])')

    def tearDown(self):
        self.s.close()
        shutil.rmtree(self.d, ignore_errors=True)

    # helpers -------------------------------------------------------------------------------------------------------
    def ctx(self, principal, policy="auth.allow_all"):
        return self.s.rt.create_context(principal, policy)

    def run_(self, src, ctx=None):
        v = self.s.rt.run(src)
        if isinstance(v, Extension):
            return asyncio.run(self.s.rt.execute_async(v, context=ctx or self.s.ctx))
        return v

    def fault(self, src, ctx=None):
        with self.assertRaises(lisse.Fault) as c:
            self.run_(src, ctx)
        return c.exception

    def F(self, rel):
        return f'ref("File", {q(self.d + "/" + rel)})'

    def member_text(self, archive_src, name):
        """cat of the member called `name` that cu.find gives in the archive (no member id written by hand)."""
        return (f'do Extension {{ a <- {archive_src}; m <- cu.find(a, {q(name)}); <- cu.cat(m[0].ref) }}')

    def convert(self, ref_src):
        return f'resource.convert({ref_src}, "Archive")'

    # indirect access ------------------------------------------------------------------------------------------------
    def test_a_link_met_while_reading_a_source_is_a_secondary_access_for_the_caller(self):
        alice = self.ctx("alice", self.secret_denied)
        prog = self.member_text(self.convert(self.F("pub/link.tar")), "x.txt")
        self.assertEqual(self.fault(prog, alice).code, "denied")
        sec = [a for a in self.audit if a["secondary"]]
        self.assertTrue(sec, "the link was followed without asking")
        self.assertEqual({a["decision"] for a in sec}, {"deny"})
        self.assertEqual(sec[-1]["principal"], "alice")
        self.assertIn(self.d + "/pub/link.tar", [v.ref for v in sec[-1]["via"]])
        self.assertEqual(sec[-1]["provenance"][-1]["provider"], "org.lisse.coreutils.archive")
        self.assertFalse([a for a in self.audit if a["operation"] == "fs.open" and a["decision"] == "allow"
                          and any("/secret/" in str(r.ref) for r in a["resources"])])
        # where the policy allows the link's target, the same program reads through it
        self.audit.clear()
        self.assertEqual(self.run_(prog, self.ctx("bob")), "secret text\n")
        self.assertTrue([a for a in self.audit if a["secondary"] and a["decision"] == "allow"])

    def test_a_native_utility_over_an_archive_through_a_link_stays_in_the_callers_authority(self):
        alice = self.ctx("alice", self.secret_denied)
        prog = (f'do Extension {{ a <- {self.convert(self.F("pub/link.tar"))}; m <- cu.find(a, "x.txt"); '
                f'<- utils.wc({{of: m[0].ref}}) }}')
        self.assertEqual(self.fault(prog, alice).code, "denied")
        ok_prog = prog.replace("pub/link.tar", "pub/ok.tar")
        self.audit.clear()
        self.assertEqual(self.run_(ok_prog, alice)["lines"], 1)
        # the bytes reached cu-utils through two nested hops, each decided for alice: utils.wc -> archive -> fs
        deep = [a for a in self.audit if a["operation"] == "fs.open" and len(a["provenance"]) >= 2]
        self.assertTrue(deep)
        self.assertEqual({(a["principal"], a["authority"], a["decision"]) for a in deep},
                         {("alice", "context", "allow")})
        self.assertEqual([p["operation"] for p in deep[0]["provenance"]][:1], ["utils.wc"])

    # forged nested references ---------------------------------------------------------------------------------------
    def test_forged_nested_references_reach_nothing_refused(self):
        alice = self.ctx("alice", self.secret_denied)
        secret_archive = f'ref("Archive", {{of: {self.F("secret/s.tar")}}})'
        forged = [
            f'cu.cat(ref("Member", {{archive: {secret_archive}, path: "x.txt"}}))',
            f'cu.ls({secret_archive})',
            # the secret archive as the "source" of another archive: refused at its location chain
            f'cu.ls(ref("Archive", {{of: ref("Member", {{archive: {secret_archive}, path: "x.txt"}})}}))',
            # a path that climbs out of the archive: refused by canonicalization
            f'cu.cat(ref("Member", {{archive: ref("Archive", {{of: {self.F("pub/ok.tar")}}}), path: "../x"}}))',
        ]
        for src in forged:
            with self.subTest(src=src):
                self.audit.clear()
                self.assertEqual(self.fault(src, alice).code, "denied")
                self.assertFalse([a for a in self.audit if a["operation"] == "fs.open"], "the source was read")

    def test_a_forged_reference_to_another_contexts_job_output(self):
        alice, bob = self.ctx("alice"), self.ctx("bob")
        out = self.run_('do Extension { e <- proc.exec({argv: ["echo", "hi"]}); _ <- handle.promote(e.exec); '
                        '_ <- proc.wait({of: e.exec, seconds: 5}); <- Extension.pure(e.stdout) }', alice)
        self.assertEqual(self.run_(f"cu.cat({q(out)})", alice), "hi\n")
        for src in (f"cu.cat({q(out)})", f'cu.ls(ref("Archive", {{of: {q(out)}}}))'):
            with self.subTest(src=src):
                self.assertEqual(self.fault(src, bob).code, "denied")

    # reentrancy -----------------------------------------------------------------------------------------------------
    def test_an_archive_in_an_archive_is_decided_for_the_caller_at_every_level(self):
        alice = self.ctx("alice")
        prog = (f'do Extension {{ a <- {self.convert(self.F("pub/nest.tar"))}; i <- cu.find(a, "ok.tar"); '
                f'b <- resource.convert(i[0].ref, "Archive"); m <- cu.find(b, "x.txt"); <- cu.cat(m[0].ref) }}')
        self.assertEqual(self.run_(prog, alice), "public text\n")
        inner = [a for a in self.audit if a["operation"] == "archive.open" and a["provenance"]]
        self.assertTrue(inner, "the inner archive wasn't read through Openable")
        self.assertEqual({(a["principal"], a["authority"]) for a in inner}, {("alice", "context")})
        fs_reads = [a for a in self.audit if a["operation"] == "fs.open" and len(a["provenance"]) >= 2]
        self.assertTrue(fs_reads)                       # cu-archive -> cu-archive -> cu-fs
        self.assertEqual([p["provider"] for p in fs_reads[0]["provenance"]],
                         ["org.lisse.coreutils.archive", "org.lisse.coreutils.archive"])
        # a policy refusing the inner archive's bytes (members named *.tar) stops the inner level only
        carol = self.ctx("carol", 'r => if r.action == "content.read" && len(r.resources) > 0 && '
                                  'r.resources[0].type == "Member" && ends_with(r.resources[0].ref.path, ".tar") '
                                  'then auth.deny else auth.allow')
        self.assertEqual([e["name"] for e in self.run_(f'do Extension {{ a <- {self.convert(self.F("pub/nest.tar"))}; '
                                                         f'<- cu.ls(a) }}', carol)],
                         ["inner"])
        self.assertEqual(self.fault(prog, carol).code, "denied")

    # handle lifetimes and sharing -----------------------------------------------------------------------------------
    def tar_job(self, promote):
        """A job writing a tar to its stdout, the Archive its output converts to (returned to a later execution)."""
        keep = "_ <- handle.promote(e.exec); " if promote else ""
        return (f'do Extension {{ e <- proc.exec({{argv: ["tar", "cf", "-", "-C", {q(self.d + "/pub")}, "doc.txt"]}}); '
                f'{keep}_ <- proc.wait({{of: e.exec, seconds: 5}}); <- resource.convert(e.stdout, "Archive") }}')

    def test_an_archive_of_a_job_output_lives_with_the_job(self):
        alice = self.ctx("alice")
        # in one execution: the job's output is an archive like any Openable
        prog = self.tar_job(False).replace("<- resource.convert(e.stdout, \"Archive\") }",
                                           "a <- resource.convert(e.stdout, \"Archive\"); m <- cu.find(a, \"doc.txt\"); "
                                           "<- cu.cat(m[0].ref) }")
        self.assertEqual(self.run_(prog, alice), "public words\n")
        # not promoted: the job ends with its execution, and the converted reference with it
        a = self.run_(self.tar_job(False), alice)
        self.assertEqual(self.fault(f"cu.ls({q(a)})", alice).code, "denied")
        # promoted: usable in later executions of the same context
        a = self.run_(self.tar_job(True), alice)
        self.assertEqual([e["name"] for e in self.run_(f"cu.ls({q(a)})", alice)], ["doc.txt"])
        self.assertEqual(self.run_(self.member_text(f"Extension.pure({q(a)})", "doc.txt"), alice), "public words\n")

    def test_sharing_an_archive_of_a_job_across_contexts(self):
        alice, bob, carol = self.ctx("alice"), self.ctx("bob"), self.ctx("carol")
        a = self.run_(self.tar_job(True), alice)
        job = q(a.ref["of"].ref["exec"])
        ls = f"cu.ls({q(a)})"
        self.assertEqual(self.fault(ls, bob).code, "denied")              # not shared: like an invalid reference
        self.run_(f'handle.share({job}, "bob")', alice)
        self.assertEqual([e["name"] for e in self.run_(ls, bob)], ["doc.txt"])
        self.assertEqual(self.fault(ls, carol).code, "denied")
        self.assertEqual(self.fault(f'handle.share({job}, "carol")', bob).code, "denied")   # only the owner shares
        # access isn't authorization: bob's own policy still decides each use
        bob_ro = self.ctx("bob", 'r => if r.action == "content.read" then auth.deny else auth.allow')
        self.assertEqual(self.fault(self.member_text(f"Extension.pure({q(a)})", "doc.txt"), bob_ro).code, "denied")
        # the owner's context ends: the job is released, for everyone it was shared with
        alice.close()
        self.assertEqual(self.fault(ls, bob).code, "denied")

    def test_a_transferred_job_moves_its_archive(self):
        alice, bob = self.ctx("alice"), self.ctx("bob")
        a = self.run_(self.tar_job(True), alice)
        job = q(a.ref["of"].ref["exec"])
        self.run_(f'handle.transfer({job}, "bob")', alice)
        self.assertEqual([e["name"] for e in self.run_(f"cu.ls({q(a)})", bob)], ["doc.txt"])
        self.assertEqual(self.fault(f"cu.ls({q(a)})", alice).code, "denied")


if __name__ == "__main__":
    unittest.main()
