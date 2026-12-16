"""A provider written after cu-utils, which cu-utils can't know: an in-memory store of notes in folders, served over
the provider protocol (version 1, concurrent) as a separate process. Its resource type `Note` ("/folder/name") and
namespace (`notes`) appear nowhere in cu-utils; it implements the catalogue's interfaces (lib/interfaces.lis) and
nothing else, and cu-utils' operations work on it unchanged (tests/test_utils.py): the "newly installed provider
works without recompiling anything" check of spec/composition.md §6.

    python3 notes_provider.py [SEED.json] [--no-journal] [--journal-size N]

Notes: Readable, Openable (chunks of 5 bytes, so lines and UTF-8 sequences are cut across chunks), Writable (commit
on close), Stat, Removable, and std.change:Journal (the changes it makes itself: create/write, remove, mkdir and its
own `rename`, in a lisse.sdk.ChangeJournal of N events, default 10000; --no-journal: a provider without one, as
before). Folders: Creatable (child, mkdir) too. Folders (ids ending in a folder's name, holding notes): Listable, Stat, Removable when
empty. Two special notes: "/slow" never ends (a chunk every 20 ms: for cancellation), "/secret/..." are ordinary
notes a test's policy refuses. Seed: a JSON object {path: text or null (a folder)}; the default is below.
"""

import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

from lisse import Provider, RefValue, Reader, Writer, END, Bytes             # noqa: E402
from lisse.sdk import serve, ChangeJournal, JOURNAL_TYPE                      # noqa: E402
from lisse.values import Fault, Tagged                                        # noqa: E402

SEED = {
    "/": None, "/todo": "buy milk\ncall alice\nfix the café sign\n", "/poem": "roses\nare red\nno newline",
    "/work": None, "/work/plan": "alpha\nbeta\ngamma\n", "/work/deep": None, "/work/deep/x": "deep alpha\n",
    "/secret": None, "/secret/key": "hunter2 alpha\n", "/bin": "a\x00b\n", "/empty": None,
}
CHUNK = 5

lock = threading.Lock()
store = {}                       # path -> bytes (a note) or None (a folder)
args = sys.argv[1:]
JOURNAL = "--no-journal" not in args
SIZE = int(args[args.index("--journal-size") + 1]) if "--journal-size" in args else 10000
args = [a for i, a in enumerate(args) if not a.startswith("--") and (i == 0 or args[i - 1] != "--journal-size")]
J = ChangeJournal("org.example.notes", size=SIZE)
if args:
    with open(args[0], encoding="utf-8") as f:
        seed = json.load(f)
else:
    seed = SEED
for k, v in seed.items():
    store[k] = None if v is None else v.encode("utf-8")

p = Provider("org.example.notes", namespace="notes")
p.concurrent = True


def canon(i):
    if not isinstance(i, str) or not i.startswith("/") or "\x00" in i:
        raise ValueError("a note is named by an absolute path")
    parts = [x for x in i.split("/") if x]
    if any(x in (".", "..") for x in parts):
        raise ValueError("no . or ..")
    return "/" + "/".join(parts)


def parent_of(path):
    return path.rsplit("/", 1)[0] or "/"


p.resource_type("Note", canonicalize=canon,
                parent=lambda i: RefValue("Note", parent_of(i)) if i != "/" else None)


def at(path):
    with lock:
        if path == "/slow":
            return b""
        if path not in store:
            raise Fault("not_found", f"no note {path}")
        return store[path]


def name_of(path):
    return path.rsplit("/", 1)[-1] or "notes"


class Chunks(Reader):
    def __init__(self, data):
        self.data, self.pos = data, 0

    def read(self):
        if self.pos >= len(self.data):
            return END
        b = self.data[self.pos:self.pos + CHUNK]
        self.pos += CHUNK
        return Bytes(b)


class Endless(Reader):
    """A stream that never ends: a line every 20 ms."""

    def __init__(self):
        self.n = 0

    def read(self):
        time.sleep(0.02)
        self.n += 1
        return Bytes(b"tick %d\n" % self.n)


class Save(Writer):
    def __init__(self, path):
        self.path, self.buf = path, bytearray()

    def write(self, item):
        self.buf += item.data if isinstance(item, Bytes) else (item.encode() if isinstance(item, str) else bytes(item))

    def close(self):
        with lock:
            if store.get(parent_of(self.path), b"") is not None:
                raise Fault("failed", "the parent isn't a folder")
            existed = self.path in store
            store[self.path] = bytes(self.buf)
            record("changed" if existed else "created", self.path)

    def abort(self):
        self.buf = bytearray()


READ = {"action": "content.read", "target": "of"}


@p.effect(input="{of: Ref<Note>}", output="Str", authorization=READ)
def get(ctx, of):
    data = at(of.ref)
    if data is None:
        raise Fault("failed", "a folder has no text")
    return data.decode("utf-8", "replace")


@p.effect(input="{of: Ref<Note>}", output="Any", authorization=READ)
def open_(ctx, of):
    if of.ref == "/slow":
        return Endless()
    data = at(of.ref)
    if data is None:
        raise Fault("failed", "a folder has no bytes")
    return Chunks(data)


@p.effect(input="{of: Ref<Note>}", output="Any", authorization={"action": "content.write", "target": "of"})
def create(ctx, of):
    with lock:
        if store.get(of.ref, b"") is None:
            raise Fault("failed", "a folder")
    return Save(of.ref)


@p.effect(input="{of: Ref<Note>}", output="{kind: Str, size: Known<Int>, modified: Known<Num>, name: Str}",
          authorization={"action": "entry.read", "target": "of"})
def stat(ctx, of):
    data = at(of.ref)
    return {"kind": "dir" if data is None else "file",
            "size": Tagged("unknown", "a folder") if data is None else Tagged("known", len(data)),
            "modified": Tagged("unknown", "notes keep no times"), "name": name_of(of.ref)}


@p.effect(input="{of: Ref<Note>}", output="List<{ref: Any, name: Str, kind: Str}>",
          authorization={"action": "tree.read", "target": "of"})
def list_(ctx, of):
    if at(of.ref) is not None:
        raise Fault("failed", "not a folder")
    pre = of.ref.rstrip("/") + "/"
    with lock:
        kids = sorted(k for k in store if k != of.ref and k.startswith(pre) and "/" not in k[len(pre):])
        return [{"ref": RefValue("Note", k), "name": name_of(k), "kind": "dir" if store[k] is None else "file"}
                for k in kids]


@p.effect(input="{of: Ref<Note>}", output="Null", authorization={"action": "entry.remove", "target": "of"})
def remove(ctx, of):
    with lock:
        if of.ref not in store:
            raise Fault("not_found", f"no note {of.ref}")
        if store[of.ref] is None and any(k.startswith(of.ref.rstrip("/") + "/") for k in store):
            raise Fault("failed", "a folder that isn't empty")
        del store[of.ref]
        record("deleted", of.ref)


def child_path(folder, name):
    if not isinstance(name, str) or not name or "/" in name or name in (".", "..") or "\x00" in name:
        raise Fault("arg", f"{name!r}: a child's name is one component")
    return folder.rstrip("/") + "/" + name


@p.effect(input="{of: Ref<Note>, name: Str}", output="Ref<Note>", authorization={"action": "tree.read", "target": "of"})
def child(ctx, of, name):
    return RefValue("Note", child_path(of.ref, name))


@p.effect(input="{of: Ref<Note>, name: Str}", output="Ref<Note>",
          authorization={"action": "entry.create", "target": "of"})
def mkdir(ctx, of, name):
    path = child_path(of.ref, name)
    with lock:
        if store.get(of.ref, b"") is not None:
            raise Fault("failed", "not a folder")
        if path in store:
            raise Fault("exists", f"{path}: already exists")
        store[path] = None
        record("created", path)
    return RefValue("Note", path)


def record(kind, path, to=None):
    """A change made here, in the journal (called with `lock` held, so events are in the order of the changes)."""
    J.record(kind, RefValue("Note", path), parent=RefValue("Note", parent_of(path)) if path != "/" else None,
             to=RefValue("Note", to) if to else None, to_parent=RefValue("Note", parent_of(to)) if to else None)


@p.effect(input="{of: Ref<Note>, to: Ref<Note>}", output="Null",
          authorization={"action": "entry.rename", "target": ["of", "to"]})
def rename(ctx, of, to):
    """Move a note or a folder (with everything in it) to `to` (never replacing anything there). One `moved` event
    per reference that changes: the entry, then each thing inside it."""
    src, dst = of.ref, to.ref
    with lock:
        if src not in store:
            raise Fault("not_found", f"no note {src}")
        if dst == src or dst.startswith(src.rstrip("/") + "/") or src == "/":
            raise Fault("invalid", f"{dst}: is {src} or inside it")
        if dst in store:
            raise Fault("exists", f"{dst}: already exists")
        if store.get(parent_of(dst), b"") is not None:
            raise Fault("failed", "the new parent isn't a folder")
        pre = src.rstrip("/") + "/"
        moving = [src] + sorted(k for k in store if k.startswith(pre))
        for k in moving:
            store[dst + k[len(src):]] = store.pop(k)
        for k in moving:
            record("moved", k, dst + k[len(src):])
    return None


@p.effect(input="{of: Ref<Note>, since: Str}", output=JOURNAL_TYPE, readonly=True,
          authorization={"action": "change.observe", "target": "of"},
          doc="std.change:Journal: the changes this provider made since the cursor (every note, not only under of)")
def changes(ctx, of, since):
    return J.changes(since)


p.implements("Note", "std.content:Readable", {"get": "get"})
p.implements("Note", "cu.tree:Creatable", {"child": "child", "mkdir": "mkdir"})
p.implements("Note", "cu.content:Openable", {"open": "open_"})
p.implements("Note", "cu.content:Writable", {"create": "create"})
p.implements("Note", "cu.entry:Stat", {"stat": "stat"})
p.implements("Note", "cu.tree:Listable", {"list": "list_"})
p.implements("Note", "cu.entry:Removable", {"remove": "remove"})
if JOURNAL:
    p.implements("Note", "std.change:Journal", {"changes": "changes"})

serve(p)
