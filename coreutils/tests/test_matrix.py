"""The consumer x resource-type matrix (matrix.py): on the mock providers alone (deterministic), and on the real
provider binaries when they are built (cargo build --manifest-path coreutils/Cargo.toml), where no cell may `fail`
or be a `gap` (a regression, or a finding to write up), and every cell that isn't free has a reason that holds.
"""

import io
import os
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
CU = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, CU)

import lisse  # noqa: E402
import lsh  # noqa: E402
import matrix  # noqa: E402
import mock_provider  # noqa: E402

NOBIN = os.path.join(HERE, "no-such-dir")
BIN = os.path.join(CU, "target", "debug")


def built():
    return [n for n in ("fs", "proc", "env", "http", "archive", "git") if os.access(os.path.join(BIN, "cu-" + n), os.X_OK)]


class MockMatrix(unittest.TestCase):
    def test_mock_cells(self):
        types, cells, skipped, cross = matrix.compute(mock=True, bin_dir=NOBIN)
        self.assertEqual([t for _, t in types], ["KvKey", "MockFile"])
        self.assertEqual({k: v for k, v in cells.items() if v[0] in ("fail", "gap")}, {})
        for c in matrix.CONSUMERS:
            if c not in ("stop", "follow"):
                self.assertEqual(cells[(c, "MockFile")][0], "free", (c, cells[(c, "MockFile")]))
        self.assertEqual(cells[("stop", "MockFile")][0], "n/a")
        self.assertEqual(cells[("ls", "KvKey")][0], "n/a")
        self.assertEqual(cells[("hash", "KvKey")][0], "degraded")        # never a silent adler32 for sha256
        self.assertEqual(cells[("cat", "KvKey")][0], "free")
        text = matrix.table(types, cells, skipped, cross)
        self.assertIn("| cat | free | free |", text)
        self.assertIn("| degraded | hash × KvKey |", text)

    def test_expected_content_is_checked(self):
        self.assertIsNone(matrix.check_expected("head", ["alpha", "beta"], matrix.A_TXT))
        self.assertTrue(matrix.check_expected("head", ["alpha"], matrix.A_TXT))
        # the algorithm asked for (sha256) is checked, not only the digest of whatever algorithm came back
        import zlib
        self.assertTrue(matrix.check_expected("hash", {"algorithm": "adler32",
                                                       "digest": "%08x" % zlib.adler32(matrix.A_TXT)}, matrix.A_TXT))


class Classify(unittest.TestCase):
    """A cell is free only when the result is the true one, and a reason only counts while it holds."""

    def setUp(self):
        self.s = lsh.Session(bin_dir=NOBIN, extra=[mock_provider.make_kv, mock_provider.make_mock],
                             out=io.StringIO(), err=io.StringIO())
        self.fx = matrix.Fixtures()
        self.smp = matrix.samples(self.fx, self.s)

    def tearDown(self):
        self.s.close()
        self.fx.close()

    def cell(self, consumer, rtype, smp=None):
        smp = smp or self.smp[rtype]
        cx = matrix.Cx(self.s, self.fx, rtype, smp, matrix.caps_of(self.s, smp.get("r") or smp.get("c")),
                       ["MockFile", "KvKey"])
        return matrix.classify(cx, consumer)

    def test_a_wrong_result_fails(self):
        self.assertEqual(self.cell("cat", "MockFile")[0], "free")
        wrong = dict(self.smp["MockFile"], e=b"something else\n")
        self.assertEqual(self.cell("cat", "MockFile", wrong)[0], "fail")
        wrong = dict(self.smp["MockFile"], kids=["c.md", "ghost"])
        self.assertEqual(self.cell("ls", "MockFile", wrong)[0], "fail")       # an "is a list" check would pass
        wrong = dict(self.smp["MockFile"], du={"bytes": 0, "files": 1, "unknown": 0})
        self.assertEqual(self.cell("du", "MockFile", wrong)[0], "fail")

    def test_cp_reads_the_destination_back(self):
        self.assertEqual(self.cell("cp to", "MockFile")[0], "free")
        broken = dict(self.smp["MockFile"], back=lambda cx: b"not what was written")
        self.assertEqual(self.cell("cp to", "MockFile", broken)[0], "fail")

    def test_rm_checks_the_thing_is_gone(self):
        kept = dict(self.smp["MockFile"], gone=lambda cx: False)
        self.assertEqual(self.cell("rm", "MockFile", kept), ("fail", "still there"))

    def test_a_reason_that_no_longer_holds_fails(self):
        old = dict(matrix.OVERRIDES)
        try:
            matrix.OVERRIDES[("ls", "KvKey")] = ("n/a", "made up", matrix.lacks("Openable"))
            k, why = self.cell("ls", "KvKey")
            self.assertEqual(k, "fail")
            self.assertIn("it implements Openable", why)
            del matrix.OVERRIDES[("stop", "MockFile")]                      # no reason recorded at all
            self.assertEqual(self.cell("stop", "MockFile")[0], "fail")
        finally:
            matrix.OVERRIDES.clear()
            matrix.OVERRIDES.update(old)

    def test_diff_is_checked_in_order_and_whole(self):
        # final review, finding 6: the diff check compared sorted lines and only the hunk's start: a diff with its
        # lines shuffled, or a hunk with wrong lines, passed
        self.assertEqual(self.cell("diff", "MockFile")[0], "free")
        for name, spoil in (("shuffled", lambda v: dict(v, lines=list(reversed(v["lines"])))),
                            ("hunk lines", lambda v: dict(v, hunks=[dict(v["hunks"][0], lines=v["hunks"][0]["lines"][:1])])),
                            ("hunk lengths", lambda v: dict(v, hunks=[dict(v["hunks"][0], b_len=99)]))):
            class Spoilt(matrix.Cx):
                def run(self, src, spoil=spoil):
                    v = super().run(src)
                    return spoil(v) if src.startswith("cu.diff(") else v
            smp = self.smp["MockFile"]
            cx = Spoilt(self.s, self.fx, "MockFile", smp, matrix.caps_of(self.s, smp["r"]), ["MockFile", "KvKey"])
            self.assertEqual(matrix.classify(cx, "diff")[0], "fail", name)

    def test_degraded_hash_is_checked(self):
        self.assertEqual(self.cell("hash", "KvKey")[0], "degraded")
        self.assertEqual(self.cell("hash", "MockFile")[0], "free")


class Write(unittest.TestCase):
    def test_write_between_markers(self):
        import tempfile
        old = matrix.FINDINGS
        with tempfile.TemporaryDirectory() as d:
            matrix.FINDINGS = os.path.join(d, "F.md")
            try:
                with open(matrix.FINDINGS, "w") as f:
                    f.write(f"# x\n\nbefore\n\n{matrix.START}\nold\n{matrix.END}\n\nafter\n")
                matrix.write("new table")
                with open(matrix.FINDINGS) as f:
                    text = f.read()
            finally:
                matrix.FINDINGS = old
        self.assertIn(f"{matrix.START}\nnew table\n{matrix.END}", text)
        self.assertIn("before", text)
        self.assertIn("after", text)
        self.assertNotIn("old", text)


@unittest.skipUnless(built(), "no provider binary built (cargo build --manifest-path coreutils/Cargo.toml)")
class RealMatrix(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.types, cls.cells, cls.skipped, cls.cross = matrix.compute(bin_dir=BIN)

    def test_no_cell_fails(self):
        bad = {k: v for k, v in self.cells.items() if v[0] in ("fail", "gap", "-")}
        self.assertEqual(bad, {})

    def test_not_resources_are_left_out(self):
        self.assertNotIn("Address", [t for _, t in self.types])

    def test_scenarios_across_providers(self):
        bad = [x for x in self.cross if x[1] not in ("free", "conversion", "glue", "-")]
        self.assertEqual(bad, [])

    def test_content_consumers_where_there_is_content(self):
        for _, t in self.types:
            if self.cells[("cat", t)][0] == "free":
                for c in ("head", "tail", "wc", "grep", "cp from", "diff"):
                    self.assertEqual(self.cells[(c, t)][0], "free", (c, t, self.cells[(c, t)]))
                self.assertIn(self.cells[("hash", t)][0], ("free", "degraded"))

    def test_the_auditors_cells(self):
        # each was "free" by a check that couldn't fail (review round 2, findings/consumers.md)
        c = self.cells
        self.assertEqual(c[("du", "Process")][0], "n/a")
        self.assertEqual(c[("du", "Url")][0], "free*")
        self.assertEqual(c[("tree", "Process")][0], "free")              # descends: a process is a container
        self.assertEqual(c[("hash", "Member")][0], "degraded")
        self.assertEqual(c[("cp to", "Member")][0], "missing")
        self.assertEqual(c[("cp to", "Exec")][0], "free*")
        self.assertEqual(c[("search", "Entry")][0], "free")
        self.assertEqual(c[("rm", "Url")][0], "missing")
        self.assertEqual(c[("rm", "Exec")][0], "free")                   # rm -r: its outputs are Removable


if __name__ == "__main__":
    unittest.main()
