# Stress-testing Lisse with a Dolphin-like file explorer — brief for feature agents

Goal: add features of KDE's Dolphin to the Lisse file explorer (examples/files) to **stress test Lisse**: the language,
the extension/provider model, permissions, and especially **Lisse UX** (spec/ux.md: an experience is a value of four
primitives group/information/collection/action; a generic frontend renders it). We want to learn what works well, what
works poorly, and where the API is limited. A good finding is worth more than a polished feature: when something is
awkward, *keep the honest workaround and write it down*, don't hide it.

## Read first
- spec/ux.md (the UX model), lisse/std/ux.lis, lisse/ux.py (Python frontends), docs/dev/OPEN-QUESTIONS.md "Lisse UX"
  (known issues U1–U12: don't re-report them, but do say if your feature hits them hard)
- examples/files/experience.lis (the explorer), server.py (Explorer class), policies.lis, index.html (web frontend)
- coreutils/tests/test_files_example.py (how to test), coreutils/lib/interfaces.lis (standard interfaces: Searchable…)
- Providers in Python: coreutils/tests/notes_provider.py (lisse.sdk.serve, Provider, @p.effect(... readonly=True)).
  A provider may call back into the host through its context (lisse/sdk.py `_WireContext.call`, authority "caller").
- Rust providers: coreutils/providers/*/src/main.rs (already built: coreutils/target/debug/cu-*).

## How features plug in (no shared edits needed)
- `examples/files/features/NAME.lis`: a module defining any of `root(root)`, `folder(path, root)`,
  `file(dir, e, root)`, each returning a List of ux nodes (see the comment in experience.lis, and features/_example.lis).
- `examples/files/providers/NAME.py`: run as `python3 NAME.py ROOT`, registered by server.Explorer. Confine it to ROOT.
  Store any state OUTSIDE root (e.g. `$XDG_CACHE_HOME/lisse-files/<sha of root>/`; tests may set XDG_CACHE_HOME).
- Select a subset: `server.Explorer(root, who, features=["x"], providers=["y"])` or env LISSE_FEATURES / LISSE_PROVIDERS.
  `LISSE_DEBUG=1` shows provider stderr.
- Tests: `examples/files/tests/test_NAME.py` (unittest; run `python3 -m unittest discover -s examples/files/tests`).
  Build on test_files_example.py's setup. Keep them fast.
- Policies: you may add a rule to policies.lis for your provider's actions (keep edits small; others edit it too).
- Run the UI: `python3 examples/files/server.py ROOT --port <unique port>`. Screenshot with playwright-core in
  /tmp/pw/node_modules (chromium in ~/.cache/ms-playwright) or `~/.cache/ms-playwright/chromium_headless_shell-1255/chrome-headless-shell-linux64/chrome-headless-shell --screenshot`.

## Rules
- **Use Lisse APIs as much as possible** (the user's instruction): logic in Lisse modules over std modules (ux,
  interfaces, stream, watch, resource, async, auth), the standard interfaces (coreutils/lib/interfaces.lis) and the
  generic consumers (coreutils/lib/cu.lis). Providers only for primitives Lisse can't do (OS access, persistent
  state). Where Lisse can't express something, that is a finding: record it, don't quietly do it in Python/JS.
- Do NOT modify lisse/, js/, spec/, coreutils/ (core and existing providers): the point is to find their limits.
  If blocked, work around it in your files and record the limit. (One exception may be granted per brief.)
- Only edit the files your brief names, plus a small rule in policies.lis.
- Other agents work in parallel in the same tree. Don't touch their files; don't run `git` commands that change state.

## Hint vocabulary (frontend contract; the frontend agent implements it; use it, propose additions in your findings)
- group: `role: "sidebar" | "panel" | "toolbar"` (where a root-level group goes), `collapsed: true`
- collection: `layout: "table" | "grid" | "list"`, `columns: ["<info id>" | "<info id>.<field>"]` (per item: an
  information child of the item's node, or a field of its record value), `sort: {by, descending}` (initial),
  `group_by: "<column>"`
- information: `format: "text" | "markdown" | "chips" (list of strings) | "rating" (0–10) | "bytes" | "date" (seconds)
  | "table" (list of records) | "kv" (record) | "image" | "badge"`
- action: `placement: "toolbar" | "menu" | "inline"`, `primary: true`, `shortcut: "F2"`, `multiline`, `prefill`
  (existing), `result: "table" | "list" | "text"` (how to show what it returns)

## Deliverable
1. Your files (feature module, provider, tests passing).
2. `examples/files/findings/NAME.md`: what you built; **works well**; **works poorly**; **API limits** (concrete,
   with the line of code that shows it and the workaround); **reusable pieces** (what another extension, e.g. a music
   or photo library, could reuse; suggest a shared module if you wrote one); numbers where relevant (latency, sizes).
3. A final reply of at most 300 words: files written, test status, top 3 findings.
