"""The README's first program runs against the provider it names (the tour's notes app), sent as a JSON envelope
the way its Python snippet shows."""

import json
import os
import unittest

import lisse
from examples.tour import demo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Readme(unittest.TestCase):
    def program(self):
        with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as f:
            return f.read().split("```lisse\n", 1)[1].split("```", 1)[0]

    def test_program_runs_against_the_tour_app(self):
        rt, clients = demo.runtime()
        body = json.dumps({"lisse": 1, "expr": rt.parse(self.program())})      # what a client sends
        plan = rt.evaluate_program(json.loads(body))
        self.assertEqual(lisse.show(rt.execute(plan, context=clients["alice"])),
                         '[ref("Note", "q3"), ref("Note", "offsite")]')

    def test_a_reader_cannot_tag(self):
        rt, clients = demo.runtime()
        plan = rt.evaluate_program({"lisse": 1, "expr": rt.parse(self.program())})
        with self.assertRaises(lisse.Fault) as cm:
            rt.execute(plan, context=clients["reader"])
        self.assertEqual(cm.exception.code, "denied")


if __name__ == "__main__":
    unittest.main()
