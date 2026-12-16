"""Per-type nodes (ux.for, std.ux:Experience): a tagged or found item of a type that registers an experience opens as
that experience, from the shared tag browser and search results, with no node_for passed; without one, as the
generic node. The notes provider (coreutils/tests/notes_provider.py) stands for any type."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_indexing_module as idx                                      # noqa: E402  (sets up the import path)
import test_tagging_module as tg                                        # noqa: E402

import lisse                                                            # noqa: E402
from lisse import ux                                                    # noqa: E402

NODE = ('a => Extension.pure(ux.group({id: "note", title: "A note", icon: "note", children: ['
        'ux.information({id: "where", title: "Where", value: a.of.ref}),'
        'ux.action({id: "tag-urgent", title: "Tag urgent", effect: () => tagging.add(a.of, "urgent")})]}))')


def experience_provider():
    p = lisse.Provider("org.example.noteux", namespace="noteux")
    p.composites = {"node": NODE}
    p.implements("notes:Note", "std.ux:Experience", {"node": "node"})
    return p


def kids(v):
    return {c["id"]: c for c in v["children"]["value"]}


class TagBrowser(tg.Base):
    def frontend(self):
        exp = self.rt.run('ux.group({id: "app", title: "Notes", children: [tagging.browser(ref("Note", "/"), {})]})')
        return ux.Frontend(self.rt, self.ctx, exp)

    def view(self, fe, path, depth=1):
        found = fe.resolve(path)
        return ux.plain(fe.view(found["node"], found["path"], depth))

    def test_generic_without_an_experience(self):
        self.tag("/todo", "home")
        item = kids(self.view(self.frontend(), ["tags", "all", "home", "items", "/todo"]))
        self.assertEqual(set(item), {"tags", "rating", "details", "content", "metadata", "untag"})

    def test_typed_with_an_experience(self):
        self.add(experience_provider())
        self.tag("/todo", "home")
        fe = self.frontend()
        v = self.view(fe, ["tags", "all", "home", "items", "/todo"])
        self.assertEqual(v["title"], "A note")
        # the browser's own Untag is still appended to the type's node
        self.assertEqual(set(kids(v)), {"where", "tag-urgent", "untag"})
        self.assertEqual(kids(v)["where"]["value"]["value"], "/todo")
        # its action works, and the browser's Untag too
        fe.perform(fe.resolve(["tags", "all", "home", "items", "/todo", "tag-urgent"])["node"], {})
        self.assertEqual(self.run_("tagging.info(r)", r=tg.note("/todo"))["tags"], ["home", "urgent"])
        fe.perform(fe.resolve(["tags", "all", "home", "items", "/todo", "untag"])["node"], {})
        self.assertEqual(self.run_("tagging.info(r)", r=tg.note("/todo"))["tags"], ["urgent"])

    def test_explicit_node_for_still_wins(self):
        self.add(experience_provider())
        self.tag("/todo", "home")
        exp = self.rt.run('ux.group({id: "app", title: "Notes", children: [tagging.browser(ref("Note", "/"), '
                          '{node_for: tagging.default_node})]})')
        fe = ux.Frontend(self.rt, self.ctx, exp)
        found = fe.resolve(["tags", "all", "home", "items", "/todo"])
        v = ux.plain(fe.view(found["node"], found["path"], 1))
        self.assertIn("metadata", kids(v))

    def test_guest_reads_the_typed_node(self):
        self.add(experience_provider())
        self.tag("/todo", "home")
        guest = self.rt.create_context("guest", 'r => if ends_with(r.action, ".read") then auth.allow else auth.deny')
        exp = self.rt.run('ux.group({id: "app", title: "Notes", children: [tagging.browser(ref("Note", "/"), {})]})')
        fe = ux.Frontend(self.rt, guest, exp)
        found = fe.resolve(["tags", "all", "home", "items", "/todo"])
        v = ux.plain(fe.view(found["node"], found["path"], 1))
        self.assertEqual(v["title"], "A note")
        # a guest can't write metadata: the action reads unknown (a Lisse function) and is refused when run
        with self.assertRaises(lisse.Fault) as cm:
            fe.perform(fe.resolve(["tags", "all", "home", "items", "/todo", "tag-urgent"])["node"], {})
        self.assertEqual(cm.exception.code, "denied")


class SearchResults(idx.Base):
    def setUp(self):                    # RealTagging's world, without running its tests again
        super().setUp()
        self.e = self.env(real_tagging=True)
        self.e.process([sys.executable, idx.NOTES])
        self.e.process([sys.executable, idx.METASTORE, "--dir", os.path.join(self.tmp, "meta")])
        self.TOP = idx.RefValue("Note", "/")

    def test_result_node_is_typed(self):
        e = self.e
        rows = e.search("cafe", self.TOP)
        ctx = e.rt.create_context("t", idx.ALLOW)
        generic = e.rt.execute(e.rt.run("indexing.result_node(r)", {"r": rows[0]}), context=ctx)
        self.assertIn("metadata", [c.value["id"] for c in generic.value["children"]])
        e.rt.register(experience_provider())
        typed = e.rt.execute(e.rt.run("indexing.result_node(r)", {"r": rows[0]}), context=ctx)
        ids = [c.value["id"] for c in typed.value["children"]]
        self.assertEqual(ids, ["match", "where", "tag-urgent"])
        self.assertEqual(typed.value["title"], "todo")              # the result's title, the Match first

    def test_results_collection(self):
        e = self.e
        e.rt.register(experience_provider())
        ctx = e.rt.create_context("t", idx.ALLOW)
        # the notes provider's reads aren't declared read-only, so a walk inside a reading sees nothing: index first
        self.assertEqual(len(e.search("cafe", self.TOP)), 1)
        exp = e.rt.run('ux.collection({id: "found", title: "Found", items: indexing.search("cafe", top), '
                       'key: r => r.title, item: r => indexing.result_node(r)})', {"top": self.TOP})
        fe = ux.Frontend(e.rt, ctx, exp)
        v = ux.plain(fe.view(exp, [], 2))
        items = v["items"]["value"]["value"]
        self.assertEqual([i["key"] for i in items], ["todo"])
        self.assertEqual([c["id"] for c in items[0]["view"]["children"]["value"]], ["match", "where", "tag-urgent"])


if __name__ == "__main__":
    unittest.main()
