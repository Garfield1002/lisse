"""The independent demonstration runs and shows what it claims (examples/demo/run.py)."""
import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@unittest.skipIf(os.environ.get("GROVY_FAST"), "slow: builds and runs provider processes")
class Demo(unittest.TestCase):
    def test_demo(self):
        r = subprocess.run([sys.executable, os.path.join(ROOT, "examples", "demo", "run.py")], capture_output=True,
                           text=True, timeout=600)
        self.assertEqual(r.returncode, 0, r.stderr[-3000:])
        out = r.stdout
        self.assertNotIn("mail.personal", out)                  # never runs, elevated or not
        self.assertNotIn("/home/diary.md\n", out.replace("../home/diary.md", ""))
        self.assertIn("fault denied: files.read is denied", out)
        self.assertIn("needs approved elevation", out)
        self.assertIn("files: write /shared/copy.md", out)
        self.assertEqual(out.count("mail.work: search"), 2)      # only in the two elevated runs


if __name__ == "__main__":
    unittest.main()
