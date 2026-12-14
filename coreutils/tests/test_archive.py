"""The archive provider (cu-archive) driven from Lisse programs under real policies, with the real cu-fs: archives
reached only by explicit conversion (`resource.convert(r, "Archive")`, spec/composition.md §1.5) from any
`cu.content:Openable`, the generic consumers of lib/cu.lis unchanged on Archives and Members, nested archives (a
nested call back into cu-archive), forged references, authorization through the location chain and through the
nested read of the source (decided for the caller), no caching across requests, and hostile archives (traversal
names, bombs, damaged data).

    python3 -m unittest coreutils/tests/test_archive.py
"""

import functools
import gzip
import io
import os
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
CU = os.path.dirname(HERE)
ROOT = os.path.dirname(CU)
sys.path.insert(0, ROOT)
import lisse  # noqa: E402
from lisse.sdk import ProcessProvider  # noqa: E402

BINS = os.path.join(CU, "target", "debug")
BIN = os.path.join(BINS, "cu-archive")
READ_ONLY = 'r => if r.action == "search" || ends_with(r.action, ".read") then auth.allow else auth.deny'
BIG = b"".join(b"line %06d of a big member\n" % i for i in range(20000))       # ~520 KB, many chunks


def q(s):
    return lisse.show(s)


def build():
    if shutil.which("cargo") is None:
        raise unittest.SkipTest("cargo not available")
    r = subprocess.run(["cargo", "build", "--offline", "--quiet", "--manifest-path", os.path.join(CU, "Cargo.toml"),
                        "-p", "cu-archive", "-p", "cu-fs", "-p", "cu-git", "-p", "cu-http"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError("cargo build failed:\n" + r.stderr[-3000:])


def loader(name):
    f = {"cu": "cu.lis", "iface": "interfaces.lis"}.get(name)
    if f:
        with open(os.path.join(CU, "lib", f), encoding="utf-8") as fh:
            return fh.read()
    return None


# ------------------------------------------------------------------------------------------------- fixtures

def tar_add(t, name, data=b"", type_=tarfile.REGTYPE, link=""):
    ti = tarfile.TarInfo(name)
    ti.type, ti.size, ti.linkname, ti.mtime = type_, len(data), link, 1_700_000_000
    t.addfile(ti, io.BytesIO(data) if type_ == tarfile.REGTYPE else None)


def make_fixtures(d):
    with zipfile.ZipFile(os.path.join(d, "t.zip"), "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("docs/readme.txt", "hello from a zip\nsecond line\n")
        z.writestr("docs/notes/todo.txt", "alpha\nbeta needle\ngamma\n")
        z.writestr("big.txt", BIG)
        z.writestr("stored.txt", "kept as is\n", compress_type=zipfile.ZIP_STORED)
        z.writestr("empty/", "")
    for name, mode in (("t.tar", "w"), ("t.tar.gz", "w:gz")):
        with tarfile.open(os.path.join(d, name), mode, format=tarfile.GNU_FORMAT) as t:
            tar_add(t, "docs/", type_=tarfile.DIRTYPE)
            tar_add(t, "docs/readme.txt", b"hello from a tar\nsecond line\n")
            tar_add(t, "docs/notes/todo.txt", b"alpha\nbeta needle\ngamma\n")
            tar_add(t, "big.txt", BIG)
            tar_add(t, "L" * 120 + "/deep.txt", b"a long name\n")
            tar_add(t, "link", type_=tarfile.SYMTYPE, link="docs/readme.txt")
            tar_add(t, "hard", type_=tarfile.LNKTYPE, link="docs/readme.txt")
    # nested: a tar inside a tar, a zip inside a tar.gz
    with tarfile.open(os.path.join(d, "outer.tar"), "w") as t:
        t.add(os.path.join(d, "t.tar"), arcname="inner/t.tar")
    with tarfile.open(os.path.join(d, "outer.tar.gz"), "w:gz") as t:
        t.add(os.path.join(d, "t.zip"), arcname="inner/t.zip")
    # hostile names
    with zipfile.ZipFile(os.path.join(d, "evil.zip"), "w") as z:
        for n in ("../escape.txt", "/abs.txt", "ok/../../up.txt", "back\\slash.txt", "ctl\x01.txt", "fine.txt"):
            z.writestr(zipfile.ZipInfo(n), "x")
    with tarfile.open(os.path.join(d, "evil.tar"), "w", format=tarfile.GNU_FORMAT) as t:
        for n in ("../escape.txt", "/abs.txt", "fine.txt"):
            tar_add(t, n, b"x")
        tar_add(t, "fine.txt/below", b"under a file")          # below a file: refused
    with tarfile.open(os.path.join(d, "pax.tar"), "w", format=tarfile.PAX_FORMAT) as t:
        ti = tarfile.TarInfo("bloated.txt")
        ti.pax_headers = {"comment": "x" * (2 << 20)}
        t.addfile(ti, io.BytesIO(b""))
    bomb(d)
    with open(os.path.join(d, "not-an-archive"), "wb") as f:
        f.write(b"just text, no archive\n" * 40)
    os.makedirs(os.path.join(d, "secret"))
    shutil.copy(os.path.join(d, "t.tar"), os.path.join(d, "secret", "s.tar"))


def cd_records(data):
    """(eocd offset, cd offset, cd size, [(offset, record bytes)]) of a zip."""
    e = data.rfind(b"PK\x05\x06")
    cd_size, cd_off = struct.unpack("<II", data[e + 12:e + 20])
    recs, i = [], cd_off
    while i < cd_off + cd_size:
        nl, xl, cl = struct.unpack("<HHH", data[i + 28:i + 34])
        recs.append((i, data[i:i + 46 + nl + xl + cl]))
        i += 46 + nl + xl + cl
    return e, cd_off, cd_size, recs


def bomb(d):
    zeros = b"\0" * 5_000_000
    # 1. a size lie: the header says 100 bytes, the deflate stream makes 5 MB
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("liar.bin", zeros)
    data = bytearray(buf.getvalue())
    struct.pack_into("<I", data, 22, 100)                                   # local header
    _, _, _, recs = cd_records(bytes(data))
    struct.pack_into("<I", data, recs[0][0] + 24, 100)                      # central directory
    with open(os.path.join(d, "liar.zip"), "wb") as f:
        f.write(data)
    # 2. an absurd claim: 2 GB from a few KB
    data2 = bytearray(buf.getvalue())
    struct.pack_into("<I", data2, 22, 2_000_000_000)
    struct.pack_into("<I", data2, recs[0][0] + 24, 2_000_000_000)
    with open(os.path.join(d, "claim.zip"), "wb") as f:
        f.write(data2)
    # 3. overlapping entries: a second directory record pointing at the same data (the overlapping-file bomb)
    data3 = buf.getvalue()
    e, cd_off, cd_size, recs = cd_records(data3)
    rec2 = recs[0][1].replace(b"liar.bin", b"copy.bin")
    cd = recs[0][1] + rec2
    eocd = bytearray(data3[e:])
    struct.pack_into("<HHII", eocd, 8, 2, 2, len(cd), cd_off)
    with open(os.path.join(d, "overlap.zip"), "wb") as f:
        f.write(data3[:cd_off] + cd + bytes(eocd))
    # 4. damaged data: a stored member with one byte flipped (its CRC no longer matches)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        z.writestr("data.txt", b"precious data\n" * 10)
    data4 = bytearray(buf.getvalue())
    i = data4.find(b"precious")
    data4[i] ^= 0x20
    with open(os.path.join(d, "crc.zip"), "wb") as f:
        f.write(data4)
    # 5. a truncated tar.gz
    with open(os.path.join(d, "t.tar.gz"), "rb") as f:
        tgz = f.read()
    with open(os.path.join(d, "cut.tar.gz"), "wb") as f:
        f.write(tgz[:len(tgz) // 2])
    # 6. overlapping through the local header: the directory's spans are disjoint, but a's local extra length moves
    # a's data onto b's (what an open reads)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        z.writestr("a", b"A" * 64)
        z.writestr("b", b"B" * 64)
    data6 = bytearray(buf.getvalue())
    _, _, _, recs = cd_records(bytes(data6))
    b_lho = struct.unpack_from("<I", recs[1][1], 42)[0]
    struct.pack_into("<H", data6, 28, b_lho)                                 # a's local extra length
    struct.pack_into("<I", data6, recs[0][0] + 16, struct.unpack_from("<I", recs[1][1], 16)[0])   # b's CRC
    with open(os.path.join(d, "overlap-local.zip"), "wb") as f:
        f.write(data6)
    # 7. gzip: two members (as `cat a.gz b.gz` makes: one gzip file), zero padding, and trailing bytes
    with open(os.path.join(d, "t.tar"), "rb") as f:
        tar = f.read()
    k = len(tar) // 3
    for name, data in (("two.tar.gz", gzip.compress(tar[:k]) + gzip.compress(tar[k:])),
                       ("padded.tar.gz", gzip.compress(tar) + b"\0" * 1000),
                       ("junk.tar.gz", gzip.compress(tar) + b"junk")):
        with open(os.path.join(d, name), "wb") as f:
            f.write(data)


# ------------------------------------------------------------------------------------------------------ tests

class Base(unittest.TestCase):
    policy = "auth.allow_all"

    @classmethod
    def setUpClass(cls):
        build()
        cls.dir = tempfile.mkdtemp(prefix="cuar")
        make_fixtures(cls.dir)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    def setUp(self):
        self.errlog = tempfile.TemporaryFile()
        self.audit = []
        self.rt = lisse.Runtime(modules=loader, audit=self.audit.append)
        self.proc = ProcessProvider([BIN], stderr=self.errlog)
        self.fs = ProcessProvider([os.path.join(BINS, "cu-fs")], stderr=subprocess.DEVNULL)
        self.rt.register(self.proc)
        self.rt.register(self.fs)
        self.ctx = self.rt.create_context("alice", self.policy)

    def tearDown(self):
        self.proc.close()
        self.fs.close()
        self.errlog.close()

    def stderr(self):
        self.errlog.seek(0)
        return self.errlog.read().decode()

    def go(self, src, ctx=None):
        return self.rt.execute(self.rt.run(src), context=ctx or self.ctx)

    def val(self, src):
        """The value of a pure expression (a reference: canonicalized when it is used, not here)."""
        return self.go(f"Extension.pure({src})")

    def same(self, a, b):
        """Equal as Lisse values (a RefValue has no Python equality: compared shown)."""
        self.assertEqual(lisse.show(a), lisse.show(b))

    def fault(self, src, ctx=None):
        with self.assertRaises(lisse.Fault) as c:
            self.go(src, ctx)
        return c.exception

    def F(self, name):
        return f'ref("File", {q(os.path.join(self.dir, name))})'

    def A(self, name):
        """The Archive of the file `name` (written by hand: the same as resource.convert gives, checked below)."""
        return f'ref("Archive", {{of: {self.F(name)}}})'

    def m(self, archive, inner=""):
        return f'ref("Member", {{archive: {self.A(archive)}, path: {q(inner)}}})'


class Conversion(Base):
    def test_convert_from_a_file(self):
        for a in ("t.zip", "t.tar", "t.tar.gz"):
            with self.subTest(a):
                got = self.go(f'resource.convert({self.F(a)}, "Archive")')
                self.same(got, self.val(self.A(a)))
                self.same([got.type, got.ref["of"]], ["Archive", lisse.RefValue("File", f"{self.dir}/{a}")])
        self.assertIn("Archive", self.go(f'resource.conversions({self.F("t.zip")})'))
        info = self.val('resource.info("Archive")')
        self.assertEqual(info.value["provider"], "org.lisse.coreutils.archive")
        self.assertEqual(sorted(info.value["interfaces"]), ["cu.entry:Stat", "cu.tree:Listable"])
        # converting is naming: nothing is read
        self.assertNotIn("source", self.stderr())

    def test_consumers_through_a_conversion(self):
        src = (f'do Extension {{ a <- resource.convert({self.F("t.tar.gz")}, "Archive"); '
               f'<- Extension.map(cu.ls(a), ks => map(ks, k => k.name)) }}')
        self.assertEqual(self.go(src), ["L" * 120, "big.txt", "docs", "hard", "link"])

    def test_converting_what_is_not_openable_is_refused(self):
        # an Archive is Listable and Stat, not Openable: nothing converts it
        f = self.fault(f'resource.convert({self.A("t.tar")}, "Archive")')
        self.assertEqual(f.code, "no_implementation")
        self.assertEqual(self.go(f'resource.conversions({self.A("t.tar")})'), [])

    def test_a_hand_made_archive_of_what_is_not_openable_fails_when_used(self):
        forged = f'ref("Archive", {{of: {self.A("t.tar")}}})'
        self.val(forged)                                       # a well-formed reference: naming isn't access
        for use in (f'cu.ls({forged})', f'cu.stat({forged})',
                    f'cu.cat(ref("Member", {{archive: {forged}, path: "docs/readme.txt"}}))'):
            with self.subTest(use):
                self.assertEqual(self.fault(use).code, "no_implementation")
        # the host refused the nested resolve: the provider read nothing and learned nothing about t.tar
        self.assertNotIn("source", self.stderr())
        self.assertFalse([a for a in self.audit if a["operation"] == "fs.open"])


class Consumers(Base):
    """The generic consumers, written once, on Archives and Members of every format: no glue."""

    def test_ls_tree_cat_on_every_format(self):
        for a in ("t.zip", "t.tar", "t.tar.gz"):
            with self.subTest(a):
                names = self.go(f'Extension.map(cu.ls({self.A(a)}), ks => map(ks, k => k.name))')
                self.assertIn("big.txt", names)
                self.assertIn("docs", names)
                self.same(self.go(f'cu.ls({self.m(a)})'), self.go(f'cu.ls({self.A(a)})'))   # the root
                tree = self.go(f'cu.tree({self.A(a)})')
                self.assertIn("docs/", tree)
                self.assertIn("    todo.txt", tree)
                self.assertTrue(self.go(f'cu.cat({self.m(a, "docs/readme.txt")})').startswith("hello from a"))
                self.assertEqual(self.go(f'cu.head({self.m(a, "big.txt")}, 2)'),
                                 ["line 000000 of a big member", "line 000001 of a big member"])
                self.assertEqual(self.go(f'cu.wc({self.m(a, "docs/notes/todo.txt")})'),
                                 {"lines": 3, "words": 4, "chars": 24, "bytes": 24})
                hits = self.go(f'cu.grep_tree({self.A(a)}, "needle")')
                self.assertEqual([(h["n"], h["text"]) for h in hits], [(2, "beta needle")])

    def test_child_refs_are_structured_members(self):
        kids = self.go(f'cu.ls({self.m("t.tar", "docs")})')
        self.assertEqual([(k["name"], k["kind"]) for k in kids], [("notes", "dir"), ("readme.txt", "file")])
        self.same(kids[1]["ref"], self.val(self.m("t.tar", "docs/readme.txt")))

    def test_big_member_streams_in_chunks_and_round_trips(self):
        for a in ("t.zip", "t.tar", "t.tar.gz"):
            with self.subTest(a):
                b = self.go(f'cu.content({self.m(a, "big.txt")})')
                self.assertEqual(b.data, BIG)
                n = self.go(f'do Extension {{ r <- cu.open({self.m(a, "big.txt")}); '
                            f'xs <- stream.collect(r); <- Extension.pure(len(xs)) }}')
                self.assertGreater(n, 5)                      # chunks, never the whole member in one JSON value

    def test_stat_du_and_find(self):
        s = self.go(f'cu.stat({self.m("t.tar", "big.txt")})')
        self.assertEqual((s["kind"], s["name"], s["size"].value, s["modified"].value),
                         ("file", "big.txt", len(BIG), 1_700_000_000))
        z = self.go(f'cu.stat({self.m("t.zip", "big.txt")})')
        self.assertEqual(z["modified"].tag, "unknown")       # a DOS time has no time zone: not guessed
        for r in (self.A("t.zip"), self.m("t.zip")):
            root = self.go(f'cu.stat({r})')
            # named after its source, as the source's own Stat says (through the host)
            self.assertEqual((root["kind"], root["name"], root["container"]), ("dir", "t.zip", True))
            self.assertEqual(root["modified"].tag, "known")
        du = self.go(f'cu.du({self.A("t.zip")})')
        self.assertEqual(du["files"], 4)
        self.assertEqual(du["unknown"], 0)
        found = self.go(f'cu.find({self.A("t.tar.gz")}, "todo")')
        self.same([f["ref"] for f in found], [self.val(self.m("t.tar.gz", "docs/notes/todo.txt"))])

    def test_diff_across_formats(self):
        d = self.go(f'cu.diff({self.m("t.zip", "docs/readme.txt")}, {self.m("t.tar", "docs/readme.txt")})')
        self.assertFalse(d["same"])
        self.assertEqual(d["lines"], ["- hello from a zip", "+ hello from a tar", "  second line"])

    def test_links_in_a_tar(self):
        kinds = {k["name"]: k["kind"] for k in self.go(f'cu.ls({self.A("t.tar")})')}
        self.assertEqual((kinds["link"], kinds["hard"]), ("link", "link"))
        self.assertEqual(self.go(f'cu.cat({self.m("t.tar", "hard")})'), "hello from a tar\nsecond line\n")
        f = self.fault(f'cu.cat({self.m("t.tar", "link")})')
        self.assertEqual(f.code, "failed")
        self.assertIn("symbolic link", f.message)

    def test_readable_and_missing(self):
        self.assertEqual(self.go(f'archive.get({{of: {self.m("t.zip", "stored.txt")}}})'), "kept as is\n")
        self.assertEqual(self.fault(f'cu.cat({self.m("t.zip", "nope.txt")})').code, "not_found")
        self.assertEqual(self.fault(f'cu.ls({self.A("missing.zip")})').code, "not_found")   # the source's fault
        self.assertEqual(self.fault(f'cu.ls({self.m("t.zip", "big.txt")})').code, "failed")
        self.assertIn("folder", self.fault(f'cu.cat({self.m("t.zip")})').message)
        self.assertIn("not a file", self.fault(f'cu.cat({self.m("t.zip", "docs")})').message)

    def test_cp_out_of_an_archive(self):
        out = os.path.join(self.dir, "copied.txt")
        self.go(f'cu.cp({self.m("t.tar", "docs/readme.txt")}, ref("File", {q(out)}))')
        with open(out) as f:
            self.assertEqual(f.read(), "hello from a tar\nsecond line\n")

    def test_fs_folder_walk_descends_into_archives_by_conversion(self):
        # the consumer names a type, never an id grammar (spec/composition.md §1.5)
        via = '{via: e => if ends_with(e.name, ".tar") then some(ref("Archive", {of: e.ref})) else none}'
        found = self.go(f'cu.find({self.F("secret")}, "", {via})')
        self.assertIn("readme.txt", [f["name"] for f in found])


class Canonical(Base):
    def test_policy_sees_canonical_members(self):
        seen = []
        self.ctx = self.rt.create_context("alice", lambda r: (seen.append(list(r["resources"])), "allow")[1])
        self.go(f'cu.cat(ref("Member", {{archive: ref("Archive", {{of: ref("File", {q(self.dir + "//./t.zip")})}}), '
                f'path: "./docs//readme.txt/"}}))')
        self.assertIn(lisse.show([self.val(self.m("t.zip", "docs/readme.txt"))]), [lisse.show(x) for x in seen])

    def test_refused_references(self):
        bad = [
            f'ref("Archive", {q(self.dir + "/t.zip")})',                       # not {of}
            f'ref("Archive", {{of: {q(self.dir + "/t.zip")}}})',                # of isn't a reference
            f'ref("Archive", {{of: {self.F("t.zip")}, extra: 1}})',
            'ref("Archive", {})',
            f'ref("Archive", {{of: ref("File", "relative.zip")}})',             # the source refused by its type
            f'ref("Archive", {{of: ref("Nope", "x")}})',                        # an unknown type
            f'ref("Member", {q(self.dir + "/t.zip!docs/readme.txt")})',        # the old string ids
            f'ref("Member", {{archive: {self.A("t.zip")}}})',
            f'ref("Member", {{archive: {self.A("t.zip")}, path: 1}})',
            f'ref("Member", {{archive: {self.A("t.zip")}, path: "x", more: 1}})',
            f'ref("Member", {{archive: {self.F("t.zip")}, path: "x"}})',       # archive isn't an Archive
            f'ref("Member", {{archive: {self.m("t.zip", "x")}, path: "y"}})',
        ] + [self.m("t.zip", p) for p in ("../x", "a/../../x", "/abs", "a\\b", "a\nb", "a\x01b")]
        for r in bad:
            with self.subTest(r):
                f = self.fault(f'cu.stat({r})')
                self.assertEqual(f.code, "denied")          # worded like a policy's deny: no validity oracle
        self.assertNotIn("source", self.stderr())

    def test_parents(self):
        chain = self.go(f'resource.ancestors({self.m("t.tar", "docs/notes/todo.txt")})')
        self.same(chain[:4], [self.val(self.m("t.tar", "docs/notes")), self.val(self.m("t.tar", "docs")),
                                     self.val(self.m("t.tar")), self.val(self.A("t.tar"))])
        self.same(chain[4], self.val(self.F("t.tar")))            # the converted type's default: its source
        self.assertTrue(self.go(f'resource.within({self.m("t.tar", "docs")}, {self.F("t.tar")})'))
        self.assertFalse(self.go(f'resource.within({self.m("t.tar", "docs")}, {self.F("t.zip")})'))


class NoCache(Base):
    def test_every_operation_reads_the_source_again(self):
        p = os.path.join(self.dir, "changing.tar")
        for text in (b"first\n", b"second\n"):
            with tarfile.open(p, "w") as t:
                tar_add(t, "x.txt", text)
            self.assertEqual(self.go(f'cu.cat({self.m("changing.tar", "x.txt")})'), text.decode())
        self.assertEqual(self.stderr().count("source "), 2)
        for _ in range(3):
            self.assertIn("damaged", self.fault(f'cu.ls({self.A("cut.tar.gz")})').message)
        self.assertEqual(self.stderr().count("source "), 5)              # a failure isn't kept either

    def test_a_source_over_the_limit_is_a_fault(self):
        p = os.path.join(self.dir, "huge.bin")
        with open(p, "wb") as f:
            f.truncate((64 << 20) + 1)
        try:
            f = self.fault(f'cu.ls({self.A("huge.bin")})')
            self.assertEqual(f.code, "failed")
            self.assertIn("over 64 MiB", f.message)
        finally:
            os.remove(p)
        self.assertIn("docs", [k["name"] for k in self.go(f'cu.ls({self.A("t.zip")})')])


class Nested(Base):
    def test_a_tar_inside_a_tar(self):
        inner = f'ref("Archive", {{of: {self.m("outer.tar", "inner/t.tar")}}})'
        self.same(self.go(f'resource.convert({self.m("outer.tar", "inner/t.tar")}, "Archive")'),
                         self.val(inner))
        self.assertIn("    todo.txt", self.go(f'cu.tree({inner})'))
        m = f'ref("Member", {{archive: {inner}, path: "docs/readme.txt"}})'
        self.assertEqual(self.go(f'cu.cat({m})'), "hello from a tar\nsecond line\n")
        # the chain climbs out of both archives to the file
        chain = self.go(f'resource.ancestors({m})')
        self.assertIn(lisse.show(self.val(self.F("outer.tar"))), [lisse.show(x) for x in chain])
        self.assertIn(lisse.show(self.val(self.m("outer.tar", "inner/t.tar"))), [lisse.show(x) for x in chain])
        # the nested read of the inner archive is decided for the caller, under the outer operation
        opens = [a for a in self.audit if a["operation"] == "archive.open"]
        nested = [a for a in opens if a["provenance"]]
        self.assertTrue(nested)
        self.assertEqual([x["operation"] for x in nested[-1]["provenance"]], ["archive.open"])
        self.same(nested[-1]["resources"], [self.val(self.m("outer.tar", "inner/t.tar"))])
        self.assertEqual(nested[-1]["principal"], "alice")
        self.assertEqual(nested[-1]["authority"], "context")
        self.assertIn("open inner/t.tar", self.stderr())

    def test_a_zip_inside_a_tar_gz(self):
        src = (f'do Extension {{ a <- resource.convert({self.F("outer.tar.gz")}, "Archive"); '
               f'b <- resource.convert(ref("Member", {{archive: a, path: "inner/t.zip"}}), "Archive"); '
               f'<- cu.cat(ref("Member", {{archive: b, path: "docs/notes/todo.txt"}})) }}')
        self.assertEqual(self.go(src), "alpha\nbeta needle\ngamma\n")
        found = self.go(f'cu.find(ref("Archive", {{of: {self.m("outer.tar.gz", "inner/t.zip")}}}), "todo")')
        self.assertEqual([f["name"] for f in found], ["todo.txt"])


class Policies(Base):
    def test_a_policy_on_the_source_covers_the_archive_and_its_members(self):
        self.ctx = self.rt.create_context("alice", f'auth.rules([[auth.under({self.F("t.tar")}), auth.deny], '
                                                   f'[_ => true, auth.allow]])')
        for use in (f'cu.ls({self.A("t.tar")})', f'cu.stat({self.A("t.tar")})', f'cu.ls({self.m("t.tar")})',
                    f'cu.cat({self.m("t.tar", "docs/readme.txt")})', f'cu.stat({self.m("t.tar", "docs")})'):
            with self.subTest(use):
                self.assertEqual(self.fault(use).code, "denied")
        self.assertNotIn("source", self.stderr())                         # never read
        self.assertIn("docs", [k["name"] for k in self.go(f'cu.ls({self.A("t.zip")})')])

    def test_a_policy_on_a_folder_covers_archives_in_it(self):
        if self.go(f'resource.parent({self.F("secret/s.tar")})').tag != "some":
            self.skipTest("cu-fs declares no parent for File: a folder's chain stops at the file")
        self.ctx = self.rt.create_context("alice", f'auth.rules([[auth.under({self.F("secret")}), auth.deny], '
                                                   f'[_ => true, auth.allow]])')
        self.assertEqual(self.fault(f'cu.cat({self.m("secret/s.tar", "docs/readme.txt")})').code, "denied")
        self.assertIn("hello", self.go(f'cu.cat({self.m("t.tar", "docs/readme.txt")})'))

    def test_the_source_read_is_decided_for_the_caller(self):
        # the archive operations are allowed; reading any File's content isn't
        self.ctx = self.rt.create_context("alice", 'r => if r.action == "content.read" && len(r.resources) > 0 '
                                                   '&& all(r.resources, x => x.type == "File") '
                                                   'then auth.deny else auth.allow')
        for use, op in ((f'cu.ls({self.A("t.tar")})', "archive.list"),
                        (f'cu.cat({self.m("t.tar", "docs/readme.txt")})', "archive.open"),
                        (f'cu.stat({self.m("t.tar", "big.txt")})', "archive.stat")):
            with self.subTest(use):
                self.assertEqual(self.fault(use).code, "denied")
                outer = [a for a in self.audit if a["operation"] == op][-1]
                self.assertEqual((outer["decision"], outer["provenance"]), ("allow", []))
                inner = [a for a in self.audit if a["operation"] == "fs.open"][-1]
                self.assertEqual(inner["decision"], "deny")
                self.assertEqual(inner["authority"], "context")
                self.assertEqual(inner["principal"], "alice")
                self.assertEqual([p["operation"] for p in inner["provenance"]], [op])
                self.same(inner["resources"], [self.val(self.F("t.tar"))])
        self.assertNotIn("source", self.stderr())
        # another principal whose policy allows it reads the same members (nothing kept from the refusal)
        bob = self.rt.create_context("bob", "auth.allow_all")
        self.assertIn("hello", self.go(f'cu.cat({self.m("t.tar", "docs/readme.txt")})', ctx=bob))

    def test_denied_members_are_never_opened(self):
        self.ctx = self.rt.create_context("alice", (
            'r => if len(r.resources) > 0 && all(r.resources, x => x.type == "Member" '
            '&& starts_with(x.ref.path, "docs/notes")) then auth.deny '
            'else if ends_with(r.action, ".read") then auth.allow else auth.deny'))
        tree = self.go(f'cu.tree({self.A("t.zip")})')
        self.assertIn("    [denied]", tree)                 # notes/ is listed in docs/, but can't be listed
        hits = self.go(f'cu.grep_tree({self.A("t.zip")}, "a")')
        self.assertTrue(all(not h["ref"].ref["path"].startswith("docs/notes") for h in hits))
        self.assertEqual(self.fault(f'cu.cat({self.m("t.zip", "docs/notes/todo.txt")})').code, "denied")
        log = self.stderr()
        self.assertIn("open docs/readme.txt", log)
        self.assertNotIn("notes/todo", log)

    def test_a_hard_link_is_a_read_of_what_it_names(self):
        # docs/ is refused; `hard` (outside it) is a hard link to docs/readme.txt: refused through the link too
        self.ctx = self.rt.create_context("alice", (
            'r => if any(r.resources, x => x.type == "Member" && starts_with(x.ref.path, "docs")) '
            'then auth.deny else auth.allow'))
        self.assertEqual(self.fault(f'cu.cat({self.m("t.tar", "docs/readme.txt")})').code, "denied")
        f = self.fault(f'cu.cat({self.m("t.tar", "hard")})')
        self.assertEqual(f.code, "denied")
        self.assertIn("hard link", f.message)
        self.assertNotIn("open hard", self.stderr())
        bob = self.rt.create_context("bob", "auth.allow_all")
        self.assertIn("hello", self.go(f'cu.cat({self.m("t.tar", "hard")})', ctx=bob))

    def test_read_only(self):
        self.ctx = self.rt.create_context("bob", READ_ONLY)
        self.assertIn("hello", self.go(f'cu.cat({self.m("t.zip", "docs/readme.txt")})'))
        self.assertEqual(self.go(f'cu.find({self.A("t.zip")}, "todo")')[0]["name"], "todo.txt")


class Hostile(Base):
    def test_traversal_names_are_listed_as_refused_never_members(self):
        for a in ("evil.zip", "evil.tar"):
            with self.subTest(a):
                names = self.go(f'Extension.map(cu.ls({self.A(a)}), ks => map(ks, k => k.name))')
                self.assertEqual(names, ["fine.txt"])
                es = self.go(f'archive.entries({{of: {self.A(a)}}})')["entries"]
                refused = {e["name"]: e["refused"].value for e in es if e["refused"].tag == "some"}
                self.assertIn("../escape.txt", refused)
                self.assertIn("/abs.txt", refused)
        es = self.go(f'archive.entries({{of: {self.A("evil.tar")}}})')["entries"]
        self.assertIn("isn't a folder", [e for e in es if e["name"] == "fine.txt/below"][0]["refused"].value)

    def test_a_size_lie_stops_at_the_declared_size(self):
        f = self.fault(f'cu.cat({self.m("liar.zip", "liar.bin")})')
        self.assertEqual(f.code, "failed")
        self.assertIn("more than 100 bytes", f.message)

    def test_an_absurd_claim_is_refused_before_reading(self):
        es = self.go(f'archive.entries({{of: {self.A("claim.zip")}}})')["entries"]
        self.assertIn("more than deflate can produce", es[0]["refused"].value)
        self.assertIn("can't be read", self.fault(f'cu.cat({self.m("claim.zip", "liar.bin")})').message)

    def test_overlapping_entries_refuse_the_archive(self):
        f = self.fault(f'cu.ls({self.A("overlap.zip")})')
        self.assertIn("share data", f.message)

    def test_overlap_is_found_where_the_data_really_is(self):
        f = self.fault(f'cu.ls({self.A("overlap-local.zip")})')
        self.assertIn("share data", f.message)

    def test_gzip_members_and_what_follows_them(self):
        for a in ("two.tar.gz", "padded.tar.gz"):
            with self.subTest(a):
                self.assertEqual(self.go(f'cu.cat({self.m(a, "docs/notes/todo.txt")})'), "alpha\nbeta needle\ngamma\n")
        self.assertIn("after the gzip data", self.fault(f'cu.ls({self.A("junk.tar.gz")})').message)

    def test_damaged_data_is_a_read_fault_not_a_short_file(self):
        f = self.fault(f'cu.cat({self.m("crc.zip", "data.txt")})')
        self.assertIn("CRC mismatch", f.message)
        self.assertIn("damaged", self.fault(f'cu.ls({self.A("cut.tar.gz")})').message)

    def test_header_bloat_and_non_archives(self):
        self.assertIn("1 MiB", self.fault(f'cu.ls({self.A("pax.tar")})').message)
        self.assertIn("not an archive", self.fault(f'cu.ls({self.A("not-an-archive")})').message)
        # a folder: its source's open refuses it (fs's fault, passed on)
        self.assertNotEqual(self.fault(f'cu.ls({self.A("secret")})').code, "denied")

    def test_hostile_headers_are_faults_and_the_provider_lives_on(self):
        with open(os.path.join(self.dir, "tiny.zip"), "wb") as f:
            f.write(b"PK\x05\x06")
        h = bytearray(512)
        h[0:5] = b"a.txt"
        h[100:108], h[108:116], h[116:124] = b"0000644\0", b"0000000\0", b"0000000\0"
        h[124:136] = b"\x80\x00\x00\x00" + b"\xff" * 8                 # base-256 size: 2^64-1
        h[136:148], h[156:157], h[257:263], h[263:265] = b"00000000000\0", b"0", b"ustar\0", b"00"
        h[148:156] = b" " * 8
        h[148:156] = b"%06o\0 " % sum(h)
        with open(os.path.join(self.dir, "huge.tar"), "wb") as f:
            f.write(bytes(h) + b"\0" * 1024)
        for a in ("tiny.zip", "huge.tar", "tiny.zip"):
            with self.subTest(a):
                self.assertEqual(self.fault(f'cu.ls({self.A(a)})').code, "failed")
        self.assertIsNone(self.proc.proc.poll())
        self.assertIn("docs", [k["name"] for k in self.go(f'cu.ls({self.A("t.zip")})')])


class OverHttp(Base):
    """The same provider on another provider's Openable, unchanged: an archive served over http (cu-http)."""

    def setUp(self):
        super().setUp()
        b = os.path.join(BINS, "cu-http")
        if not os.path.exists(b):
            self.skipTest("cu-http not built")
        self.http = ProcessProvider([b], stderr=subprocess.DEVNULL)
        self.rt.register(self.http)
        self.ctx = self.rt.create_context("alice", self.policy)
        import http.server

        class Quiet(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *a):
                pass
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=self.dir))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.http.close()
        super().tearDown()

    def test_http(self):
        url = "http://127.0.0.1:%d/t.tar.gz" % self.srv.server_address[1]
        src = (f'do Extension {{ a <- resource.convert(ref("Url", {q(url)}), "Archive"); '
               f'<- cu.cat(ref("Member", {{archive: a, path: "docs/readme.txt"}})) }}')
        self.assertEqual(self.go(src), "hello from a tar\nsecond line\n")


if __name__ == "__main__":
    unittest.main()
