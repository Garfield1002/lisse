"""A generic sidecar metadata store: tags, a rating (0..10) and a comment for ANY canonical reference, kept outside
every root, so a note, a chat, a git commit or an archive entry can be tagged without its provider's help. The
module `tagging` (coreutils/lib/tagging.lis) uses it for every type that doesn't implement `std.meta:Tagged`.

    python3 metastore.py [--dir DIR] [ignored...]

The store is one JSON file, DIR/store.json (default DIR: $LISSE_METASTORE, else $XDG_CACHE_HOME/lisse/meta, else
~/.cache/lisse/meta). Every operation takes the store's lock (an flock on DIR/store.lock), reloads the file if another
process changed it, and a write replaces the file atomically (temporary file + rename): two processes, or two
concurrent requests, never lose each other's writes. add_tags / remove_tags are the store-side read-modify-write
(tagging.add and tagging.remove use them, not get + set_tags).

Keys are canonical references as the host gives them: {type, id} in the protocol's JSON (nested references
included). So metadata belongs to a *name*, not to an object: a resource renamed by its own provider leaves its
metadata under the old reference (`move` carries it, when the caller knows), and a new resource created later
under the old name inherits it. Type names are the canonical names the host gives (a short name while unambiguous).

    meta.read   get {of}, all {}          (readonly; `all` is a domain operation filtered by the policy)
                state {of}                (readonly: get, plus the change-journal cursor for of's type)
    meta.write  set_tags, add_tags, remove_tags, rate, comment {of}; move {from, to}; forget {of}
    meta.sync   apply {of, journal, since, cursor, complete, events}   (readonly: see below)

Following change journals (std.change:Journal, coreutils/lib/interfaces.lis; examples/files/findings/ROUND2.md "As
built: change journal"). Because the store keys names, a resource renamed or deleted by its provider leaves its
metadata behind. A provider that implements Journal says what it changed; `tagging` (coreutils/lib/tagging.lis)
pulls it before it uses the store for a reference of that type and hands the events to `apply`, which carries an
entry's metadata to the new reference on `moved` (merged as `move` does) and forgets it on `deleted`, atomically with
the journal's cursor (one file write under the lock). The store keeps one cursor per journal name (`journals`) and,
per resource type, the journal it was last synced with (`types`), so `state` answers "the entry and where its type's
journal was left" in the one exchange tagging needs anyway: when nothing changed, following costs one extra call
(the provider's `changes`), none on the store.

`apply` is declared readonly with its own action, `meta.sync`, as the index store's cache writes are (`index.cache`):
it changes no user's metadata of its own accord, it keeps this cache of names consistent with what the provider
already did, so a UX read (which allows only readonly operations) may bring the store up to date. It is not a back
door: the events are the caller's, so every reference whose metadata it would carry or forget must be one the
caller's policy allows `meta.write` on (asked with allows_each before anything changes); one refused reference and
nothing is applied and the cursor stays (a better-privileged caller applies the batch later). Faked events can thus do
nothing the caller couldn't do with `move` and `forget`; a faked cursor can only make the store miss moves (metadata
left behind: the state without a journal).
"""
import fcntl
import json
import os
import sys
import tempfile
import threading

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))

from lisse import Provider                                                    # noqa: E402
from lisse.sdk import serve, to_wire, from_wire                               # noqa: E402
from lisse.values import Fault                                                # noqa: E402

MAX_TAG = 255
MAX_TAGS = 1000
MAX_COMMENT = 60000
MAX_ENTRIES = 1_000_000


def store_dir(argv):
    if "--dir" in argv:
        i = argv.index("--dir")
        if i + 1 < len(argv):
            return argv[i + 1]
    if os.environ.get("LISSE_METASTORE"):
        return os.environ["LISSE_METASTORE"]
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(base, "lisse", "meta")


DIR = os.path.realpath(store_dir(sys.argv[1:]))
FILE = os.path.join(DIR, "store.json")
LOCK = os.path.join(DIR, "store.lock")

p = Provider("org.lisse.metastore", namespace="metastore")
p.concurrent = True

READ = {"action": "meta.read", "target": "of"}
WRITE = {"action": "meta.write", "target": "of"}
META = "{tags: List<Str>, rating: Int, comment: Str}"


# ------------------------------------------------------------------------------------------------ the file

class Store:
    """The entries {key: {ref (wire JSON), tags, rating, comment}}, reloaded when the file changes."""

    def __init__(self):
        self.mutex = threading.Lock()       # requests of this process; the flock is for other processes
        self.entries, self.stamp = {}, None
        self.journals, self.types = {}, {}  # journal name -> cursor; resource type -> the journal last synced with
        os.makedirs(DIR, mode=0o700, exist_ok=True)

    def _load(self):
        try:
            st = os.stat(FILE)
        except FileNotFoundError:
            self.entries, self.stamp = {}, None
            self.journals, self.types = {}, {}
            return
        stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
        if stamp == self.stamp:
            return
        try:
            with open(FILE, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError) as e:
            raise Fault("failed", f"{FILE}: unreadable metadata store ({e})") from None
        if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("entries"), dict):
            raise Fault("failed", f"{FILE}: not a version 1 metadata store")
        js, ts = data.get("journals", {}), data.get("types", {})    # optional: a store from before journals
        if not isinstance(js, dict) or not isinstance(ts, dict):
            raise Fault("failed", f"{FILE}: not a version 1 metadata store")
        self.entries, self.stamp = data["entries"], stamp
        self.journals, self.types = js, ts

    def _save(self):
        fd, tmp = tempfile.mkstemp(prefix=".store-", dir=DIR)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"version": 1, "entries": self.entries, "journals": self.journals, "types": self.types},
                          f, ensure_ascii=False, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, FILE)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        st = os.stat(FILE)
        self.stamp = (st.st_mtime_ns, st.st_size, st.st_ino)

    def run(self, f, write):
        """f(entries) under both locks, the file reloaded first and saved after when write."""
        with self.mutex:
            with open(LOCK, "a") as lk:
                fcntl.flock(lk, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
                try:
                    self._load()
                    out = f(self.entries)
                    if write:
                        self._save()
                    return out
                finally:
                    fcntl.flock(lk, fcntl.LOCK_UN)


STORE = Store()


# ------------------------------------------------------------------------------------------------ values

def key(ref):
    """A canonical reference as a stable text key (its protocol JSON, keys sorted)."""
    return json.dumps(to_wire(ref), sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def check_tag(tag):
    t = tag.strip() if isinstance(tag, str) else ""
    if not t or "," in t or len(t) > MAX_TAG or any(ord(c) < 32 or ord(c) == 127 for c in t):
        raise Fault("arg", f"{tag!r}: a tag is non-empty text (at most {MAX_TAG} characters) without commas or "
                           f"control characters")
    return t


def clean(tags):
    seen, out = set(), []
    for t in tags:
        t = check_tag(t)
        if t not in seen:
            seen.add(t)
            out.append(t)
    if len(out) > MAX_TAGS:
        raise Fault("arg", f"at most {MAX_TAGS} tags")
    return out


def meta(e):
    return {"tags": list(e.get("tags", [])) if e else [], "rating": e.get("rating", 0) if e else 0,
            "comment": e.get("comment", "") if e else ""}


def update(ref, change):
    """change(meta) -> (new meta, result), stored (an entry with nothing in it is removed)."""
    k = key(ref)

    def f(entries):
        m, out = change(meta(entries.get(k)))
        if m["tags"] or m["rating"] or m["comment"]:
            if k not in entries and len(entries) >= MAX_ENTRIES:
                raise Fault("failed", "the metadata store is full")
            entries[k] = dict(m, ref=to_wire(ref))
        else:
            entries.pop(k, None)
        return out
    return STORE.run(f, True)


# ------------------------------------------------------------------------------------------------ operations

@p.effect(input="{of: Ref<Any>}", output=META, authorization=READ, readonly=True,
          doc="A resource's tags, rating (0..10) and comment (none: [], 0, \"\").")
def get(ctx, of):
    return STORE.run(lambda es: meta(es.get(key(of))), False)


@p.effect(input="{of: Ref<Any>, tags: List<Str>}", output="List<Str>", authorization=WRITE,
          doc="Replace a resource's tags (trimmed, without duplicates); gives them.")
def set_tags(ctx, of, tags):
    ts = clean(tags)
    return update(of, lambda m: (dict(m, tags=ts), ts))


@p.effect(input="{of: Ref<Any>, tags: List<Str>}", output="List<Str>", authorization=WRITE,
          doc="Add tags to a resource (atomic: no lost update between two writers); gives its tags.")
def add_tags(ctx, of, tags):
    new = clean(tags)

    def change(m):
        ts = clean(m["tags"] + [t for t in new if t not in m["tags"]])
        return dict(m, tags=ts), ts
    return update(of, change)


@p.effect(input="{of: Ref<Any>, tags: List<Str>}", output="List<Str>", authorization=WRITE,
          doc="Remove tags from a resource (atomic); gives its tags.")
def remove_tags(ctx, of, tags):
    gone = set(t.strip() for t in tags if isinstance(t, str))

    def change(m):
        ts = [t for t in m["tags"] if t not in gone]
        return dict(m, tags=ts), ts
    return update(of, change)


@p.effect(input="{of: Ref<Any>, rating: Int}", output="Int", authorization=WRITE,
          doc="Rate a resource, 0..10 (10 is five stars; 0 removes the rating).")
def rate(ctx, of, rating):
    if not isinstance(rating, int) or isinstance(rating, bool) or not 0 <= rating <= 10:
        raise Fault("arg", f"{rating!r}: a rating is 0..10")
    return update(of, lambda m: (dict(m, rating=rating), rating))


@p.effect(input="{of: Ref<Any>, text: Str}", output="Str", authorization=WRITE,
          doc="Set a resource's comment (empty removes it).")
def comment(ctx, of, text):
    if len(text.encode("utf-8")) > MAX_COMMENT:
        raise Fault("arg", f"a comment fits in {MAX_COMMENT} bytes")
    return update(of, lambda m: (dict(m, comment=text), text))


@p.effect(name="move", input="{from: Ref<Any>, to: Ref<Any>}", output=META,
          authorization={"action": "meta.write", "target": ["from", "to"]},
          doc="Carry a resource's metadata to another reference (after a rename its provider made): merged into "
              "what `to` has (tags of both, from's rating and comment where it has one); `from` is emptied.")
def move_(ctx, **args):
    src, dst = args["from"], args["to"]
    ks, kd = key(src), key(dst)

    def f(entries):
        if ks == kd:
            return meta(entries.get(ks))
        a, b = meta(entries.pop(ks, None)), meta(entries.get(kd))
        m = {"tags": b["tags"] + [t for t in a["tags"] if t not in b["tags"]],
             "rating": a["rating"] or b["rating"], "comment": a["comment"] or b["comment"]}
        if m["tags"] or m["rating"] or m["comment"]:
            entries[kd] = dict(m, ref=to_wire(dst))
        return m
    return STORE.run(f, True)


# ------------------------------------------------------------------------------------------------ change journals

@p.effect(input="{of: Ref<Any>}", output="{tags: List<Str>, rating: Int, comment: Str, journal: Str, cursor: Str}",
          authorization=READ, readonly=True,
          doc="get, plus where the store left of's type's change journal: its name and cursor (\"\" and \"\": never "
              "synced). What tagging asks first: when the journal has nothing after the cursor, the metadata is "
              "current and nothing else is read.")
def state(ctx, of):
    def f(es):
        j = STORE.types.get(of.type, "")
        return dict(meta(es.get(key(of))), journal=j, cursor=STORE.journals.get(j, "") if j else "")
    return STORE.run(f, False)


def merge_into(entries, ks, kd, dst):
    """move's merge: from's metadata carried into what `to` has (tags of both, from's rating and comment where it
    has one); from is emptied. Nothing to carry: nothing changes."""
    if ks == kd or ks not in entries:
        return False
    a, b = meta(entries.pop(ks)), meta(entries.get(kd))
    m = {"tags": b["tags"] + [t for t in a["tags"] if t not in b["tags"]],
         "rating": a["rating"] or b["rating"], "comment": a["comment"] or b["comment"]}
    if m["tags"] or m["rating"] or m["comment"]:
        entries[kd] = dict(m, ref=to_wire(dst))
    return True


def touched(entries, events):
    """The references whose metadata applying `events` (in order) would change: (key, ref) of every moved-from or
    deleted entry that has metadata at that point, and every move's target receiving some. Simulated on the keys."""
    have, out = set(entries), {}
    for e in events:
        ks = key(e["ref"])
        if ks not in have:
            continue
        if e["kind"] == "deleted":
            have.discard(ks)
            out[ks] = e["ref"]
        elif e["kind"] == "moved" and e.get("to") is not None:
            kd = key(e["to"])
            if kd != ks:
                have.discard(ks)
                have.add(kd)
                out[ks], out[kd] = e["ref"], e["to"]
    return out


EVENTS = "List<{kind: Str, ref: Any, parent?: Any, to?: Any, to_parent?: Any}>"


@p.effect(input=f"{{of: Ref<Any>, journal: Str, since: Str, cursor: Str, complete: Bool, events: {EVENTS}}}",
          output="{applied: Bool, cursor: Str, changed: Int, reason: Str}",
          authorization={"action": "meta.sync", "target": "of"}, readonly=True,
          doc="Bring the store up to date with a change journal (std.change:Journal), as pulled by tagging for a "
              "resource of type T (of): the events after `since` up to `cursor`. moved: the entry's metadata is "
              "carried to `to` (merged as move does); deleted: forgotten; created / changed: nothing. Atomic with the "
              "journal's cursor, and compare-and-set on it: applied only when the store's cursor for `journal` is "
              "still `since` (else another sync applied these events: applied false, cursor: the store's). A journal "
              "never followed just records `cursor`; complete false records it too and applies nothing (lost moves "
              "leave metadata behind, as without a journal). Every reference it would change must allow meta.write "
              "(else nothing is applied: reason \"denied\"). Readonly: a cache kept consistent (see the module doc).")
def apply(ctx, of, journal, since, cursor, complete, events):
    for e in events:
        if not isinstance(e.get("kind"), str) or e.get("ref") is None:
            raise Fault("arg", "an event is {kind, ref, ...}")

    def f(entries):
        # Why compare-and-set on the cursor (double application). Two syncs (two requests of one host, two hosts
        # sharing this store) may pull the same events from the same cursor. Applying a batch twice is not always
        # harmless: [moved A -> B] applied once, then A gets new tags (a new resource named A), then the same batch
        # applied again would carry the NEW A's tags to B. So a batch is applied only from the cursor it was pulled
        # from, and the cursor moves in the same file write as the entries: the second sync finds the cursor moved
        # and applies nothing. A crash between the pull and this write applies nothing and keeps the cursor: the
        # events are pulled again (pulled at least once, applied exactly once). An explicit tagging.move or forget
        # by a feature (glue written before journals) and the same event from the journal compose: whichever comes
        # second finds `from` empty and changes nothing.
        STORE.types[of.type] = journal
        stored = STORE.journals.get(journal)
        if stored is None:
            STORE.journals[journal] = cursor            # never followed: start here (since was another journal's)
            return {"applied": True, "cursor": cursor, "changed": 0, "reason": "started"}
        if stored != since:
            return {"applied": False, "cursor": stored, "changed": 0, "reason": "moved"}
        if not complete:
            STORE.journals[journal] = cursor
            return {"applied": True, "cursor": cursor, "changed": 0, "reason": "incomplete"}
        hit = touched(entries, events)
        by_type = {}
        for k, r in hit.items():
            by_type.setdefault(r.type, []).append(r)
        for t, rs in by_type.items():
            try:
                ok = ctx.allows_each("meta.write", t, [r.ref for r in rs])
            except Fault:
                ok = [False]
            if not all(ok):
                return {"applied": False, "cursor": stored, "changed": 0, "reason": "denied"}
        n = 0
        for e in events:
            ks = key(e["ref"])
            if e["kind"] == "deleted":
                n += entries.pop(ks, None) is not None
            elif e["kind"] == "moved" and e.get("to") is not None:
                n += merge_into(entries, ks, key(e["to"]), e["to"])
        STORE.journals[journal] = cursor
        return {"applied": True, "cursor": cursor, "changed": n, "reason": ""}
    return STORE.run(f, True)


@p.effect(input="{of: Ref<Any>}", output="Null", authorization=WRITE,
          doc="Remove everything stored about a resource (after it was deleted).")
def forget(ctx, of):
    STORE.run(lambda es: es.pop(key(of), None) and None, True)


@p.effect(name="all", input="{}", output="List<{ref: Any, tags: List<Str>, rating: Int}>",
          authorization={"action": "meta.read"}, readonly=True, domain=True,
          doc="Every resource with metadata the caller's policy allows meta.read for (one allows_each per type), "
              "in key order. tagging.tagged keeps the ones under a container.")
def all_(ctx):
    rows = STORE.run(lambda es: [(k, e) for k, e in sorted(es.items())], False)
    by_type = {}
    for k, e in rows:
        try:
            r = from_wire(e["ref"])
        except Exception:
            continue
        by_type.setdefault(r.type, []).append((r, e))
    out = []
    for t, items in sorted(by_type.items()):
        try:
            ok = ctx.allows_each("meta.read", t, [r.ref for r, _ in items])
        except Fault:
            ok = [False] * len(items)
        out += [{"ref": r, "tags": list(e.get("tags", [])), "rating": e.get("rating", 0)}
                for (r, e), y in zip(items, ok) if y]
    return out


if __name__ == "__main__":
    serve(p)
