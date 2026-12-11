"""The archive provider (cu-archive) driven from Lisse programs under real policies: tar, tar.gz and zip members as
resources for the generic consumers of lib/cu.lis, canonical member references, hostile archives (traversal names,
bombs, damaged data), and the composability experiments of findings/archive.md: an archive that is not a local file
(another provider's stream) reached through Bytes, a stream argument, the open world (implementing Listable for
another provider's File type), and staging through cu.content:Writable."""

import io
import os
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
CU = os.path.dirname(HERE)
ROOT = os.path.dirname(CU)
sys.path.insert(0, ROOT)
import lisse  # noqa: E402
from lisse.sdk import ProcessProvider  # noqa: E402

BIN = os.path.join(CU, "target", "debug", "cu-archive")
READ_ONLY = 'r => if r.action == "search" || ends_with(r.action, ".read") then auth.allow else auth.deny'
BIG = b"".join(b"line %06d of a big member\n" % i for i in range(20000))       # ~520 KB, many chunks


def build():
    if shutil.which("cargo") is None:
        raise unittest.SkipTest("cargo not available")
    r = subprocess.run(["cargo", "build", "--offline", "--quiet", "--manifest-path", os.path.join(CU, "Cargo.toml"),
                        "-p", "cu-archive", "-p", "cu-git"], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError("cargo build failed:\n" + r.stderr[-3000:])


def loader(name):
    f = {"cu": "cu.lis", "iface": "interfaces.lis"}.get(name)
    if f:
        with open(os.path.join(CU, "lib", f), encoding="utf-8") as fh:
            return fh.read()
    return None


# ------------------------------------------------------------------------------------------ in-process providers

class Chunks(lisse.Reader):
    def __init__(self, data, size, log, name):
        self.data, self.pos, self.size, self.log, self.name = data, 0, size, log, name

    def read(self):
        if self.pos >= len(self.data):
            return lisse.END
        self.log.append(("chunk", self.name))
        b = self.data[self.pos:self.pos + self.size]
        self.pos += self.size
        return lisse.Bytes(b)

    def close(self):
        self.pos = len(self.data)


def blobs_provider(store, log):
    """`blobs` (resource type Blob): opaque byte blobs, Openable only (like an http body or a git blob)."""
    p = lisse.Provider("test.blobs", namespace="blobs")
    p.resource_type("Blob", canonicalize=lambda r: r if r in store else (_ for _ in ()).throw(ValueError("no")))

    @p.effect(input="{of: Ref<Blob>}", output="Any", authorization={"action": "content.read", "target": "of"})
    def open(ctx, of):
        log.append(("open", of.ref))
        return Chunks(store[of.ref], 4096, log, of.ref)

    p.implements("Blob", "cu.content:Openable", {"open": "open"})
    return p


def files_provider(log):
    """`files` (resource type File: an absolute path), a stand-in for fs: a folder is Listable, a file Openable."""
    p = lisse.Provider("test.files", namespace="files")
    p.resource_type("File", canonicalize=lambda r: os.path.normpath(r) if r.startswith("/") and ".." not in r
                    else (_ for _ in ()).throw(ValueError("no")))

    @p.effect(input="{of: Ref<File>}", output="List<{ref: Any, name: Str, kind: Str}>",
              authorization={"action": "tree.read", "target": "of"})
    def list(ctx, of):
        log.append(("list", of.ref))
        return [{"ref": lisse.RefValue("File", os.path.join(of.ref, n)), "name": n,
                 "kind": "dir" if os.path.isdir(os.path.join(of.ref, n)) else "file"}
                for n in sorted(os.listdir(of.ref))]

    @p.effect(input="{of: Ref<File>}", output="Any", authorization={"action": "content.read", "target": "of"})
    def open(ctx, of):
        log.append(("open", of.ref))
        with builtins_open(of.ref, "rb") as f:
            return Chunks(f.read(), 4096, log, of.ref)

    p.implements("File", "cu.tree:Listable", {"list": "list"})
    p.implements("File", "cu.content:Openable", {"open": "open"})
    return p


builtins_open = open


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
    os.symlink(os.path.join(d, "t.zip"), os.path.join(d, "link.zip"))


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


# ------------------------------------------------------------------------------------------------------ tests

class Base(unittest.TestCase):
    policy = "auth.allow_all"
    args = []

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
        self.blob_log, self.files_log = [], []
        with open(os.path.join(self.dir, "t.zip"), "rb") as f:
            self.blobs = {"zip": f.read()}
        with open(os.path.join(self.dir, "t.tar.gz"), "rb") as f:
            self.blobs["tgz"] = f.read()
        self.blobs["text"] = b"not an archive at all\n"
        self.rt = lisse.Runtime(modules=loader)
        self.proc = ProcessProvider([BIN] + self.args, stderr=self.errlog)
        self.rt.register(self.proc)
        self.rt.register(blobs_provider(self.blobs, self.blob_log))
        self.extra()
        self.ctx = self.rt.create_context("alice", self.policy)

    def extra(self):
        pass

    def tearDown(self):
        self.proc.close()
        self.errlog.close()

    def stderr(self):
        self.errlog.seek(0)
        return self.errlog.read().decode()

    def go(self, src, ctx=None):
        return self.rt.execute(self.rt.run(src), context=ctx or self.ctx)

    def fault(self, src, ctx=None):
        with self.assertRaises(lisse.Fault) as c:
            self.go(src, ctx)
        return c.exception

    def m(self, archive, inner=""):
        return 'ref("Member", "%s/%s!%s")' % (self.dir, archive, inner)


class Consumers(Base):
    """The generic consumers, written once, on members of every format: no glue."""

    def test_ls_tree_cat_on_every_format(self):
        for a in ("t.zip", "t.tar", "t.tar.gz"):
            with self.subTest(a):
                names = self.go(f'Extension.map(cu.ls({self.m(a)}), ks => map(ks, k => k.name))')
                self.assertIn("big.txt", names)
                self.assertIn("docs", names)
                tree = self.go(f'cu.tree({self.m(a)})')
                self.assertIn("docs/", tree)
                self.assertIn("    todo.txt", tree)
                self.assertTrue(self.go(f'cu.cat({self.m(a, "docs/readme.txt")})').startswith("hello from a"))
                self.assertEqual(self.go(f'cu.head({self.m(a, "big.txt")}, 2)'),
                                 ["line 000000 of a big member", "line 000001 of a big member"])
                self.assertEqual(self.go(f'cu.wc({self.m(a, "docs/notes/todo.txt")})'),
                                 {"lines": 3, "words": 4, "chars": 24, "bytes": 24})
                hits = self.go(f'cu.grep_tree({self.m(a)}, "needle")')
                self.assertEqual([(h["n"], h["text"]) for h in hits], [(2, "beta needle")])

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
        root = self.go(f'cu.stat({self.m("t.zip")})')
        self.assertEqual((root["kind"], root["name"]), ("dir", "t.zip"))
        du = self.go(f'cu.du({self.m("t.zip")})')
        self.assertEqual(du["files"], 4)
        self.assertEqual(du["unknown"], 0)
        found = self.go(f'cu.find({self.m("t.tar.gz")}, "todo")')
        self.assertEqual([f["ref"].ref for f in found], [f"{self.dir}/t.tar.gz!docs/notes/todo.txt"])

    def test_diff_across_formats(self):
        d = self.go(f'cu.diff({self.m("t.zip", "docs/readme.txt")}, {self.m("t.tar", "docs/readme.txt")})')
        self.assertFalse(d["same"])
        self.assertEqual(d["lines"], ["- hello from a zip", "+ hello from a tar", "  second line"])

    def test_links_in_a_tar(self):
        kinds = {k["name"]: k["kind"] for k in self.go(f'cu.ls({self.m("t.tar")})')}
        self.assertEqual((kinds["link"], kinds["hard"]), ("link", "link"))
        self.assertEqual(self.go(f'cu.cat({self.m("t.tar", "hard")})'), "hello from a tar\nsecond line\n")
        f = self.fault(f'cu.cat({self.m("t.tar", "link")})')
        self.assertEqual(f.code, "failed")
        self.assertIn("symbolic link", f.message)

    def test_readable_and_missing(self):
        self.assertEqual(self.go(f'archive.get({{of: {self.m("t.zip", "stored.txt")}}})'), "kept as is\n")
        self.assertEqual(self.fault(f'cu.cat({self.m("t.zip", "nope.txt")})').code, "not_found")
        self.assertEqual(self.fault(f'cu.ls({self.m("missing.zip")})').code, "not_found")
        self.assertEqual(self.fault(f'cu.ls({self.m("t.zip", "big.txt")})').code, "failed")

    def test_cp_out_of_an_archive_into_staging_and_back(self):
        # cp written once: a member (Openable) into a staged archive (Writable) is just bytes
        self.go(f'cu.cp(ref("Blob", "zip"), ref("Member", "@copy!"))')
        self.assertEqual(self.go('cu.cat(ref("Member", "@copy!docs/readme.txt"))'), "hello from a zip\nsecond line\n")


class Canonical(Base):
    policy = 'r => auth.allow'

    def test_policy_sees_canonical_members(self):
        seen = []
        self.ctx = self.rt.create_context("alice", lambda r: (seen.append([x.ref for x in r["resources"]]), "allow")[1])
        self.go(f'cu.cat(ref("Member", "{self.dir}//./t.zip!./docs//readme.txt/"))')
        self.assertIn([f"{self.dir}/t.zip!docs/readme.txt"], seen)

    def test_refused_references(self):
        for bad in ("/a/../t.zip!x", "relative.zip!x", f"{self.dir}/t.zip", f"{self.dir}/t.zip!../x",
                    f"{self.dir}/t.zip!/abs", f"{self.dir}/t.zip!a\\b", f"{self.dir}/t.zip!a\nb", "/!x", "@bad name!",
                    "@!x", "@" + "a" * 65 + "!"):
            with self.subTest(bad):
                f = self.fault(f'cu.stat(ref("Member", {lisse.show(bad)}))')
                self.assertEqual(f.code, "denied")          # worded like a policy's deny: no validity oracle

    def test_links_to_archives_are_not_followed(self):
        f = self.fault(f'cu.ls({self.m("link.zip")})')
        self.assertIn("not a regular file", f.message)


class Policies(Base):
    policy = ('r => if all(r.resources, x => contains(x.ref, "!docs/notes")) && len(r.resources) > 0 '
              'then auth.deny else if ends_with(r.action, ".read") then auth.allow else auth.deny')

    def test_denied_members_are_never_opened(self):
        tree = self.go(f'cu.tree({self.m("t.zip")})')
        self.assertIn("    [denied]", tree)                 # notes/ is listed in docs/, but can't be listed
        hits = self.go(f'cu.grep_tree({self.m("t.zip")}, "a")')
        self.assertTrue(all("notes" not in h["ref"].ref for h in hits))
        self.assertEqual(self.fault(f'cu.cat({self.m("t.zip", "docs/notes/todo.txt")})').code, "denied")
        log = self.stderr()
        self.assertIn("open " + f"{self.dir}/t.zip!docs/readme.txt", log)
        self.assertNotIn("notes/todo", log)

    def test_staging_needs_write(self):
        self.assertEqual(self.fault('cu.cp(ref("Blob", "zip"), ref("Member", "@x!"))').code, "denied")
        # cu.cp asks for the writer before it opens the source: a refused destination never opens the source
        self.assertEqual(self.blob_log, [])

    def test_read_only_policy_cannot_write_archives(self):
        self.ctx = self.rt.create_context("bob", READ_ONLY)
        self.assertEqual(self.fault(f'cu.cp(ref("Blob", "zip"), {self.m("t.zip", "new.txt")})').code, "denied")


class Hostile(Base):
    def test_traversal_names_are_listed_as_refused_never_members(self):
        for a in ("evil.zip", "evil.tar"):
            with self.subTest(a):
                names = self.go(f'Extension.map(cu.ls({self.m(a)}), ks => map(ks, k => k.name))')
                self.assertEqual(names, ["fine.txt"])
                es = self.go(f'archive.entries({{of: {self.m(a)}}})')["entries"]
                refused = {e["name"]: e["refused"].value for e in es if e["refused"].tag == "some"}
                self.assertIn("../escape.txt", refused)
                self.assertIn("/abs.txt", refused)
        es = self.go(f'archive.entries({{of: {self.m("evil.tar")}}})')["entries"]
        self.assertIn("isn't a folder", [e for e in es if e["name"] == "fine.txt/below"][0]["refused"].value)

    def test_a_size_lie_stops_at_the_declared_size(self):
        f = self.fault(f'cu.cat({self.m("liar.zip", "liar.bin")})')
        self.assertEqual(f.code, "failed")
        self.assertIn("more than 100 bytes", f.message)

    def test_an_absurd_claim_is_refused_before_reading(self):
        es = self.go(f'archive.entries({{of: {self.m("claim.zip")}}})')["entries"]
        self.assertIn("more than deflate can produce", es[0]["refused"].value)
        self.assertIn("can't be read", self.fault(f'cu.cat({self.m("claim.zip", "liar.bin")})').message)

    def test_overlapping_entries_refuse_the_archive(self):
        f = self.fault(f'cu.ls({self.m("overlap.zip")})')
        self.assertIn("share data", f.message)

    def test_damaged_data_is_a_read_fault_not_a_short_file(self):
        f = self.fault(f'cu.cat({self.m("crc.zip", "data.txt")})')
        self.assertIn("CRC mismatch", f.message)
        self.assertIn("damaged", self.fault(f'cu.ls({self.m("cut.tar.gz")})').message)

    def test_header_bloat_and_non_archives(self):
        self.assertIn("1 MiB", self.fault(f'cu.ls({self.m("pax.tar")})').message)
        self.assertIn("not an archive", self.fault(f'cu.ls({self.m("not-an-archive")})').message)
        self.assertIn("not a regular file", self.fault(f'cu.ls({self.m("")})').message)   # the folder itself


class ReviewRound(Base):
    """Regressions from the adversarial review (findings/archive.md, review round)."""

    def test_a_link_among_the_archive_paths_folders_is_never_followed(self):
        os.makedirs(os.path.join(self.dir, "priv"), exist_ok=True)
        shutil.copy(os.path.join(self.dir, "t.tar"), os.path.join(self.dir, "priv", "s.tar"))
        if not os.path.lexists(os.path.join(self.dir, "pub-link")):
            os.symlink("priv", os.path.join(self.dir, "pub-link"))
        f = self.fault(f'cu.cat({self.m("pub-link/s.tar", "docs/readme.txt")})')
        self.assertEqual(f.code, "conflict")
        self.assertIn("symbolic link", f.message)
        self.assertNotIn("s.tar", "".join(l for l in self.stderr().splitlines() if l.startswith(("index", "open"))))
        self.assertIn("hello", self.go(f'cu.cat({self.m("priv/s.tar", "docs/readme.txt")})'))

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
                self.assertEqual(self.fault(f'cu.ls({self.m(a)})').code, "failed")
        self.assertIsNone(self.proc.proc.poll())
        self.assertIn("docs", [k["name"] for k in self.go(f'cu.ls({self.m("t.zip")})')])

    def test_a_failed_index_is_kept_not_redone(self):
        for _ in range(3):
            self.assertIn("damaged", self.fault(f'cu.ls({self.m("cut.tar.gz")})').message)
        self.assertEqual(self.stderr().count(f"index {self.dir}/cut.tar.gz"), 1)

    def test_open_staging_writers_are_capped(self):
        names = ", ".join(f'"@w{i}!"' for i in range(17))
        f = self.fault(f'Extension.sequence(map([{names}], n => archive.create({{of: ref("Member", n)}})))')
        self.assertIn("staging writers open", f.message)


class NotAFile(Base):
    """Experiments: an archive that is another provider's resource (here a Blob: like an http body or a git blob)."""

    ADAPTER = ('let slurp = r => Extension.flat_map(cu.open(r), rd => '
               'Extension.map(stream.collect(rd), bytes.concat));\n')

    def test_bytes_adapter(self):
        # experiment 1: a Lisse adapter collects the whole archive and passes it as Bytes
        es = self.go(self.ADAPTER + 'Extension.flat_map(slurp(ref("Blob", "tgz")), b => '
                     'archive.decode_list({data: b}))')
        self.assertEqual(es["format"], "tar.gz")
        self.assertIn("docs/readme.txt", [e["name"] for e in es["entries"]])
        text = self.go(self.ADAPTER + 'do Extension { b <- slurp(ref("Blob", "zip")); '
                       'r <- archive.decode_open({data: b, path: "docs/readme.txt"}); xs <- stream.collect(r); '
                       '<- Extension.pure(bytes.text(bytes.concat(xs))) }')
        self.assertEqual(text, "hello from a zip\nsecond line\n")
        # what is lost: there is no member reference, so no cat/tree/stat on what's inside
        self.assertEqual(self.fault(self.ADAPTER + 'Extension.flat_map(slurp(ref("Blob", "text")), b => '
                                    'archive.decode_list({data: b}))').code, "failed")

    def test_stream_argument(self):
        # experiment 2: a Reader handed to a process provider's operation
        f = self.fault('do Extension { r <- cu.open(ref("Blob", "zip")); <- archive.decode_stream({source: r}) }')
        self.record = (f.code, f.message)
        self.assertNotIn("decode_stream got", self.stderr())   # never reaches the provider
        self.assertEqual(self.blob_log[:1], [("open", "zip")])

    def test_a_stream_argument_leaves_the_provider_usable(self):
        # FIXED (lisse/sdk.py, findings/fs.md): ProcessProvider marked the connection out of step before it
        # serialized the arguments; a value with no JSON form (a stream, a function) raised in json.dumps, nothing
        # was sent, yet every later request to this provider, from any context, failed. Now the arguments are
        # encoded first: an unsendable one is a plain catchable fault (type) and the connection stays usable.
        self.fault('do Extension { r <- cu.open(ref("Blob", "zip")); <- archive.decode_stream({source: r}) }')
        self.assertEqual(self.go(f'cu.cat({self.m("t.zip", "stored.txt")})'), "kept as is\n")

    def test_a_failed_copy_does_not_replace_a_staged_archive(self):
        # OPEN (docs/PROTOCOL.md, "Limits"): when stream.copy's source fails, the host closes the writer rather than
        # aborting it, and close is the commit: the good @s is replaced by the bytes copied before the failure
        self.go('cu.cp(ref("Blob", "zip"), ref("Member", "@s!"))')
        self.fault(f'cu.cp({self.m("liar.zip", "liar.bin")}, ref("Member", "@s!"))')
        self.assertIn("docs", [k["name"] for k in self.go('cu.ls(ref("Member", "@s!"))')])

    def test_staging_through_writable(self):
        # experiment 4: cp (written once) moves any Openable into the archive provider's staging area; then every
        # consumer works on its members
        self.go('cu.cp(ref("Blob", "tgz"), ref("Member", "@fromblob!"))')
        self.assertIn("staged @fromblob", self.stderr())
        tree = self.go('cu.tree(ref("Member", "@fromblob!"))')
        self.assertIn("docs/", tree)
        self.assertEqual(self.go('cu.cat(ref("Member", "@fromblob!hard"))'), "hello from a tar\nsecond line\n")
        # what this costs: the staged archive is a new resource, governed by policies on Member @fromblob, not on
        # the Blob it came from: a principal who may not read the Blob reads it here if Member refs are allowed
        bob = self.rt.create_context("bob", 'r => if all(r.resources, x => x.type == "Blob") '
                                            '&& len(r.resources) > 0 then auth.deny else auth.allow')
        self.assertEqual(self.fault('cu.cat(ref("Blob", "tgz"))', ctx=bob).code, "denied")
        self.assertEqual(self.go('cu.cat(ref("Member", "@fromblob!docs/readme.txt"))', ctx=bob),
                         "hello from a tar\nsecond line\n")
        # and staging a non-archive fails at use, not at close
        self.go('cu.cp(ref("Blob", "text"), ref("Member", "@junk!"))')
        self.assertIn("not an archive", self.fault('cu.ls(ref("Member", "@junk!"))').message)
        # only a staged root can be written
        self.assertIn("staged archive's root",
                      self.fault(f'cu.cp(ref("Blob", "zip"), {self.m("t.zip", "x")})').message)


class Nested(Base):
    def test_an_archive_inside_an_archive(self):
        # a zip inside a tar.gz: a member is Openable, a staged root Writable: cp (written once) chains them
        with tarfile.open(os.path.join(self.dir, "outer.tar.gz"), "w:gz") as t:
            t.add(os.path.join(self.dir, "t.zip"), arcname="inner/t.zip")
        self.go(f'cu.cp({self.m("outer.tar.gz", "inner/t.zip")}, ref("Member", "@inner!"))')
        self.assertEqual(self.go('cu.cat(ref("Member", "@inner!docs/notes/todo.txt"))'), "alpha\nbeta needle\ngamma\n")


class RealProviders(Base):
    """The same routes with the other workstreams' real providers (skipped when they aren't built): an archive
    served over http, one written by a process to its stdout, and fs's File."""

    def extra(self):
        import functools
        import http.server
        import threading
        bins = {n: os.path.join(CU, "target", "debug", "cu-" + n) for n in ("http", "proc", "fs")}
        if not all(os.path.exists(b) for b in bins.values()):
            self.skipTest("cu-http, cu-proc or cu-fs not built")
        self.others = [ProcessProvider([b], stderr=subprocess.DEVNULL) for b in bins.values()]
        for p in self.others:
            self.rt.register(p)

        class Quiet(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *a):
                pass
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=self.dir))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        for p in getattr(self, "others", []):
            p.close()
        if hasattr(self, "srv"):
            self.srv.shutdown()
            self.srv.server_close()
        super().tearDown()

    def test_http(self):
        url = "http://127.0.0.1:%d/t.tar.gz" % self.srv.server_address[1]
        self.go(f'cu.cp(ref("Url", "{url}"), ref("Member", "@web!"))')
        self.assertIn("  readme.txt", self.go('cu.tree(ref("Member", "@web!"))'))

    def test_process_output(self):
        x = self.go(f'proc.exec({{argv: ["tar", "cf", "-", "-C", "{self.dir}", "t.zip", "evil.tar"]}})')
        self.go(f'proc.wait({{of: ref("Exec", "{x["exec"].ref}"), seconds: 30}})')
        self.go(f'cu.cp(ref("Output", "{x["stdout"].ref}"), ref("Member", "@proc!"))')
        self.assertEqual([k["name"] for k in self.go('cu.ls(ref("Member", "@proc!"))')], ["evil.tar", "t.zip"])

    def test_fs(self):
        # fs's own Listable refuses an archive File (not a folder); the consumer's `via` glue descends into it
        self.assertEqual(self.fault(f'cu.ls(ref("File", "{self.dir}/t.zip"))').code, "invalid")
        via = '{via: e => if ends_with(e.name, ".tar") then some(ref("Member", e.ref.ref + "!")) else none}'
        found = self.go(f'cu.find(ref("File", "{self.dir}"), "", {via})')
        self.assertIn(f"{self.dir}/evil.tar!fine.txt", [f["ref"].ref for f in found])
        out = os.path.join(self.dir, "copied.txt")
        self.go(f'cu.cp({self.m("t.tar", "docs/readme.txt")}, ref("File", "{out}"))')
        with open(out) as f:
            self.assertEqual(f.read(), "hello from a tar\nsecond line\n")


class OpenWorld(Base):
    """Experiment 3: cu-archive --files implements cu.tree:Listable for another provider's File type."""
    args = ["--files"]

    def extra(self):
        self.rt.register(files_provider(self.files_log))

    def test_ambiguous_without_prefer(self):
        f = self.fault(f'cu.ls(ref("File", "{self.dir}"))')
        self.assertEqual(f.code, "ambiguous")

    def test_prefer_is_per_type_not_per_resource(self):
        self.rt.prefer("cu.tree:Listable", "File", "org.lisse.coreutils.archive")
        names = [k["name"] for k in self.go(f'cu.ls(ref("File", "{self.dir}/t.zip"))')]
        self.assertIn("docs", names)                          # an archive File lists as a folder
        f = self.fault(f'cu.ls(ref("File", "{self.dir}"))')   # ... but now a real folder doesn't list at all
        self.assertIn("not a regular file", f.message)

    def test_via_glue_in_the_consumer(self):
        # the glue that works without prefer: walk's `via` turns an archive File into its root Member
        self.rt.prefer("cu.tree:Listable", "File", "test.files")
        via = ('{via: e => if e.kind == "file" && (ends_with(e.name, ".zip") || ends_with(e.name, ".tar")) '
               'then some(ref("Member", e.ref.ref + "!")) else none}')
        found = self.go(f'cu.find(ref("File", "{self.dir}"), "todo", {via})')
        self.assertEqual(sorted(f["ref"].ref for f in found),
                         [f"{self.dir}/t.tar!docs/notes/todo.txt", f"{self.dir}/t.zip!docs/notes/todo.txt"])


class WithoutFiles(Base):
    """Experiment 3, the other side: implementations for a type no registered provider declares."""
    args = ["--files"]

    def test_unknown_type(self):
        f = self.fault(f'cu.ls(ref("File", "{self.dir}/t.zip"))')
        self.record = (f.code, f.message)
        self.assertIn(f.code, ("denied", "no_implementation"))


if __name__ == "__main__":
    unittest.main()
