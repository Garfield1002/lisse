"""The independent demonstration (GROVY_PLAN.md §17.7): generic consumers (consumers.lis) over providers written
independently, in two languages, in and out of process, under one administrator's policy (policy.lis).

    python3 examples/demo/run.py            (builds the Rust notes provider with cargo if it can)

Prints each consumer's result and the audit of what the providers actually did.
"""
import asyncio
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

import lisse                                     # noqa: E402
from lisse.sdk import ProcessProvider            # noqa: E402
import files                                     # noqa: E402


def rust_notes():
    if shutil.which("cargo") is None:
        return None
    target = os.path.join(tempfile.gettempdir(), "lisse-rust-target")
    r = subprocess.run(["cargo", "build", "--offline", "--quiet", "--example", "notes"],
                       cwd=os.path.join(ROOT, "sdk", "rust"), env=dict(os.environ, CARGO_TARGET_DIR=target))
    return os.path.join(target, "debug", "examples", "notes") if r.returncode == 0 else None


def main():
    work = tempfile.mkdtemp(prefix="lisse-demo-")
    audit_file = os.path.join(work, "audit.log")
    open(audit_file, "w").close()
    audit = []
    tree = {"/shared/plan.md": "research roadmap", "/shared/menu.md": "pizza", "/home/diary.md": "research diary"}

    rt = lisse.Runtime(modules=lisse.DirectoryLoader(HERE))
    rt.register(files.provider(tree, audit))
    procs = []
    for account in ("work", "personal"):
        procs.append(ProcessProvider([sys.executable, os.path.join(HERE, "mail.py"), account, audit_file]))
    notes = rust_notes()
    if notes:
        nd = os.path.join(work, "notes")
        os.mkdir(nd)
        for name, text in {"ideas": "research on streams", "private-journal": "research feelings"}.items():
            with open(os.path.join(nd, name), "w") as f:
                f.write(text)
        procs.append(ProcessProvider([notes, nd], stderr=open(audit_file, "a")))
    else:
        print("(cargo not found: running without the Rust notes provider)\n")
    for p in procs:
        rt.register(p)

    approvals = []

    def approve(request):
        approvals.append(request)
        print(f"  [approval asked for {request['principal']}: {len(request['effects']['known'])} known effect(s),"
              f" dynamic={request['effects']['dynamic']}] -> approved")
        return True
    with open(os.path.join(HERE, "policy.lis")) as f:
        ctx = rt.create_context("agent", f.read(), approve=approve)

    def show(title, src):
        audit.clear()
        open(audit_file, "w").close()
        print(f"== {title}\n   {src}")
        try:
            v = rt.execute(rt.run(src), context=ctx)
            print("  ->", v)
        except lisse.Fault as f:
            print(f"  -> fault {f.code}: {f.message}")
        with open(audit_file) as f:
            remote = [l.strip() for l in f if l.strip()]
        for line in audit + remote:
            print("     audit:", line)
        print()

    show("search (ordinary): files under /shared and readable notes only; no mailbox runs",
         'consumers.search("research")')
    show("search (elevated): one approval; work mail joins; personal mail never runs",
         'extension.sudo(consumers.search("research"))')
    show("preview: search, then read each hit through whatever provider implements Readable",
         'consumers.preview("research")')
    show("a targeted read outside the domain fails (never silently empty)",
         'consumers.read(ref("File", "/shared/../home/diary.md"))')
    show("writing asks: refused without sudo",
         'files.write({of: ref("File", "/shared/copy.md"), text: "x"})')
    show("one sudo scope covers a dependent multi-step transfer",
         'extension.sudo(do Extension { t <- consumers.read(ref("File", "/shared/plan.md")); '
         '<- files.write({of: ref("File", "/shared/copy.md"), text: upper(t)}) })')
    show("restrict narrows a computation, even inside sudo",
         'extension.sudo(extension.restrict(r => if r.action == "search" then auth.allow else auth.deny, '
         'consumers.preview("research")))')
    for p in procs:
        p.close()
    shutil.rmtree(work)


if __name__ == "__main__":
    main()
