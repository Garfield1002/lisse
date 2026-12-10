"""The parser in JavaScript (js/lisse/parser.js) against Python's (lisse/parser.py): a large corpus through both must
give the same canonical AST (fresh `%` names and key order included) or the same ParseError (message, line,
column). The corpus: every source in conformance/*.json, the standard modules (lisse/std/*.lis) and the prelude, the harvested
sources in tests/parser_corpus.json, seeded mutations of them, and hand-written edge cases (non-BMP characters,
escapes, numbers, nesting, the source limit). Run through one node process (js/check.js --parse). Skipped when node
is missing.

Every construct that recurses goes through `nested`, so MAX_DEPTH stops deep sources in both before either host's
stack runs out. Should a source still exhaust Python's stack, both refuse it as "nested too deeply for the parser
(the host stack ran out)", but at a depth that depends on each host's stack (docs/PORTABILITY.md): such sources are
only checked not to crash in JavaScript (counted as "past Python's stack"; none in the corpus).

test_lookahead_is_linear: the parser decides lambdas, `<-` bindings and type arguments by looking ahead over the
tokens (`structure`, `lambda_at`), never by trying and rewinding; sources that made the old speculative parser
exponential or quadratic must parse fast in JavaScript too."""

import glob
import json
import os
import random
import re
import shutil
import subprocess
import time
import unittest

from lisse import parser as P
from lisse.values import numstr, MAX_FLOAT_INT

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
NODE = shutil.which("node")
CHECK = os.path.join(ROOT, "js", "check.js")
STACK = "nested too deeply for the parser (the host stack ran out)"

SEEDS = (1, 2, 3, 4)            # one round of mutations per seed
MUTATED_PER_SEED = 1500         # sources mutated (4 mutants each)
PIECES = ["(", ")", "[", "]", "{", "}", ",", ";", ":", "_", "=>", "<-", "<", ">", "|>", "?", "@", ".", "?.", "do",
          "let", "x", "1", '"s"', "#t", "match", "if", "then", "else", "|", "->", "...", "=", "-", "List", "Tree",
          "😀", "\\u{1F600}", "is", "some", "??", "&&", "!", "'q'", "1e400", ".0", ">="]


def surrogate_escape(text):
    return re.sub("[\ud800-\udfff]", lambda m: "\\u%04x" % ord(m.group()), text)


def ast_text(x):
    """What js/check.js ast_text writes: JSON, objects in their key order, numbers as JS writes them. Iterative."""
    out, work = [], [x]
    while work:
        y = work.pop()
        if type(y) is tuple:
            out.append(y[0])
        elif type(y) is list:
            work.append(("]",))
            for k in range(len(y) - 1, -1, -1):
                work.append(y[k])
                if k:
                    work.append((",",))
            out.append("[")
        elif type(y) is dict:
            ks = list(y)
            work.append(("}",))
            for k in range(len(ks) - 1, -1, -1):
                work.append(y[ks[k]])
                work.append((("," if k else "") + surrogate_escape(json.dumps(ks[k], ensure_ascii=False)) + ":",))
            out.append("{")
        elif y is None or type(y) is bool:
            out.append(json.dumps(y))
        elif type(y) in (int, float):
            out.append(numstr(y))
        else:
            out.append(surrogate_escape(json.dumps(y, ensure_ascii=False)))
    return "".join(out)


def python_result(kind, src):
    try:
        return "ast " + ast_text((P.parse_module if kind == "module" else P.parse)(src))
    except P.ParseError as e:
        return ["error", e.message, e.line, e.col]


def L(n):
    return "0" if n == 0 else f"c ? (x): f({L(n - 1)})"


def R(n):
    return "0" if n == 0 else f"(get = {R(n - 1)}) => 0"


# each made the speculative parser exponential or quadratic
LINEAR = ["(x: f(" * 60 + "1" + "))" * 60, L(60), R(60), "A<" * 32767 + "A", "if " * 3000 + "x",
          "[" + ", ".join(["letrec a = o.let; 1"] * 3000) + "]", "[" + ",".join(["c?(a):X<Y"] * 6553) + "]"]
TIMED = r"""
const P = require(process.argv[1]).parser;
const out = [];
for (const s of JSON.parse(require("fs").readFileSync(0, "utf8"))) {
  const t = process.hrtime.bigint();
  try { P.parse(s); } catch (e) { if (!(e instanceof P.ParseError)) throw e; }
  out.push(Number(process.hrtime.bigint() - t) / 1e9);
}
console.log(JSON.stringify(out));
"""


def edge_cases():
    nest = lambda o, c, n, mid="1": o * n + mid + c * n
    exprs = [
        # strings: escapes, non-BMP characters, surrogates (columns count code points)
        '"\\u{1F600}"', '"\\uD83D\\uDE00"', '"\\uD83D"', '"\\uDE00"', '"\\uD83D\\u0041"', '"\\uD83D\\uDE00\\uDE00"',
        '"\\u{110000}"', '"\\u{10FFFF}"', '"\\u{}"', '"\\u{1234567}"', '"\\u12"', '"\\q"', '"😀\\q"', '"😀😀\\u{D800}"',
        "'😀' + \"😀😀\" + x", '"😀" $', "😀", "x // 😀 comment\n + $", '"a\\u{1F600}b" + 😀', '"😀" + \n "😀😀\\q"',
        "x +\r\n\r\n  😀😀 $", '"unterminated', "'unterminated\n'", '"tab\\there"', '"\\0\\b\\f\\/\\\'"',
        '"\\😀"', "'it\\'s'", 'x + "\ud800"', "\ud800", "x \udc00 y", '"\\uD800\\uDBFF"',
        "#", "# x", "#1", "#a(1)", "#a (1)", "$", "\x00", "\x7f", "\u200b", "\u00a0", "\u2028", "é", "\U000e0001",
        "\U0010ffff", "\ue000", "\x1b", "x\u3000y", "\ufeff1",
        # numbers
        "9007199254740991", "9007199254740992", "9007199254740993", "1" + "0" * 308, "1" + "0" * 400, "1" * 401,
        "1e400", "1e-400", "1.5e300", "0.1", "123456789012345678901234567890", str(MAX_FLOAT_INT - 1),
        str(MAX_FLOAT_INT), str(MAX_FLOAT_INT + 1), "0." + "0" * 398 + "1", "0." + "0" * 399 + "1", "1e308", "1.8e308",
        "-0", "-0.0", "- 0", "--1", "-1e308", "007", "1.5 1.5", "1e20 1e20", "0.00001 0.00001", "1e16 2",
        "123456789012345678 1", "9007199254740993.0 1", "0.0001 1", "1e15 1", "1e-7 1", "x 1E5",
        '1 "it\'s"', "1 'a\\'b\"c'", '1 "\\u0001"', "1 '\\u{1F600}'", "1 'x\u200by'", "1 \"\\u{E0001}\"",
        # fields, `?.`, keywords
        "t.0.1", "t.0.1.2", "t?.0", "t?.0.5", "t.9007199254740991", "t.9007199254740992", "t." + "9" * 401,
        "t.00", "x?.if", "x.if", "x?.1e5", "x._", "x?._", "x. y", "x .y",
        # types and angle brackets
        "List<Int>= 1", "let x: List<Int>= [1]; x", "let x: Map<List<Int>>= 1; x", "(a: List<Int>= [1]) => a",
        "N<M", "N < M", "Tree<T>", "A<B>(1)", "Ref<content>", "Ref<\"doc:file\">", "Ref<doc:file>", "Ref<Int>",
        "Ref<{a: Int}>", "List<Int, Int>", "Fn<Int, Str>", "Result<Int>", "Option<>", "x: Int", "(x: Int | Str) => x",
        "let f: (Int, Str) -> Bool = (a, b) => true; f", "let t: [Int, Str] = [1, \"a\"]; t",
        "let r: {a: Int, b?: Str, ...} = {a: 1}; r", "let r: {a?: Int, a: Str} = {}; r", "{a?: 1}", "{a, b: 2, ...}",
        "List<refine(Int, x => x > 0)>", "A<if>", "A<null>", "Extension<#t(Int)>", "let x: #a | #b(Int) = #a; x",
        # placeholders, lambdas, pipes
        "map(xs, _ + 1)", "map(xs, f(_))", "f(_)", "_", "x => _", "(_, x) => x", "_ => _ + 1", "xs |> map(_ * 2)",
        "xs |> take(5)", "let take = 1; xs |> take(5)", "x |> g(a)", "x |> g", "x |> (y => y)", "x |> _.a",
        "compose(_ + 1, _ * 2)", "reduce(xs, 0, _ + _)", "(a = _) => a", "let f = (x = 1, {a, b}: T = {}) => a; f",
        # do blocks, matches, lets
        "do { x <- some(1); <- x }", "do Option { let y = 1; x <- some(y); some(x) }", "do (ctx) { _ <- m; <- m }",
        "do { _ <- m; m; }", "do { x }", "do { <- x; y }", "match x { 1 => 2, -1 => 3, -0.5 => 4 }", "match x {}",
        "match x { some(y) => y, none => 0, #t (z) => 1, #u(w) => w, [a, b] => a, {a, b: c} => b }",
        "let add = 1; a + b", "letrec f = x => g(x) and g = x => f(x); f", "letrec f = 1 and f = 2; f",
        "let {a, b} = r; a", "let [a] = xs; a", "let _ = 1; 2", "let if = 1; 1", "let x = 1 2", "strict { 1 }",
        "a is #b", "a is some", "a is x", "a ?? b ?? c", "a && b || !c", "a < -1", "a<-1", "x @ y", "f (x)",
        # deep nesting (MAX_DEPTH)
        nest("(", ")", 99), nest("(", ")", 100), nest("[", "]", 150), nest("{a: ", "}", 120), "x => " * 150 + "x",
        "-" * 50 + "1", "!" * 300 + "x", nest("List<", ">", 98, "Int"), nest("List<", ">", 120, "Int"),
        "let x = " * 120 + "1" + "; x" * 120, "let " + nest("[", "]", 120, "a") + " = 1; a",
        nest("do Option { x <- ", "; <- x }", 60, "some(1)"), nest("match x { _ => ", " }", 120),
        "if a then " * 120 + "1" + " else 2" * 120, nest("f(", ")", 200), "1" + " + 1" * 5000,
        "do Option { " + "x <- some(1); " * 251 + "<- x }", "do Option { " + "x <- some(1); " * 249 + "<- x }",
        *[s for n in (100, 101) for s in (
            nest("f(", ")", n), nest("{a: ", "}", n), nest("match x { _ => ", " }", n), "match " * n + "x" +
            " { _ => 1 }" * n, "(a = " * n + "0" + ") => 0" * n, "if a then 1 else " * n + "2",
            "if " * n + "x" + " then 1 else 2" * n, "!" * n + "x")],
        # lookahead instead of speculation: lambdas, binds, letrec names, duplicates
        "letrec f = (o) => o.let + 1 and add = (a, b) => 42; f({let: 1})", "c ? (a + 1) : y => y",
        "c ? (a + 1) : (y) => y", "c ? (f(a)) : (y) => y", "c ? (a.b) : (y) => y", "(x): m?.T => x",
        "let ap = (g: Fn<Int, Int>) => g(1); ap(x => x)", "(a = x < y, b) => a", "(a,) => a", "() => 1",
        "(a, {b, c}: T = 1, [d], #t(e), some(f), -1, \"s\", _x) => a",
        "c ? (a): x<y>=z", "(a, a) => a", "(a = g(_)) => a", "let x: f(_) = 1; x", "let [a, a] = [1, 2]; a",
        "match {a: 1} { {a: x, a: y} => x }", "let r: {a: Int, a: Str} = {a: 1}; r", "xs |> take (5)",
        "let Null = Int; let x: null = null; x", "letrec add = x => x + 1 and g = 2; add(g)",
        "let f = (get = 1, add = 2) => get + add; f()", "A<(x)>", *LINEAR,
        # the source limit (code points)
        "x" * 65537, "1" + " " * 65535, "1" + " " * 65536, "😀" * 65537, '"' + "😀" * 65534 + '"',
        '"' + "😀" * 65535 + '"',
    ]
    modules = ["let a = 1;\nlet b = _;", "let a = 1", "x", "let a = 1; letrec f = x => f(x);", "",
               "// only a comment", "let {a, b} = {a: 1, b: 2};", "let _ = 1;", "let a = 1; let a = 2;",
               "let 😀 = 1;", "let a = do { x <- some(1); <- x };",
               "".join(f"let v{i} = {i};\n" for i in range(3000)), "let x = 1;" + " " * 65526]
    return [["expr", s] for s in exprs] + [["module", s] for s in modules]


def mutants(sources):
    """Seeded mutations (deleted, inserted and reversed bits) of the short sources: mostly parse errors."""
    out = []
    short = [s for s in sources if len(s[1]) <= 400]
    for seed in SEEDS:
        rnd = random.Random(seed)
        for kind, s in rnd.sample(short, min(MUTATED_PER_SEED, len(short))):
            for _ in range(4):
                t = s
                i = rnd.randrange(len(t) + 1)
                r = rnd.random()
                if r < 0.4 and t:
                    j = min(len(t), i + rnd.randint(1, 4))
                    t = t[:i] + t[j:]
                elif r < 0.8:
                    t = t[:i] + " " * rnd.randint(0, 1) + rnd.choice(PIECES) + " " * rnd.randint(0, 1) + t[i:]
                else:
                    t = t[:i] + t[i:][::-1][:3] + t[i + 3:]
                out.append([kind, t])
    return out


def corpus():
    items = []
    for path in sorted(glob.glob(os.path.join(ROOT, "conformance", "*.json"))):
        with open(path, encoding="utf-8") as f:
            for c in json.load(f)["cases"]:
                if "src" in c:
                    items.append(["expr", c["src"]])
                for m in (c.get("modules") or {}).values():
                    items.append(["module", m["src"]])
    std = glob.glob(os.path.join(ROOT, "lisse", "std", "*.lis")) + glob.glob(os.path.join(ROOT, "stdlib", "*.lis"))
    for path in sorted(std) + [os.path.join(ROOT, "lisse", "prelude.lis")]:
        with open(path, encoding="utf-8") as f:
            text = f.read()
        items += [["module", text], ["expr", text]]
    with open(os.path.join(HERE, "parser_corpus.json"), encoding="utf-8") as f:
        harvested = json.load(f)
    return items + harvested + edge_cases() + mutants(harvested)


@unittest.skipIf(NODE is None, "node is not installed")
class JavaScriptParser(unittest.TestCase):
    def test_same_asts_and_errors(self):
        items = corpus()
        p = subprocess.run([NODE, CHECK, "--parse"], input=json.dumps(items), capture_output=True, text=True,
                           encoding="utf-8", timeout=600, cwd=ROOT)
        self.assertEqual(p.returncode, 0, p.stderr[-4000:])
        lines = p.stdout.split("\n")
        self.assertEqual(len(lines), len(items) + 1)
        bad, stack, asts, errors = [], 0, 0, 0
        for (kind, src), line in zip(items, lines):
            js = line if line.startswith("ast ") else json.loads(line)
            py = python_result(kind, src)
            if isinstance(py, list) and py[1] == STACK:          # host-dependent depth: JS must not crash
                stack += 1
                if not (isinstance(js, str) or "error" in js):
                    bad.append((kind, src, py, js))
                continue
            if isinstance(js, dict) and "error" in js:
                js = ["error"] + js["error"]
            if js != py:
                bad.append((kind, src, py, js))
            elif isinstance(py, str):
                asts += 1
            else:
                errors += 1
        print(f"\nparser differential: {len(items)} sources, {asts} same ASTs, {errors} same errors, "
              f"{stack} past Python's stack, {len(bad)} disagreements")
        self.assertEqual(bad[:5], [])
        self.assertGreater(asts, 3000)
        self.assertGreater(errors, 10000)

    def test_lookahead_is_linear(self):
        p = subprocess.run([NODE, "-e", TIMED, os.path.join(ROOT, "js", "lisse.js")], input=json.dumps(LINEAR),
                           capture_output=True, text=True, encoding="utf-8", timeout=120, cwd=ROOT)
        self.assertEqual(p.returncode, 0, p.stderr[-4000:])
        for src, seconds in zip(LINEAR, json.loads(p.stdout)):
            self.assertLess(seconds, 2, src[:60])

    def test_conformance_parse_errors_have_no_core(self):
        # js/check.js runs every conformance source through the JS parser (test_js.JavaScript.test_conformance);
        # here: the parse_error cases are still errors in Python, so the frozen expectations mean something
        for path in sorted(glob.glob(os.path.join(ROOT, "conformance", "*.json"))):
            with open(path, encoding="utf-8") as f:
                for c in json.load(f)["cases"]:
                    if "parse_error" in c:
                        with self.assertRaises(P.ParseError) as cm:
                            P.parse(c["src"])
                        self.assertIn(c["parse_error"], cm.exception.message)


if __name__ == "__main__":
    unittest.main()
