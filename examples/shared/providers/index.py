"""A generic search-index store (the provider behind coreutils/lib/indexing.lis): an inverted index of names, texts
and tag fields, keyed by canonical reference, kept outside whatever it indexes. It knows nothing of files: entries
are references of any type with ids of any shape, linked to the containers they were listed in (a parent -> name ->
child graph: one entry may sit in several containers, and several sources are indexed side by side).

    python3 index.py NAME        (NAME only names the store: $XDG_CACHE_HOME/lisse-index/<sha256(NAME)[:16]>/)

What lives here is what Lisse can't do, or can't do fast: persistent state, text processing (Unicode folding, word,
camelCase and snake_case splitting, postings with tf-idf, prefix expansion, phrase and snippet matching), and the
query's evaluation over the postings, with its filters (kind, extension, size, time, rating, tags) and, crucially,
**visibility**: `lookup` shows a row only when the caller's policy would allow seeing it (ctx.allows_each, one
exchange per batch of candidates, on the action the catalogue's convention gives a stat: `entry.read`), a content
match and a snippet only when it would allow reading it (`content.read`), and tag fields only when it would allow
reading the metadata (`meta.read`). The actions are arguments: a provider with other actions passes its own.
Walking, freshness, parsing queries and experiences are Lisse (indexing.lis).

The writes (put, listed, drop, checked, touch, tags_sync, flush) only change this cache and are declared readonly
with the action `index.cache`, so that an experience may bring the index up to date while it is read (spec/ux.md
§1; examples/files/findings/search.md, "readonly is binary"). `journal` too: it applies a provider's change journal
(std.change:Journal) to this cache: per source, the journal's name and cursor are kept here (`due` gives them), and
`journal` applies a batch of events at once, compare-and-set on the cursor (see the operation), saying which
containers and entries the caller should read again. What the caller couldn't read again stays *pending*: the source
is due a walk (`due`), which reads it again (`containers` plans it), whoever walks next.
"""
import bisect
import hashlib
import json
import math
import os
import re
import sys
import threading
import time
import unicodedata

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))

from lisse import Provider, RefValue                     # noqa: E402
from lisse.sdk import serve, to_wire, from_wire          # noqa: E402
from lisse.values import Tagged                          # noqa: E402

FORMAT = 3
MAX_KEPT_TEXT = 1 << 20          # text kept for snippets (bigger texts: words indexed, snippet from the first 1 MB)
DEFAULT_MAX_AGE = float(os.environ.get("LISSE_INDEX_MAX_AGE", "10"))
ALLOWS_BATCH = 64


def store_dir(name):
    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return os.path.join(base, "lisse-index", hashlib.sha256(name.encode()).hexdigest()[:16])


# ---------------------------------------------------------------- words

def norm(s):
    """Case and accents folded: "Café" -> "cafe"."""
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c)).casefold()


WORD = re.compile(r"[^\W_]+")


def camel_parts(w):
    """A word's camelCase / acronym / digit parts (Unicode letters: "RéunionPlan" -> Réunion, Plan)."""
    out, cur = [], ""
    for i, c in enumerate(w):
        if cur:
            p = cur[-1]
            nxt = w[i + 1] if i + 1 < len(w) else ""
            if (p.islower() and c.isupper()) or (p.isdigit() != c.isdigit()) or \
                    (p.isupper() and c.isupper() and nxt.islower()):
                out.append(cur)
                cur = ""
        cur += c
    return out + [cur] if cur else out


def tokens(text):
    """Words, folded; a camelCase word gives its parts too (snake_case is split by WORD already)."""
    out = []
    for w in WORD.findall(text):
        out.append(norm(w))
        if len(w) > 2 and any(c.isupper() for c in w[1:]) and any(c.islower() or c.isdigit() for c in w):
            parts = camel_parts(w)
            if len(parts) > 1:
                out.extend(norm(p) for p in parts)
    return out


def key(ref):
    """A reference as a store key: its type and its id in wire form (ids of any shape)."""
    return json.dumps([ref.type, to_wire(ref.ref)], sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def unkey(k):
    t, i = json.loads(k)
    return RefValue(t, from_wire(i))


def ext_of(name):
    p = name.rsplit(".", 1)
    return p[1].lower() if len(p) == 2 and p[0] else ""


EXTS = {"code": {"py", "rs", "js", "ts", "c", "h", "cpp", "go", "java", "lis", "sh", "rb", "html", "css", "json",
                 "toml", "yaml", "yml"},
        "doc": {"md", "txt", "rst", "pdf", "odt", "doc", "docx", "org", "tex"},
        "image": {"png", "jpg", "jpeg", "gif", "svg", "webp"}, "audio": {"mp3", "flac", "ogg", "wav"},
        "video": {"mp4", "mkv", "webm"}, "archive": {"zip", "tar", "gz", "xz", "bz2", "7z"}}


# ---------------------------------------------------------------- the store

class Store:
    """entries: key -> {kind, size, modified, state, name, ntoks, ctoks, text, tags, rating, comment, mtoks};
    kids: parent key -> {name: key}; parents: key -> {parent key: name}; dirs: container key -> its modified time
    when it was last listed (-1: unknown, so listed again on every walk); sources: key -> when it was last walked."""

    def __init__(self, path):
        self.path = path
        self.file = os.path.join(path, "index.json")
        self.reset()
        self.recovered = None
        try:
            with open(self.file, encoding="utf-8") as f:
                d = json.load(f)
            if d.get("format") == FORMAT:
                self.dirs, self.sources = dict(d["dirs"]), dict(d["sources"])
                self.indexed_at = float(d["indexed_at"])
                self.cursors = {k: dict(v) for k, v in d.get("cursors", {}).items()}
                self.pending = {k: set(v) for k, v in d.get("pending", {}).items()}
                for k, e in d["entries"].items():
                    self._index(k, e)
                for k, ps in d["parents"].items():
                    for p, n in ps.items():
                        self._link(p, n, k)
            else:
                self.recovered = "an older format: rebuilt"
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            # a corrupt store is a cache: start empty (the next walk rebuilds it), and say so in status
            self.reset()
            self.recovered = f"unreadable ({type(e).__name__}): rebuilt"
        self.dirty = False

    def reset(self):
        self.entries, self.kids, self.parents = {}, {}, {}
        self.dirs, self.sources = {}, {}
        self.name_post, self.content_post, self.meta_post = {}, {}, {}
        self.vocab, self.vocab_dirty, self.dirty = [], True, False
        self.folded = {}                # key -> its text's lines, folded (memory only)
        self.indexed_at = 0.0
        self.forced = False
        self.cursors = {}               # source key -> {journal, cursor}: where its change journal was left
        self.pending = {}               # source key -> keys (containers / entries) a journal said to read again

    def save(self):
        if not self.dirty:
            return
        os.makedirs(self.path, exist_ok=True)
        tmp = f"{self.file}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"format": FORMAT, "dirs": self.dirs, "sources": self.sources, "entries": self.entries,
                       "parents": self.parents, "indexed_at": self.indexed_at, "cursors": self.cursors,
                       "pending": {k: sorted(v) for k, v in self.pending.items() if v}}, f, ensure_ascii=False)
        os.replace(tmp, self.file)
        self.dirty = False

    # postings
    def _index(self, k, e):
        self._unindex(k)
        self.entries[k] = e
        for t in set(e["ntoks"]):
            self.name_post.setdefault(t, set()).add(k)
        for t, n in e["ctoks"].items():
            self.content_post.setdefault(t, {})[k] = n
        for t in set(e.get("mtoks", ())):
            self.meta_post.setdefault(t, set()).add(k)
        self.vocab_dirty = self.dirty = True

    def flines(self, k):
        f = self.folded.get(k)
        if f is None:
            t = self.entries[k].get("text") or ""
            f = self.folded[k] = [norm(x) for x in t.split("\n")] if t else []
        return f

    def _unindex(self, k):
        self.folded.pop(k, None)
        e = self.entries.pop(k, None)
        if e is None:
            return
        for post, toks in ((self.name_post, set(e["ntoks"])), (self.meta_post, set(e.get("mtoks", ())))):
            for t in toks:
                s = post.get(t)
                if s is not None:
                    s.discard(k)
                    if not s:
                        del post[t]
        for t in e["ctoks"]:
            s = self.content_post.get(t)
            if s is not None:
                s.pop(k, None)
                if not s:
                    del self.content_post[t]
        self.vocab_dirty = self.dirty = True

    # the graph
    def _link(self, p, name, k):
        old = self.kids.setdefault(p, {}).get(name)
        if old is not None and old != k:
            self.unlink(p, old)
        self.kids[p][name] = k
        self.parents.setdefault(k, {})[p] = name
        self.dirty = True

    def unlink(self, p, k):
        """Remove the edge p -> k; an entry left with no container (and not a source) goes, with what only it held."""
        ps = self.parents.get(k, {})
        name = ps.pop(p, None)
        if name is not None and self.kids.get(p, {}).get(name) == k:
            del self.kids[p][name]
        if not ps:
            self.parents.pop(k, None)
            if k not in self.sources:
                self.remove(k)
        self.dirty = True

    def remove(self, k, seen=None):
        seen = seen if seen is not None else set()
        if k in seen:
            return
        seen.add(k)
        for name, c in list(self.kids.pop(k, {}).items()):
            ps = self.parents.get(c, {})
            ps.pop(k, None)
            if not ps:
                self.parents.pop(c, None)
                if c not in self.sources:
                    self.remove(c, seen)
        for p in list(self.parents.pop(k, {})):
            n = next((n for n, c in self.kids.get(p, {}).items() if c == k), None)
            if n is not None:
                del self.kids[p][n]
        self.dirs.pop(k, None)
        self._unindex(k)
        self.settle(k)
        self.dirty = True

    def settle(self, k):
        """k was read again (or is gone): no source waits for it any more."""
        for ks in self.pending.values():
            ks.discard(k)

    def under(self, root):
        """Every entry below root: key -> (path of names from root, the container it was reached through)."""
        out, frontier, seen = {}, [(root, [])], {root}
        while frontier:
            nxt = []
            for k, path in frontier:
                for name, c in sorted(self.kids.get(k, {}).items()):
                    if c not in seen:
                        seen.add(c)
                        out[c] = (path + [name], k)
                        nxt.append((c, path + [name]))
            frontier = nxt
        return out

    def path_to(self, base, target):
        """The names from base down to target (None: not below it)."""
        if base == target:
            return []
        hit = self.under(base).get(target)
        return None if hit is None else hit[0]

    def expand(self, prefix):
        if self.vocab_dirty:
            self.vocab = sorted(set(self.name_post) | set(self.content_post) | set(self.meta_post))
            self.vocab_dirty = False
        i, out = bisect.bisect_left(self.vocab, prefix), []
        while i < len(self.vocab) and self.vocab[i].startswith(prefix):
            out.append(self.vocab[i])
            i += 1
        return out


S = None
lock = threading.RLock()

p = Provider("org.example.index", namespace="index")
p.concurrent = True
# a resource type of its own (nothing uses it): a host with no resource types doesn't bind `Ref` in signatures, so
# without one the store couldn't register before the providers it indexes (findings/search.md, round 2)
p.resource_type("IndexStore")
CACHE_WRITE = {"action": "index.cache"}             # a cache's own bookkeeping: readonly (see the module doc)
READ = {"action": "search"}
ROW = "{ref: Ref, name: Str, kind: Str, size: Int, modified: Num, state: Str}"
TERM = "{field: Str, kind: Str, value: Str}"
FILTER = "{name: Str, op: Str, value: Str, n: Num}"
ENTRY = ("{ref: Ref, parent: Ref, name: Str, kind: Str, size: Int, modified: Num, state: Str, text?: Str, "
         "tags?: List<Str>, rating?: Int, comment?: Str}")


def row(k):
    e = S.entries[k]
    return {"ref": unkey(k), "name": e["name"], "kind": e["kind"], "size": e["size"], "modified": e["modified"],
            "state": e["state"]}


# ---------------------------------------------------------------- walking (called by indexing.lis)

@p.effect(input="{under: Ref}", output="List<{ref: Ref, modified: Num}>", authorization=READ, readonly=True,
          doc="every container known at or below `under`, with its modified time when last listed (-1: unknown, or "
              "never listed): the whole plan of a freshness walk in one exchange")
def containers(ctx, under):
    with lock:
        k0 = key(under)
        # containers holding an entry a journal said changed and that wasn't read again: listed again (the entry's
        # time is -1, so the listing reads it)
        stale = {p for x in S.pending.get(k0, ()) if x in S.entries for p in S.parents.get(x, {})}
        out = [{"ref": under, "modified": -1 if k0 in stale else S.dirs.get(k0, -1)}]
        for k in S.under(k0):
            if k in S.dirs or S.kids.get(k):
                out.append({"ref": unkey(k), "modified": -1 if k in stale else S.dirs.get(k, -1)})
        return out


@p.effect(input="{of: Ref}", output=f"Map<{ROW}>", authorization=READ, readonly=True,
          doc="a container's children in the store, by name")
def children(ctx, of):
    with lock:
        return {n: row(k) for n, k in S.kids.get(key(of), {}).items() if k in S.entries}


@p.effect(input="{of: Ref}", output="{known: Bool, container: Bool, parents: List<Ref>}", authorization=READ,
          readonly=True, doc="what the store knows of one reference: is it indexed, is it a listed container, and "
                             "the containers it was listed in")
def known(ctx, of):
    with lock:
        k = key(of)
        return {"known": k in S.entries or k in S.dirs, "container": k in S.dirs or bool(S.kids.get(k)),
                "parents": [unkey(x) for x in sorted(S.parents.get(k, {}))]}


def _put(e):
    ref, parent = e["ref"], e["parent"]
    k, pk = key(ref), key(parent)
    text = e.get("text")
    state = e["state"]
    old = S.entries.get(k)
    if state == "denied" and old is not None and (old["size"], old["modified"]) == (e["size"], e["modified"]):
        S._link(pk, e["name"], k)              # what an earlier reader could read is kept
        return
    if text is not None and "\x00" in text[:8192]:
        state, text = "binary", None
    ctoks = {}
    for t in tokens(text or ""):
        ctoks[t] = ctoks.get(t, 0) + 1
    if "tags" in e or old is None:
        tags = sorted(set(t.strip() for t in e.get("tags") or [] if t.strip()), key=str.casefold)
        rating, comment = int(e.get("rating") or 0), e.get("comment") or ""
    else:                                       # not given (no tagging module): what the store had
        tags, rating, comment = old["tags"], old["rating"], old["comment"]
    mtoks = [("tag:" + norm(t)) for t in tags] + [("comment:" + w) for w in tokens(comment)]
    S._index(k, {"kind": e["kind"], "size": e["size"], "modified": e["modified"], "state": state, "name": e["name"],
                 "ntoks": tokens(e["name"]) + [norm(e["name"])], "ctoks": ctoks,
                 "text": text[:MAX_KEPT_TEXT] if text is not None else None,
                 "tags": tags, "rating": rating, "comment": comment, "mtoks": mtoks})
    S._link(pk, e["name"], k)
    S.indexed_at = time.time()
    if state != "denied":                       # read again (a denied read leaves it pending for someone who can)
        S.settle(k)


@p.effect(input=ENTRY, output="Null", authorization=CACHE_WRITE, readonly=True,
          doc="index one entry, listed in `parent` under `name`: its name's words, its text's when given (state "
              "\"text\"), its tags, rating and comment when given. A `denied` entry whose size and time are unchanged "
              "keeps what an earlier reader could read.")
def put(ctx, **e):
    with lock:
        _put(e)
        return None


@p.effect(input=f"{{entries: List<{ENTRY}>}}", output="Int", authorization=CACHE_WRITE, readonly=True,
          doc="put, for many entries in one exchange (a container's changes): how many")
def put_many(ctx, entries):
    with lock:
        for e in entries:
            _put(e)
        return len(entries)


@p.effect(input="{of: Ref, modified: Num}", output="Null", authorization=CACHE_WRITE, readonly=True,
          doc="record that a container was listed, when it had this modified time (-1: unknown)")
def listed(ctx, of, modified):
    with lock:
        k = key(of)
        S.dirs[k] = modified
        if k in S.entries:
            S.entries[k]["modified"] = modified
        S.settle(k)
        S.dirty = True
        return None


@p.effect(input="{of: Ref, parent?: Ref}", output="Null", authorization=CACHE_WRITE, readonly=True,
          doc="forget that `of` is in `parent` (it goes when no container holds it any more, with what only it "
              "held); without parent: forget it everywhere")
def drop(ctx, of, parent=None):
    with lock:
        k = key(of)
        if parent is None:
            S.sources.pop(k, None)
            S.remove(k)
        else:
            S.unlink(key(parent), k)
        return None


@p.effect(input="{of: Ref, max_age?: Num}", output="{due: Bool, now: Num, age: Num, journal: Str, cursor: Str}",
          authorization=READ, readonly=True,
          doc="is the source `of` due a freshness walk: never walked, walked more than max_age seconds ago (default "
              "$LISSE_INDEX_MAX_AGE, else 10), touched since, or holding what a change journal said to read again "
              "and nobody could yet; and where its change journal was left (journal, cursor: \"\" when never "
              "followed), so a search follows the journal with no other call to the store")
def due(ctx, of, max_age=None):
    with lock:
        now = time.time()
        k = key(of)
        at = S.sources.get(k)
        age = -1 if at is None else now - at
        limit = DEFAULT_MAX_AGE if max_age is None else max_age
        pend = S.pending.get(k)
        if pend:
            pend.intersection_update(x for x in list(pend) if x in S.entries or x in S.dirs or x == k)
        c = S.cursors.get(k, {})
        return {"due": at is None or S.forced or age > limit or age < 0 or bool(pend), "now": now, "age": age,
                "journal": c.get("journal", ""), "cursor": c.get("cursor", "")}


EVENT = "{kind: Str, ref: Ref, parent?: Ref, to?: Ref, to_parent?: Ref}"


def is_container(k):
    return k in S.dirs or bool(S.kids.get(k))


@p.effect(input=f"{{of: Ref, journal: Str, since: Str, cursor: Str, complete: Bool, events: List<{EVENT}>}}",
          output="{applied: Bool, walk: Bool, relist: List<Ref>, reread: List<{ref: Ref, parent: Ref, name: Str}>}",
          authorization=CACHE_WRITE, readonly=True,
          doc="apply a change journal's events (std.change:Journal, pulled by indexing.lis from `since` up to "
              "`cursor`) to the source `of`, at once: moved-from and deleted entries are dropped (everywhere: they "
              "are gone), and the containers concerned in the source (the events' parent / to_parent, else the "
              "containers the store knows the reference in) are given back in `relist`, the changed entries in "
              "`reread`, for the caller to read again now; until it does they are pending (the source is due). "
              "Compare-and-set on the source's cursor: applied only when it is still `since` (else another search "
              "applied these events: applied false, nothing to do). complete false, a journal other than the one "
              "followed, or a move whose destination the store can't place: walk true (the caller walks the "
              "source). A journal never followed is just recorded (the source's first walk indexes it).")
def journal(ctx, of, journal, since, cursor, complete, events):
    # Double application. Two searches may pull the same events from the same cursor: the second finds the cursor
    # moved and does nothing (the first one reads again what changed). Applying twice would be harmless here anyway
    # (dropping and listing again are idempotent), unlike in the tag store, but it would cost a second relisting. The
    # cursor is saved with the entries (flush): a store restarted before the flush pulls the events again.
    with lock:
        sk = key(of)
        cur = S.cursors.get(sk, {})
        none = {"applied": False, "walk": False, "relist": [], "reread": []}
        if cur.get("journal") == journal and cur.get("cursor", "") != since:
            return none
        S.cursors[sk] = {"journal": journal, "cursor": cursor}
        S.dirty = True
        if cur.get("journal", "") not in ("", journal):
            return dict(none, applied=True, walk=True)          # another journal than the one followed
        if not cur.get("journal"):
            return dict(none, applied=True)                     # started following
        if not complete:
            return dict(none, applied=True, walk=True)
        scope = set(S.under(sk)) | {sk}
        relist, reread, walk = [], {}, False

        def where(k, parent):
            if parent is not None:
                pk = key(parent)
                return [pk] if pk in scope else []
            return [p for p in S.parents.get(k, {}) if p in scope]

        for e in events:
            k = key(e["ref"])
            kind = e["kind"]
            if kind in ("deleted", "moved"):
                ps = where(k, e.get("parent"))
                inside = k in scope or bool(ps)
                relist += ps
                if k in S.entries or k in S.dirs or k in S.kids:
                    S.remove(k)
                reread.pop(k, None)
                if kind == "moved" and e.get("to") is not None:
                    kt = key(e["to"])
                    qs = where(kt, e.get("to_parent"))
                    relist += qs
                    if not qs and inside and e.get("to_parent") is None:
                        walk = True                             # moved somewhere the store can't place
            elif kind == "changed" and k in S.entries and where(k, None):
                p0 = (where(k, e.get("parent")) or where(k, None))[0]
                S.entries[k]["modified"] = -1                   # read again by whoever lists its container
                reread[k] = p0
            else:                                               # created (or changed, not indexed yet)
                relist += where(k, e.get("parent"))
        relist = [c for c in dict.fromkeys(relist) if c in S.dirs or c in S.entries or c == sk]
        pend = S.pending.setdefault(sk, set())
        for c in relist:
            if c in S.dirs:
                S.dirs[c] = -1
            pend.add(c)
        rows = []
        for k, pk in reread.items():
            if k in S.entries and pk not in relist:
                pend.add(k)
                name = S.parents.get(k, {}).get(pk, S.entries[k]["name"])
                rows.append({"ref": unkey(k), "parent": unkey(pk), "name": name})
        return {"applied": True, "walk": walk, "relist": [unkey(c) for c in relist], "reread": rows}


@p.effect(input="{of: Ref}", output="Null", authorization=CACHE_WRITE, readonly=True,
          doc="record that the source `of` was just walked")
def checked(ctx, of):
    with lock:
        S.sources[key(of)] = time.time()        # kept with the next real change (a walk that changed nothing
        S.forced = False                        # doesn't rewrite the store)
        return None


@p.effect(input="{of: Ref}", output="Null", authorization=CACHE_WRITE, readonly=True,
          doc="something changed at `of` (a container whose time doesn't say so, or an entry): its containers are "
              "listed again by the next walk, which every source is now due")
def touch(ctx, of):
    with lock:
        k = key(of)
        for x in [k] + list(S.parents.get(k, {})):
            if x in S.dirs:
                S.dirs[x] = -1
        if k in S.entries:
            S.entries[k]["modified"] = -1
        S.forced = S.dirty = True
        return None


@p.effect(input="{under: Ref, items: List<{ref: Ref, tags: List<Str>, rating: Int, comment?: Str, ...}>}",
          output="{changed: Int, stale: List<Ref>}", authorization=CACHE_WRITE, readonly=True,
          doc="bring the tag fields below `under` in line with a tag index (tagging.tagged: the tagged items below "
              "it): the items given get their tags and rating (and comment when given). stale: the entries below "
              "it the store has tag fields for and the index didn't give (untagged since, or a type the tag index "
              "can't see below a container): the caller asks tagging.info for those and gives them back. Nothing is "
              "cleared blindly.")
def tags_sync(ctx, under, items):
    with lock:
        given = {key(i["ref"]): i for i in items}
        scope = S.under(key(under))
        n = 0
        for k, i in given.items():
            e = S.entries.get(k)
            if e is None or k not in scope:
                continue
            tags = sorted(set(t.strip() for t in i["tags"] if t.strip()), key=str.casefold)
            comment = i["comment"] if isinstance(i.get("comment"), str) else e["comment"]
            if (tags, int(i["rating"]), comment) != (e["tags"], e["rating"], e["comment"]):
                S._index(k, dict(e, tags=tags, rating=int(i["rating"]), comment=comment,
                                 mtoks=[("tag:" + norm(t)) for t in tags] + [("comment:" + w) for w in tokens(comment)]))
                n += 1
        stale = [unkey(k) for k in scope if k not in given and k in S.entries
                 and (S.entries[k]["tags"] or S.entries[k]["rating"])]
        return {"changed": n, "stale": stale}


@p.effect(input="{}", output="Null", authorization=CACHE_WRITE, readonly=True, doc="write the store to disk")
def flush(ctx):
    with lock:
        S.save()
        return None


# ---------------------------------------------------------------- the query

def hits(field, kind, value, n, scope):
    """{key: score, name_hit, content_hit, meta_hit} for one term, restricted to scope."""
    if field in ("tag", "comment"):
        v = norm(value)
        if kind == "prefix":
            pre = field + ":" + v
            toks = [t for t in S.expand(pre)]
        elif field == "tag":
            toks = ["tag:" + v]
        else:
            toks = None
        if toks is None:                                    # comment:words -> every word in the comment
            groups = [["comment:" + w] for w in dict.fromkeys(tokens(value))]
        else:
            groups = [toks]
        if not groups:
            return {}
        sets = [set().union(*(S.meta_post.get(t, set()) for t in g)) for g in groups]
        return {k: [False, False, True, 5.0] for k in set.intersection(*sets) if k in scope}
    if kind == "prefix":
        groups = [S.expand(norm(value))] if value else []
    else:
        groups = [[t] for t in dict.fromkeys(tokens(value))]
    if not groups:
        return {}
    out = {}
    if field in ("any", "name"):
        sets = [set().union(*(S.name_post.get(t, set()) for t in g)) for g in groups]
        for k in set.intersection(*sets):
            if k in scope:
                out[k] = [True, False, False, 10.0]
    if field == "any" and kind == "word":          # a plain word also finds a tag of that name
        for k in S.meta_post.get("tag:" + norm(value), set()):
            if k in scope:
                h = out.setdefault(k, [False, False, False, 0.0])
                h[2], h[3] = True, h[3] + 5.0
    if field in ("any", "content"):
        maps = []
        for g in groups:
            cm = {}
            for t in g:
                for k, c in S.content_post.get(t, {}).items():
                    cm[k] = cm.get(k, 0) + c
            maps.append(cm)
        for k in set.intersection(*(set(m) for m in maps)):
            if k in scope:
                h = out.setdefault(k, [False, False, False, 0.0])
                h[1] = True
                h[3] += sum((1 + math.log(m[k])) * math.log(1 + n / len(m)) for m in maps)
    return out


def cmp(op, x, n):
    return {"<": x < n, ">": x > n, "<=": x <= n, ">=": x >= n, "=": x == n}.get(op, False)


def filter_ok(f, e, now):
    name, v = f["name"], f["value"].lower()
    if name in ("type", "kind"):
        if v == "file":
            return e["kind"] == "file"
        if v in ("dir", "folder"):
            return e["kind"] != "file"
        if v in ("text", "binary"):
            return e["state"] == v
        return ext_of(e["name"]) in EXTS.get(v, ())
    if name == "ext":
        return ext_of(e["name"]) in {x.strip().lstrip(".") for x in v.split(",")}
    if name == "size":
        return cmp(f["op"], e["size"], f["n"])
    if name == "modified":                      # modified:<7d: changed less than 7 days ago
        return e["modified"] >= 0 and cmp(f["op"], now - e["modified"], f["n"])
    if name == "rating":
        return cmp(f["op"], e["rating"], f["n"])
    return False


META_FILTERS = {"rating"}


def words(folded):
    return WORD.findall(folded)


def seq_in(seq, toks):
    n = len(seq)
    return n > 0 and any(toks[i:i + n] == seq for i in range(len(toks) - n + 1))


def text_match(name, text, terms, flines=None):
    """Are the phrases there (in the name or the text, as their field says), and the best line holding the terms.
    flines: the text's lines, folded (the store keeps them per entry: folding is the costly part)."""
    lines = text.split("\n") if text else []
    if flines is None:
        flines = [norm(x) for x in lines]
    fn = norm(name)
    ok, in_name = True, True
    want = []
    for t in terms:
        if t["field"] in ("tag", "comment"):
            continue
        v = norm(t["value"])
        if t["kind"] == "phrase":
            # as words in a row ("install guide" is in install-guide.md), or as written
            pw = words(v)
            a = t["field"] != "content" and (v in fn or seq_in(pw, words(fn)))
            b = t["field"] != "name" and any(v in x or (pw and pw[0] in x and seq_in(pw, words(x))) for x in flines)
            ok, in_name = ok and (a or b), in_name and a
        if t["field"] == "name":
            continue
        if t["kind"] == "phrase":
            want.append(("sub", v))
        elif t["kind"] == "prefix":
            want.append(("pre", v))
        else:
            want.extend(("tok", w) for w in tokens(t["value"]))
    best = None
    for k, low in enumerate(flines if want else [], 1):
        if not any(v in low for _, v in want):         # cheap: no term's letters on this line
            continue
        toks = set(tokens(lines[k - 1]))
        h = sum(1 for kind, v in want if (v in low if kind == "sub" else any(x.startswith(v) for x in toks)
                                          if kind == "pre" else v in toks))
        if h and (best is None or h > best[0]):
            best = (h, k, lines[k - 1].strip())
            if h == len(want):
                break
    line, snip = (0, "") if best is None else (best[1], best[2] if len(best[2]) <= 160 else best[2][:157] + "...")
    return ok, in_name, line, snip


class Allowed:
    """ctx.allows_each, batched by type and cached for one lookup."""

    def __init__(self, ctx):
        self.ctx, self.memo = ctx, {}

    def check(self, action, ks):
        need = [k for k in ks if (action, k) not in self.memo]
        by_type = {}
        for k in need:
            t, i = json.loads(k)
            by_type.setdefault(t, []).append((k, from_wire(i)))
        for t, items in by_type.items():
            for j in range(0, len(items), ALLOWS_BATCH):
                part = items[j:j + ALLOWS_BATCH]
                ok = self.ctx.allows_each(action, t, [i for _, i in part])
                for (k, _), a in zip(part, ok):
                    self.memo[(action, k)] = a
        return {k: self.memo[(action, k)] for k in ks}


@p.effect(input=f"{{terms: List<{TERM}>, filters: List<{FILTER}>, under: Ref, base?: Ref, limit?: Int, "
                "actions?: {see?: Str, read?: Str, meta?: Str}}",
          # rows: {ref, parent, path: List<Str>, name, kind, size, modified, state, name_match, content_match,
          # field_match, score, line, snippet, tags, rating, comment}. Not declared field by field: checking the
          # declared type of 50 rows cost 6.5 ms of a 15 ms lookup (findings/search.md, round 2)
          output="{now: Num, total: Int, rows: List<Any>}",
          authorization=READ, readonly=True, domain=True,
          doc="the entries below `under` matching every term (field any|name|content|tag|comment, kind word|prefix|"
              "phrase) and every filter (type|kind|ext|size|modified|rating), best first, as the caller may see them: "
              "a row only if its policy allows actions.see (default entry.read) on it, a content match and its "
              "snippet only if it allows actions.read (content.read), tags, rating and comment only if it allows "
              "actions.meta (meta.read). No terms and no filters: nothing. path: the names from `base` (default "
              "`under`). total: the visible rows (at most limit*4 are checked past the limit)")
def lookup(ctx, terms, filters, under, base=None, limit=50, actions=None):
    acts = {"see": "entry.read", "read": "content.read", "meta": "meta.read", **(actions or {})}
    with lock:
        now = time.time()
        if not terms and not filters:
            return {"now": now, "total": 0, "rows": []}
        uk = key(under)
        scope = S.under(uk)
        prefix = []
        if base is not None and key(base) != uk:
            prefix = S.path_to(key(base), uk) or []
        n = max(1, len(S.entries))
        word_terms = [t for t in terms if t["kind"] != "phrase"]
        cand = None
        per_term = []
        for t in word_terms:
            h = hits(t["field"], t["kind"], t["value"], n, scope)
            per_term.append(h)
            cand = set(h) if cand is None else cand & set(h)
        for t in terms:                 # a phrase's words narrow the candidates (their order is checked below)
            if t["kind"] == "phrase" and tokens(t["value"]):
                h = hits(t["field"], "word", t["value"], n, scope)
                cand = set(h) if cand is None else cand & set(h)
        if cand is None:            # only phrases and filters: every entry is a candidate
            cand = set(scope)
        whole = norm(" ".join(t["value"] for t in word_terms if t["field"] in ("any", "name")))
        rows = []
        for k in cand:
            e = S.entries.get(k)
            if e is None or not all(filter_ok(f, e, now) for f in filters):
                continue
            score = sum(h[k][3] for h in per_term)
            if whole and per_term and any(h[k][0] for h in per_term) and norm(e["name"].rsplit(".", 1)[0]) == whole:
                score += 20                     # the whole name (without its extension)
            rows.append((score + max(e["modified"], 0) * 1e-12, k))
        rows.sort(key=lambda r: (-r[0], r[1]))
        allowed = Allowed(ctx)
        phrased = any(t["kind"] == "phrase" for t in terms)
        needs_meta = any(t["field"] in ("tag", "comment") for t in terms) or \
            any(f["name"] in META_FILTERS for f in filters)
        out, i = [], 0
        content_terms = phrased or any(t["field"] in ("any", "content") for t in word_terms)
        while i < len(rows) and len(out) < limit:
            size = min(ALLOWS_BATCH, max(8, limit - len(out)))      # about what is still wanted
            part = rows[i:i + size]
            i += size
            batch = [k for _, k in part]
            scores = dict((k, s) for s, k in part)
            see = allowed.check(acts["see"], batch)
            seen = [k for k in batch if see[k]]
            # asked only where it matters: a text the query may match or a snippet shows; fields the entry has
            read = allowed.check(acts["read"], [k for k in seen if content_terms and S.entries[k]["state"] == "text"])
            meta = allowed.check(acts["meta"], [k for k in seen if needs_meta or S.entries[k]["tags"]
                                                or S.entries[k]["rating"] or S.entries[k]["comment"]])
            for k in seen:
                if len(out) >= limit:
                    break
                e = S.entries[k]
                readable = read.get(k, False)
                meta_ok = meta.get(k, False)
                if needs_meta and not meta_ok:
                    continue
                name_any, field_any, ok = False, False, True
                for t, h in zip(word_terms, per_term):
                    nh, ch, mh, _ = h[k]
                    if not (nh or (ch and readable) or (mh and meta_ok)):
                        ok = False
                        break
                    name_any = name_any or nh
                    field_any = field_any or (mh and meta_ok)
                if not ok:
                    continue
                text = e["text"] if readable and e["text"] else ""
                ph_ok, ph_name, line, snip = text_match(e["name"], text, terms, S.flines(k) if text else [])
                if not ph_ok:
                    continue
                content_hit = bool(text) and line > 0
                path, parent = scope[k]
                out.append({"ref": unkey(k), "parent": unkey(parent), "path": prefix + path, "name": e["name"],
                            "kind": e["kind"], "size": e["size"], "modified": e["modified"], "state": e["state"],
                            "name_match": name_any or (phrased and ph_name),
                            "content_match": content_hit, "field_match": field_any,
                            "score": round(scores[k], 3), "line": line if content_hit else 0,
                            "snippet": snip if content_hit else "",
                            "tags": e["tags"] if meta_ok else [], "rating": e["rating"] if meta_ok else 0,
                            "comment": e["comment"] if meta_ok else ""})
        return {"now": now, "total": len(out), "rows": out}


@p.effect(input="{query: Str, of: Ref}", output="Null", authorization={"action": "search"},
          doc="keep a query as the last search (Lisse has no state of its own)")
def remember(ctx, query, of):
    os.makedirs(S.path, exist_ok=True)
    last = os.path.join(S.path, "last.json")
    with lock, open(last + ".tmp", "w", encoding="utf-8") as f:
        json.dump({"query": query, "of": to_wire(of)}, f)
    os.replace(last + ".tmp", last)


@p.effect(input="{}", output="Option<{query: Str, of: Ref}>", authorization={"action": "search"}, readonly=True,
          doc="the last search kept by remember")
def recall(ctx):
    try:
        with open(os.path.join(S.path, "last.json"), encoding="utf-8") as f:
            d = json.load(f)
        of = from_wire(d["of"])
        if not isinstance(of, RefValue) or not isinstance(d["query"], str):
            raise TypeError
        return Tagged("some", {"query": d["query"], "of": of})
    except (OSError, ValueError, KeyError, TypeError):
        return Tagged("none")


@p.effect(input="{}", output="{entries: Int, folders: Int, sources: Int, text: Int, binary: Int, large: Int, "
                             "unreadable: Int, words: Int, indexed_at: Num, now: Num, store: Str, recovered: Str}",
          authorization={"action": "index.read"}, readonly=True, doc="what the store holds")
def status(ctx):
    with lock:
        c = {}
        for e in S.entries.values():
            c[e["state"]] = c.get(e["state"], 0) + 1
        S.expand("")
        return {"entries": len(S.entries), "folders": len(S.dirs), "sources": len(S.sources),
                "text": c.get("text", 0), "binary": c.get("binary", 0), "large": c.get("large", 0),
                "unreadable": c.get("denied", 0) + c.get("error", 0), "words": len(S.vocab),
                "indexed_at": S.indexed_at, "now": time.time(), "store": S.file, "recovered": S.recovered or ""}


# std.search:Searchable for every Listable type, as a Lisse composite over coreutils/lib/indexing.lis (spec/extension.md
# §4.1-4.2): the host runs it with the caller's authority, so the walk and the lookup are the caller's. A type with an
# explicit Searchable of its own (cu-fs's File: fs.search) keeps it; a host must load the `indexing` module
# (coreutils/lib) for the composite to run.
p.composite("search", "a => indexing.searchable(a)", input="{of: Ref, query: Str}",
            output="List<{ref: Ref, title: Str}>", readonly=True, action="search",
            doc="the indexed search below a container (indexing.search): every word in a name, a text or a tag")
p.implements_any("cu.tree:Listable", "std.search:Searchable", {"search": "search"})


def main(name):
    global S
    S = Store(store_dir(name))
    serve(p)


if __name__ == "__main__":
    main(os.path.realpath(sys.argv[1]) if len(sys.argv) > 1 and os.path.exists(sys.argv[1])
         else (sys.argv[1] if len(sys.argv) > 1 else "default"))
