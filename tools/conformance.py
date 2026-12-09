"""The cross-runtime conformance suite (conformance/*.json): run a case through the Python implementation, and
freeze what it gives.

A case is {"src": surface source} with, optionally, "env" ({name: V}, value encodings without the envelope),
"host" (a name in the file's "hosts"), "execute" (run the resulting plan), "caller", "effects" (max_effects),
"modules" ({name: {"src": module source}}), "note". Frozen by this tool, from Python:
  "core"          the canonical AST of src (absent when src doesn't parse); modules get "core" too;
  "value"         the result's encoding (spec/values.md), or
  "fault"         its fault code, or
  "parse_error"   (given by hand) a fragment of the parse error's message: such a case has no core;
  "trace"         for a host case: [[command, "ok" | fault code]] in invocation order.
Hosts (fixture_host's format) get "types": {command: {"input": V, "output": V}}, the declared types encoded, so an
evaluator without the parser can build them.

    python3 tools/conformance.py           check: Python still gives every frozen result (exit 1 if not)
    python3 tools/conformance.py --update  rewrite the frozen fields from Python
"""

import glob
import json
import os
import sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
import lisse  # noqa: E402
from lisse.host import fixture_host  # noqa: E402
from lisse.desugar import parse_module  # noqa: E402

DIR = os.path.join(ROOT, "conformance")
STEP_CAP = 4000          # polls (of POLL_EVERY steps each): a case past it is too slow for the suite
FROZEN = ("core", "value", "fault", "trace")


MAX_CASE = 20000         # characters of JSON: a case past it is too big for the suite
MAX_DEPTH = 200


def _too_deep(j):
    work = [(j, 0)]
    while work:
        x, d = work.pop()
        if d > MAX_DEPTH:
            return True
        if isinstance(x, list):
            work.extend((y, d + 1) for y in x)
        elif isinstance(x, dict):
            work.extend((y, d + 1) for y in x.values())
    return False


CAP_MESSAGE = "the conformance step cap"


class TooSlow(Exception):
    pass


def files():
    return sorted(glob.glob(os.path.join(DIR, "*.json")))


def load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write(path, d):
    with open(path, "w", encoding="utf-8") as f:
        f.write('{"about": ' + json.dumps(d["about"], ensure_ascii=False) + ',\n')
        if d.get("hosts"):
            f.write(' "hosts": ' + json.dumps(d["hosts"], ensure_ascii=False, sort_keys=True) + ',\n')
        f.write(' "cases": [\n' + ',\n'.join('  ' + json.dumps(c, ensure_ascii=False) for c in d["cases"]) +
                '\n ]}\n')


def host_types(spec):
    """{command: {input, output}}: the declared types, encoded."""
    h = fixture_host(spec)
    rt = lisse.Runtime(h)
    out = {}
    for name, (cmd, _) in sorted(h.commands.items()):
        out[name] = {"input": rt.encode(cmd.input)["value"], "output": rt.encode(cmd.output)["value"]}
    return out


def run(case, hosts):
    """-> the frozen fields for a case (from Python)."""
    out = {}
    if "parse_error" in case:
        try:
            lisse.parse(case["src"])
        except lisse.ParseError as e:
            return {"parse_error_got": e.message}
        return {"parse_error_got": None}
    if "src" in case:
        core = lisse.parse(case["src"])
        out["core"] = core
    else:
        core = case["core"]             # a canonical-only case: its core is given, not frozen
    polls = [0]

    def poll():
        polls[0] += 1
        if polls[0] > STEP_CAP:
            raise lisse.Fault("cancelled", CAP_MESSAGE)    # fatal: nothing in Lisse catches it
    host = fixture_host(hosts[case["host"]]) if "host" in case else None
    mods = {}
    for name, m in sorted((case.get("modules") or {}).items()):
        mods[name] = {"lisse": 1, "module": parse_module(m["src"])}
    rt = lisse.Runtime(host, poll=poll, modules=lisse.DictLoader(mods) if mods else None)
    try:
        env = {k: rt.decode({"lisse": 1, "value": v}) for k, v in (case.get("env") or {}).items()}
        v = rt.evaluate(core, env)
        if case.get("execute"):
            v = rt.execute(v, case.get("caller"), max_effects=case.get("effects"))
        out["value"] = rt.encode(v)
    except lisse.Fault as f:
        if f.code == "cancelled" and f.message == CAP_MESSAGE:
            raise TooSlow()
        out["fault"] = f.code
    if host is not None:
        out["trace"] = [[t["cmd"], "ok" if t["ok"] else t["result"]] for t in host.trace]
    return out


def label(case):
    return case["src"][:100] if "src" in case else json.dumps(case["core"])[:100]


def module_cores(case):
    return {n: parse_module(m["src"]) for n, m in (case.get("modules") or {}).items()}


def update():
    for path in files():
        d = load(path)
        for name, spec in (d.get("hosts") or {}).items():
            spec["types"] = host_types(spec)
        keep = []
        for case in d["cases"]:
            for k in FROZEN:
                if k != "core" or "src" in case:
                    case.pop(k, None)
            try:
                got = run(case, d.get("hosts") or {})
            except TooSlow:
                print(f"dropped (too slow): {label(case)}", file=sys.stderr)
                continue
            if "parse_error_got" in got:
                if got["parse_error_got"] is None or case["parse_error"] not in got["parse_error_got"]:
                    raise SystemExit(f"{path}: expected a parse error {case['parse_error']!r}: {case['src']}")
            else:
                case.update(got)
                for n, c in module_cores(case).items():
                    case["modules"][n]["core"] = c
                if len(lisse.dumps(case)) > MAX_CASE or _too_deep(case):
                    print(f"dropped (too big): {label(case)}", file=sys.stderr)
                    continue
            keep.append(case)
        d["cases"] = keep
        write(path, d)
        print(f"{os.path.basename(path)}: {len(keep)} cases")


def check():
    bad = 0
    n = 0
    for path in files():
        d = load(path)
        for case in d["cases"]:
            n += 1
            for problem in check_case(case, d.get("hosts") or {}):
                bad += 1
                print(f"{os.path.basename(path)}: {label(case)}: {problem}")
    print(f"{n} cases, {bad} problems")
    return bad == 0


def check_case(case, hosts):
    try:
        got = run(case, hosts)
    except TooSlow:
        return ["too slow"]
    if "parse_error" in case:
        g = got["parse_error_got"]
        return [] if g is not None and case["parse_error"] in g else [f"expected a parse error, got {g}"]
    problems = []
    for k in FROZEN:
        if k == "core" and "src" not in case:
            continue
        if lisse.dumps(case.get(k)) != lisse.dumps(got.get(k)):
            problems.append(f"{k}: frozen {json.dumps(case.get(k))[:200]}, got {json.dumps(got.get(k))[:200]}")
    for n, c in module_cores(case).items():
        if case["modules"][n].get("core") != c:
            problems.append(f"module {n}: the frozen core differs")
    return problems


if __name__ == "__main__":
    if "--update" in sys.argv:
        update()
    else:
        sys.exit(0 if check() else 1)
