#!/usr/bin/env python3
"""The horizontal-composability matrix (coreutils/PLAN.md): every generic consumer of lib/cu.lis x every resource
type the registered providers declare, each cell run on a sample whose truth is known (the fixture's bytes, children,
sizes; what is left after a remove or a stop) and classified

    free      works with no glue, and the result is the true one
    free*     works, with a caveat stated in CAVEATS (the result is right, but means less than the name says)
    glue      works only through an adapter (say which and why)
    degraded  only a weaker result is possible, and only on request (hash: adler32 computed in Lisse, never sha256)
    missing   would make sense; the provider doesn't implement it (the provider's call, not Lisse's)
    n/a       meaningless for the type (the reason is in OVERRIDES and checked against the providers)
    gap       should work, can't, because of Lisse or the catalogue (a finding)
    fail      wrong result, an unexpected fault, or a recorded reason that no longer holds

Every cell that isn't free carries its reason, and each reason is checked when the matrix runs (an n/a "has no
content" checks that the type implements no content interface, a missing "only the staging root is writable"
checks that the write is refused so). Types that aren't resources (http's Address, a connection target for
policies) are left out of the matrix.

    python3 coreutils/matrix.py                  # print the table
    python3 coreutils/matrix.py --write          # and write it into coreutils/FINDINGS.md between the markers
    python3 coreutils/matrix.py --mock           # the in-process mock providers' types too
    python3 coreutils/matrix.py -v               # each cell's outcome
    python3 coreutils/matrix.py --mode native    # the same cells run by cu-utils (lib/cun.lis), or `mixed`: cu.lis
                                                 # over native pieces (lsh.MIXED, the module cum)
    python3 coreutils/matrix.py --compare        # all three modes, and whether they agree (see compare())

Fixtures are built here, in a temporary directory: files and directories, a tar and a zip made with Python, a git
repository, a local http.server serving the directory, and processes started through the proc provider.
"""

import argparse
import contextlib
import re
import functools
import hashlib
import http.server
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import zipfile
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import lsh  # noqa: E402
import lisse  # noqa: E402

FINDINGS = os.path.join(HERE, "FINDINGS.md")
START, END = "<!-- matrix:start -->", "<!-- matrix:end -->"
NOT_RESOURCES = {"Address": "http's connection target (host:port) for policies: no content, children or state"}


class Fixtures:
    """Files, archives, a git repository, an http server; and the session (with its providers) they are used in."""

    def __init__(self):
        self.dir = tempfile.mkdtemp(prefix="cu-matrix-")
        d = self.dir
        os.makedirs(os.path.join(d, "tree", "sub", "deep"))
        os.makedirs(os.path.join(d, "tree", "empty"))
        self.write("tree/a.txt", b"alpha\nbeta\ngamma\n")
        self.write("tree/sub/b.txt", "café été\nsecond line\n".encode())
        self.write("tree/sub/deep/c.txt", b"deep one\n")
        self.write("tree/bin.dat", bytes(range(256)))
        self.write("scratch.txt", b"scratch\n")
        self.write("victim.txt", b"remove me\n")
        with tarfile.open(os.path.join(d, "t.tar"), "w") as t:
            t.add(os.path.join(d, "tree"), arcname="tree")
        with zipfile.ZipFile(os.path.join(d, "z.zip"), "w") as z:
            z.write(os.path.join(d, "tree", "a.txt"), "a.txt", compress_type=zipfile.ZIP_DEFLATED)
            z.write(os.path.join(d, "tree", "sub", "b.txt"), "sub/b.txt", compress_type=zipfile.ZIP_STORED)
        with tarfile.open(os.path.join(d, "nest.tar"), "w") as t:      # archives in an archive
            t.add(os.path.join(d, "t.tar"), arcname="t.tar")
            t.add(os.path.join(d, "z.zip"), arcname="z.zip")
        self.repo = os.path.join(d, "repo")
        os.makedirs(os.path.join(self.repo, "src"))
        with open(os.path.join(self.repo, "README"), "w") as f:
            f.write("hello from git\nsecond line\n")
        with open(os.path.join(self.repo, "src", "main.c"), "w") as f:
            f.write("int main() { return 0; }\n")
        env = dict(os.environ, GIT_AUTHOR_NAME="m", GIT_AUTHOR_EMAIL="m@example.org", GIT_COMMITTER_NAME="m",
                   GIT_COMMITTER_EMAIL="m@example.org", GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null")
        for argv in (["git", "init", "-q", "-b", "main"], ["git", "add", "."], ["git", "commit", "-q", "-m", "first: hello"]):
            subprocess.run(argv, cwd=self.repo, env=env, check=True, capture_output=True)
        self.head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo, capture_output=True, text=True,
                                   check=True).stdout.strip()
        # an archive in git, on a side branch (HEAD's tree, which the git cells check, is unchanged)
        shutil.copy(os.path.join(d, "z.zip"), os.path.join(self.repo, "z.zip"))
        for argv in (["git", "checkout", "-q", "-b", "archives"], ["git", "add", "z.zip"],
                     ["git", "commit", "-q", "-m", "an archive"], ["git", "checkout", "-q", "main"]):
            subprocess.run(argv, cwd=self.repo, env=env, check=True, capture_output=True)
        self.archives = subprocess.run(["git", "rev-parse", "archives"], cwd=self.repo, capture_output=True,
                                       text=True, check=True).stdout.strip()
        self.blob = subprocess.run(["git", "rev-parse", "HEAD:README"], cwd=self.repo, capture_output=True,
                                   text=True, check=True).stdout.strip()
        self.tree_hash = subprocess.run(["git", "rev-parse", "HEAD^{tree}"], cwd=self.repo, capture_output=True,
                                        text=True, check=True).stdout.strip()
        handler = functools.partial(_QuietHandler, directory=d)
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.port}"

    def write(self, rel, data):
        with open(os.path.join(self.dir, rel), "wb") as f:
            f.write(data)

    def path(self, rel):
        return os.path.join(self.dir, rel)

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        shutil.rmtree(self.dir, ignore_errors=True)


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_PUT(self):                         # http's Writable: PUT replaces the file (only under the fixture dir)
        path = self.translate_path(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        data = self.rfile.read(n) if n else b""
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            data = b""
            while True:
                size = int(self.rfile.readline().strip() or b"0", 16)
                if size == 0:
                    self.rfile.readline()
                    break
                data += self.rfile.read(size)
                self.rfile.readline()
        with open(path, "wb") as f:
            f.write(data)
        self.send_response(204)
        self.end_headers()


A_TXT = b"alpha\nbeta\ngamma\n"
GREETING = b"hello\nworld\n"                # the kv sample every write copies from


def q(s):
    return json.dumps(s)


def ref(t, i):
    return f"ref({q(t)}, {q(i)})"


def tree_of(path):
    """An fs directory as {name: bytes | dict} (what cp -r made, or the fixture's truth)."""
    out = {}
    for n in sorted(os.listdir(path)):
        p = os.path.join(path, n)
        if os.path.isdir(p) and not os.path.islink(p):
            out[n] = tree_of(p)
        else:
            with open(p, "rb") as f:
                out[n] = f.read()
    return out


def tree_lines(t, depth=0):
    """What cu.tree shows for a {name: bytes | dict} tree."""
    out = []
    for n, v in sorted(t.items()):
        out.append("  " * depth + n + ("/" if isinstance(v, dict) else ""))
        if isinstance(v, dict):
            out += tree_lines(v, depth + 1)
    return out


def du_of(t):
    files = [v for v in _leaves(t)]
    return {"bytes": sum(len(v) for v in files), "files": len(files), "unknown": 0}


def _leaves(t):
    for v in t.values():
        if isinstance(v, dict):
            yield from _leaves(v)
        else:
            yield v


def changed(e):
    """e with its first line replaced: what diff is compared with."""
    first, sep, rest = e.partition(b"\n")
    return b"changed\n" + rest if sep else b"changed\n"


def start_of(pid):
    with open(f"/proc/{pid}/stat", "rb") as f:
        st = f.read()
    return int(st[st.rindex(b")") + 2:].split()[19])


def pid_state(pid):
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            st = f.read()
        return st[st.rindex(b")") + 2:].split()[0].decode()
    except (OSError, ValueError):
        return None


def children_of(pid):
    out = []
    for d in os.listdir("/proc"):
        if d.isdigit():
            with contextlib.suppress(OSError, ValueError):
                with open(f"/proc/{d}/stat", "rb") as f:
                    st = f.read()
                if int(st[st.rindex(b")") + 2:].split()[1]) == pid:
                    out.append(int(d))
    return sorted(out)


def eventually(pred, seconds=3.0):
    end = time.time() + seconds
    while True:
        v = pred()
        if v or time.time() > end:
            return v
        time.sleep(0.05)


# ------------------------------------------------------------------------------------------------- samples

def samples(fx, s):
    """type -> its sample: Lisse sources for the references each consumer needs, and the truth to check against.

    r: a thing with content, e: its bytes; st: what stat of r (or c) must say (fields given only); c: a container,
    kids: its children's names, tree: cu.tree's lines (or a check), du: {bytes, files, unknown} (of c, else r),
    ctree: what cp -r of c into an fs folder must make; w: a writable thing, back(cx): its bytes read back;
    into: a container to cp -r into, into_back(cx): the tree made there; x: a thing to remove, gone(cx); k: a running
    thing, stopped(cx); f: a Retained stream, follow: its lines; q: a search query, hit: (type, id) it must find.
    Checks are values or functions(got) -> None | what's wrong."""
    out = {}
    kv = s.rt.providers["org.lisse.coreutils.kv"].store
    fs_tree = tree_of(fx.path("tree"))
    os.makedirs(fx.path("into"), exist_ok=True)
    os.makedirs(fx.path("cpr"), exist_ok=True)
    out["File"] = {"r": ref("File", fx.path("tree/a.txt")), "e": A_TXT,
                   "st": {"kind": "file", "size": ("known", 17), "name": "a.txt"},
                   "c": ref("File", fx.path("tree")), "kids": ["a.txt", "bin.dat", "empty", "sub"],
                   "tree": tree_lines(fs_tree), "du": du_of(fs_tree), "ctree": fs_tree,
                   "w": ref("File", fx.path("scratch.txt")), "back": lambda cx: _read(fx.path("scratch.txt")),
                   "into": ref("File", fx.path("into")), "into_back": lambda cx: tree_of(fx.path("into/cpr-in")),
                   "x": ref("File", fx.path("victim.txt")), "gone": lambda cx: not os.path.exists(fx.path("victim.txt")),
                   "q": "alpha", "hit": ("File", fx.path("tree/a.txt"))}
    out["Url"] = {"r": ref("Url", fx.url + "/tree/a.txt"), "e": A_TXT,
                  "st": {"kind": "file", "size": ("known", 17), "name": "a.txt"},
                  "du": {"bytes": 17, "files": 1, "unknown": 0},
                  "w": ref("Url", fx.url + "/scratch-url.txt"), "back": lambda cx: _read(fx.path("scratch-url.txt")),
                  "into": ref("Url", fx.url + "/into/"), "x": ref("Url", fx.url + "/victim.txt"), "q": "alpha"}
    home = os.environ["HOME"]
    out["Var"] = {"r": ref("Var", "HOME"), "e": home.encode(),
                  "st": {"kind": "file", "size": ("known", len(home.encode())), "name": "HOME"},
                  "du": {"bytes": len(home.encode()), "files": 1, "unknown": 0},
                  "w": ref("Var", "CU_MATRIX_SCRATCH"),
                  "back": lambda cx: cx.run('cu.cat(ref("Var", "CU_MATRIX_SCRATCH"))').encode(),
                  "x": ref("Var", "CU_MATRIX_VICTIM"),
                  "gone": lambda cx: cx.fault_code('cu.stat(ref("Var", "CU_MATRIX_VICTIM"))') == "not_found",
                  "q": "HOME", "hit": ("Var", "HOME")}

    def env_truth(cx):
        names = [e["name"] for e in cx.run('cu.ls(ref("Env", "env"))')]
        want = set(os.environ) | {"CU_MATRIX_SCRATCH", "CU_MATRIX_VICTIM"}
        if set(names) != want:
            raise _Wrong(f"names differ: {sorted(set(names) ^ want)[:5]}")
        vals = {n: (os.environ[n] if n in os.environ else cx.run(f'cu.cat(ref("Var", {q(n)}))')).encode()
                for n in names}
        return names, vals

    def env_kids(got):
        want = set(os.environ) | {"CU_MATRIX_SCRATCH", "CU_MATRIX_VICTIM"}
        return None if set(got) == want and len(got) == len(want) else f"names differ: {sorted(set(got) ^ want)[:5]}"
    out["Env"] = {"c": ref("Env", "env"), "st": {"kind": "dir", "name": "env"}, "kids": env_kids,
                  "tree": lambda got: env_kids([x for x in got]),
                  "du": lambda got, cx: _eq(got, du_of(env_truth(cx)[1])),
                  "ctree": lambda got, cx: _eq(got, env_truth(cx)[1]), "q": "HOME"}
    # archives are reached by explicit conversion only: the samples are what resource.convert and cu.find give
    # (no Member id is written by hand: its grammar is the archive provider's)
    if {"File", "Archive", "Member"} <= {t for p in s.rt.providers.values() for t in p.resource_types}:
        arch = lisse.show(s.run(f'resource.convert({ref("File", fx.path("t.tar"))}, "Archive")'))
        found = s.run(f'cu.find({arch}, "")')
        member = {(e["depth"], e["name"]): lisse.show(e["ref"]) for e in found}
        out["Archive"] = {"c": arch, "st": {"kind": "dir", "name": "t.tar"}, "kids": ["tree"],
                          "tree": tree_lines({"tree": fs_tree}), "du": du_of(fs_tree), "ctree": {"tree": fs_tree},
                          "into": arch, "x": arch}
        out["Member"] = {"r": member[(1, "a.txt")], "e": A_TXT,
                         "st": {"kind": "file", "size": ("known", 17), "name": "a.txt"},
                         "c": member[(0, "tree")], "kids": sorted(fs_tree), "tree": tree_lines(fs_tree),
                         "du": du_of(fs_tree), "ctree": fs_tree,
                         "w": member[(1, "a.txt")], "into": member[(0, "tree")], "x": member[(1, "a.txt")], "q": "alpha"}
    git_tree = {"README": b"hello from git\nsecond line\n", "src": {"main.c": b"int main() { return 0; }\n"}}
    out["Commit"] = {"c": ref("Commit", fx.head), "st": {"kind": "dir", "name": fx.head},
                     "kids": ["README", "src"], "tree": tree_lines(git_tree), "du": du_of(git_tree), "ctree": git_tree,
                     "w": ref("Commit", fx.head), "into": ref("Commit", fx.head), "x": ref("Commit", fx.head),
                     "q": "hello", "hit": ("Commit", fx.head)}
    out["Entry"] = {"r": ref("Entry", fx.head + ":README"), "e": git_tree["README"],
                    "st": {"kind": "file", "size": ("known", 27), "name": "README"},
                    "c": ref("Entry", fx.head + ":src"), "kids": ["main.c"], "tree": ["main.c"],
                    "du": du_of(git_tree["src"]), "ctree": git_tree["src"],
                    "w": ref("Entry", fx.head + ":README"), "into": ref("Entry", fx.head + ":src"),
                    "x": ref("Entry", fx.head + ":README"), "q": "hello", "hit": ("Entry", fx.head + ":README")}
    out["Processes"] = {"c": ref("Processes", "all"), "st": {"kind": "dir", "name": "processes"},
                        "kids": lambda got: None if str(os.getpid()) in got and all(n.isdigit() for n in got)
                        else "not the process table",
                        "tree": lambda got: None if str(os.getpid()) in got and all(not x.startswith(" ") for x in got)
                        else "not the flat table"}
    if "proc" in {p.namespace for p in s.rt.providers.values()}:
        _proc_samples(fx, s, out)
    out["Address"] = {}
    out["MockFile"] = {"r": ref("MockFile", "/docs/a.txt"), "e": A_TXT, "c": ref("MockFile", "/docs/deep"),
                       "kids": ["c.md"], "tree": ["c.md"], "du": {"bytes": 24, "files": 1, "unknown": 0},
                       "st": {"kind": "file", "size": ("known", 17), "name": "a.txt"},
                       "ctree": {"c.md": b"# title\nbody with alpha\n"},
                       "w": ref("MockFile", "/scratch"), "x": ref("MockFile", "/noeol.txt"),
                       "into": ref("MockFile", "/docs/empty"), "q": "alpha", "hit": ("MockFile", "/docs/a.txt")}
    out["KvKey"] = {"r": ref("KvKey", "greeting"), "e": GREETING, "w": ref("KvKey", "scratch"),
                    "st": {"kind": "file", "size": ("known", 12), "name": "greeting"},
                    "du": {"bytes": 12, "files": 1, "unknown": 0}, "back": lambda cx: kv.get("scratch")}
    if "MockFile" in {t for p in s.rt.providers.values() for t in p.resource_types}:
        mock = s.rt.providers["org.lisse.coreutils.mock"].tree
        out["MockFile"]["back"] = lambda cx: mock.get("scratch")
        out["MockFile"]["gone"] = lambda cx: "noeol.txt" not in mock
        out["MockFile"]["into_back"] = lambda cx: _mock_tree(mock["docs"]["empty"]["cpr-in"])
    return out


def _mock_tree(t):
    return {k: _mock_tree(v) if isinstance(v, dict) else v for k, v in t.items()}


def _proc_samples(fx, s, out):
    def exec_(argv, **kw):
        extra = "".join(f", {k}: {lisse.show(v)}" for k, v in kw.items())
        # a job lives for its execution unless promoted (spec/composition.md §2): every cell is an execution of
        # its own, so the fixtures' jobs are kept for the session's context (released when it closes)
        return s.run(f"do Extension {{ e <- proc.exec({{argv: {json.dumps(argv)}{extra}}}); "
                     f"_ <- handle.promote(e.exec); <- Extension.pure(e) }}")

    def wait(e):
        s.run(f"proc.wait({{of: {lisse.show(e['exec'])}, seconds: 5}})")
    e = exec_(["echo", "hello exec"])
    wait(e)
    done = exec_(["true"])
    wait(done)
    bye = exec_(["echo", "bye"])
    wait(bye)
    # long enough for a whole run (--compare runs three modes back to back); stopped at the end (stop_later)
    running = exec_(["sleep", "600"])
    sleeper = exec_(["sleep", "600"])
    cat = exec_(["cat"], pipe_stdin=True)
    chain = exec_(["sh", "-c", "sh -c 'sleep 600 & wait' & wait"])     # sh -> sh -> sleep: a process tree
    a = chain["process"].value
    apid = int(a.ref.split("@")[0])
    b = eventually(lambda: children_of(apid))
    c = eventually(lambda: children_of(b[0]) if b else []) if b else []
    show = lisse.show
    out["Exec"] = {"r": show(e["exec"]), "e": b"hello exec\n", "c": show(e["exec"]),
                   "st": {"kind": "dir", "name": e["exec"].ref.split("/")[-1]},
                   "kids": ["stderr", "stdout"], "tree": ["stderr", "stdout"],
                   "du": {"bytes": 11, "files": 2, "unknown": 0}, "ctree": {"stderr": b"", "stdout": b"hello exec\n"},
                   "w": show(cat["exec"]),
                   "back": lambda cx: (cx.run(f"proc.wait({{of: {show(cat['exec'])}, seconds: 5}})"),
                                       cx.run(f"cu.cat({show(cat['stdout'])})").encode())[1],
                   "into": show(e["exec"]),
                   "x": show(done["exec"]),
                   "gone": lambda cx: cx.fault_code(f"proc.status({{of: {show(done['exec'])}}})") == "not_found",
                   "k": show(running["exec"]),
                   "stopped": lambda cx: (lambda st: st["state"] == "exited" and st["signal"].value == "TERM")(
                       cx.run(f"proc.wait({{of: {show(running['exec'])}, seconds: 5}})")),
                   "q": "hello exec"}
    out["Output"] = {"r": show(e["stdout"]), "e": b"hello exec\n",
                     "st": {"kind": "file", "size": ("known", 11), "name": "stdout"},
                     "du": {"bytes": 11, "files": 1, "unknown": 0}, "w": show(e["stdout"]),
                     "f": show(e["stdout"]), "follow": ["hello exec"],
                     "x": show(bye["stdout"]),
                     "gone": lambda cx: cx.fault_code(f"cu.cat({show(bye['stdout'])})") == "not_found",
                     "q": "hello exec"}
    sp = sleeper["process"].value
    spid = int(sp.ref.split("@")[0])
    out["Process"] = {"c": show(a), "st": {"kind": "other", "container": True, "name": "sh"},
                      "kids": [str(x) for x in b], "tree": [f"{b[0]}/", f"  {c[0]}/"] if b and c else ["?"],
                      "k": show(sp), "stopped": lambda cx: eventually(lambda: pid_state(spid) in (None, "Z")),
                      "x": show(a), "q": "sleep", "hit": ("Process", f"{c[0]}@{start_of(c[0])}") if c else None}
    fx.stop_later = [chain["exec"], running["exec"], sleeper["exec"], cat["exec"]]


def _read(path):
    with contextlib.suppress(OSError):
        with open(path, "rb") as f:
            return f.read()
    return None


def _eq(got, want):
    return None if got == want else f"{lisse.show(got, limit=100)} != {lisse.show(want, limit=100)}"


class _Wrong(Exception):
    pass


def setup_extra(s):
    """Things some samples need beyond files: the env scratch variables (through the provider), the kv keys."""
    for name in ("CU_MATRIX_SCRATCH", "CU_MATRIX_VICTIM"):
        with contextlib.suppress(Exception):
            s.run(f'env.set({{of: ref("Var", {q(name)}), value: "x"}})')


# ------------------------------------------------------------------------------------------------- consumers

# The modes a cell can be run in: the module its `cu.` calls go to. interpreted: lib/cu.lis (the reference);
# native: lib/cun.lis (cu's functions run by cu-utils); mixed: lsh.MIXED (cu.lis over native pieces).
MODES = {"interpreted": "cu", "native": "cun", "mixed": "cum"}


def in_mode(src, mode):
    m = MODES[mode]
    return src if m == "cu" else re.sub(r"\bcu\.", m + ".", src)


class Cx:
    """One cell: the session, the type, its sample, what it implements; run() a Lisse source (its `cu.` calls in the
    cell's mode). log: what each run gave, in order (compare())."""

    def __init__(self, s, fx, rtype, smp, caps, types=(), mode="interpreted"):
        self.s, self.fx, self.type, self.smp, self.caps, self.types = s, fx, rtype, smp, caps, set(types)
        self.outcome = None
        self.kv = s.rt.providers["org.lisse.coreutils.kv"].store
        self.mode = mode
        self.log = []
        self.checked = None             # the log of the cell's own check (not of the reason's)

    def run(self, src):
        try:
            v = self.s.run(in_mode(src, self.mode))
        except lisse.Fault as f:
            self.log.append((src, ("fault", f.code)))
            raise
        self.log.append((src, ("ok", v)))
        return v

    def fault_code(self, src):
        try:
            self.run(src)
        except lisse.Fault as f:
            return f.code
        return None

    def check(self, want, got):
        if callable(want):
            try:
                return want(got, self) if want.__code__.co_argcount == 2 else want(got)
            except _Wrong as w:
                return str(w)
        return _eq(got, want)


def expected_content(consumer, e):
    text = e.decode("utf-8", "replace")
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return {
        "cat": text, "head": lines[:2], "tail": lines[-2:],
        "wc": {"lines": e.count(b"\n"), "words": len(text.split()), "chars": len(text), "bytes": len(e)},
        "grep": [{"n": i + 1, "text": x} for i, x in enumerate(lines) if "e" in x],
    }[consumer]


def check_expected(consumer, v, e):
    """What a content consumer must give for a sample whose content is e (bytes): None if right, else why not."""
    if consumer == "hash":
        if v.get("algorithm") != "sha256":
            return f"asked for sha256, got {v.get('algorithm')}"
        return None if v.get("digest") == hashlib.sha256(e).hexdigest() else f"digest {v}"
    want = expected_content(consumer, e)
    return None if v == want else f"{lisse.show(v, limit=80)} != {lisse.show(want, limit=80)}"


def _content(name, src):
    def run(cx):
        return check_expected(name, cx.run(src.format(r=cx.smp["r"])), cx.smp["e"])
    return run


def _cp_from(cx):
    cx.kv.pop("matrix-dst", None)
    cx.run(f'cu.cp({cx.smp["r"]}, ref("KvKey", "matrix-dst"))')
    return _eq(cx.kv.get("matrix-dst"), cx.smp["e"])


def _cp_to(cx):
    cx.run(f'cu.cp(ref("KvKey", "greeting"), {cx.smp["w"]})')
    return _eq(cx.smp["back"](cx), GREETING)


def _cpr_from(cx):
    if "File" in cx.types:
        dest = cx.fx.path("cpr")
        r = cx.run(f'cu.cp_r({cx.smp["c"]}, ref("File", {q(dest)}), {q(cx.type)})')
        got = tree_of(os.path.join(dest, cx.type))
    else:                                       # the mocks alone: into the mock's own tree
        mock = cx.s.rt.providers["org.lisse.coreutils.mock"].tree
        mock.setdefault("cpr", {})
        r = cx.run(f'cu.cp_r({cx.smp["c"]}, ref("MockFile", "/cpr"), {q(cx.type)})')
        got = _mock_tree(mock["cpr"][cx.type])
    bad = cx.check(cx.smp["ctree"], got)
    return bad or (f"errors {lisse.show(r['errors'], limit=80)}" if r["errors"] else
                   f"skipped {lisse.show(r['skipped'], limit=80)}" if r["skipped"] else None)


def _cpr_to(cx):
    src = cx.fx.path("tree/sub") if cx.type != "MockFile" else None
    srcref = ref("File", src) if src else ref("MockFile", "/docs/deep")
    want = tree_of(src) if src else {"c.md": b"# title\nbody with alpha\n"}
    r = cx.run(f'cu.cp_r({srcref}, {cx.smp["into"]}, "cpr-in")')
    return f"errors {lisse.show(r['errors'], limit=80)}" if r["errors"] else _eq(cx.smp["into_back"](cx), want)


NO_EOL = "\\ No newline at end of file"


def expected_diff(a, b):
    """What cu.diff must give for a and b = changed(a) (only the first line differs), in order, worked out here
    without cu.lis: {lines, hunks} as diff -u has them (NO_EOL after a last line without "\\n")."""
    def split(t):
        t = t.decode("utf-8", "replace")
        ls = t.split("\n")
        return (ls[:-1] if ls[-1] == "" else ls), (t == "" or t.endswith("\n"))
    al, a_eol = split(a)
    bl, b_eol = split(b)
    assert al[1:] == bl[1:] and (len(al) == 1 or a_eol == b_eol)
    out = ["- " + al[0]] + ([] if len(al) > 1 or a_eol else [NO_EOL])
    out += ["+ " + bl[0]] + ([] if len(bl) > 1 or b_eol else [NO_EOL])
    rest = []
    for i, x in enumerate(al[1:], 1):
        rest += ["  " + x] + ([NO_EOL] if i == len(al) - 1 and not a_eol else [])
    ctx, part = 0, []                   # the hunk: the change and 3 lines of context after it
    for x in rest:
        if x == NO_EOL or ctx < 3:
            part.append(x)
            ctx += x != NO_EOL
        else:
            break
    return {"lines": out + rest, "hunks": [{"a": 1, "a_len": 1 + ctx, "b": 1, "b_len": 1 + ctx, "lines": out + part}]}


def _diff(cx):
    e = cx.smp["e"]
    cx.kv["matrix-other"] = changed(e)
    v = cx.run(f'cu.diff({cx.smp["r"]}, ref("KvKey", "matrix-other"))')
    want = expected_diff(e, changed(e))
    if v["same"] is not False or v["minimal"] is not True:
        return f"same {v['same']}, minimal {v['minimal']}"
    if v["lines"] != want["lines"]:
        return f"lines {lisse.show(v['lines'], limit=100)}, not {lisse.show(want['lines'], limit=100)}"
    if v["hunks"] != want["hunks"]:
        return f"hunks {lisse.show(v['hunks'], limit=100)}, not {lisse.show(want['hunks'], limit=100)}"
    return None


def _stat(cx):
    v = cx.run(f'cu.stat({cx.smp.get("r") or cx.smp["c"]})')
    for k, want in cx.smp["st"].items():
        got = v.get(k)
        if isinstance(want, tuple):
            got = (got.tag, got.value) if got is not None else None
        if got != want:
            return f"{k}: {lisse.show(v.get(k))}, not {want}"
    return None


def _ls(cx):
    return cx.check(cx.smp["kids"], [e["name"] for e in cx.run(f'cu.ls({cx.smp["c"]})')])


def _tree(cx):
    return cx.check(cx.smp["tree"], cx.run(f'cu.tree({cx.smp["c"]})'))


def _find(cx):
    got = sorted(e["name"] for e in cx.run(f'cu.find({cx.smp["c"]}, "")'))
    t = cx.smp["tree"]
    if callable(t):                             # a check of names (a changing truth: the process table)
        return cx.check(t, got)
    want = sorted(x.strip().rstrip("/") for x in t)
    return None if got == want else f"{got[:6]} != {want[:6]}"


def _du(cx):
    return cx.check(cx.smp["du"], cx.run(f'cu.du({cx.smp.get("c") or cx.smp["r"]})'))


def _follow(cx):
    v = cx.run(f'cu.follow({cx.smp["f"]}, {{from: "start"}})')
    return _eq(v["lines"], cx.smp["follow"])


def _rm(cx):
    cx.run(f'cu.rm({cx.smp["x"]}, true)')
    return None if cx.smp["gone"](cx) else "still there"


def _stop(cx):
    cx.run(f'cu.stop({cx.smp["k"]})')
    return None if cx.smp["stopped"](cx) else "still running"


def _search(cx):
    v = cx.run(f'cu.search({q(cx.smp.get("q", "e"))})')
    hits = {(x["ref"].type, x["ref"].ref) for x in v}
    want = cx.smp.get("hit")
    if want and want in hits:
        return None
    return f"no {want} among {len(hits)} hits" if want else "no expected hit recorded"


CONTENT = ["Openable", "Readable"]
# consumer -> (the interfaces it needs, any of; the check run on the sample)
CONSUMERS = {
    "cat": (CONTENT, _content("cat", "cu.cat({r})")),
    "head": (CONTENT, _content("head", "cu.head({r}, 2)")),
    "tail": (CONTENT, _content("tail", "cu.tail({r}, 2)")),
    "wc": (CONTENT, _content("wc", "cu.wc({r})")),
    "grep": (CONTENT, _content("grep", 'cu.grep({r}, "e")')),
    "hash": (CONTENT + ["Hashable"], _content("hash", "cu.hash({r})")),
    "cp from": (CONTENT, _cp_from),
    "cp to": (["Writable"], _cp_to),
    "cp -r from": (["Listable"], _cpr_from),
    "cp -r into": (["Creatable"], _cpr_to),
    "diff": (CONTENT, _diff),
    "stat": (["Stat"], _stat),
    "ls": (["Listable"], _ls),
    "tree": (["Listable"], _tree),
    "find": (["Listable"], _find),
    "du": (["Stat"], _du),
    "follow": (["Retained"], _follow),
    "rm": (["Removable"], _rm),
    "stop": (["Stoppable"], _stop),
    "search": ([], _search),                 # a domain operation: discovered, never resolved for a type
}


# ------------------------------------------------------------------------------------------------- reasons
# Why a cell isn't free, each with a check that the reason holds on the providers as they are (a reason that stops
# holding makes the cell `fail`, so this table can't go stale silently). (consumer, type) -> (class, reason, check);
# check(cx) is None when the reason holds, else what contradicts it.

def lacks(*names):
    def check(cx):
        have = [n for n in names if n in cx.caps]
        return f"it implements {', '.join(have)}" if have else None
    return check


def faulted(code, part=""):
    def check(cx):
        o = cx.outcome
        if o is None or o[0] != "fault":
            return f"it didn't fail ({o[0] if o else 'not run'})"
        f = o[1]
        return None if f.code == code and part in f.message else f"{f.code}: {f.message}"
    return check


def both(*checks):
    def check(cx):
        for c in checks:
            bad = c(cx)
            if bad:
                return bad
        return None
    return check


def no_size(cx):
    v = cx.run(f'cu.stat({cx.smp.get("c") or cx.smp.get("r")})')
    return None if v["size"].tag == "unknown" else "it has a size"


def not_container(cx):
    v = cx.run(f'cu.stat({cx.smp.get("r") or cx.smp.get("c")})')
    return None if not cx.run(f"cu.is_container({lisse.show(v)})") else "it is a container"


def nothing_under_is_a_file(cx):
    es = cx.run(f'cu.find({cx.smp["c"]}, "", {{max_depth: 2}})')
    return None if es and all(e["kind"] != "file" for e in es) else "something under it is a file"


def adler32_only(cx):
    bad = faulted("no_implementation", "cu.content:Hashable")(cx)
    if bad:
        return bad
    v = cx.run(f'cu.hash({cx.smp["r"]}, "adler32")')
    want = "%08x" % zlib.adler32(cx.smp["e"])
    return None if v == {"algorithm": "adler32", "digest": want, "where": "lisse"} else f"adler32 {v}"


def no_search_hit(cx):
    v = cx.run(f'cu.search({q(cx.smp.get("q", "e"))})')
    hits = [x for x in v if x["ref"].type == cx.type]
    return f"{len(hits)} hits of this type" if hits else None


def stoppable(cx):
    return None if "Stoppable" in cx.caps else "it isn't Stoppable"


NO_CONTENT = "no content of its own"
_CONTENT_ROWS = ("cat", "head", "tail", "wc", "grep", "hash", "cp from", "diff")
OVERRIDES = {
    # content
    **{(c, t): ("n/a", NO_CONTENT + (" (its children are what it holds)" if t != "Process" else
                                     " (its output belongs to whoever started it: an Exec's Outputs)"),
                both(lacks(*CONTENT, "Hashable"), no_size))
       for c in _CONTENT_ROWS for t in ("Env", "Processes", "Process", "Archive")},
    **{(c, "Commit"): ("missing", "a commit's message is content git could serve (git show -s); the provider "
                                  "doesn't", lacks(*CONTENT, "Hashable")) for c in _CONTENT_ROWS},
    **{("hash", t): ("degraded", "no Hashable where the bytes are, and Lisse can't compute sha256 (no bitwise "
                                 "operations): only adler32, asked for by name (cu.hash(r, \"adler32\"))",
                     both(lacks("Hashable"), adler32_only))
       for t in ("Member", "Var", "Entry", "Exec", "Output", "KvKey")},
    # writing
    ("cp to", "Var"): ("free*", "sets cu-env's own copy of the environment: not the host's, not what cu-proc's "
                                "programs get (findings/env.md 1)", None),
    ("cp to", "Exec"): ("free*", "writes the program's stdin; reading the Exec back gives its stdout, which equals "
                                 "the input only because the program is `cat` (findings/proc.md 3)", None),
    ("cp to", "Member"): ("missing", "replacing a member means rewriting the archive (and writing its source "
                                     "back); the provider is read-only", lacks("Writable")),
    ("cp to", "Entry"): ("missing", "the git provider is read-only (writing would be a commit)", lacks("Writable")),
    ("cp to", "Commit"): ("n/a", "a commit has no content to replace", lacks("Writable")),
    ("cp to", "Output"): ("n/a", "only its program writes its output", lacks("Writable")),
    **{("cp to", t): ("n/a", NO_CONTENT, lacks("Writable")) for t in ("Env", "Processes", "Process", "Archive")},
    # cp -r
    **{("cp -r from", t): ("n/a", "not a container (cp copies it)", both(lacks("Listable"), not_container))
       for t in ("Var", "Url", "Output", "KvKey")},
    **{("cp -r from", t): ("n/a", "processes have no content: a copy is empty folders (a process's children) or "
                                  "nothing (the flat table)", nothing_under_is_a_file) for t in ("Process", "Processes")},
    **{("cp -r into", t): ("missing", "adding members means rewriting the archive; the provider is read-only",
                           lacks("Creatable")) for t in ("Member", "Archive")},
    ("cp -r into", "Url"): ("missing", "files only: http could name children by joining URLs and PUT files (it is "
                                       "Writable), but folders need WebDAV (MKCOL): plain HTTP has no mkdir",
                            both(lacks("Creatable"), lambda cx: None if "Writable" in cx.caps else "it isn't Writable")),
    **{("cp -r into", t): ("missing", "the git provider is read-only (it would be a commit)", lacks("Creatable"))
       for t in ("Commit", "Entry")},
    ("cp -r into", "Env"): ("n/a", "the environment is flat: variables, no folders", lacks("Creatable")),
    **{("cp -r into", t): ("n/a", "not a container", lacks("Creatable")) for t in ("Var", "Output", "KvKey")},
    **{("cp -r into", t): ("n/a", "its children are made by running programs, not by copying", lacks("Creatable"))
       for t in ("Exec", "Process", "Processes")},
    # entries
    **{(c, t): ("n/a", "not a container", both(lacks("Listable"), not_container))
       for c in ("ls", "tree", "find") for t in ("Var", "Url", "Output", "KvKey")},
    ("du", "Url"): ("free*", "http has no folders: du of a URL is that one resource (a URL ending in / is an "
                             "HTML page, and du gives the page's size)", None),
    **{("du", t): ("n/a", "processes have no sizes: nothing under them is a file",
                   both(no_size, nothing_under_is_a_file)) for t in ("Process", "Processes")},
    # follow (std.stream:Retained)
    ("follow", "File"): ("missing", "fs could follow a growing file (poll its size, read what was appended); it "
                                    "implements Seekable, not Retained", lacks("Retained")),
    ("follow", "Exec"): ("missing", "its stdout Output is Retained (follow that); the Exec doesn't forward it",
                         lacks("Retained")),
    ("follow", "Url"): ("n/a", "a response isn't appended to", lacks("Retained")),
    **{("follow", t): ("n/a", "a value is replaced, not appended to", lacks("Retained")) for t in ("Var", "KvKey")},
    **{("follow", t): ("n/a", "immutable content", lacks("Retained")) for t in ("Member", "Entry")},
    ("follow", "MockFile"): ("missing", "the mock has no Retained", lacks("Retained")),
    **{("follow", t): ("n/a", NO_CONTENT, lacks("Retained"))
       for t in ("Commit", "Env", "Process", "Processes", "Archive")},
    # rm
    ("rm", "Var"): ("free*", "unsets cu-env's own copy only (findings/env.md 1)", None),
    ("rm", "Url"): ("missing", "http could DELETE; the provider doesn't", lacks("Removable")),
    ("rm", "Member"): ("missing", "removing a member means rewriting the archive; not implemented",
                       lacks("Removable")),
    ("rm", "Entry"): ("missing", "the git provider is read-only (it would be a commit)", lacks("Removable")),
    ("rm", "Archive"): ("n/a", "a conversion's view of its source: remove the source", lacks("Removable")),
    ("rm", "Commit"): ("n/a", "history is immutable: a commit becomes unreachable when no branch names it, and "
                              "branches aren't resources here", lacks("Removable")),
    ("rm", "Process"): ("n/a", "a process is stopped, not removed", both(lacks("Removable"), stoppable)),
    ("rm", "Processes"): ("n/a", "the process table itself", lacks("Removable")),
    ("rm", "Env"): ("n/a", "the environment itself (rm -r would unset every variable: use rm on a Var)",
                    lacks("Removable")),
    ("rm", "KvKey"): ("missing", "the mock kv store has no remove", lacks("Removable")),
    # stop
    **{("stop", t): ("n/a", "doesn't run", lacks("Stoppable"))
       for t in ("File", "Var", "Env", "Url", "Member", "Archive", "Commit", "Entry", "Processes", "KvKey",
                 "MockFile")},
    ("stop", "Output"): ("n/a", "stop its Exec", lacks("Stoppable")),
    # search (std.search:Searchable is a domain operation: each provider searches its own domain)
    ("search", "Url"): ("n/a", "http has no index to search", no_search_hit),
    **{("search", t): ("n/a", "no domain: an archive search would open every archive (search the source's "
                              "provider, convert, then find)", no_search_hit) for t in ("Member", "Archive")},
    **{("search", t): ("missing", "proc could search its jobs' command lines and output; it searches processes",
                       no_search_hit) for t in ("Exec", "Output")},
    ("search", "Env"): ("n/a", "the container: its variables are what is searched", no_search_hit),
    ("search", "Processes"): ("n/a", "the container: its processes are what is searched", no_search_hit),
    ("search", "KvKey"): ("missing", "the mock kv store has no search", no_search_hit),
}

# extra interfaces `caps` probes beyond the catalogue's (lib/interfaces.lis `all`)
EXTRA_IFACES = {"Retained": "stream.Retained", "Seekable": "stream.Seekable"}


def caps_of(s, r):
    if not r:
        return []
    try:
        out = list(s.run(f"cu.caps({r})"))
    except lisse.Fault:
        out = []
    for name, expr in EXTRA_IFACES.items():
        with contextlib.suppress(lisse.Fault):
            if s.run(f"attempt(interfaces.resolve({expr}, {r}))").tag == "ok":
                out.append(name)
    return out


def classify(cx, consumer):
    needs, check = CONSUMERS[consumer]
    over = OVERRIDES.get((consumer, cx.type))
    impl = consumer == "search" or any(n in cx.caps for n in needs)
    if impl:
        try:
            bad = check(cx)
            cx.outcome = ("ok", bad)
            cx.checked = list(cx.log)
        except KeyError as k:
            cx.outcome = ("nosample", str(k))
        except lisse.Fault as f:
            cx.outcome = ("fault", f)
        except _Wrong as w:
            cx.outcome = ("ok", str(w))
        except Exception as ex:                     # a protocol failure, a crash
            cx.outcome = ("error", f"{type(ex).__name__}: {ex}")
    else:
        cx.outcome = ("absent", None)
    if over and cx.mode == "native" and over[0] == "degraded" and consumer == "hash":
        over = None             # cu-utils computes sha256 itself where the resource has no Hashable: no longer degraded
    if over:
        cls, reason, verify = over
        if cls in ("free*", "glue"):
            if cx.outcome[0] == "ok" and cx.outcome[1] is None:
                return (cls, reason)
            return ("fail", f"recorded as {cls} ({reason}), but: {_why(cx.outcome)}")
        bad = verify(cx)
        return (cls, reason) if bad is None else ("fail", f"recorded as {cls} ({reason}), but {bad}")
    if not impl:
        return ("fail", f"implements none of {', '.join(needs)}, and no reason is recorded (OVERRIDES)")
    if cx.outcome[0] == "ok" and cx.outcome[1] is None:
        return ("free", "")
    return ("fail", _why(cx.outcome))


def _why(o):
    if o[0] == "fault":
        return f"{o[1].code}: {o[1].message}"[:200]
    if o[0] == "nosample":
        return f"no sample for {o[1]}"
    return str(o[1])[:200]


# ------------------------------------------------------------------------------------------------- across providers
# The consumers composing resources of several providers in one call. (name, types needed, Lisse source (format
# fields: {d} the fixture directory, {url}, {head}), check of the result, the class when it holds, a note). A
# scenario that needs a type no provider declares is skipped.

def _tree_into_archives(v):
    return sum(1 for x in v if x.strip() == "a.txt") >= 3 and any(x.strip() == "c.txt" for x in v)


def _grep_fs_with_archives(v):
    binary = sorted(h["ref"].ref.rsplit("/", 1)[-1] for h in v if h.get("binary"))
    texts = [h["text"] for h in v if not h.get("binary")]
    return binary == ["bin.dat", "t.tar", "z.zip"] and texts == ["alpha"]


SCENARIOS = [
    ("cp git file -> fs file, then diff them", ("Entry", "File"),
     'do Extension {{ _ <- cu.cp(ref("Entry", "{head}:README"), ref("File", "{d}/from-git")); '
     '<- cu.diff(ref("Entry", "{head}:README"), ref("File", "{d}/from-git")) }}',
     lambda v: v["same"] is True, "free", ""),
    ("cp http -> fs file", ("Url", "File"),
     'do Extension {{ _ <- cu.cp(ref("Url", "{url}/tree/a.txt"), ref("File", "{d}/from-http")); '
     '<- cu.cat(ref("File", "{d}/from-http")) }}', lambda v: v == "alpha\nbeta\ngamma\n", "free", ""),
    ("cp fs file -> http (PUT)", ("Url", "File"),
     'do Extension {{ _ <- cu.cp(ref("File", "{d}/tree/a.txt"), ref("Url", "{url}/put.txt")); '
     '<- cu.cat(ref("Url", "{url}/put.txt")) }}', lambda v: v == "alpha\nbeta\ngamma\n", "free", ""),
    ("diff tar member vs fs file", ("Archive", "File"),
     'do Extension {{ a <- resource.convert(ref("File", "{d}/t.tar"), "Archive"); m <- cu.find(a, "a.txt"); '
     '<- cu.diff(m[0].ref, ref("File", "{d}/tree/a.txt")) }}',
     lambda v: v["same"] is True, "conversion", ""),
    ("diff zip member (deflate) vs an http download", ("Archive", "Url", "File"),
     'do Extension {{ _ <- cu.cp(ref("Url", "{url}/tree/a.txt"), ref("File", "{d}/a2.txt")); '
     'a <- resource.convert(ref("File", "{d}/z.zip"), "Archive"); m <- cu.find(a, "a.txt"); '
     '<- cu.diff(m[0].ref, ref("File", "{d}/a2.txt")) }}', lambda v: v["same"] is True,
     "conversion", ""),
    ("diff exec stdout vs env var", ("Exec", "Var"),
     'do Extension {{ e <- proc.exec({{argv: ["printenv", "HOME"]}}); _ <- proc.wait({{of: e.exec, seconds: 5}}); '
     '<- cu.diff(e.stdout, ref("Var", "HOME")) }}',
     lambda v: v["same"] is False and v["lines"] == ["- " + os.environ["HOME"], "+ " + os.environ["HOME"], NO_EOL],
     "free", "printenv's trailing newline vs the bare value: told apart, as diff -u does (No newline at end of file)"),
    ("cp env var -> git entry (git is read-only: refused cleanly)", ("Var", "Entry"),
     'attempt(cu.cp(ref("Var", "HOME"), ref("Entry", "{head}:README")))',
     lambda v: v.tag == "err" and v.value["code"] == "no_implementation", "free", "a clean no_implementation"),
    ("cp -r a commit's tree into an fs folder", ("Commit", "File"),
     'do Extension {{ n <- cu.cp_r(ref("Commit", "{head}"), ref("File", "{d}"), "checkout"); '
     '<- Extension.map(cu.cat(ref("File", "{d}/checkout/src/main.c")), t => [n, t]) }}',
     lambda v: v[0] == {"files": 2, "dirs": 2, "skipped": [], "errors": []} and v[1] == "int main() { return 0; }\n",
     "free",
     "Creatable on the destination: no id grammar in the consumer"),
    ("cp -r a tar's folder into an fs folder", ("Archive", "File"),
     'do Extension {{ a <- resource.convert(ref("File", "{d}/t.tar"), "Archive"); m <- cu.find(a, "sub"); '
     '<- cu.cp_r(m[0].ref, ref("File", "{d}"), "untarred") }}',
     lambda v: v == {"files": 2, "dirs": 2, "skipped": [], "errors": []}, "conversion", ""),
    ("tree of a fs dir, into its archives (nested ones too)", ("File", "Archive"),
     'cu.tree(ref("File", "{d}"), {{max_depth: 6, via: e => if ends_with(e.name, ".tar") || ends_with(e.name, ".zip") '
     'then some(ref("Archive", {{of: e.ref}})) else none}})', _tree_into_archives, "conversion",
     "the consumer chooses which entries to descend into as archives; walk's via is a pure function, so the "
     "conversion is written as its reference form ref(\"Archive\", {of: r}) (spec §1.5), which the host canonicalizes "
     "and checks at use like resource.convert's result; no id grammar is named"),
    ("grep_tree over a fs dir with archives in it", ("File",),
     'cu.grep_tree(ref("File", "{d}/g"), "alpha")', _grep_fs_with_archives, "free",
     "the tar, the zip and bin.dat are binary: one {binary: true} entry each, not searched"),
    ("find across a commit's tree", ("Commit",),
     'cu.find(ref("Commit", "{head}"), "main.c")', lambda v: len(v) == 1, "free", ""),
    ("grep_tree over a commit", ("Commit",),
     'cu.grep_tree(ref("Commit", "{head}"), "hello")', lambda v: [h["n"] for h in v] == [1], "free", ""),
    ("search everything", (), 'cu.search("hello")',
     lambda v: {"Commit", "Entry"} <= {r["ref"].type for r in v}, "free", ""),
    ("pstree: tree of a process (sh -> sh -> sleep)", ("Process",),
     'do Extension {{ e <- proc.exec({{argv: ["sh", "-c", "sh -c \'sleep 5 & wait\' & wait"]}}); _ <- async.sleep(0.3); '
     'p <- Extension.pure(match e.process {{ known(p) => p, unknown(_) => e.exec }}); t <- cu.tree(p); '
     '_ <- cu.stop(e.exec); <- Extension.pure(t) }}',
     lambda v: len(v) == 2 and v[1].startswith("  "), "free", "a process is a container (Stat/list `container`)"),
    ("rm -r a finished exec (its outputs, then the job)", ("Exec",),
     'do Extension {{ e <- proc.exec({{argv: ["echo", "x"]}}); _ <- proc.wait({{of: e.exec, seconds: 5}}); '
     '_ <- cu.rm(e.exec, true); <- attempt(proc.status({{of: e.exec}})) }}',
     lambda v: v.tag == "err" and v.value["code"] == "not_found", "free", ""),
    ("tail -f a running program (follow)", ("Output",),
     'do Extension {{ e <- proc.exec({{argv: ["sh", "-c", "echo 1; sleep 0.2; echo 2; sleep 0.2; echo 3"]}}); '
     '<- cu.follow(e.stdout, {{from: "start"}}) }}', lambda v: v["lines"] == ["1", "2", "3"] and not v["gaps"],
     "free", "std.stream:Retained, following until the program closes its output"),
    ("an archive served over http", ("Url", "Archive"),
     'do Extension {{ a <- resource.convert(ref("Url", "{url}/t.tar"), "Archive"); m <- cu.find(a, "a.txt"); '
     '<- cu.cat(m[0].ref) }}', lambda v: v == "alpha\nbeta\ngamma\n", "conversion",
     "cu-archive reads the response through Openable: it knows neither http nor Url"),
    ("an archive in git (a blob on a branch)", ("Entry", "Archive"),
     'do Extension {{ a <- resource.convert(ref("Entry", "{archives}:z.zip"), "Archive"); '
     'm <- cu.find(a, "b.txt"); <- cu.cat(m[0].ref) }}', lambda v: v == "café été\nsecond line\n", "conversion", ""),
    ("an archive a program writes (tar's stdout)", ("Output", "Archive"),
     'do Extension {{ e <- proc.exec({{argv: ["tar", "cf", "-", "-C", "{d}", "tree"]}}); '
     'a <- resource.convert(e.stdout, "Archive"); m <- cu.find(a, "c.txt"); <- cu.cat(m[0].ref) }}',
     lambda v: v == "deep one\n", "conversion", "the job's Output is read until the program closes it"),
    ("an archive in an archive (nested conversion)", ("File", "Archive"),
     'do Extension {{ a <- resource.convert(ref("File", "{d}/nest.tar"), "Archive"); i <- cu.find(a, "z.zip"); '
     'b <- resource.convert(i[0].ref, "Archive"); m <- cu.find(b, "a.txt"); <- cu.cat(m[0].ref) }}',
     lambda v: v == "alpha\nbeta\ngamma\n", "conversion",
     "cu-archive reads the inner archive through Openable: a reentrant call into itself"),
    ("tail of a finished exec output (Seekable + Stat)", ("Output",),
     'do Extension {{ e <- proc.exec({{argv: ["seq", "1", "5000"]}}); _ <- proc.wait({{of: e.exec, seconds: 5}}); '
     '<- cu.tail(e.stdout, 2) }}', lambda v: v == ["4999", "5000"], "free", ""),
]


def scenarios(s, fx, mode="interpreted"):
    types = {t for p in s.rt.providers.values() for t in p.resource_types}
    os.makedirs(fx.path("g"), exist_ok=True)
    for n in ("t.tar", "z.zip"):
        shutil.copy(fx.path(n), fx.path("g/" + n))
    shutil.copy(fx.path("tree/a.txt"), fx.path("g/a.txt"))
    shutil.copy(fx.path("tree/bin.dat"), fx.path("g/bin.dat"))
    out = []
    for name, need, src, good, kind, note in SCENARIOS:
        if not set(need) <= types:
            out.append((name, "-", "needs " + ", ".join(sorted(set(need) - types))))
            continue
        code = in_mode(src.format(d=fx.dir, url=fx.url, head=fx.head, archives=fx.archives), mode)
        try:
            v = s.run(code)
            out.append((name, kind, note) if good(v) else (name, "fail", "unexpected result " + lisse.show(v, limit=160)))
        except Exception as ex:
            msg = f"{ex.code}: {ex.message}" if isinstance(ex, lisse.Fault) else f"{type(ex).__name__}: {ex}"
            out.append((name, "fail", msg[:200]))
    return out


# ------------------------------------------------------------------------------------------------- the matrix

def compute(mock=False, verbose=False, bin_dir=None, mode="interpreted", values=None):
    """Run every cell: (types [(namespace, type)], {(consumer, type): (class, reason)}, skipped providers,
    scenarios). mode: MODES. values: a dict to fill with {(consumer, type): {mode: [what each run gave]}} for the
    consumers in SAME_STATE, each cell run again right after in the other modes (compare())."""
    fx = Fixtures()
    sys.path.insert(0, os.path.join(HERE, "tests"))
    import mock_provider
    extra = [mock_provider.make_kv] + ([mock_provider.make_mock] if mock else [])
    pargs = {"git": [fx.repo], "fs": [fx.path("tree")]}
    s = lsh.Session("allow-all", bin_dir=bin_dir, provider_args=pargs, extra=extra, out=io.StringIO(),
                    err=io.StringIO(), provider_stderr=subprocess.DEVNULL)
    fx.stop_later = []
    try:
        setup_extra(s)
        s.rt.providers["org.lisse.coreutils.kv"].store["greeting"] = GREETING
        smp = samples(fx, s)
        types = []
        for p in sorted(s.rt.providers.values(), key=lambda p: p.namespace):
            if p.namespace == "kv" and not mock:
                continue
            for t in sorted(p.resource_types):
                if t not in NOT_RESOURCES:
                    types.append((p.namespace, t))
        all_types = [t for _, t in types] + ["KvKey"]
        cells = {}
        for ns, t in types:
            sm = smp.get(t, {})
            cx_caps = caps_of(s, sm.get("r") or sm.get("c"))
            for c in CONSUMERS:
                cx = Cx(s, fx, t, sm, cx_caps, all_types, mode)
                cells[(c, t)] = classify(cx, c)
                if values is not None and c in SAME_STATE and cx.checked is not None:
                    values[(c, t)] = {mode: cx.checked}
                    for other in MODES:
                        if other != mode:
                            o = Cx(s, fx, t, sm, cx_caps, all_types, other)
                            with contextlib.suppress(Exception):
                                CONSUMERS[c][1](o)
                            values[(c, t)][other] = o.log
                if verbose:
                    print(f"{ns}:{t:10} {c:11} {cells[(c, t)][0]:8} {cells[(c, t)][1][:150]}", file=sys.stderr)
        cross = scenarios(s, fx, mode)
        if verbose:
            for row in cross:
                print("across:", *row, file=sys.stderr)
        return types, cells, s.skipped, cross
    finally:
        for e in getattr(fx, "stop_later", []):
            with contextlib.suppress(Exception):
                s.run(f"cu.stop({lisse.show(e)})")
        s.close()
        fx.close()


CLASSES = ("free", "free*", "glue", "degraded", "missing", "n/a", "gap", "fail", "-")


def totals(cells):
    t = {}
    for (k, _) in cells.values():
        t[k] = t.get(k, 0) + 1
    return t


def table(types, cells, skipped, cross=()):
    head = "| consumer | " + " | ".join(f"{ns}:{t}" for ns, t in types) + " |"
    sep = "|---" * (len(types) + 1) + "|"
    rows = [head, sep]
    for c in CONSUMERS:
        rows.append(f"| {c} | " + " | ".join(cells[(c, t)][0] for _, t in types) + " |")
    tot = totals(cells)
    n = len(cells)
    na = tot.get("n/a", 0)
    works = tot.get("free", 0) + tot.get("free*", 0)
    notes = [f"{n} cells ({len(CONSUMERS)} consumers x {len(types)} resource types; not counted: "
             + "; ".join(f"{k}, {v}" for k, v in NOT_RESOURCES.items()) + "). "
             + ", ".join(f"{k} {tot[k]}" for k in CLASSES if tot.get(k)) + ".",
             f"Of the {n - na} cells that make sense (not n/a), {works} work with no glue "
             f"({tot.get('free', 0)} free, {tot.get('free*', 0)} with a caveat); "
             f"{tot.get('degraded', 0)} degraded, {tot.get('missing', 0)} missing in a provider, "
             f"{tot.get('gap', 0)} gaps, {tot.get('fail', 0)} failures."]
    if any(t == "Archive" for _, t in types):
        notes += ["", "The Archive and Member columns are reached by explicit conversion (`resource.convert(ref(\"File\", "
                  "...t.tar), \"Archive\")`, and the members `cu.find` gives in it): their cells are the consumers, "
                  "unchanged, on converted references. Conversions from other providers are in the scenarios below."]
    groups = {}
    for (c, t), (k, why) in cells.items():
        if k not in ("free",):
            groups.setdefault((k, why), []).append(f"{c} × {t}")
    notes += ["", "Why each cell that isn't free is what it is (each reason is checked when the matrix runs):", "",
              "| class | cells | reason |", "|---|---|---|"]
    order = {k: i for i, k in enumerate(CLASSES)}
    for (k, why), where in sorted(groups.items(), key=lambda x: (order.get(x[0][0], 99), x[0][1])):
        notes.append(f"| {k} | {', '.join(where)} | {why.replace('|', '/')} |")
    if cross:
        notes += ["", "Across providers (one call, resources of several providers):", "",
                  "| scenario | result | note |", "|---|---|---|"]
        for name, kind, note in cross:
            notes.append(f"| {name} | {kind} | {note.replace('|', '/')} |")
    if skipped:
        notes += ["", "Providers skipped: " + ", ".join(f"{n} ({w})" for n, w in skipped) + "."]
    return "\n".join(rows + [""] + notes)


def write(text):
    body = f"{START}\n{text}\n{END}"
    if os.path.exists(FINDINGS):
        with open(FINDINGS, encoding="utf-8") as f:
            old = f.read()
        if START in old and END in old:
            new = old[:old.index(START)] + body + old[old.index(END) + len(END):]
        else:
            new = old.rstrip("\n") + "\n\n## The matrix\n\n" + body + "\n"
    else:
        new = "# coreutils findings\n\n## The matrix\n\n" + body + "\n"
    with open(FINDINGS, "w", encoding="utf-8") as f:
        f.write(new)


# ------------------------------------------------------------------------------------------------- modes compared
# The consumers whose cells leave the fixtures as they found them, so the same cell can be run again at once in
# another mode on the same resources and the results compared value for value (the others change their sample: a
# removed file, a stopped process, a tree copied in place; for them only the classes are compared, each mode on
# fresh fixtures).
SAME_STATE = ("cat", "head", "tail", "wc", "grep", "hash", "cp from", "diff", "stat", "ls", "tree", "find", "du",
              "search")
# Cells whose truth changes from one run to the next whatever runs them (the host's process table): their values
# are not compared. Searches are compared without the processes they find, for the same reason.
VOLATILE = {(c, "Processes") for c in ("ls", "tree", "find")}
# Where native and interpreted results differ by design (cu-utils' main.rs): cu-utils computes digests itself.
EXPECTED = {"hash": "cu-utils computes sha256 where the resource has no Hashable (cu.lis can't: no_implementation), "
                    "and adler32 natively (where: \"native\", not \"lisse\")"}


def _norm(log):
    def shown(src, v):
        if src.startswith("cu.search(") and isinstance(v, list):
            v = [x for x in v if not (isinstance(x, dict) and getattr(x.get("ref"), "type", None) == "Process")]
        return lisse.show(v)
    return [(src, r[0], shown(src, r[1]) if r[0] == "ok" else r[1]) for src, r in log]


def compare(mock=False, verbose=False, bin_dir=None):
    """The three modes side by side: {"classes": {mode: cells}, "values": {(consumer, type): verdict}} where a
    verdict is "agree", "expected" (EXPECTED) or "differ: ..." (a native or mixed run gave another value, or another
    fault, than the interpreted one on the same resources). Classes come from a full run per mode."""
    values = {}
    runs = {"interpreted": compute(mock, verbose, bin_dir, "interpreted", values)}
    for m in ("native", "mixed"):
        runs[m] = compute(mock, verbose, bin_dir, m)
    verdicts = {}
    for key, by_mode in values.items():
        ref = _norm(by_mode["interpreted"])
        bad = [m for m in ("native", "mixed") if _norm(by_mode.get(m, [])) != ref]
        if key in VOLATILE:
            verdicts[key] = "volatile"
        elif not bad:
            verdicts[key] = "agree"
        elif key[0] in EXPECTED:
            verdicts[key] = "expected"
        else:
            m = bad[0]
            got = _norm(by_mode.get(m, []))
            diff = next(((a, b) for a, b in zip(ref, got) if a != b), (ref[len(got):len(got) + 1], got[len(ref):]))
            verdicts[key] = f"differ ({', '.join(bad)}): {str(diff)[:300]}"
    return runs, verdicts


def compare_table(runs, verdicts):
    types = runs["interpreted"][0]
    lines = ["| consumer | " + " | ".join(t for _, t in types) + " |", "|---" * (len(types) + 1) + "|"]
    disagree = []
    for c in CONSUMERS:
        row = []
        for _, t in types:
            ks = {m: runs[m][1][(c, t)][0] for m in MODES}
            mark = "=" if len(set(ks.values())) == 1 else "/".join(ks[m] for m in MODES)
            v = verdicts.get((c, t))
            mark += {"agree": " v", "expected": " e", "volatile": " ~", None: ""}.get(v, " x")
            row.append(mark)
            if len(set(ks.values())) > 1:
                disagree.append(f"{c} × {t}: classes " + ", ".join(f"{m} {ks[m]} ({runs[m][1][(c, t)][1][:120]})"
                                                                   for m in MODES))
            if v and v.startswith("differ"):
                disagree.append(f"{c} × {t}: values {v}")
        lines.append(f"| {c} | " + " | ".join(row) + " |")
    n = len(verdicts)
    tally = {k: sum(1 for v in verdicts.values() if v.split(" ")[0] == k)
             for k in ("agree", "expected", "volatile", "differ")}
    same_class = sum(1 for k in runs["interpreted"][1] if len({runs[m][1][k][0] for m in MODES}) == 1)
    lines += ["", "`=`: the same class in the three modes (else interpreted/native/mixed); `v`: the same values in "
              "the three modes on the same resources, `e`: different by design, `~`: not compared (VOLATILE), `x`: "
              "different.",
              f"Classes: {same_class} of {len(runs['interpreted'][1])} cells the same in the three modes. "
              f"Values compared on {n} cells: {tally['agree']} agree, {tally['expected']} differ by design "
              f"({'; '.join(f'{k}: {v}' for k, v in EXPECTED.items())}), {tally['volatile']} not compared (the "
              f"process table), {tally['differ']} differ."]
    for m in MODES:
        cross = runs[m][3]
        lines.append(f"Scenarios across providers, {m}: " + ", ".join(
            f"{sum(1 for x in cross if x[1] == k)} {k}" for k in ("free", "conversion", "glue", "fail", "-")
            if any(x[1] == k for x in cross)))
    if disagree:
        lines += ["", "Disagreements:", ""] + [f"- {d}" for d in disagree]
    for m in MODES:
        bad = [f"{name}: {note}" for name, kind, note in runs[m][3] if kind == "fail"]
        if bad:
            lines += ["", f"Scenarios failing in {m} mode:", ""] + [f"- {b}" for b in bad]
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--mock", action="store_true")
    ap.add_argument("-v", action="store_true")
    ap.add_argument("--bin", default=None)
    ap.add_argument("--mode", default="interpreted", choices=sorted(MODES),
                    help="run the consumers as cu.lis (interpreted), cu-utils (native) or cu.lis over native pieces")
    ap.add_argument("--compare", action="store_true", help="run the three modes and report whether they agree")
    a = ap.parse_args(argv)
    if a.compare:
        runs, verdicts = compare(a.mock, a.v, a.bin)
        print(compare_table(runs, verdicts))
        return 0
    types, cells, skipped, cross = compute(a.mock, a.v, a.bin, a.mode)
    text = table(types, cells, skipped, cross)
    print(text)
    if a.write:
        if a.mode != "interpreted":
            ap.error("--write writes the interpreted matrix only")
        write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
