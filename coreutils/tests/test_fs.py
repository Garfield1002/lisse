"""cu-fs (coreutils/providers/fs), the real binary, driven from Lisse programs under real policies: canonical paths,
symbolic links followed only as decided secondary accesses (spec/composition.md §1.4), writers that commit on close, the native operations, and the walks (du, find, grep, search)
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
        # realpath: a link on the test tree's own path would be followed as a secondary access, which the policy
        # (written for the real path) would refuse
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

    def test_links_lead_only_where_the_policy_allows(self):
        # (was test_links_are_entries_never_followed, which expected conflict/invalid: links are followed now, and
        # pub/link and pub/dirlink lead into priv, which the policy refuses as a secondary access)
        self.assertEqual(self.go(f'fs.stat({{of: {self.F("pub/link")}}})')["kind"], "link")
        info = self.go(f'fs.info({{of: {self.F("pub/link")}}})')
        self.assertEqual(info["target"].value, "../priv/secret.txt")
        self.assertEqual(self.go(f'fs.readlink({{of: {self.F("pub/dirlink")}}})'), "../priv")
        for src in (f'fs.get({{of: {self.F("pub/link")}}})', f'fs.list({{of: {self.F("pub/dirlink")}}})',
                    f'fs.get({{of: {self.F("pub/dirlink/secret.txt")}}})',
                    f'fs.open({{of: {self.F("pub/dirlink/secret.txt")}}})',
                    f'fs.stat({{of: {self.F("pub/dirlink/secret.txt")}}})',
                    f'fs.hash({{of: {self.F("pub/link")}, algorithm: "sha256"}})'):
            f = self.fault(src)
            self.assertEqual(f.code, "denied", src)
            self.assertIn("link", f.message)
            self.assertNotIn("secret", f.message.replace("secret.txt", ""))
        self.assertUntouched(self.priv)

    def test_a_folder_swapped_for_a_link_is_decided_again(self):
        # pub/sub becomes a link to priv between two calls: the same lexical path now leads into priv, a secondary
        # access the policy refuses (was: conflict, when no link was followed)
        self.assertEqual(self.go(f'fs.get({{of: {self.F("pub/sub/b.txt")}}})'), "beta two\n")
        os.rename(os.path.join(self.pub, "sub"), os.path.join(self.tmp, "sub-moved"))
        os.symlink(self.priv, os.path.join(self.pub, "sub"))
        shutil.copy(os.path.join(self.priv, "secret.txt"), os.path.join(self.priv, "b.txt"))
        self.assertEqual(self.fault(f'fs.get({{of: {self.F("pub/sub/b.txt")}}})').code, "denied")
        self.assertEqual(self.fault(f'fs.list({{of: {self.F("pub/sub")}}})').code, "denied")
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

    def test_create_refuses_folders_and_links_to_refused_places(self):
        # (pub/link was a conflict when links weren't followed: now its target, in priv, is refused)
        for rel, code in (("pub/link", "denied"), ("pub/sub", "conflict")):
            f = self.fault(f'fs.create({{of: {self.F(rel)}}})')
            self.assertEqual(f.code, code, rel)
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



class Links(FsCase):
    """Symbolic links followed as secondary accesses (spec/composition.md §1.4, §4.4): the place a link leads to is
    asked of the host, with the named target and each link followed in `via`, before anything there is touched."""

    def setUp(self):
        super().setUp()
        self.audit = []
        self.rt.audit = self.audit.append
        self.other = os.path.join(self.tmp, "other")
        os.makedirs(os.path.join(self.other, "in"))
        with open(os.path.join(self.other, "o.txt"), "w") as f:
            f.write("other text\n")
        with open(os.path.join(self.other, "in", "deep.txt"), "w") as f:
            f.write("deep\n")
        # everything is allowed but what is under priv
        self.open = self.rt.create_context(
            "agent", f'auth.rules([[auth.under(ref("File", {lit(self.priv)})), auth.deny], [_ => true, auth.allow]])')

    def ln(self, target, rel):
        os.symlink(target, os.path.join(self.tmp, rel))

    def secondary(self):
        return [r for r in self.audit if r.get("secondary")]

    def test_reading_through_a_link_to_an_allowed_place(self):
        self.ln(os.path.join(self.other, "o.txt"), "pub/to-other")
        self.assertEqual(self.go(f'fs.get({{of: {self.F("pub/to-other")}}})', self.open), "other text\n")
        s = self.secondary()
        self.assertEqual(len(s), 1)
        self.assertEqual((s[0]["action"], s[0]["decision"]), ("content.read", "allow"))
        self.assertEqual([r.ref for r in s[0]["resources"]], [os.path.join(self.other, "o.txt")])
        self.assertEqual([r.ref for r in s[0]["via"]], [os.path.join(self.pub, "to-other")] * 2)
        self.assertIn(os.path.join(self.other, "o.txt"), self.touched())

    def test_a_link_into_a_refused_place_is_denied_and_nothing_there_is_opened(self):
        f = self.fault(f'fs.get({{of: {self.F("pub/link")}}})', self.open)
        self.assertEqual(f.code, "denied")
        self.assertIn("link", f.message)
        s = self.secondary()
        self.assertEqual(s[-1]["decision"], "deny")
        self.assertEqual([r.ref for r in s[-1]["resources"]], [os.path.join(self.priv, "secret.txt")])
        self.assertEqual([r.ref for r in s[-1]["via"]], [os.path.join(self.pub, "link")] * 2)
        # a missing file there is refused alike: no oracle for what exists in priv
        self.ln("../priv/nothing-here", "pub/nolink")
        self.assertEqual(self.fault(f'fs.get({{of: {self.F("pub/nolink")}}})', self.open).code, "denied")
        self.assertUntouched(self.priv)

    def test_a_link_to_a_link(self):
        self.ln("to-other", "pub/hop1")
        self.ln(os.path.join(self.other, "o.txt"), "pub/to-other")
        self.assertEqual(self.go(f'fs.get({{of: {self.F("pub/hop1")}}})', self.open), "other text\n")
        s = self.secondary()
        self.assertEqual([r.ref for r in s[-1]["via"]],
                         [os.path.join(self.pub, p) for p in ("hop1", "hop1", "to-other")])
        # a link to a link into priv: refused at the hop that leads there
        self.ln("link", "pub/hop2")
        self.assertEqual(self.fault(f'fs.get({{of: {self.F("pub/hop2")}}})', self.open).code, "denied")
        self.assertUntouched(self.priv)

    def test_a_loop_is_a_limit_fault(self):
        self.ln("loop-b", "pub/loop-a")
        self.ln("loop-a", "pub/loop-b")
        f = self.fault(f'fs.get({{of: {self.F("pub/loop-a")}}})', self.open)
        self.assertEqual(f.code, "limit")
        self.ln("self", "pub/self")
        self.assertEqual(self.fault(f'fs.list({{of: {self.F("pub/self")}}})', self.open).code, "limit")
        self.assertEqual(self.go(f'fs.stat({{of: {self.F("pub/loop-a")}}})', self.open)["kind"], "link")

    def test_a_relative_link(self):
        self.ln("../other/./in/../o.txt", "pub/rel")
        self.assertEqual(self.go(f'fs.get({{of: {self.F("pub/rel")}}})', self.open), "other text\n")
        self.assertEqual([r.ref for r in self.secondary()[-1]["resources"]], [os.path.join(self.other, "o.txt")])

    def test_a_link_as_a_folder_on_the_way(self):
        self.ln("../other", "pub/od")
        self.assertEqual(self.go(f'fs.get({{of: {self.F("pub/od/in/deep.txt")}}})', self.open), "deep\n")
        s = self.secondary()[-1]
        self.assertEqual([r.ref for r in s["resources"]], [os.path.join(self.other, "in", "deep.txt")])
        self.assertEqual([r.ref for r in s["via"]], [os.path.join(self.pub, "od", "in", "deep.txt"),
                                                      os.path.join(self.pub, "od")])
        # listing through it names the entries where they are; a walk lists a link as an entry, never followed
        names = self.go(f'fs.list({{of: {self.F("pub/od")}}})', self.open)
        self.assertEqual([(e["ref"].ref, e["kind"]) for e in names],
                         [(os.path.join(self.other, "in"), "dir"), (os.path.join(self.other, "o.txt"), "file")])
        found = self.go(f'fs.find({{of: {self.F("pub")}, name: "*", max_depth: 1}})', self.open)
        self.assertIn((os.path.join(self.pub, "od"), "link"), [(i["ref"].ref, i["kind"]) for i in found["items"]])
        self.assertNotIn(os.path.join(self.other, "in"), self.touched(("list",))[-1:])
        # through dirlink, into priv: denied, even for an entry operation (the link is on the way)
        self.assertEqual(self.fault(f'fs.stat({{of: {self.F("pub/dirlink/secret.txt")}}})', self.open).code,
                         "denied")
        self.assertUntouched(self.priv)

    def test_entry_operations_act_on_the_link_itself(self):
        self.ln(os.path.join(self.other, "o.txt"), "pub/to-other")
        p = os.path.join(self.pub, "to-other")
        self.assertEqual(self.go(f'fs.stat({{of: {self.F("pub/to-other")}}})', self.open)["kind"], "link")
        self.assertEqual(self.go(f'fs.readlink({{of: {self.F("pub/to-other")}}})', self.open),
                         os.path.join(self.other, "o.txt"))
        self.assertEqual(self.fault(f'fs.chmod({{of: {self.F("pub/to-other")}, mode: 511}})', self.open).code,
                         "conflict")
        self.go(f'fs.rename({{of: {self.F("pub/to-other")}, to: {self.F("pub/to-other2")}}})', self.open)
        self.go(f'fs.remove({{of: {self.F("pub/to-other2")}}})', self.open)
        self.assertFalse(os.path.lexists(p + "2"))
        self.assertTrue(os.path.exists(os.path.join(self.other, "o.txt")))
        self.assertEqual(self.secondary(), [])                       # nothing was followed

    def test_writing_through_a_link(self):
        self.ln(os.path.join(self.other, "o.txt"), "pub/to-other")
        self.go(f'do Extension {{ w <- fs.create({{of: {self.F("pub/to-other")}}}); _ <- w.write("new"); '
                f'<- w.close() }}', self.open)
        with open(os.path.join(self.other, "o.txt")) as f:
            self.assertEqual(f.read(), "new")
        self.assertTrue(os.path.islink(os.path.join(self.pub, "to-other")))
        self.assertEqual(self.secondary()[-1]["action"], "content.write")
        # mkdir_in through a link to a folder: made where the link leads
        self.ln("../other", "pub/od")
        self.go(f'do Extension {{ t <- interfaces.resolve("cu.tree:Creatable", {self.F("pub/od")}); '
                f'<- t.mkdir({{name: "made"}}) }}', self.open)
        self.assertTrue(os.path.isdir(os.path.join(self.other, "made")))

    def test_a_link_swapped_in_after_the_check_is_never_followed(self):
        # grep of other/in through pub/od: the link is followed (asked), then while the policy is asked tree.read on
        # other/in, the test swaps other/in for a link into priv. The walk that follows the decisions opens each
        # component with O_NOFOLLOW: it meets a link where a folder was decided, a conflict; priv is never touched
        self.ln("../other", "pub/od")
        priv, inner = self.priv, os.path.join(self.other, "in")
        swapped = []

        def swap():
            os.rename(inner, os.path.join(self.tmp, "in-moved"))
            os.symlink(priv, inner)
            shutil.copy(os.path.join(priv, "secret.txt"), os.path.join(priv, "deep.txt"))
            swapped.append(True)

        def policy(r):
            refs = [x.ref for x in r["resources"]]
            if any(x == priv or x.startswith(priv + "/") for x in refs):
                return "deny"
            if r["action"] == "tree.read" and refs == [inner] and not r.get("secondary") and not swapped:
                swap()
            return "allow"

        ctx = self.rt.create_context("agent", policy)
        f = self.fault(f'fs.grep({{of: {self.F("pub/od/in")}, text: "beta"}})', ctx)
        self.assertEqual(swapped, [True])
        self.assertEqual(f.code, "conflict")
        self.assertIn("symbolic link", f.message)
        self.assertUntouched(self.priv)

    def test_a_link_swapped_in_while_links_are_followed_is_asked_about(self):
        # the swap happens while the policy is asked about the place pub/od leads to: resolution goes on from the
        # new state, so the new link is one more hop, asked like any (here: into priv, refused)
        self.ln("../other", "pub/od")
        priv, deep = self.priv, os.path.join(self.other, "in", "deep.txt")
        swapped = []

        def policy(r):
            refs = [x.ref for x in r["resources"]]
            if r.get("secondary") and refs == [deep] and not swapped:
                os.rename(os.path.join(self.other, "in"), os.path.join(self.tmp, "in-moved"))
                os.symlink(priv, os.path.join(self.other, "in"))
                shutil.copy(os.path.join(priv, "secret.txt"), os.path.join(priv, "deep.txt"))
                swapped.append(True)
            return "deny" if any(x == priv or x.startswith(priv + "/") for x in refs) else "allow"

        ctx = self.rt.create_context("agent", policy)
        self.assertEqual(self.fault(f'fs.get({{of: {self.F("pub/od/in/deep.txt")}}})', ctx).code, "denied")
        self.assertEqual(swapped, [True])
        self.assertUntouched(self.priv)

if __name__ == "__main__":
    unittest.main()
