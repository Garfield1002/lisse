"""A file explorer: the experience of experience.lis over the coreutils `fs` provider, served to a web page.

    cargo build --manifest-path coreutils/Cargo.toml -p cu-fs
    python3 examples/files/server.py ROOT [--as owner|guest] [--port 8766]

then open http://127.0.0.1:8766/. The page (index.html) is a generic Lisse UX web frontend: it renders views
(spec/ux.md §3) and sends back paths and inputs; it holds no authority. Every read and action runs here, in the
context of the chosen policy (policies.lis), confined to ROOT.

    POST /api/view     {path, depth?}                  -> {view, trail} | {fault}
    POST /api/page     {path, window}                  -> {total, offset, items: [{key, view, outline, cells}]}
                                                       | {fault}
                       (ux.page, spec/ux.md §3: one window of the collection at path. window: {offset?, limit?
                       (at most 500), filter? (keys containing it), sort?: {by?, descending?}, columns? (child
                       ids: their depth-0 views are the cells), depth? (0 to 2)}. Every key is read; nodes are
                       built, and read, for the window's items only, unless sort.by names a column: then that
                       column is read for every item)
    POST /api/perform  {path, values, approved?}       -> {result} | {fault} | {approval: [lines]}

An action whose availability is #ask (or #unknown, then #ask once its inputs are known) runs inside extension.sudo;
the approve hook allows it only if the invocations it covers are exactly the `approved` lines the page showed the
user. Without them the answer is {approval: lines}: the page asks the user, and sends the same request again with
them.
"""
import argparse
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, ROOT)
import lisse                                    # noqa: E402
from lisse import ux                            # noqa: E402
from lisse.sdk import ProcessProvider           # noqa: E402
from lisse.show import show                     # noqa: E402

CU_FS = os.path.join(ROOT, "coreutils", "target", "debug", "cu-fs")
FEATURES = os.path.join(HERE, "features")      # features/NAME.lis: modules adding nodes (experience.lis)
PROVIDERS = os.path.join(HERE, "providers")    # providers/NAME.py: `python3 NAME.py ROOT` serves a provider
RUN = threading.Lock()                          # the provider is one process: one execution at a time

MAX_LIMIT = 500                                 # rows per /api/page window


def what(request):
    """The invocations an elevation would cover, as lines (as examples/notes/app.py shows them)."""
    effects = request.get("effects", {})
    lines = [f"{k['cmd']} {show(k.get('args', {}))}" for k in effects.get("known", [])]
    return lines + (["and what they lead to"] if effects.get("dynamic") else [])


sys.path.insert(0, os.path.join(ROOT, "coreutils"))
from lsh import lib_loader                      # noqa: E402  coreutils/lib: `cu` (generic consumers), `iface`
_HERE_MODULES = lisse.DirectoryLoader(HERE)


def modules(name):
    """The explorer's modules (this folder: experience, policies, features.*), then the coreutils library: `cu` (the
    generic consumers of coreutils/lib/cu.lis) and `iface` (the interface catalogue, coreutils/lib/interfaces.lis)."""
    found = _HERE_MODULES(name)
    return found if found is not None else lib_loader(name)


def discover(folder, ext, only=None):
    """The names of folder/*.ext, sorted; `only` (a list of names, or None for all) selects some."""
    if not os.path.isdir(folder):
        return []
    names = sorted(n[:-len(ext)] for n in os.listdir(folder) if n.endswith(ext) and not n.startswith("_"))
    return [n for n in names if only is None or n in only]


def reused(root):
    """Other coreutils providers, when built: their argv. cu-archive (archives are reached by converting a File);
    cu-git only when root is the top of a git repository (it serves one repository, named when it starts). Both
    declare their operations readonly (they only read)."""
    debug = os.path.join(ROOT, "coreutils", "target", "debug")
    out = []
    git = os.path.join(debug, "cu-git")
    if os.path.exists(git) and os.path.isdir(os.path.join(root, ".git")):
        out.append([git, root])
    archive = os.path.join(debug, "cu-archive")
    if os.path.exists(archive):
        out.append([archive])
    return out


def env_list(name):
    v = os.environ.get(name)
    return None if v is None else [x for x in v.split(",") if x]


class Explorer:
    """One root, one policy: views and actions of the experience, for the web page."""

    def __init__(self, root, who="owner", fs_binary=CU_FS, features=None, providers=None):
        """features / providers: names under features/ and providers/ (default: $LISSE_FEATURES /
        $LISSE_PROVIDERS, comma separated, else all of them)."""
        self.root = os.path.realpath(root)
        self.rt = lisse.Runtime(modules=modules)
        self.fs = ProcessProvider([fs_binary, self.root], stderr=subprocess.DEVNULL)
        self.rt.register(self.fs)
        self.providers = [self.fs]
        for name in discover(PROVIDERS, ".py", providers if providers is not None else env_list("LISSE_PROVIDERS")):
            p = ProcessProvider([sys.executable, os.path.join(PROVIDERS, name + ".py"), self.root],
                                stderr=None if os.environ.get("LISSE_DEBUG") else subprocess.DEVNULL)
            self.rt.register(p)
            self.providers.append(p)
        for argv in reused(self.root):                  # cu-git, cu-archive: optional (features/vcs.lis, archives.lis)
            p = ProcessProvider(argv, stderr=None if os.environ.get("LISSE_DEBUG") else subprocess.DEVNULL)
            self.rt.register(p)
            self.providers.append(p)
        self.features = discover(FEATURES, ".lis", features if features is not None else env_list("LISSE_FEATURES"))
        self.policy = self.rt.run(f"policies.{who}(root)", {"root": self.root})
        feats = "[" + ", ".join("features." + n for n in self.features) + "]"
        self.experience = self.rt.run(f"experience.app(root, {feats})", {"root": self.root})

    def close(self):
        for p in self.providers:
            p.close()

    def frontend(self, approved=None):
        """A frontend whose context approves an elevation only when it covers exactly `approved` (lines)."""
        asked = []

        def approve(request):
            lines = what(request)
            asked.append(lines)
            return approved is not None and lines == approved
        ctx = self.rt.create_context("explorer", self.policy, approve=approve)
        return ux.Frontend(self.rt, ctx, self.experience), asked

    def view(self, path, depth=2):
        fe, _ = self.frontend()
        found = fe.resolve(path)
        if found["rest"]:
            raise lisse.Fault("not_found", f"{'/'.join(found['path'])} is an action")
        return {"view": ux.plain(fe.view(found["node"], found["path"], depth)), "trail": ux.plain(found["trail"])}

    def page(self, path, window):
        """One window of the collection at path (ux.page): {total, offset, items: [{key, view, outline, cells}]}."""
        fe, _ = self.frontend()
        found = fe.resolve(path)
        if found["rest"]:
            raise lisse.Fault("not_found", f"{'/'.join(found['path'])} is an action")
        return ux.plain(fe.page(found["node"], found["path"], window))

    def perform(self, path, texts, approved=None):
        """Run the action at path with its inputs given as text (read by their types, as the CLI reads them)."""
        fe, asked = self.frontend(approved)
        found = fe.resolve(path)                # found once: this node is the one that runs
        node, path = found["node"], list(found["path"])
        if found["rest"]:
            raise lisse.Fault("not_found", f"no {'/'.join(path + found['rest'])}")
        view = fe.view(node, path, 0)
        if view["kind"] != "action":
            raise lisse.Fault("ux", f"{'/'.join(path) or 'the root'} is a {view['kind']}, not an action")
        by_name = {i["name"]: i for i in view["inputs"]}
        values = {}
        for name, text in texts.items():
            if name not in by_name:
                raise lisse.Fault("ux", f"{view['title']} has no input {name}")
            if text == "" and not by_name[name].get("required"):
                continue                        # an empty optional field: not given
            try:
                values[name] = fe.parse_input(by_name[name], text)
            except ux.UsageError as e:
                raise lisse.Fault("ux", str(e)) from None
        elevate = fe.elevation(node, view, values) == "ask"
        try:
            result = fe.perform(node, values, elevate=elevate)
        except lisse.Fault as f:
            if elevate and asked and asked[-1] != approved:     # not approved: say what needs approving
                return {"approval": asked[-1]}
            raise
        return {"result": ux.plain(result), "shown": show(result)}


def window(w):
    """A /api/page window, checked lightly (ux.page checks it again: unknown fields are its fault `contract`)."""
    if not isinstance(w, dict):
        raise ValueError("window: a record")
    for k in ("offset", "limit", "depth"):
        if k in w and (not isinstance(w[k], int) or isinstance(w[k], bool) or w[k] < 0):
            raise ValueError(f"window.{k}: a natural number")
    if w.get("depth", 0) > 2:
        raise ValueError("window.depth: 0 to 2")
    if "filter" in w and not isinstance(w["filter"], str):
        raise ValueError("window.filter: a string")
    cols = w.get("columns", [])
    if not (isinstance(cols, list) and all(isinstance(c, str) for c in cols)):
        raise ValueError("window.columns: a list of strings")
    so = w.get("sort", {})
    if not (isinstance(so, dict) and isinstance(so.get("by", ""), str) and isinstance(so.get("descending", False), bool)):
        raise ValueError("window.sort: {by?: string, descending?: bool}")
    return dict(w, limit=min(w.get("limit", 100), MAX_LIMIT))


def handler(explorer, port):
    page = os.path.join(HERE, "index.html")
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.headers.get("Host") not in hosts:          # a rebound DNS name: not us
                return self.reply(421, {"error": "wrong host"})
            if self.path not in ("/", "/index.html"):
                return self.reply(404, {"error": "not found"})
            with open(page, "rb") as f:
                self.send(200, "text/html; charset=utf-8", f.read())

        def do_POST(self):
            # the explorer can write files: only this page may call it. A custom header can't be sent cross-origin
            # without a preflight, which is never answered; the Host check stops DNS rebinding
            if self.headers.get("Host") not in hosts or self.headers.get("X-Lisse") != "1":
                return self.reply(403, {"error": "refused"})
            size = self.headers.get("Content-Length", "")
            if not (size.isascii() and size.isdigit()) or int(size) > 1 << 20:
                return self.reply(413, {"error": "too large"})
            try:
                body = json.loads(self.rfile.read(int(size)))
                path = body.get("path", [])
                if not (isinstance(path, list) and all(isinstance(s, str) for s in path)):
                    raise ValueError("path: a list of strings")
                with RUN:
                    if self.path == "/api/view":
                        depth = body.get("depth", 2)
                        if not isinstance(depth, int) or isinstance(depth, bool) or not 0 <= depth <= 4:
                            raise ValueError("depth: 0 to 4")
                        answer = explorer.view(path, depth)
                    elif self.path == "/api/page":
                        answer = explorer.page(path, window(body.get("window", {})))
                    elif self.path == "/api/perform":
                        values, approved = body.get("values", {}), body.get("approved")
                        if not (isinstance(values, dict) and all(isinstance(v, str) for v in values.values())):
                            raise ValueError("values: a record of strings")
                        if approved is not None and not (isinstance(approved, list)
                                                         and all(isinstance(s, str) for s in approved)):
                            raise ValueError("approved: a list of strings")
                        answer = explorer.perform(path, values, approved)
                    else:
                        return self.reply(404, {"error": "not found"})
            except lisse.Fault as f:
                answer = {"fault": {"code": f.code, "message": f.message}}
            except (ValueError, AttributeError) as e:
                return self.reply(400, {"error": str(e)})
            except RecursionError:                              # JSON nested too deep for the decoder
                return self.reply(400, {"error": "nested too deep"})
            self.reply(200, answer)

        def reply(self, status, body):
            self.send(status, "application/json", json.dumps(body, ensure_ascii=False).encode())

        def send(self, status, kind, data):
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline'; "
                             "script-src 'unsafe-inline'; img-src 'self' data:")
            self.end_headers()
            try:
                self.wfile.write(data)
            except ConnectionError:         # the client left before the answer: nothing to tell it
                pass

        def log_message(self, *args):
            pass
    return Handler


def main(argv=None):
    a = argparse.ArgumentParser(description="A Lisse UX file explorer, served to a web page.")
    a.add_argument("root", help="the folder to explore (nothing outside it is allowed)")
    a.add_argument("--as", dest="who", default="owner", choices=["owner", "guest"], help="the policy (policies.lis)")
    a.add_argument("--port", type=int, default=8766)
    args = a.parse_args(argv)
    if not os.path.exists(CU_FS):
        sys.exit(f"{CU_FS} is missing: cargo build --manifest-path coreutils/Cargo.toml -p cu-fs")
    explorer = Explorer(args.root, args.who)
    print(f"exploring {explorer.root} as {args.who}: http://127.0.0.1:{args.port}/")
    try:
        ThreadingHTTPServer(("127.0.0.1", args.port), handler(explorer, args.port)).serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        explorer.close()


if __name__ == "__main__":
    main()
