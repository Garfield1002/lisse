"""Write each fixture's parsed core next to its source ("core"), so evaluators without the parser (JS) can run it.
Run after changing the parser or a fixture: python3 tools/freeze.py. tests/test_conformance.py checks they agree."""

import glob
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import twig  # noqa: E402

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "conformance")


def write(path, d):
    with open(path, "w") as f:
        f.write('{"about": ' + json.dumps(d["about"], ensure_ascii=False) + ',\n')
        if "hosts" in d:
            f.write(' "hosts": ' + json.dumps(d["hosts"], ensure_ascii=False) + ',\n')
        f.write(' "cases": [\n' + ',\n'.join('  ' + json.dumps(c, ensure_ascii=False) for c in d["cases"]) + '\n ]}\n')


def main():
    n = 0
    for path in sorted(glob.glob(os.path.join(ROOT, "*.json"))):
        with open(path) as f:
            d = json.load(f)
        for c in d["cases"]:
            if "src" not in c:
                continue
            try:
                c["core"] = twig.parse(c["src"])
                n += 1
            except twig.ParseError:
                c.pop("core", None)      # a parse-error case: parser only
        write(path, d)
    print(f"froze {n} cores")


if __name__ == "__main__":
    main()
