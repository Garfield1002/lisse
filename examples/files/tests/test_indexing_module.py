"""coreutils/lib/indexing.lis + examples/shared/providers/index.py: the generic indexed search, outside the explorer.

Pure parts (the query language in Lisse, the tokenizer, ranking and snippets in the store), the store itself
(graph, persistence, corruption), and integration over resource types the module never heard of: cu-fs's File, the
notes provider's Note (coreutils/tests/notes_provider.py: no modified times), and an in-process `box` provider whose
ids are records. Tags come from a stub `tagging` module (DictLoader) over an in-process provider, following the
ROUND2.md contract (tagging.info, tagging.tagged), and from the real coreutils/lib/tagging.lis when it is there.

    python3 -m unittest discover -s examples/files/tests -p test_indexing_module.py
    LISSE_BENCH=2000 python3 -m unittest examples/files/tests/test_indexing_module.py -k bench    (numbers)
"""
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
FILES = os.path.dirname(HERE)
REPO = os.path.dirname(os.path.dirname(FILES))
SHARED = os.path.join(REPO, "examples", "shared", "providers")
sys.path[:0] = [REPO, os.path.join(REPO, "coreutils"), SHARED]
import lisse                                            # noqa: E402
from lisse import Provider, RefValue                    # noqa: E402
from lisse.values import Tagged                         # noqa: E402
from lisse.sdk import ProcessProvider                   # noqa: E402
from lsh import lib_loader                              # noqa: E402
import index as store                                   # noqa: E402  (the store's pure parts; main() isn't run)

CU_FS = os.path.join(REPO, "coreutils", "target", "debug", "cu-fs")
NOTES = os.path.join(REPO, "coreutils", "tests", "notes_provider.py")
INDEX = os.path.join(SHARED, "index.py")

TAGGING_STUB = """
let info = r => tg.info({of: r});
let tagged = c => tg.tagged({under: c});
let set = (r, tags) => tg.set({of: r, tags: tags});
let rate = (r, n) => tg.rate({of: r, rating: n});
let comment = (r, text) => tg.comment({of: r, text: text});
"""

ALLOW = lambda r: "allow"                               # noqa: E731


def tag_provider():
    """The stub behind the `tagging` module: a sidecar keyed by reference, for any type."""
    p = Provider("org.test.tg", namespace="tg")
    p.state = {}
    k = lambda r: store.key(r)                          # noqa: E731

    @p.effect(input="{of: Ref}", output="{tags: List<Str>, rating: Int, comment: Str}",
              authorization={"action": "meta.read", "target": "of"}, readonly=True)
    def info(ctx, of):
        d = p.state.get(k(of), {})
        return {"tags": d.get("tags", []), "rating": d.get("rating", 0), "comment": d.get("comment", "")}

    @p.effect(input="{under: Ref}", output="List<{ref: Ref, tags: List<Str>, rating: Int, comment: Str}>",
              authorization={"action": "meta.read", "target": "under"}, readonly=True)
    def tagged(ctx, under):
        return [dict(v, ref=store.unkey(x)) for x, v in sorted(p.state.items())]

    def setter(field):
        def go(ctx, of, **a):
            d = p.state.setdefault(k(of), {"tags": [], "rating": 0, "comment": ""})
            d[field] = list(a.values())[0]
            return None
        return go
    p.effect(name="set", input="{of: Ref, tags: List<Str>}", output="Null",
             authorization={"action": "meta.write", "target": "of"})(setter("tags"))
    p.effect(name="rate", input="{of: Ref, rating: Int}", output="Null",
             authorization={"action": "meta.write", "target": "of"})(setter("rating"))
    p.effect(name="comment", input="{of: Ref, text: Str}", output="Null",
             authorization={"action": "meta.write", "target": "of"})(setter("comment"))
    return p


def box_provider():
    """A provider written for this test: boxes of messages, ids are records ({box} and {box, n}), never paths."""
    p = Provider("org.test.box", namespace="box")
    p.resource_type("Box")
    p.data = {"inbox": {1: ("hello", "Hello Alice\nthe quarterly budget\n"), 2: ("lunch", "lunch at noon?\n")},
              "archive": {7: ("old", "an old budget from 2019\n")}}
    p.times = {"inbox": 100.0, "archive": 100.0, "/": 100.0}
    p.bump = True                                       # a change bumps the box's time (False: like an in-place write)

    def box(of):
        return of.ref.get("box") if isinstance(of.ref, dict) else None

    @p.effect(input="{of: Ref<Box>}", output="Any", authorization={"action": "tree.read", "target": "of"},
              readonly=True)
    def list_(ctx, of):
        if of.ref == {"box": "/"}:
            return [{"ref": RefValue("Box", {"box": b}), "name": b, "kind": "dir"} for b in sorted(p.data)]
        b = box(of)
        return [{"ref": RefValue("Box", {"box": b, "n": n}), "name": t, "kind": "file"}
                for n, (t, _) in sorted(p.data[b].items())]

    @p.effect(input="{of: Ref<Box>}", output="Any", authorization={"action": "entry.read", "target": "of"},
              readonly=True)
    def stat(ctx, of):
        b, n = box(of), of.ref.get("n")
        if n is None:
            if b != "/" and b not in p.data:
                raise lisse.Fault("not_found", "no box")
            return {"kind": "dir", "size": Tagged("unknown", "a box"), "modified": Tagged("known", p.times[b]),
                    "name": b}
        if n not in p.data.get(b, {}):
            raise lisse.Fault("not_found", "no message")
        t, text = p.data[b][n]
        return {"kind": "file", "size": Tagged("known", len(text.encode())), "modified": Tagged("known", 50.0),
                "name": t}

    @p.effect(input="{of: Ref<Box>}", output="Str", authorization={"action": "content.read", "target": "of"},
              readonly=True)
    def get(ctx, of):
        return p.data[box(of)][of.ref["n"]][1]

    p.implements("Box", "cu.tree:Listable", {"list": "list_"})
    p.implements("Box", "cu.entry:Stat", {"stat": "stat"})
    p.implements("Box", "std.content:Readable", {"get": "get"})

    def change(b, n, title=None, text=None, delete=False):
        if delete:
            p.data[b].pop(n)
        else:
            old = p.data[b].get(n, ("", ""))
            p.data[b][n] = (title or old[0], text if text is not None else old[1])
        if p.bump:
            p.times[b] += 1
    p.change = change
    return p


class Env:
    """A runtime with the index store (a process), and whatever providers a test adds."""

    def __init__(self, test, tagging=True, name=None, real_tagging=False):
        self.test = test
        self.name = name or test.tmp
        mods = {} if real_tagging or not tagging else {"tagging": TAGGING_STUB}
        stub = lisse.DictLoader(mods)

        def loader(n):
            if n == "tagging" and not tagging:
                return None
            found = stub(n)
            return found if found is not None else lib_loader(n)
        self.rt = lisse.Runtime(modules=loader)
        self.procs = []
        self.index = self.process([sys.executable, INDEX, self.name])
        self.tg = None
        if tagging and not real_tagging:
            self.tg = tag_provider()
            self.rt.register(self.tg)
        self.policy = ALLOW

    def process(self, argv):
        p = ProcessProvider(argv, stderr=None if os.environ.get("LISSE_DEBUG") else subprocess.DEVNULL)
        self.rt.register(p)
        self.procs.append(p)
        return p

    def close(self):
        for p in self.procs:
            p.close()
        self.procs = []

    def run(self, src, policy=None, **values):
        ctx = self.rt.create_context("t", policy or self.policy)
        v = self.rt.run(src, values)
        return self.rt.execute(v, ctx) if type(v).__name__ in ("Extension", "Plan") or hasattr(v, "steps") else v

    def x(self, src, policy=None, **values):
        """Execute an Extension."""
        return self.rt.execute(self.rt.run(src, values), self.rt.create_context("t", policy or self.policy))

    def search(self, query, under, policy=None, **opts):
        return self.x("indexing.search(q, u, o)", policy, q=query, u=under, o=opts)

    def titles(self, query, under, policy=None, **opts):
        return [r["title"] for r in self.search(query, under, policy, **opts)]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="lisse-indexing-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        old = {k: os.environ.get(k) for k in ("XDG_CACHE_HOME", "LISSE_INDEX_MAX_AGE")}
        os.environ["XDG_CACHE_HOME"] = os.path.join(self.tmp, "cache")
        os.environ["LISSE_INDEX_MAX_AGE"] = "0"         # every search walks (a test sets its own max_age)

        def restore():
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.addCleanup(restore)
        self.envs = []

    def env(self, **kw):
        e = Env(self, **kw)
        self.envs.append(e)
        self.addCleanup(e.close)
        return e


# --------------------------------------------------------------------------------------------- the query language

class Parse(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rt = lisse.Runtime(modules=lib_loader)

    def p(self, q):
        return self.rt.run("indexing.parse(q)", {"q": q})

    def terms(self, q):
        return [(t["field"], t["kind"], t["value"]) for t in self.p(q)["terms"]]

    def filters(self, q):
        return [(f["name"], f["op"], f["n"]) for f in self.p(q)["filters"]]

    def test_words_are_anded_terms(self):
        self.assertEqual(self.terms("cafe  latte"), [("any", "word", "cafe"), ("any", "word", "latte")])

    def test_whitespace_of_every_kind_separates_words(self):
        self.assertEqual(self.terms("a\tb\nc d"), [("any", "word", x) for x in "abcd"])

    def test_empty_whitespace_and_garbage_queries_are_empty(self):
        for q in ("", "   ", "\t\n", '""', '"   "', ":::", "*", "**", ":"):
            self.assertEqual(self.p(q), {"terms": [], "filters": [], "errors": []}, repr(q))

    def test_phrases_and_their_fields(self):
        self.assertEqual(self.terms('"planning meeting" x'), [("any", "phrase", "planning meeting"),
                                                             ("any", "word", "x")])
        self.assertEqual(self.terms('name:"install guide"'), [("name", "phrase", "install guide")])
        self.assertEqual(self.terms('a content:"two words" b'), [("any", "word", "a"),
                                                                 ("content", "phrase", "two words"),
                                                                 ("any", "word", "b")])
        self.assertEqual(self.terms('tag:"to do"'), [("tag", "phrase", "to do")])

    def test_a_one_word_phrase_is_a_word_and_an_unclosed_quote_still_reads(self):
        self.assertEqual(self.terms('"cafe"'), [("any", "word", "cafe")])
        self.assertEqual(self.terms('x "open phrase'), [("any", "word", "x"), ("any", "phrase", "open phrase")])

    def test_prefixes(self):
        self.assertEqual(self.terms("pars* name:conf*"), [("any", "prefix", "pars"), ("name", "prefix", "conf")])

    def test_field_terms(self):
        self.assertEqual(self.terms("name:readme content:install tag:work comment:later"),
                         [("name", "word", "readme"), ("content", "word", "install"), ("tag", "word", "work"),
                          ("comment", "word", "later")])
        self.assertEqual(self.terms("NAME:Readme"), [("name", "word", "Readme")])      # fields are case-blind

    def test_an_unknown_field_or_an_empty_value_is_a_plain_word(self):
        self.assertEqual(self.terms("foo:bar"), [("any", "word", "foo:bar")])
        self.assertEqual(self.terms("name:"), [("any", "word", "name:")])
        self.assertEqual(self.terms("http://x.org"), [("any", "word", "http://x.org")])

    def test_size_units_and_operators(self):
        self.assertEqual(self.filters("size:>1M size:<=10k size:>=2G size:=5 size:7 size:1.5kb size:<3b"),
                         [("size", ">", 1048576), ("size", "<=", 10240), ("size", ">=", 2147483648),
                          ("size", "=", 5), ("size", "=", 7), ("size", "=", 1536), ("size", "<", 3)])

    def test_ages(self):
        self.assertEqual(self.filters("modified:<7d modified:>2w modified:<3h modified:<1y modified:<30min"),
                         [("modified", "<", 604800), ("modified", ">", 1209600), ("modified", "<", 10800),
                          ("modified", "<", 31536000), ("modified", "<", 1800)])

    def test_ratings(self):
        self.assertEqual(self.filters("rating:>=4 rating:8 rating:<2"),
                         [("rating", ">=", 4), ("rating", "=", 8), ("rating", "<", 2)])

    def test_type_and_ext_filters(self):
        self.assertEqual([(f["name"], f["value"]) for f in self.p("type:code kind:dir ext:md,txt")["filters"]],
                         [("type", "code"), ("kind", "dir"), ("ext", "md,txt")])

    def test_malformed_measures_are_errors_not_guesses(self):
        for q, what in (("size:>x", "size"), ("rating:>=four", "rating"), ("modified:<7q", "modified"),
                        ("size:>", "size"), ("size:1.2.3", "size"), ("rating:>=-1", "rating")):
            p = self.p(q)
            self.assertEqual(p["filters"], [], q)
            self.assertEqual(len(p["errors"]), 1, q)
            self.assertTrue(p["errors"][0].startswith(what + ":"), q)

    def test_unicode_is_kept_as_written(self):
        self.assertEqual(self.terms("Café naïve 東京 émoji🙂"), [("any", "word", "Café"), ("any", "word", "naïve"),
                                                                 ("any", "word", "東京"), ("any", "word", "émoji🙂")])


class Tokens(unittest.TestCase):
    def test_folding_case_and_accents(self):
        self.assertEqual(store.tokens("Café NAÏVE Réunion"), ["cafe", "naive", "reunion"])

    def test_camel_case_gives_its_parts(self):
        self.assertEqual(store.tokens("parseConfig"), ["parseconfig", "parse", "config"])
        self.assertEqual(store.tokens("HTTPServer"), ["httpserver", "http", "server"])
        self.assertEqual(store.tokens("UserService2"), ["userservice2", "user", "service", "2"])

    def test_snake_case_and_punctuation_split(self):
        self.assertEqual(store.tokens("get_user_name(x)"), ["get", "user", "name", "x"])
        self.assertEqual(store.tokens("a-b.c/d"), ["a", "b", "c", "d"])

    def test_non_latin_words(self):
        self.assertEqual(store.tokens("東京 Москва"), ["東京", "москва"])

    def test_snippet_line_and_truncation(self):
        text = "one\ntwo\n" + "x " * 200 + "needle\nneedle again\n"
        ok, in_name, line, snip = store.text_match("f", text, [{"field": "any", "kind": "word", "value": "needle"}])
        self.assertEqual((ok, line), (True, 3))
        self.assertEqual(len(snip), 160)
        self.assertTrue(snip.endswith("..."))
        # the line holding the most terms wins over the first one
        ok, _, line, snip = store.text_match("f", "alpha\nbeta\nalpha beta\n",
                                             [{"field": "any", "kind": "word", "value": "alpha"},
                                              {"field": "any", "kind": "word", "value": "beta"}])
        self.assertEqual((line, snip), (3, "alpha beta"))

    def test_phrases_check_order_and_field(self):
        t = [{"field": "any", "kind": "phrase", "value": "planning meeting"}]
        self.assertTrue(store.text_match("x", "the planning meeting\n", t)[0])
        self.assertFalse(store.text_match("x", "the meeting planning\n", t)[0])
        n = [{"field": "name", "kind": "phrase", "value": "install guide"}]
        self.assertTrue(store.text_match("Install Guide.md", "", n)[0])
        self.assertFalse(store.text_match("guide.md", "install guide", n)[0])


class StoreGraph(unittest.TestCase):
    """The store as a Python object: several containers, one entry in two of them, persistence, corruption."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="lisse-store-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        store.S = self.s = store.Store(self.dir)

    def put(self, ref, parent, name, text=None, kind="file"):
        e = {"ref": ref, "parent": parent, "name": name, "kind": kind, "size": 1, "modified": 1.0,
             "state": "text" if text is not None else "none"}
        if text is not None:
            e["text"] = text
        store._put(e)

    def test_one_entry_in_two_containers_survives_one_of_them(self):
        a, b, x = RefValue("T", ["a"]), RefValue("T", ["b"]), RefValue("T", {"blob": 1})
        self.put(a, RefValue("T", ["/"]), "a", kind="dir")
        self.put(b, RefValue("T", ["/"]), "b", kind="dir")
        self.put(x, a, "x-in-a", "shared words")
        self.put(x, b, "x-in-b", "shared words")
        self.assertEqual(self.s.under(store.key(a))[store.key(x)][0], ["x-in-a"])
        self.assertEqual(self.s.under(store.key(b))[store.key(x)][0], ["x-in-b"])
        self.s.unlink(store.key(a), store.key(x))
        self.assertIn(store.key(x), self.s.entries)            # still in b
        self.assertNotIn(store.key(x), self.s.under(store.key(a)))
        self.s.unlink(store.key(b), store.key(x))
        self.assertNotIn(store.key(x), self.s.entries)         # in no container: gone, and its words too
        self.assertNotIn("shared", self.s.content_post)

    def test_dropping_a_container_drops_what_only_it_held(self):
        root, d, f = RefValue("T", "r"), RefValue("T", "d"), RefValue("T", "f")
        self.put(d, root, "d", kind="dir")
        self.put(f, d, "f", "deep")
        self.s.remove(store.key(d))
        self.assertEqual(self.s.entries, {})
        self.assertEqual(self.s.under(store.key(root)), {})

    def test_ids_of_any_shape_round_trip(self):
        for i in ("p", 3, 2.5, True, None, ["a", 1], {"k": [1, {"z": None}]}, RefValue("Other", "x")):
            r = RefValue("T", i)
            back = store.unkey(store.key(r))
            self.assertEqual((back.type, store.key(back)), ("T", store.key(r)), i)

    def test_a_renamed_name_replaces_the_old_edge(self):
        root, f, g = RefValue("T", "r"), RefValue("T", "f"), RefValue("T", "g")
        self.put(f, root, "same", "one")
        self.put(g, root, "same", "two")                        # another entry now has that name
        self.assertNotIn(store.key(f), self.s.entries)
        self.assertEqual(list(self.s.kids[store.key(root)].values()), [store.key(g)])

    def test_persistence_and_corruption_recovery(self):
        root, f = RefValue("T", "r"), RefValue("T", "f")
        self.put(f, root, "kept", "persisted words")
        self.s.sources[store.key(root)] = 1.0
        self.s.save()
        again = store.Store(self.dir)
        self.assertEqual(set(again.entries), {store.key(f)})
        self.assertIn("persisted", again.content_post)
        self.assertIsNone(again.recovered)
        for bad in ("{not json", '{"format": 3, "dirs": 5}', "[]", '{"format": 3}', "\x00\x01", ""):
            with open(os.path.join(self.dir, "index.json"), "w") as fh:
                fh.write(bad)
            s = store.Store(self.dir)
            self.assertEqual((s.entries, s.sources), ({}, {}), bad)
            self.assertTrue(s.recovered, bad)
        with open(os.path.join(self.dir, "index.json"), "w") as fh:
            json.dump({"format": 1, "entries": {}}, fh)
        self.assertIn("older format", store.Store(self.dir).recovered)


# --------------------------------------------------------------------------------------------- over providers

@unittest.skipUnless(os.path.exists(CU_FS), "cu-fs not built")
class Files(Base):
    def setUp(self):
        super().setUp()
        self.root = os.path.join(self.tmp, "root")
        files = {"a/one.txt": "alpha bravo\n", "a/sub/two.md": "alpha charlie\n", "b/three.txt": "alpha delta\n",
                 "b/four.bin": b"alpha\x00\x01", "b/big.txt": "alpha " * 100, "a/.hidden": "alpha\n"}
        for rel, data in files.items():
            p = os.path.join(self.root, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(data if isinstance(data, bytes) else data.encode())
        self.e = self.env()
        self.e.process([CU_FS, self.root])
        self.A, self.B = RefValue("File", self.root + "/a"), RefValue("File", self.root + "/b")

    def test_two_containers_side_by_side(self):
        e = self.e
        self.assertEqual(sorted(e.titles("alpha", self.A)), ["one.txt", "sub/two.md"])
        self.assertEqual(sorted(e.titles("alpha", self.B)), ["big.txt", "three.txt"])
        # indexing b didn't clobber a, and neither is visible from the other
        self.assertEqual(sorted(e.titles("alpha", self.A, max_age=3600)), ["one.txt", "sub/two.md"])
        self.assertEqual(e.titles("delta", self.A, max_age=3600), [])
        st = e.x("index.status({})")
        self.assertEqual(st["sources"], 2)

    def test_a_container_inside_another_shares_its_entries(self):
        e = self.e
        top = RefValue("File", self.root)
        self.assertEqual(sorted(e.titles("alpha", top)), ["a/one.txt", "a/sub/two.md", "b/big.txt", "b/three.txt"])
        n = e.x("index.status({})")["entries"]
        self.assertEqual(e.titles("charlie", self.A), ["sub/two.md"])
        self.assertEqual(e.x("index.status({})")["entries"], n)     # the same entries, not copies
        # paths from a base above the scope
        self.assertEqual(e.titles("charlie", self.A, base=top), ["a/sub/two.md"])

    def test_binary_large_and_hidden(self):
        e = self.e
        rows = {r["title"]: r for r in e.search("alpha", self.B, max_text=200)}
        self.assertEqual(sorted(rows), ["three.txt"])                 # big.txt (600 bytes) by name only
        self.assertEqual(e.titles("type:binary", self.B), ["four.bin"])
        self.assertEqual(e.titles("hidden", self.A), [])              # dotfiles: not indexed
        e.x("indexing.refresh(a, true, {skip: n => false})", a=self.A)       # another skip rule: dotfiles too
        self.assertEqual(e.titles("hidden", self.A, max_age=3600), [".hidden"])

    def test_freshness_policy_and_touch(self):
        e = self.e
        self.assertEqual(e.titles("alpha", self.A, max_age=3600), ["one.txt", "sub/two.md"])
        with open(os.path.join(self.root, "a", "new.txt"), "w") as f:
            f.write("echo foxtrot\n")
        # walked less than max_age ago: not seen yet (the trade for fast searches)
        self.assertEqual(e.titles("foxtrot", self.A, max_age=3600), [])
        # touch the container: read again now
        self.assertEqual(e.x("indexing.touch(a)", a=self.A), 1)
        self.assertEqual(e.titles("foxtrot", self.A, max_age=3600), ["new.txt"])
        # an in-place write keeping the folder's time: the file itself is touched
        p = os.path.join(self.root, "a", "new.txt")
        st = os.stat(os.path.join(self.root, "a"))
        with open(p, "w") as f:
            f.write("golf hotel\n")
        os.utime(os.path.join(self.root, "a"), ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertEqual(e.titles("golf", self.A, max_age=0), [])     # the walk trusts the folder's time
        self.assertEqual(e.x("indexing.touch(f)", f=RefValue("File", p)), 1)
        self.assertEqual(e.titles("golf", self.A, max_age=3600), ["new.txt"])
        self.assertEqual(e.titles("foxtrot", self.A, max_age=3600), [])

    def test_add_edit_rename_delete_between_searches(self):
        e = self.e
        d = os.path.join(self.root, "a")
        self.assertEqual(e.titles("bravo", self.A), ["one.txt"])
        with open(os.path.join(d, "one.txt.tmp"), "w") as f:            # an edit as cu-fs does it: rename over
            f.write("kilo\n")
        os.replace(os.path.join(d, "one.txt.tmp"), os.path.join(d, "one.txt"))
        self.assertEqual(e.titles("bravo", self.A), [])
        self.assertEqual(e.titles("kilo", self.A), ["one.txt"])
        os.rename(os.path.join(d, "one.txt"), os.path.join(d, "uno.txt"))
        self.assertEqual(e.titles("kilo", self.A), ["uno.txt"])
        os.rename(os.path.join(d, "sub"), os.path.join(d, "moved"))      # a folder: its contents follow
        self.assertEqual(e.titles("charlie", self.A), ["moved/two.md"])
        shutil.rmtree(os.path.join(d, "moved"))
        os.remove(os.path.join(d, "uno.txt"))
        self.assertEqual(e.titles("kilo", self.A), [])
        self.assertEqual(e.titles("charlie", self.A), [])
        self.assertEqual(e.titles("type:dir", self.A), [])

    def test_a_type_with_its_own_search_keeps_it(self):
        """cu-fs implements Searchable for File explicitly (fs.search): it wins over the store's wildcard."""
        d = self.e.x('interfaces.resolve(iface.Searchable, a)', a=self.A)
        got = self.e.x('Extension.flat_map(interfaces.resolve(iface.Searchable, a), d => d.search({query: "alpha"}))',
                       a=self.A)
        # fs.search's titles: absolute paths, dotfiles included, the whole root (a domain search ignores `of`)
        self.assertIn(self.root + "/a/.hidden", [x["title"] for x in got])
        self.assertIn(self.root + "/b/three.txt", [x["title"] for x in got])
        self.assertEqual(set(d), {"search"})

    def test_bad_queries(self):
        e = self.e
        with self.assertRaises(lisse.Fault) as c:
            e.search("size:>lots", self.A)
        self.assertEqual(c.exception.code, "arg")
        self.assertEqual(e.search("   ", self.A), [])
        self.assertEqual(e.search('""', self.A), [])

    def test_persistence_across_restarts(self):
        e = self.e
        self.assertEqual(e.titles("bravo", self.A), ["one.txt"])
        e.close()
        e2 = self.env(name=e.name)
        e2.process([CU_FS, self.root])
        # no walk needed (walked just now): the store answers from disk
        self.assertEqual(e2.titles("bravo", self.A, max_age=3600), ["one.txt"])
        self.assertTrue(os.path.exists(e2.x("index.status({})")["store"]))
        self.assertFalse(any(n.endswith(".json") for _, _, ns in os.walk(self.root) for n in ns))

    def test_a_corrupt_store_is_rebuilt(self):
        e = self.e
        e.titles("bravo", self.A)
        path = e.x("index.status({})")["store"]
        e.close()
        with open(path, "w") as f:
            f.write('{"format": 3, "entries": {"x": ')
        e2 = self.env(name=e.name)
        e2.process([CU_FS, self.root])
        self.assertIn("rebuilt", e2.x("index.status({})")["recovered"])
        self.assertEqual(e2.titles("bravo", self.A, max_age=3600), ["one.txt"])     # walked: never walked


@unittest.skipUnless(os.path.exists(CU_FS), "cu-fs not built")
class Ranking(Base):
    def setUp(self):
        super().setUp()
        self.root = os.path.join(self.tmp, "r")
        os.makedirs(self.root)
        docs = {"budget.txt": "nothing here\n", "notes.txt": "budget budget budget\nbudget\n",
                "misc.txt": "a budget line\n", "budget-2026-plan.txt": "plan\n"}
        for n, t in docs.items():
            with open(os.path.join(self.root, n), "w") as f:
                f.write(t)
        self.e = self.env()
        self.e.process([CU_FS, self.root])
        self.R = RefValue("File", self.root)

    def test_whole_name_then_name_then_term_frequency(self):
        rows = self.e.search("budget", self.R)
        self.assertEqual([r["title"] for r in rows], ["budget.txt", "budget-2026-plan.txt", "notes.txt", "misc.txt"])
        self.assertEqual([r["rank"] for r in rows], [1, 2, 3, 4])
        self.assertTrue(all(rows[i]["score"] >= rows[i + 1]["score"] for i in range(3)))
        self.assertEqual((rows[2]["line"], rows[2]["snippet"]), (1, "budget budget budget"))
        self.assertEqual((rows[0]["name_match"], rows[0]["content_match"]), (True, False))

    def test_limit(self):
        self.assertEqual(len(self.e.search("budget", self.R, limit=2)), 2)
        self.assertEqual(len(self.e.search("budget", self.R, limit=0)), 0)


class Boxes(Base):
    """A provider with record ids and no paths at all."""

    def setUp(self):
        super().setUp()
        self.e = self.env()
        self.box = box_provider()
        self.e.rt.register(self.box)
        self.TOP = RefValue("Box", {"box": "/"})

    def test_record_ids_and_paths_from_names(self):
        rows = self.e.search("budget", self.TOP)
        self.assertEqual(sorted(r["title"] for r in rows), ["archive/old", "inbox/hello"])
        hello = next(r for r in rows if r["title"] == "inbox/hello")
        self.assertEqual(hello["ref"].ref, {"box": "inbox", "n": 1})
        self.assertEqual(hello["parent"].ref, {"box": "inbox"})
        self.assertEqual((hello["line"], hello["snippet"]), (2, "the quarterly budget"))

    def test_changes_through_the_provider_between_searches(self):
        e, b = self.e, self.box
        self.assertEqual(e.titles("noon", self.TOP), ["inbox/lunch"])
        b.change("inbox", 2, title="dinner", text="dinner at eight\n")             # rename and edit
        self.assertEqual(e.titles("noon", self.TOP), [])
        self.assertEqual(e.titles("eight", self.TOP), ["inbox/dinner"])
        b.change("inbox", 3, title="new", text="brand new message\n")             # add
        self.assertEqual(e.titles("brand", self.TOP), ["inbox/new"])
        b.change("inbox", 3, delete=True)                                         # delete
        self.assertEqual(e.titles("brand", self.TOP), [])

    def test_a_provider_whose_times_dont_change_needs_touch(self):
        e, b = self.e, self.box
        b.bump = False
        self.assertEqual(e.titles("noon", self.TOP), ["inbox/lunch"])
        b.change("inbox", 2, text="tea at five\n")
        self.assertEqual(e.titles("tea", self.TOP), [])             # the walk trusted the box's time
        e.x("indexing.touch(r)", r=RefValue("Box", {"box": "inbox", "n": 2}))
        self.assertEqual(e.titles("tea", self.TOP), ["inbox/lunch"])
        b.change("inbox", 9, title="later", text="later on\n")
        e.x("indexing.refresh(r, true)", r=self.TOP)                # or reindex
        self.assertEqual(e.titles("later", self.TOP), ["inbox/later"])

    def test_no_leak_through_a_denied_box(self):
        e = self.e
        e.titles("budget", self.TOP)                                 # indexed by an allowed caller
        no_archive = lambda r: "deny" if any(isinstance(x.ref, dict) and x.ref.get("box") == "archive"    # noqa
                                              for x in r["resources"]) else "allow"
        for q in ("budget", "old", "2019", "type:file", "name:old", '"old budget"', "budg*"):
            self.assertFalse(any(t.startswith("archive") for t in e.titles(q, self.TOP, no_archive)), q)
        self.assertEqual(sorted(e.titles("budget", self.TOP)), ["archive/old", "inbox/hello"])

    def test_searchable_composite_for_a_type_with_no_search(self):
        """The store declares a composite `search` and implements_any(cu.tree:Listable, std.search:Searchable): a
        type registered after it (box) is covered."""
        e = self.e
        got = e.x('Extension.flat_map(interfaces.resolve("std.search:Searchable", r), d => d.search({query: "noon"}))',
                  r=self.TOP)
        self.assertEqual([(x["ref"].type, x["ref"].ref, x["title"]) for x in got],
                         [("Box", {"box": "inbox", "n": 2}, "inbox/lunch")])
        # checked against the catalogue's shape (an interface value, not just its id)
        got = e.x('Extension.flat_map(interfaces.resolve(iface.Searchable, r), d => d.search({query: "budget"}))',
                  r=self.TOP)
        self.assertEqual(sorted(x["title"] for x in got), ["archive/old", "inbox/hello"])


class Tags(Base):
    def setUp(self):
        super().setUp()
        self.e = self.env()
        self.box = box_provider()
        self.e.rt.register(self.box)
        self.TOP = RefValue("Box", {"box": "/"})
        self.hello = RefValue("Box", {"box": "inbox", "n": 1})
        self.lunch = RefValue("Box", {"box": "inbox", "n": 2})
        self.old = RefValue("Box", {"box": "archive", "n": 7})
        e = self.e
        e.x('tagging.set(r, ["Work", "urgent"])', r=self.hello)
        e.x("tagging.rate(r, 8)", r=self.hello)
        e.x('tagging.comment(r, "reply before Friday")', r=self.hello)
        e.x('tagging.set(r, ["work"])', r=self.old)
        e.x("tagging.rate(r, 3)", r=self.old)

    def test_tag_rating_comment_fields(self):
        e = self.e
        self.assertEqual(sorted(e.titles("tag:work", self.TOP)), ["archive/old", "inbox/hello"])   # case-blind
        self.assertEqual(e.titles("tag:urgent", self.TOP), ["inbox/hello"])
        self.assertEqual(e.titles("rating:>=4", self.TOP), ["inbox/hello"])
        self.assertEqual(sorted(e.titles("rating:<5", self.TOP)),
                         ["archive", "archive/old", "inbox", "inbox/lunch"])       # untagged containers too
        self.assertEqual(sorted(e.titles("rating:<5 type:file", self.TOP)), ["archive/old", "inbox/lunch"])
        self.assertEqual(e.titles("rating:=3", self.TOP), ["archive/old"])
        self.assertEqual(e.titles("comment:friday", self.TOP), ["inbox/hello"])
        self.assertEqual(e.titles("tag:work rating:>=4 budget", self.TOP), ["inbox/hello"])
        self.assertEqual(sorted(e.titles("tag:wo*", self.TOP)), ["archive/old", "inbox/hello"])
        self.assertEqual(e.titles("urgent", self.TOP), ["inbox/hello"])      # a plain word finds a tag too
        r = e.search("tag:urgent", self.TOP)[0]
        self.assertEqual((r["tags"], r["rating"], r["comment"], r["field_match"]),
                         (["urgent", "Work"], 8, "reply before Friday", True))

    def test_tag_changes_are_seen_at_the_next_walk(self):
        e = self.e
        self.assertEqual(e.titles("tag:urgent", self.TOP), ["inbox/hello"])
        e.x('tagging.set(r, ["urgent"])', r=self.lunch)
        e.x('tagging.set(r, [])', r=self.hello)
        self.assertEqual(e.titles("tag:urgent", self.TOP), ["inbox/lunch"])
        # a cached search (max_age) doesn't see it until touched
        e.x('tagging.set(r, ["urgent"])', r=self.old)
        self.assertEqual(e.titles("tag:urgent", self.TOP, max_age=3600), ["inbox/lunch"])
        e.x("indexing.touch(r)", r=self.old)
        self.assertEqual(sorted(e.titles("tag:urgent", self.TOP, max_age=3600)), ["archive/old", "inbox/lunch"])

    def test_a_caller_who_may_not_read_metadata_gets_no_tags(self):
        e = self.e
        e.titles("budget", self.TOP)
        no_meta = lambda r: "deny" if r["action"] == "meta.read" else "allow"      # noqa: E731
        for q in ("tag:work", "rating:>=1", "comment:friday", "urgent", "tag:wo*"):
            self.assertEqual(e.titles(q, self.TOP, no_meta), [], q)
        rows = e.search("budget", self.TOP, no_meta)
        self.assertTrue(rows)
        self.assertTrue(all((r["tags"], r["rating"], r["comment"]) == ([], 0, "") for r in rows))

    def test_without_a_tagging_module_search_still_works(self):
        e = self.env(tagging=False, name=os.path.join(self.tmp, "other"))
        e.rt.register(box_provider())
        self.assertEqual(sorted(e.titles("budget", self.TOP)), ["archive/old", "inbox/hello"])
        self.assertEqual(e.titles("tag:work", self.TOP), [])


@unittest.skipUnless(os.path.exists(NOTES), "no notes provider")
class Notes(Base):
    """The Note type (coreutils/tests/notes_provider.py): no modified times at all, so every walk lists it again."""

    def setUp(self):
        super().setUp()
        self.e = self.env()
        self.e.process([sys.executable, NOTES])
        self.TOP = RefValue("Note", "/")

    def test_search_and_paths(self):
        e = self.e
        self.assertEqual(sorted(e.titles("alpha", self.TOP)), ["secret/key", "work/deep/x", "work/plan"])
        self.assertEqual(e.titles("cafe", self.TOP), ["todo"])                   # "café" in the text
        r = e.search("cafe", self.TOP)[0]
        self.assertEqual((r["line"], r["snippet"]), (3, "fix the café sign"))
        self.assertEqual(e.titles("type:binary", self.TOP), ["bin"])
        self.assertEqual(sorted(e.titles("type:dir", self.TOP)), ["empty", "secret", "work", "work/deep"])
        self.assertEqual(sorted(e.titles("alpha", RefValue("Note", "/work"))), ["deep/x", "plan"])

    def test_notes_are_searchable_through_the_interface(self):
        got = self.e.x('Extension.flat_map(interfaces.resolve(iface.Searchable, r), d => d.search({query: "alpha"}))',
                       r=self.TOP)
        self.assertEqual(sorted(x["title"] for x in got), ["secret/key", "work/deep/x", "work/plan"])
        denied = lambda r: "deny" if any(str(x.ref).startswith("/secret") for x in r["resources"]) else "allow"  # noqa
        got = self.e.x('Extension.flat_map(interfaces.resolve(iface.Searchable, r), d => d.search({query: "alpha"}))',
                       denied, r=self.TOP)
        self.assertEqual(sorted(x["title"] for x in got), ["work/deep/x", "work/plan"])

    def test_writes_through_the_providers_own_actions(self):
        e = self.e
        self.assertEqual(e.titles("zulu", self.TOP), [])
        e.x('Extension.flat_map(notes.create({of: ref("Note", "/work/z")}), w => do Extension {'
            ' _ <- w.write("zulu yankee"); <- w.close() })')
        self.assertEqual(e.titles("zulu", self.TOP), ["work/z"])
        e.x('Extension.flat_map(notes.create({of: ref("Note", "/work/z")}), w => do Extension {'
            ' _ <- w.write("xray only"); <- w.close() })')
        self.assertEqual(e.titles("zulu", self.TOP), [])                         # same size? no: times unknown
        self.assertEqual(e.titles("xray", self.TOP), ["work/z"])
        e.x('notes.remove({of: ref("Note", "/work/z")})')
        self.assertEqual(e.titles("xray", self.TOP), [])

    def test_a_denied_subtree_never_leaks(self):
        e = self.e
        self.assertIn("secret/key", e.titles("hunter2", self.TOP))               # indexed by the owner
        guest = lambda r: "deny" if any(x.ref == "/secret" or str(x.ref).startswith("/secret/")      # noqa: E731
                                        for x in r["resources"]) else "allow"
        for q in ("hunter2", "key", "alpha", "secret", "type:dir", "name:key", '"hunter2 alpha"', "hunt*"):
            self.assertFalse(any(t.startswith("secret") for t in e.titles(q, self.TOP, guest)), q)
        names_only = lambda r: "deny" if r["action"] == "content.read" and any(                       # noqa
            str(x.ref).startswith("/secret/") for x in r["resources"]) else "allow"
        rows = e.search("key", self.TOP, names_only)
        self.assertEqual([(r["title"], r["content_match"], r["snippet"]) for r in rows], [("secret/key", False, "")])
        self.assertEqual(e.titles("hunter2", self.TOP, names_only), [])
        # the guests' searches didn't degrade the owner's index
        self.assertIn("secret/key", e.titles("hunter2", self.TOP))


METASTORE = os.path.join(SHARED, "metastore.py")
REAL_TAGGING = os.path.exists(os.path.join(REPO, "coreutils", "lib", "tagging.lis")) and os.path.exists(METASTORE)


@unittest.skipUnless(REAL_TAGGING and os.path.exists(NOTES), "no coreutils/lib/tagging.lis or metastore yet")
class RealTagging(Base):
    """The real tagging module (coreutils/lib/tagging.lis) and its sidecar store (examples/shared/providers/
    metastore.py), over Notes (no Tagged of their own: the store keeps their tags)."""

    def setUp(self):
        super().setUp()
        self.e = self.env(real_tagging=True)
        self.e.process([sys.executable, NOTES])
        self.e.process([sys.executable, METASTORE, "--dir", os.path.join(self.tmp, "meta")])
        self.TOP = RefValue("Note", "/")
        self.plan, self.todo = RefValue("Note", "/work/plan"), RefValue("Note", "/todo")

    def test_fields_through_the_real_module(self):
        e = self.e
        e.x('tagging.set(r, ["Work", "q3"])', r=self.plan)
        e.x("tagging.rate(r, 6)", r=self.plan)
        e.x('tagging.comment(r, "ask Bob first")', r=self.todo)
        self.assertEqual(e.titles("tag:work", self.TOP), ["work/plan"])
        self.assertEqual(e.titles("rating:>=6", self.TOP), ["work/plan"])
        self.assertEqual(e.titles("comment:bob", self.TOP), ["todo"])
        self.assertEqual(e.titles("q3 alpha", self.TOP), ["work/plan"])          # a word in a tag, one in the text

    def test_tag_changes_are_synced_by_the_next_walk(self):
        e = self.e
        e.x('tagging.set(r, ["red"])', r=self.plan)
        self.assertEqual(e.titles("tag:red", self.TOP), ["work/plan"])
        e.x('tagging.remove(r, "red")', r=self.plan)
        e.x('tagging.add(r, "red")', r=self.todo)
        self.assertEqual(e.titles("tag:red", self.TOP), ["todo"])
        e.x('tagging.comment(r, "")', r=self.todo)
        self.assertEqual(e.titles("comment:bob", self.TOP), [])

    def test_a_guest_refused_meta_read_gets_no_tags(self):
        e = self.e
        e.x('tagging.set(r, ["crimson"])', r=self.plan)
        self.assertEqual(e.titles("crimson", self.TOP), ["work/plan"])
        no_meta = lambda r: "deny" if r["action"] == "meta.read" else "allow"      # noqa: E731
        self.assertEqual(e.titles("tag:crimson", self.TOP, no_meta), [])
        self.assertEqual(e.titles("crimson", self.TOP, no_meta), [])
        self.assertEqual([r["tags"] for r in e.search("alpha", self.TOP, no_meta)], [[], [], []])
        # its walks (max_age 0: every search walks) didn't clear what the owner's index holds
        self.assertEqual(e.titles("crimson", self.TOP, max_age=3600), ["work/plan"])
        only_plan_hidden = lambda r: "deny" if r["action"] == "meta.read" and any(                    # noqa: E731
            x.ref == "/work/plan" for x in r["resources"]) else "allow"
        self.assertEqual(e.titles("q", self.TOP, only_plan_hidden), [])
        self.assertEqual(e.titles("crimson", self.TOP, max_age=3600), ["work/plan"])      # no walk: as it was

    def test_generic_result_nodes(self):
        e = self.e
        rows = e.search("cafe", self.TOP)
        from lisse import ux
        ctx = e.rt.create_context("t", ALLOW)
        # an Extension giving the node (no std.ux:Experience for Note: the generic one)
        node = e.rt.execute(e.rt.run("indexing.result_node(r)", {"r": rows[0]}), context=ctx)
        fe = ux.Frontend(e.rt, ctx, node)
        v = ux.plain(fe.view(node, [], 2))
        kids = {c["id"]: c for c in v["children"]["value"]}
        self.assertLessEqual({"match", "details", "content", "tags", "rating", "metadata"}, set(kids))
        self.assertEqual(v["title"], "todo")
        self.assertEqual(kids["match"]["value"]["value"]["where"], "line 3")
        self.assertEqual(kids["tags"]["value"]["value"], [])
        # the notes provider doesn't declare its reads readonly, so an experience may not read them (spec/ux.md §1)
        self.assertEqual(kids["content"]["value"]["value"]["code"], "denied")
        # the metadata actions work on a Note through the sidecar store
        fe.perform(fe.resolve(["metadata", "add-tag"])["node"], {"tag": "shop"})
        self.assertEqual(e.x("tagging.info(r)", r=rows[0]["ref"])["tags"], ["shop"])
        self.assertEqual(e.titles("tag:shop", self.TOP), ["todo"])


# --------------------------------------------------------------------------------------------- the numbers

def corpus(root, n, seed=7):
    """n files of ~2 KB in n/20 folders (111 for 2000): code, notes, a few binaries."""
    rnd = random.Random(seed)
    vocab = ["alpha", "beta", "gamma", "delta", "café", "naïve", "réunion", "buffer", "parser", "client", "server",
             "index", "query", "token", "planning", "meeting", "budget", "invoice", "kernel", "module"] + \
            [f"w{i}" for i in range(2000)]
    for i in range(n):
        d = os.path.join(root, f"d{i // 20 % 10}", f"sub{i // 20}")
        os.makedirs(d, exist_ok=True)
        kind = i % 10
        name = ["note{}.md", "userService{}.py", "http_client_{}.rs", "data{}.bin", "todo{}.txt"][kind % 5].format(i)
        data = bytes(rnd.getrandbits(8) for _ in range(2048)) if kind == 3 else \
            "\n".join(" ".join(rnd.choice(vocab) for _ in range(12)) for _ in range(25)).encode()
        with open(os.path.join(d, name), "wb") as f:
            f.write(data)


@unittest.skipUnless(os.environ.get("LISSE_BENCH") and os.path.exists(CU_FS), "set LISSE_BENCH=<files>")
class Bench(Base):
    def test_bench(self):
        n = int(os.environ["LISSE_BENCH"])
        root = os.path.join(self.tmp, "big")
        corpus(root, n)
        e = self.env()
        e.process([CU_FS, root])
        R = RefValue("File", root)
        t = time.perf_counter()
        k = e.x("indexing.refresh(r, true)", r=R)
        full = time.perf_counter() - t
        t = time.perf_counter()
        e.x("indexing.refresh(r)", r=R)
        walk = time.perf_counter() - t
        lat = {}
        for q in ("café planning", "pars*", '"budget invoice"', "w17 w42", "ext:md modified:<1d", "nothingatall",
                  "budget"):
            best = []
            for _ in range(5):
                t = time.perf_counter()
                rows = e.search(q, R, max_age=3600)
                best.append(1000 * (time.perf_counter() - t))
            lat[q] = (round(sorted(best)[2], 1), len(rows))
        guest = lambda r: "deny" if any("/sub1" in str(x.ref) for x in r["resources"]) else "allow"   # noqa: E731
        t = time.perf_counter()
        e.search("budget", R, guest, max_age=3600)
        g = 1000 * (time.perf_counter() - t)
        print(f"\n{n} files: full index {full:.2f}s ({n / full:.0f} files/s, {k} entries), freshness walk "
              f"{1000 * walk:.0f} ms; cached queries, median ms (results): {lat}; with a Python policy {g:.1f} ms")


if __name__ == "__main__":
    unittest.main()
