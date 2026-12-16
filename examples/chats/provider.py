"""LLM chat conversations as resources: projects of chats, each chat a list of messages, kept as JSON files in a
data folder (outside any explorer root). It implements the catalogue's standard interfaces and its own operations,
nothing else.

    python3 provider.py [--data DIR] [--no-seed]

DIR: --data, else $LISSE_CHATS, else $XDG_DATA_HOME/lisse-chats (else ~/.local/share/lisse-chats). A folder that
doesn't exist is created and seeded with corpus.py (unless --no-seed).

Resource types (ids are paths of identifiers, never titles: renaming a chat keeps its reference):
    Library  "/"                    the projects                    cu.tree:Listable, cu.entry:Stat
    Project  "/<slug>"              its chats                       cu.tree:Listable, cu.entry:Stat, cu.entry:Removable
    Chat     "/<slug>/c<digits>"    messages                        std.content:Readable (the transcript, markdown),
                                                                    cu.entry:Stat, cu.entry:Removable
Times: a chat's `modified` is its last change (a message, a rename); a project's is the latest of its chats' and its
own (a chat added, removed, moved), the library's the latest of its projects'. So a container's time moves whenever
anything below it changes.

Names: a list entry's `name` is the chat's title; titles needn't be unique, so a title two chats share is listed as
"title (c0007)" (a container's names are unique).

Data layout: DIR/<slug>/project.json {title}, DIR/<slug>/<chat id>.json {title, created, messages: [{role, text,
time}]}, DIR/library.json {next: the next chat number} (chat numbers are never reused). Times are the files' own
modification times.
"""
import json
import os
import re
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", ".."))

from lisse import Provider, RefValue                                          # noqa: E402
from lisse.sdk import serve                                                   # noqa: E402
from lisse.values import Fault, Tagged                                        # noqa: E402

MAX_TITLE = 200
MAX_TEXT = 1 << 20
ROLES = ("user", "assistant", "system")
SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
CHAT = re.compile(r"^c[0-9]{4,9}$")


def data_dir(argv):
    for a, b in zip(argv, argv[1:]):
        if a == "--data":
            return b
    if os.environ.get("LISSE_CHATS"):
        return os.environ["LISSE_CHATS"]
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(base, "lisse-chats")


DIR = os.path.realpath(data_dir(sys.argv[1:]))
lock = threading.Lock()

p = Provider("org.example.chats", namespace="chats")


# ------------------------------------------------------------------------------------------------ ids

def split_id(i):
    """"/" -> [], "/work" -> ["work"], "/work/c0001" -> ["work", "c0001"]; anything else: ValueError."""
    if not isinstance(i, str) or not i.startswith("/"):
        raise ValueError("a chats id is a path: /, /project or /project/chat")
    parts = [x for x in i.split("/") if x]
    if len(parts) > 2 or (parts and not SLUG.match(parts[0])) or (len(parts) == 2 and not CHAT.match(parts[1])):
        raise ValueError(f"{i!r}: not a chats id")
    return parts


def canon(depth):
    def f(i):
        parts = split_id(i)
        if len(parts) != depth:
            raise ValueError(f"{i!r}: not a {['library', 'project', 'chat'][depth]} id")
        return "/" + "/".join(parts)
    return f


p.resource_type("Library", canonicalize=canon(0))
p.resource_type("Project", canonicalize=canon(1), parent=lambda i: RefValue("Library", "/"))
p.resource_type("Chat", canonicalize=canon(2), parent=lambda i: RefValue("Project", i.rsplit("/", 1)[0]))


# ------------------------------------------------------------------------------------------------ files

def write_json(path, data, mtime=None):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def read_json(path, what):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        raise Fault("not_found", f"no {what}") from None
    except (OSError, ValueError) as e:
        raise Fault("failed", f"{what}: unreadable ({type(e).__name__})") from None


def mtime(path):
    return os.stat(path).st_mtime_ns / 1e9


def touch(path):
    now = time.time()
    os.utime(path, (now, now))


def project_dir(slug):
    d = os.path.join(DIR, slug)
    if not os.path.isfile(os.path.join(d, "project.json")):
        raise Fault("not_found", f"no project {slug}")
    return d


def chat_path(slug, cid):
    path = os.path.join(project_dir(slug), cid + ".json")
    if not os.path.isfile(path):
        raise Fault("not_found", f"no chat /{slug}/{cid}")
    return path


def slugs():
    try:
        names = os.listdir(DIR)
    except FileNotFoundError:
        return []
    return sorted(n for n in names if SLUG.match(n) and os.path.isfile(os.path.join(DIR, n, "project.json")))


def chat_ids(slug):
    return sorted(n[:-5] for n in os.listdir(project_dir(slug)) if n.endswith(".json") and CHAT.match(n[:-5]))


def project_time(slug):
    d = project_dir(slug)
    return max([mtime(os.path.join(d, "project.json"))] + [mtime(os.path.join(d, c + ".json")) for c in chat_ids(slug)])


def library_file():
    return os.path.join(DIR, "library.json")


def library_time():
    return max([mtime(library_file())] + [project_time(s) for s in slugs()])


def next_chat():
    lib = read_json(library_file(), "library")
    n = int(lib.get("next", 1))
    while any(os.path.exists(os.path.join(DIR, s, f"c{n:04d}.json")) for s in slugs()):
        n += 1
    lib["next"] = n + 1
    write_json(library_file(), lib, mtime(library_file()))       # keeps the library's own time
    return f"c{n:04d}"


# ------------------------------------------------------------------------------------------------ text

def check_title(title):
    t = title.strip() if isinstance(title, str) else ""
    if not t or len(t) > MAX_TITLE or any(ord(c) < 32 or ord(c) == 127 for c in t):
        raise Fault("arg", f"{title!r}: a title is one line of text, 1 to {MAX_TITLE} characters")
    return t


def check_text(text):
    if not isinstance(text, str) or not text.strip():
        raise Fault("arg", "a message has text")
    if len(text.encode("utf-8")) > MAX_TEXT:
        raise Fault("arg", f"a message is at most {MAX_TEXT} bytes")
    return text


def stamp(t):
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(t))


def transcript(c):
    """The chat as markdown: its title, then each message under its role and time."""
    out = [f"# {c['title']}", ""]
    for m in c["messages"]:
        out += [f"**{m['role']}** · {stamp(m['time'])}", "", m["text"], ""]
    return "\n".join(out)


def listed_names(slug):
    """chat id -> its name in the project's list: the title, or "title (id)" for a title two chats share."""
    titles = {cid: read_json(os.path.join(DIR, slug, cid + ".json"), "chat")["title"] for cid in chat_ids(slug)}
    count = {}
    for t in titles.values():
        count[t] = count.get(t, 0) + 1
    return {cid: t if count[t] == 1 else f"{t} ({cid})" for cid, t in titles.items()}


# ------------------------------------------------------------------------------------------------ reading

def known(x):
    return Tagged("known", x)


STAT = "{kind: Str, size: Known<Int>, modified: Known<Num>, name: Str, ...}"
ENTRY_READ = {"action": "entry.read", "target": "of"}
TREE_READ = {"action": "tree.read", "target": "of"}
CONTENT_READ = {"action": "content.read", "target": "of"}


@p.effect(name="projects", input="{of: Ref<Library>}", output="List<{ref: Ref<Project>, name: Str, kind: Str, "
          "container: Bool, slug: Str, chats: Int}>", authorization=TREE_READ, readonly=True,
          doc="the projects, by title (all of them: see FINDINGS.md, \"a filtered listing\")")
def projects(ctx, of):
    with lock:
        out = []
        for s in slugs():
            title = read_json(os.path.join(DIR, s, "project.json"), "project")["title"]
            out.append({"ref": RefValue("Project", "/" + s), "name": title, "kind": "dir", "container": True,
                        "slug": s, "chats": len(chat_ids(s))})
        return sorted(out, key=lambda e: (e["name"], e["slug"]))


@p.effect(name="chats", input="{of: Ref<Project>}", output="List<{ref: Ref<Chat>, name: Str, kind: Str, "
          "container: Bool, title: Str, messages: Int, modified: Num}>", authorization=TREE_READ, readonly=True,
          doc="a project's chats, by name (title)")
def chats(ctx, of):
    slug = split_id(of.ref)[0]
    with lock:
        names = listed_names(slug)
        out = []
        for cid, name in names.items():
            path = os.path.join(DIR, slug, cid + ".json")
            c = read_json(path, "chat")
            out.append({"ref": RefValue("Chat", f"/{slug}/{cid}"), "name": name, "kind": "file", "container": False,
                        "title": c["title"], "messages": len(c["messages"]), "modified": mtime(path)})
        return sorted(out, key=lambda e: (e["name"], e["ref"].ref))


@p.effect(name="library_stat", input="{of: Ref<Library>}", output=STAT, authorization=ENTRY_READ, readonly=True)
def library_stat(ctx, of):
    with lock:
        return {"kind": "dir", "container": True, "size": Tagged("unknown", "a library has no content"),
                "modified": known(library_time()), "name": "chats", "projects": len(slugs())}


@p.effect(name="project_stat", input="{of: Ref<Project>}", output=STAT, authorization=ENTRY_READ, readonly=True)
def project_stat(ctx, of):
    slug = split_id(of.ref)[0]
    with lock:
        title = read_json(os.path.join(project_dir(slug), "project.json"), "project")["title"]
        return {"kind": "dir", "container": True, "size": Tagged("unknown", "a project has no content"),
                "modified": known(project_time(slug)), "name": title, "chats": len(chat_ids(slug))}


@p.effect(name="chat_stat", input="{of: Ref<Chat>}", output=STAT, authorization=ENTRY_READ, readonly=True)
def chat_stat(ctx, of):
    slug, cid = split_id(of.ref)
    with lock:
        path = chat_path(slug, cid)
        c = read_json(path, "chat")
        return {"kind": "file", "container": False, "size": known(len(transcript(c).encode("utf-8"))),
                "modified": known(mtime(path)), "name": listed_names(slug)[cid], "title": c["title"],
                "created": c["created"], "messages": len(c["messages"])}


@p.effect(name="transcript", input="{of: Ref<Chat>}", output="Str", authorization=CONTENT_READ, readonly=True,
          doc="the whole chat as markdown text")
def transcript_(ctx, of):
    slug, cid = split_id(of.ref)
    with lock:
        return transcript(read_json(chat_path(slug, cid), "chat"))


@p.effect(name="messages", input="{of: Ref<Chat>}", output="List<{n: Int, role: Str, text: Str, time: Num}>",
          authorization=CONTENT_READ, readonly=True, doc="the chat's messages, oldest first (n from 1)")
def messages(ctx, of):
    slug, cid = split_id(of.ref)
    with lock:
        c = read_json(chat_path(slug, cid), "chat")
        return [{"n": i + 1, "role": m["role"], "text": m["text"], "time": m["time"]}
                for i, m in enumerate(c["messages"])]


# ------------------------------------------------------------------------------------------------ changing

def slug_for(title):
    base = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40] or "project"
    if not SLUG.match(base):
        base = "p-" + base
    s, n = base, 2
    while os.path.exists(os.path.join(DIR, s)):
        s, n = f"{base}-{n}", n + 1
    return s


@p.effect(name="new_project", input="{of: Ref<Library>, title: Str}", output="Ref<Project>",
          authorization={"action": "entry.create", "target": "of"}, doc="a new empty project")
def new_project(ctx, of, title):
    t = check_title(title)
    with lock:
        s = slug_for(t)
        os.makedirs(os.path.join(DIR, s))
        write_json(os.path.join(DIR, s, "project.json"), {"title": t})
        return RefValue("Project", "/" + s)


@p.effect(name="new_chat", input="{of: Ref<Project>, title: Str, text?: Str}", output="Ref<Chat>",
          authorization={"action": "entry.create", "target": "of"},
          doc="a new chat in the project, with a first (user) message when text is given")
def new_chat(ctx, of, title, text=None):
    slug = split_id(of.ref)[0]
    t = check_title(title)
    msgs = [] if text is None or text == "" else [{"role": "user", "text": check_text(text), "time": time.time()}]
    with lock:
        project_dir(slug)
        cid = next_chat()
        write_json(os.path.join(DIR, slug, cid + ".json"), {"title": t, "created": time.time(), "messages": msgs})
        return RefValue("Chat", f"/{slug}/{cid}")


@p.effect(name="append", input="{of: Ref<Chat>, role: Str, text: Str}", output="Int",
          authorization={"action": "content.write", "target": "of"},
          doc="add a message (role: user, assistant or system); how many messages the chat has now")
def append(ctx, of, role, text):
    if role not in ROLES:
        raise Fault("arg", f"{role!r}: a role is one of {', '.join(ROLES)}")
    check_text(text)
    slug, cid = split_id(of.ref)
    with lock:
        path = chat_path(slug, cid)
        c = read_json(path, "chat")
        c["messages"].append({"role": role, "text": text, "time": time.time()})
        write_json(path, c)
        return len(c["messages"])


@p.effect(name="rename", input="{of: Ref<Chat>, title: Str}", output="Str",
          authorization={"action": "entry.rename", "target": "of"},
          doc="change the chat's title (its reference stays the same); the new title")
def rename(ctx, of, title):
    t = check_title(title)
    slug, cid = split_id(of.ref)
    with lock:
        path = chat_path(slug, cid)
        c = read_json(path, "chat")
        c["title"] = t
        write_json(path, c)
        return t


@p.effect(name="move", input="{of: Ref<Chat>, to: Ref<Project>}", output="Ref<Chat>",
          authorization={"action": "entry.rename", "target": ["of", "to"]},
          doc="move the chat to another project: its reference changes (the new one is returned)")
def move(ctx, of, to):
    slug, cid = split_id(of.ref)
    dest = split_id(to.ref)[0]
    with lock:
        src = chat_path(slug, cid)
        if dest == slug:
            return of
        project_dir(dest)
        os.replace(src, os.path.join(DIR, dest, cid + ".json"))
        touch(os.path.join(DIR, slug, "project.json"))
        touch(os.path.join(DIR, dest, "project.json"))
        return RefValue("Chat", f"/{dest}/{cid}")


@p.effect(name="remove", input="{of: Ref<Chat>}", output="Null",
          authorization={"action": "entry.remove", "target": "of"}, doc="delete the chat")
def remove(ctx, of):
    slug, cid = split_id(of.ref)
    with lock:
        os.remove(chat_path(slug, cid))
        touch(os.path.join(DIR, slug, "project.json"))


@p.effect(name="remove_project", input="{of: Ref<Project>}", output="Null",
          authorization={"action": "entry.remove", "target": "of"}, doc="delete an empty project")
def remove_project(ctx, of):
    slug = split_id(of.ref)[0]
    with lock:
        d = project_dir(slug)
        if chat_ids(slug):
            raise Fault("failed", "the project isn't empty")
        os.remove(os.path.join(d, "project.json"))
        os.rmdir(d)
        touch(library_file())


p.implements("Library", "cu.tree:Listable", {"list": "projects"})
p.implements("Library", "cu.entry:Stat", {"stat": "library_stat"})
p.implements("Project", "cu.tree:Listable", {"list": "chats"})
p.implements("Project", "cu.entry:Stat", {"stat": "project_stat"})
p.implements("Project", "cu.entry:Removable", {"remove": "remove_project"})
p.implements("Chat", "std.content:Readable", {"get": "transcript"})
p.implements("Chat", "cu.entry:Stat", {"stat": "chat_stat"})
p.implements("Chat", "cu.entry:Removable", {"remove": "remove"})


# ------------------------------------------------------------------------------------------------ seeding

SEED_START = 1793520000.0          # 2026-11-01 UTC


def seed():
    sys.path.insert(0, HERE)
    from corpus import PROJECTS
    os.makedirs(DIR, mode=0o700, exist_ok=True)
    day = 0
    for slug, title, chats_ in PROJECTS:
        os.makedirs(os.path.join(DIR, slug), exist_ok=True)
        write_json(os.path.join(DIR, slug, "project.json"), {"title": title}, SEED_START)
        for cid, ctitle, turns in chats_:
            day += 1
            t0 = SEED_START + day * 86400
            msgs = [{"role": r, "text": x, "time": t0 + i * 120} for i, (r, x) in enumerate(turns)]
            write_json(os.path.join(DIR, slug, cid + ".json"), {"title": ctitle, "created": t0, "messages": msgs},
                       msgs[-1]["time"] if msgs else t0)
    write_json(library_file(), {"next": day + 1}, SEED_START)


def main():
    if not os.path.exists(library_file()):
        if "--no-seed" in sys.argv:
            os.makedirs(DIR, mode=0o700, exist_ok=True)
            write_json(library_file(), {"next": 1})
        else:
            seed()
    serve(p)


if __name__ == "__main__":
    main()
