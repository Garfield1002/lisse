"""In-process mock providers implementing the coreutils interface catalogue (lib/interfaces.lis), so the generic
consumers can be built and tested before (and independently of) the Rust providers.

* `mock` (resource type `MockFile`): an in-memory tree of paths ("/a/b.txt"); files are bytes, dirs are dicts.
  Readable, Openable (tiny chunks: 3 bytes, so consumers meet chunks that split lines and UTF-8 sequences), Writable,
  Stat, Listable, Removable, Searchable (a domain search over names and contents), Hashable.
* `kv` (resource type `KvKey`): a flat key/value store with only Openable, Writable, Stat, Readable: a second
  provider, so cp/diff cross providers.

Every access is logged in `log` (op, ref), so tests can check that what a policy refuses is never touched.
"""

import hashlib
import os
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
import lisse  # noqa: E402

CHUNK = 3


class ChunkReader(lisse.Reader):
    def __init__(self, data, size=CHUNK, log=None, path=None):
        self.data, self.pos, self.size, self.closed = data, 0, size, False
        self.log, self.path = log, path

    def read(self):
        if self.closed or self.pos >= len(self.data):
            return lisse.END
        if self.log is not None:
            self.log.append(("chunk", self.path))
        b = self.data[self.pos:self.pos + self.size]
        self.pos += self.size
        return lisse.Bytes(b)

    def close(self):
        self.closed = True


class CollectWriter(lisse.Writer):
    def __init__(self, done):
        self.buf, self.done = bytearray(), done

    def write(self, item):
        if isinstance(item, lisse.Bytes):
            self.buf += item.data
        elif isinstance(item, (bytes, bytearray)):
            self.buf += item
        elif isinstance(item, str):
            self.buf += item.encode()
        else:
            raise lisse.Fault("type", "a byte writer takes Bytes")

    def close(self):
        self.done(bytes(self.buf))


def _canon_path(p):
    if not isinstance(p, str) or not p.startswith("/"):
        raise ValueError("an absolute path")
    parts = []
    for s in p.split("/"):
        if s in ("", "."):
            continue
        if s == "..":
            if parts:
                parts.pop()
            continue
        parts.append(s)
    return "/" + "/".join(parts)


def make_mock(tree=None, log=None, chunk=CHUNK, rtype="MockFile", ns="mock", mounts=None):
    """The `mock` provider over `tree` (nested dicts of name -> bytes | dict). rtype/ns: to register a second one.
    mounts: {path: (resource type, id[, kind])}: a directory entry whose reference is another provider's (kind "dir",
    or the kind given with `container: true`: a container that isn't a "dir", like a process), so a walk crosses
    providers."""
    mounts = mounts or {}
    tree = tree if tree is not None else default_tree()
    log = log if log is not None else []
    mtimes = {}
    p = lisse.Provider(f"org.lisse.coreutils.{ns}", namespace=ns)
    p.resource_type(rtype, canonicalize=_canon_path)

    def node(path, create_parent=False):
        cur = tree
        parts = [s for s in path.split("/") if s]
        for s in parts:
            if not isinstance(cur, dict) or s not in cur:
                raise lisse.Fault("not_found", f"no such entry {path}")
            cur = cur[s]
        return cur

    def parent(path):
        parts = [s for s in path.split("/") if s]
        if not parts:
            raise lisse.Fault("failed", "the root has no parent")
        d = node("/" + "/".join(parts[:-1]))
        if not isinstance(d, dict):
            raise lisse.Fault("not_found", f"{path}: parent is not a directory")
        return d, parts[-1]

    def kind(n):
        return "dir" if isinstance(n, dict) else "file"

    R = lambda path: lisse.RefValue(rtype, path)

    @p.effect(input=f"{{of: Ref<{rtype}>}}", output="Str", authorization={"action": "content.read", "target": "of"})
    def get(ctx, of):
        log.append(("get", of.ref))
        n = node(of.ref)
        if isinstance(n, dict):
            raise lisse.Fault("failed", f"{of.ref} is a directory")
        return n.decode("utf-8", "replace")

    @p.effect(input=f"{{of: Ref<{rtype}>}}", output="Any", authorization={"action": "content.read", "target": "of"})
    def open(ctx, of):
        log.append(("open", of.ref))
        n = node(of.ref)
        if isinstance(n, dict):
            raise lisse.Fault("failed", f"{of.ref} is a directory")
        return ChunkReader(n, chunk, log, of.ref)

    @p.effect(input=f"{{of: Ref<{rtype}>, offset: Int}}", output="Any",
              authorization={"action": "content.read", "target": "of"})
    def open_at(ctx, of, offset):
        log.append(("open_at", of.ref, offset))
        n = node(of.ref)
        if isinstance(n, dict):
            raise lisse.Fault("failed", f"{of.ref} is a directory")
        return ChunkReader(n[offset:], chunk, log, of.ref)

    @p.effect(input=f"{{of: Ref<{rtype}>}}", output="Any", authorization={"action": "content.write", "target": "of"})
    def create(ctx, of):
        log.append(("create", of.ref))
        d, name = parent(of.ref)
        if isinstance(d.get(name), dict):
            raise lisse.Fault("failed", f"{of.ref} is a directory")

        def done(data):
            d[name] = data
            mtimes[of.ref] = time.time()
        return CollectWriter(done)

    @p.effect(input=f"{{of: Ref<{rtype}>}}", output="{kind: Str, size: Known<Int>, modified: Known<Num>, name: Str}",
              authorization={"action": "entry.read", "target": "of"})
    def stat(ctx, of):
        log.append(("stat", of.ref))
        n = node(of.ref)
        size = lisse.values.Tagged("known", len(n)) if isinstance(n, bytes) else lisse.values.Tagged("unknown", "a directory")
        m = mtimes.get(of.ref)
        return {"kind": kind(n), "size": size,
                "modified": lisse.values.Tagged("known", m) if m else lisse.values.Tagged("unknown", "the mock keeps no times"),
                "name": of.ref.rsplit("/", 1)[-1] or "/"}

    @p.effect(input=f"{{of: Ref<{rtype}>}}", output="List<{ref: Any, name: Str, kind: Str, container?: Bool}>",
              authorization={"action": "tree.read", "target": "of"})
    def list(ctx, of):
        log.append(("list", of.ref))
        n = node(of.ref)
        if not isinstance(n, dict):
            raise lisse.Fault("failed", f"{of.ref} is not a directory")
        base = of.ref.rstrip("/")
        out = [{"ref": R(base + "/" + k), "name": k, "kind": kind(v)} for k, v in sorted(n.items())]
        for path, (t, i, *k) in sorted(mounts.items()):
            head, _, name = path.rpartition("/")
            if (head or "/") == of.ref:
                out.append({"ref": lisse.RefValue(t, i), "name": name, "kind": "dir"} if not k else
                           {"ref": lisse.RefValue(t, i), "name": name, "kind": k[0], "container": True})
        return sorted(out, key=lambda e: e["name"])

    @p.effect(input=f"{{of: Ref<{rtype}>}}", output="Null", authorization={"action": "entry.remove", "target": "of"})
    def remove(ctx, of):
        log.append(("remove", of.ref))
        d, name = parent(of.ref)
        if name not in d:
            raise lisse.Fault("not_found", f"no such entry {of.ref}")
        if isinstance(d[name], dict) and d[name]:
            raise lisse.Fault("failed", f"{of.ref} is not empty")
        del d[name]

    @p.effect(input="{query: Str}", output=f"List<{{ref: Ref<{rtype}>, title: Str}}>",
              authorization={"action": "search"}, domain=True)
    def search(ctx, query):
        out = []

        def walk(path, n):
            for k, v in sorted(n.items()):
                sub = path.rstrip("/") + "/" + k
                if not ctx.allows("content.read", R(sub)):
                    continue
                log.append(("search", sub))
                if isinstance(v, dict):
                    walk(sub, v)
                elif query in k or query.encode() in v:
                    out.append({"ref": R(sub), "title": k})
        walk("/", tree)
        return out

    @p.effect(input=f"{{of: Ref<{rtype}>, algorithm: Str}}", output="Str",
              authorization={"action": "content.read", "target": "of"})
    def digest(ctx, of, algorithm):
        log.append(("digest", of.ref))
        n = node(of.ref)
        if isinstance(n, dict):
            raise lisse.Fault("failed", f"{of.ref} is a directory")
        if algorithm not in ("sha256", "sha1", "md5"):
            raise lisse.Fault("arg", f"unknown algorithm {algorithm}")
        return hashlib.new(algorithm, n).hexdigest()

    def component(name):
        if not name or name in (".", "..") or "/" in name:
            raise lisse.Fault("arg", f"{name!r}: not a name")
        return name

    @p.effect(input=f"{{of: Ref<{rtype}>, name: Str}}", output="Any",
              authorization={"action": "tree.read", "target": "of"})
    def child(ctx, of, name):
        return R(of.ref.rstrip("/") + "/" + component(name))

    @p.effect(input=f"{{of: Ref<{rtype}>, name: Str}}", output="Any",
              authorization={"action": "entry.create", "target": "of"})
    def mkdir(ctx, of, name):
        log.append(("mkdir", of.ref, name))
        d = node(of.ref)
        if not isinstance(d, dict):
            raise lisse.Fault("failed", f"{of.ref} is not a directory")
        if component(name) in d:
            raise lisse.Fault("exists", f"{name} exists")
        d[name] = {}
        return R(of.ref.rstrip("/") + "/" + name)

    p.implements(rtype, "std.content:Readable", {"get": "get"})
    p.implements(rtype, "cu.tree:Creatable", {"child": "child", "mkdir": "mkdir"})
    p.implements(rtype, "cu.content:Openable", {"open": "open"})
    p.implements(rtype, "cu.content:Writable", {"create": "create"})
    p.implements(rtype, "std.stream:Seekable", {"open_at": "open_at"})
    p.implements(rtype, "cu.entry:Stat", {"stat": "stat"})
    p.implements(rtype, "cu.tree:Listable", {"list": "list"})
    p.implements(rtype, "cu.entry:Removable", {"remove": "remove"})
    p.implements(rtype, "std.search:Searchable", {"search": "search"})
    p.implements(rtype, "cu.content:Hashable", {"digest": "digest"})
    p.tree, p.log = tree, log
    return p


def make_kv(store=None, log=None):
    """The `kv` provider: a flat store, keys are plain names. Openable (whole value in one chunk), Writable, Stat,
    Readable."""
    store = store if store is not None else {"greeting": b"hello\nworld\n"}
    log = log if log is not None else []
    p = lisse.Provider("org.lisse.coreutils.kv", namespace="kv")

    def canon(k):
        if not isinstance(k, str) or not k or "/" in k:
            raise ValueError("a plain key")
        return k
    p.resource_type("KvKey", canonicalize=canon)

    def val(k):
        if k not in store:
            raise lisse.Fault("not_found", f"no key {k}")
        return store[k]

    @p.effect(input="{of: Ref<KvKey>}", output="Str", authorization={"action": "content.read", "target": "of"})
    def get(ctx, of):
        log.append(("get", of.ref))
        return val(of.ref).decode("utf-8", "replace")

    @p.effect(input="{of: Ref<KvKey>}", output="Any", authorization={"action": "content.read", "target": "of"})
    def open(ctx, of):
        log.append(("open", of.ref))
        return ChunkReader(val(of.ref), 1 << 16)

    @p.effect(input="{of: Ref<KvKey>}", output="Any", authorization={"action": "content.write", "target": "of"})
    def create(ctx, of):
        log.append(("create", of.ref))
        return CollectWriter(lambda data: store.__setitem__(of.ref, data))

    @p.effect(input="{of: Ref<KvKey>}", output="{kind: Str, size: Known<Int>, modified: Known<Num>, name: Str}",
              authorization={"action": "entry.read", "target": "of"})
    def stat(ctx, of):
        log.append(("stat", of.ref))
        return {"kind": "file", "size": lisse.values.Tagged("known", len(val(of.ref))),
                "modified": lisse.values.Tagged("unknown", "kv keeps no times"), "name": of.ref}

    p.implements("KvKey", "std.content:Readable", {"get": "get"})
    p.implements("KvKey", "cu.content:Openable", {"open": "open"})
    p.implements("KvKey", "cu.content:Writable", {"create": "create"})
    p.implements("KvKey", "cu.entry:Stat", {"stat": "stat"})
    p.store, p.log = store, log
    return p


def default_tree():
    return {
        "docs": {
            "a.txt": b"alpha\nbeta\ngamma\n",
            "b.txt": "café crème été\nsecond line\n".encode(),
            "empty": {},
            "deep": {"c.md": b"# title\nbody with alpha\n"},
        },
        "bin.dat": bytes(range(256)),
        "noeol.txt": b"one\ntwo",
    }
