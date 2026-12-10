"""A git plugin, as a provider: the commits of one repository, each one a Commit resource. Taggable through git's
own tags. Every git invocation is appended to `log`."""
import subprocess

import lisse
from lisse.host import RefValue


def provider(path, log):
    p = lisse.Provider("org.example.git", namespace="git")

    def git(*args):
        log.append(args)
        return subprocess.run(["git", "-C", path, *args], capture_output=True, text=True, timeout=30)

    def commit(rev):                    # the full sha of a commit, or None
        if rev.startswith("-"):         # never an option
            return None
        r = git("rev-parse", "--verify", "--quiet", rev + "^{commit}")
        return r.stdout.strip() if r.returncode == 0 else None

    def canonical(rev):                 # what a policy sees: "HEAD", "v1" and the sha are the same commit
        sha = commit(rev)
        if sha is None:
            raise ValueError("no such commit")
        return sha

    def tag_name(tag):
        return not tag.startswith("-") and git("check-ref-format", "refs/tags/" + tag).returncode == 0

    def run(*args):
        r = git(*args)
        if r.returncode != 0:
            raise lisse.Fault("failed", f"git {args[0]}: {r.stderr.strip()}")
        return r.stdout

    p.resource_type("Commit", canonicalize=canonical)

    @p.effect("log", input="{n: Int}", output="List<{ref: Ref<Commit>, title: Str}>",
              authorization={"action": "git.read"}, domain=True)
    def history(ctx, n):
        shas = [s for s in run("rev-list", "HEAD").split() if ctx.allows("git.read", RefValue("Commit", s))]
        shas = shas[:max(n, 0)]
        lines = run("show", "-s", "--format=%H %s", *shas).splitlines() if shas else []     # read only those
        return [{"ref": RefValue("Commit", sha), "title": title} for sha, title in (l.split(" ", 1) for l in lines)]

    @p.effect(input="{of: Ref<Commit>}", output="{author: Str, message: Str}",
              authorization={"action": "git.read", "target": "of"})
    def show(ctx, of):
        author, message = run("show", "-s", "--format=%an%n%B", of.ref).split("\n", 1)
        return {"author": author, "message": message.strip()}

    @p.effect(input="{of: Ref<Commit>}", output="List<Str>", authorization={"action": "git.read", "target": "of"})
    def tags(ctx, of):
        return sorted(run("tag", "--points-at", of.ref).split())

    @p.effect(input="{of: Ref<Commit>, tag: Str}", output="Null", authorization={"action": "git.tag", "target": "of"})
    def add(ctx, of, tag):
        if not tag_name(tag):
            raise lisse.Fault("invalid", f"{tag!r} can't be a git tag")
        run("tag", tag, of.ref)

    @p.effect(input="{tag: Str}", output="List<Ref<Commit>>", authorization={"action": "git.read"}, domain=True)
    def find(ctx, tag):
        if not tag_name(tag):
            return []                   # no commit can carry it
        sha = commit("refs/tags/" + tag)    # exactly this tag, never a pattern
        return [RefValue("Commit", sha)] if sha and ctx.allows("git.read", RefValue("Commit", sha)) else []

    p.implements("Commit", "tags:Taggable", {"tags": "tags", "add": "add", "find": "find"})
    return p
