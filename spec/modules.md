# Lisse modules

Status: stage 5 (2026-12-09). Implemented by `lisse/modules.py` (resolution, loaders), `Parser.module` in
`lisse/parser.py` (surface), and `Runtime(modules=...)` (spec §34–§37).

## 1. A module is a record

A module's source (`NAME.lis`) is a sequence of top-level `let` and `letrec` declarations, each ending with `;`,
and nothing else. Its value is the **record of every name it binds at top level** (the last binding of a name
wins). There are no export declarations and no visibility modifiers: all top-level bindings are public, and private
helpers are expressed by lexical scope:

```lisse
let calculate = (
    let helper = x => x * 2;
    x => helper(x) + 1
);
```

exports only `calculate` (encapsulation by scope is a language convenience, not a security boundary).

**Canonical form.** A module lowers to an ordinary canonical expression: the declarations nested as `let` /
`letrec` (or `match`, for a pattern), ending in the record of the names:

```lisse
let foo = x => x * 2;
let bar = x => foo(x) + 1;
```

is

```json
["let", {"foo": ["fn", ["x"], ["mul", "x", 2]]},
  ["let", {"bar": ["fn", ["x"], ["add", ["foo", "x"], 1]]}, {"bar": "bar", "foo": "foo"}]]
```

A module envelope is `{"lisse": 1, "module": E}`, E evaluating to a record. A loader may supply either surface
source or an envelope. The declarations are read as a flat list, so a module may have any number of them (the
source size limit, 65536 characters, still applies to surface source).

## 2. Aliases are ordinary bindings

There is no import statement. A module is referred to by its name, and an alias is a `let`:

```lisse
let foo = foo.foo;         // the module foo's field foo; the new binding shadows the module's name
let result = foo(21);
```

works because `let` evaluates its initializer before introducing its name. As top-level bindings, aliases are
exported too. Modules are values: `let ops = foo; ops.bar(1)`.

## 3. Resolution

Name resolution (spec/core.md §4) is: local bindings, then the evaluation's own values, the host's environment,
the standard library. **Modules fill in the free names that remain**, through a **loader** the embedder gives the
runtime: `loader(name) -> source | envelope | None`. Lisse code has no other access to files, URLs or packages.

* **Qualified names.** A module name is identifiers joined by dots (`a`, `a.b.c`), at most 1024 characters. A free
  name `a` used with a literal path (`a.b.f`) may be the module `a`, or the module `a.b`: for each path the program
  writes, every prefix is asked of the loader. If one is a module, the path goes through it; if two are (both `a`
  and `a.b`), that is a **conflict** and loading fails (fault `module`). When `a` itself is no module, `a` is bound
  to a namespace record holding the modules under it that the program names by a literal path (`a.b`, `a.c.d`): a
  namespace used only as a value (`let m = a; m.b`) is not resolved, so bind the module instead (`let m = a.b`).
* **Where a path stops.** A literal path is the free name followed by its literal keys, up to the first key that is
  not a valid name segment (an identifier that is no keyword or `_`) or that would make the name longer than 1024
  characters. The keys after it are ordinary field reads, never part of a module name: `a["b c"].f` asks only for
  `a`, and `a.b["x.y"]` only for `a` and `a.b`, so a loader only ever receives valid module names.
* **A namespace holds only what is named.** The namespace record is built from the literal paths of the whole
  program: with only the module `a.b`, `[a.b.f, a.x]` binds `a` to `{b: ...}`, so `a.x` is the fault `no_field`,
  while `a.x` alone leaves `a` unbound (no module under it is named), the fault `unbound`.
* **Precedence.** A name that is one of the evaluation's values, a host name or a standard-library name is never a
  module: a module named `map` can't be reached (and `load_module("map")` is refused).
* **Missing modules.** A free name no loader knows stays unbound: reaching it is the fault `unbound`, at run time
  (so a branch never taken doesn't need it).
* **Discovery.** A module's dependencies are found the same way, in its own expression.
* **Initialization order.** Dependencies are loaded depth-first, in name order, before the module that reads them.
  Each module is loaded **once per runtime** (its identity is its name; every reader gets the same record).
* **Cycles.** A module that needs itself, directly or through others, is refused (fault `module`, naming the
  cycle). Recursion *within* a module is ordinary `letrec`.
* **Purity.** Loading evaluates the module's expression and nothing else. A module may build and export plans;
  loading never runs them.

Faults while loading: `module` for resolution problems (no such module when loading by name, a parse error, an
envelope that isn't one, a module that isn't a record, a conflict, a cycle, a loader that fails); a fault raised by
the module's own code keeps its code, with the module named in the message. These reach the embedder: module loading happens before the
program runs, so `attempt` doesn't see them.

## 4. Loaders

* `lisse.DictLoader({name: source_or_envelope})`.
* `lisse.DirectoryLoader(root)`: `a.b` is `root/a/b.lis`. Only names made of identifiers are looked up (so a name
  can't be a path), and a file that resolves outside `root` (a link) is refused.
  A file that can't be read (permissions, not UTF-8) is the fault `module`, naming the module, not the file's
  path. At most 65537 characters are read: past the source limit, the parse fails without reading the rest.
* Any callable: a host may serve registered plugin modules, a package store, ...

A loader that raises is the fault `module`, naming the module and the kind of error but not its text (which may
hold host paths); a fault it raises with the code `cancelled`, `internal` or `module` is passed on as it is. The
embedder's poll (spec/core.md §9) is called before each call to the loader, and regularly while a program's paths
are read.

`Runtime.load_module(name)` returns a module's record. It finds the module as a program reading the literal path
`name` would: if a prefix of `name` is a module too (`a` for `a.b`), that is a conflict. `Runtime.module_dependencies()`
gives `{name: [modules it reads]}` for the modules loaded successfully so far (not one whose loading failed).

## 5. Not decided yet

* Versions: a module's identity is its name in one runtime. Versions, and a package manifest describing
  dependency resolution and registration requirements, are left to a later stage (docs/dev/OPEN-QUESTIONS.md).
* Encoding: a closure reading a module captures its record (spec/values.md §7).
