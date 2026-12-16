"""Modules (spec/modules.md): records of top-level bindings, resolved through a loader the embedder supplies.

A program's free names that are neither its own values, the host's, nor the standard library's are looked up as
modules: `foo` is the module `foo`; `a.b.f` (a literal path) may be the module `a.b`. Dependencies are found the same
way in each module, loaded first (depth-first, in name order), each once per runtime; a cycle is refused. Loading
evaluates the module's expression: pure, so a module may build plans but never runs them.
"""

import os
import re

from .values import Fault
from .core import Global, prepare, CoreError, VERSION, is_version, SPECIAL
from .machine import POLL_EVERY
from .parser import KEYWORDS, MAX_SOURCE

NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
MAX_NAME = 1024          # characters in a module name: a longer path is read as fields, never asked of a loader


def module_fault(msg):
    return Fault("module", msg)


def _segment(s):
    """One part of a module name: an identifier, not a keyword, special form or `_`."""
    return type(s) is str and NAME.match(s) is not None and s not in KEYWORDS and s not in SPECIAL and s != "_"


def valid_name(name):
    """A module name: identifiers joined by dots (a, a.b), at most MAX_NAME characters."""
    return type(name) is str and len(name) <= MAX_NAME and all(_segment(s) for s in name.split("."))


# --------------------------------------------------------------------------------------------------- loaders

class DictLoader:
    """Modules from a dict: name -> surface source (str) or a module envelope {"lisse": 1, "module": E}."""

    def __init__(self, modules):
        self.modules = dict(modules)

    def __call__(self, name):
        return self.modules.get(name)


class DirectoryLoader:
    """Modules from a directory: `a.b` is ROOT/a/b.lis. Only names made of identifiers are looked up, and a file
    that resolves (through links) outside ROOT is refused: a program can't name a path."""

    def __init__(self, root):
        self.root = os.path.realpath(root)

    def __call__(self, name):
        if not valid_name(name):
            return None
        path = os.path.join(self.root, *name.split(".")) + ".lis"
        real = os.path.realpath(path)
        if os.path.commonpath([real, self.root]) != self.root or not os.path.isfile(real):
            return None
        try:     # at most one character past the source limit: enough for the parser to refuse it
            with open(real, encoding="utf-8") as f:
                return f.read(MAX_SOURCE + 1)
        except (OSError, UnicodeError) as ex:     # the message names the module, never the host path
            raise module_fault(f"module {name}: its file can't be read ({type(ex).__name__})") from None


# ------------------------------------------------------------------------------------------------- discovery

def _get_head(x):
    return type(x) is Global and str.__str__(x) in ("get", "lisse:get")


def _quoted_str(k):
    return type(k) is list and len(k) == 2 and k[0] == "quote" and type(k[1]) is str


def free_paths(e, tick=None):
    """{root: trie} for a prepared expression: every free (Global) name, with the literal field paths read from it
    as a trie {segment: trie} (`a.b.c` gives {"a": {"b": {"c": {}}}}). A path stops at the first segment that is no
    identifier (a["b c"]), or where the name would pass MAX_NAME: what follows is read as plain fields. Each get chain
    is walked once, from its outermost get, so this is linear in the size of e. tick() is called once per node."""
    out = {}
    work = [e]
    while work:
        x = work.pop()
        if tick is not None:
            tick()
        t = type(x)
        if t is Global:
            out.setdefault(str.__str__(x), {})
        elif t is list:
            if x and x[0] == "quote":
                continue
            if len(x) == 3 and _get_head(x[0]):
                keys = []          # the literal keys read below the last computed one, outermost first
                while type(x) is list and len(x) == 3 and _get_head(x[0]):
                    if tick is not None:
                        tick()
                    work.append(x[0])
                    if _quoted_str(x[2]):
                        keys.append(x[2][1])
                    else:
                        work.append(x[2])
                        keys = []
                    x = x[1]
                if type(x) is Global:
                    _add_path(out, str.__str__(x), reversed(keys))
                else:
                    work.append(x)
            else:
                work.extend(x)
        elif t is dict:
            work.extend(x.values())
    return out


def _add_path(out, root, segments):
    node, size = out.setdefault(root, {}), len(root)
    for s in segments:
        size += 1 + len(s)
        if not _segment(s) or size > MAX_NAME:
            break
        node = node.setdefault(s, {})


# -------------------------------------------------------------------------------------------------- resolver

class Modules:
    """The modules of one runtime. loader(name) -> source, envelope or None. reserved(name) tells a name that is
    not a module's (host or library). evaluate(prepared, bindings) evaluates a module's expression. poll: the
    embedder's, called regularly while finding modules and before each call to the loader."""

    def __init__(self, loader, reserved, evaluate, poll=None):
        if not callable(loader):
            raise TypeError("modules: a loader is a callable name -> source | envelope | None")
        import threading
        self.loader = loader
        self.lock = threading.RLock()    # the runtime holds it while finding and loading (threads: each loads once)
        self.reserved = reserved
        self.evaluate = evaluate
        self.poll = poll
        self.ticks = 0
        self.sources = {}        # name -> source/envelope or None (asked once)
        self.compiled = {}       # name -> prepared expression
        self.loaded = {}         # name -> record
        self.deps = {}           # name -> sorted module names it reads (modules loaded successfully)

    def tick(self):
        self.ticks += 1
        if self.poll is not None and self.ticks % POLL_EVERY == 0:
            self.poll()

    def exists(self, name):
        if name not in self.sources:
            if self.poll is not None:
                self.poll()
            try:
                src = self.loader(name)
            except Fault as f:
                if f.code in ("cancelled", "internal", "module"):
                    raise
                raise module_fault(f"module {name}: the loader failed ({f.code})") from None
            except Exception as ex:      # its text may hold host details (paths): only its kind is reported
                raise module_fault(f"module {name}: the loader failed ({type(ex).__name__})") from None
            if src is not None and not isinstance(src, (str, dict)):
                raise TypeError(f"modules: the loader gave {type(src).__name__} for {name}")
            self.sources[name] = src
        return self.sources[name] is not None

    def compile(self, name):
        e = self.compiled.get(name)
        if e is not None:
            return e
        src = self.sources[name]
        if isinstance(src, str):
            from .parser import parse_module
            from .parser import ParseError
            try:
                ast = parse_module(src)
            except ParseError as ex:
                raise module_fault(f"module {name}: {ex.line}:{ex.col}: {ex.message}")
        else:
            if set(src) != {"lisse", "module"} or not is_version(src["lisse"]):
                raise module_fault(f"module {name}: a module envelope is {{\"lisse\": {VERSION}, \"module\": E}}")
            ast = src["module"]
        try:
            e = prepare(ast)
        except CoreError as ex:
            raise module_fault(f"module {name}: not canonical: {ex}")
        self.compiled[name] = e
        return e

    def plan(self, e, exclude=()):
        """For an expression: {root: binding plan} and the module names it needs. A plan is ("module", name) or
        ("ns", {path: name}) (a namespace: modules under a prefix that is no module itself). Every literal path's
        prefixes are asked of the loader (each trie node once, depth-first, children in name order); a module
        under another module is a conflict."""
        plans, needed = {}, set()
        for root, trie in sorted(free_paths(e, self.tick).items()):
            if root in exclude or self.reserved(root) or not valid_name(root):
                continue
            found = {}
            stack = [(root, trie, None)]          # name, its trie node, the module above it (or None)
            while stack:
                name, kids, above = stack.pop()
                self.tick()
                if self.exists(name):
                    if above is not None:
                        raise module_fault(f"modules {above} and {name} conflict: {above} would hide {name}")
                    found[tuple(name.split("."))] = above = name
                for seg in sorted(kids, reverse=True):
                    stack.append((name + "." + seg, kids[seg], above))
            if (root,) in found:
                plans[root] = ("module", root)
            elif found:
                plans[root] = ("ns", found)
            needed.update(found.values())
        return plans, sorted(needed)

    def bindings(self, plans):
        out = {}
        for root, (kind, info) in plans.items():
            if kind == "module":
                out[root] = self.loaded[info]
            else:
                ns = {}
                for path, name in sorted(info.items()):
                    node = ns
                    for seg in path[1:-1]:
                        node = node.setdefault(seg, {})
                    node[path[-1]] = self.loaded[name]
                out[root] = ns
        return out

    def module(self, name):
        """The record of module `name` (a valid name), found as a program reading the literal path `name` would
        find it: if a prefix of it is a module too (`a` for `a.b`), that is a conflict."""
        parts = name.split(".")
        above = [p for p in (".".join(parts[:i]) for i in range(1, len(parts))) if self.exists(p)]
        if not self.exists(name):
            raise module_fault(f"no module {name}")
        if above:
            raise module_fault(f"modules {above[0]} and {name} conflict: {above[0]} would hide {name}")
        return self.load([name])[0]

    def load(self, names):
        """Load modules (and what they need), depth-first in name order; each once."""
        stack = [(n, None) for n in reversed(names)]
        active, on_path, deps = [], set(), {}
        while stack:
            name, plans = stack.pop()
            if name in self.loaded:
                continue
            if plans is None:
                if name in on_path:
                    cycle = active[active.index(name):] + [name]
                    raise module_fault(f"a dependency cycle: {' -> '.join(cycle)}")
                if not self.exists(name):
                    raise module_fault(f"no module {name}")
                e = self.compile(name)
                plans, needed = self.plan(e)
                deps[name] = needed
                active.append(name)
                on_path.add(name)
                stack.append((name, plans))
                stack.extend((n, None) for n in reversed(needed) if n not in self.loaded)
                continue
            for n in deps[name]:
                if n not in self.loaded:     # it was on the active path when pushed: a cycle
                    cycle = active[active.index(n):] + [n] if n in on_path else [name, n]
                    raise module_fault(f"a dependency cycle: {' -> '.join(cycle)}")
            try:
                rec = self.evaluate(self.compiled[name], self.bindings(plans))
            except Fault as f:
                if f.code in ("cancelled", "internal"):
                    raise
                raise Fault(f.code, f"in module {name}: {f.message}", f.origin)
            if type(rec) is not dict:
                raise module_fault(f"module {name} is not a record of bindings")
            self.loaded[name] = rec
            self.deps[name] = deps[name]      # only now: a module that failed to load isn't reported
            on_path.discard(active.pop())
        return [self.loaded[n] for n in names]
