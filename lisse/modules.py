"""Modules (spec/modules.md): records of top-level bindings, resolved through a loader the embedder supplies.

A program's free names that are neither its own values, the host's, nor the standard library's are looked up as
modules: `foo` is the module `foo`; `a.b.f` (a literal path) may be the module `a.b`. Dependencies are found the same
way in each module, loaded first (depth-first, in name order), each once per runtime; a cycle is refused. Loading
evaluates the module's expression: pure, so a module may build plans but never runs them.
"""

import os
import re

from .values import Fault
from .core import Global, prepare, CoreError, VERSION

NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def module_fault(msg):
    return Fault("module", msg)


def valid_name(name):
    """A module name: identifiers joined by dots (a, a.b)."""
    from .syntax import KEYWORDS
    from .core import SPECIAL
    return type(name) is str and all(NAME.match(s) and s not in KEYWORDS and s not in SPECIAL and s != "_"
                                     for s in name.split("."))


# --------------------------------------------------------------------------------------------------- loaders

class DictLoader:
    """Modules from a dict: name -> surface source (str) or a module envelope {"lisse": 1, "module": E}."""

    def __init__(self, modules):
        self.modules = dict(modules)

    def __call__(self, name):
        return self.modules.get(name)


class DirectoryLoader:
    """Modules from a directory: `a.b` is ROOT/a/b.lisse. Only names made of identifiers are looked up, and a file
    that resolves (through links) outside ROOT is refused: a program can't name a path."""

    def __init__(self, root):
        self.root = os.path.realpath(root)

    def __call__(self, name):
        if not valid_name(name):
            return None
        path = os.path.join(self.root, *name.split(".")) + ".lisse"
        real = os.path.realpath(path)
        if os.path.commonpath([real, self.root]) != self.root or not os.path.isfile(real):
            return None
        with open(real, encoding="utf-8") as f:
            return f.read()


# ------------------------------------------------------------------------------------------------- discovery

def _get_head(x):
    return type(x) is Global and str.__str__(x) in ("get", "lisse:get")


def free_paths(e):
    """{root: {path tuples}} for a prepared expression: every free (Global) name, with the literal field paths read
    from it (`a.b.c` gives (a,), (a, b), (a, b, c))."""
    out = {}
    work = [e]
    while work:
        x = work.pop()
        t = type(x)
        if t is Global:
            out.setdefault(str.__str__(x), set()).add((str.__str__(x),))
        elif t is list:
            if x and x[0] == "quote":
                continue
            if len(x) == 3 and _get_head(x[0]):
                path = _path(x)
                if path is not None:
                    out.setdefault(path[0], set()).add(path)
            work.extend(x)
        elif t is dict:
            work.extend(x.values())
    return out


def _path(x):
    keys = []
    while type(x) is list and len(x) == 3 and _get_head(x[0]):
        k = x[2]
        if not (type(k) is list and len(k) == 2 and k[0] == "quote" and type(k[1]) is str):
            return None
        keys.append(k[1])
        x = x[1]
    if type(x) is not Global:
        return None
    return (str.__str__(x),) + tuple(reversed(keys))


# -------------------------------------------------------------------------------------------------- resolver

class Modules:
    """The modules of one runtime. loader(name) -> source, envelope or None. reserved(name) tells a name that is
    not a module's (host or library). evaluate(prepared, bindings) evaluates a module's expression."""

    def __init__(self, loader, reserved, evaluate):
        if not callable(loader):
            raise TypeError("modules: a loader is a callable name -> source | envelope | None")
        self.loader = loader
        self.reserved = reserved
        self.evaluate = evaluate
        self.sources = {}        # name -> source/envelope or None (asked once)
        self.compiled = {}       # name -> prepared expression
        self.loaded = {}         # name -> record
        self.deps = {}           # name -> sorted module names it reads

    def exists(self, name):
        if name not in self.sources:
            src = self.loader(name)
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
            from .desugar import parse_module
            from .syntax import ParseError
            try:
                ast = parse_module(src)
            except ParseError as ex:
                raise module_fault(f"module {name}: {ex.line}:{ex.col}: {ex.message}")
        else:
            if set(src) != {"lisse", "module"} or type(src["lisse"]) is not int or src["lisse"] != VERSION:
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
        ("ns", {path: name}) (a namespace: modules under a prefix that is no module itself)."""
        plans, needed = {}, set()
        for root, paths in sorted(free_paths(e).items()):
            if root in exclude or self.reserved(root) or not valid_name(root):
                continue
            found = {}
            for path in sorted(paths, key=lambda p: (len(p), p)):
                hits = [".".join(path[:i]) for i in range(1, len(path) + 1) if self.exists(".".join(path[:i]))]
                if len(hits) > 1:
                    raise module_fault(f"modules {' and '.join(hits)} conflict: {hits[0]} would hide {hits[1]}")
                if hits:
                    found[tuple(hits[0].split("."))] = hits[0]
            if (root,) in found:
                plans[root] = ("module", root)
                needed.add(root)
            elif found:
                subs = {p: n for p, n in found.items()}
                for p in subs:      # a namespace's modules can't sit under one another (checked per path above)
                    for q in subs:
                        if p != q and q[:len(p)] == p:
                            raise module_fault(f"modules {'.'.join(p)} and {'.'.join(q)} conflict")
                plans[root] = ("ns", subs)
                needed.update(subs.values())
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

    def load(self, names):
        """Load modules (and what they need), depth-first in name order; each once."""
        stack = [(n, None) for n in reversed(names)]
        active = []
        while stack:
            name, plans = stack.pop()
            if name in self.loaded:
                continue
            if plans is None:
                if name in active:
                    cycle = active[active.index(name):] + [name]
                    raise module_fault(f"a dependency cycle: {' -> '.join(cycle)}")
                if not self.exists(name):
                    raise module_fault(f"no module {name}")
                e = self.compile(name)
                plans, needed = self.plan(e)
                self.deps[name] = needed
                active.append(name)
                stack.append((name, plans))
                stack.extend((n, None) for n in reversed(needed) if n not in self.loaded)
                continue
            for n in self.deps[name]:
                if n not in self.loaded:     # it was on the active path when pushed: a cycle
                    cycle = active[active.index(n):] + [n] if n in active else [name, n]
                    raise module_fault(f"a dependency cycle: {' -> '.join(cycle)}")
            try:
                rec = self.evaluate(self.compiled[name], self.bindings(plans))
            except Fault as f:
                if f.code in ("cancelled", "internal"):
                    raise
                raise Fault(f.code, f"in module {name}: {f.message}")
            if type(rec) is not dict:
                raise module_fault(f"module {name} is not a record of bindings")
            self.loaded[name] = rec
            active.pop()
        return [self.loaded[n] for n in names]
