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


def spawn(s, argv):
    """Start a job kept for the session's context: a job lives for its execution unless promoted
    (spec/composition.md §2), and these tests use it in later executions."""
    return s.run(f"do Extension {{ e <- proc.exec({{argv: {argv}}}); _ <- handle.promote(e.exec); "
                 f"<- Extension.pure(e) }}")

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
        h = self.run_('cu.hash(ref("KvKey", "greeting"), "adler32")')   # asked for: Adler-32 in Lisse
        self.assertEqual(h, {"algorithm": "adler32", "where": "lisse",
                             "digest": "%08x" % zlib.adler32(b"hello\nworld\n")})
        h = self.run_(f'cu.hash({F("/docs/a.txt")}, "adler32")')         # even where the provider could hash
        self.assertEqual(h["digest"], "%08x" % zlib.adler32(b"alpha\nbeta\ngamma\n"))
        self.assertEqual(self.run_('cu.adler32(ref("MockFile", "/bin.dat"))'), "%08x" % zlib.adler32(bytes(range(256))))

    def test_diff_across_providers(self):
        self.store["g2"] = b"hello\nthere\nworld\n"
        d = self.run_('cu.diff(ref("KvKey", "greeting"), ref("KvKey", "g2"))')
        self.assertEqual(d["same"], False)
        self.assertEqual(d["lines"], ["  hello", "+ there", "  world"])
        self.assertEqual(d["hunks"], [{"a": 1, "a_len": 2, "b": 1, "b_len": 3,
                                       "lines": ["  hello", "+ there", "  world"]}])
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
        self.assertEqual(sorted((h["ref"].type, h["ref"].ref, h.get("binary", False)) for h in hits),
                         [("MockFile", "/bin.dat", True),                # binary: not searched, and said so
                          ("MockFile", "/docs/a.txt", False), ("MockFile", "/docs/deep/c.md", False),
                          ("Other", "/sub/y.txt", False)])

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


def make_retained(items, start=0):
    """A provider of one `LogStream` implementing std.stream:Retained over a fixed list of tail items (each
    {offset, data: Bytes} or #gap({from, to})), so follow can be tested without a process."""
    p = lisse.Provider("org.lisse.coreutils.logstream", namespace="logstream")
    p.resource_type("LogStream", canonicalize=lambda i: i)
    end = max([x["offset"] + len(x["data"].data) for x in items if isinstance(x, dict)] + [start])

    class Items(lisse.Reader):
        def __init__(self, xs):
            self.xs = list(xs)

        def read(self):
            return self.xs.pop(0) if self.xs else lisse.END

    @p.effect(input="{of: Ref<LogStream>}", output="{start: Int, end: Int}",
              authorization={"action": "content.read", "target": "of"})
    def bounds(ctx, of):
        return {"start": start, "end": end}

    @p.effect(input="{of: Ref<LogStream>, offset: Int, follow: Bool}", output="Any",
              authorization={"action": "content.read", "target": "of"})
    def tail(ctx, of, offset, follow):
        p.asked.append((offset, follow))
        return Items(x for x in items if not isinstance(x, dict) or x["offset"] >= offset)

    p.implements("LogStream", "std.stream:Retained", {"bounds": "bounds", "tail": "tail"})
    p.asked = []
    return p


class ReviewRound2(Base):
    """What the second review of the consumers found (findings/consumers.md, "Review round 2"); each fails on the
    consumers before it."""

    def test_hash_never_gives_a_weaker_digest_than_asked(self):
        f = self.fault('cu.hash(ref("KvKey", "greeting"))')            # sha256 asked, nothing can compute it
        self.assertEqual(f.code, "no_implementation")
        self.assertIn("cu.content:Hashable", f.message)
        self.assertEqual(self.fault(f'cu.hash({F("/docs/a.txt")}, "crc99")').code, "arg")   # the provider's refusal

    def test_a_container_that_isnt_a_dir_is_walked(self):
        # a process-like entry: kind "other" (no content), container true (children)
        self.s.close()
        mock = lambda: mp.make_mock(log=self.log, mounts={"/docs/proc": ("Other", "/", "other")})
        self.s = lsh.Session("allow-all", bin_dir=NOBIN, extra=[mock, self.other, self.kv], out=io.StringIO(),
                             err=io.StringIO())
        t = self.run_(f'cu.tree({F("/docs")})')
        self.assertIn("proc/", t)
        self.assertIn("    y.txt", t)                                  # under proc/sub
        self.assertEqual([e["name"] for e in self.run_(f'cu.find({F("/docs")}, "y.txt")')], ["y.txt"])
        self.assertEqual(self.run_('cu.is_container({kind: "other", container: true})'), True)
        self.assertEqual(self.run_('cu.is_container({kind: "dir", container: false})'), False)
        self.assertEqual(self.run_('cu.is_container({kind: "dir"})'), True)

    def test_du_is_honest(self):
        # a file: its own size; a container: its files; a container it can't list: a fault, not a guess
        self.assertEqual(self.run_(f'cu.du({F("/docs/a.txt")})'), {"bytes": 17, "files": 1, "unknown": 0})
        self.assertEqual(self.run_(f'cu.du({F("/docs/empty")})'), {"bytes": 0, "files": 0, "unknown": 0})
        self.assertEqual(self.fault(f'cu.du({F("/nope")})').code, "not_found")
        deny = 'r => if any(r.resources, x => x.ref == "/docs/deep" && r.action == "tree.read") then auth.deny else auth.allow'
        self.s.ctx = self.s.rt.create_context("t", deny)
        self.assertEqual(self.run_(f'cu.du({F("/docs")})'), {"bytes": 17 + 31 + 18 + 13, "files": 4, "unknown": 1})

    def test_grep_says_binary(self):
        self.assertEqual(self.run_(f'cu.grep({F("/bin.dat")}, "a")'), [{"n": 0, "text": "", "binary": True}])
        self.tree["late.bin"] = b"text line\n" * 5 + b"\x00 tail\n"     # a NUL after matching lines: still binary
        self.assertEqual(self.run_(f'cu.grep({F("/late.bin")}, "line")'), [{"n": 0, "text": "", "binary": True}])
        self.assertEqual(len(self.run_(f'cu.grep({F("/docs/a.txt")}, "a")')), 3)

    def test_cp_r_copies_a_tree_across_providers(self):
        other = self.s.rt.providers["org.lisse.coreutils.other"].tree
        r = self.run_(f'cu.cp_r(ref("Other", "/"), {F("/docs/empty")}, "from-other")')     # Other -> MockFile
        self.assertEqual(r, {"files": 2, "dirs": 2, "skipped": [], "errors": []})
        self.assertEqual(self.tree["docs"]["empty"]["from-other"], other)
        r = self.run_(f'cu.cp_r({F("/docs/deep")}, ref("Other", "/sub"))')                  # MockFile -> Other
        self.assertEqual(r, {"files": 1, "dirs": 1, "skipped": [], "errors": []})
        self.assertEqual(other["sub"]["deep"]["c.md"], self.tree["docs"]["deep"]["c.md"])
        r = self.run_(f'cu.cp_r({F("/docs/deep")}, ref("Other", "/sub"))')                  # there: reported
        self.assertEqual([(e["ref"].ref, e["code"]) for e in r["errors"]], [("/docs/deep", "exists")])
        self.assertEqual(self.fault(f'cu.cp_r({F("/docs")}, ref("KvKey", "x"))').code, "no_implementation")
        self.assertEqual(self.run_(f'cu.cp_r({F("/docs/a.txt")}, ref("Other", "/"))')["files"], 1)
        self.assertEqual(other["a.txt"], b"alpha\nbeta\ngamma\n")

    def test_cp_r_into_itself_ends(self):
        # /docs/mnt is the other provider's root: copying /docs into it would copy the copy, forever
        r = self.run_(f'cu.cp_r({F("/docs")}, ref("Other", "/"), "copy")')
        self.assertEqual([x.ref for x in r["skipped"]], ["/copy"])
        other = self.s.rt.providers["org.lisse.coreutils.other"].tree
        self.assertEqual(other["copy"]["a.txt"], b"alpha\nbeta\ngamma\n")
        self.assertEqual(sorted(other["copy"]["mnt"]), ["sub", "x.txt"])

    def test_cp_r_under_read_only_creates_nothing(self):
        self.s.set_policy("read-only")
        self.assertEqual(self.fault(f'cu.cp_r({F("/docs")}, ref("Other", "/"), "copy")').code, "denied")
        self.assertNotIn("copy", self.s.rt.providers["org.lisse.coreutils.other"].tree)

    def test_rm_r_descends_containers(self):
        self.run_(f'cu.rm({F("/docs/deep")}, true)')
        self.assertNotIn("deep", self.tree["docs"])

    def test_follow(self):
        B = lisse.Bytes
        items = [{"offset": 0, "data": B(b"old\n")}, {"offset": 4, "data": B(b"one\ntw")},
                 {"offset": 10, "data": B(b"o\nthr")}, lisse.values.Tagged("gap", {"from": 14, "to": 20}),
                 {"offset": 20, "data": B(b"four\nfive")}]
        self.s.close()
        self.s = lsh.Session("allow-all", bin_dir=NOBIN, extra=[lambda: make_retained(items, 0)], out=io.StringIO(),
                             err=io.StringIO())
        L = 'ref("LogStream", "x")'
        r = self.run_(f'cu.follow({L}, {{from: "start"}})')
        self.assertEqual(r["lines"], ["old", "one", "two", "thr", "four", "five"])   # "thr" was cut by the gap
        self.assertEqual(r["gaps"], [{"from": 14, "to": 20}])
        self.assertEqual(r["offset"], 29)
        self.assertEqual(self.run_(f'cu.follow({L}, {{from: "start", lines: 2}})')["lines"], ["old", "one"])
        self.run_(f'cu.follow({L})')
        p = self.s.rt.providers["org.lisse.coreutils.logstream"]
        self.assertEqual(p.asked[-1], (29, True))                       # from the end, following

    def test_diff_is_minimal_and_fast(self):
        import random
        rnd = random.Random(7)

        def lcs(a, b):
            prev = [0] * (len(b) + 1)
            for x in a:
                cur = [0]
                for j, y in enumerate(b):
                    cur.append(prev[j] + 1 if x == y else max(prev[j + 1], cur[-1]))
                prev = cur
            return prev[-1]
        edits = self.s.rt.run("cu.edits")
        for _ in range(150):
            a = [rnd.choice("abc") for _ in range(rnd.randint(0, 10))]
            b = [rnd.choice("abc") for _ in range(rnd.randint(0, 10))]
            es = self.s.rt.call(edits, a, b)
            self.assertEqual([a[e["a"]] for e in es if e["op"] != "+"], a)
            self.assertEqual([b[e["b"]] for e in es if e["op"] != "-"], b)
            self.assertTrue(all(a[e["a"]] == b[e["b"]] for e in es if e["op"] == " "))
            self.assertEqual(sum(e["op"] == " " for e in es), lcs(a, b), (a, b))
        import time
        self.tree["big1"] = b"".join(b"line %d\n" % i for i in range(3000))
        self.tree["big2"] = self.tree["big1"].replace(b"line 1500\n", b"changed\n")
        t = time.time()
        d = self.run_(f'cu.diff({F("/big1")}, {F("/big2")})')
        self.assertLess(time.time() - t, 20)                         # quadratic: ~280 s
        self.assertEqual(d["hunks"], [{"a": 1498, "a_len": 7, "b": 1498, "b_len": 7, "lines": [
            "  line 1497", "  line 1498", "  line 1499", "- line 1500", "+ changed", "  line 1501", "  line 1502",
            "  line 1503"]}])


class FinalReview(Base):
    """What the final review of the consumers found (findings/consumers.md, "Final review"); each fails on the
    consumers before it."""

    def test_diff_of_inputs_sharing_few_lines_is_fast(self):
        # finding 4: Myers' search ran D rounds when nothing could be kept: all-different 1000 vs 1000 took 179 s
        import random
        import time
        rnd = random.Random(3)
        line = lambda: "".join(rnd.choice("abcdefgh ") for _ in range(30))
        self.tree["x1"] = "".join(line() + "\n" for _ in range(500)).encode()
        self.tree["x2"] = "".join(line() + "\n" for _ in range(500)).encode()
        t = time.time()
        d = self.run_(f'cu.diff({F("/x1")}, {F("/x2")})')
        self.assertLess(time.time() - t, 5)                          # before: ~45 s
        self.assertEqual((d["minimal"], len(d["lines"]), d["lines"][0][0], d["lines"][-1][0]), (True, 1000, "-", "+"))

    def test_diff_past_its_cost_is_valid_and_says_so(self):
        import random
        rnd = random.Random(5)
        a = [str(rnd.randrange(8)) for _ in range(300)]
        b = list(a)
        for _ in range(40):
            b.insert(rnd.randrange(len(b) + 1), b.pop(rnd.randrange(len(b))))
        x, y = "\n".join(a) + "\n", "\n".join(b) + "\n"
        cheap = self.s.rt.run("cu.diff_text(x, y, {cost: 2})", values={"x": x, "y": y})
        exact = self.s.rt.run("cu.diff_text(x, y, {minimal: true})", values={"x": x, "y": y})
        self.assertEqual((cheap["minimal"], exact["minimal"]), (False, True))
        for d in (cheap, exact):                                     # both rebuild both sides
            self.assertEqual([l[2:] for l in d["lines"] if l[0] != "+"], a)
            self.assertEqual([l[2:] for l in d["lines"] if l[0] != "-"], b)
        changes = lambda d: sum(l[0] != " " for l in d["lines"])
        self.assertGreaterEqual(changes(cheap), changes(exact))

    def test_diff_tells_a_missing_final_newline(self):
        # finding 5: "a\nb\n" vs "a\nb" was same: false with no hunk and no changed line
        self.store["n1"], self.store["n2"] = b"a\nb\n", b"a\nb"
        d = self.run_('cu.diff(ref("KvKey", "n1"), ref("KvKey", "n2"))')
        want = ["  a", "- b", "+ b", "\\ No newline at end of file"]
        self.assertEqual((d["same"], d["lines"]), (False, want))
        self.assertEqual(d["hunks"], [{"a": 1, "a_len": 2, "b": 1, "b_len": 2, "lines": want}])
        d = self.run_('cu.diff(ref("KvKey", "n2"), ref("KvKey", "n2"))')     # both without: said once, not a change
        self.assertEqual((d["same"], d["lines"], d["hunks"]), (True, ["  a", "  b", "\\ No newline at end of file"], []))


    def test_walk_says_where_max_depth_cut_it(self):
        # final review, finding 2: past max_depth a container was dropped silently: tree/find under-reported and du
        # said unknown 0
        t = self.run_(f'cu.tree({F("/")}, {{max_depth: 1}})')
        self.assertIn("  [max_depth]", t)                         # under docs/, which wasn't listed
        es = self.run_(f'cu.walk({F("/docs")}, 0, {{max_depth: 1}})')
        cut = [(e["ref"].ref, e["depth"]) for e in es if e.get("error") == "max_depth"]
        # deep/, empty/ (not listed: its emptiness is unknown) and mnt/ (the other provider's root)
        self.assertEqual(cut, [("/docs/deep", 1), ("/docs/empty", 1), ("/", 1)])
        self.tree["docs"]["deep"]["d2"] = {"d3": {"x": b"x"}}
        deep = self.run_(f'cu.walk({F("/")}, 0, {{max_depth: 3}})')
        self.assertEqual([(e["ref"].ref, e["error"]) for e in deep if e["kind"] == "error"],
                         [("/docs/deep/d2", "max_depth"), ("/sub", "max_depth")])

    def test_du_counts_what_max_depth_cut_as_unknown(self):
        node = self.tree
        for i in range(70):                                       # deeper than walk's default bound (64)
            node["d"] = {}
            node = node["d"]
        node["f"] = b"12345"
        r = self.run_(f'cu.du({F("/d")})')
        self.assertEqual((r["bytes"], r["unknown"]), (0, 1))     # the file is past the bound: unknown, not 0

    def test_cp_r_never_replaces_and_reports_what_it_couldnt_copy(self):
        # final review, finding 3: an existing file was overwritten silently while an existing folder faulted, and a
        # fault half-way left a partial tree with no report
        other = self.s.rt.providers["org.lisse.coreutils.other"].tree
        other["docs"] = {"a.txt": b"keep me\n"}
        r = self.run_(f'cu.cp_r({F("/docs")}, ref("Other", "/"))')
        self.assertEqual([(e["ref"].ref, e["code"]) for e in r["errors"]], [("/docs", "exists")])
        self.assertEqual(other["docs"], {"a.txt": b"keep me\n"})                # untouched
        del other["docs"]
        other["docs"] = {}
        r = self.run_(f'cu.cp_r({F("/docs/a.txt")}, ref("Other", "/docs"))')
        self.assertEqual((r["files"], r["errors"]), (1, []))
        other["docs"]["a.txt"] = b"keep me\n"
        r = self.run_(f'cu.cp_r({F("/docs/a.txt")}, ref("Other", "/docs"))')     # a file there: not replaced
        self.assertEqual(([e["code"] for e in r["errors"]], r["files"]), (["exists"], 0))
        self.assertEqual(other["docs"]["a.txt"], b"keep me\n")
        r = self.run_(f'cu.cp_r({F("/docs")}, ref("Other", "/"), "", {{overwrite: true}})')  # merge, replace
        self.assertEqual(other["docs"]["a.txt"], b"alpha\nbeta\ngamma\n")
        self.assertEqual(r["errors"], [])
        # a child the context may not read: the rest is copied, the failure reported (cp -r carries on)
        deny = 'r => if any(r.resources, x => x.ref == "/docs/b.txt") && r.action != "tree.read" then auth.deny else auth.allow'
        self.s.ctx = self.s.rt.create_context("t", deny)
        del other["docs"]
        r = self.run_(f'cu.cp_r({F("/docs")}, ref("Other", "/"))')
        self.assertEqual([(e["ref"].ref, e["code"]) for e in r["errors"]], [("/docs/b.txt", "denied")])
        self.assertIn("deep", other["docs"])                                     # copied after the failure
        self.assertNotIn("b.txt", other["docs"])

BIN = os.path.join(CU, "target", "debug")


@unittest.skipUnless(all(os.access(os.path.join(BIN, "cu-" + n), os.X_OK) for n in ("fs", "proc", "env")),
                     "needs the fs, proc and env binaries (cargo build --manifest-path coreutils/Cargo.toml)")
class RealProviders(unittest.TestCase):
    """The provider changes of review round 2 (findings/consumers.md), through lsh and the real binaries."""

    def setUp(self):
        import tempfile
        self.d = tempfile.mkdtemp(prefix="cu-real-")
        os.makedirs(os.path.join(self.d, "src", "sub"))
        for rel, data in (("src/a.txt", b"alpha\n"), ("src/sub/b.bin", bytes(range(256)))):
            with open(os.path.join(self.d, rel), "wb") as f:
                f.write(data)
        self.s = None

    def session(self, policy="allow-all", **kw):
        self.s = lsh.Session(policy, bin_dir=BIN, provider_args={"fs": [self.d]}, out=io.StringIO(),
                             err=io.StringIO(), provider_stderr=subprocess.DEVNULL, **kw)
        return self.s

    def tearDown(self):
        if self.s:
            self.s.close()
        shutil.rmtree(self.d, ignore_errors=True)

    def test_fs_creatable_and_cp_r(self):
        s = self.session()
        D = f'ref("File", "{self.d}")'
        self.assertEqual(s.run(f'cu.cp_r(ref("File", "{self.d}/src"), {D}, "copy")'),
                         {"files": 2, "dirs": 2, "skipped": [], "errors": []})
        with open(os.path.join(self.d, "copy", "sub", "b.bin"), "rb") as f:
            self.assertEqual(f.read(), bytes(range(256)))
        for bad in ("", ".", "..", "a/b"):
            with self.assertRaises(lisse.Fault) as c:
                s.run(f'interfaces.resolve(iface.Creatable, {D}) |> Extension.flat_map(_, d => d.child({{name: {bad!r}}}))'
                      .replace("'", '"'))
            self.assertEqual(c.exception.code, "arg")
        r = s.run(f'cu.cp_r(ref("File", "{self.d}/src"), {D}, "copy")')     # there already: an error, not a fault
        self.assertEqual(([e["code"] for e in r["errors"]], r["files"], r["dirs"]), (["exists"], 0, 0))
        with open(os.path.join(self.d, "src", "a.txt"), "wb") as f:
            f.write(b"new\n")
        r = s.run(f'cu.cp_r(ref("File", "{self.d}/src"), {D}, "copy", {{overwrite: true}})')
        self.assertEqual(r, {"files": 2, "dirs": 0, "skipped": [], "errors": []})      # merged, files replaced
        with open(os.path.join(self.d, "copy", "a.txt"), "rb") as f:
            self.assertEqual(f.read(), b"new\n")

    def test_mkdir_in_asks_about_the_new_folder_itself(self):
        s = self.session()
        s.ctx = s.rt.create_context("t", f'r => if r.action == "entry.create" && any(r.resources, x => '
                                         f'ends_with(x.ref, "/secret")) then auth.deny else auth.allow')
        with self.assertRaises(lisse.Fault) as c:
            s.run(f'cu.cp_r(ref("File", "{self.d}/src"), ref("File", "{self.d}"), "secret")')
        self.assertEqual(c.exception.code, "denied")
        self.assertFalse(os.path.exists(os.path.join(self.d, "secret")))

    def test_a_process_tree_is_walked(self):
        s = self.session()
        e = spawn(s, '["sh", "-c", "sh -c \'sleep 30 & wait\' & wait"]')
        try:
            p = lisse.show(e["process"].value)
            import time
            for _ in range(60):
                t = s.run(f"cu.tree({p})")
                if len(t) == 2:
                    break
                time.sleep(0.05)
            self.assertEqual(len(t), 2)
            self.assertTrue(t[0].endswith("/") and t[1].startswith("  "))
            self.assertEqual(s.run(f"cu.stat({p})")["container"], True)
            flat = s.run('cu.tree(ref("Processes", "all"))')                 # the table stays flat
            self.assertFalse([x for x in flat if x.startswith(" ")])
        finally:
            s.run(f"cu.stop({lisse.show(e['exec'])})")

    def test_rm_r_of_an_ended_job_and_its_outputs(self):
        s = self.session()
        e = spawn(s, '["echo", "x"]')
        s.run(f"proc.wait({{of: {lisse.show(e['exec'])}, seconds: 5}})")
        with self.assertRaises(lisse.Fault):                                # running: refused
            r = spawn(s, '["sleep", "5"]')
            try:
                s.run(f"cu.rm({lisse.show(r['stdout'])})")
            finally:
                s.run(f"cu.stop({lisse.show(r['exec'])})")
        s.run(f"cu.rm({lisse.show(e['stdout'])})")
        self.assertEqual([x["name"] for x in s.run(f"cu.ls({lisse.show(e['exec'])})")], ["stderr"])
        with self.assertRaises(lisse.Fault) as c:
            s.run(f"cu.cat({lisse.show(e['stdout'])})")
        self.assertEqual(c.exception.code, "not_found")
        s.run(f"cu.rm({lisse.show(e['exec'])}, true)")
        with self.assertRaises(lisse.Fault) as c:
            s.run(f"proc.status({{of: {lisse.show(e['exec'])}}})")
        self.assertEqual(c.exception.code, "not_found")

    def test_follow_a_running_program(self):
        s = self.session()
        r = s.run('do Extension { e <- proc.exec({argv: ["sh", "-c", "echo 1; sleep 0.2; echo 2; sleep 0.2; '
                  'printf 3"]}); <- cu.follow(e.stdout, {from: "start"}) }')
        self.assertEqual(r["lines"], ["1", "2", "3"])
        r = s.run('do Extension { e <- proc.exec({argv: ["sh", "-c", "sleep 0.3; seq 1 5; sleep 30"]}); '
                  'x <- cu.follow(e.stdout, {lines: 3}); _ <- cu.stop(e.exec); <- Extension.pure(x) }')
        self.assertEqual(r["lines"], ["1", "2", "3"])

    def test_proc_children_get_a_restricted_environment(self):
        old = os.environ.get("CU_TEST_SECRET")
        os.environ["CU_TEST_SECRET"] = "hunter2"
        try:
            s = self.session()
            prog = ('do Extension {{ e <- proc.exec({{argv: ["printenv", "{}"]}}); st <- proc.wait({{of: e.exec, '
                    'seconds: 5}}); out <- cu.cat(e.stdout); <- Extension.pure([st.code, out]) }}')
            code, out = s.run(prog.format("CU_TEST_SECRET"))
            self.assertEqual((code.value, out), (1, ""))                    # not inherited
            self.assertEqual(s.run('cu.cat(ref("Var", "CU_TEST_SECRET"))'), "hunter2")   # env still serves it
            code, out = s.run(prog.format("HOME"))
            self.assertEqual(out, os.environ["HOME"] + "\n")                # the safe defaults are
            self.assertEqual(sorted(lsh.safe_env({"PATH": "/bin", "X": "y", "LANG": "C"})), ["LANG", "PATH"])
        finally:
            if old is None:
                os.environ.pop("CU_TEST_SECRET", None)
            else:
                os.environ["CU_TEST_SECRET"] = old

    @unittest.skipUnless(sys.platform.startswith("linux"), "/proc and PR_SET_DUMPABLE are Linux's")
    def test_no_environment_is_readable_through_proc(self):
        # final review, finding 1: SAFE_ENV for cu-proc didn't stop a program reading its grandparent's (the host's)
        # /proc/PID/environ, nor cu-fs reading the host's or cu-env's. The host and every provider are not dumpable
        # now (root-only /proc/PID/environ), and only cu-env gets the whole environment.
        self.s = lsh.Session("allow-all", bin_dir=BIN, provider_args={"fs": ["/proc"]}, out=io.StringIO(),
                             err=io.StringIO(), provider_stderr=subprocess.DEVNULL)
        pids = {p.namespace: p.proc.pid for p in self.s.procs}
        self.assertIn("env", pids)
        for name, pid in [("host", os.getpid())] + sorted(pids.items()):
            with self.subTest(name):
                with self.assertRaises(lisse.Fault) as c:
                    self.s.run(f'cu.cat(ref("File", "/proc/{pid}/environ"))')
                self.assertEqual(c.exception.code, "failed")                   # EACCES
        out = self.s.run('do Extension { e <- proc.exec({argv: ["sh", "-c", "cat /proc/$PPID/environ; '
                         'cat /proc/$(awk \'/PPid/{print $2}\' /proc/$PPID/status)/environ"]}); '
                         '_ <- proc.wait({of: e.exec, seconds: 5}); <- cu.cat(e.stdout) }')
        self.assertEqual(out, "")                    # neither cu-proc's nor the host's
        out = self.s.run('do Extension { e <- proc.exec({argv: ["sh", "-c", "cat /proc/self/environ"]}); '
                         '_ <- proc.wait({of: e.exec, seconds: 5}); <- cu.cat(e.stdout) }')
        self.assertIn("PATH=", out)                  # a program exec'd by cu-proc is dumpable again (its own env)

    def test_grep_tree_says_which_files_are_binary(self):
        s = self.session()
        hits = s.run(f'cu.grep_tree(ref("File", "{self.d}/src"), "alpha")')
        self.assertEqual([(h["ref"].ref.rsplit("/", 1)[-1], h.get("binary", False), h["text"]) for h in hits],
                         [("a.txt", False, "alpha"), ("b.bin", True, "")])


@unittest.skipUnless(shutil.which("node"), "no node")
class JavaScript(unittest.TestCase):
    """cu.lis is plain Lisse: the JavaScript implementation loads it and its pure parts agree with Python's. (Running
    the consumers there needs in-process JavaScript providers: JS has no ProcessProvider.)"""

    def test_same_pure_results(self):
        src = ('[cu.lines_of("a\\nb\\n"), cu.words("a  b\\tc"), cu.hex(255, 4), cu.edits(["a", "b", "c", "a", "b", "b", "a"], '
               '["c", "b", "a", "b", "a", "c"]), cu.hunks(cu.edits(["a", "b"], ["b"]), ["a", "b"], ["b"]), '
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
