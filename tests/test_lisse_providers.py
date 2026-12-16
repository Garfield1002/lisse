"""Extensions written in Lisse offering interfaces (spec/extension.md §4.1-§4.3): composite operations as interface
implementations (the calling convention a native operation has), declared composites (input, output, readonly,
action), restrictions and grants, discovery, implements_any, LisseProvider, and composites declared by a process
provider (docs/PROTOCOL.md "Composites"). JavaScript runs the same scenarios: tests/js_lisse_providers.js."""

import json
import os
import shutil
import subprocess
import sys
import unittest

import lisse
from lisse import Provider, LisseProvider, RefValue
from lisse.values import Fault
from lisse.plans import to_host
from lisse.sdk import ProcessProvider

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

TEXTS = {"1": "pizza recipe", "2": "train times"}


def docs_provider(writes=None):
    a = Provider("t.a", namespace="a")
    a.resource_type("Doc")
    a.resource_type("Folder", interfaces=["std.fs:Listable"])

    @a.effect(input="{of: Ref<Doc>}", output="Str", authorization={"action": "doc.read", "target": "of"},
              readonly=True)
    def get(ctx, of):
        return TEXTS[of.ref]

    @a.effect(input="{of: Ref<Doc>, text: Str}", output="Null", authorization={"action": "doc.write", "target": "of"})
    def put(ctx, of, text):
        if writes is not None:
            writes.append((of.ref, text))
        return None

    a.implements("Doc", "std.content:Readable", {"get": "get"})
    return a


def notes_provider():
    """A native implementation of the probe interface, to compare a composite's with."""
    n = Provider("t.n", namespace="n")
    n.resource_type("Note")

    @n.effect(input="{of: Ref<Note>, query?: Str}", output="Any", authorization={"action": "note.probe",
                                                                                   "target": "of"}, readonly=True)
    def probe(ctx, **args):
        return dict(args)

    n.implements("Note", "t.probe:Probe", {"probe": "probe"})
    return n


SEARCH = 'x => Extension.map(a.get({of: x.of}), t => if contains(t, x.query) then [x.of] else [])'


def search_provider(**decl):
    s = Provider("t.s", namespace="s")
    s.composite("search", decl.pop("source", SEARCH), **decl)
    s.composite("probe", "x => extension.pure(x)")
    s.composite("touch", 'x => a.put({of: x.of, text: "touched"})')
    s.implements("Doc", "std.search:Searchable", {"search": "search"})
    s.implements("Doc", "t.probe:Probe", {"probe": "probe"})
    s.implements("Doc", "t.touch:Touch", {"touch": "touch"})
    return s


def runtime(*providers, audit=None, modules=None):
    rt = lisse.Runtime(audit=audit, modules=modules)
    for p in providers:
        rt.register(p)
    return rt


def resolve(iface, typ, ident):
    return f'interfaces.resolve("{iface}", resource.ref("{typ}", "{ident}"))'


def plain(v):
    """A result as plain data (references as [type, id])."""
    if isinstance(v, RefValue):
        return [v.type, v.ref]
    if isinstance(v, dict):
        return {k: plain(x) for k, x in v.items()}
    if isinstance(v, list):
        return [plain(x) for x in v]
    return v


class Base(unittest.TestCase):
    def setUp(self):
        self.writes = []
        self.audit = []
        self.rt = runtime(docs_provider(self.writes), notes_provider(), search_provider(), audit=self.audit.append)
        self.ctx = self.rt.create_context("u", "auth.allow_all")

    def run_(self, src, ctx=None):
        return plain(to_host(self.rt.execute(self.rt.run(src), context=ctx or self.ctx)))

    def fault(self, src, ctx=None):
        with self.assertRaises(Fault) as cm:
            self.run_(src, ctx)
        return cm.exception


class CallingConvention(Base):
    def test_an_interface_method_receives_of_and_its_arguments(self):
        v = self.run_(f'do Extension {{ d <- {resolve("t.probe:Probe", "Doc", "1")}; <- d.probe({{query: "q"}}) }}')
        self.assertEqual(v, {"of": ["Doc", "1"], "query": "q"})

    def test_the_finding_search_through_resolve(self):
        v = self.run_(f'do Extension {{ d <- {resolve("std.search:Searchable", "Doc", "1")}; '
                      '<- d.search({query: "pizza"}) }')
        self.assertEqual(v, [["Doc", "1"]])
        v = self.run_(f'do Extension {{ d <- {resolve("std.search:Searchable", "Doc", "2")}; '
                      '<- d.search({query: "pizza"}) }')
        self.assertEqual(v, [])

    def test_a_method_of_no_arguments_receives_the_record_of_of(self):
        v = self.run_(f'do Extension {{ d <- {resolve("t.probe:Probe", "Doc", "1")}; <- d.probe() }}')
        self.assertEqual(v, {"of": ["Doc", "1"]})

    def test_native_and_composite_implementations_receive_the_same_record(self):
        prog = 'r => do Extension { d <- interfaces.resolve("t.probe:Probe", r); <- d.probe({query: "q"}) }'
        both = self.run_(f'let f = {prog}; do Extension {{ x <- f(resource.ref("Doc", "1")); '
                         'y <- f(resource.ref("Note", "1")); <- extension.pure([x, y]) }')
        self.assertEqual(both, [{"of": ["Doc", "1"], "query": "q"}, {"of": ["Note", "1"], "query": "q"}])

    def test_rebinding_of_is_refused_as_for_a_native_operation(self):
        for typ in ("Doc", "Note"):
            f = self.fault(f'do Extension {{ d <- {resolve("t.probe:Probe", typ, "1")}; '
                           '<- d.probe({of: resource.ref("Doc", "2")}) }')
            self.assertEqual(f.code, "rebind")

    def test_two_arguments_are_an_arity_fault(self):
        f = self.fault(f'do Extension {{ d <- {resolve("t.probe:Probe", "Doc", "1")}; <- d.probe({{}}, {{}}) }}')
        self.assertEqual(f.code, "arity")

    def test_a_bound_method_takes_a_record(self):
        f = self.fault(f'do Extension {{ d <- {resolve("t.probe:Probe", "Doc", "1")}; <- d.probe(3) }}')
        self.assertEqual(f.code, "type")

    def test_called_directly_a_composite_gets_its_argument_as_is(self):
        self.assertEqual(self.run_("s.probe(3)"), 3)
        self.assertEqual(self.run_('s.probe({query: "q"})'), {"query": "q"})
        self.assertEqual(self.run_("s.probe()"), {})

    def test_at_binds_any_field_of_an_undeclared_composite(self):
        v = self.run_('let p = s.probe @ {of: resource.ref("Doc", "1")}; (p @ {query: "q"})()')
        self.assertEqual(v, {"of": ["Doc", "1"], "query": "q"})

    def test_an_interface_contract_wraps_a_composite_as_a_native_operation(self):
        iface = 'interfaces.interface("std.search:Searchable", T => {search: Fn<{query: Str}, Extension<List<Any>>>})'
        v = self.run_(f'do Extension {{ d <- interfaces.resolve({iface}, resource.ref("Doc", "1")); '
                      '<- d.search({query: "pizza"}) }')
        self.assertEqual(v, [["Doc", "1"]])
        f = self.fault(f'do Extension {{ d <- interfaces.resolve({iface}, resource.ref("Doc", "1")); '
                       '<- d.search({query: 3}) }')
        self.assertEqual(f.code, "contract")

    def test_a_native_handler_invoking_a_composite_gives_it_the_record(self):
        c = Provider("t.c", namespace="c")

        @c.effect(input="{of: Ref<Doc>}", output="Any", authorization={"action": "c.run"})
        def via(ctx, of):
            return [ctx.invoke("s.probe", {"of": of}), ctx.invoke("s.probe", {"of": of, "query": "q"})]

        @c.effect(input="{of: Ref<Doc>}", output="Any", authorization={"action": "c.run"})
        def resolved(ctx, of):
            d = ctx.resolve("t.probe:Probe", of)
            return ctx.invoke(d["probe"]["operation"], dict(d["probe"]["bind"], query="z"))
        self.rt.register(c)
        self.assertEqual(self.run_('c.via({of: resource.ref("Doc", "1")})'),
                         [{"of": ["Doc", "1"]}, {"of": ["Doc", "1"], "query": "q"}])
        self.assertEqual(self.run_('c.resolved({of: resource.ref("Doc", "1")})'), {"of": ["Doc", "1"], "query": "z"})


class Async(Base):
    def test_resolve_call_and_discover_under_execute_async(self):
        import asyncio
        prog = (f'do Extension {{ d <- {resolve("std.search:Searchable", "Doc", "1")}; r <- d.search({{query: "pizza"}}); '
                'ds <- interfaces.discover("std.search:Searchable", {of: resource.ref("Doc", "1"), query: "q"}); '
                '<- extension.pure([r, len(ds)]) }')
        v = asyncio.run(self.rt.execute_async(self.rt.run(prog), context=self.ctx))
        self.assertEqual(plain(to_host(v)), [[["Doc", "1"]], 1])


class Declarations(unittest.TestCase):
    def rt_(self, **decl):
        rt = runtime(docs_provider(), search_provider(**decl))
        return rt, rt.create_context("u", "auth.allow_all")

    def test_a_declared_input_is_checked(self):
        rt, ctx = self.rt_(input="{of: Ref<Doc>, query: Str}")
        prog = f'do Extension {{ d <- {resolve("std.search:Searchable", "Doc", "1")}; <- d.search({{query: 3}}) }}'
        with self.assertRaises(Fault) as cm:
            rt.execute(rt.run(prog), context=ctx)
        self.assertEqual(cm.exception.code, "contract")

    def test_a_declared_input_types_the_signature(self):
        rt, _ = self.rt_(input="{of: Ref<Doc>, query: Str}")
        v = to_host(rt.run('map(sig(s.search).params, p => [p.name, p.required])'))
        self.assertEqual(v, [["of", True], ["query", True]])
        with self.assertRaises(Fault) as cm:
            rt.run('s.search @ {colour: 1}')          # declared: only its fields bind
        self.assertEqual(cm.exception.code, "arg")

    def test_a_declared_output_is_checked(self):
        rt, ctx = self.rt_(source="x => extension.pure(42)", output="List<Ref<Doc>>")
        with self.assertRaises(Fault) as cm:
            rt.execute(rt.run('s.search({of: resource.ref("Doc", "1"), query: "q"})'), context=ctx)
        self.assertEqual(cm.exception.code, "contract")

    def test_an_input_that_is_not_a_record_type_refuses_the_registration(self):
        with self.assertRaises(ValueError):
            self.rt_(input="Int")

    def test_a_name_both_composite_and_effect_is_refused(self):
        s = search_provider()
        with self.assertRaises(ValueError):
            s.composite("search", "x => extension.pure(x)")
        s.effects["probe"] = dict(docs_provider().effects["get"])
        rt = lisse.Runtime()
        rt.register(docs_provider())
        with self.assertRaises(ValueError):
            rt.register(s)

    def test_the_legacy_dictionary_of_sources_still_works(self):
        s = Provider("t.old", namespace="old")
        s.composites = {"twice": "x => extension.pure(x * 2)"}
        rt = runtime(s)
        self.assertEqual(rt.execute(rt.run("old.twice(21)"), context=rt.create_context("u", "auth.allow_all")), 42)

    def test_unknown_declaration_fields_are_refused(self):
        s = Provider("t.x", namespace="x")
        s.composites = {"f": {"source": "x => extension.pure(x)", "colour": "red"}}
        with self.assertRaises(ValueError):
            runtime(s)


class Authority(Base):
    def test_policies_decide_each_invocation_inside_with_the_composite_in_the_provenance(self):
        seen = [a for a in self.audit if a["operation"] == "a.get"]
        self.assertEqual(seen, [])
        self.run_(f'do Extension {{ d <- {resolve("std.search:Searchable", "Doc", "1")}; <- d.search({{query: "x"}}) }}')
        gets = [a for a in self.audit if a["operation"] == "a.get"]
        self.assertEqual(len(gets), 1)
        self.assertEqual([f["operation"] for f in gets[0]["provenance"]], ["s.search"])
        self.assertEqual(gets[0]["provenance"][0]["provider"], "t.s")
        self.assertFalse(any(a["operation"] == "s.search" for a in self.audit))   # not decided as a whole

    def test_a_policy_can_refuse_what_a_composite_does(self):
        ctx = self.rt.create_context("v", 'r => if r.operation == "a.get" && '
                                          'any(r.provenance, f => f.operation == "s.search") '
                                          'then auth.deny else auth.allow')
        self.assertEqual(self.run_('a.get({of: resource.ref("Doc", "1")})', ctx), "pizza recipe")
        f = self.fault(f'do Extension {{ d <- {resolve("std.search:Searchable", "Doc", "1")}; '
                       '<- d.search({query: "x"}) }', ctx)
        self.assertEqual(f.code, "denied")

    def test_a_ux_read_runs_an_ungranted_composite_its_invocations_restricted(self):
        # no grant: everything it does is decided under the read's restriction (only read-only operations)
        v = self.run_(f'do Extension {{ d <- {resolve("std.search:Searchable", "Doc", "1")}; '
                      '<- ux.read(d.search({query: "pizza"})) }')
        self.assertEqual(v, [["Doc", "1"]])
        f = self.fault(f'do Extension {{ d <- {resolve("t.touch:Touch", "Doc", "1")}; <- ux.read(d.touch()) }}')
        self.assertEqual(f.code, "denied")
        self.assertEqual(self.writes, [])

    def test_a_granted_composite_under_a_read_runs_only_if_declared_readonly(self):
        self.rt.grant("t.s", "touch", "auth.allow_all")
        self.rt.grant("t.s", "search", "auth.allow_all")
        f = self.fault(f'do Extension {{ d <- {resolve("t.touch:Touch", "Doc", "1")}; <- ux.read(d.touch()) }}')
        self.assertEqual(f.code, "denied")
        self.assertIn("restriction", f.message)
        f = self.fault(f'do Extension {{ d <- {resolve("std.search:Searchable", "Doc", "1")}; '
                       '<- ux.read(d.search({query: "pizza"})) }')
        self.assertEqual(f.code, "denied")             # search isn't declared readonly here
        rt = runtime(docs_provider(), search_provider(readonly=True))
        rt.grant("t.s", "search", "auth.allow_all")
        v = rt.execute(rt.run(f'do Extension {{ d <- {resolve("std.search:Searchable", "Doc", "1")}; '
                              '<- ux.read(d.search({query: "pizza"})) }'),
                       context=rt.create_context("u", "auth.allow_all"))
        self.assertEqual(plain(v), [["Doc", "1"]])

    def test_the_restriction_sees_the_composites_action_and_readonly(self):
        rt = runtime(docs_provider(), search_provider(readonly=True, action="search.query"))
        rt.grant("t.s", "search", "auth.allow_all")
        seen = []
        rt.audit = seen.append
        ctx = rt.create_context("u", "auth.allow_all")
        rt.execute(rt.run('extension.restrict(r => if r.action == "search.query" || r.action == "doc.read" '
                          'then auth.allow else auth.deny, s.search({of: resource.ref("Doc", "1"), query: "x"}))'),
                   context=ctx)
        mine = [a for a in seen if a["operation"] == "s.search"]
        self.assertEqual([(a["action"], a["decision"]) for a in mine], [("search.query", "allow")])

    def test_outside_any_restriction_a_granted_composite_is_not_decided(self):
        self.rt.grant("t.s", "touch", "auth.allow_all")
        self.run_('s.touch({of: resource.ref("Doc", "1")})')
        self.assertEqual(self.writes, [("1", "touched")])
        self.assertFalse(any(a["operation"] == "s.touch" for a in self.audit))

    def test_effects_of_a_composite_backed_method_are_sealed(self):
        v = self.run_(f'do Extension {{ d <- {resolve("std.search:Searchable", "Doc", "1")}; '
                      '<- extension.pure(effects(d.search({query: "q"}))) }')
        self.assertEqual(v, {"known": [{"cmd": "std.frame", "args": {}}], "dynamic": True})

    def test_availability_of_a_composite_backed_method_is_unknown(self):
        v = self.run_(f'do Extension {{ d <- {resolve("std.search:Searchable", "Doc", "1")}; '
                      '<- ux.availability(ux.action({title: "S", effect: d.search})) }')
        self.assertEqual(v.tag, "unknown")


class Discovery(Base):
    def test_an_implementation_made_of_composites_is_discovered(self):
        v = self.run_('Extension.map(interfaces.discover("std.search:Searchable", {query: "q"}), ds => len(ds))')
        self.assertEqual(v, 1)

    def test_a_declared_input_the_args_dont_meet_isnt_offered(self):
        rt = runtime(docs_provider(), search_provider(input="{of: Ref<Doc>, query: Str}"))
        ctx = rt.create_context("u", "auth.allow_all")
        n = lambda args: rt.execute(rt.run(f'Extension.map(interfaces.discover("std.search:Searchable", {args}), '
                                           'ds => len(ds))'), context=ctx)
        self.assertEqual(n('{of: resource.ref("Doc", "1"), query: "q"}'), 1)
        self.assertEqual(n('{of: resource.ref("Doc", "1"), query: 3}'), 0)
        self.assertEqual(n('{query: "q"}'), 0)

    def test_a_granted_composite_is_offered_only_if_the_restrictions_allow_it(self):
        self.rt.grant("t.s", "search", "auth.allow_all")
        v = self.run_('Extension.map(ux.read(interfaces.discover("std.search:Searchable", {query: "q"})), '
                      'ds => len(ds))')
        self.assertEqual(v, 0)
        v = self.run_('Extension.map(interfaces.discover("std.search:Searchable", {query: "q"}), ds => len(ds))')
        self.assertEqual(v, 1)


class Registration(unittest.TestCase):
    def test_unregister_the_lisse_provider(self):
        rt = runtime(docs_provider(), search_provider())
        ctx = rt.create_context("u", "auth.allow_all")
        rt.unregister("t.s")
        with self.assertRaises(Fault) as cm:
            rt.execute(rt.run(resolve("std.search:Searchable", "Doc", "1")), context=ctx)
        self.assertEqual(cm.exception.code, "no_implementation")

    def test_unregister_the_types_provider_while_a_composite_reads_it_lazily(self):
        rt = runtime(docs_provider(), search_provider())
        rt.unregister("t.a")                # the composites name `a` only when called
        with self.assertRaises(Fault):
            rt.execute(rt.run('s.search({of: resource.ref("Doc", "1"), query: "q"})'),
                       context=rt.create_context("u", "auth.allow_all"))

    def test_unregister_refused_while_a_composite_reads_it_at_the_top_level(self):
        rt = runtime(docs_provider(), search_provider(source="let g = a.get; x => g({of: x.of})"))
        with self.assertRaises((ValueError, Fault)):     # the tables without it can't be built
            rt.unregister("t.a")
        self.assertIn("t.a", rt.providers)

    def test_an_implementation_for_another_providers_type_named_by_its_qualified_name(self):
        b = Provider("t.b", namespace="b")
        b.resource_type("Doc")
        rt = runtime(docs_provider(), b)
        s = search_provider()
        with self.assertRaises(ValueError):           # "Doc" is ambiguous now: the registration is refused
            rt.register(s)
        self.assertNotIn("t.s", rt.providers)
        s = Provider("t.s", namespace="s")
        s.composite("search", SEARCH)
        s.implements("a:Doc", "std.search:Searchable", {"search": "search"})
        rt.register(s)
        ctx = rt.create_context("u", "auth.allow_all")
        v = rt.execute(rt.run(f'do Extension {{ d <- {resolve("std.search:Searchable", "a:Doc", "1")}; '
                              '<- d.search({query: "pizza"}) }'), context=ctx)
        self.assertEqual(plain(v), [["a:Doc", "1"]])
        with self.assertRaises(Fault) as cm:
            rt.execute(rt.run(resolve("std.search:Searchable", "b:Doc", "1")), context=ctx)
        self.assertEqual(cm.exception.code, "no_implementation")

    def test_two_implementations_are_ambiguous_until_preferred(self):
        s2 = Provider("t.s2", namespace="s2")
        s2.composite("search", "x => extension.pure([])")
        s2.implements("Doc", "std.search:Searchable", {"search": "search"})
        rt = runtime(docs_provider(), search_provider(), s2)
        ctx = rt.create_context("u", "auth.allow_all")
        prog = f'do Extension {{ d <- {resolve("std.search:Searchable", "Doc", "1")}; <- d.search({{query: "p"}}) }}'
        with self.assertRaises(Fault) as cm:
            rt.execute(rt.run(prog), context=ctx)
        self.assertEqual(cm.exception.code, "ambiguous")
        rt.prefer("std.search:Searchable", "Doc", "t.s2")
        self.assertEqual(rt.execute(rt.run(prog), context=ctx), [])

    def test_the_type_providers_own_implementation_competes_equally(self):
        # the open world: a type's own provider has no precedence (E4), the administrator chooses
        a = docs_provider()
        a.composite("search", "x => extension.pure([\"own\"])")
        a.implements("Doc", "std.search:Searchable", {"search": "search"})
        rt = runtime(a, search_provider())
        rt.prefer("std.search:Searchable", "Doc", "t.a")
        v = rt.execute(rt.run(f'do Extension {{ d <- {resolve("std.search:Searchable", "Doc", "1")}; '
                              '<- d.search({query: "p"}) }'), context=rt.create_context("u", "auth.allow_all"))
        self.assertEqual(v, ["own"])


def lister():
    """Every type implementing std.fs:Listable gets t.count:Counted from it."""
    c = Provider("t.count", namespace="cnt")
    c.composite("count", 'x => extension.pure(x.of.type)')
    c.implements_any("std.fs:Listable", "t.count:Counted", {"count": "count"})
    return c


class ImplementsAny(unittest.TestCase):
    def counted(self, rt, typ, ident="x"):
        return rt.execute(rt.run(f'do Extension {{ d <- {resolve("t.count:Counted", typ, ident)}; <- d.count() }}'),
                          context=rt.create_context("u", "auth.allow_all"))

    def test_every_type_whose_domain_has_the_source_interface(self):
        rt = runtime(docs_provider(), lister())
        self.assertEqual(self.counted(rt, "Folder"), "Folder")
        with self.assertRaises(Fault) as cm:
            self.counted(rt, "Doc")
        self.assertEqual(cm.exception.code, "no_implementation")

    def test_a_type_implementing_the_source_explicitly_counts(self):
        n = notes_provider()
        n.effects["list"] = dict(n.effects["probe"])
        n.implements("Note", "std.fs:Listable", {"list": "list"})
        rt = runtime(n, lister())
        self.assertEqual(self.counted(rt, "Note"), "Note")

    def test_a_type_registered_later_is_covered(self):
        rt = runtime(lister())
        rt.register(docs_provider())
        self.assertEqual(self.counted(rt, "Folder"), "Folder")

    def test_an_explicit_implementation_takes_precedence(self):
        e = Provider("t.e", namespace="e")
        e.composite("count", 'x => extension.pure("explicit")')
        e.implements("Folder", "t.count:Counted", {"count": "count"})
        rt = runtime(docs_provider(), lister(), e)
        self.assertEqual(self.counted(rt, "Folder"), "explicit")

    def test_two_wildcards_are_ambiguous_until_preferred(self):
        c2 = Provider("t.count2", namespace="count2")
        c2.composite("count", 'x => extension.pure("two")')
        c2.implements_any("std.fs:Listable", "t.count:Counted", {"count": "count"})
        rt = runtime(docs_provider(), lister(), c2)
        with self.assertRaises(Fault) as cm:
            self.counted(rt, "Folder")
        self.assertEqual(cm.exception.code, "ambiguous")
        rt.prefer("t.count:Counted", "Folder", "t.count2")
        self.assertEqual(self.counted(rt, "Folder"), "two")

    def test_the_domain_gains_the_interface(self):
        rt = runtime(docs_provider(), lister())
        v = rt.run('match resource.info("Folder") { #some(i) => i.interfaces, _ => [] }')
        self.assertIn("t.count:Counted", v)

    def test_wildcards_dont_chain(self):
        c2 = Provider("t.chain", namespace="chain")
        c2.composite("f", 'x => extension.pure(1)')
        c2.implements_any("t.count:Counted", "t.chain:Chained", {"f": "f"})
        rt = runtime(docs_provider(), lister(), c2)
        with self.assertRaises(Fault) as cm:
            rt.execute(rt.run(resolve("t.chain:Chained", "Folder", "x")),
                       context=rt.create_context("u", "auth.allow_all"))
        self.assertEqual(cm.exception.code, "no_implementation")

    def test_an_undeclared_operation_is_refused_even_with_no_type_matching(self):
        c = Provider("t.c", namespace="c")
        c.implements_any("std.nothing:None", "t.x:X", {"f": "nope"})
        rt = lisse.Runtime()
        with self.assertRaises(ValueError):
            rt.register(c)

    def test_unregistering_the_types_provider_drops_it(self):
        rt = runtime(docs_provider(), lister())
        rt.unregister("t.a")
        self.assertEqual(rt.registry.all_of("t.count:Counted"), [])

    def test_bad_arguments(self):
        with self.assertRaises(TypeError):
            Provider("t.c").implements_any("", "t.x:X", {})


MODULE = '''
let search = x => Extension.map(a.get({of: x.of}), t => if contains(t, x.query) then [x.of] else []);
let shout = x => Extension.map(a.get({of: x.of}), t => upper(t));
'''


class LisseProviders(unittest.TestCase):
    def check(self, p, modules=None):
        rt = runtime(docs_provider(), p, modules=modules)
        ctx = rt.create_context("u", "auth.allow_all")
        v = rt.execute(rt.run(f'do Extension {{ d <- {resolve("std.search:Searchable", "Doc", "1")}; '
                              '<- d.search({query: "pizza"}) }'), context=ctx)
        self.assertEqual(plain(v), [["Doc", "1"]])
        return rt, ctx

    def test_from_source(self):
        p = LisseProvider("t.ls", "ls", source=MODULE, exports=["shout"],
                          implements=[("Doc", "std.search:Searchable", {"search": "search"})])
        rt, ctx = self.check(p)
        self.assertEqual(rt.execute(rt.run('ls.shout({of: resource.ref("Doc", "2")})'), context=ctx), "TRAIN TIMES")
        self.assertEqual(sorted(p.composites), ["search", "shout"])

    def test_from_a_module_by_name(self):
        p = LisseProvider("t.ls", "ls", module="searching",
                          implements=[("Doc", "std.search:Searchable", {"search": "search"})])
        self.check(p, modules=lisse.DictLoader({"searching": MODULE}))

    def test_readonly_and_declared_exports(self):
        p = LisseProvider("t.ls", "ls", source=MODULE, exports={"shout": {"output": "Str"}}, readonly=["search"],
                          implements=[("Doc", "std.search:Searchable", {"search": "search"})])
        rt, _ = self.check(p)
        self.assertTrue(rt.ops["ls.search"].readonly)
        self.assertFalse(rt.ops["ls.shout"].readonly)
        self.assertEqual(rt.ops["ls.search"].action, "t.ls/search")

    def test_implements_any(self):
        p = LisseProvider("t.ls", "ls", source="let n = x => extension.pure(x.of.type);",
                          implements_any=[("std.fs:Listable", "t.count:Counted", {"count": "n"})])
        rt = runtime(docs_provider(), p)
        v = rt.execute(rt.run(f'do Extension {{ d <- {resolve("t.count:Counted", "Folder", "x")}; <- d.count() }}'),
                       context=rt.create_context("u", "auth.allow_all"))
        self.assertEqual(v, "Folder")

    def test_a_missing_export_is_a_registration_fault(self):
        p = LisseProvider("t.ls", "ls", source=MODULE, exports=["nope"])
        with self.assertRaises(Fault):
            runtime(docs_provider(), p)

    def test_bad_arguments(self):
        with self.assertRaises(TypeError):
            LisseProvider("t.ls", "ls")
        with self.assertRaises(TypeError):
            LisseProvider("t.ls", "ls", source=MODULE, module="m")
        with self.assertRaises(ValueError):
            LisseProvider("t.ls", "ls", source=MODULE, readonly=["search"])

    def test_source_composites_have_their_own_grant(self):
        p = LisseProvider("t.ls", "ls", source='let w = x => extension.as_provider(a.put({of: x.of, text: "g"}));',
                          exports=["w"])
        writes = []
        rt = runtime(docs_provider(writes), p)
        ctx = rt.create_context("u", 'r => if r.action == "doc.write" then auth.deny else auth.allow')
        with self.assertRaises(Fault):
            rt.execute(rt.run('ls.w({of: resource.ref("Doc", "1")})'), context=ctx)
        rt.grant("t.ls", "w", "auth.allow_all")
        rt.execute(rt.run('ls.w({of: resource.ref("Doc", "1")})'), context=ctx)
        self.assertEqual(writes, [("1", "g")])


class ProcessComposites(unittest.TestCase):
    def proc(self, *args):
        return ProcessProvider([sys.executable, os.path.join(HERE, "providers", "lisseprov.py")] + list(args))

    def setUp(self):
        self.p = self.proc()
        self.rt = runtime(self.p)
        self.ctx = self.rt.create_context("u", "auth.allow_all")

    def tearDown(self):
        self.p.close()

    def run_(self, src):
        return plain(to_host(self.rt.execute(self.rt.run(src), context=self.ctx)))

    def test_the_manifest_declares_them(self):
        self.assertEqual(sorted(self.p.composites), ["echo", "search", "size"])
        d = self.p.composites["search"]
        self.assertEqual((d["readonly"], d["doc"], d["input"]), (True, "match one note", "{of: Ref<PNote>, query: Str}"))

    def test_an_interface_method_end_to_end(self):
        v = self.run_(f'do Extension {{ d <- {resolve("std.search:Searchable", "PNote", "a")}; '
                      '<- d.search({query: "pizza"}) }')
        self.assertEqual(v, [["PNote", "a"]])
        self.assertTrue(self.rt.ops["pdocs.search"].readonly)

    def test_an_ast_source(self):
        self.assertEqual(self.run_('pdocs.echo({k: 1})'), {"k": 1})

    def test_implements_any_end_to_end(self):
        v = self.run_(f'do Extension {{ d <- {resolve("t.size:Sized", "PNote", "b")}; <- d.size() }}')
        self.assertEqual(v, len("train times"))

    def test_under_a_read(self):
        v = self.run_(f'do Extension {{ d <- {resolve("std.search:Searchable", "PNote", "c")}; '
                      '<- ux.read(d.search({query: "pizza"})) }')
        self.assertEqual(v, [["PNote", "c"]])

    def test_a_malformed_composite_refuses_the_manifest(self):
        with self.assertRaises(ValueError):
            self.proc("bad")


class Manifest(unittest.TestCase):
    def test_composites_and_implements_any_appear_only_when_declared(self):
        self.assertNotIn("composites", docs_provider().manifest())
        m = search_provider(readonly=True).manifest()
        self.assertEqual([c["name"] for c in m["composites"]], ["probe", "search", "touch"])
        self.assertEqual(m["composites"][1]["readonly"], True)
        self.assertEqual(m["composites"][1]["action"], "t.s/search")
        self.assertEqual(lister().manifest()["implements_any"],
                         [{"source": "std.fs:Listable", "interface": "t.count:Counted",
                           "operations": {"count": "count"}}])


@unittest.skipIf(shutil.which("node") is None, "node not available")
class JavaScript(unittest.TestCase):
    def test_the_same_scenarios_in_javascript(self):
        r = subprocess.run(["node", os.path.join(HERE, "js_lisse_providers.js")], capture_output=True, text=True,
                           timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr[-3000:])
        out = json.loads(r.stdout)
        failed = {k: v for k, v in out.items() if v is not True}
        self.assertEqual(failed, {})
        self.assertGreaterEqual(len(out), 20)


if __name__ == "__main__":
    unittest.main()
