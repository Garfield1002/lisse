"""The consumer x resource-type matrix (matrix.py): on the mock providers alone (deterministic), and on the real
provider binaries when they are built (cargo build --manifest-path coreutils/Cargo.toml), where every cell must be
free, glue or n/a (a `fail` or `gap` is a regression, or a finding to write up).
"""

import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
CU = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, CU)

import matrix  # noqa: E402

NOBIN = os.path.join(HERE, "no-such-dir")
BIN = os.path.join(CU, "target", "debug")


def built():
    return [n for n in ("fs", "proc", "env", "http", "archive", "git") if os.access(os.path.join(BIN, "cu-" + n), os.X_OK)]


class MockMatrix(unittest.TestCase):
    def test_mock_cells(self):
        types, cells, skipped, cross = matrix.compute(mock=True, bin_dir=NOBIN)
        self.assertEqual([t for _, t in types], ["KvKey", "MockFile"])
        for c in matrix.CONSUMERS:
            if c not in ("stop", "rm", "search"):
                self.assertEqual(cells[(c, "MockFile")][0], "free", (c, cells[(c, "MockFile")]))
        self.assertEqual(cells[("stop", "MockFile")][0], "n/a")
        self.assertEqual(cells[("ls", "KvKey")][0], "missing")         # no Listable: the provider's choice
        self.assertEqual(cells[("cat", "KvKey")][0], "free")
        text = matrix.table(types, cells, skipped, cross)
        self.assertIn("| cat | free | free |", text)

    def test_expected_content_is_checked(self):
        self.assertIsNone(matrix.check_expected("head", ["alpha", "beta"], matrix.A_TXT))
        self.assertTrue(matrix.check_expected("head", ["alpha"], matrix.A_TXT))
        self.assertTrue(matrix.check_expected("hash", {"algorithm": "adler32", "digest": "0"}, matrix.A_TXT))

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
        bad = {k: v for k, v in self.cells.items() if v[0] in ("fail", "gap")}
        self.assertEqual(bad, {})

    def test_scenarios_across_providers(self):
        bad = [x for x in self.cross if x[1] not in ("free", "glue", "-")]
        self.assertEqual(bad, [])

    def test_content_consumers_free_where_there_is_content(self):
        for _, t in self.types:
            if self.cells[("cat", t)][0] == "free":
                for c in ("head", "tail", "wc", "grep", "hash", "cp from", "diff"):
                    self.assertEqual(self.cells[(c, t)][0], "free", (c, t, self.cells[(c, t)]))


if __name__ == "__main__":
    unittest.main()
