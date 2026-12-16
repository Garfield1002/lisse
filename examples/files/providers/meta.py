"""Tags, ratings and comments on files, stored as Dolphin (KDE Baloo / KFileMetaData) stores them: extended
attributes on the file itself, so Dolphin, `getfattr` and this explorer see the same metadata, and a rename keeps it.

    user.xdg.tags       comma-separated tags ("red,work/2026")
    user.baloo.rating   0..10 as decimal text (10 = five stars)
    user.xdg.comment    free text

    python3 meta.py ROOT

Namespace `meta`, over cu-fs's `File` references (canonical absolute paths). Every path is confined to ROOT: a path
whose real location (links resolved) is outside it is refused, whatever the policy says. Only the primitives Lisse
can't do itself (features/tags.lis computes everything else: add/remove a tag, tag browsing, ratings, expressions):

    meta.read   get {of}, tagged {of}, scan {under}   (readonly; tagged/scan: domain operations filtered by the policy)
    meta.write  set_tags, add_tags, remove_tags, rate, comment {of}

`scan` exists because a walk from Lisse costs an invocation per file (findings/tags.md has the numbers). No cache: a
walk reads xattrs directly (a stat-validated cache would cost what it saves). Implements the catalogue's
(coreutils/lib/interfaces.lis) `std.meta:Tagged` for File (with the optional atomic add_tags / remove_tags: a
read-modify-write under an flock on the file, atomic among writers using it, not against Dolphin) and
`std.meta:TagIndex` for File folders (`tagged`, what tagging.tagged uses: one walk where the files are).
"""
import fcntl
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))

from lisse import Provider, RefValue                                          # noqa: E402
from lisse.sdk import serve                                                   # noqa: E402
from lisse.values import Fault                                                # noqa: E402

ROOT = os.path.realpath(sys.argv[1] if len(sys.argv) > 1 else ".")
TAGS, RATING, COMMENT = "user.xdg.tags", "user.baloo.rating", "user.xdg.comment"
MAX_FILES = 200_000             # a walk stops (fault) beyond this: a runaway tree, not a photo library
MAX_TAG = 255

p = Provider("org.example.files.meta", namespace="meta")
p.concurrent = True

READ = {"action": "meta.read", "target": "of"}
WRITE = {"action": "meta.write", "target": "of"}
ENTRY = "{ref: Any, name: Str, path: Str, kind: Str, tags: List<Str>, rating: Int}"


# ------------------------------------------------------------------------------------------------ paths and xattrs

def inside(path):
    return path == ROOT or path.startswith(ROOT + "/")


def real(ref):
    """The real path of a File reference, refused unless it (and where it leads) is inside ROOT."""
    path = ref.ref if isinstance(ref, RefValue) else ref
    if not isinstance(path, str) or not os.path.isabs(path) or not inside(os.path.normpath(path)):
        raise Fault("denied", f"{path!r}: outside the explorer's root")
    r = os.path.realpath(path)
    if not inside(r):
        raise Fault("denied", f"{path}: leads outside the explorer's root")
    if not os.path.lexists(r):
        raise Fault("not_found", f"{path}: no such file")
    return r


def xget(path, name):
    try:
        return os.getxattr(path, name).decode("utf-8", "replace")
    except OSError:
        return None


def xset(path, name, value):
    try:
        if value is None or value == "":
            try:
                os.removexattr(path, name)
            except OSError as e:
                if e.errno not in (61,):        # ENODATA: nothing to remove
                    raise
        else:
            os.setxattr(path, name, value.encode("utf-8"))
    except OSError as e:
        raise Fault("failed", f"{path}: {e.strerror} (does this file system keep user extended attributes?)") \
            from None


def split_tags(text):
    seen, out = set(), []
    for t in (text or "").split(","):
        t = t.strip()
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out


def check_tag(tag):
    t = tag.strip() if isinstance(tag, str) else ""
    if not t or "," in t or len(t) > MAX_TAG or any(ord(c) < 32 for c in t):
        raise Fault("arg", f"{tag!r}: a tag is non-empty text without commas or control characters")
    return t


def rating_of(path):
    v = xget(path, RATING)
    try:
        return max(0, min(10, int(v))) if v is not None else 0
    except ValueError:
        return 0


def meta_of(path):
    return {"tags": split_tags(xget(path, TAGS)), "rating": rating_of(path), "comment": xget(path, COMMENT) or ""}


def ref_of(path):
    return RefValue("File", path)


def entry(path, tags=None, rating=None):
    return {"ref": ref_of(path), "name": os.path.basename(path), "path": os.path.relpath(path, ROOT),
            "kind": "dir" if os.path.isdir(path) and not os.path.islink(path) else "file",
            "tags": tags if tags is not None else split_tags(xget(path, TAGS)),
            "rating": rating if rating is not None else rating_of(path)}


# ------------------------------------------------------------------------------------------------ walking

def walk(top):
    """(path, tags, rating) of every file and folder under top (top excluded), links not followed (nor yielded).
    listxattr first: an untagged file costs one system call."""
    n = 0
    stack = [top]
    while stack:
        d = stack.pop()
        try:
            it = list(os.scandir(d))
        except OSError:
            continue
        for e in it:
            n += 1
            if n > MAX_FILES:
                raise Fault("failed", f"more than {MAX_FILES} entries under {top}")
            if e.is_symlink():
                continue
            if e.is_dir(follow_symlinks=False):
                stack.append(e.path)
            try:
                names = os.listxattr(e.path, follow_symlinks=False)
            except OSError:
                names = []
            tags = split_tags(xget(e.path, TAGS)) if TAGS in names else []
            rating = rating_of(e.path) if RATING in names else 0
            yield e.path, tags, rating


def permitted(ctx, action, paths):
    """The paths the caller's policy allows for action (one exchange)."""
    ok = ctx.allows_each(action, "File", paths)
    return [x for x, y in zip(paths, ok) if y]


# ------------------------------------------------------------------------------------------------ operations

@p.effect(input="{of: Ref<File>}", output="{tags: List<Str>, rating: Int, comment: Str}", authorization=READ,
          readonly=True, doc="A file's tags, rating (0..10) and comment.")
def get(ctx, of):
    return meta_of(real(of))


@p.effect(input="{of: Ref<File>, tags: List<Str>}", output="List<Str>", authorization=WRITE,
          doc="Replace a file's tags (an empty list removes the attribute); gives them, without duplicates.")
def set_tags(ctx, of, tags):
    ts = split_tags(",".join(check_tag(t) for t in tags))
    path = real(of)
    if ts != split_tags(xget(path, TAGS)):
        xset(path, TAGS, ",".join(ts))
    return ts


class _Locked:
    """An exclusive flock on the file itself while its tags are read and written (O_RDONLY works for folders too).
    Advisory: it orders this provider's writers (and its other processes), not Dolphin's."""

    def __init__(self, path):
        self.path = path

    def __enter__(self):
        try:
            self.fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError as e:
            raise Fault("failed", f"{self.path}: {e.strerror}") from None
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        os.close(self.fd)


def _change_tags(of, f):
    path = real(of)
    with _Locked(path):
        old = split_tags(xget(path, TAGS))
        new = f(old)
        if new != old:
            xset(path, TAGS, ",".join(new))
        return new


@p.effect(input="{of: Ref<File>, tags: List<Str>}", output="List<Str>", authorization=WRITE,
          doc="Add tags to a file (an atomic read-modify-write); gives its tags.")
def add_tags(ctx, of, tags):
    new = [check_tag(t) for t in tags]
    return _change_tags(of, lambda old: split_tags(",".join(old + [t for t in new if t not in old])))


@p.effect(input="{of: Ref<File>, tags: List<Str>}", output="List<Str>", authorization=WRITE,
          doc="Remove tags from a file (an atomic read-modify-write); gives its tags.")
def remove_tags(ctx, of, tags):
    gone = set(t.strip() for t in tags if isinstance(t, str))
    return _change_tags(of, lambda old: [t for t in old if t not in gone])


@p.effect(input="{of: Ref<File>, rating: Int}", output="Int", authorization=WRITE,
          doc="Rate a file, 0..10 (10 is five stars; 0 removes the rating).")
def rate(ctx, of, rating):
    if not isinstance(rating, int) or isinstance(rating, bool) or not 0 <= rating <= 10:
        raise Fault("arg", f"{rating!r}: a rating is 0..10")
    xset(real(of), RATING, str(rating) if rating else None)
    return rating


@p.effect(input="{of: Ref<File>, text: Str}", output="Str", authorization=WRITE,
          doc="Set a file's comment (empty removes it).")
def comment(ctx, of, text):
    if len(text.encode("utf-8")) > 60000:
        raise Fault("arg", "a comment fits in 60000 bytes")
    xset(real(of), COMMENT, text)
    return text


@p.effect(input="{under: Ref<File>}", output=f"List<{ENTRY}>", authorization={"action": "meta.read", "target": "under"},
          readonly=True, domain=True,
          doc="Every entry under a folder carrying a tag or a rating (the ones the caller's policy allows meta.read), "
              "in path order: what tag browsing, tag queries and ratings are computed from (in Lisse).")
def scan(ctx, under):
    found = sorted((x for x in walk(real(under)) if x[1] or x[2]), key=lambda x: x[0])
    allowed = set(permitted(ctx, "meta.read", [x[0] for x in found]))
    return [entry(x, t, r) for x, t, r in found if x in allowed]


@p.effect(input="{of: Ref<File>}", output=f"List<{ENTRY}>", authorization={"action": "meta.read", "target": "of"},
          readonly=True, domain=True,
          doc="std.meta:TagIndex for a folder: scan under it (path relative to the explorer's root).")
def tagged(ctx, of):
    return scan(ctx, of)


# the catalogue's interfaces (coreutils/lib/interfaces.lis): the module `tagging` resolves them, never names `meta`
p.implements("File", "std.meta:Tagged", {"get": "get", "set_tags": "set_tags", "rate": "rate", "comment": "comment",
                                         "add_tags": "add_tags", "remove_tags": "remove_tags"})
p.implements("File", "std.meta:TagIndex", {"tagged": "tagged"})

if __name__ == "__main__":
    serve(p)
