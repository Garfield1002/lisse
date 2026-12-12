#!/usr/bin/env python3
"""lsh: a Lisse host and line REPL for the coreutils providers (coreutils/PLAN.md). Standard library only.

    python3 coreutils/lsh.py                          # interactive
    python3 coreutils/lsh.py -c 'cu.cat(ref("File", "/etc/hostname"))'
    python3 coreutils/lsh.py --policy read-only -c '...' -c '...'
    echo 'cu.ls(ref("File", "/tmp"))' | python3 coreutils/lsh.py

Every provider but cu-env is started with only a few safe variables of the host's environment (SAFE_ENV: PATH, HOME,
LANG...), so what a policy hides from env.get can't reach a program through proc.exec, nor be read by cu-fs from its
own /proc/self/environ; cu-env gets it whole (it serves it, under the policy). lsh makes itself not dumpable (Linux,
best effort; the providers do the same), so its /proc/PID/environ is root-only: see harden_process().

It registers every provider binary built under coreutils/target/debug/cu-* (skipping missing or broken ones), loads
lib/ (the module `cu` and the catalogue as `iface`), and evaluates each input as a Lisse program. A result that is an
Extension is executed in the session's context, under the chosen policy:

    allow-all   everything
    read-only   the actions `search` and `*.read` (lib/interfaces.lis's convention); everything else is denied
    ask         reads are allowed; anything else is `auth.ask`, and each program runs inside extension.sudo: you're
                asked y/n once per program, shown what it will do (what Lisse knows before running it)
    ask-each    reads are allowed; you're asked y/n for every other call, with its action and resources

Input lines:
    EXPR                 evaluate (and execute, if it is an Extension); the result is shown, bounded
    let NAME = EXPR;     bind NAME to EXPR's value (not executed) for later lines
    NAME <- EXPR         execute EXPR and bind NAME to its result
    :help  :providers  :caps REF  :policy NAME  :quit
An incomplete input (unbalanced brackets, unexpected end) continues on the next line; an empty line forces it.
Ctrl-C at the prompt clears the input; during an execution it interrupts it (the providers are restarted: the
protocol has no cancel). Ctrl-D / EOF quits.
"""

import argparse
import asyncio
import glob
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import lisse  # noqa: E402
from lisse.sdk import ProcessProvider  # noqa: E402
from lisse.values import Extension  # noqa: E402

LIB = os.path.join(HERE, "lib")
MODULES = {"cu": "cu.lis", "iface": "interfaces.lis"}

READ_ONLY = 'r => if r.action == "search" || ends_with(r.action, ".read") then auth.allow else auth.deny'
ASK = 'r => if r.action == "search" || ends_with(r.action, ".read") then auth.allow else auth.ask'
NEEDS_ARGS = {"git": "needs a repository: --arg git=REPO"}
POLICIES = ("allow-all", "read-only", "ask", "ask-each")

# The environment every provider but cu-env is started with (and so what the programs cu-proc runs inherit): only
# these variables of the host's, so a variable a policy hides from env.get can't reach a program through proc.exec,
# nor cu-fs's own /proc/self/environ (findings/env.md 2). A program that needs more passes it in exec's `env`, where
# the policy sees it. Session(provider_env=...) overrides per provider.
SAFE_ENV = ("PATH", "HOME", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "TERM", "TZ", "USER", "LOGNAME",
            "SHELL", "TMPDIR")
FULL_ENV = {"env"}                  # the providers given the host's whole environment


def harden_process():
    """Make this process not dumpable (Linux: prctl(PR_SET_DUMPABLE, 0)), so its /proc/PID/environ (and mem, maps,
    fd...) are readable by root only: a program cu-proc runs, or a file cu-fs reads, can't read the host's environment
    there (findings/env.md 2). Best effort: returns whether it was done. Side effects: no core dump of this process,
    and no ptrace attach (gdb -p, py-spy, strace -p) without CAP_SYS_PTRACE. A process exec'd afterwards is dumpable
    again (execve resets it)."""
    if not sys.platform.startswith("linux"):
        return False
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        return libc.prctl(4, ctypes.c_ulong(0), ctypes.c_ulong(0), ctypes.c_ulong(0), ctypes.c_ulong(0)) == 0
    except Exception:                                        # no libc, no prctl: stay as is
        return False


def safe_env(environ=None):
    environ = os.environ if environ is None else environ
    return {k: environ[k] for k in SAFE_ENV if k in environ}


# The module `cum` ("mixed"): cu.lis with some of its building blocks replaced by cu-utils' native operations
# (spec/composition.md §6), so Lisse pipelines run over native pieces: (anchor line in cu.lis, the definitions put
# before it). Lisse folds the streams utils.open hands over (head, tail, wc, grep), cat and diff work on what
# utils.content read, find/tree/du/grep_tree work on utils.walk's entries, grep_tree's grep and cp_r's cp are native.
MIXED = (
    ("// the whole content as Bytes", "let open = r => utils.open({of: r});"),
    ("// the content as text", "let content = r => utils.content({of: r});"),
    ("// every entry under r whose name contains", "let walk_lisse = walk;\n"
     "let walk = (r, depth, opts) => if depth == 0 && !has(opts, \"via\")\n"
     "  then utils.walk({of: r, max_depth: opts?.max_depth ?? 64}) else walk_lisse(r, depth, opts);"),
    ("// lines containing pattern in every file", "let grep = (r, pattern, invert = false) =>\n"
     "  utils.grep({of: r, pattern: pattern, invert: invert, fixed: true});"),
    ("// copy src into the container `into`", "let cp = (src, dst) => utils.cp({src: src, dst: dst});"),
)


def mixed_source(cu_source):
    """cu.lis's source with MIXED's definitions inserted (each anchor must be there: a moved anchor fails loudly)."""
    out = cu_source
    for anchor, defs in MIXED:
        i = out.find("\n" + anchor)
        if i < 0:
            raise ValueError(f"lib/cu.lis has no line {anchor!r} (lsh.MIXED)")
        out = out[:i + 1] + "// (cum: native)\n" + defs + "\n" + out[i + 1:]
    return out


def lib_loader(name):
    """The coreutils library as modules: `cu` (lib/cu.lis), `iface` (lib/interfaces.lis), `cum` (cu.lis over native
    pieces: MIXED), and any other lib/NAME.lis by its name (`cun`: cu's functions run by cu-utils)."""
    if name == "cum":
        return mixed_source(lib_loader("cu"))
    f = MODULES.get(name)
    if f is None and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) and name != "interfaces":
        f = name + ".lis"
    path = os.path.join(LIB, f) if f else None
    if path and os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    return None


def is_read(action):
    return action == "search" or action.endswith(".read")


class Session:
    """A runtime with the providers registered, a context, and the bindings made by earlier lines."""

    def __init__(self, policy="allow-all", bin_dir=None, provider_args=None, extra=(), prefer=(),
                 ask=None, out=None, err=None, show_limit=4000, quiet=False, provider_stderr=None,
                 provider_env=None, harden=True):
        self.bin_dir = bin_dir or os.path.join(HERE, "target", "debug")
        self.provider_args = provider_args or {}
        self.extra = list(extra)                 # in-process providers (factories), e.g. the mocks
        self.prefer = list(prefer)
        self.ask = ask or self._ask_tty          # (question) -> bool
        self.out, self.err = out or sys.stdout, err or sys.stderr
        self.show_limit, self.quiet = show_limit, quiet
        self.provider_stderr = provider_stderr       # where the providers' stderr goes (None: this process's)
        self.provider_env = dict(provider_env or {})   # provider name -> its environment (None: the host's, whole)
        self.hardened = harden_process() if harden else False   # process-wide, and never undone
        self.values = {}
        self._answers = {}
        self.policy_name = policy
        self.procs = []
        self.skipped = []
        self.start()

    # --------------------------------------------------------------------------------------- set-up
    def start(self):
        self.rt = lisse.Runtime(modules=lib_loader)
        self.procs, self.skipped = [], []
        for path in sorted(glob.glob(os.path.join(self.bin_dir, "cu-*"))):
            name = os.path.basename(path)[3:]
            if not os.access(path, os.X_OK) or "." in name:
                continue
            if name in NEEDS_ARGS and not self.provider_args.get(name):
                self.skipped.append((name, NEEDS_ARGS[name]))
                continue
            argv = [path] + list(self.provider_args.get(name, []))
            try:
                env = self.provider_env[name] if name in self.provider_env else (
                    None if name in FULL_ENV else safe_env())
                p = ProcessProvider(argv, stderr=self.provider_stderr, env=env)
            except Exception as ex:                 # a placeholder that crashes, a binary from another platform
                self.skipped.append((name, f"{type(ex).__name__}: {ex}"))
                continue
            try:
                self.rt.register(p)
            except Exception as ex:
                p.close()
                self.skipped.append((name, f"{type(ex).__name__}: {ex}"))
                continue
            self.procs.append(p)
        for make in self.extra:
            self.rt.register(make())
        for iface, rtype, pid in self.prefer:
            self.rt.prefer(iface, rtype, pid)
        self.set_policy(self.policy_name)

    def close(self):
        for p in self.procs:
            p.close()
        self.procs = []

    def restart(self):
        self.close()
        self.start()

    def set_policy(self, name):
        if name not in POLICIES:
            raise ValueError(f"policy is one of {', '.join(POLICIES)}")
        self.policy_name = name
        if name == "allow-all":
            policy = "auth.allow_all"
        elif name == "read-only":
            policy = READ_ONLY
        elif name == "ask":
            policy = ASK
        else:
            def policy(request):
                if is_read(request["action"]):
                    return "allow"
                res = ", ".join(f'{r.type} {r.ref}' for r in request["resources"]) or "no resource"
                q = f"{request['operation']} ({request['action']}) on {res}?"
                # every read and write of a stream is decided again (so revoking stops it at once): one answer
                # per question and program, or a cp would ask once per chunk
                if q not in self._answers:
                    self._answers[q] = self.ask(q)
                return "allow" if self._answers[q] else "deny"
        self.ctx = self.rt.create_context("lsh", policy, approve=self._approve)

    def _approve(self, request):
        eff = request.get("effects") or {}
        known = [e.get("cmd") for e in eff.get("known", [])]
        what = ", ".join(str(k) for k in known) or "nothing known in advance"
        more = " (and more, decided by results)" if eff.get("dynamic") else ""
        return self.ask(f"allow the calls this program may ask for? first: {what}{more}")

    def _ask_tty(self, question):
        try:
            tty = open("/dev/tty", "r+")
        except OSError:
            self.err.write(f"lsh: would ask, but there is no terminal: refused ({question})\n")
            return False
        with tty:
            tty.write(f"lsh: {question} [y/N] ")
            tty.flush()
            return tty.readline().strip().lower() in ("y", "yes")

    # ------------------------------------------------------------------------------------- evaluation
    def evaluate(self, src):
        """Evaluate one input; returns (value, executed). Raises Fault / ParseError."""
        m = re.fullmatch(r"\s*let\s+([A-Za-z_][A-Za-z0-9_]*)\s*=(.*);\s*", src, re.S)
        if m and not m.group(2).strip().startswith("="):
            v = self.rt.run(m.group(2), values=self.values)
            self.values[m.group(1)] = v
            return v, False
        m = re.fullmatch(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*<-(.*)", src, re.S)
        if m:
            v = self.run(m.group(2).strip().rstrip(";"))
            self.values[m.group(1)] = v
            return v, True
        v = self.rt.run(src, values=self.values)
        if isinstance(v, Extension):
            return self.execute(v), True
        return v, False

    def run(self, src):
        v = self.rt.run(src, values=self.values)
        return self.execute(v) if isinstance(v, Extension) else v

    def execute(self, m):
        self._answers = {}
        if self.policy_name == "ask":
            m = self.rt.call(self.rt.run("m => extension.sudo(m)"), m)
        return asyncio.run(self.rt.execute_async(m, context=self.ctx))

    def show(self, v):
        return lisse.show(v, limit=self.show_limit)

    # ------------------------------------------------------------------------------------------ commands
    def command(self, line):
        parts = line.split(None, 1)
        cmd, arg = parts[0], parts[1] if len(parts) > 1 else ""
        if cmd in (":q", ":quit", ":exit"):
            raise EOFError
        if cmd == ":help":
            self.out.write(__doc__.split("Input lines:", 1)[1].split("An incomplete", 1)[0])
        elif cmd == ":providers":
            for p in self.rt.providers.values():
                ops = sorted(p.effects) + sorted(p.pures)
                types = sorted(p.resource_types)
                self.out.write(f"{p.namespace:10} {p.id}  types: {', '.join(types) or '-'}  ops: {len(ops)}\n")
            for name, why in self.skipped:
                self.out.write(f"{name:10} skipped: {why}\n")
        elif cmd == ":caps":
            self.out.write(self.show(self.run(f"cu.caps({arg})")) + "\n")
        elif cmd == ":policy":
            self.set_policy(arg.strip())
            self.out.write(f"policy: {self.policy_name}\n")
        else:
            self.out.write(f"unknown command {cmd} (:help)\n")

    def one(self, src):
        """Evaluate one complete input and print its result or its fault. Returns True on success."""
        try:
            if src.lstrip().startswith(":"):
                self.command(src.strip())
                return True
            v, _ = self.evaluate(src)
            if not self.quiet or v is not None:
                self.out.write(self.show(v) + "\n")
            self.out.flush()
            return True
        except lisse.Fault as f:
            self.err.write(f"fault {f.code}: {f.message}\n")
        except lisse.ParseError as e:
            self.err.write(f"parse error {e}\n")
        except ValueError as e:
            self.err.write(f"lsh: {e}\n")
        self.err.flush()
        return False


def incomplete(src):
    """Whether src is an unfinished input: its brackets are open, or it parses to an unexpected end."""
    depth, quote, i = 0, None, 0
    while i < len(src):
        c = src[i]
        if quote:
            if c == "\\":
                i += 1
            elif c == quote:
                quote = None
        elif c in "\"'":
            quote = c
        elif c == "/" and src[i:i + 2] == "//":
            j = src.find("\n", i)
            i = len(src) if j < 0 else j
            continue
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        i += 1
    if depth > 0:
        return True
    s = src.strip()
    if s.startswith(":"):
        return False
    m = re.fullmatch(r"\s*let\s+[A-Za-z_][A-Za-z0-9_]*\s*=(.*);\s*", src, re.S)
    body = m.group(1) if m else re.sub(r"^\s*[A-Za-z_][A-Za-z0-9_]*\s*<-", "", src)
    try:
        lisse.parse(body)
    except lisse.ParseError as e:
        return "end of input" in str(e)
    return False


def repl(session, inp=None, interactive=True):
    inp = inp or sys.stdin
    ok = True
    buf = []
    while True:
        try:
            if interactive:
                line = input("... " if buf else "lsh> ")
            else:
                line = inp.readline()
                if not line:
                    raise EOFError
                line = line.rstrip("\n")
        except EOFError:
            if buf:
                ok = session.one("\n".join(buf)) and ok
            if interactive:
                session.out.write("\n")
            return ok
        except KeyboardInterrupt:
            session.out.write("\n")
            buf = []
            continue
        if not buf and not line.strip():
            continue
        if not buf and line.strip().startswith("//"):
            continue
        buf.append(line)
        src = "\n".join(buf)
        if line.strip() and incomplete(src):
            continue
        buf = []
        try:
            ok = session.one(src) and ok
        except KeyboardInterrupt:
            session.err.write("\ninterrupted: restarting the providers (the protocol has no cancel)\n")
            session.restart()
            ok = False
        except EOFError:
            return ok


def parse_args(argv):
    ap = argparse.ArgumentParser(description="a Lisse host and REPL for the coreutils providers")
    ap.add_argument("-c", dest="commands", action="append", default=[], help="evaluate this input (repeatable)")
    ap.add_argument("--policy", default="allow-all", choices=POLICIES)
    ap.add_argument("--bin", dest="bin_dir", default=None, help="where the cu-* binaries are")
    ap.add_argument("--arg", action="append", default=[], metavar="NAME=ARG",
                    help="an argument for provider cu-NAME (repeatable), e.g. --arg git=/path/to/repo")
    ap.add_argument("--prefer", action="append", default=[], metavar="INTERFACE,TYPE,PROVIDER_ID")
    ap.add_argument("--mock", action="store_true", help="also register the in-process mock providers")
    ap.add_argument("--yes", action="store_true", help="answer every ask with yes (non-interactive use)")
    ap.add_argument("--no", action="store_true", help="answer every ask with no")
    ap.add_argument("--limit", type=int, default=4000, help="about how many characters of a result to show")
    return ap.parse_args(argv)


def main(argv=None):
    a = parse_args(sys.argv[1:] if argv is None else argv)
    pargs = {}
    for x in a.arg:
        name, _, val = x.partition("=")
        pargs.setdefault(name, []).append(val)
    extra = []
    if a.mock:
        sys.path.insert(0, os.path.join(HERE, "tests"))
        import mock_provider
        extra = [mock_provider.make_mock, mock_provider.make_kv]
    ask = (lambda q: True) if a.yes else (lambda q: False) if a.no else None
    prefer = [tuple(p.split(",", 2)) for p in a.prefer]
    s = Session(a.policy, a.bin_dir, pargs, extra, prefer, ask=ask, show_limit=a.limit)
    try:
        if a.commands:
            ok = True
            for c in a.commands:
                ok = s.one(c) and ok
            return 0 if ok else 1
        interactive = sys.stdin.isatty()
        if interactive:
            try:
                import readline  # noqa: F401  (line editing and history, when available)
            except ImportError:
                pass
            names = ", ".join(sorted(p.namespace for p in s.rt.providers.values())) or "none"
            print(f"lsh: providers {names}; policy {s.policy_name}; :help for help")
        return 0 if repl(s, interactive=interactive) else 1
    finally:
        s.close()


if __name__ == "__main__":
    sys.exit(main())
