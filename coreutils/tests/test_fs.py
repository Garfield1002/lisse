"""cu-fs (coreutils/providers/fs), the real binary, driven from Lisse programs under real policies: canonical paths,
links never followed, writers that commit on close, the native operations, and the walks (du, find, grep, search)
asking the policy before they touch anything. The provider logs what it opens, lists and creates on its stderr; the
tests read that log to check that what the policy refuses is never touched.

Needs cargo (`cargo build --manifest-path coreutils/Cargo.toml -p cu-fs`, run by setUpClass).

    python3 -m unittest coreutils/tests/test_fs.py
"""

import hashlib
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
CU = os.path.dirname(HERE)
ROOT = os.path.dirname(CU)
sys.path.insert(0, ROOT)

import lisse  # noqa: E402
from lisse import Fault  # noqa: E402
from lisse.sdk import ProcessProvider  # noqa: E402

BIN = os.path.join(CU, "target", "debug", "cu-fs")
LIB = {"cu": "cu.lis", "iface": "interfaces.lis"}


def modules(name):
    f = LIB.get(name)
    if f is None:
        return None
    with open(os.path.join(CU, "lib", f), encoding="utf-8") as fh:
        return fh.read()


def lit(s):
    """A Lisse string literal."""
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


class FsCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if shutil.which("cargo") is None:
            raise unittest.SkipTest("cargo not available")
        r = subprocess.run(["cargo", "build", "--offline", "--quiet", "--manifest-path",
                            os.path.join(CU, "Cargo.toml"), "-p", "cu-fs"], capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError("cargo build failed:\n" + r.stderr[-3000:])

    def setUp(self):
        # realpath: the provider refuses a path with a link in it, so the test tree's own path must have none
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="cu-fs-"))
        self.pub, self.priv = os.path.join(self.tmp, "pub"), os.path.join(self.tmp, "priv")
        self.hidden = os.path.join(self.pub, "hidden")
        files = {
            "pub/a.txt": b"alpha\nbeta\ngamma\n",
            "pub/sub/b.txt": b"beta two\n",
            "pub/sub/deep/c.md": b"no match here\n",
            "pub/bin.dat": b"beta\x00\xffbinary",
            "pub/hidden/h.txt": b"beta hidden\n",
            "priv/secret.txt": b"beta secret\n",
        }
        for rel, data in files.items():
            p = os.path.join(self.tmp, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(data)
        os.symlink("../priv/secret.txt", os.path.join(self.pub, "link"))
        os.symlink("../priv", os.path.join(self.pub, "dirlink"))
        self.log = open(os.path.join(self.tmp, "fs.log"), "w+")
        self.fs = ProcessProvider([BIN, self.tmp], stderr=self.log)
        self.rt = lisse.Runtime(modules=modules)
        self.rt.register(self.fs)
        # the policy: pub and everything under it but pub/hidden; nothing else (searches decide per file, through
        # allows)
        # (and listing the top folder, where fs.search starts)
        self.policy = (f'r => if r.action == "search" then auth.allow '
                       f'else if r.action == "tree.read" && r.resources == [ref("File", {lit(self.tmp)})] '
                       f'then auth.allow else if all(r.resources, x => (x.ref == {lit(self.pub)} || '
                       f'starts_with(x.ref, {lit(self.pub + "/")})) && !starts_with(x.ref, {lit(self.hidden)})) '
                       f'then auth.allow else auth.deny')
        self.ctx = self.rt.create_context("agent", self.policy)

    def tearDown(self):
        self.fs.close()
        self.log.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # helpers ---------------------------------------------------------------------------------------------------
    def go(self, src, ctx=None):
        return self.rt.execute(self.rt.run(src), context=ctx or self.ctx)

    def fault(self, src, ctx=None):
        with self.assertRaises(Fault) as cm:
            self.go(src, ctx)
        return cm.exception

    def F(self, rel):
        return f'ref("File", {lit(os.path.join(self.tmp, rel) if not rel.startswith("/") else rel)})'

    def touched(self, what=("open", "list", "create")):
        self.log.flush()
        self.log.seek(0)
        return [l.split(" ", 1)[1].strip() for l in self.log if l.split(" ", 1)[0] in what]

    def assertUntouched(self, *prefixes):
        for p in self.touched():
            for pre in prefixes:
                self.assertFalse(p == pre or p.startswith(pre + "/"), f"{p} was touched")


class Paths(FsCase):
    def test_canonical_and_refused_references(self):
        s = self.go(f'fs.stat({{of: ref("File", {lit(self.pub + "//./a.txt/")})}})')
        self.assertEqual((s["kind"], s["name"], s["size"].value), ("file", "a.txt", 17))
        for bad in (self.pub + "/../priv/secret.txt", "pub/a.txt", "", self.pub + "/\x00"):
            f = self.fault(f'fs.stat({{of: ref("File", {lit(bad)})}})')
            self.assertEqual(f.code, "denied")              # refused like a deny: no validity oracle
        self.assertUntouched(self.priv)

    def test_links_are_entries_never_followed(self):
        # the policy allows pub/link and pub/dirlink/secret.txt lexically: the walk refuses to go through them
        self.assertEqual(self.go(f'fs.stat({{of: {self.F("pub/link")}}})')["kind"], "link")
        info = self.go(f'fs.info({{of: {self.F("pub/link")}}})')
        self.assertEqual(info["target"].value, "../priv/secret.txt")
        self.assertEqual(self.go(f'fs.readlink({{of: {self.F("pub/dirlink")}}})'), "../priv")
        for src in (f'fs.get({{of: {self.F("pub/link")}}})', f'fs.list({{of: {self.F("pub/dirlink")}}})',
                    f'fs.get({{of: {self.F("pub/dirlink/secret.txt")}}})',
                    f'fs.open({{of: {self.F("pub/dirlink/secret.txt")}}})',
                    f'fs.hash({{of: {self.F("pub/link")}, algorithm: "sha256"}})'):
            f = self.fault(src)
            self.assertIn(f.code, ("conflict", "invalid"), src)
            self.assertIn("link", f.message)
        self.assertUntouched(self.priv)

    def test_a_folder_swapped_for_a_link_is_never_followed(self):
        # pub/sub becomes a link to priv between two calls: the same lexical path, refused (no TOCTOU by path)
        self.assertEqual(self.go(f'fs.get({{of: {self.F("pub/sub/b.txt")}}})'), "beta two\n")
        os.rename(os.path.join(self.pub, "sub"), os.path.join(self.tmp, "sub-moved"))
        os.symlink(self.priv, os.path.join(self.pub, "sub"))
        shutil.copy(os.path.join(self.priv, "secret.txt"), os.path.join(self.priv, "b.txt"))
        self.assertEqual(self.fault(f'fs.get({{of: {self.F("pub/sub/b.txt")}}})').code, "conflict")
        self.assertEqual(self.fault(f'fs.list({{of: {self.F("pub/sub")}}})').code, "conflict")
        self.assertUntouched(self.priv)

    def test_a_fifo_is_never_opened(self):
        os.mkfifo(os.path.join(self.pub, "pipe"))
        f = self.fault(f'fs.get({{of: {self.F("pub/pipe")}}})')        # would block forever if it were opened
        self.assertEqual(f.code, "invalid")
        self.assertEqual(self.go(f'fs.stat({{of: {self.F("pub/pipe")}}})')["kind"], "other")

    def test_denied_targets_are_never_touched(self):
        for src in (f'fs.get({{of: {self.F("priv/secret.txt")}}})', f'fs.list({{of: {self.F("priv")}}})',
                    f'fs.remove({{of: {self.F("priv/secret.txt")}}})',
                    f'fs.rename({{of: {self.F("pub/a.txt")}, to: {self.F("priv/a.txt")}}})',
                    f'fs.grep({{of: {self.F("pub/hidden")}, text: "beta"}})'):
            self.assertEqual(self.fault(src).code, "denied")
        self.assertTrue(os.path.exists(os.path.join(self.priv, "secret.txt")))
        self.assertTrue(os.path.exists(os.path.join(self.pub, "a.txt")))
        self.assertEqual(self.touched(), [])


class Reading(FsCase):
    def test_stat_list_get(self):
        s = self.go(f'fs.stat({{of: {self.F("pub")}}})')
        self.assertEqual((s["kind"], s["size"].tag), ("dir", "unknown"))
        admin = self.rt.create_context("admin", "auth.allow_all")
        self.assertEqual(self.go('fs.stat({of: ref("File", "/")})', admin)["name"], "/")
        names = [(e["name"], e["kind"]) for e in self.go(f'fs.list({{of: {self.F("pub")}}})')]
        self.assertEqual(names, [("a.txt", "file"), ("bin.dat", "file"), ("dirlink", "link"), ("hidden", "dir"),
                                 ("link", "link"), ("sub", "dir")])
        self.assertEqual(self.go(f'do Extension {{ d <- interfaces.resolve("std.content:Readable", '
                                 f'{self.F("pub/a.txt")}); <- d.get() }}'), "alpha\nbeta\ngamma\n")
        self.assertEqual(self.fault(f'fs.get({{of: {self.F("pub/bin.dat")}}})').code, "invalid")   # not UTF-8
        self.assertEqual(self.fault(f'fs.get({{of: {self.F("pub/nope")}}})').code, "not_found")
        self.assertEqual(self.fault(f'fs.get({{of: {self.F("pub/sub")}}})').code, "invalid")

    def test_open_streams_chunks_on_demand_and_seeks(self):
        big = os.path.join(self.pub, "big")
        with open(big, "wb") as f:
            f.write(bytes(range(256)) * 4096)               # 1 MiB
        n = self.go(f'do Extension {{ r <- fs.open({{of: {self.F("pub/big")}}}); xs <- stream.collect(r); '
                    f'<- Extension.pure([len(xs), reduce(map(xs, bytes.len), 0, (a, b) => a + b)]) }}')
        self.assertEqual(n, [16, 1 << 20])
        v = self.go(f'do Extension {{ d <- interfaces.resolve("std.stream:Seekable", {self.F("pub/a.txt")}); '
                    f'r <- d.open_at({{offset: 6}}); xs <- stream.collect(r); <- Extension.pure(map(xs, bytes.text)) }}')
        self.assertEqual(v, ["beta\ngamma\n"])
        self.assertEqual(self.go(f'do Extension {{ r <- fs.open_at({{of: {self.F("pub/a.txt")}, offset: 99}}); '
                                 f'<- stream.collect(r) }}'), [])

    def test_hash_head_tail(self):
        self.assertEqual(self.go(f'fs.hash({{of: {self.F("pub/bin.dat")}, algorithm: "sha256"}})'),
                         hashlib.sha256(b"beta\x00\xffbinary").hexdigest())
        self.assertEqual(self.fault(f'fs.hash({{of: {self.F("pub/a.txt")}, algorithm: "md5"}})').code, "arg")
        self.assertEqual(self.go(f'fs.head({{of: {self.F("pub/a.txt")}, lines: 2}})'), "alpha\nbeta\n")
        self.assertEqual(self.go(f'fs.head({{of: {self.F("pub/a.txt")}}})'), "alpha\nbeta\ngamma\n")   # 10 by default
        self.assertEqual(self.go(f'fs.tail({{of: {self.F("pub/a.txt")}, lines: 2}})'), "beta\ngamma\n")
        self.assertEqual(self.go(f'fs.tail({{of: {self.F("pub/a.txt")}, lines: 9}})'), "alpha\nbeta\ngamma\n")
        self.assertEqual(self.go(f'fs.tail({{of: {self.F("pub/a.txt")}, lines: 0}})'), "")
        with open(os.path.join(self.pub, "nonl"), "w") as f:
            f.write("one\ntwo\nthree")
        self.assertEqual(self.go(f'fs.tail({{of: {self.F("pub/nonl")}, lines: 1}})'), "three")
        self.assertEqual(self.go(f'fs.tail({{of: {self.F("pub/nonl")}, lines: 2}})'), "two\nthree")
        with open(os.path.join(self.pub, "long"), "w") as f:          # lines across 64 KiB chunks
            f.write("".join(f"line {i}\n" for i in range(50000)))
        self.assertEqual(self.go(f'fs.tail({{of: {self.F("pub/long")}, lines: 20000}})'),
                         "".join(f"line {i}\n" for i in range(30000, 50000)))


class Writing(FsCase):
    def test_create_commits_on_close_keeping_the_mode(self):
        a = os.path.join(self.pub, "a.txt")
        os.chmod(a, 0o640)
        self.go(f'do Extension {{ w <- fs.create({{of: {self.F("pub/a.txt")}}}); _ <- w.write("new "); '
                f'_ <- w.write(bytes.from_text("text")); <- w.close() }}')
        with open(a) as f:
            self.assertEqual(f.read(), "new text")
        self.assertEqual(stat.S_IMODE(os.stat(a).st_mode), 0o640)
        self.assertEqual([n for n in os.listdir(self.pub) if n.startswith(".cu-fs")], [])

    def test_nothing_is_visible_before_close(self):
        a = os.path.join(self.pub, "a.txt")
        seen = []

        class Spy(lisse.extension.Writer):        # an in-process writer that looks at a.txt mid-copy
            def write(self, item):
                with open(a) as f:
                    seen.append(f.read())
        p = lisse.Provider("org.example.spy", namespace="spy")

        @p.effect(output="Any")
        def sink(ctx):
            return Spy()
        self.rt.register(p)
        self.go(f'do Extension {{ w <- fs.create({{of: {self.F("pub/a.txt")}}}); _ <- w.write("half"); '
                f'r <- stream.of_list(["x"]); s <- spy.sink({{}}); _ <- stream.copy(r, s); <- w.close() }}')
        self.assertEqual(seen, ["alpha\nbeta\ngamma\n"])    # the old content until the close
        with open(a) as f:
            self.assertEqual(f.read(), "half")

    def test_create_refuses_links_and_folders(self):
        for rel in ("pub/link", "pub/sub"):
            f = self.fault(f'fs.create({{of: {self.F(rel)}}})')
            self.assertEqual(f.code, "conflict")
        with open(os.path.join(self.priv, "secret.txt")) as f:
            self.assertEqual(f.read(), "beta secret\n")    # never written through the link

    def test_a_failed_commit_is_the_close_fault(self):
        # the target becomes a folder while the stream is open: the close fails, nothing is replaced
        f = self.fault(f'''do Extension {{
          w <- fs.create({{of: {self.F("pub/new.txt")}}});
          _ <- w.write("x");
          _ <- fs.mkdir({{of: {self.F("pub/new.txt")}}});
          <- w.close()
        }}''')
        self.assertEqual(f.code, "conflict")
        self.assertTrue(os.path.isdir(os.path.join(self.pub, "new.txt")))
        self.assertEqual([n for n in os.listdir(self.pub) if n.startswith(".cu-fs")], [])

    def test_cp_between_files_with_the_generic_consumer(self):
        big = os.path.join(self.pub, "big")
        data = os.urandom(300000)
        with open(big, "wb") as f:
            f.write(data)
        self.go(f'cu.cp({self.F("pub/big")}, {self.F("pub/copy")})')
        with open(os.path.join(self.pub, "copy"), "rb") as f:
            self.assertEqual(f.read(), data)
        self.assertEqual(self.fault(f'cu.cp({self.F("pub/big")}, {self.F("priv/copy")})').code, "denied")
        self.assertFalse(os.path.exists(os.path.join(self.priv, "copy")))

    def test_an_abandoned_writer_is_never_committed(self):
        """The program fails between two writes: the execution ends with the writer open, and the host aborts it
        (protocol `abort`, the provider drops its temporary file) instead of closing it (which would commit half a
        file). Expected to fail until lisse/hosting.py aborted open writers at the end (findings/fs.md)."""
        a = os.path.join(self.pub, "a.txt")
        self.fault(f'do Extension {{ w <- fs.create({{of: {self.F("pub/a.txt")}}}); _ <- w.write("half"); '
                   f'<- fs.get({{of: {self.F("pub/nope")}}}) }}')
        with open(a) as f:
            self.assertEqual(f.read(), "alpha\nbeta\ngamma\n")
        self.assertEqual([n for n in os.listdir(self.pub) if n.startswith(".cu-fs")], [])

    def test_remove(self):
        self.go(f'fs.remove({{of: {self.F("pub/link")}}})')
        self.assertFalse(os.path.lexists(os.path.join(self.pub, "link")))
        self.assertTrue(os.path.exists(os.path.join(self.priv, "secret.txt")))     # the link, not its target
        self.assertEqual(self.fault(f'fs.remove({{of: {self.F("pub/sub")}}})').code, "conflict")   # not empty
        self.go(f'fs.remove({{of: {self.F("pub/sub/deep/c.md")}}})')
        self.go(f'do Extension {{ d <- interfaces.resolve("cu.entry:Removable", {self.F("pub/sub/deep")}); '
                f'<- d.remove() }}')
        self.assertFalse(os.path.exists(os.path.join(self.pub, "sub", "deep")))
        self.assertEqual(self.fault(f'fs.remove({{of: {self.F("pub/sub/deep")}}})').code, "not_found")

    def test_rename_never_replaces(self):
        self.go(f'fs.rename({{of: {self.F("pub/a.txt")}, to: {self.F("pub/sub/a2.txt")}}})')
        self.assertTrue(os.path.exists(os.path.join(self.pub, "sub", "a2.txt")))
        f = self.fault(f'fs.rename({{of: {self.F("pub/sub/a2.txt")}, to: {self.F("pub/sub/b.txt")}}})')
        self.assertEqual(f.code, "exists")
        with open(os.path.join(self.pub, "sub", "b.txt")) as fh:
            self.assertEqual(fh.read(), "beta two\n")
        self.assertEqual(self.fault(f'fs.rename({{of: {self.F("pub/sub")}, to: {self.F("pub/sub/x")}}})').code,
                         "invalid")
        self.go(f'fs.rename({{of: {self.F("pub/dirlink")}, to: {self.F("pub/dirlink2")}}})')    # the link itself
        self.assertEqual(os.readlink(os.path.join(self.pub, "dirlink2")), "../priv")

    def test_mkdir_chmod_ln(self):
        self.go(f'fs.mkdir({{of: {self.F("pub/new")}}})')
        self.assertEqual(self.fault(f'fs.mkdir({{of: {self.F("pub/new")}}})').code, "exists")
        self.assertEqual(self.fault(f'fs.mkdir({{of: {self.F("pub/x/y")}}})').code, "not_found")
        self.go(f'fs.chmod({{of: {self.F("pub/new")}, mode: 448}})')                    # 0o700
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.pub, "new")).st_mode), 0o700)
        self.assertEqual(self.fault(f'fs.chmod({{of: {self.F("pub/a.txt")}, mode: 2541}})').code, "arg")  # setuid
        before = stat.S_IMODE(os.stat(os.path.join(self.priv, "secret.txt")).st_mode)
        self.assertEqual(self.fault(f'fs.chmod({{of: {self.F("pub/link")}, mode: 511}})').code, "conflict")
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.priv, "secret.txt")).st_mode), before)
        self.go(f'fs.ln({{of: {self.F("pub/l2")}, target: "a.txt"}})')
        self.assertEqual(os.readlink(os.path.join(self.pub, "l2")), "a.txt")
        self.assertEqual(self.fault(f'fs.ln({{of: {self.F("pub/l2")}, target: "b"}})').code, "exists")


class Walks(FsCase):
    def test_du_find_grep_ask_before_touching(self):
        du = self.go(f'fs.du({{of: {self.F("pub")}}})')
        self.assertEqual((du["files"], du["dirs"]), (6, 2))     # a.txt bin.dat 2 links b.txt c.md; sub deep
        self.assertEqual([s["ref"].ref for s in du["skipped"]], [self.hidden])
        found = self.go(f'fs.find({{of: {self.F("pub")}, name: "*.txt"}})')        # max_depth: optional
        self.assertEqual([i["ref"].ref for i in found["items"]], [self.pub + "/a.txt", self.pub + "/sub/b.txt"])
        self.assertTrue(found["complete"])
        shallow = self.go(f'fs.find({{of: {self.F("pub")}, name: "*", max_depth: 1}})')
        self.assertEqual(len(shallow["items"]), 6)
        g = self.go(f'fs.grep({{of: {self.F("pub")}, text: "beta"}})')
        self.assertEqual([(m["ref"].ref, m["line"], m["text"]) for m in g["matches"]],
                         [(self.pub + "/a.txt", 2, "beta"), (self.pub + "/sub/b.txt", 1, "beta two")])
        self.assertEqual(sorted((s["ref"].ref, s["why"]) for s in g["skipped"]),
                         [(self.pub + "/bin.dat", "binary"), (self.hidden, "refused by the policy")])
        self.assertUntouched(self.hidden, self.priv)

    def test_search_is_a_domain_operation(self):
        found = self.go('do Extension { ss <- interfaces.discover("std.search:Searchable", {query: "beta"}); '
                        'rs <- traverse(ss, s => s.search({query: "beta"}), Extension); <- Extension.pure(rs) }')
        self.assertEqual(sorted(r["title"] for r in found[0]), [self.pub + "/a.txt", self.pub + "/sub/b.txt"])
        self.assertUntouched(self.hidden, self.priv)
        # a context allowed everything finds the rest; one allowed nothing never lists the root
        admin = self.rt.create_context("admin", "auth.allow_all")
        every = self.go('fs.search({query: "beta"})', admin)
        self.assertEqual(len(every), 4)                     # a.txt b.txt hidden/h.txt priv/secret.txt (not bin.dat)
        self.log.truncate(0)
        nobody = self.rt.create_context("nobody", 'r => if r.action == "search" then auth.allow else auth.deny')
        self.assertEqual(self.go('fs.search({query: "beta"})', nobody), [])
        self.assertEqual(self.touched(), [])

    def test_generic_consumers_on_real_files(self):
        self.assertEqual(self.go(f'cu.cat({self.F("pub/a.txt")})'), "alpha\nbeta\ngamma\n")
        self.assertEqual(self.go(f'cu.head({self.F("pub/a.txt")}, 1)'), ["alpha"])
        self.assertEqual(self.go(f'cu.tail({self.F("pub/a.txt")}, 1)'), ["gamma"])
        self.assertEqual(self.go(f'cu.wc({self.F("pub/a.txt")})')["lines"], 3)
        h = self.go(f'cu.hash({self.F("pub/a.txt")})')
        self.assertEqual((h["digest"], h["where"]), (hashlib.sha256(b"alpha\nbeta\ngamma\n").hexdigest(), "provider"))
        self.assertEqual([e["name"] for e in self.go(f'cu.ls({self.F("pub/sub")})')], ["b.txt", "deep"])
        tree = self.go(f'cu.tree({self.F("pub/sub")})')
        self.assertIn("  c.md", "\n".join(tree))
        self.assertEqual(len(self.go('cu.search("beta")')), 2)
        self.assertUntouched(self.hidden, self.priv)

    def test_across_providers_with_no_glue(self):
        # an in-process provider written by someone else (Python, another resource type): cp, diff and search
        # compose with the Rust one through the interfaces alone
        sys.path.insert(0, HERE)
        import mock_provider as mp
        log = []
        self.rt.register(mp.make_mock({"notes.txt": b"beta from the mock\n"}, log=log))
        mock = 'ref("MockFile", "/notes.txt")'
        admin = self.rt.create_context("admin", "auth.allow_all")
        self.go(f'cu.cp({mock}, {self.F("pub/from-mock.txt")})', admin)
        with open(os.path.join(self.pub, "from-mock.txt")) as f:
            self.assertEqual(f.read(), "beta from the mock\n")
        self.go(f'cu.cp({self.F("pub/a.txt")}, ref("MockFile", "/copy.txt"))', admin)
        self.assertEqual(self.go('mock.get({of: ref("MockFile", "/copy.txt")})', admin), "alpha\nbeta\ngamma\n")
        self.assertNotEqual(self.go(f'cu.diff({self.F("pub/a.txt")}, {mock})', admin), [])
        found = [(r["ref"].type, r["ref"].ref) for r in self.go('cu.search("beta")', admin)]
        self.assertIn(("MockFile", "/notes.txt"), found)
        self.assertIn(("File", self.pub + "/a.txt"), found)


class ReviewRound(FsCase):
    """Regressions from the adversarial review (findings/fs.md, review round)."""

    def test_create_drops_setuid_and_setgid(self):
        tool = os.path.join(self.pub, "tool")
        with open(tool, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(tool, 0o6755)
        self.go(f'do Extension {{ w <- fs.create({{of: {self.F("pub/tool")}}}); _ <- w.write("payload"); '
                f'<- w.close() }}')
        self.assertEqual(stat.S_IMODE(os.stat(tool).st_mode), 0o755)

    def test_grep_in_a_folder_needs_tree_read_on_it(self):
        # content.read under pub but on its salary file; tree.read nowhere: list is refused, so grep must be too
        os.makedirs(os.path.join(self.pub, "hr"))
        with open(os.path.join(self.pub, "hr", "salary-layoffs.txt"), "w") as f:
            f.write("hi\n")
        pol = (f'r => if r.action == "content.read" && all(r.resources, x => starts_with(x.ref, {lit(self.pub)}) '
               f'&& !ends_with(x.ref, "layoffs.txt")) then auth.allow else auth.deny')
        ctx = self.rt.create_context("reader", pol)
        self.assertEqual(self.fault(f'fs.list({{of: {self.F("pub/hr")}}})', ctx).code, "denied")
        f = self.fault(f'fs.grep({{of: {self.F("pub/hr")}, text: "nomatch"}})', ctx)
        self.assertEqual(f.code, "denied")
        self.assertNotIn("layoffs", f.message)
        self.assertEqual(self.touched(), [])
        self.assertEqual(self.go(f'fs.grep({{of: {self.F("pub/a.txt")}, text: "beta"}})', ctx)["matches"][0]["line"], 2)

    def test_grep_keeps_a_line_bounded(self):
        # a sparse file: a short text start (not binary), then 256 MiB with no newline
        big = os.path.join(self.pub, "sparse.txt")
        with open(big, "wb") as f:
            f.write(b"x" * 9000 + b" beta\n" + b"y" * 9000)
            f.truncate(256 << 20)
        g = self.go(f'fs.grep({{of: {self.F("pub/sparse.txt")}, text: "beta"}})')
        self.assertEqual([m["line"] for m in g["matches"]], [1])
        self.assertIn("only their start searched", g["skipped"][0]["why"])
        with open(f"/proc/{self.fs.proc.pid}/status") as f:
            hwm = [int(l.split()[1]) for l in f if l.startswith("VmHWM")][0]
        self.assertLess(hwm, 64 << 10, "kB at most")      # the old code held the whole line: over 256 MB

    def test_search_reads_a_bounded_start_of_each_file(self):
        with open(os.path.join(self.pub, "late.txt"), "w") as f:
            f.write(("filler line\n" * 800_000) + "zebrafish\n")      # past the first 8 MiB
        with open(os.path.join(self.pub, "early.txt"), "w") as f:
            f.write("zebrafish\n")
        refs = [r["ref"].ref for r in self.go('fs.search({query: "zebrafish"})')]
        self.assertIn(os.path.join(self.pub, "early.txt"), refs)
        self.assertNotIn(os.path.join(self.pub, "late.txt"), refs)


class Cost(FsCase):
    """Native against generic (Lisse over the interfaces), on the same tree: printed, for findings/fs.md, and
    checked only loosely (the generic one gives the same answer)."""

    def test_native_and_generic_agree(self):
        for i in range(30):
            d = os.path.join(self.pub, "many", f"d{i}")
            os.makedirs(d)
            for j in range(10):
                with open(os.path.join(d, f"f{j}.txt"), "w") as f:
                    f.write(f"file {i} {j} beta\n" * 50)
        with open(os.path.join(self.pub, "long"), "w") as f:
            f.write("".join(f"line {i}\n" for i in range(200000)))
        out = {}

        def timed(name, src):
            t = time.perf_counter()
            v = self.go(src)
            out[name] = time.perf_counter() - t
            return v

        nd = timed("native du", f'fs.du({{of: {self.F("pub/many")}}})')
        gd = timed("generic du", f'cu.du({self.F("pub/many")})')
        self.assertEqual(nd["bytes"], gd["bytes"])
        nt = timed("native tail", f'fs.tail({{of: {self.F("pub/long")}, lines: 3}})')
        gt = timed("generic tail", f'cu.tail({self.F("pub/long")}, 3)')
        self.assertEqual(nt.splitlines(), gt)
        ng = timed("native grep", f'fs.grep({{of: {self.F("pub/many")}, text: "file 7 3"}})')
        timed("generic grep", f'cu.grep_tree({self.F("pub/many")}, "file 7 3")')
        self.assertEqual(len(ng["matches"]), 50)
        if os.environ.get("CU_FS_TIMES"):
            print("\n" + "\n".join(f"  {k}: {v * 1000:.0f} ms" for k, v in out.items()), file=sys.stderr)


if __name__ == "__main__":
    unittest.main()
