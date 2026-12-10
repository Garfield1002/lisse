#!/usr/bin/env python3
"""The documentation site: site/src/*.md and *.html -> site/*.html (committed; tests/test_site.py checks they are
current and runs the samples).

    python3 tools/site_build.py            write site/*.html
    python3 tools/site_build.py --check    exit 1 if a page is not current

A small Markdown: headings, paragraphs, lists (two levels), tables, block quotes, fenced code, `code`, **bold**,
*italic*, [links](url) and raw HTML lines. Code is highlighted here, so pages need no JavaScript (the REPL aside).
A page starts with a front matter line `title: ...`. A ```lisse block whose last line is `// => value` is a
runnable sample: the test evaluates it and compares.
"""
import html
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC, OUT = os.path.join(ROOT, "site", "src"), os.path.join(ROOT, "site")
NAV = [("index.html", "Lisse"), ("why.html", "Why"), ("quickstart.html", "Quickstart"), ("repl.html", "REPL"),
       ("extensions.html", "Extensions"), ("example.html", "Example"), ("python.html", "Python"),
       ("javascript.html", "JavaScript"), ("rust.html", "Rust"), ("reference.html", "Reference")]
REPO = "https://github.com/Garfield1002/lisse"

PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<link rel="stylesheet" href="style.css">
</head>
<body class="{cls}">
<header class="top"><nav>{nav}<a class="gh" href="{repo}">GitHub</a></nav></header>
<main>
{body}
</main>
<footer><p>Lisse · <a href="{repo}">source</a> · MIT licence · no tracking, no cookies</p></footer>
</body>
</html>
"""

def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


# ---------------------------------------------------------------------------------------------------- highlighting

LANGS = {
    "lisse": (r"//[^\n]*", r"\b(?:let|letrec|and|if|then|else|match|is|do|true|false|null|strict)\b"),
    "python": (r"#[^\n]*", r"\b(?:def|class|return|import|from|as|if|elif|else|for|while|in|not|and|or|is|None|True|"
                           r"False|with|try|except|finally|raise|lambda|async|await|yield|pass|global)\b"),
    "js": (r"//[^\n]*", r"\b(?:const|let|var|function|return|if|else|for|while|of|in|new|class|async|await|null|true|"
                        r"false|undefined|throw|try|catch|finally|typeof|instanceof)\b"),
    "rust": (r"//[^\n]*", r"\b(?:fn|let|mut|pub|struct|enum|impl|use|mod|match|if|else|for|while|loop|return|move|"
                          r"self|Self|crate|as|in|ref|where|true|false)\b"),
    "sh": (r"#[^\n]*", r"\b(?:cd|git|pip|python3|node|cargo|npm)\b"),
    "json": (r"(?!x)x", r"\b(?:true|false|null)\b"),
}
LANGS["javascript"], LANGS["toml"], LANGS["html"] = LANGS["js"], LANGS["sh"], (r"<!--[\s\S]*?-->", r"(?!x)x")


def highlight(code, lang):
    """Comments, strings, keywords, numbers, tags (#t) and types (capitalized names), as spans."""
    if lang not in LANGS:
        return html.escape(code)
    comment, keyword = LANGS[lang]
    token = re.compile(rf"(?P<c>{comment})|(?P<s>\"(?:[^\"\\\n]|\\.)*\"|'(?:[^'\\\n]|\\.)*')|(?P<k>{keyword})"
                       rf"|(?P<n>\b[0-9]+(?:\.[0-9]+)?\b)" + (r"|(?P<t>#[A-Za-z_]\w*)|(?P<y>\b[A-Z]\w*)" if lang == "lisse"
                                                               else r"|(?P<y>\b[A-Z]\w*)"))
    out, i = [], 0
    for m in token.finditer(code):
        out.append(html.escape(code[i:m.start()]))
        out.append(f'<span class="{m.lastgroup}">{html.escape(m.group())}</span>')
        i = m.end()
    return "".join(out) + html.escape(code[i:])


# -------------------------------------------------------------------------------------------------------- markdown

def inline(text):
    links = []                  # links first (their text may hold `code`), kept aside as placeholders

    def keep(m):
        links.append(f'<a href="{html.escape(link(m.group(2)))}">{inline(m.group(1))}</a>')
        return f"\x00{len(links) - 1}\x00"
    text = re.sub(r"\[((?:`[^`]*`|[^\]`])+)\]\(([^)\s]+)\)", keep, text)
    out = []
    for p in re.split(r"(`[^`]+`)", text):
        if p.startswith("`") and p.endswith("`") and len(p) > 1:
            out.append(f"<code>{html.escape(p[1:-1])}</code>")
            continue
        p = html.escape(p, quote=False)
        p = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", p)
        p = re.sub(r"(?<![\w*])\*([^*\s][^*]*)\*(?![\w*])", r"<em>\1</em>", p)
        out.append(p)
    return re.sub(r"\x00(\d+)\x00", lambda m: links[int(m.group(1))], "".join(out))


def link(url):
    """Pages link to each other as name.md (readable on GitHub too): name.html here. Repo files go to GitHub."""
    if re.match(r"^[a-z-]+\.md(#.*)?$", url):
        return url.replace(".md", ".html", 1)
    if url.startswith("../") and not url.startswith("../js/"):
        return f"{REPO}/blob/main/{url[3:]}"
    return url


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", re.sub(r"<[^>]+>", "", text).lower()).strip("-")


def include(spec):
    """`<<< path [start]`: a repository file, or the top-level block of it whose first line starts with start (a
    function, a class, a let), as a fenced code block, so a page quotes the code the tests run."""
    path, _, start = spec.partition(" ")
    langs = {".py": "python", ".lis": "lisse", ".js": "js", ".rs": "rust", ".toml": "toml"}
    if os.path.splitext(path)[1] not in langs:
        raise ValueError(f"<<< {spec}: can only include {', '.join(langs)} files")
    lang = langs[os.path.splitext(path)[1]]
    lines = read(os.path.join(ROOT, path)).rstrip("\n").split("\n")
    if start:
        i = first = next((k for k, x in enumerate(lines) if x.startswith(start)), None)
        if i is None:
            raise ValueError(f"<<< {spec}: no line of {path} starts with {start!r}")
        while i > 0 and lines[i - 1].startswith(("@", "#", "//")):     # its decorators and comments
            i -= 1
        j = first + 1
        while j < len(lines) and (not lines[j] or lines[j][0] in " \t)]}" or
                                  sum(x.count("\'\'\'") + x.count('"""') for x in lines[first:j]) % 2):   # in a string
            j += 1
        lines = lines[i:j]
        while lines and not lines[-1].strip():
            lines.pop()
    return [f"```{lang}"] + lines + ["```"]


def markdown(src):
    lines, out, i = src.split("\n"), [], 0
    k, fenced = 0, False
    while k < len(lines):
        if lines[k].startswith("```"):
            fenced = not fenced
        elif lines[k].startswith("<<< ") and not fenced:
            block = include(lines[k][4:].strip())
            lines[k:k + 1] = block
            k += len(block) - 1             # past the inserted block, fences included
        k += 1
    while i < len(lines):
        line = lines[i]
        if line.startswith("```"):
            info = line[3:].split()
            j = i + 1
            while j < len(lines) and not lines[j].startswith("```"):
                j += 1
            code, lang = "\n".join(lines[i + 1:j]), info[0] if info else ""     # ```python run: a tested sample
            out.append(f'<pre class="code {lang}"><code>{highlight(code, lang)}</code></pre>')
            i = j + 1
        elif m := re.match(r"^(#{1,4}) (.*)$", line):
            n, text = len(m.group(1)), inline(m.group(2))
            out.append(f'<h{n} id="{slug(text)}">{text}</h{n}>')
            i += 1
        elif line.startswith("|"):
            j = i
            while j < len(lines) and lines[j].startswith("|"):
                j += 1
            out.append(table(lines[i:j]))
            i = j
        elif line.startswith("> "):
            j = i
            while j < len(lines) and lines[j].startswith(">"):
                j += 1
            out.append(f"<blockquote>{markdown(chr(10).join(x[2:] for x in lines[i:j]))}</blockquote>")
            i = j
        elif re.match(r"^(\s*)([-*]|\d+\.) ", line):
            j = i + 1
            while j < len(lines) and (re.match(r"^(\s*)([-*]|\d+\.) ", lines[j]) or lines[j].startswith("  ")):
                j += 1
            out.append(listing(lines[i:j]))
            i = j
        elif line.startswith("<"):
            j = i
            while j < len(lines) and lines[j].strip():
                j += 1
            out.append("\n".join(lines[i:j]))
            i = j
        elif not line.strip():
            i += 1
        else:
            j = i + 1           # a paragraph: up to a blank line or the start of another block
            while j < len(lines) and lines[j].strip() and \
                    not re.match(r"^(#{1,4} |```|\||> |<|\s*([-*]|\d+\.) )", lines[j]):
                j += 1
            out.append(f"<p>{inline(' '.join(x.strip() for x in lines[i:j]))}</p>")
            i = j
    return "\n".join(out)


def table(rows):
    cells = [[c.strip() for c in re.split(r"(?<!\\)\|", r.strip())[1:-1]] for r in rows]
    head, body = cells[0], [r for r in cells[2:]]
    fix = lambda c: inline(c.replace("\\|", "|"))       # noqa: E731
    return ("<table><thead><tr>" + "".join(f"<th>{fix(c)}</th>" for c in head) + "</tr></thead><tbody>" +
            "".join("<tr>" + "".join(f"<td>{fix(c)}</td>" for c in r) + "</tr>" for r in body) + "</tbody></table>")


def listing(lines):
    """A list: items start with `- `, `* ` or `1. `; deeper-indented items make a nested list; other indented
    lines continue the item."""
    item = re.compile(r"^(\s*)([-*]|\d+\.) (.*)$")
    base, items = len(lines[0]) - len(lines[0].lstrip()), []          # items: [text lines, nested lines]
    for line in lines:
        m, indent = item.match(line), len(line) - len(line.lstrip())
        if m and indent == base:
            items.append([[m.group(3)], []])
        elif m or items[-1][1] and indent > base:
            items[-1][1].append(line)
        else:
            items[-1][0].append(line.strip())
    tag = "ol" if item.match(lines[0]).group(2)[0].isdigit() else "ul"
    return f"<{tag}>" + "".join(f"<li>{inline(' '.join(text))}{listing(sub) if sub else ''}</li>"
                                for text, sub in items) + f"</{tag}>"


# ----------------------------------------------------------------------------------------------------------- pages

def render(name, text):
    """A source page -> (output name, HTML)."""
    title, _, body = text.partition("\n") if text.startswith("title: ") else ("title: Lisse", "", text)
    title = title[len("title: "):].strip()
    out = name.rsplit(".", 1)[0] + ".html"
    content = markdown(body) if name.endswith(".md") else re.sub(      # HTML pages may hold fenced code too
        r"```(\w*)\n(.*?)\n```", lambda m: f'<pre class="code {m.group(1)}"><code>{highlight(m.group(2), m.group(1))}'
        f'</code></pre>', body.strip(), flags=re.S)
    nav = "".join(f'<a href="{href}"{" class=here" if href == out else ""}>{label}</a>' for href, label in NAV)
    cls = "front" if out == "index.html" else "page"
    return out, PAGE.format(title=html.escape(title), nav=nav, body=content, repo=REPO, cls=cls)


def pages():
    for name in sorted(os.listdir(SRC)):
        if name.endswith((".md", ".html")):
            yield render(name, read(os.path.join(SRC, name)))


def samples():
    """The runnable samples: (page, language, code, expected). A ```lisse block whose last line is `// => value`
    must evaluate to value (`// => fault code` to that fault); a ```python run or ```js run block must run, and
    print, in order, what its `# -> text` (`// -> text`) comments show."""
    for name in sorted(os.listdir(SRC)):
        if not name.endswith(".md"):
            continue
        text = read(os.path.join(SRC, name))
        for m in re.finditer(r"```(lisse|python run|js run)\n(.*?)\n```", text, re.S):
            lang, code = m.group(1).split()[0], m.group(2).rstrip()
            if lang == "lisse":
                lines = code.split("\n")
                if lines[-1].startswith("// => "):
                    yield name, lang, "\n".join(lines[:-1]), lines[-1][len("// => "):]
            else:
                yield name, lang, code, [x.group(1) for x in re.finditer(r"(?:#|//) -> (.*)$", code, re.M)]


def main():
    stale = []
    for out, page in pages():
        path = os.path.join(OUT, out)
        old = read(path) if os.path.exists(path) else None
        if old != page:
            stale.append(out)
            if "--check" not in sys.argv:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(page)
    if "--check" in sys.argv and stale:
        print("not current:", ", ".join(stale))
        sys.exit(1)
    print("current" if "--check" in sys.argv else f"wrote {len(stale)} page(s)")


if __name__ == "__main__":
    main()
