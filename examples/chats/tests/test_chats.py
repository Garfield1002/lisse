"""The chats example: a provider that implements only the catalogue's interfaces, searched and tagged by the shared
modules (coreutils/lib/indexing.lis, tagging.lis) with no chat-specific code in them.

    python3 -m unittest discover -s examples/chats/tests
"""
import json
import os
import re
import shutil
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
CHATS = os.path.dirname(HERE)
REPO = os.path.dirname(os.path.dirname(CHATS))
sys.path[:0] = [REPO, CHATS]
import lisse                                            # noqa: E402
from lisse import RefValue as R                         # noqa: E402
import server as S                                      # noqa: E402  examples/chats/server.py

LIB = R("Library", "/")
HAS_FS = os.path.exists(S.files_server.CU_FS)


def chat(i):
    return R("Chat", i)


def plain(v):
    """References compared by value (a host RefValue has no equality; a frontend's are {"$ref": [type, id]})."""
    if isinstance(v, R):
        return ("ref", v.type, plain(v.ref))
    if isinstance(v, dict):
        if set(v) == {"$ref"}:
            return ("ref", v["$ref"][0], plain(v["$ref"][1]))
        return {k: plain(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [plain(x) for x in v]
    return v


class Base(unittest.TestCase):
    """A fresh data folder (seeded), metadata store and index cache per test; LISSE_INDEX_MAX_AGE=0 (every search
    walks) unless a test sets max_age itself."""
    who = "owner"
    max_age = "0"

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="lisse-chats-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.data = os.path.join(self.tmp, "data")
        self.meta = os.path.join(self.tmp, "meta")
        old = {k: os.environ.get(k) for k in ("XDG_CACHE_HOME", "LISSE_INDEX_MAX_AGE")}
        os.environ["XDG_CACHE_HOME"] = os.path.join(self.tmp, "cache")
        os.environ["LISSE_INDEX_MAX_AGE"] = self.max_age

        def restore():
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.addCleanup(restore)
        self.app = self.make()
        self.addCleanup(self.app.close)
        # direct calls: everything allowed (the experience's own policy, chats_policies.owner, asks before removing)
        self.owner = self.app.rt.create_context("owner", "auth.allow_all")
        self.guest = self.app.rt.create_context("guest", self.app.rt.run('chats_policies.guest(["journal"])'))

    def make(self, **kw):
        kw.setdefault("who", self.who)
        return S.Chats(self.data, store_dir=self.meta, **kw)

    def assertEqual(self, a, b, msg=None):
        super().assertEqual(plain(a), plain(b), msg)

    def x(self, src, ctx=None, **values):
        return self.app.rt.execute(self.app.rt.run(src, values), context=ctx or self.owner)

    def fault(self, src, ctx=None, **values):
        with self.assertRaises(lisse.Fault) as c:
            self.x(src, ctx, **values)
        return c.exception

    def titles(self, query, under=LIB, ctx=None, **opts):
        return [r["title"] for r in self.x("indexing.search(q, u, o)", ctx, q=query, u=under, o=opts)]

    def tag(self, r, *tags):
        for t in tags:
            self.x("tagging.add(r, t)", r=r, t=t)

    def iface(self, name, r, method, ctx=None):
        return self.x(f"Extension.flat_map(interfaces.resolve(iface.{name}, r), d => d.{method}())", ctx, r=r)

    def stat(self, r):
        return self.iface("Stat", r, "stat")

    def modified(self, r):
        return self.stat(r)["modified"].value

    def chats_of(self, slug):
        return self.iface("Listable", R("Project", "/" + slug), "list")


# ------------------------------------------------------------------------------------------------ the provider

class Conformance(Base):
    """The catalogue's interfaces, resolved with interface values: their shapes are checked at every call."""

    def test_library_lists_projects_by_title(self):
        ps = self.iface("Listable", LIB, "list")
        self.assertEqual([p["name"] for p in ps], ["Cuisine française", "Journal intime", "Lisse (work)",
                                                   "Santé & sport", "Vide", "Voyage au Japon"])
        self.assertTrue(all(p["kind"] == "dir" and p["container"] for p in ps))
        self.assertEqual(ps[0]["ref"], R("Project", "/cuisine"))

    def test_corpus_size(self):
        n = sum(len(self.chats_of(p["slug"])) for p in self.iface("Listable", LIB, "list"))
        self.assertEqual(n, 30)

    def test_project_lists_chats_sorted_by_name(self):
        cs = self.chats_of("cuisine")
        names = [c["name"] for c in cs]
        self.assertEqual(names, sorted(names))
        self.assertTrue(all(c["kind"] == "file" and c["container"] is False for c in cs))
        self.assertIn("Crème brûlée inratable", names)

    def test_empty_project(self):
        self.assertEqual(self.chats_of("vide"), [])
        s = self.stat(R("Project", "/vide"))
        self.assertEqual((s["kind"], s["name"], s["chats"]), ("dir", "Vide", 0))

    def test_shared_titles_are_listed_apart(self):
        names = [c["name"] for c in self.chats_of("lisse")]
        self.assertIn("Untitled (c0007)", names)
        self.assertIn("Untitled (c0008)", names)
        self.assertEqual(len(set(names)), len(names))

    def test_stat_shapes(self):
        s = self.stat(chat("/cuisine/c0010"))
        self.assertEqual((s["kind"], s["name"], s["messages"]), ("file", "Crème brûlée inratable", 4))
        text = self.iface("Readable", chat("/cuisine/c0010"), "get")
        self.assertEqual(s["size"].value, len(text.encode("utf-8")))
        self.assertEqual(self.stat(LIB)["kind"], "dir")
        self.assertEqual(self.stat(LIB)["size"].tag, "unknown")

    def test_transcript_has_every_message(self):
        text = self.iface("Readable", chat("/cuisine/c0010"), "get")
        self.assertTrue(text.startswith("# Crème brûlée inratable\n"))
        self.assertEqual(text.count("**user**"), 2)
        self.assertEqual(text.count("**assistant**"), 2)
        self.assertIn("6 jaunes d'œufs", text)

    def test_code_blocks_survive(self):
        text = self.iface("Readable", chat("/lisse/c0003"), "get")
        self.assertIn("```rust\nlet line = reader.by_ref().lines().next();", text)

    def test_chat_is_not_listable_nor_project_readable(self):
        self.assertEqual(self.fault("interfaces.resolve(iface.Listable, r)", r=chat("/lisse/c0001")).code,
                         "no_implementation")
        self.assertEqual(self.fault("interfaces.resolve(iface.Readable, r)", r=R("Project", "/lisse")).code,
                         "no_implementation")

    def test_bad_ids_are_refused(self):
        for r in [chat("/lisse/../journal/c0027"), chat("/lisse"), R("Project", "/Lisse"), R("Library", "/x"),
                  chat("lisse/c0001"), chat("/lisse/c1")]:
            with self.subTest(r=r):
                self.assertRaises(lisse.Fault, self.x, "chats.chat_stat({of: r})" if r.type == "Chat" else
                                  "chats.project_stat({of: r})" if r.type == "Project" else
                                  "chats.library_stat({of: r})", r=r)

    def test_missing_chat_is_not_found(self):
        self.assertEqual(self.fault("chats.chat_stat({of: r})", r=chat("/lisse/c9999")).code, "not_found")

    def test_containment(self):
        self.assertTrue(self.x("resource.within(r, l)", r=chat("/lisse/c0001"), l=LIB))
        self.assertTrue(self.x("resource.within(r, p)", r=chat("/lisse/c0001"), p=R("Project", "/lisse")))
        self.assertFalse(self.x("resource.within(r, p)", r=chat("/lisse/c0001"), p=R("Project", "/cuisine")))

    def test_invalid_input(self):
        r = chat("/lisse/c0001")
        self.assertEqual(self.fault('chats.append({of: r, role: "robot", text: "x"})', r=r).code, "arg")
        self.assertEqual(self.fault('chats.append({of: r, role: "user", text: "  "})', r=r).code, "arg")
        self.assertEqual(self.fault('chats.rename({of: r, title: ""})', r=r).code, "arg")
        self.assertEqual(self.fault('chats.rename({of: r, title: "a\\nb"})', r=r).code, "arg")
        self.assertEqual(self.fault("chats.remove_project({of: p})", p=R("Project", "/lisse")).code, "failed")

    def test_provider_knows_nothing_of_search_or_tags(self):
        with open(os.path.join(CHATS, "provider.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertEqual(re.findall(r"(?i)\bsearch\w*|\bindex\w*|\btags?\b|\btagging\b|metastore|meta\.", src), [])

    def test_readonly_declarations(self):
        # an experience's read runs only read-only operations: every reading operation says it is one
        v = self.app.view(["projects", "lisse", "chats", "Parsing a record type"], 1)["view"]
        kids = {c["id"]: c for c in v["children"]["value"]}
        self.assertEqual(kids["details"]["value"]["$tag"], "ok")


class Freshness(Base):
    """Times move up the tree, so the index's freshness walk (which lists only containers whose time changed) sees
    every change."""

    def test_append_bumps_chat_project_library(self):
        r = chat("/lisse/c0001")
        before = [self.modified(x) for x in (r, R("Project", "/lisse"), LIB)]
        time.sleep(0.01)
        n = self.x('chats.append({of: r, role: "assistant", text: "Done: zygomorphic"})', r=r)
        self.assertEqual(n, 5)
        after = [self.modified(x) for x in (r, R("Project", "/lisse"), LIB)]
        self.assertTrue(all(b > a for a, b in zip(before, after)), (before, after))
        self.assertEqual(self.titles("zygomorphic"), ["Lisse (work)/Parsing a record type"])

    def test_rename_keeps_the_reference(self):
        r = chat("/cuisine/c0014")
        self.assertEqual(self.titles("tatin"), ["Cuisine française/Tarte Tatin"])
        self.x('chats.rename({of: r, title: "Tarte renversée"})', r=r)
        self.assertEqual(self.stat(r)["name"], "Tarte renversée")
        self.assertEqual(self.titles("name:renversee"), ["Cuisine française/Tarte renversée"])
        self.assertEqual(self.titles("name:tatin"), [])
        self.assertEqual(self.titles("tatin"), ["Cuisine française/Tarte renversée"])     # in the transcript

    def test_delete_drops_it(self):
        self.assertEqual(self.titles("chalumeau"), ["Cuisine française/Crème brûlée inratable"])
        self.x("chats.remove({of: r})", r=chat("/cuisine/c0010"))
        self.assertEqual(self.titles("chalumeau"), [])

    def test_new_chat_is_found(self):
        r = self.x('chats.new_chat({of: p, title: "Gâteau basque", text: "cerises noires ou crème pâtissière ?"})',
                   p=R("Project", "/cuisine"))
        self.assertEqual(r.type, "Chat")
        self.assertEqual(self.titles("patissiere"), ["Cuisine française/Gâteau basque"])
        self.assertNotEqual(r, chat("/cuisine/c0030"))

    def test_move_changes_the_path(self):
        to = self.x("chats.move({of: r, to: p})", r=chat("/journal/c0028"), p=R("Project", "/vide"))
        self.assertEqual(to, chat("/vide/c0028"))
        self.assertEqual(self.titles("fier"), ["Vide/Bilan de l'année"])
        self.assertEqual(self.chats_of("journal")[0]["name"], "Lettre à Camille")

    def test_ids_are_never_reused(self):
        self.x("chats.remove({of: r})", r=chat("/lisse/c0009"))
        r = self.x('chats.new_chat({of: p, title: "x"})', p=R("Project", "/lisse"))
        self.assertNotIn(r.ref, [f"/lisse/c{n:04d}" for n in range(1, 31)])

    def test_unicode_titles(self):
        self.x('chats.rename({of: r, title: "日本の旅 ✈ été"})', r=chat("/voyage/c0017"))
        self.assertIn("日本の旅 ✈ été", [c["name"] for c in self.chats_of("voyage")])
        self.assertEqual(self.titles("日本の旅"), ["Voyage au Japon/日本の旅 ✈ été"])
        self.assertIn("Voyage au Japon/日本の旅 ✈ été", self.titles("ete"))
        self.assertEqual(self.titles("すみません"), ["Voyage au Japon/Phrases utiles"])

    def test_big_chat(self):
        r = self.x('chats.new_chat({of: p, title: "Long session"})', p=R("Project", "/lisse"))
        for i in range(400):
            self.x('chats.append({of: r, role: "user", text: t})', r=r, t=f"question {i}\n" + "lorem ipsum " * 40)
        self.x('chats.append({of: r, role: "assistant", text: "the answer is quokka"})', r=r)
        s = self.stat(r)
        self.assertEqual(s["messages"], 401)
        self.assertGreater(s["size"].value, 190000)
        t0 = time.time()
        rs = self.x('indexing.search("quokka", l)', l=LIB)
        self.assertLess(time.time() - t0, 10)
        self.assertEqual([x["title"] for x in rs], ["Lisse (work)/Long session"])
        self.assertEqual(rs[0]["snippet"], "the answer is quokka")
        self.assertEqual(len(self.x("chats.messages({of: r})", r=r)), 401)


class StaleUntilTouched(Base):
    """With the store's default max_age, a search right after a change sees the old index: the experience's
    actions call indexing.touch (glue), a direct provider call doesn't."""
    max_age = "3600"

    def test_direct_change_is_stale_then_touch_fixes_it(self):
        self.assertEqual(self.titles("budget"), ["Voyage au Japon/Budget du voyage",
                                                 "Lisse (work)/Rust borrow checker and the reader"])
        r = chat("/sante/c0024")
        self.x('chats.append({of: r, role: "user", text: "and the budget for running shoes?"})', r=r)
        self.assertNotIn("Santé & sport/Stretching after running", self.titles("budget"))
        self.x("indexing.touch(r)", r=r)
        self.assertIn("Santé & sport/Stretching after running", self.titles("budget"))

    def test_experience_action_is_fresh(self):
        self.titles("budget")
        out = self.app.perform(["projects", "sante", "chats", "Sleep schedule", "reply"],
                               {"text": "what about the budget for a sleep tracker?", "role": "user"})
        self.assertEqual(out["result"], 3)
        self.assertIn("Santé & sport/Sleep schedule", self.titles("budget"))


# ------------------------------------------------------------------------------------------------ search

class Search(Base):
    def test_accents_fold(self):
        self.assertEqual(self.titles("creme brulee"), ["Cuisine française/Crème brûlée inratable"])
        self.assertEqual(self.titles("bœuf"), ["Cuisine française/Bœuf bourguignon"])

    def test_name_field(self):
        self.assertEqual(self.titles("name:ratatouille"), ["Cuisine française/Ratatouille"])
        self.assertEqual(self.titles("name:legumes"), [])
        self.assertEqual(sorted(self.titles("legumes")), ["Cuisine française/Menu de Noël", "Cuisine française/Ratatouille"])

    def test_phrase_and_prefix(self):
        self.assertEqual(self.titles('"quarterly budget"'), ["Lisse (work)/Rust borrow checker and the reader"])
        self.assertIn("Voyage au Japon/Kyoto temples", self.titles("kiyomizu*"))

    def test_project_names_are_searchable(self):
        self.assertIn("Santé & sport", self.titles("sante"))

    def test_under_a_project(self):
        self.assertEqual(self.titles("budget", R("Project", "/voyage")), ["Budget du voyage"])
        self.assertEqual(self.titles("anything", R("Project", "/vide")), [])

    def test_code_is_searchable(self):
        self.assertEqual(self.titles("by_ref"), ["Lisse (work)/Rust borrow checker and the reader"])

    def test_results_carry_the_contract_fields(self):
        r = self.x('indexing.search("chalumeau", l)', l=LIB)[0]
        for k in ["ref", "parent", "path", "name", "kind", "rank", "snippet", "line", "name_match", "content_match",
                  "tags"]:
            self.assertIn(k, r)
        self.assertEqual(r["parent"], R("Project", "/cuisine"))
        self.assertEqual(r["path"], ["Cuisine française", "Crème brûlée inratable"])
        self.assertTrue(r["content_match"])

    def test_searchable_published_for_every_listable(self):
        for under, want in [(LIB, "Voyage au Japon/Kyoto temples"), (R("Project", "/voyage"), "Kyoto temples")]:
            rs = self.x('Extension.flat_map(interfaces.resolve(iface.Searchable, u), d => d.search({query: "fushimi"}))',
                        u=under)
            self.assertEqual(rs, [{"ref": chat("/voyage/c0022"), "title": want}])

    def test_chat_is_not_searchable(self):
        self.assertEqual(self.fault("interfaces.resolve(iface.Searchable, r)", r=chat("/voyage/c0022")).code,
                         "no_implementation")

    def test_tag_rating_comment_fields(self):
        self.tag(chat("/lisse/c0002"), "work", "protocol")
        self.tag(chat("/cuisine/c0016"), "fêtes")
        self.x("tagging.rate(r, 9)", r=chat("/cuisine/c0016"))
        self.x('tagging.comment(r, "pour Mamie")', r=chat("/cuisine/c0011"))
        self.assertEqual(self.titles("tag:work"), ["Lisse (work)/Provider protocol: cancellation"])
        self.assertEqual(self.titles("tag:fetes"), ["Cuisine française/Menu de Noël"])
        self.assertEqual(self.titles("rating:>=8"), ["Cuisine française/Menu de Noël"])
        self.assertEqual(self.titles("comment:mamie"), ["Cuisine française/Pâte à crêpes"])
        self.assertEqual(self.titles("tag:work cancel"), ["Lisse (work)/Provider protocol: cancellation"])
        self.assertEqual(self.titles("tag:work tatin"), [])

    def test_untag_is_seen(self):
        self.tag(chat("/lisse/c0002"), "work")
        self.assertEqual(len(self.titles("tag:work")), 1)
        self.x('tagging.remove(r, "work")', r=chat("/lisse/c0002"))
        self.assertEqual(self.titles("tag:work"), [])

    def test_bad_query(self):
        self.assertEqual(self.fault('indexing.search("rating:>=lots", l)', l=LIB).code, "arg")


# ------------------------------------------------------------------------------------------------ tags

class Tags(Base):
    def test_chats_use_the_sidecar_store(self):
        self.assertEqual(self.x("tagging.where(r)", r=chat("/lisse/c0001")), "store")
        self.tag(chat("/lisse/c0001"), "work")
        with open(os.path.join(self.meta, "store.json"), encoding="utf-8") as f:
            self.assertIn("/lisse/c0001", f.read())

    def test_browse_and_count(self):
        self.tag(chat("/lisse/c0001"), "work", "parser")
        self.tag(chat("/lisse/c0003"), "work")
        self.tag(chat("/cuisine/c0012"), "dîner", "vin")
        self.assertEqual(self.x("tagging.tags_under(l)", l=LIB),
                         [{"tag": "dîner", "count": 1}, {"tag": "parser", "count": 1}, {"tag": "vin", "count": 1},
                          {"tag": "work", "count": 2}])
        self.assertEqual(self.x("tagging.in_use(p)", p=R("Project", "/cuisine")), ["dîner", "vin"])
        self.assertEqual(self.x("tagging.tags_under(p)", p=R("Project", "/vide")), [])

    def test_expressions(self):
        self.tag(chat("/lisse/c0001"), "work", "parser")
        self.tag(chat("/lisse/c0003"), "work", "rust")
        self.tag(chat("/cuisine/c0012"), "big dinner")
        self.x("tagging.rate(r, 10)", r=chat("/cuisine/c0012"))
        refs = lambda e: sorted(x["ref"].ref for x in self.x("tagging.matching(l, e)", l=LIB, e=e))  # noqa: E731
        self.assertEqual(refs("work AND NOT rust"), ["/lisse/c0001"])
        self.assertEqual(refs("rust OR \"big dinner\""), ["/cuisine/c0012", "/lisse/c0003"])
        self.assertEqual(refs("rating>=8"), ["/cuisine/c0012"])
        self.assertEqual(refs("*"), ["/cuisine/c0012", "/lisse/c0001", "/lisse/c0003"])
        self.assertEqual(self.fault('tagging.matching(l, "work AND (")', l=LIB).code, "arg")

    def test_tag_index_published_and_named(self):
        self.tag(chat("/voyage/c0020"), "japon")
        d = self.iface("TagIndex", R("Project", "/voyage"), "tagged")
        self.assertEqual([(e["ref"], e["name"], e["tags"]) for e in d], [(chat("/voyage/c0020"), "Ryokan etiquette",
                                                                         ["japon"])])
        self.assertEqual(self.iface("TagIndex", R("Project", "/lisse"), "tagged"), [])

    def test_tag_index_is_not_needed(self):
        # tagging.tagged falls back to the store's entries under the container: the same answer without it
        self.tag(chat("/voyage/c0020"), "japon")
        self.tag(chat("/lisse/c0001"), "work")
        with_index = sorted(e["ref"].ref for e in self.x("tagging.tagged(l)", l=LIB))
        other = self.make(tagindex=False)
        self.addCleanup(other.close)
        ctx = other.rt.create_context("o", other.rt.run("chats_policies.owner"))
        without = sorted(e["ref"].ref for e in other.rt.execute(other.rt.run("tagging.tagged(l)", {"l": LIB}), ctx))
        self.assertEqual(with_index, without)
        self.assertEqual(with_index, ["/lisse/c0001", "/voyage/c0020"])

    def test_bulk(self):
        refs = [c["ref"] for c in self.chats_of("cuisine")]
        self.x('tagging.add_all(rs, "recette")', rs=refs)
        self.assertEqual(self.x("tagging.tags_under(l)", l=LIB), [{"tag": "recette", "count": 7}])
        self.x('tagging.remove_matching(l, "recette", "recette")', l=LIB)
        self.assertEqual(self.x("tagging.tags_under(l)", l=LIB), [])

    def test_unicode_and_bad_tags(self):
        self.tag(chat("/voyage/c0019"), "日本語", "économie")
        self.assertEqual(self.x("tagging.info(r)", r=chat("/voyage/c0019"))["tags"], ["日本語", "économie"])
        self.assertEqual(self.titles("tag:日本語"), ["Voyage au Japon/Phrases utiles"])
        for bad in ["", "a,b", "a\nb"]:
            self.assertEqual(self.fault("tagging.add(r, t)", r=chat("/voyage/c0019"), t=bad).code, "arg")

    def test_rename_keeps_tags(self):
        r = chat("/lisse/c0004")
        self.tag(r, "policy")
        self.x('chats.rename({of: r, title: "Guest policy"})', r=r)
        self.assertEqual(self.x("tagging.info(r)", r=r)["tags"], ["policy"])
        self.assertEqual(self.titles("tag:policy"), ["Lisse (work)/Guest policy"])

    def test_move_by_the_provider_leaves_tags_behind(self):
        # the store keys references: a reference that changes behind its back leaves an orphan
        old = chat("/lisse/c0004")
        self.tag(old, "policy")
        new = self.x("chats.move({of: r, to: p})", r=old, p=R("Project", "/vide"))
        self.assertEqual(self.x("tagging.info(r)", r=new)["tags"], [])
        self.assertEqual(self.x("tagging.info(r)", r=old)["tags"], ["policy"])     # an orphan in the store
        self.assertEqual(self.x("tagging.tagged(l)", l=LIB), [])        # the published TagIndex drops it
        self.assertEqual(self.orphans_without_tagindex(), [old])        # tagging alone still browses it
        self.x("tagging.move(a, b)", a=old, b=new)                      # the glue
        self.assertEqual([e["ref"] for e in self.x("tagging.tagged(l)", l=LIB)], [new])
        self.assertEqual(self.x("tagging.info(r)", r=old)["tags"], [])

    def orphans_without_tagindex(self):
        other = self.make(tagindex=False)
        self.addCleanup(other.close)
        ctx = other.rt.create_context("o", "auth.allow_all")
        return [e["ref"] for e in other.rt.execute(other.rt.run("tagging.tagged(l)", {"l": LIB}), ctx)]

    def test_delete_by_the_provider_leaves_an_orphan(self):
        r = chat("/lisse/c0004")
        self.tag(r, "policy")
        self.x("chats.remove({of: r})", r=r)
        self.assertEqual(self.x("tagging.tagged(l)", l=LIB), [])
        self.assertEqual(self.orphans_without_tagindex(), [r])
        self.assertEqual(self.titles("tag:policy"), [])         # the index has dropped it


# ------------------------------------------------------------------------------------------------ the experience

class Experience(Base):
    def kids(self, path, depth=1):
        v = self.app.view(path, depth)["view"]
        return {c["id"]: c for c in v["children"]["value"]}

    def test_tree(self):
        top = self.kids([])
        self.assertEqual(sorted(top), ["new-project", "projects", "search", "tags"])
        chat_ = self.kids(["projects", "cuisine", "chats", "Crème brûlée inratable"])
        self.assertEqual(sorted(chat_), ["delete", "details", "messages", "metadata", "move", "rename", "reply",
                                         "transcript"])
        msgs = self.app.page(["projects", "cuisine", "chats", "Crème brûlée inratable", "messages"], {})
        self.assertEqual(msgs["total"], 4)
        self.assertEqual(msgs["items"][0]["key"], "m1")

    def test_empty_project_view(self):
        self.assertEqual(self.app.page(["projects", "vide", "chats"], {})["total"], 0)

    def test_tag_through_the_panel_and_browse(self):
        base = ["projects", "lisse", "chats", "Policy for guests", "metadata"]
        self.app.perform(base + ["add-tag"], {"tag": "work"})
        self.app.perform(base + ["rate"], {"rating": "6"})
        items = self.app.page(["tags", "all"], {})
        self.assertEqual([i["key"] for i in items["items"]], ["work"])
        found = self.app.page(["tags", "all", "work", "items"], {})
        self.assertEqual([i["key"] for i in found["items"]], ["/lisse/c0004"])
        out = self.app.perform(["tags", "find-by-tags"], {"expr": "work AND rating>=6"})
        self.assertEqual([e["name"] for e in out["result"]], ["Policy for guests"])

    def test_search_action_and_last_search(self):
        out = self.app.perform(["search", "search"], {"query": "chalumeau"})
        self.assertEqual([(r["path"], r["tags"]) for r in out["result"]],
                         [("Cuisine française/Crème brûlée inratable", [])])
        self.assertIn("chalumeau", out["result"][0]["snippet"])
        last = self.app.page(["search", "last"], {})
        self.assertEqual([i["key"] for i in last["items"]], ["Cuisine française/Crème brûlée inratable"])
        node = self.kids(["search", "last", "Cuisine française/Crème brûlée inratable"])
        self.assertIn("reply", node)        # the chat's own node: actionable from the results

    def test_move_action_carries_tags(self):
        self.tag(chat("/journal/c0030"), "rêve")
        out = self.app.perform(["projects", "journal", "chats", "Rêves récurrents", "move"], {"project": "sante"})
        self.assertEqual(out["result"], chat("/sante/c0030"))
        self.assertEqual(self.x("tagging.info(r)", r=chat("/sante/c0030"))["tags"], ["rêve"])
        self.assertEqual([e["ref"] for e in self.x("tagging.tagged(l)", l=LIB)], [chat("/sante/c0030")])
        self.assertEqual(self.titles("tag:reve"), ["Santé & sport/Rêves récurrents"])

    def test_delete_action_asks_and_hides_the_orphan(self):
        self.tag(chat("/journal/c0030"), "rêve")
        self.assertEqual(self.titles("train"), ["Journal intime/Rêves récurrents"])
        path = ["projects", "journal", "chats", "Rêves récurrents", "delete"]
        ask = self.app.perform(path, {})                  # the owner's policy asks before removing
        self.assertIn("approval", ask)
        self.app.perform(path, {}, ask["approval"])
        self.assertEqual(self.fault("chats.chat_stat({of: r})", r=chat("/journal/c0030")).code, "not_found")
        self.assertEqual(self.x("tagging.tagged(l)", l=LIB), [])
        self.assertEqual(self.x("tagging.info(r)", r=chat("/journal/c0030"))["tags"], ["rêve"])     # kept
        self.assertEqual(self.titles("train"), [])

    def test_rename_action(self):
        self.app.perform(["projects", "lisse", "chats", "Untitled (c0007)", "rename"], {"title": "Ping pong"})
        self.assertEqual(self.titles("name:ping"), ["Lisse (work)/Ping pong"])
        self.assertIn("Untitled", [c["name"] for c in self.chats_of("lisse")])     # c0008 is alone now

    def test_new_chat_and_project_actions(self):
        p = self.app.perform(["new-project"], {"title": "Été 2027"})["result"]
        self.assertEqual(p, R("Project", "/t-2027"))
        self.app.perform(["projects", "t-2027", "new-chat"], {"title": "Plage", "text": "Biarritz ou Hossegor ?"})
        self.assertEqual(self.titles("hossegor"), ["Été 2027/Plage"])


# ------------------------------------------------------------------------------------------------ policy

class Guest(Base):
    """A guest denied the project `journal`: nothing of it through search, tag browsing, or listing."""

    def setUp(self):
        super().setUp()
        self.tag(chat("/journal/c0027"), "work", "secret")
        self.x("tagging.rate(r, 10)", r=chat("/journal/c0027"))
        self.tag(chat("/lisse/c0001"), "work")
        self.titles("camille")          # the owner indexes first: the store holds the journal

    def test_owner_sees_the_journal(self):
        self.assertEqual(self.titles("camille"), ["Journal intime/Lettre à Camille"])

    def test_search_hides_it(self):
        for q in ["camille", "journal", "intime", "tag:secret", "rating:>=10", "lettre", "72k", "salary"]:
            with self.subTest(q=q):
                self.assertEqual(self.titles(q, ctx=self.guest), [])
        self.assertEqual(self.titles("tag:work", ctx=self.guest), ["Lisse (work)/Parsing a record type"])

    def test_search_under_the_hidden_project(self):
        self.assertEqual(self.titles("camille", R("Project", "/journal"), ctx=self.guest), [])

    def test_searchable_hides_it(self):
        rs = self.x('Extension.flat_map(interfaces.resolve(iface.Searchable, l), d => d.search({query: "café"}))',
                    self.guest, l=LIB)
        self.assertEqual([r["ref"] for r in rs], [chat("/lisse/c0005")])

    def test_tag_browsing_hides_it(self):
        self.assertEqual(self.x("tagging.tags_under(l)", self.guest, l=LIB), [{"tag": "work", "count": 1}])
        self.assertEqual(self.x('tagging.matching(l, "*")', self.guest, l=LIB)[0]["ref"], chat("/lisse/c0001"))
        self.assertEqual(len(self.x('tagging.matching(l, "*")', self.guest, l=LIB)), 1)
        self.assertEqual(self.iface("TagIndex", LIB, "tagged", self.guest)[0]["ref"], chat("/lisse/c0001"))
        self.assertEqual(self.fault("tagging.info(r)", self.guest, r=chat("/journal/c0027")).code, "denied")

    def test_listing_names_it_but_opens_nothing(self):
        # the Library's listing isn't filtered (a filtered one breaks the shared index: FINDINGS.md)
        self.assertIn("journal", [p["slug"] for p in self.x("chats.projects({of: l})", self.guest, l=LIB)])
        self.assertEqual(self.fault("chats.chats({of: p})", self.guest, p=R("Project", "/journal")).code, "denied")

    def test_guest_first_then_owner(self):
        os.environ["XDG_CACHE_HOME"] = os.path.join(self.tmp, "cache2")
        other = self.make()
        self.addCleanup(other.close)
        g = other.rt.create_context("g", other.rt.run('chats_policies.guest(["journal"])'))
        o = other.rt.create_context("o", other.rt.run("chats_policies.owner"))
        q = lambda c: [r["title"] for r in other.rt.execute(other.rt.run('indexing.search("camille", l)',  # noqa
                                                                         {"l": LIB}), c)]
        self.assertEqual(q(g), [])
        self.assertEqual(q(o), ["Journal intime/Lettre à Camille"])
        self.assertEqual(q(g), [])

    def test_guest_writes_nothing(self):
        r = chat("/lisse/c0001")
        self.assertEqual(self.fault('chats.append({of: r, role: "user", text: "x"})', self.guest, r=r).code, "denied")
        self.assertEqual(self.fault('tagging.add(r, "x")', self.guest, r=r).code, "denied")
        self.assertEqual(self.fault('chats.rename({of: r, title: "x"})', self.guest, r=r).code, "denied")

    def test_guest_experience(self):
        app = self.make(who="guest")
        self.addCleanup(app.close)
        keys = [i["key"] for i in app.page(["projects"], {})["items"]]
        self.assertEqual(keys, ["cuisine", "journal", "lisse", "sante", "vide", "voyage"])
        with self.assertRaises(lisse.Fault) as c:
            app.page(["projects", "journal", "chats"], {})
        self.assertEqual(c.exception.code, "denied")
        self.assertEqual(app.perform(["search", "search"], {"query": "camille"})["result"], [])
        self.assertEqual([i["key"] for i in app.page(["tags", "all"], {})["items"]], ["work"])


# ------------------------------------------------------------------------------------------------ files and chats

@unittest.skipUnless(HAS_FS, "cu-fs isn't built")
class Both(Base):
    def make(self, **kw):
        root = os.path.join(self.tmp, "root")
        os.makedirs(os.path.join(root, "docs"), exist_ok=True)
        with open(os.path.join(root, "docs", "budget.txt"), "w") as f:
            f.write("The quarterly budget for 2027\n")
        with open(os.path.join(root, "recette.md"), "w") as f:
            f.write("crème brûlée, notes de Camille\n")
        self.root = os.path.realpath(root)
        kw.setdefault("who", self.who)
        return S.Both(root, self.data, store_dir=self.meta, **kw)

    def setUp(self):
        super().setUp()
        self.owner = self.app.rt.create_context("o", self.app.rt.run("chats_combined.owner(r)", {"r": self.root}))
        self.guest = self.app.rt.create_context("g", self.app.rt.run('chats_combined.guest(r, ["journal"])',
                                                                     {"r": self.root}))

    def test_one_query_finds_files_and_chats(self):
        rs = self.x('chats_combined.results("budget", p)', p=self.app.place)
        self.assertEqual([(r["type"], r["path"]) for r in rs],
                         [("file", "Files/docs/budget.txt"), ("chat", "Chats/Voyage au Japon/Budget du voyage"),
                          ("chat", "Chats/Lisse (work)/Rust borrow checker and the reader")])

    def test_one_tag_browser(self):
        self.tag(R("File", os.path.join(self.root, "recette.md")), "dessert")
        self.tag(chat("/cuisine/c0010"), "dessert")
        self.assertEqual(self.x("tagging.tags_under(p)", p=self.app.place), [{"tag": "dessert", "count": 2}])
        self.assertEqual(self.titles("tag:dessert", self.app.place),
                         ["Files/recette.md", "Chats/Cuisine française/Crème brûlée inratable"])

    def test_mixed_results_are_each_their_own_node(self):
        self.app.perform(["search", "search"], {"query": "brûlée"})
        keys = [i["key"] for i in self.app.page(["search", "last"], {})["items"]]
        self.assertEqual(sorted(keys), ["Chats/Cuisine française/Crème brûlée inratable", "Files/recette.md"])
        f = self.app.view(["search", "last", "Files/recette.md"], 1)["view"]
        c = self.app.view(["search", "last", "Chats/Cuisine française/Crème brûlée inratable"], 1)["view"]
        self.assertIn("edit", [k["id"] for k in f["children"]["value"]])        # the explorer's file node
        self.assertIn("reply", [k["id"] for k in c["children"]["value"]])       # the chat node

    def test_guest_mixed(self):
        self.assertEqual(self.titles("camille", self.app.place, ctx=self.guest), ["Files/recette.md"])
        self.assertEqual(sorted(self.titles("camille", self.app.place)),
                         ["Chats/Journal intime/Lettre à Camille", "Files/recette.md"])

    def test_the_explorers_policy_refuses_chats(self):
        # examples/files/policies.lis compares every id with the root as a path, whatever the type
        p = self.app.rt.create_context("files-owner", self.app.rt.run("policies.owner(r)", {"r": self.root}))
        self.assertEqual(self.fault("chats.chat_stat({of: c})", p, c=chat("/lisse/c0001")).code, "denied")


if __name__ == "__main__":
    unittest.main()
