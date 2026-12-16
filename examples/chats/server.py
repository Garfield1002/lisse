"""The chats example served to the generic Lisse UX web frontend of the file explorer (examples/files/index.html,
reused as it is, with examples/files/server.py's HTTP handler and its view/page/perform).

    python3 examples/chats/server.py [--data DIR] [--as owner|guest] [--hide journal] [--port 8770]
    python3 examples/chats/server.py --files ROOT ...      (files AND chats: one search, one tag browser)

The runtime (Chats.__init__) is the whole plug-and-play recipe: the chats provider, the shared index store
(examples/shared/providers/index.py: std.search:Searchable for every Listable type), the shared sidecar metadata
store (examples/shared/providers/metastore.py), and a TagIndex for every Listable type (`tagindex_provider`, a
LisseProvider). None of them names a chat type.
"""
import argparse
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
FILES = os.path.join(REPO, "examples", "files")
SHARED = os.path.join(REPO, "examples", "shared", "providers")
sys.path[:0] = [REPO]

import lisse                                                                  # noqa: E402
from lisse import RefValue                                                    # noqa: E402
from lisse.sdk import ProcessProvider                                         # noqa: E402

def _files_server():
    """examples/files/server.py, imported under its own name (this file is a `server` too)."""
    import importlib.util
    if "files_server" in sys.modules:
        return sys.modules["files_server"]
    spec = importlib.util.spec_from_file_location("files_server", os.path.join(FILES, "server.py"))
    m = importlib.util.module_from_spec(spec)
    sys.modules["files_server"] = m
    spec.loader.exec_module(m)
    return m


files_server = _files_server()

PROVIDER = os.path.join(HERE, "provider.py")
INDEX = os.path.join(SHARED, "index.py")
METASTORE = os.path.join(SHARED, "metastore.py")
LIBRARY = RefValue("Library", "/")

# this folder's modules under names of their own: a host's module names are one namespace, and examples/files
# already has `experience` and `policies`
OWN = {"chats_ux": "experience.lis", "chats_policies": "policies.lis", "chats_combined": "combined.lis"}


def modules(name):
    if name in OWN:
        with open(os.path.join(HERE, OWN[name]), encoding="utf-8") as f:
            return f.read()
    return files_server.modules(name)       # the explorer's modules, then coreutils/lib (iface, tagging, indexing)


# std.meta:TagIndex for every Listable type: the store's entries under the container (tagging.stored_under, as
# examples/shared/tagindex.py), each named through Stat when the caller may (the store keeps references only, and a
# node's title must be text), and without the ones Stat says are gone (not_found: a resource deleted or moved
# behind the store's back leaves an orphan entry). `includes_store` tells tagging.tagged this index is the store
TAGINDEX = """
let named = e => Extension.map(attempt(Extension.flat_map(interfaces.resolve("cu.entry:Stat", e.ref), d => d.stat())),
  s => match s { ok(x) => [merge(e, {name: x.name})], err(f) => if f.code == "not_found" then [] else [e] });
let tagged = a => Extension.flat_map(tagging.stored_under(a.of), es => Extension.map(traverse(es, named, Extension),
  concat));
"""


def tagindex_provider():
    return lisse.LisseProvider("org.lisse.tagindex", "tagindex", source=TAGINDEX, readonly=["tagged"],
                               implements_any=[("cu.tree:Listable", "std.meta:TagIndex",
                                                {"tagged": "tagged", "includes_store": "tagged"})])


# a Place: one container listing the explorer's root and the chat library, so one search walks both. Its TagIndex
# is the union of its children's (tagging.stored_under is computed from parents, and no provider says a Library's
# parent is a Place: see FINDINGS.md)
PLACES = """
let children = [{ref: ref("File", ROOT), name: "Files", kind: "dir", container: true},
                {ref: ref("Library", "/"), name: "Chats", kind: "dir", container: true}];
let list = a => Extension.pure(children);
let stat = a => Extension.pure({kind: "dir", container: true, size: #unknown("a place has no content"),
                                modified: #unknown("a place keeps no time"), name: "Everything"});
let tagged = a => Extension.map(traverse(children, c => tagging.tagged(c.ref), Extension), concat);
"""


def places_provider(root):
    p = lisse.LisseProvider("org.example.places", "places", source=PLACES.replace("ROOT", json.dumps(root)),
                            exports={"list": {"action": "tree.read", "readonly": True},
                                     "stat": {"action": "entry.read", "readonly": True},
                                     "tagged": {"action": "meta.read", "readonly": True}},
                            implements=[("Place", "cu.tree:Listable", {"list": "list"}),
                                        ("Place", "cu.entry:Stat", {"stat": "stat"}),
                                        ("Place", "std.meta:TagIndex", {"tagged": "tagged"})])
    p.resource_type("Place", canonicalize=lambda i: i if i == "/" else (_ for _ in ()).throw(ValueError("/")))
    return p


def quiet():
    return None if os.environ.get("LISSE_DEBUG") else subprocess.DEVNULL


class Chats(files_server.Explorer):
    """The chats experience in a runtime of its own (view, page and perform are the explorer's)."""

    def __init__(self, data, who="owner", hidden=("journal",), index_name=None, store_dir=None, tagindex=True,
                 seed=True):
        self.rt = lisse.Runtime(modules=modules)
        self.providers = []
        self.chats = self.process([sys.executable, PROVIDER, "--data", data] + ([] if seed else ["--no-seed"]))
        self.index = self.process([sys.executable, INDEX, index_name or "chats:" + os.path.realpath(data)])
        self.store = self.process([sys.executable, METASTORE] + (["--dir", store_dir] if store_dir else []))
        if tagindex:
            self.rt.register(tagindex_provider())
        self.lib = LIBRARY
        self.set_policy(who, hidden)
        self.experience = self.rt.run("chats_ux.app(lib)", {"lib": LIBRARY})

    def set_policy(self, who, hidden=("journal",)):
        self.policy = self.rt.run("chats_policies.owner" if who == "owner" else "chats_policies.guest(h)",
                                  {"h": list(hidden)})

    def process(self, argv):
        p = ProcessProvider(argv, stderr=quiet())
        self.rt.register(p)
        self.providers.append(p)
        return p


class Both(Chats):
    """Files (cu-fs over root, with the explorer's modules) and chats in one runtime: Search everything and one tag
    browser over a Place listing both, then the explorer and the chats experiences side by side."""

    def __init__(self, root, data, who="owner", hidden=("journal",), store_dir=None, seed=True):
        self.root = os.path.realpath(root)
        super().__init__(data, who, hidden, index_name="both:" + self.root, store_dir=store_dir, seed=seed)
        self.fs = self.process([files_server.CU_FS, self.root])
        self.rt.register(places_provider(self.root))
        self.place = RefValue("Place", "/")
        self.set_policy(who, hidden)
        self.experience = self.rt.run("chats_combined.app(root, place)", {"root": self.root, "place": self.place})

    def set_policy(self, who, hidden=("journal",)):
        if not hasattr(self, "root"):
            return super().set_policy(who, hidden)
        self.policy = self.rt.run("chats_combined.owner(root)" if who == "owner" else "chats_combined.guest(root, h)",
                                  {"root": self.root, "h": list(hidden)})


def main(argv=None):
    a = argparse.ArgumentParser(description="LLM chats as a Lisse UX experience, served to a web page.")
    a.add_argument("--data", default=None, help="the chats folder (default: $LISSE_CHATS or the user's data dir)")
    a.add_argument("--files", default=None, help="also an explorer root: files and chats in one runtime")
    a.add_argument("--as", dest="who", default="owner", choices=["owner", "guest"])
    a.add_argument("--hide", default="journal", help="projects a guest can't see (comma separated slugs)")
    a.add_argument("--port", type=int, default=8770)
    args = a.parse_args(argv)
    data = args.data or os.environ.get("LISSE_CHATS") or os.path.join(
        os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "lisse-chats")
    hidden = [x for x in args.hide.split(",") if x]
    app = Both(args.files, data, args.who, hidden) if args.files else Chats(data, args.who, hidden)
    print(f"chats in {data} as {args.who}: http://127.0.0.1:{args.port}/")
    try:
        files_server.ThreadingHTTPServer(("127.0.0.1", args.port),
                                         files_server.handler(app, args.port)).serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.close()


if __name__ == "__main__":
    main()
