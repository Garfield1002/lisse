"""Lisse UX (spec/ux.md): the ux module, availability, and the reference frontends (lisse/ux.py) on the notes
example. The cross-language comparison is tests/test_js_extension.py's ux_experience scenario."""
import io
import os
import sys
import unittest

import lisse
from lisse import ux
from lisse.values import Tagged

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NOTES = os.path.join(ROOT, "examples", "notes")
sys.path[:0] = [NOTES]
import notes            # noqa: E402
import app              # noqa: E402


def world(policy, approve=None):
    log = []
    rt = lisse.Runtime()
    rt.register(notes.provider(notes.sample(), log))
    return rt, rt.create_context("alice", policy, approve=approve), log


POLICY = '''r => if r.action == "notes.read" then auth.allow
  else if r.action == "notes.tag" then (if r.args.tag == "secret" then auth.deny else auth.ask)
  else auth.deny'''


class Availability(unittest.TestCase):
    def av(self, src, policy=POLICY, sudo=False):
        rt, ctx, log = world(policy, approve=lambda r: True)
        m = rt.run(f"ux.availability(ux.action({{title: 'A', effect: {src}}}))")
        if sudo:
            m = rt.run("extension.sudo(m)", {"m": m})
        r = rt.execute(m, context=ctx)
        self.assertEqual(log, [], "availability never runs the operation")
        return r.tag

    def test_decisions(self):
        self.assertEqual(self.av('notes.read @ {of: ref("Note", "pizza")}'), "allowed")
        self.assertEqual(self.av('notes.tag @ {of: ref("Note", "pizza"), tag: "x"}'), "ask")
        self.assertEqual(self.av('notes.tag @ {of: ref("Note", "pizza"), tag: "x"}', sudo=True), "allowed")
        self.assertEqual(self.av('notes.tag @ {of: ref("Note", "pizza"), tag: "secret"}'), "denied")
        self.assertEqual(self.av('notes.delete @ {of: ref("Note", "pizza")}'), "denied")

    def test_unknown(self):
        self.assertEqual(self.av("notes.read"), "unknown")                     # the target is an input
        self.assertEqual(self.av('x => notes.read({of: ref("Note", x)})'), "unknown")     # a Lisse function
        # an input the policy reads isn't given yet: its failure (a deny) says nothing
        self.assertEqual(self.av('notes.tag @ {of: ref("Note", "pizza")}',
                                 policy='r => if r.args.tag == "a" then auth.allow else auth.deny'), "unknown")
        # any deny, while an input is still to be given: the deny may come from that input's absence
        self.assertEqual(self.av('notes.tag @ {of: ref("Note", "pizza")}', policy="auth.deny_all"), "unknown")

    def test_unknown_reference_reads_as_denied(self):
        rt, ctx, log = world("auth.allow_all")
        rt2 = lisse.Runtime()
        p = lisse.Provider("org.example.things", namespace="things")

        def canon(i):
            if i != "ok":
                raise ValueError("no")
            return i
        p.resource_type("Thing", canonicalize=canon)

        @p.effect(input="{of: Ref<Thing>}", output="Null", authorization={"action": "t.read", "target": "of"})
        def read(ctx, of):
            raise AssertionError("never run")
        rt2.register(p)
        c2 = rt2.create_context("a", "auth.allow_all")
        for ident, want in (("ok", "allowed"), ("bad", "denied")):
            m = rt2.run(f'ux.availability(ux.action({{title: "A", effect: things.read @ {{of: ref("Thing", "{ident}")}}}}))')
            self.assertEqual(rt2.execute(m, context=c2).tag, want)


class Module(unittest.TestCase):
    def setUp(self):
        self.rt, self.ctx, self.log = world("auth.allow_all")

    def run_(self, src, **values):
        return self.rt.execute(self.rt.run(src, values), context=self.ctx)

    def test_building_performs_nothing(self):
        self.rt.run("ux.collection({title: 'C', items: notes.search({query: ''}), item: n => ux.group({title: n.title, "
                    "children: [ux.action({title: 'D', effect: notes.delete @ {of: n.ref}})]})})")
        self.assertEqual(self.log, [])

    def test_inputs_follow_signatures(self):
        ins = self.rt.run('ux.inputs(ux.action({title: "T", effect: notes.tag @ {of: ref("Note", "a")}, '
                          'inputs: {tag: {title: "Tag", default: "x"}}}))')
        self.assertEqual([(i["name"], i["type_name"], i["required"], i["title"]) for i in ins],
                         [("tag", "Str", False, "Tag")])
        dep = self.rt.run('ux.inputs(ux.action({title: "T", effect: (n: Int, xs: refine(List, l => len(l) == n)) => '
                          'Extension.pure(xs)}))')
        self.assertEqual([i["type_name"] for i in dep], ["Int", "Any"])

    def test_constructor_checks(self):
        for src, code in (('ux.group({title: 1, children: []})', "contract"),
                          ('ux.information({title: "a", value: 1, colour: "red"})', "contract"),
                          ('ux.action({title: "a", effect: 1})', "contract"),
                          ('ux.group({title: "a", children: [1]})', "contract"),
                          ('ux.kind({title: "a"})', "type")):
            with self.subTest(src=src):
                with self.assertRaises(lisse.Fault) as cm:
                    self.rt.run(src)
                self.assertEqual(cm.exception.code, code)

    def test_view_isolates_failures(self):
        rt, ctx, _ = world('r => if r.operation == "notes.tags" then auth.deny else auth.allow')
        v = rt.execute(rt.run('ux.view(ux.group({title: "G", children: ['
                              'ux.information({title: "T", value: notes.tags({of: ref("Note", "pizza")})}),'
                              'ux.information({title: "R", value: notes.read({of: ref("Note", "pizza")})})]}))'),
                       context=ctx)
        a, b = v["children"].value
        self.assertEqual((a["value"].tag, a["value"].value["code"]), ("err", "denied"))
        self.assertEqual(b["value"].tag, "ok")

    def test_encodes(self):
        e = self.rt.run("experience_like", {"experience_like": self.rt.run(
            'ux.group({title: "G", children: [ux.action({title: "T", effect: notes.tag @ {of: ref("Note", "pizza")}})]})')})
        back = self.rt.decode(self.rt.encode(e))
        self.run_('Extension.flat_map(ux.locate(e, ["t"]), a => ux.perform(a, {tag: "z"}))', e=back)
        self.assertIn("notes.tag pizza z", self.log)


class Frontends(unittest.TestCase):
    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        old = sys.stderr
        sys.stderr = err
        try:
            code = app.main(list(argv), out=out)
        finally:
            sys.stderr = old
        return code, out.getvalue(), err.getvalue()

    def test_cli(self):
        code, out, _ = self.cli("all", "pizza")
        self.assertEqual(code, 0)
        self.assertIn("Text: Flour, water, salt, yeast.", out)
        self.assertIn("> Delete (needs approval) (confirm)", out)
        self.assertEqual(self.cli("all", "pizza", "tag", "--tag", "recipes")[0], 0)
        self.assertEqual(self.cli("search", "budget")[1], "Team offsite\nQ3 budget\n")
        code, _, err = self.cli("all", "pizza", "delete")
        self.assertEqual((code, "add --yes" in err), (2, True))
        self.assertEqual(self.cli("all", "pizza", "delete", "--yes")[0], 0)
        code, _, err = self.cli("--as", "client", "all", "pizza", "delete", "--yes")
        self.assertEqual((code, "denied" in err), (1, True))
        self.assertEqual(self.cli("all", "pizza", "tag")[0], 2)
        self.assertEqual(self.cli("all", "pizza", "tag", "--nope", "1")[0], 2)
        self.assertEqual(self.cli("nope")[0], 1)
        self.assertEqual(self.cli("all", "--depth", "0")[1], "All notes …\n")
        self.assertIn('"$tag": "ok"', self.cli("all", "pizza", "--json")[1])

    def test_interactive(self):
        answers = iter(["1", "2", "3", "2", "4", "y", "y", "..", "q"])
        out = io.StringIO()
        app.main([], input=lambda prompt="": next(answers), out=out)
        text = out.getvalue()
        self.assertIn("Pizza dough  (all/pizza)", text)
        self.assertIn("2. recipes", text)
        self.assertEqual(text.count("  done"), 2)
        self.assertIn("All notes (2)", text)            # deleted, and read again

    def test_interactive_refusal_of_approval(self):
        answers = iter(["1", "2", "4", "y", "n", "q"])
        out = io.StringIO()
        app.main([], input=lambda prompt="": next(answers), out=out)
        self.assertIn("! denied", out.getvalue())


class Customizing(unittest.TestCase):
    def test_override_remove_insert(self):
        rt, _, _ = world("auth.allow_all")
        e = rt.run(
            'ux.group({title: "G", children: [ux.group({title: "Sub", children: [ux.information({title: "X", value: 1})]})]})')
        e2 = rt.run('ux.insert(ux.override(e, ["sub", "x"], {title: "Y"}), ["sub"], ux.information({title: "Z", value: 2}), 0)',
                    {"e": e})
        sub = rt.run("ux.body(ux.body(e).children[0])", {"e": e2})
        self.assertEqual([rt.run("ux.body(c).title", {"c": c}) for c in sub["children"]], ["Z", "Y"])
        self.assertEqual(rt.run('len(ux.body(ux.body(ux.remove(e, ["sub", "x"])).children[0]).children)', {"e": e}), 0)
        for src in ('ux.override(e, ["nope"], {})', 'ux.remove(e, [])', 'ux.override(e, ["sub"], {colour: 1})'):
            with self.subTest(src=src):
                with self.assertRaises(lisse.Fault):
                    rt.run(src, {"e": e})


class Review(unittest.TestCase):
    """Regressions from the adversarial review: reads, elevation scope, keys, inputs-time availability, checks."""

    ACT = 'r => if r.action == "notes.delete" || r.action == "notes.tag" then auth.ask else auth.allow'

    def cli(self, rt, ctx, e, *argv):
        out, err = io.StringIO(), io.StringIO()
        return ux.cli(rt, ctx, e, list(argv), out=out, err=err), out.getvalue(), err.getvalue()

    def test_reads_are_read_only(self):
        rt, ctx, log = world("auth.allow_all")
        v = rt.execute(rt.run('ux.view(ux.group({title: "G", children: ['
                              'ux.information({title: "Harmless", value: notes.delete({of: ref("Note", "pizza")})}),'
                              'ux.information({title: "Text", value: notes.tags({of: ref("Note", "pizza")})})]}))'),
                       context=ctx)
        bad, good = v["children"].value
        self.assertEqual((bad["value"].tag, bad["value"].value["code"]), ("err", "denied"))
        self.assertEqual(good["value"].tag, "ok")
        self.assertNotIn("notes.delete pizza", log)
        requests = []
        ctx2 = rt.create_context("bob", lambda r: (requests.append(r), Tagged("allow"))[1])
        rt.execute(rt.run('notes.tags({of: ref("Note", "pizza")})'), context=ctx2)
        self.assertEqual(requests[-1]["readonly"], True)

    def test_elevation_covers_only_the_action(self):
        asked = []
        rt, ctx, log = world(self.ACT, approve=lambda r: (asked.append(r), True)[1])
        e = rt.run('ux.collection({title: "C", key: x => x,'
                   ' items: Extension.map(attempt(notes.tag({of: ref("Note", "pizza"), tag: "pwned"})), _ => ["a"]),'
                   ' item: x => ux.group({title: x, children: [ux.action({title: "Go",'
                   ' effect: notes.delete @ {of: ref("Note", "q3-budget")}})]})})')
        self.assertEqual(self.cli(rt, ctx, e, "a", "go")[0], 0)
        self.assertEqual(log, ["notes.delete q3-budget"])         # the collection's tag never ran, elevated or not
        effects = asked[0]["effects"]                               # the hook sees exactly what it approves
        self.assertEqual(([(k["cmd"], k["args"]["of"].ref) for k in effects["known"]], effects["dynamic"]),
                         ([("notes.delete", "q3-budget")], False))

    def test_position_keys_refused_under_actions(self):
        rt, ctx, _ = world("auth.allow_all")
        with self.assertRaises(lisse.Fault) as cm:
            rt.execute(rt.run('ux.items(ux.collection({title: "C", items: notes.search({query: ""}), item: n => '
                              'ux.group({title: n.title, children: [ux.action({title: "D", effect: notes.delete @ {of: n.ref}})]})}))'),
                       context=ctx)
        self.assertEqual(cm.exception.code, "ux")
        its = rt.execute(rt.run('ux.items(ux.collection({title: "C", items: notes.search({query: ""})}))'), context=ctx)
        self.assertEqual([i["key"] for i in its], ["0", "1", "2"])          # read-only items keep positions

    def test_unknown_is_judged_with_inputs(self):
        rt, ctx, log = world(self.ACT, approve=lambda r: True)
        e = rt.run('ux.group({title: "G", children: [ux.action({title: "Del", effect: notes.delete}),'
                   ' ux.action({title: "Del2", effect: (x: Str) => notes.delete({of: ref("Note", x)})})]})')
        av = rt.execute(rt.run('ux.availability(ux.body(e).children[0], {of: ref("Note", "pizza")})', {"e": e}),
                        context=ctx)
        self.assertEqual(av.tag, "ask")
        self.assertEqual(self.cli(rt, ctx, e, "del", "--of", "pizza")[0], 0)
        self.assertEqual(self.cli(rt, ctx, e, "del2", "q3-budget")[0], 0)
        self.assertEqual(log, ["notes.delete pizza", "notes.delete q3-budget"])

    def test_availability_is_audited_as_hypothetical(self):
        rt, ctx, _ = world(self.ACT)
        audits = []
        rt.audit = audits.append
        rt.execute(rt.run('ux.availability(ux.action({title: "A", effect: notes.delete @ {of: ref("Note", "pizza")}}))'),
                   context=ctx)
        self.assertEqual([a["hypothetical"] for a in audits], [True])

    def test_cli_reads_each_collection_once(self):
        rt, ctx, log = world("auth.allow_all")
        e = rt.run('ux.collection({title: "C", items: notes.search({query: ""}), key: n => n.ref.ref, item: n => '
                   'ux.group({title: n.title, children: [ux.action({title: "Tag", effect: notes.tag @ {of: n.ref}})]})})')
        self.assertEqual(self.cli(rt, ctx, e, "pizza", "tag", "--tag", "x")[0], 0)
        self.assertEqual(log, ["notes.search ''", "notes.tag pizza x"])

    def test_confirmation_names_the_item(self):
        prompts, answers = [], iter(["1", "2", "4", "y", "y", "q"])
        def answer(prompt=""):
            prompts.append(prompt)
            return next(answers)
        app.main([], input=answer, out=io.StringIO())
        self.assertIn("  Delete (Pizza dough): are you sure? [y/N] ", prompts)

    def test_checks(self):
        rt, _, _ = world("auth.allow_all")
        e = rt.run('ux.group({title: "G", children: [ux.information({title: "A", value: 1}), '
                   'ux.information({title: "B", value: 2})]})')
        for src, code in (('ux.override(e, ["b"], {id: "a"})', "ux"),
                          ('ux.action({title: "T", effect: notes.tag @ {of: ref("Note", "a")}, inputs: {tga: {}}})', "contract"),
                          ('ux.information({title: "  ", value: 1})', "contract"),
                          ('ux.insert(e, [], ux.information({title: "Z", value: 0}), -1)', "ux"),
                          ('ux.insert(e, [], ux.information({title: "Z", value: 0}), 3)', "ux")):
            with self.subTest(src=src):
                with self.assertRaises(lisse.Fault) as cm:
                    rt.run(src, {"e": e})
                self.assertEqual(cm.exception.code, code)

    def test_parsing(self):
        rt, ctx, _ = world("auth.allow_all")
        fe = ux.Frontend(rt, ctx, None)
        with self.assertRaises(ux.UsageError):
            fe.parse_input({"name": "n", "type_name": "Int"}, "1.0")
        self.assertEqual(fe.parse_input({"name": "n", "type_name": "Num"}, "2.0"), 2)
        self.assertEqual(fe.parse_input({"name": "x", "type_name": "Any"}, "pizza"), "pizza")
        self.assertEqual(fe.parse_input({"name": "x", "type_name": "Any"}, "[1, 2]"), [1, 2])
        self.assertTrue(ux.parse_args(["a", "--yes"]).yes)
        self.assertFalse(ux.parse_args(["a", "--tag", "--yes"]).yes)        # a value, not the flag


if __name__ == "__main__":
    unittest.main()
