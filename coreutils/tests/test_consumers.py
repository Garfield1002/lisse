"""The generic consumers (lib/cu.lis) and the lsh host, on the in-process mock providers (tests/mock_provider.py):
what each consumer does, that it crosses providers, that the policy decides every call (and that what it refuses is
never touched), and lsh's non-interactive use. The real binaries are exercised by test_matrix.py.

    python3 -m unittest discover -s coreutils/tests
"""

import io
import os
import shutil
import subprocess
import sys
import unittest
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
CU = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, CU)
sys.path.insert(0, os.path.dirname(CU))

import lisse  # noqa: E402
import lsh  # noqa: E402
import mock_provider as mp  # noqa: E402

NOBIN = os.path.join(HERE, "no-such-dir")


class Base(unittest.TestCase):
    policy = "allow-all"

    def setUp(self):
        self.log, self.log2, self.kvlog = [], [], []
        other = {"x.txt": b"in the other tree\n", "sub": {"y.txt": b"alpha in sub\n"}}
        self.mock = lambda: mp.make_mock(log=self.log, mounts={"/docs/mnt": ("Other", "/")})
        self.other = lambda: mp.make_mock(other, log=self.log2, rtype="Other", ns="other")
        self.kv = lambda: mp.make_kv(log=self.kvlog)
        self.asked = []
        self.s = lsh.Session(self.policy, bin_dir=NOBIN, extra=[self.mock, self.other, self.kv],
                             ask=lambda q: (self.asked.append(q), True)[1], out=io.StringIO(), err=io.StringIO())
        self.tree = self.s.rt.providers["org.lisse.coreutils.mock"].tree
        self.store = self.s.rt.providers["org.lisse.coreutils.kv"].store

    def tearDown(self):
        self.s.close()

    def run_(self, src):
        return self.s.run(src)

    def fault(self, src):
        with self.assertRaises(lisse.Fault) as c:
            self.s.run(src)
        return c.exception

    def show(self, src):
        return lisse.show(self.run_(src))


F = 'ref("MockFile", "{}")'.format


class Content(Base):
    def test_cat_reassembles_chunks_cut_inside_characters(self):
        self.assertEqual(self.run_(f'cu.cat({F("/docs/b.txt")})'), "café crème été\nsecond line\n")

    def test_cat_falls_back_to_readable(self):
        self.s.rt.providers["org.lisse.coreutils.kv"].implementations[:] = [
            x for x in self.s.rt.providers["org.lisse.coreutils.kv"].implementations if x[1] != "cu.content:Openable"]
        self.s.restart()
        self.assertEqual(self.run_('cu.cat(ref("KvKey", "greeting"))'), "hello\nworld\n")

    def test_head_reads_only_what_it_needs(self):
        self.tree["big.txt"] = b"".join(b"line %d\n" % i for i in range(1000))
        self.assertEqual(self.run_(f'cu.head({F("/big.txt")}, 3)'), ["line 0", "line 1", "line 2"])
        chunks = [x for x in self.log if x[0] == "chunk"]
        self.assertLess(len(chunks), 10)                # 3-byte chunks: ~7 of them, not 2300

    def test_tail_seeks_when_it_can(self):
        self.tree["big.txt"] = b"".join(b"line %d\n" % i for i in range(1000))
        self.assertEqual(self.run_(f'cu.tail({F("/big.txt")}, 2)'), ["line 998", "line 999"])
        opened = [x for x in self.log if x[0] == "open_at"]
        self.assertTrue(opened and opened[0][2] > 8000)                 # a window at the end
        self.assertLess(len([x for x in self.log if x[0] == "chunk"]), 250)

    def test_tail_by_reading_and_without_final_newline(self):
        self.assertEqual(self.run_('cu.tail(ref("KvKey", "greeting"), 1)'), ["world"])      # no Seekable
        self.assertEqual(self.run_(f'cu.tail({F("/noeol.txt")}, 5)'), ["one", "two"])
        self.assertEqual(self.run_(f'cu.tail({F("/noeol.txt")}, 0)'), [])

    def test_wc(self):
        self.assertEqual(self.run_(f'cu.wc({F("/docs/b.txt")})'), {"lines": 2, "words": 5, "chars": 27, "bytes": 31})
        self.assertEqual(self.run_(f'cu.wc({F("/noeol.txt")})'), {"lines": 1, "words": 2, "chars": 7, "bytes": 7})
        self.assertEqual(self.run_(f'cu.wc({F("/bin.dat")})')["bytes"], 256)

    def test_grep(self):
        self.assertEqual(self.show(f'cu.grep({F("/docs/a.txt")}, "mm")'), '[{n: 3, text: "gamma"}]')
        self.assertEqual(len(self.run_(f'cu.grep({F("/docs/a.txt")}, "mm", true)')), 2)

    def test_hash_where_the_bytes_are_or_in_lisse(self):
        import hashlib
        h = self.run_(f'cu.hash({F("/docs/a.txt")})')
        self.assertEqual(h, {"algorithm": "sha256", "where": "provider",
                             "digest": hashlib.sha256(b"alpha\nbeta\ngamma\n").hexdigest()})
        h = self.run_('cu.hash(ref("KvKey", "greeting"))')             # no Hashable: Adler-32 in Lisse
        self.assertEqual(h, {"algorithm": "adler32", "where": "lisse",
                             "digest": "%08x" % zlib.adler32(b"hello\nworld\n")})
        self.assertEqual(self.run_('cu.adler32(ref("MockFile", "/bin.dat"))'), "%08x" % zlib.adler32(bytes(range(256))))

    def test_diff_across_providers(self):
        self.store["g2"] = b"hello\nthere\nworld\n"
        d = self.run_('cu.diff(ref("KvKey", "greeting"), ref("KvKey", "g2"))')
        self.assertEqual(d, {"same": False, "lines": ["  hello", "+ there", "  world"]})
        self.store["a"] = b"alpha\nbeta\ngamma\n"
        self.assertTrue(self.run_(f'cu.diff({F("/docs/a.txt")}, ref("KvKey", "a"))')["same"])


class Copy(Base):
    def test_cp_between_providers(self):
        self.assertGreater(self.run_(f'cu.cp({F("/docs/b.txt")}, ref("KvKey", "c"))'), 5)       # 3-byte chunks
        self.assertEqual(self.store["c"], self.tree["docs"]["b.txt"])
        self.run_(f'cu.cp(ref("KvKey", "c"), {F("/docs/copy")})')
        self.assertEqual(self.tree["docs"]["copy"], self.tree["docs"]["b.txt"])

    def test_cp_binary(self):
        self.run_(f'cu.cp({F("/bin.dat")}, ref("Other", "/bin"))')
        self.assertEqual(self.s.rt.providers["org.lisse.coreutils.other"].tree["bin"], bytes(range(256)))

    def test_a_failed_copy_leaves_the_destination_alone(self):
        self.store["c"] = b"precious\n"
        self.assertEqual(self.fault(f'cu.cp({F("/nope")}, ref("KvKey", "c"))').code, "not_found")
        self.assertEqual(self.store["c"], b"precious\n")                  # the writer was aborted, not committed

    def test_cp_to_something_not_writable(self):
        self.assertEqual(self.fault(f'cu.cp({F("/docs/a.txt")}, ref("Nope", "x"))').code, "no_implementation")


class Entries(Base):
    def test_stat_ls_and_ls_long(self):
        self.assertEqual(self.run_(f'cu.stat({F("/docs/a.txt")})')["kind"], "file")
        names = [e["name"] for e in self.run_(f'cu.ls({F("/docs")})')]
        self.assertEqual(names, ["a.txt", "b.txt", "deep", "empty", "mnt"])
        long = self.run_(f'cu.ls_long({F("/docs")})')
        self.assertEqual(long[0]["size"].value, 17)

    def test_tree_crosses_providers(self):
        t = self.run_(f'cu.tree({F("/docs")})')
        self.assertIn("  sub/", t)
        self.assertIn("    y.txt", t)
        found = self.run_(f'cu.find({F("/")}, "y.txt")')
        self.assertEqual([lisse.show(e["ref"]) for e in found], ['ref("Other", "/sub/y.txt")'])

    def test_grep_tree_crosses_providers(self):
        hits = self.run_(f'cu.grep_tree({F("/")}, "alpha")')
        self.assertEqual(sorted((h["ref"].type, h["ref"].ref) for h in hits),
                         [("MockFile", "/docs/a.txt"), ("MockFile", "/docs/deep/c.md"), ("Other", "/sub/y.txt")])

    def test_max_depth_and_via_glue(self):
        self.assertEqual(len(self.run_(f'cu.find({F("/")}, "", {{max_depth: 1}})')), 3)
        # glue: treat the kv key "greeting" as if it were a directory of the other tree
        self.tree["link"] = b""
        via = 'e => if e.name == "link" then some(ref("Other", "/sub")) else none'
        names = [e["name"] for e in self.run_(f'cu.find({F("/")}, "y.txt", {{via: {via}}})')]
        self.assertEqual(names, ["y.txt", "y.txt"])                   # through /docs/mnt and through the glue

    def test_du(self):
        self.assertEqual(self.run_(f'cu.du({F("/docs")})'),
                         {"bytes": 17 + 31 + 24 + 18 + 13, "files": 5, "unknown": 0})
        self.assertEqual(self.run_('cu.du(ref("KvKey", "greeting"))'), {"bytes": 12, "files": 1, "unknown": 0})

    def test_rm_recursive(self):
        self.run_(f'cu.rm({F("/docs/deep")}, true)')
        self.assertNotIn("deep", self.tree["docs"])
        self.assertEqual(self.fault(f'cu.rm({F("/docs")})').code, "failed")          # not empty

    def test_caps(self):
        self.assertEqual(self.run_('cu.caps(ref("KvKey", "x"))'), ["Openable", "Readable", "Stat", "Writable"])

    def test_search_every_provider(self):
        found = self.run_('cu.search("alpha")')
        self.assertEqual(sorted((f["ref"].type, f["ref"].ref) for f in found),
                         [("MockFile", "/docs/a.txt"), ("MockFile", "/docs/deep/c.md"), ("Other", "/sub/y.txt")])


class Policies(Base):
    def test_read_only_refuses_writes_before_they_happen(self):
        self.s.set_policy("read-only")
        self.assertEqual(self.run_(f'cu.cat({F("/docs/a.txt")})'), "alpha\nbeta\ngamma\n")
        self.log.clear()
        self.assertEqual(self.fault(f'cu.cp({F("/docs/a.txt")}, ref("KvKey", "c"))').code, "denied")
        self.assertNotIn("c", self.store)
        self.assertNotIn(("create", "c"), self.kvlog)
        self.assertNotIn(("open", "/docs/a.txt"), self.log)                # refused before the source was opened
        self.assertEqual(self.fault(f'cu.rm({F("/docs/a.txt")})').code, "denied")
        self.assertIn("a.txt", self.tree["docs"])

    def test_refused_subtree_is_never_listed_or_opened(self):
        deny = 'r => if any(r.resources, x => starts_with(x.ref, "/docs/deep")) then auth.deny else auth.allow'
        self.s.ctx = self.s.rt.create_context("t", deny)
        hits = self.run_(f'cu.grep_tree({F("/")}, "alpha")')
        self.assertNotIn(("MockFile", "/docs/deep/c.md"), [(h["ref"].type, h["ref"].ref) for h in hits])
        self.assertFalse([x for x in self.log if x[1].startswith("/docs/deep")])
        t = self.run_(f'cu.tree({F("/docs")})')
        self.assertEqual(t[2:4], ["deep/", "  [denied]"])
        found = self.run_('cu.search("alpha")')                      # the domain search skips it too
        self.assertNotIn("/docs/deep/c.md", [f["ref"].ref for f in found])
        self.assertFalse([x for x in self.log if x[0] == "search" and x[1].startswith("/docs/deep")])

    def test_discovery_skips_a_refused_provider(self):
        self.s.ctx = self.s.rt.create_context("t", 'r => if r.provider == "org.lisse.coreutils.other" then auth.deny '
                                                   'else auth.allow')
        found = self.run_('cu.search("alpha")')
        self.assertEqual({f["ref"].type for f in found}, {"MockFile"})
        self.assertFalse(self.log2)                                   # the other provider was never called

    def test_ask_scope_is_asked_once(self):
        self.s.set_policy("ask")
        self.run_(f'cu.cp({F("/docs/a.txt")}, ref("KvKey", "c"))')
        self.assertEqual(len(self.asked), 1)
        # what the user is shown: generic code starts by resolving, so the writes aren't known in advance
        self.assertIn("interfaces.resolve", self.asked[0])
        self.assertIn("decided by results", self.asked[0])

    def test_ask_each_asks_once_per_question(self):
        self.s.set_policy("ask-each")
        self.run_(f'cu.cp({F("/docs/b.txt")}, ref("KvKey", "c"))')
        self.assertEqual(self.asked, ["kv.create (content.write) on KvKey c?"])
        self.s.ask = lambda q: False
        self.assertEqual(self.fault(f'cu.rm({F("/docs/a.txt")})').code, "denied")


@unittest.skipUnless(shutil.which("node"), "no node")
class JavaScript(unittest.TestCase):
    """cu.lis is plain Lisse: the JavaScript implementation loads it and its pure parts agree with Python's. (Running
    the consumers there needs in-process JavaScript providers: JS has no ProcessProvider.)"""

    def test_same_pure_results(self):
        src = ('[cu.lines_of("a\\nb\\n"), cu.words("a  b\\tc"), cu.hex(255, 4), cu.lcs_rows(["a", "b"], ["b"]), '
               'cu.cut_lines(bytes.from_text("x\\nyz\\nw"), 0, []).lines |> map(bytes.text)]')
        js = ("const L = require(process.argv[1]); const fs = require('fs');"
              "const lib = n => fs.readFileSync(process.argv[2] + '/' + n, 'utf8');"
              "const rt = new L.Runtime(null, {modules: new L.DictLoader({cu: lib('cu.lis'), iface: lib('interfaces.lis')})});"
              "console.log(L.show(rt.run(process.argv[3])));")
        out = subprocess.run(["node", "-e", js, os.path.join(os.path.dirname(CU), "js", "lisse.bundle.js"),
                              os.path.join(CU, "lib"), src], capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        s = lsh.Session(bin_dir=NOBIN)
        try:
            self.assertEqual(out.stdout.strip(), lisse.show(s.rt.run(src)))
        finally:
            s.close()


class Lsh(unittest.TestCase):
    def lsh(self, *args, stdin=""):
        return subprocess.run([sys.executable, os.path.join(CU, "lsh.py"), "--bin", NOBIN, "--mock", *args],
                              input=stdin, capture_output=True, text=True, timeout=60)

    def test_commands_bindings_and_exit_code(self):
        p = self.lsh("-c", 'let r = ref("MockFile", "/docs/a.txt");', "-c", "n <- cu.wc(r)", "-c", "n.lines")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.splitlines()[-1], "3")
        p = self.lsh("--policy", "read-only", "-c", 'cu.rm(ref("MockFile", "/docs/a.txt"))')
        self.assertEqual(p.returncode, 1)
        self.assertIn("fault denied", p.stderr)

    def test_multi_line_input_on_stdin(self):
        p = self.lsh(stdin='cu.head(\n  ref("MockFile", "/docs/a.txt"),\n  1\n)\n1 +\n2\n:providers\n')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.splitlines()[:2], ['["alpha"]', "3"])
        self.assertIn("org.lisse.coreutils.mock", p.stdout)

    def test_errors_keep_going(self):
        p = self.lsh(stdin='1 / 0\n)\n"after"\n')
        self.assertEqual(p.returncode, 1)
        self.assertIn("fault div_zero", p.stderr)
        self.assertIn("parse error", p.stderr)
        self.assertIn('"after"', p.stdout)

    def test_bounded_output(self):
        p = self.lsh("--limit", "50", "-c", "range(0, 10000)")
        self.assertLess(len(p.stdout), 120)

    def test_ask_without_terminal_refuses(self):
        p = subprocess.run([sys.executable, os.path.join(CU, "lsh.py"), "--bin", NOBIN, "--mock", "--policy", "ask",
                            "-c", 'cu.rm(ref("MockFile", "/docs/a.txt"))'], capture_output=True, text=True,
                           timeout=60, stdin=subprocess.DEVNULL, start_new_session=True)
        self.assertEqual(p.returncode, 1)
        self.assertIn("denied", p.stderr)

    def test_incomplete(self):
        self.assertTrue(lsh.incomplete("cu.cat("))
        self.assertTrue(lsh.incomplete("1 +"))
        self.assertFalse(lsh.incomplete('"(" + 1'))
        self.assertFalse(lsh.incomplete("1 + 2"))
        self.assertTrue(lsh.incomplete("let x = [1,"))


if __name__ == "__main__":
    unittest.main()
