# Reusing other providers in the explorer: git (Dolphin's git plugin) and archives (Ark / KIO)

Files: `features/vcs.lis`, `features/archives.lis`, `features/tree.lis` (shared: a generic tree browser),
`tests/test_vcs_archives.py` (10 tests, ~5 s). `server.py` changed in two small places: `reused(root)` registers
cu-git (only when `root/.git` is a folder) and cu-archive when they are built; the module loader also serves
`coreutils/lib/interfaces.lis` as `iface` and `cu.lis` as `cu` (the user asked for composition through them).

## What was built

* **Archives.** A `.zip`, `.tar`, `.tar.gz` or `.tgz` file gets **Open as folder** (its members, browsed by
  `tree.browse` over `resource.convert(file, "Archive")`) and **Extract here** (`cu.cp_r(archive, folder, name)`).
  A member that is itself an archive opens the same way, at any depth: the same code converts a Member, since the
  conversion takes any `cu.content:Openable`. archives.lis names no provider operation at all.
* **Git.** In every folder: **Git › On main**: the branch, and a **Status** table (modified / unchanged / untracked /
  deleted / tracked, per entry). In every file: **Git › On main**: status (badge), **Local changes** (a unified diff
  against HEAD: `cu.diff_text` of the git Entry's and the File's text) and **History** (the commits among the last 30
  where this file changed, each with its diff, its message, and its whole tree browsable). At the top: **Git log**,
  the 20 latest commits, each browsable as a tree (`tree.browse(commitRef)`).
* **Not built:** staging, committing, staged/ignored status. cu-git is read-only (no index, no status, no write) and
  the explorer has no cu-proc to run `git add`; adding cu-proc to run git would mean a policy that polices `argv`.
* **Generic tree browser** (`tree.browse(src, id, title, opts)`): any `cu.tree:Listable` (children via `cu.ls`), with
  `cu.stat` details and `cu.head` content in leaves; options add nodes to leaves/containers (`file`, `folder`), choose
  `columns` and `lines`. `src` may be a reference or an Extension giving one (a conversion run when read). Used for
  archives, archives in archives, git commits; works unchanged on fs folders (not used there: experience.lis has its
  own, richer fs browser).

## Works well

* **Horizontal composition through interfaces is real.** `cu.diff(gitEntry, fsFile)`, `cu.cat`, `cu.ls`, `cu.stat`,
  `cu.cp_r(archiveRef, fsFolder)` run across providers with no glue: "local changes" is one line, "extract here" is one
  line. The tree browser is ~30 lines and shows fs, archive members and git trees.
* **Explicit conversion composes**: `resource.convert(r, "Archive")` works on a File, and on a Member of another archive
  (tested: zip › folder › tar.gz › member). cu-archive's nested reads go back through the host with the caller's
  authority, so a guest can browse but not extract, and nothing outside root can be converted (the policy decides the
  source File).
* **Laziness by depth**: collections at depth 0 aren't read, so putting expensive things (history, status) inside
  a sub-group or a collection makes them cost only when opened. A file's view reads nothing from git until "Git" is
  opened.
* Paths read naturally: `entries/pkg.zip/archive/entries/in/entries/pkg.tar.gz/archive/entries/x.md`.

## Works poorly / API limits (most important first)

1. **Reused providers can't be read by an experience: none of cu-git's or cu-archive's operations is `readonly`.**
   ux reads allow only readonly operations (U6), and only cu-fs was updated. Every view failed with `git.log is
   denied`. Workaround (server.py `reused`): the host flips `p.effects[op]["readonly"] = True` on the ProcessProvider
   before registering it — a private-dict poke; there is no supported way for an embedder/administrator to vouch for a
   provider's reads (and setting `rt.ops[...]` would be lost: the op table is rebuilt on every registration). Fix:
   declare `.readonly()` in cu-git (all ops) and cu-archive (all ops), and/or a `Runtime.register(p, readonly=[...])`.
2. **The shared policy can't see git or archive resources.** `policies.lis` confines by `inside(root, x.ref)`: a git
   Entry is `"<sha>:<path>"`, an Archive's id is a record (`starts_with` on it faults: deny). Everything is denied in
   the real server. The edit was refused to me here; tests use the proposed rule (`PROPOSED` in the test):
   ```lisse
   let ours = (root, x) => x.type == "Commit" || x.type == "Entry" || (conforms(x.ref, Str) && inside(root, x.ref));
   let confined = (root, r) => all(r.resources, x => ours(root, x)) || auth.under(ref("File", root))(r);
   ```
   `auth.under` already covers archives (their locations climb to the source File): string-matching ids is the bug;
   policies should use locations. Git entries have no location (cu-git declares no parent), so a policy can only
   trust "the repository is root" (true by construction in `reused`).
3. **cu-git's `HEAD` goes stale in a long-lived host.** `ref("Commit", "HEAD")` is canonicalized by cu-git to a hash,
   and the host caches canonical references as pure (`hosting.py _canon_g`): after a commit, `git.log({of:
   ref("Commit","HEAD")})` keeps answering the old history until the cache is cleared (test
   `test_head_is_read_fresh_but_a_head_reference_is_not`). Canonicalizers that resolve symbolic names aren't pure.
   Workaround: read `.git/HEAD` (+ loose ref or `packed-refs`) with `cu.cat` through fs, and use hashes only. That is
   also the only way to get the **branch name** (cu-git has no operation for it).
4. **A provider bound to one repository at start isn't composable.** cu-git serves the repository on its command
   line; a UX can't "open" the repository a folder belongs to, nested repos aren't seen, and server.py must decide at
   start (only when root is a repo top). There's also no mapping from a File to its Entry: the feature computes
   `"<sha>:" + path-relative-to-root` itself. Compare cu-archive: a conversion (`resource.convert(dir, "Repo")`) would
   make git per-folder and composable like archives are.
5. **Conditional nodes need a trick.** An experience is built before anything is read, so "show Git only in a
   repository" can't choose nodes. Workaround: a collection of zero or one item (`in_repo`, key `"repo"`; hint
   `conditional: true` proposed so frontends can render it as a plain group). Costs a path segment (`git/repo/...`)
   and a read for every view of the parent. Also: naming `git.x` at build time when cu-git isn't registered is the
   fault `unbound` and breaks the whole experience; it must only appear inside item builders/Extensions. A
   `ux.when(cond: Extension<Bool>, node)` primitive, or `ux.optional`, would say it directly.
6. **A feature can't add a column to someone else's collection.** The per-entry git badge belongs in the folder's
   table (Dolphin's overlay icons), but `entries_hints.columns` is fixed in experience.lis and `ux.override` refuses
   paths through collections. Workaround: a separate Status table in the folder's Git node, and a Status badge in
   each file. A hook like `columns(path, root) => List<Str>` (merged into entries' hints) would fix it.
7. **No caching, so archives are re-read per operation.** Every member op reads and decompresses the whole archive
   (by design: authorization of the source each time). Numbers (5.8 MB zip, 200 members): open-as-folder 0.07 s,
   listing `d/` 0.4 s, opening a member 0.5 s (resolve + list + stat + head = 4 reads); **Extract here: 17 s** (one
   full read per member: O(members × size)). A `size` column would cost one full read per row (~20 s), so the browser
   defaults to `columns: ["kind"]`. An archive-level "extract all" op or a per-execution cache would fix it.
8. **A caught fault can't be raised again.** `fail({code: "denied"})` is refused (`denied is reserved for the host`).
   My first status swallowed a refusal as "untracked" (a wrong answer). Workaround (as cu.resolve_opt does): run the
   invocation again to get the host's fault. A `reraise(fault)` (for faults obtained from `attempt`) would help.
9. **No interface for history.** Log and commit messages need `git.log` / `git.show` (provider-specific); a file's
   history is computed in Lisse by reading the file at each of the last 30 commits (`cu.cat` per commit, ~3 git
   processes each: 0.5 s on this repo) and assumes a linear log order. A `cu.vcs:History` interface (`log({of, n})`,
   per-path) would let a "history" node work over any VCS (or a backup tool).
10. **Small language gaps**: no substring (`stem("pkg.tar.gz")` and relative paths go through `split`/`join`); no
    public `kind_of` (tree.browse tells a reference from an Extension with `conforms(x, Ref<Any>)`); module
    loading is one directory (cu.lis needed a loader change in server.py).
11. Minor: `cu.head` returns lines, so shown content loses its last newline; git `stat` has no `modified` (unknown).

## Generic tree browser: how general is it really?

General for **reading**: one experience browses fs, archives (any depth), and git commits; the only per-provider
part is which reference to start from. It stops being general where the explorer is rich: fs actions (rename, edit,
delete) aren't interfaces the browser can assume (`Removable` exists, renaming doesn't), details differ per
provider (fs `info` has permissions; Stat is the common minimum: kind/size/modified), and columns are costly on
providers without cheap stat (archives). The extension points (`file`, `folder` options returning nodes) were enough
for nested archives; a "replace this item's node" option would let archives appear *as* folders in the entries table
(Dolphin's behaviour) instead of beside them — experience.lis decides item nodes and a feature can only add children.
Reusable as is by a music/photo library over any Listable provider; `ux.for(Listable)` (spec/ux.md §7) is this.

## Reusable pieces

* `features/tree.lis`: `browse(src, id, title, opts)` (suggest moving it to a shared `ux` library next to cu.lis).
* vcs.lis `in_repo` pattern (conditional node as a 0/1 collection) and `head(root)` (HEAD/branch from .git through
  any Readable).
* archives.lis `open_as_folder(ref, name)`: any Openable as a browsable archive.
