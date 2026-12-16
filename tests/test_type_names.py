"""Resource type names (spec/extension.md §5.1): two providers may declare the same short name; each type is also
named qualified by its provider's namespace (`git:Session`). Short names stay accepted where they are unique,
ambiguous ones are the fault `ambiguous`, and a provider names its own types by their short names in its
declarations and on its side of the boundary (in process and over the provider protocol)."""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import unittest

import lisse
from lisse import Fault, Provider, RefValue
from lisse.sdk import ProcessProvider

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def session_provider(ns, log):
    """A provider `ns` with its own `Session` type: canonical ids are lower case, a session's parent is a `Host`
    of the same provider, `use` reports what it was given and hands back its own short-named references."""
    p = Provider(f"t.{ns}", namespace=ns)
    p.resource_type("Session", canonicalize=lambda i: i.lower(),
                    parent=lambda i: RefValue("Host", i.split("@")[-1]) if "@" in i else None)
    p.resource_type("Host")

    @p.effect(input="{of: Ref<Session>}", output="{seen: Str, back: Ref<Session>, host: Bool}",
              authorization={"action": f"{ns}.use", "target": "of"})
    def use(ctx, of):
        log.append((ns, of.type, of.ref))
        return {"seen": of.type, "back": RefValue("Session", of.ref + "!"),
                "host": ctx.allows(f"{ns}.host", RefValue("Host", "h"))}

    @p.effect(input="{}", output="Ref<Session>", authorization={"action": f"{ns}.make"})
    def make(ctx):
        return RefValue("Session", "made")

    p.implements("Session", "t:Usable", {"use": "use"})
    return p


def two(log=None, more=()):
    rt = lisse.Runtime()
    log = [] if log is None else log
    rt.register(session_provider("git", log))
    rt.register(session_provider("ssh", log))
    for p in more:
        rt.register(p)
    return rt, log


def R(t, i):
    return ("ref", t, i)


def plain(v):
    """References as comparable tuples, at any depth."""
    if isinstance(v, RefValue):
        return ("ref", v.type, plain(v.ref))
    if isinstance(v, dict):
        return {k: plain(x) for k, x in v.items()}
    if isinstance(v, list):
        return [plain(x) for x in v]
    return v


def go(rt, src, policy="auth.allow_all"):
    return plain(rt.execute(rt.run(src), context=rt.create_context("alice", policy)))


class SameShortName(unittest.TestCase):
    def test_two_providers_declare_session(self):
        rt, log = two()
        v = go(rt, 'git.use({of: ref("git:Session", "A")})')
        self.assertEqual(v["seen"], "Session")                 # the provider sees its own short name
        self.assertEqual(v["back"], R("git:Session", "a!"))  # and its short name comes back qualified
        self.assertIs(v["host"], True)
        v = go(rt, 'ssh.use({of: ref("ssh:Session", "B")})')
        self.assertEqual(v["back"], R("ssh:Session", "b!"))
        self.assertEqual(log, [("git", "Session", "a"), ("ssh", "Session", "b")])
        self.assertEqual(go(rt, "git.make({})"), R("git:Session", "made"))

    def test_ambiguous_short_name_is_a_fault_naming_the_alternatives(self):
        rt, log = two()
        with self.assertRaises(Fault) as c:
            go(rt, 'git.use({of: ref("Session", "A")})')
        self.assertEqual(c.exception.code, "ambiguous")
        self.assertIn("git:Session", c.exception.message)
        self.assertIn("ssh:Session", c.exception.message)
        self.assertEqual(log, [])
        for src in ('resource.info("Session")', 'conforms(ref("x:Session", 1), Ref<Session>)',
                    'conforms(ref("Session", 1), Ref<git:Session>)',
                    'interfaces.resolve("t:Usable", ref("Session", "a"))'):
            with self.assertRaises(Fault, msg=src) as c:
                r = rt.run(src)
                if isinstance(r, lisse.values.Extension):
                    go(rt, src)
            self.assertEqual(c.exception.code, "ambiguous", src)

    def test_another_providers_type_is_refused(self):
        rt, log = two()
        with self.assertRaises(Fault) as c:
            go(rt, 'git.use({of: ref("ssh:Session", "a")})')
        self.assertNotEqual(c.exception.code, "ambiguous")
        self.assertEqual(log, [])

    def test_policies_see_qualified_names_of_ambiguous_types(self):
        rt, _ = two()
        seen = []

        def policy(r):
            seen.append([x.type for x in r["resources"]] + [[c.type for c in ch] for ch in r["locations"]])
            return "allow"
        go(rt, 'git.use({of: ref("git:Session", "u@h")})', policy)
        self.assertEqual(seen[0], ["git:Session", ["git:Session", "git:Host"]])
        self.assertEqual(go(rt, 'git.use({of: ref("git:Session", "a")})',
                            'r => if r.resources[0].type == "git:Session" then auth.allow else auth.deny')["seen"],
                         "Session")

    def test_types_and_info(self):
        rt, _ = two()
        self.assertIs(rt.run('conforms(ref("git:Session", "a"), Ref<git:Session>)'), True)
        self.assertIs(rt.run('conforms(ref("ssh:Session", "a"), Ref<git:Session>)'), False)
        info = rt.run('resource.info("git:Session")').value
        self.assertEqual((info["provider"], info["name"], info["qualified"]), ("t.git", "git:Session", "git:Session"))
        self.assertEqual(info["interfaces"], ["t:Usable"])
        self.assertEqual(rt.run('resource.info("nope:Session")').tag, "none")

    def test_interfaces_resolve_by_qualified_name(self):
        rt, log = two()
        v = go(rt, 'do Extension { d <- interfaces.resolve("t:Usable", ref("ssh:Session", "Q")); '
                   '<- d.use({}) }')
        self.assertEqual(v["back"], R("ssh:Session", "q!"))
        self.assertEqual(log, [("ssh", "Session", "q")])

    def test_a_third_provider_names_a_foreign_type_qualified(self):
        log = []
        x = Provider("t.x", namespace="x")

        @x.effect(input="{of: Ref<git:Session>}", output="Str", authorization={"action": "x.peek", "target": "of"})
        def peek(ctx, of):
            return of.type
        x.implements("git:Session", "t:Peekable", {"peek": "peek"})
        rt, _ = two(log, [x])
        self.assertEqual(go(rt, 'x.peek({of: ref("git:Session", "a")})'), "git:Session")
        self.assertEqual(go(rt, 'do Extension { d <- interfaces.resolve("t:Peekable", ref("git:Session", "a")); '
                                '<- d.peek({}) }'), "git:Session")

    def test_a_declaration_naming_an_ambiguous_type_is_refused_at_registration(self):
        x = Provider("t.x", namespace="x")

        @x.effect(input="{of: Ref<Session>}", output="Str", authorization={"action": "x.peek", "target": "of"})
        def peek(ctx, of):
            return of.type
        rt, _ = two()
        with self.assertRaises(ValueError) as c:
            rt.register(x)
        self.assertIn("ambiguous", str(c.exception))
        self.assertNotIn("t.x", rt.providers)
        self.assertEqual(go(rt, 'git.use({of: ref("git:Session", "a")})')["seen"], "Session")   # rolled back

        y = Provider("t.y", namespace="y")
        y.implements("Session", "t:Usable", {})
        with self.assertRaises(ValueError) as c:
            rt.register(y)
        self.assertIn("git:Session", str(c.exception))

    def test_a_second_provider_makes_a_short_name_ambiguous(self):
        rt = lisse.Runtime()
        log = []
        rt.register(session_provider("git", log))
        # unique: the short name is canonical, the qualified one spells it too
        self.assertEqual(go(rt, 'git.use({of: ref("Session", "A")})')["back"], R("Session", "a!"))
        self.assertEqual(go(rt, 'git.use({of: ref("git:Session", "A")})')["back"], R("Session", "a!"))
        seen = []
        go(rt, 'git.use({of: ref("git:Session", "A")})', lambda r: seen.append(r["resources"][0].type) or "allow")
        self.assertEqual(seen[0], "Session")
        self.assertEqual(rt.run('resource.info("git:Session")').value["name"], "Session")
        rt.register(session_provider("ssh", log))
        with self.assertRaises(Fault) as c:
            go(rt, 'git.use({of: ref("Session", "A")})')
        self.assertEqual(c.exception.code, "ambiguous")

    def test_unregister_makes_an_ambiguous_short_name_unique_again(self):
        # the names are part of the tables a registration or unregistration publishes (spec/embedding.md §6)
        rt, log = two()
        with self.assertRaises(Fault) as c:
            go(rt, 'git.use({of: ref("Session", "A")})')
        self.assertEqual(c.exception.code, "ambiguous")
        self.assertEqual(go(rt, 'git.use({of: ref("git:Session", "A")})')["back"], R("git:Session", "a!"))
        rt.unregister("t.ssh")
        self.assertEqual(go(rt, 'git.use({of: ref("Session", "A")})')["back"], R("Session", "a!"))
        self.assertEqual(go(rt, 'git.use({of: ref("git:Session", "A")})')["back"], R("Session", "a!"))
        seen = []
        go(rt, 'git.use({of: ref("git:Session", "B")})', lambda r: seen.append(r["resources"][0].type) or "allow")
        self.assertEqual(seen[0], "Session")
        self.assertEqual(rt.run('resource.info("Session")').value["name"], "Session")
        self.assertEqual(rt.run('resource.info("ssh:Session")').tag, "none")
        rt.register(session_provider("ssh", log))           # and ambiguous again with it back
        with self.assertRaises(Fault) as c:
            go(rt, 'git.use({of: ref("Session", "A")})')
        self.assertEqual(c.exception.code, "ambiguous")

    def test_short_names_must_not_contain_a_colon(self):
        p = Provider("t.z", namespace="z")
        p.resource_type("a:B")
        with self.assertRaises(ValueError):
            lisse.Runtime().register(p)

    def test_preferences_take_either_spelling(self):
        rt, _ = two()
        for ns in ("u", "v"):
            p = Provider(f"t.{ns}", namespace=ns)

            @p.effect(name="peek", input="{of: Ref<git:Session>}", output="Str",
                      authorization={"action": "peek", "target": "of"})
            def peek(ctx, of, ns=ns):
                return ns
            p.implements("git:Session", "t:Peekable", {"peek": "peek"})
            rt.register(p)
        src = 'do Extension { d <- interfaces.resolve("t:Peekable", ref("git:Session", "a")); <- d.peek({}) }'
        with self.assertRaises(Fault) as c:
            go(rt, src)
        self.assertEqual(c.exception.code, "ambiguous")
        rt.prefer("t:Peekable", "git:Session", "t.v")
        self.assertEqual(go(rt, src), "v")


PROC = r'''
import sys
sys.path.insert(0, %r)
from lisse import Provider, RefValue
from lisse.sdk import serve
ns = sys.argv[1]
p = Provider("p." + ns, namespace=ns)
p.resource_type("Session", canonicalize=lambda i: i.lower())
@p.effect(input="{of: Ref<Session>}", output="Any", authorization={"action": ns + ".use", "target": "of"})
def use(ctx, of):
    return {"seen": of.type, "back": RefValue("Session", of.ref + "!"),
            "ok": ctx.allows(ns + ".other", RefValue("Session", "x"))}
serve(p)
''' % ROOT


class OverTheProtocol(unittest.TestCase):
    def test_process_providers_keep_their_short_names(self):
        procs = [ProcessProvider([sys.executable, "-c", PROC, ns]) for ns in ("git", "ssh")]
        try:
            rt = lisse.Runtime()
            for p in procs:
                rt.register(p)
            seen = []

            def policy(r):
                seen.append(r["resources"][0].type)
                return "allow"
            ctx = rt.create_context("alice", policy)
            for run in (lambda m: plain(rt.execute(m, context=ctx)),
                        lambda m: plain(asyncio.run(rt.execute_async(m, context=ctx)))):
                v = run(rt.run('ssh.use({of: ref("ssh:Session", "A")})'))
                self.assertEqual(v, {"seen": "Session", "back": R("ssh:Session", "a!"), "ok": True})
            self.assertEqual(seen, ["ssh:Session", "ssh:Session"] * 2)
        finally:
            for p in procs:
                p.close()


# ------------------------------------------------------------------------------------------ Python and JavaScript

NODE = shutil.which("node")
SOURCES = [
    'git.use({of: ref("git:Session", "A")})',
    'git.use({of: ref("Session", "A")})',
    'git.use({of: ref("ssh:Session", "a")})',
    'ssh.use({of: ref("ssh:Session", "u@H")})',
    'git.make({})',
    'resource.info("git:Session")',
    'resource.info("Session")',
    'resource.info("Host")',
    'conforms(ref("Session", 1), Ref<git:Session>)',
    'conforms(ref("git:Session", 1), Ref<git:Session>)',
    'conforms(ref("Session", 1), Ref<Session>)',
    'do Extension { d <- interfaces.resolve("t:Usable", ref("ssh:Session", "Q")); <- d.use({}) }',
    'resource.ancestors(ref("git:Session", "u@h"))',
]


def show(v):
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    if isinstance(v, list):
        return [show(x) for x in v]
    if isinstance(v, dict):
        return {k: show(x) for k, x in v.items()}
    if isinstance(v, lisse.values.Tagged):
        return {"$tag": v.tag, "value": show(v.value)} if v.has_value else {"$tag": v.tag}
    if isinstance(v, RefValue):
        return {"$ref": [v.type, show(v.ref)]}
    return {"$other": type(v).__name__}


def outcome(f):
    try:
        return {"value": show(f())}
    except Fault as e:
        return {"fault": e.code}
    except ValueError:
        return {"error": "ValueError"}


def peeker(id, ns, input):
    x = Provider(id, namespace=ns)

    @x.effect(input=input, output="Str", authorization={"action": "peek", "target": "of"})
    def peek(ctx, of):
        return of.type
    return x


def python_observations():
    out = {}
    for which in ("two", "one"):
        log = []
        rt = lisse.Runtime()
        rt.register(session_provider("git", log))
        if which == "two":
            rt.register(session_provider("ssh", log))
        seen = []

        def policy(r):
            seen.append([x.type for x in r["resources"]])
            return "allow"
        ctx = rt.create_context("alice", policy)
        obs = []
        for src in SOURCES:
            def one():
                m = rt.run(src)
                return rt.execute(m, context=ctx) if isinstance(m, lisse.values.Extension) else m
            obs.append(outcome(one))
        obs.append(outcome(lambda: (rt.register(peeker("t.x", "x", "{of: Ref<Session>}")), "registered")[1]))
        good = peeker("t.y", "y", "{of: Ref<git:Session>}")
        good.implements("git:Session", "t:Peekable", {"peek": "peek"})
        obs.append(outcome(lambda: (rt.register(good), "registered")[1]))
        obs.append(outcome(lambda: rt.execute(rt.run('do Extension { d <- interfaces.resolve("t:Peekable", '
                                                     'ref("git:Session", "a")); <- d.peek({}) }'), context=ctx)))
        colon = Provider("t.z", namespace="z")
        colon.resource_type("a:B")
        obs.append(outcome(lambda: (rt.register(colon), "registered")[1]))
        # unregistering ssh: Session is git's alone again (unique short names are canonical)
        obs.append(outcome(lambda: (rt.unregister("t.ssh"), "unregistered")[1] if which == "two" else "unregistered"))
        obs.append(outcome(lambda: rt.execute(rt.run('git.use({of: ref("Session", "C")})'), context=ctx)))
        obs.append(outcome(lambda: rt.run('resource.info("git:Session")')))
        out[which] = {"obs": obs, "log": [list(x) for x in log], "seen": seen}
    return out


@unittest.skipIf(NODE is None, "node is not installed")
class SameInJavaScript(unittest.TestCase):
    def test_python_and_javascript_agree(self):
        py = python_observations()
        r = subprocess.run([NODE, os.path.join(ROOT, "tests", "js_type_names.js")], input=json.dumps(SOURCES),
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        js = json.loads(r.stdout)
        for which in ("two", "one"):
            for i, (a, b) in enumerate(zip(py[which]["obs"], js[which]["obs"])):
                what = SOURCES + ['register x', 'register y', 'peek', 'colon', 'unregister ssh', 'use Session', 'info']
                self.assertEqual(a, b, f"{which} #{i}: {what[i]}")
            self.assertEqual(py[which], js[which], which)
        two = py["two"]["obs"]
        self.assertEqual([o.get("fault") for o in two[:3]], [None, "ambiguous", "contract"])
        self.assertEqual(two[len(SOURCES)], {"error": "ValueError"})          # x names Ref<Session>: ambiguous
        self.assertEqual(two[-2]["value"]["back"], {"$ref": ["Session", "c!"]})      # unique again after unregister
        self.assertEqual(two[-1]["value"]["value"]["name"], "Session")
        one = py["one"]["obs"]
        self.assertEqual(one[0]["value"]["back"], {"$ref": ["Session", "a!"]})
        self.assertEqual(one[len(SOURCES)], {"value": "registered"})                 # unique: Ref<Session> is fine


if __name__ == "__main__":
    unittest.main()
