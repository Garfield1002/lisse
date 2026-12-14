"""The notes app's experience (experience.lis) through the reference frontends of lisse/ux.py (spec/ux.md §6).

    python3 examples/notes/app.py                               interactive
    python3 examples/notes/app.py all                           every note, two levels deep
    python3 examples/notes/app.py all pizza tag --tag recipes   run an action
    python3 examples/notes/app.py all pizza delete --yes        deleting asks for approval: --yes gives it
    python3 examples/notes/app.py --as client all pizza         another policy (policies.lis): delete is denied
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(os.path.dirname(HERE)), HERE]
from lisse import ux            # noqa: E402
from lisse.show import show     # noqa: E402
import server                   # noqa: E402


def what(request):
    """The invocations an elevation would cover, as the approve hook receives them (spec/extension.md §3)."""
    effects = request.get("effects", {})
    lines = [f"{k['cmd']} {show(k.get('args', {}))}" for k in effects.get("known", [])]
    return lines + (["and what they lead to"] if effects.get("dynamic") else [])


def main(argv, input=input, out=None):
    who = "owner"
    if argv[:1] == ["--as"]:
        if len(argv) < 2:
            print("--as needs a policy name (owner, client)", file=sys.stderr)
            return 2
        who, argv = argv[1], argv[2:]
    rt = server.runtime()
    if argv:        # one command: approval (sudo) is given by --yes, nothing is asked
        try:
            yes = ux.parse_args(argv).yes
        except ux.UsageError:
            yes = False                 # cli reports it
        ctx = rt.create_context("alice", f"policies.{who}", approve=lambda request: yes)
        return ux.cli(rt, ctx, rt.run("experience.app"), argv, out=out)

    def approve(request):
        for line in what(request):
            print(f"    {line}", file=out or sys.stdout)
        return input("  approve elevation (sudo) for these? [y/N] ").strip().lower() in ("y", "yes")
    ctx = rt.create_context("alice", f"policies.{who}", approve=approve)
    ux.interactive(rt, ctx, rt.run("experience.app"), input=input, out=out)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
