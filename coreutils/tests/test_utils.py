"""cu-utils (coreutils/utils, spec/composition.md §6): the coreutils consumers as a native, concurrent provider that
reaches every resource through the host. Checked here against the real providers (fs, archive, env, proc, git, http)
and against tests/notes_provider.py, a provider written after cu-utils that it can't know:

* the same results as lib/cu.lis (the reference) for the same resources, through lib/cun.lis (cu's API, native) and
  the mixed module (lsh.MIXED), faults included;
* the walks under a policy that refuses a child: skipped and marked exactly as cu.lis does;
* every nested call decided for the caller and audited with `utils.<op>` as its provenance; a read-only policy;
* cancellation of a long native read, two calls served at once, grep's regular expressions (§7.2's dialect).

Needs cargo (`cargo build --manifest-path coreutils/Cargo.toml`, run by setUpClass).

    python3 -m unittest coreutils/tests/test_utils.py
"""

import hashlib
import io
import os
import random
import shutil
import subprocess
import sys
import time
import unittest
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
CU = os.path.dirname(HERE)
ROOT = os.path.dirname(CU)
sys.path.insert(0, ROOT)
sys.path.insert(0, CU)
sys.path.insert(0, HERE)

import lisse  # noqa: E402
import lsh  # noqa: E402
import matrix  # noqa: E402
from lisse import intrinsics  # noqa: E402
from lisse.sdk import ProcessProvider  # noqa: E402

BIN = os.path.join(CU, "target", "debug")
NOTES = os.path.join(HERE, "notes_provider.py")
CRATES = ("cu-utils", "cu-fs", "cu-archive", "cu-env", "cu-proc", "cu-git", "cu-http")
UTILS = "org.lisse.coreutils.utils"


def q(s):
    return lisse.show(s)


def N(path):
    return f'ref("Note", {q(path)})'


def A(file_path):
    """The Archive an fs file converts to (resource.convert's result: spec/composition.md §1.5)."""
    return f'ref("Archive", {{of: ref("File", {q(file_path)})}})'


def M(file_path, inner):
    """A member of that archive (test data: compositions reach members through Listable, never by this form)."""
    return f'ref("Member", {{archive: {A(file_path)}, path: {q(inner)}}})'


class Base(unittest.TestCase):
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
        cls.fx = matrix.Fixtures()
        with open(cls.fx.path("tree/noeol.txt"), "wb") as f:
            f.write(b"one\ntwo")

    @classmethod
    def tearDownClass(cls):
        cls.fx.close()

    def setUp(self):
        self.notes = []
        self.audit = []

        def notes():
            p = ProcessProvider([sys.executable, NOTES])
            self.notes.append(p)
            return p
        self.s = lsh.Session("allow-all", bin_dir=BIN, provider_args={"git": [self.fx.repo]}, extra=[notes],
                             out=io.StringIO(), err=io.StringIO(), provider_stderr=subprocess.DEVNULL)
        self.s.rt.audit = self.audit.append
        self.assertIn("utils", {p.namespace for p in self.s.rt.providers.values()}, self.s.skipped)

    def tearDown(self):
        self.s.close()
        for p in self.notes:
            p.close()

    def run_(self, src):
        return self.s.run(src)

    def fault(self, src):
        with self.assertRaises(lisse.Fault) as c:
            self.s.run(src)
        return c.exception

    def policy(self, policy):
        self.s.ctx = self.s.rt.create_context("lsh", policy)

    def F(self, rel):
        return f'ref("File", {q(self.fx.path(rel))})'

    def same(self, call, modes=("cun", "cum")):
        """cu.<call> and the same call in the native and mixed modules give the same result (or the same fault)."""
        want = lisse.show(self.run_(f"attempt(cu.{call})"))
        for m in modes:
            got = lisse.show(self.run_(f"attempt({m}.{call})"))
            self.assertEqual(got, want, f"{m}.{call}")
        return want


# ------------------------------------------------------------------------------------------------- parity

class Parity(Base):
    def contents(self):
        return [self.F("tree/a.txt"), self.F("tree/sub/b.txt"), self.F("tree/bin.dat"), self.F("tree/noeol.txt"),
                self.F("tree/missing"), N("/todo"), N("/poem"), N("/bin"), N("/work"),
                M(self.fx.path("t.tar"), "tree/sub/b.txt"), M(self.fx.path("z.zip"), "a.txt"), 'ref("Var", "HOME")',
                f'ref("Entry", "{self.fx.head}:README")', f'ref("Url", {q(self.fx.url + "/tree/a.txt")})']

    def test_content_consumers(self):
        for r in self.contents():
            with self.subTest(r=r):
                self.same(f"cat({r})")
                for n in (0, 1, 2, 100):
                    self.same(f"head({r}, {n})")
                    self.same(f"tail({r}, {n})")
                self.same(f"wc({r})")
                self.same(f'grep({r}, "a")')
                self.same(f'grep({r}, "e", true)')
                self.same(f'diff({r}, {N("/todo")})')
                self.same(f'diff({N("/poem")}, {r})')
                self.same(f"caps({r})")

    def test_entry_consumers(self):
        containers = [self.F("tree"), N("/"), N("/work"), A(self.fx.path("t.tar")), M(self.fx.path("t.tar"), "tree"),
                      'ref("Env", "env")', f'ref("Commit", "{self.fx.head}")', self.F("tree/a.txt"), N("/todo"),
                      self.F("nowhere")]
        for r in containers:
            with self.subTest(r=r):
                self.same(f"stat({r})")
                self.same(f"ls({r})")
                self.same(f"ls_long({r})")
                self.same(f"tree({r})")
                self.same(f'find({r}, "a")')
                self.same(f'find({r}, "", {{max_depth: 1}})')
                self.same(f"du({r})")
                self.same(f'grep_tree({r}, "alpha")')

    def test_a_walk_that_crosses_providers(self):
        # a walk's children may be another provider's: cu.lis's via (an explicit conversion, written as the
        # converted reference) falls back to cu.lis in cun (a Lisse function can't cross the protocol), the plain
        # walk is native
        tar = self.fx.path("t.tar")
        self.same(f'tree({self.F("")}, {{max_depth: 3, via: e => if ends_with(e.name, ".tar") '
                  f'then some(ref("Archive", {{of: e.ref}})) else none}})')
        self.assertIn("tree/", self.run_(f'cun.tree({A(tar)})'))

    def test_hash(self):
        a = self.fx.path("tree/a.txt")
        with open(a, "rb") as f:
            data = f.read()
        self.same(f'hash({self.F("tree/a.txt")})')                     # fs is Hashable: where "provider" both
        v = self.run_(f'cun.hash({N("/todo")})')                          # no Hashable: computed natively
        self.assertEqual(v, {"algorithm": "sha256", "where": "native",
                             "digest": hashlib.sha256("buy milk\ncall alice\nfix the café sign\n".encode()).hexdigest()})
        self.assertEqual(self.fault(f'cu.hash({N("/todo")})').code, "no_implementation")
        v = self.run_(f'utils.hash({{of: {self.F("tree/a.txt")}, algorithm: "crc32"}})')
        self.assertEqual(v, {"algorithm": "crc32", "where": "native", "digest": "%08x" % zlib.crc32(data)})
        for r in (self.F("tree/a.txt"), self.F("tree/bin.dat"), N("/todo")):
            self.assertEqual(self.run_(f"cun.adler32({r})"), self.run_(f"cu.adler32({r})"))
        self.assertEqual(self.fault(f'utils.hash({{of: {N("/todo")}, algorithm: "md5"}})').code, "no_implementation")

    def test_proc_outputs(self):
        e = self.run_('do Extension { e <- proc.exec({argv: ["seq", "1", "3000"]}); '
                      '_ <- proc.wait({of: e.exec, seconds: 5}); <- Extension.pure(e) }')
        out = lisse.show(e["stdout"])
        for call in (f"wc({out})", f"tail({out}, 3)", f"head({out}, 2)", f'grep({out}, "299")', f"stat({out})",
                     f"ls({lisse.show(e['exec'])})", f"du({lisse.show(e['exec'])})"):
            self.same(call)

    def test_diff_on_random_texts(self):
        rnd = random.Random(7)
        os.makedirs(self.fx.path("diffs"), exist_ok=True)
        for i in range(12):
            a = "".join(rnd.choice("abcd") + "\n" for _ in range(rnd.randrange(0, 30)))
            b = "".join(rnd.choice("abce") + "\n" for _ in range(rnd.randrange(0, 30)))
            if rnd.random() < 0.3:
                b = b.rstrip("\n")
            for name, t in (("a", a), ("b", b)):
                with open(self.fx.path(f"diffs/{name}{i}"), "w") as f:
                    f.write(t)
            x, y = self.F(f"diffs/a{i}"), self.F(f"diffs/b{i}")
            with self.subTest(i=i):
                self.same(f"diff({x}, {y})", modes=("cun",))
                self.same(f"diff({x}, {y}, {{cost: 1}})", modes=("cun",))     # the cheaper cut, minimal false
                self.same(f"diff({x}, {y}, {{minimal: true}})", modes=("cun",))

    def test_copies(self):
        d = self.fx.path("copies")
        os.makedirs(d, exist_ok=True)
        for src, i in ((self.F("tree/sub/b.txt"), 1), (N("/todo"), 2), ('ref("Var", "HOME")', 3)):
            n1 = self.run_(f'cu.cp({src}, ref("File", {q(d + f"/cu{i}")}))')
            n2 = self.run_(f'cun.cp({src}, ref("File", {q(d + f"/cun{i}")}))')
            self.assertEqual(n1, n2)
            with open(f"{d}/cu{i}", "rb") as f1, open(f"{d}/cun{i}", "rb") as f2:
                self.assertEqual(f1.read(), f2.read())
        self.run_(f'cun.cp({self.F("tree/bin.dat")}, {N("/work/bin")})')    # into the provider cu-utils can't know
        self.assertEqual(self.run_(f'utils.content({{of: {N("/work/bin")}}})').data, bytes(range(256)))
        self.assertEqual(self.fault(f'cun.cp({self.F("tree/a.txt")}, {M(self.fx.path("t.tar"), "x")})').code,
                         self.fault(f'cu.cp({self.F("tree/a.txt")}, {M(self.fx.path("t.tar"), "x")})').code)
        # cp_r: the same counts, skips and errors; a second copy finds everything there
        for into in ("cpr_cu", "cpr_cun"):
            os.makedirs(self.fx.path(into), exist_ok=True)
        for _ in range(2):
            a = self.run_(f'cu.cp_r({N("/work")}, {self.F("cpr_cu")}, "w")')
            b = self.run_(f'cun.cp_r({N("/work")}, {self.F("cpr_cun")}, "w")')
            self.assertEqual(lisse.show(b).replace("cpr_cun", "cpr_cu"), lisse.show(a))
        self.assertEqual(matrix.tree_of(self.fx.path("cpr_cu")), matrix.tree_of(self.fx.path("cpr_cun")))
        self.assertEqual(matrix.tree_of(self.fx.path("cpr_cun/w/deep")), {"x": b"deep alpha\n"})

    def test_rm(self):
        self.run_(f'cun.cp_r({N("/work")}, {N("/")}, "w2")')
        copied = [x["ref"].ref.replace("/w2/", "/work/") for x in self.run_(f'cun.find({N("/w2")}, "")')]
        self.assertEqual(copied, [x["ref"].ref for x in self.run_(f'cu.find({N("/work")}, "")')])
        self.assertEqual(self.fault(f'cun.rm({N("/w2")})').code, self.fault(f'cu.rm({N("/w2")})').code)
        self.run_(f'cun.rm({N("/w2")}, true)')
        self.assertEqual(self.fault(f'cun.stat({N("/w2")})').code, "not_found")

    def test_the_native_module_covers_cu(self):
        cu = set(self.run_("keys(cu)"))
        cun = set(self.run_("keys(cun)"))
        self.assertEqual(cu - cun - {"I", "find_in", "NL", "EMPTY", "NUL", "has_nul", "tail_by_reading", "hex_digit",
                                     "hex", "mx", "mn", "fr_at", "FR_NONE", "slide", "fr_round", "middle", "diff_range",
                                     "script", "edit_line", "NO_EOL", "NO_MARK"}, set())

    def test_cu_utils_names_no_provider(self):
        # the "newly installed provider" check: the notes provider's names appear nowhere in the binary
        with open(os.path.join(BIN, "cu-utils"), "rb") as f:
            data = f.read()
        for name in (b"org.example.notes", b"MockFile", b"org.lisse.coreutils.fs", b"org.lisse.coreutils.archive"):
            self.assertNotIn(name, data)


class Grep(Base):
    PATTERNS = ["a", "^a", "a$", "^$", "al.ha", "[a-c]+", "[^a-z ]", "\\d+", "\\w+\\s\\w+", "(ab|ga)m", "e{2}",
                "m{1,}a", "x?y*z*", "(?:al|be)ta$", "caf.", "é", "[ée]t", "\\.", "^(a|b)*$", "a.*?a"]

    def test_regular_expressions_as_the_intrinsics(self):
        lines = ["alpha", "beta", "gamma", "", "café été", "second line 22", "ab ab", "x.y", "eeeh", "aaaa"]
        with open(self.fx.path("grep.txt"), "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        r = self.F("grep.txt")
        for p in self.PATTERNS:
            with self.subTest(p=p):
                want = [{"n": i + 1, "text": x} for i, x in enumerate(lines) if intrinsics._test(p, x)]
                self.assertEqual(self.run_(f"utils.grep({{of: {r}, pattern: {q(p)}}})"), want)
                inv = [{"n": i + 1, "text": x} for i, x in enumerate(lines) if not intrinsics._test(p, x)]
                self.assertEqual(self.run_(f"utils.grep({{of: {r}, pattern: {q(p)}, invert: true}})"), inv)
        for bad in ("(", "a{2", "\\b", "[z-a]", "a**"):
            with self.subTest(bad=bad):
                self.assertEqual(self.fault(f"utils.grep({{of: {r}, pattern: {q(bad)}}})").code, "arg")
        # fixed: a substring, as cu.grep
        self.assertEqual(self.run_(f'utils.grep({{of: {r}, pattern: "x.y", fixed: true}})'), [{"n": 8, "text": "x.y"}])

    def test_binary_and_grep_tree(self):
        self.assertEqual(self.run_(f'utils.grep({{of: {self.F("tree/bin.dat")}, pattern: "a"}})'),
                         [{"n": 0, "text": "", "binary": True}])
        hits = self.run_(f'utils.grep_tree({{of: {N("/")}, pattern: "^(deep )?alpha"}})')
        self.assertEqual(sorted((h["ref"].ref, h["n"]) for h in hits if not h.get("binary")),
                         [("/work/deep/x", 1), ("/work/plan", 1)])


# ------------------------------------------------------------------------------------------------- authority

class Authority(Base):
    def test_a_refused_child_is_marked_as_cu_lis_marks_it(self):
        self.policy('r => if len(r.resources) > 0 && (r.resources[0] == ref("Note", "/secret") || '
                    f'r.resources[0] == {self.F("tree/sub")}) && r.action == "tree.read" then auth.deny '
                    'else auth.allow')
        for r in (N("/"), self.F("tree")):
            with self.subTest(r=r):
                t = self.same(f"tree({r})")
                self.assertIn("[denied]", t)
                self.same(f'find({r}, "")')
                self.same(f"du({r})")
                self.same(f'grep_tree({r}, "a")')
        self.assertEqual(self.run_(f'cun.du({N("/")})')["unknown"], 1)
        # a file whose read is refused: an error entry in grep_tree, unknown in nothing (its stat is allowed)
        self.policy('r => if len(r.resources) > 0 && r.resources[0] == ref("Note", "/work/plan") && '
                    'r.action == "content.read" then auth.deny else auth.allow')
        g = self.same(f'grep_tree({N("/work")}, "a")')
        self.assertIn('error: "denied"', g)
        self.assertEqual(self.fault(f'cun.cat({N("/work/plan")})').code, "denied")

    def test_nested_calls_are_decided_for_the_caller_and_audited(self):
        self.audit.clear()
        self.run_(f'utils.wc({{of: {N("/todo")}}})')
        own = [a for a in self.audit if a["operation"] == "utils.wc"]
        self.assertEqual(len(own), 1)
        self.assertEqual((own[0]["action"], own[0]["resources"], own[0]["provenance"]), ("utils.wc.read", [], []))
        # the opening, then each read of the stream it gave, decided again as the opening was (revocation stops a
        # stream): all for the caller, under utils.wc's provenance
        nested = [a for a in self.audit if a["operation"] == "notes.open_"]
        self.assertGreater(len(nested), 1)
        for a in nested:
            self.assertEqual((a["principal"], a["authority"], a["decision"]), ("lsh", "context", "allow"))
            self.assertEqual(a["provenance"], [{"provider": UTILS, "operation": "utils.wc", "principal": "lsh"}])
            self.assertEqual([r.ref for r in a["resources"]], ["/todo"])

    def test_a_walk_is_decided_call_by_call(self):
        self.audit.clear()
        self.run_(f'utils.du({{of: {N("/work")}}})')
        ops = [(a["operation"], [r.ref for r in a["resources"]]) for a in self.audit if a["provenance"]]
        self.assertIn(("notes.list_", ["/work/deep"]), ops)
        self.assertIn(("notes.stat", ["/work/deep/x"]), ops)
        self.assertTrue(all(a["provenance"] == [{"provider": UTILS, "operation": "utils.du", "principal": "lsh"}]
                            for a in self.audit if a["provenance"]))

    def test_read_only(self):
        self.s.set_policy("read-only")
        self.assertEqual(self.run_(f'cun.cat({N("/todo")})'), "buy milk\ncall alice\nfix the café sign\n")
        self.assertEqual(self.run_(f'cun.du({N("/work")})')["files"], 2)
        self.audit.clear()
        self.assertEqual(self.fault(f'cun.cp({N("/todo")}, {N("/copy")})').code, "denied")
        self.assertEqual([a["operation"] for a in self.audit], ["utils.cp"])        # refused before anything ran
        self.assertEqual(self.fault(f'cun.rm({N("/todo")})').code, "denied")
        self.s.set_policy("allow-all")
        self.assertEqual(self.fault(f'cun.stat({N("/copy")})').code, "not_found")

    def test_a_refused_write_never_opens_the_source(self):
        self.policy('r => if r.action == "content.write" then auth.deny else auth.allow')
        self.audit.clear()
        self.assertEqual(self.fault(f'cun.cp({N("/todo")}, {self.F("copy-refused")})').code, "denied")
        self.assertNotIn("notes.open_", [a["operation"] for a in self.audit])
        self.assertFalse(os.path.exists(self.fx.path("copy-refused")))


# ------------------------------------------------------------------------------------------------- execution

class Execution(Base):
    def test_cancelling_a_long_native_read(self):
        for call in (f'utils.grep({{of: {N("/slow")}, pattern: "never"}})', f'utils.cat({{of: {N("/slow")}}})',
                     f'utils.hash({{of: {N("/slow")}}})'):
            with self.subTest(call=call):
                t = time.monotonic()
                v = self.run_(f"attempt(async.timeout({call}, 0.4))")
                took = time.monotonic() - t
                self.assertEqual(v.value["code"], "timeout")
                self.assertLess(took, 3.0)
        # still in step: both providers serve the next call
        self.assertEqual(self.run_(f'utils.head({{of: {N("/slow")}, n: 2}})'), ["tick 1", "tick 2"])
        self.assertEqual(self.run_(f'utils.wc({{of: {N("/poem")}}})')["lines"], 2)

    def test_cancelling_a_long_read_of_a_big_file(self):
        big = self.fx.path("big.txt")
        with open(big, "wb") as f:
            f.write(b"x" * 79 + b"\n" * 1 for _ in range(0)) if False else f.write((b"y" * 79 + b"\n") * 400000)
        t = time.monotonic()
        v = self.run_(f'attempt(async.timeout(utils.grep({{of: {self.F("big.txt")}, pattern: "z+$"}}), 0.05))')
        self.assertEqual(v.value["code"], "timeout")
        self.assertLess(time.monotonic() - t, 3.0)
        self.assertEqual(self.run_(f'utils.wc({{of: {self.F("big.txt")}}})')["lines"], 400000)

    def test_two_calls_at_once(self):
        t = time.monotonic()
        v = self.run_(f'async.all([utils.head({{of: {N("/slow")}, n: 30}}), utils.head({{of: {N("/slow")}, n: 30}})])')
        took = time.monotonic() - t
        self.assertEqual([len(x) for x in v], [30, 30])
        self.assertLess(took, 1.15)                     # 30 x 20 ms each: served at once, not one after the other

    def test_a_stream_handed_over(self):
        # utils.open gives the Openable's own stream (nothing copied through cu-utils): Lisse reads it
        v = self.run_(f'do Extension {{ s <- utils.open({{of: {N("/todo")}}}); xs <- stream.collect(s); '
                      f'<- Extension.pure(bytes.text(bytes.concat(xs))) }}')
        self.assertEqual(v, "buy milk\ncall alice\nfix the café sign\n")
        v = self.run_('do Extension { s <- utils.open({of: ref("Var", "HOME")}); xs <- stream.collect(s); '
                      '<- Extension.pure(bytes.text(bytes.concat(xs))) }')
        self.assertEqual(v, os.environ["HOME"])

    def test_search_every_provider(self):
        # fs searches under its roots (the matrix's: the fixture tree)
        self.s.close()
        self.s = lsh.Session("allow-all", bin_dir=BIN,
                             provider_args={"git": [self.fx.repo], "fs": [self.fx.path("tree")]},
                             out=io.StringIO(), err=io.StringIO(), provider_stderr=subprocess.DEVNULL)
        self.same('search("alpha")')
        self.assertIn(("File", self.fx.path("tree/a.txt")),
                      {(x["ref"].type, x["ref"].ref) for x in self.run_('cun.search("alpha")')})
        self.assertIn(("File", self.fx.path("tree/a.txt")),
                      {(x["ref"].type, x["ref"].ref) for x in self.run_('cun.search("alpha")')})


class Matrix(Base):
    def test_modes_on_the_mocks(self):
        # the matrix in its three modes on the mock providers (deterministic): the same classes, the same values
        sys.path.insert(0, HERE)
        runs, verdicts = matrix.compare(mock=True, bin_dir=BIN)
        for m in ("native", "mixed"):
            for k, v in runs[m][1].items():
                if k[1] in ("MockFile", "KvKey") and not (m == "native" and k[0] == "hash"):
                    self.assertEqual(v[0], runs["interpreted"][1][k][0], (m, k, v))
        self.assertEqual(runs["native"][1][("hash", "KvKey")][0], "free")       # no longer degraded natively
        bad = {k: v for k, v in verdicts.items() if v.startswith("differ")}
        self.assertEqual(bad, {})
        self.assertIn("agree", set(verdicts.values()))


if __name__ == "__main__":
    unittest.main()
