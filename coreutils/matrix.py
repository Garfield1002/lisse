#!/usr/bin/env python3
"""The horizontal-composability matrix (coreutils/PLAN.md): every generic consumer of lib/cu.lis x every resource
type the registered providers declare, each cell tried on a sample resource and classified

    free   works with no glue
    glue   works only through an adapter (GLUE below says which and why)
    n/a    the type doesn't implement the interface the consumer needs, and it makes no sense for it to (NA below)
    gap    should work, doesn't, because of Lisse (a finding)
    missing  would make sense, but the provider doesn't implement the interface (the provider's call, not Lisse's)
    fail   implemented, but the call failed on the sample (a provider bug, or the fixture's)
    -      no sample of that type (no fixture knows how to make one yet)

    python3 coreutils/matrix.py                  # print the table
    python3 coreutils/matrix.py --write          # and write it into coreutils/FINDINGS.md between the markers
    python3 coreutils/matrix.py --mock           # with the in-process mock providers too
    python3 coreutils/matrix.py -v               # each cell's outcome

Fixtures are built here, in a temporary directory: files and directories, a tar and a zip made with Python, a git
repository, a local http.server serving the directory, and processes started through the proc provider.
"""

import argparse
import contextlib
import functools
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
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import lsh  # noqa: E402
import lisse  # noqa: E402

FINDINGS = os.path.join(HERE, "FINDINGS.md")
START, END = "<!-- matrix:start -->", "<!-- matrix:end -->"

# consumer -> (Lisse source with {r} for the sample (and {w} for a writable scratch of the same type), interfaces it
# needs (any of: for the n/a test), what success must satisfy (a Python predicate on the result))
CONSUMERS = {
    "cat": ("cu.cat({r})", ["Openable", "Readable"], lambda v: isinstance(v, str)),
    "head": ("cu.head({r}, 2)", ["Openable", "Readable"], lambda v: isinstance(v, list)),
    "tail": ("cu.tail({r}, 2)", ["Openable", "Readable"], lambda v: isinstance(v, list)),
    "wc": ("cu.wc({r})", ["Openable", "Readable"], lambda v: isinstance(v, dict) and "bytes" in v),
    "grep": ('cu.grep({r}, "e")', ["Openable", "Readable"], lambda v: isinstance(v, list)),
    "hash": ("cu.hash({r})", ["Openable", "Readable", "Hashable"], lambda v: isinstance(v, dict) and v.get("digest")),
    "cp from": ('cu.cp({r}, ref("KvKey", "matrix-dst"))', ["Openable", "Readable"], lambda v: isinstance(v, int)),
    "cp to": ('cu.cp(ref("KvKey", "greeting"), {w})', ["Writable"], lambda v: isinstance(v, int)),
    "diff": ("cu.diff({r}, {r})", ["Openable", "Readable"], lambda v: isinstance(v, dict) and v.get("same") is True),
    "stat": ("cu.stat({r})", ["Stat"], lambda v: isinstance(v, dict) and "kind" in v),
    "ls": ("cu.ls({c})", ["Listable"], lambda v: isinstance(v, list)),
    "tree": ("cu.tree({c})", ["Listable"], lambda v: isinstance(v, list)),
    "find": ('cu.find({c}, "")', ["Listable"], lambda v: isinstance(v, list)),
    "du": ("cu.du({c})", ["Stat"], lambda v: isinstance(v, dict) and "bytes" in v),
    "rm": ("cu.rm({x})", ["Removable"], lambda v: v is None),
    "stop": ("cu.stop({k})", ["Stoppable"], lambda v: v is None),
    "search": ("cu.search({q})", ["Searchable"], lambda v: isinstance(v, list)),
}

# (consumer, type) -> why the interface makes no sense there (checked: the cell is n/a only if the type indeed lacks it)
NA = {
    **{(c, "Process"): "a process has no content of its own (its Exec's outputs do)"
       for c in ("cat", "head", "tail", "wc", "grep", "hash", "cp from", "diff")},
    **{(c, t): "not a container" for c in ("ls", "tree", "find") for t in ("File", "Var", "Url", "Output", "Address")},
    **{(c, t): "has no content" for c in ("cat", "head", "tail", "wc", "grep", "hash", "cp from", "diff")
       for t in ("Processes", "Env", "Address", "Commit")},
    **{("cp to", t): "read-only by nature" for t in ("Process", "Processes", "Exec", "Output", "Url", "Address",
                                                       "Member", "Commit", "Entry", "Env")},
    **{("rm", t): "read-only by nature" for t in ("Processes", "Output", "Url", "Address", "Member", "Commit",
                                                    "Entry", "Env")},
    **{("rm", "Process"): "a process is stopped, not removed"},
    **{(c, "Address"): "a connection target for policies, not a resource" for c in CONSUMERS},
    **{("stop", t): "not something that runs" for t in ("File", "Var", "Env", "Url", "Address", "Member", "Commit",
                                                          "Entry", "Output", "Processes", "KvKey", "MockFile",
                                                          "Other")},
}

# (consumer, type) -> (Lisse source using {r} etc., the glue and why). Tried only when the plain consumer fails.
GLUE = {}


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


def q(s):
    return json.dumps(s)


def ref(t, i):
    return f"ref({q(t)}, {q(i)})"


# type -> function(fixtures, session) -> {r: content sample, c: container sample, w: writable scratch,
# x: something to remove/stop, q: a search query} (Lisse source; any may be missing). Run once per matrix.
def samples(fx, s):
    out = {}
    out["File"] = {"r": ref("File", fx.path("tree/a.txt")), "c": ref("File", fx.path("tree")),
                   "w": ref("File", fx.path("scratch.txt")), "x": ref("File", fx.path("victim.txt")), "q": q("alpha"),
                   "e": A_TXT}
    out["Url"] = {"r": ref("Url", fx.url + "/tree/a.txt"), "c": ref("Url", fx.url + "/tree/"),
                  "w": ref("Url", fx.url + "/scratch.txt"), "x": ref("Url", fx.url + "/victim.txt"), "q": q("alpha"),
                  "e": A_TXT}
    out["Address"] = {"r": ref("Address", f"127.0.0.1:{fx.port}"), "c": ref("Address", f"127.0.0.1:{fx.port}")}
    out["Var"] = {"r": ref("Var", "HOME"), "e": os.environ["HOME"].encode(), "w": ref("Var", "CU_MATRIX_SCRATCH"), "x": ref("Var", "CU_MATRIX_VICTIM"),
                  "q": q("HOME")}
    out["Env"] = {"r": ref("Env", "env"), "c": ref("Env", "env"), "q": q("HOME")}
    out["Processes"] = {"r": ref("Processes", "all"), "c": ref("Processes", "all"), "q": q("python")}
    out["Process"] = {"r": ref("Process", str(os.getpid())), "c": ref("Process", "1"), "q": q("python")}
    out["Member"] = {"r": ref("Member", fx.path("t.tar") + "!tree/a.txt"), "c": ref("Member", fx.path("t.tar") + "!"),
                     "w": ref("Member", "@matrix!"), "q": q("alpha"), "e": A_TXT}
    out["Commit"] = {"r": ref("Commit", fx.head), "c": ref("Commit", fx.head), "q": q("hello")}
    out["Entry"] = {"r": ref("Entry", fx.head + ":README"), "c": ref("Entry", fx.head + ":src"), "q": q("hello"),
                    "e": b"hello from git\nsecond line\n"}
    out["MockFile"] = {"r": ref("MockFile", "/docs/a.txt"), "c": ref("MockFile", "/docs"),
                       "w": ref("MockFile", "/scratch"), "x": ref("MockFile", "/noeol.txt"), "q": q("alpha")}
    out["KvKey"] = {"r": ref("KvKey", "greeting"), "w": ref("KvKey", "scratch"), "x": ref("KvKey", "greeting2"),
                    "q": q("hello")}
    # processes started through the proc provider: an Exec and its stdout
    if "proc" in {p.namespace for p in s.rt.providers.values()}:
        def exec_(argv):
            try:
                return s.run(f"proc.exec({{argv: {json.dumps(argv)}}})")
            except Exception:
                return None
        e = exec_(["echo", "hello exec"])
        if e:
            with contextlib.suppress(Exception):
                s.run(f"proc.wait({{of: {lisse.show(e['exec'])}, seconds: 5}})")
            done = exec_(["true"])
            if done:
                with contextlib.suppress(Exception):
                    s.run(f"proc.wait({{of: {lisse.show(done['exec'])}, seconds: 5}})")
            running = exec_(["sleep", "30"])
            running2 = exec_(["sleep", "30"])
            out["Exec"] = {"r": lisse.show(e["exec"]), "c": lisse.show(e["exec"]), "q": q("hello"),
                           "e": b"hello exec\n"}
            cat = None
            with contextlib.suppress(Exception):
                cat = s.run('proc.exec({argv: ["cat"], pipe_stdin: true})')
            if cat:
                out["Exec"]["w"] = lisse.show(cat["exec"])          # its stdin
            if done:
                out["Exec"]["x"] = lisse.show(done["exec"])
            if running:
                out["Exec"]["k"] = lisse.show(running["exec"])
            out["Output"] = {"r": lisse.show(e["stdout"]), "c": lisse.show(e["stdout"]), "q": q("hello"),
                             "e": b"hello exec\n"}
            if running2 and running2["process"].tag == "known":
                out["Process"]["k"] = lisse.show(running2["process"].value)
    return out


def setup_extra(s):
    """Things some samples need beyond files: the env scratch variables (through the provider, if it can set)."""
    for name in ("CU_MATRIX_SCRATCH", "CU_MATRIX_VICTIM"):
        with contextlib.suppress(Exception):
            s.run(f'env.set({{of: ref("Var", {q(name)}), value: "x"}})')
    with contextlib.suppress(Exception):
        s.rt.providers["org.lisse.coreutils.kv"].store["greeting2"] = b"bye\n"


# Across providers: the consumers composing resources of different providers in one call. (name, types needed,
# Lisse source (format fields from Fixtures: {d} its directory, {url}, {head}), success predicate, the class when
# it works, a note). A scenario that needs a type no provider declares is skipped.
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
    ("diff tar member vs fs file", ("Member", "File"),
     'cu.diff(ref("Member", "{d}/t.tar!tree/a.txt"), ref("File", "{d}/tree/a.txt"))',
     lambda v: v["same"] is True, "free", ""),
    ("diff zip member (deflate) vs http", ("Member", "Url"),
     'cu.diff(ref("Member", "{d}/z.zip!a.txt"), ref("Url", "{url}/tree/a.txt"))', lambda v: v["same"] is True,
     "free", ""),
    ("diff exec stdout vs env var", ("Exec", "Var"),
     'do Extension {{ e <- proc.exec({{argv: ["printenv", "HOME"]}}); _ <- proc.wait({{of: e.exec, seconds: 5}}); '
     '<- cu.diff(e.stdout, ref("Var", "HOME")) }}', lambda v: v["lines"][0].strip().endswith(os.environ["HOME"]),
     "free", "printenv's trailing newline vs the bare value: same text, one line each"),
    ("cp env var -> git entry (git is read-only: refused cleanly)", ("Var", "Entry"),
     'attempt(cu.cp(ref("Var", "HOME"), ref("Entry", "{head}:README")))',
     lambda v: v.tag == "err" and v.value["code"] == "no_implementation", "free", "a clean no_implementation"),
    ("tree of a fs dir, into its archives", ("File", "Member"),
     'cu.tree(ref("File", "{d}"), {{max_depth: 3, via: e => if ends_with(e.name, ".tar") || ends_with(e.name, ".zip") '
     'then some(ref("Member", e.ref.ref + "!")) else none}})', lambda v: any("a.txt" in x for x in v) and
     sum(1 for x in v if x.strip() == "a.txt") >= 3, "glue",
     "via: a mount table (names Member and its id syntax): fs's File is Listable as a directory, and one type has "
     "one Listable, so an archive file can't also list as a folder by itself"),
    ("find across a commit's tree", ("Commit",),
     'cu.find(ref("Commit", "{head}"), "main.c")', lambda v: len(v) == 1, "free", ""),
    ("grep_tree over a commit", ("Commit",),
     'cu.grep_tree(ref("Commit", "{head}"), "hello")', lambda v: len(v) >= 1, "free", ""),
    ("search everything", (),
     'cu.search("hello")', None, "free", ""),
    ("an archive served over http: stage it, then any consumer", ("Url", "Member"),
     'do Extension {{ _ <- cu.cp(ref("Url", "{url}/t.tar"), ref("Member", "@m!")); '
     '<- cu.cat(ref("Member", "@m!tree/a.txt")) }}', lambda v: v == "alpha\nbeta\ngamma\n", "glue",
     "archive's staging convention (a Writable `@NAME!` member): cp + cat are generic, the staging name is not"),
    ("an archive served over http: in Lisse, through archive.decode_open", ("Url", "Member"),
     'do Extension {{ data <- cu.content(ref("Url", "{url}/z.zip")); rd <- archive.decode_open({{data: data, '
     'path: "a.txt"}}); xs <- stream.collect(rd); <- Extension.pure(bytes.text(bytes.concat(xs))) }}',
     lambda v: v == "alpha\nbeta\ngamma\n", "glue", "names archive's own operation; the archive crosses as one Bytes"),
    ("tail of a growing exec output (Seekable + Stat)", ("Output",),
     'do Extension {{ e <- proc.exec({{argv: ["seq", "1", "5000"]}}); _ <- proc.wait({{of: e.exec, seconds: 5}}); '
     '<- cu.tail(e.stdout, 2) }}', lambda v: v == ["4999", "5000"], "free", ""),
]


def scenarios(s, fx):
    types = {t for p in s.rt.providers.values() for t in p.resource_types}
    out = []
    for name, need, src, good, kind, note in SCENARIOS:
        if not set(need) <= types:
            out.append((name, "-", "needs " + ", ".join(sorted(set(need) - types))))
            continue
        code = src.format(d=fx.dir, url=fx.url, head=fx.head)
        try:
            v = s.run(code)
            if name == "search everything":
                ts = sorted({r["ref"].type for r in v})
                out.append((name, "free" if len(ts) > 1 else "fail", "types: " + ", ".join(ts)))
                continue
            if good(v):
                out.append((name, kind, note))
            else:
                out.append((name, "fail", "unexpected result " + lisse.show(v, limit=100)))
        except Exception as ex:
            msg = f"{ex.code}: {ex.message}" if isinstance(ex, lisse.Fault) else f"{type(ex).__name__}: {ex}"
            out.append((name, "fail", msg[:200]))
    return out


def check_expected(consumer, v, e):
    """What a content consumer must give for a sample whose content is e (bytes): None if right, else why not."""
    import hashlib
    import zlib
    text = e.decode("utf-8", "replace")
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    want = {
        "cat": text, "head": lines[:2], "tail": lines[-2:],
        "wc": {"lines": e.count(b"\n"), "words": len(text.split()), "chars": len(text), "bytes": len(e)},
        "grep": [{"n": i + 1, "text": x} for i, x in enumerate(lines) if "e" in x],
    }
    if consumer == "hash":
        good = {"sha256": hashlib.sha256(e).hexdigest(), "adler32": "%08x" % zlib.adler32(e)}
        return None if v.get("digest") == good.get(v.get("algorithm")) else f"digest {v}"
    if consumer in want and v != want[consumer]:
        return f"{lisse.show(v, limit=80)} != {lisse.show(want[consumer], limit=80)}"
    return None


def classify(s, consumer, rtype, smp, caps):
    src, needs, good = CONSUMERS[consumer]
    slot = next((k for k in "cwxkq" if "{" + k + "}" in src), "r")
    if consumer == "search":
        if "Searchable" not in caps:
            return ("n/a", "a provider's search is implemented on one type (its domain); not this one")
        try:
            v = s.run(src.format(q=smp.get("q", '"e"')))
        except lisse.Fault as f:
            return ("fail", f"{f.code}: {f.message}")
        hits = [x for x in v if getattr(x.get("ref"), "type", None) == rtype]
        return ("free", f"{len(hits)} hits") if hits else ("fail", "no hit of this type")
    if slot == "c" and "c" not in smp and "r" in smp:
        slot = "r"                              # du of a single thing; ls of a file (n/a, or the provider's say)
    if not any(n in caps for n in needs):
        why = NA.get((consumer, rtype))
        if why:
            return ("n/a", why)
        return ("missing", f"doesn't implement {' or '.join(needs)}")
    if slot not in smp:
        return ("-", f"no sample ({slot})")
    e = smp.get("e")
    expr = src.replace("{" + next((k for k in "cwxkqr" if "{" + k + "}" in src), slot) + "}", smp[slot])
    try:
        v = s.run(expr)
        ok = good(v)
        if ok and e is not None and slot == "r":
            bad = check_expected(consumer, v, e)
            if bad:
                return ("fail", f"wrong result: {bad}")
        if ok:
            return ("free", lisse.show(v, limit=60))
        err = "unexpected result " + lisse.show(v, limit=60)
    except lisse.Fault as f:
        err = f"{f.code}: {f.message}"
    except Exception as ex:                     # a protocol failure, a crash
        err = f"{type(ex).__name__}: {ex}"
    g = GLUE.get((consumer, rtype))
    if g:
        try:
            v = s.run(g[0].format(**smp))
            if good(v):
                return ("glue", g[1])
        except Exception:
            pass
    return ("fail", err[:200])


def compute(mock=False, verbose=False, bin_dir=None):
    fx = Fixtures()
    extra = []
    sys.path.insert(0, os.path.join(HERE, "tests"))
    import mock_provider
    extra = [mock_provider.make_kv] + ([mock_provider.make_mock] if mock else [])
    pargs = {"git": [fx.repo], "fs": [fx.path("tree")]}
    s = lsh.Session("allow-all", bin_dir=bin_dir, provider_args=pargs, extra=extra, out=io.StringIO(),
                    err=io.StringIO(), provider_stderr=subprocess.DEVNULL)
    try:
        setup_extra(s)
        smp = samples(fx, s)
        types = []
        for p in sorted(s.rt.providers.values(), key=lambda p: p.namespace):
            if p.namespace == "kv" and not mock:
                continue
            for t in sorted(p.resource_types):
                types.append((p.namespace, t))
        cells = {}
        for ns, t in types:
            sm = smp.get(t, {})
            r = sm.get("r") or sm.get("c")
            try:
                caps = s.run(f"cu.caps({r})") if r else []
            except lisse.Fault:
                caps = []
            for c in CONSUMERS:
                cells[(c, t)] = classify(s, c, t, sm, caps)
                if verbose:
                    print(f"{ns}:{t:10} {c:8} {cells[(c, t)][0]:5} {cells[(c, t)][1]}", file=sys.stderr)
        cross = scenarios(s, fx)
        if verbose:
            for row in cross:
                print("across:", *row, file=sys.stderr)
        return types, cells, s.skipped, cross
    finally:
        s.close()
        fx.close()


def table(types, cells, skipped, cross=()):
    head = "| consumer | " + " | ".join(f"{ns}:{t}" for ns, t in types) + " |"
    sep = "|---" * (len(types) + 1) + "|"
    rows = [head, sep]
    for c in CONSUMERS:
        rows.append(f"| {c} | " + " | ".join(cells[(c, t)][0] for _, t in types) + " |")
    totals = {}
    for (c, t), (k, _) in cells.items():
        totals[k] = totals.get(k, 0) + 1
    notes = [f"Totals: " + ", ".join(f"{k} {v}" for k, v in sorted(totals.items())) + "."]
    fails = [(c, t, why) for (c, t), (k, why) in sorted(cells.items()) if k in ("fail", "gap", "glue")]
    if fails:
        notes.append("")
        notes.append("Cells that aren't free or n/a:")
        notes.append("")
        for c, t, why in fails:
            notes.append(f"- {c} × {t}: {cells[(c, t)][0]}: {why}".replace("|", "\\|"))
    if cross:
        notes += ["", "Across providers (one call, resources of several providers):", "",
                  "| scenario | result | note |", "|---|---|---|"]
        for name, kind, note in cross:
            notes.append(f"| {name} | {kind} | {note.replace('|', '/')} |")
    if skipped:
        notes.append("")
        notes.append("Providers skipped: " + ", ".join(f"{n} ({w})" for n, w in skipped) + ".")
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


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--mock", action="store_true")
    ap.add_argument("-v", action="store_true")
    ap.add_argument("--bin", default=None)
    a = ap.parse_args(argv)
    types, cells, skipped, cross = compute(a.mock, a.v, a.bin)
    text = table(types, cells, skipped, cross)
    print(text)
    if a.write:
        write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
