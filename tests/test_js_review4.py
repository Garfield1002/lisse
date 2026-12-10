"""Review 4 of the extension library (the second pass on the JavaScript port's fixes): regressions, run as the
reviewer's paired Python/JS scripts (tests/js_review4/)."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

D = os.path.join(os.path.dirname(os.path.abspath(__file__)), "js_review4")


def run(cmd):
    r = subprocess.run(cmd, cwd=D, capture_output=True, text=True, timeout=120)
    return r.stdout + r.stderr


@unittest.skipIf(shutil.which("node") is None, "node not installed")
class Review4(unittest.TestCase):
    def ast(self, name):
        out = os.path.join(tempfile.mkdtemp(), name + ".ast.json")
        subprocess.run([sys.executable, "mkast.py", name + ".json", out], cwd=D, check=True)
        return out

    def test_1_a_cancelled_task_stops_after_a_failed_wait(self):
        a = self.ast("v")
        for out in (run(["node", "v.js", a]), run([sys.executable, "v.py", a])):
            self.assertIn("cancelled", out)
            self.assertIn("writes = []", out)            # no elevated write by the cancelled task

    def test_2_copy_closes_the_sink_when_the_sources_async_close_fails(self):
        out = run([sys.executable, "p1.py"])
        self.assertIn("sink.close", out)
        self.assertNotIn("never awaited", out)

    def test_3_a_late_stream_of_a_cancelled_task_is_closed_at_once(self):
        a = self.ast("late")
        out = run(["node", "late.js", a])
        during = out.split("during:")[1].split("after:")[0]
        # the provider's promise can't be stopped (it opens late), but the reader is closed as soon as it arrives,
        # not kept until the execution ends
        self.assertIn("opened,reader.close", during)

    def test_4_an_aborted_signal_stops_the_execution_before_it_starts(self):
        a = self.ast("a")
        out = run(["node", "before.js", a])
        self.assertIn("cancelled", out)
        self.assertIn("[]", out)
        self.assertNotIn("ran despite abort", out)

    def test_5_retain_must_be_a_safe_integer(self):
        out = run(["node", "-e", "const L=require('../../js/lisse.js');for(const n of [1e300, 9007199254740994]){"
                   "try{new L.extension.RetainedLog(n);console.log('accepted')}catch(e){console.log('refused')}}"])
        self.assertEqual(out.split(), ["refused", "refused"])


if __name__ == "__main__":
    unittest.main()
