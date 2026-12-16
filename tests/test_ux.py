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
        # a policy failing on anything else while an input is still to be given: unknown too
        self.assertEqual(self.av('notes.tag @ {of: ref("Note", "pizza")}', policy='r => r.args.nope'), "unknown")
        self.assertEqual(self.av('notes.tag @ {of: ref("Note", "pizza")}', policy='r => 3'), "unknown")

    def test_explicit_deny_with_inputs_pending(self):
        # U8: a policy that answers deny on what is known refused, whatever is still to be given
        self.assertEqual(self.av('notes.tag @ {of: ref("Note", "pizza")}', policy="auth.deny_all"), "denied")
        self.assertEqual(self.av('notes.tag @ {of: ref("Note", "pizza")}',
                                 policy='r => if r.action == "notes.tag" then auth.deny else auth.allow'), "denied")
        # without inputs pending, a failing policy still denies (fail closed)
        self.assertEqual(self.av('notes.read @ {of: ref("Note", "pizza")}', policy='r => r.args.nope'), "denied")

    def test_explicit_deny_audited_once(self):
        rt, ctx, _ = world('r => r.args.tag')
        audits = []
        rt.audit = audits.append
        rt.execute(rt.run('ux.availability(ux.action({title: "A", effect: notes.tag @ {of: ref("Note", "pizza")}}))'),
                   context=ctx)
        self.assertEqual([(a["decision"], a["hypothetical"]) for a in audits], [("deny", True)])


class Requires(unittest.TestCase):
    """U7: an action whose effect can't be judged ahead says what it requires."""
    FN = '(t: Str) => notes.tag({of: ref("Note", "pizza"), tag: t})'

    def av(self, requires, effect=FN, policy=POLICY, values=None):
        rt, ctx, log = world(policy)
        src = f"ux.availability(ux.action({{title: 'A', effect: {effect}, requires: {requires}}})"
        src += f", {values})" if values else ")"
        r = rt.execute(rt.run(src), context=ctx)
        self.assertEqual(log, [], "availability never runs anything")
        return r.tag

    def test_judged_in_place_of_a_function(self):
        self.assertEqual(self.av('notes.read @ {of: ref("Note", "pizza")}'), "allowed")
        self.assertEqual(self.av('notes.tag @ {of: ref("Note", "pizza"), tag: "x"}'), "ask")
        self.assertEqual(self.av('notes.delete @ {of: ref("Note", "pizza")}'), "denied")
        self.assertEqual(self.av('notes.tag @ {of: ref("Note", "pizza"), tag: "secret"}'), "denied")

    def test_a_list_takes_the_strictest(self):
        r, t, d = ('notes.read @ {of: ref("Note", "pizza")}', 'notes.tag @ {of: ref("Note", "pizza"), tag: "x"}',
                   'notes.delete @ {of: ref("Note", "pizza")}')
        self.assertEqual(self.av(f"[{r}, {t}]"), "ask")
        self.assertEqual(self.av(f"[{t}, {d}, {r}]"), "denied")
        self.assertEqual(self.av(f"[{r}]"), "allowed")
        self.assertEqual(self.av("[]"), "allowed")
        self.assertEqual(self.av(f"[{r}, notes.read]"), "unknown")         # a requirement whose target is unbound

    def test_a_judgeable_effect_wins(self):
        self.assertEqual(self.av('notes.delete @ {of: ref("Note", "pizza")}',
                                 effect='notes.read @ {of: ref("Note", "pizza")}'), "allowed")
        # judged with values: the known invocation decides, requires isn't consulted
        self.assertEqual(self.av('notes.read @ {of: ref("Note", "pizza")}', values='{t: "secret"}'), "denied")

    def test_with_values_when_still_unknown(self):
        # the plan reads first, then tags: the tag is known only once it runs
        effect = ('(t: Str) => Extension.flat_map(notes.tags({of: ref("Note", "pizza")}), '
                  '_ => notes.tag({of: ref("Note", "pizza"), tag: t}))')
        self.assertEqual(self.av('notes.tag @ {of: ref("Note", "pizza"), tag: "x"}', effect=effect,
                                 values='{t: "y"}'), "ask")
        self.assertEqual(self.av('[]', effect=effect, values='{t: "y"}'), "allowed")

    def test_contract(self):
        rt, ctx, _ = world("auth.allow_all")
        for bad in ('5', '"notes.read"', '[x => x]', '[notes.read @ {of: ref("Note", "pizza")}, 1]'):
            with self.assertRaises(lisse.Fault) as cm:
                rt.execute(rt.run(f"ux.action({{title: 'A', effect: {self.FN}, requires: {bad}}})"), context=ctx)
            self.assertEqual(cm.exception.code, "contract", bad)

    def test_view_and_frontend_elevate(self):
        asked = []
        rt, ctx, log = world(POLICY, approve=lambda r: (asked.append(r), True)[1])
        e = rt.run('ux.group({title: "G", children: [ux.action({title: "Tag", effect: ' + self.FN +
                   ', requires: notes.tag @ {of: ref("Note", "pizza"), tag: "x"}}),'
                   ' ux.action({title: "Plain", effect: ' + self.FN + '})]})')
        v = rt.execute(rt.run("ux.view(e)", {"e": e}), context=ctx)
        self.assertEqual([c["availability"].tag for c in v["children"].value], ["ask", "unknown"])
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(ux.cli(rt, ctx, e, ["tag", "work"], out=out, err=err), 0, err.getvalue())
        self.assertEqual(len(asked), 1)
        self.assertIn("notes.tag pizza work", " ".join(log))

    def test_inputs_that_reveal_a_refusal_win(self):
        # the view says ask (requires); with its inputs the invocation is known and refused: denied, nothing asked
        rt, ctx, log = world(POLICY, approve=lambda r: True)
        a = rt.run('ux.action({title: "Tag", effect: (t: Str) => notes.tag({of: ref("Note", "pizza"), tag: t}), '
                   'requires: notes.tag @ {of: ref("Note", "pizza"), tag: "x"}})')
        fe = ux.Frontend(rt, ctx, a)
        view = fe.view(a, [])
        self.assertEqual(view["availability"].tag, "ask")
        self.assertEqual(fe.elevation(a, view, {"t": "secret"}), "denied")
        self.assertEqual(fe.elevation(a, view, {"t": "fine"}), "ask")
        self.assertEqual(log, [])

    def test_guest_sees_disabled(self):
        guest = 'r => if r.action == "notes.read" then auth.allow else auth.deny'
        self.assertEqual(self.av('notes.tag @ {of: ref("Note", "pizza"), tag: "x"}', policy=guest), "denied")
        # without requires the same action reads unknown (U7's gap)
        rt, ctx, _ = world(guest)
        self.assertEqual(rt.execute(rt.run(f"ux.availability(ux.action({{title: 'A', effect: {self.FN}}}))"),
                                    context=ctx).tag, "unknown")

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


def typed_world(policy="auth.allow_all", node=None):
    """The notes world with an experience for Note (std.ux:Experience) registered as a composite."""
    rt, ctx, log = world(policy)
    q = lisse.Provider("org.example.noteux", namespace="noteux")
    q.composites = {"node": node or ('a => Extension.map(notes.read({of: a.of}), n => ux.group({id: a.of.ref, '
                                     'title: "Note: " + n.title, children: [ux.information({title: "Text", value: n.text}), '
                                     'ux.action({title: "Delete", effect: notes.delete @ {of: a.of}})]}))')}
    q.implements("notes:Note", "std.ux:Experience", {"node": "node"})
    rt.register(q)
    return rt, ctx, log


class ForType(unittest.TestCase):
    """ux.for: a resource's node from its type's std.ux:Experience; collections whose items are Extensions."""
    COLL = ('ux.collection({title: "C", items: map(["pizza", "q3-budget"], x => ref("Note", x)), key: r => r.ref, '
            'item: r => ux.for(r, r => ux.information({title: "plain " + r.ref, value: 0}))})')

    def x(self, rt, ctx, src, **v):
        return rt.execute(rt.run(src, v), context=ctx)

    def test_registered_node(self):
        rt, ctx, log = typed_world()
        n = self.x(rt, ctx, 'ux.for(ref("Note", "pizza"))')
        self.assertEqual(ux_title(n), "Note: Pizza dough")
        self.assertEqual(log, ["notes.read pizza"])

    def test_fallback_and_no_fallback(self):
        rt, ctx, _ = world("auth.allow_all")
        n = self.x(rt, ctx, 'ux.for(ref("Note", "pizza"), r => ux.information({title: "plain", value: r.ref}))')
        self.assertEqual(ux_title(n), "plain")
        n = self.x(rt, ctx, 'ux.for(ref("Note", "pizza"), r => Extension.pure(ux.information({title: "later", value: 1})))')
        self.assertEqual(ux_title(n), "later")
        with self.assertRaises(lisse.Fault) as cm:
            self.x(rt, ctx, 'ux.for(ref("Note", "pizza"))')
        self.assertEqual(cm.exception.code, "no_implementation")

    def test_failing_node_is_not_the_fallback(self):
        rt, ctx, _ = typed_world()
        with self.assertRaises(lisse.Fault) as cm:
            self.x(rt, ctx, 'ux.for(ref("Note", "gone"), r => ux.information({title: "plain", value: 0}))')
        self.assertEqual(cm.exception.code, "not_found")

    def test_not_a_node(self):
        rt, ctx, _ = typed_world(node="a => Extension.pure(42)")
        with self.assertRaises(lisse.Fault) as cm:
            self.x(rt, ctx, 'ux.for(ref("Note", "pizza"))')
        self.assertIn(cm.exception.code, ("type", "contract"))

    def test_collection_items_view_locate_page(self):
        rt, ctx, _ = typed_world()
        its = self.x(rt, ctx, f'Extension.map(ux.items({self.COLL}), xs => map(xs, i => [i.key, ux.body(i.node).title]))')
        self.assertEqual(its, [["pizza", "Note: Pizza dough"], ["q3-budget", "Note: Q3 budget"]])
        v = ux.plain(self.x(rt, ctx, f"ux.view({self.COLL}, 3)"))
        item = v["items"]["value"]["value"][0]["view"]
        self.assertEqual([c["id"] for c in item["children"]["value"]], ["text", "delete"])
        self.assertEqual(item["children"]["value"][1]["availability"], {"$tag": "allowed"})
        n = self.x(rt, ctx, f'ux.locate({self.COLL}, ["pizza", "text"])')
        self.assertEqual(ux_title(n), "Text")
        pg = self.x(rt, ctx, f'ux.page({self.COLL}, {{sort: {{by: "text", descending: true}}, columns: ["text"], limit: 1}})')
        self.assertEqual((pg["total"], [i["key"] for i in pg["items"]]), (2, ["pizza"]))

    def test_without_experience_items_fall_back(self):
        rt, ctx, _ = world("auth.allow_all")
        its = self.x(rt, ctx, f'Extension.map(ux.items({self.COLL}), xs => map(xs, i => ux.body(i.node).title))')
        self.assertEqual(its, ["plain pizza", "plain q3-budget"])

    def test_item_extensions_read_only(self):
        rt, ctx, log = world("auth.allow_all")
        v = ux.plain(self.x(rt, ctx, 'ux.view(ux.collection({title: "C", items: ["pizza"], key: x => x, item: x => '
                                     'Extension.map(notes.delete({of: ref("Note", x)}), _ => ux.information({title: "X", value: 1}))}))'))
        self.assertEqual(v["items"]["value"]["value"]["code"], "denied")
        self.assertEqual(log, [])

    def test_item_extension_keys_rule(self):
        rt, ctx, _ = typed_world()
        with self.assertRaises(lisse.Fault) as cm:          # an Extension giving a node with an action needs a key
            self.x(rt, ctx, 'ux.items(ux.collection({title: "C", items: [ref("Note", "pizza")], item: r => ux.for(r)}))')
        self.assertEqual(cm.exception.code, "ux")

    def test_frontend_acts_on_a_typed_item(self):
        rt, ctx, log = typed_world('r => if r.action == "notes.delete" then auth.ask else auth.allow')
        asked = []
        ctx = rt.create_context("alice", 'r => if r.action == "notes.delete" then auth.ask else auth.allow',
                                approve=lambda r: (asked.append(r), True)[1])
        e = rt.run(self.COLL)
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(ux.cli(rt, ctx, e, ["pizza", "delete"], out=out, err=err), 0, err.getvalue())
        self.assertIn("notes.delete pizza", log)
        self.assertEqual(len(asked), 1)


def ux_title(n):
    return n.value["title"]


if __name__ == "__main__":
    unittest.main()
