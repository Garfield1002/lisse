"""Reference frontends for Lisse UX experiences (spec/ux.md §6): a command line and an interactive line interpreter.

Both are thin: they find nodes by path (`ux.resolve`), read views (`ux.view`) and run actions (`ux.perform`), every
one an Extension executed in the given context, so the policy decides every read and every action (and reads are
read-only). An action is found once and that node is run, never found again by its path. Elevation (`#ask`, judged
again with the inputs when it was `#unknown`) goes through the context's `approve` hook: the frontend wraps only the
action's own Extension in `extension.sudo`, so the hook sees what it would approve, and asks (or answers) once.
`confirm: true` actions are confirmed by the frontend itself.

    from lisse import ux
    ux.cli(rt, ctx, experience, sys.argv[1:])           # exit status
    ux.interactive(rt, ctx, experience)                 # until q or EOF
"""

import asyncio
import json
import sys

from .values import Fault, Tagged, NOPAY
from .host import RefValue
from .show import show

RESOLVE = "ux.resolve(e, p)"
VIEW = "ux.view(n, d, p)"
PAGE = "ux.page(n, w, p)"
AVAILABILITY = "ux.availability(a, v)"
PERFORM = "ux.perform(a, v)"
SUDO = "extension.sudo(ux.perform(a, v))"


class Frontend:
    """What both frontends share: reading and acting on one experience for one context."""

    def __init__(self, rt, context, experience, use_async=False):
        self.rt, self.context, self.experience, self.use_async = rt, context, experience, use_async

    def _run(self, src, **values):
        m = self.rt.run(src, dict(values, e=self.experience))
        if self.use_async:
            return asyncio.run(self.rt.execute_async(m, context=self.context))
        return self.rt.execute(m, context=self.context)

    def resolve(self, path):
        """{node, path, rest}: the deepest node along path, stopping at an action."""
        return self._run(RESOLVE, p=list(path))

    def view(self, node, path, depth=1):
        return self._run(VIEW, n=node, p=list(path), d=depth)

    def page(self, collection, path, window):
        """One window of a collection (spec/ux.md §3, ux.page): {total, offset, items: [{key, view, outline, cells}]}."""
        return self._run(PAGE, n=collection, p=list(path), w=window)

    def elevation(self, action, view, values):
        """The action's availability: the view's, or, when that was #unknown or #ask, judged again with its inputs
        (what they make known decides: a rename whose target the policy refuses is #denied, not an approval to ask
        for; an `ask` that came from the action's `requires` stays when the inputs say no more)."""
        a = availability(view)
        if a in ("unknown", "ask"):
            try:
                b = self._run(AVAILABILITY, a=action, v=values).tag
            except Fault:
                b = "unknown"           # perform reports the actual problem
            a = b if a == "unknown" or b == "denied" else a
        return a

    def perform(self, action, values, elevate=False):
        """Run the action node (found once, not found again by its path), elevated when asked."""
        return self._run(SUDO if elevate else PERFORM, a=action, v=values)

    def parse_input(self, inp, text):
        """A value for an input, from text: one of its options (by its text), else read by its type."""
        opts = inp.get("options")
        if isinstance(opts, Tagged) and opts.tag == "ok":
            for o in opts.value:
                if text == text_of(o):
                    return o
        t = inp.get("type_name", "Any")
        if t == "Str":
            return text
        if t in ("Int", "Num"):
            try:
                return int(text) if t == "Int" else _num(float(text))
            except ValueError:
                raise UsageError(f"{inp['name']}: expected {t}, got {text!r}") from None
        if t == "Bool":
            if text in ("true", "yes", "y"):
                return True
            if text in ("false", "no", "n"):
                return False
            raise UsageError(f"{inp['name']}: expected true or false, got {text!r}")
        if t.startswith("Ref<") and t.endswith(">"):
            rtype = t[4:-1].strip('"')
            if rtype and rtype != "Any":
                return RefValue(rtype, text)
        try:                                    # a Lisse expression, evaluated (never executed)
            return self.rt.run(text)
        except Exception as e:
            if t == "Any":                      # an untyped input: text that isn't an expression is that text
                return text
            raise UsageError(f"{inp['name']}: {e}") from None


def _num(x):
    return int(x) if x == x and x not in (float("inf"), float("-inf")) and x == int(x) else x


class UsageError(Exception):
    pass


# ------------------------------------------------------------------------------------------------ rendering

def text_of(v):
    if isinstance(v, str):
        return v
    if isinstance(v, RefValue):
        return v.ref if isinstance(v.ref, str) else show(v)
    return show(v)


def fault_text(e):
    if isinstance(e, dict):
        return f"{e.get('code')}: {e.get('message', '')}".rstrip(": ")
    return show(e)


def availability(view):
    a = view.get("availability")
    return a.tag if isinstance(a, Tagged) else "unknown"


def input_text(i):
    s = f"--{i['name']} {i.get('type_name', 'Any')}"
    if "default" in i:
        s += f"={text_of(i['default'])}"
    elif not i.get("required"):
        s = f"[{s}]"
    return s


def value_lines(v, indent):
    t = text_of(v)
    if isinstance(v, list):
        if not v:
            return ["(none)"]
        return [text_of(x) for x in v]
    return t.split("\n")


def render(view, indent=0, out=None):
    """A view as indented text lines."""
    out = [] if out is None else out
    pad = "  " * indent
    k, title = view["kind"], view["title"]
    if k == "information":
        v = view["value"]
        if v.tag == "err":
            out.append(f"{pad}{title}: ! {fault_text(v.value)}")
        else:
            lines = value_lines(v.value, indent)
            if len(lines) == 1 and not isinstance(v.value, list):
                out.append(f"{pad}{title}: {lines[0]}")
            else:
                out.append(f"{pad}{title}:")
                out.extend(f"{pad}  {line}" for line in lines)
    elif k == "group":
        out.append(f"{pad}{title}")
        ch = view["children"]
        if ch.tag == "some":
            for c in ch.value:
                render(c, indent + 1, out)
    elif k == "collection":
        items = view["items"]
        if items.tag == "none":
            out.append(f"{pad}{title} …")
        elif items.value.tag == "err":
            out.append(f"{pad}{title}: ! {fault_text(items.value.value)}")
        else:
            out.append(f"{pad}{title} ({len(items.value.value)})")
            for it in items.value.value:
                render(it["view"], indent + 1, out)
    elif k == "action":
        a = availability(view)
        flags = " ".join(input_text(i) for i in view["inputs"])
        note = {"allowed": "", "unknown": "", "ask": " (needs approval)", "denied": " (denied)"}[a]
        if view.get("confirm"):
            note += " (confirm)"
        out.append(f"{pad}> {title}{note}" + (f"  {flags}" if flags else ""))
    return out


def plain(v):
    """A view as JSON-ready data: tags as {"$tag": t, "value": v}, references as {"$ref": [type, id]}."""
    if isinstance(v, dict):
        return {k: plain(x) for k, x in v.items()}
    if isinstance(v, list):
        return [plain(x) for x in v]
    if isinstance(v, Tagged):
        return {"$tag": v.tag} if v.value is NOPAY else {"$tag": v.tag, "value": plain(v.value)}
    if isinstance(v, RefValue):
        return {"$ref": [v.type, plain(v.ref)]}
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    return show(v)


# ------------------------------------------------------------------------------------------------ command line

CLI_HELP = """usage: PATH... [--INPUT VALUE ...] [INPUT ...] [--depth N] [--json] [--yes]

A path to a group, collection or information shows it (--depth: how many levels below); a path to an action runs it
with its inputs (--name value, or positionally in order). --yes confirms an action marked confirm."""


class Args:
    """A command line, parsed: path segments (up to the first flag), named inputs, positional words, and the
    frontend's own flags (--depth, --json, --yes). Embedders read `yes` (e.g. to approve elevation)."""

    def __init__(self, argv):
        argv = list(argv)
        self.help = bool(argv) and argv[0] in ("-h", "--help")
        self.words, self.named, self.depth, self.json, self.yes = [], {}, None, False, False
        i = 0
        while i < len(argv):
            a = argv[i]
            if a == "--json":
                self.json = True
            elif a == "--yes":
                self.yes = True
            elif a == "--depth":
                i += 1
                if i >= len(argv) or not argv[i].isdigit():
                    raise UsageError("--depth needs a number")
                self.depth = int(argv[i])
            elif a.startswith("--"):
                name, eq, value = a[2:].partition("=")
                if not eq:
                    i += 1
                    if i >= len(argv):
                        raise UsageError(f"--{name} needs a value")
                    value = argv[i]
                if name in self.named:
                    raise UsageError(f"--{name} given twice")
                self.named[name] = value
            else:
                self.words.append(a)
            i += 1


def parse_args(argv):
    """The command line `cli` would run (a UsageError if it is malformed)."""
    return Args(argv)


def cli(rt, context, experience, argv, out=None, err=None, use_async=False):
    """Run one command line against an experience. Returns the exit status: 0, 1 (a fault) or 2 (usage)."""
    out = out or sys.stdout
    err = err or sys.stderr
    fe = Frontend(rt, context, experience, use_async)
    try:
        return _cli(fe, Args(argv), out)
    except UsageError as e:
        print(f"error: {e}", file=err)
        return 2
    except Fault as f:
        print(f"error: {f.code}: {f.message}", file=err)
        return 1


def _cli(fe, args, out):
    if args.help:
        print(CLI_HELP, file=out)
        return 0
    found = fe.resolve(args.words)             # one walk: every collection on the path is read once
    node, path, positional = found["node"], list(found["path"]), list(found["rest"])
    view = fe.view(node, path, 0 if args.depth is None else args.depth)
    if view["kind"] != "action":
        if args.named:
            raise UsageError(f"{'/'.join(path) or 'the root'} is a {view['kind']}: it takes no inputs")
        if args.depth is None:
            view = fe.view(node, path, 2)
        if args.json:
            print(json.dumps(plain(view), ensure_ascii=False, indent=2), file=out)
        else:
            print("\n".join(render(view)), file=out)
        return 0
    inputs = view["inputs"]
    if len(positional) > len(inputs):
        raise UsageError(f"{view['title']} takes {len(inputs)} inputs, {len(positional)} given")
    values = {}
    for inp, text in zip(inputs, positional):
        values[inp["name"]] = fe.parse_input(inp, text)
    by_name = {inp["name"]: inp for inp in inputs}
    for name, text in args.named.items():
        if name not in by_name:
            raise UsageError(f"{view['title']} has no input {name} (inputs: {', '.join(by_name) or 'none'})")
        if name in values:
            raise UsageError(f"{name} given twice")
        values[name] = fe.parse_input(by_name[name], text)
    missing = [i["name"] for i in inputs if i.get("required") and i["name"] not in values]
    if missing:
        raise UsageError(f"{view['title']} needs {', '.join('--' + m for m in missing)}")
    if view.get("confirm") and not args.yes:
        raise UsageError(f"{'/'.join(path)} ({view['title']}) must be confirmed: add --yes")
    result = fe.perform(node, values, elevate=fe.elevation(node, view, values) == "ask")
    if args.json:
        print(json.dumps(plain(result), ensure_ascii=False, indent=2), file=out)
    elif result is not None:
        print("\n".join(value_lines(result, 0)), file=out)
    return 0


# ------------------------------------------------------------------------------------------------ interactive

INTERACTIVE_HELP = "a number: open it or run it · ..: up · empty: refresh · q: quit"


def interactive(rt, context, experience, input=input, out=None, use_async=False):
    """A line interpreter: shows the current node with its parts numbered; a number opens a group, a collection or
    one of its items, shows an information in full, or runs an action (asking for each input)."""
    out = out or sys.stdout
    fe = Frontend(rt, context, experience, use_async)
    say = lambda s="": print(s, file=out)
    path = []
    while True:
        try:
            found = fe.resolve(path)
            view = fe.view(found["node"], path, 2)
        except Fault as f:
            say(f"! {f.code}: {f.message}")
            if not path:
                return
            path = path[:-1]
            continue
        entries = _entries(view)
        say()
        say(view["title"] + (f"  ({'/'.join(path)})" if path else ""))
        if view["kind"] == "information":
            say("\n".join(render(view)))
        for n, (seg, child) in enumerate(entries, 1):
            lines = render(child)
            if child["kind"] in ("group", "collection"):
                lines = lines[:1]
            say(f"{n:>3}. {lines[0].lstrip()}")
            for line in lines[1:]:
                say(f"     {line}")
        try:
            line = input("> ").strip()
        except EOFError:
            say()
            return
        if line == "q":
            return
        if line == "":
            continue
        if line == "..":
            path = path[:-1]
            continue
        if line in ("?", "help"):
            say(INTERACTIVE_HELP)
            continue
        if not line.isdigit() or not 1 <= int(line) <= len(entries):
            say(f"? {INTERACTIVE_HELP}")
            continue
        seg, child = entries[int(line) - 1]
        if child["kind"] == "action":
            try:
                action = fe.resolve(path + [seg])["node"]
                child = fe.view(action, path + [seg], 0)        # read now: what is confirmed is what runs
            except Fault as f:
                say(f"! {f.code}: {f.message}")
                continue
            _interactive_action(fe, action, child, view["title"], input, say)
        elif child["kind"] == "information":
            say("\n".join(render(child)))
        else:
            path = path + [seg]


def _entries(view):
    """[(path segment, child view)] of a group or collection view."""
    if view["kind"] == "group" and view["children"].tag == "some":
        return [(c["id"], c) for c in view["children"].value]
    if view["kind"] == "collection" and view["items"].tag == "some" and view["items"].value.tag == "ok":
        return [(it["key"], it["view"]) for it in view["items"].value.value]
    return []


def _interactive_action(fe, action, view, where, input, say):
    a = availability(view)
    if a == "denied":
        say(f"! {view['title']} is denied by the policy")
        return
    values = {}
    try:
        for inp in view["inputs"]:
            opts = inp.get("options")
            choices = opts.value if isinstance(opts, Tagged) and opts.tag == "ok" else None
            label = inp.get("title", inp["name"])
            hint = inp.get("type_name", "Any")
            if "default" in inp:
                hint += f", default {text_of(inp['default'])}"
            elif not inp.get("required"):
                hint += ", optional"
            if choices:
                for n, c in enumerate(choices, 1):
                    say(f"     {n}. {text_of(c)}")
            while True:
                text = input(f"  {label} ({hint}): ").strip()
                if text == "" and not inp.get("required"):
                    break
                if choices and text.isdigit() and 1 <= int(text) <= len(choices):
                    values[inp["name"]] = choices[int(text) - 1]
                    break
                try:
                    values[inp["name"]] = fe.parse_input(inp, text)
                    break
                except UsageError as e:
                    say(f"  ! {e}")
        if view.get("confirm"):
            if input(f"  {view['title']} ({where}): are you sure? [y/N] ").strip().lower() not in ("y", "yes"):
                say("  cancelled")
                return
    except EOFError:
        say("  cancelled")
        return
    try:
        result = fe.perform(action, values, elevate=fe.elevation(action, view, values) == "ask")
    except Fault as f:
        say(f"! {f.code}: {f.message}")
        return
    if result is None:
        say("  done")
    else:
        for line in value_lines(result, 0):
            say(f"  {line}")
