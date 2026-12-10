"""The story of the docs, without sockets: generic tagging code meets the notes app, then a git plugin.

    python3 examples/notes/run.py
"""
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(os.path.dirname(HERE)), HERE]
import lisse                    # noqa: E402
import git                      # noqa: E402
import server                   # noqa: E402
from client import PROGRAM      # noqa: E402


def make_repo(path):
    """A repository with two commits, the first tagged "finance"."""
    def g(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", path, *args],
                       check=True, capture_output=True)
    g("init", "-q")
    g("commit", "-q", "--allow-empty", "-m", "Q3 budget figures")
    g("tag", "finance")
    g("commit", "-q", "--allow-empty", "-m", "Fix typo")


def story(out=print):
    audit, git_calls = [], []
    rt = server.runtime(audit=audit)
    alice = rt.create_context("alice", "policies.client")

    def show(title, source, ctx):
        audit.clear(), git_calls.clear()
        out(f"== {title}\n   " + source.replace("\n", "\n   "))
        try:
            out(f"   -> {lisse.show(rt.execute(rt.run(source), context=ctx))}")
        except lisse.Fault as f:
            out(f"   -> fault {f.code}: {f.message}")
        out(f"   the notes app did: {audit}")
        out(f"   git ran: {[' '.join(c) for c in git_calls]}\n")

    show("a client's computation: tag every note about the budget", PROGRAM, alice)
    show("deleting a note is refused before the app runs", 'notes.delete({of: ref("Note", "pizza")})', alice)

    if shutil.which("git") is None:
        return out("(git not found: the rest of the story needs it)")
    repo = tempfile.mkdtemp(prefix="lisse-notes-")
    try:
        make_repo(repo)
        rt.register(git.provider(repo, git_calls))           # nothing else changes
        show("the git plugin is installed: the same call finds the tagged commit",
             'tags.search_tags("finance")', alice)
        notes_only = rt.create_context("alice", "policies.notes_only")
        show("under a notes-only policy, only notes", 'tags.search_tags("finance")', notes_only)
    finally:
        shutil.rmtree(repo)


if __name__ == "__main__":
    story()
