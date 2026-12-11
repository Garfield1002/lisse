# env: findings

Provider `cu-env` (coreutils/providers/env, namespace `env`), modelled on grovy's env plugin (variables part).
Tests: coreutils/tests/test_env.py (13 tests).

| type | id | implements |
|---|---|---|
| `Var` | the variable's name (any text without `=` or NUL; case-sensitive) | Readable, Openable (one chunk), Stat (kind file, size = value's bytes, modified unknown), Writable (set on close), Removable (unset), Searchable |
| `Env` | `env` only | Listable (the variables this context may see), Stat (kind dir) |

Other operations: `get`, `set({of, value})`, `vars({})` (domain), `export({})` (domain: the readable variables as a
record, for `proc.exec({env})`).

## The answer: does a consumer written once work on an env var?

Yes, zero glue: `cu.cat`, `head`, `tail`, `wc`, `grep`, `stat` on `ref("Var", "PATH")`; `cu.ls`, `tree`, `du` on
`ref("Env", "env")`; `cu.rm` unsets; `cu.cp(job.stdout, ref("Var", "X"))` sets a variable from a program's output;
`cu.search` finds variables next to processes. Readable alone would have been enough for the text consumers (cu.open
falls back to it); Openable was one more operation.

## Findings

### 1. What "set" means for a provider that is a separate process. Designed, recorded

cu-env's environment is its own copy, inherited from the host when the host started it. `set`/`remove`/Writable
change that copy and nothing else (test_set_and_remove_change_this_providers_copy_only checks each):

- not the host (`os.environ` unchanged),
- not another provider: a program cu-proc starts sees cu-proc's environment (the host's), not cu-env's copy,
- not another instance of cu-env (a second runtime's), and not the user's shell,
- and it is lost when the provider restarts.

Lisse gives providers no channel to each other (by design: authority only flows through programs and policies), so
"set a variable for the programs I'll run" can only be a composition in the program: read here, pass to the
launcher. `env.export({})` returns the variables the context may read as a `Map<Str>`, which `proc.exec({argv, env,
clear_env: true})` takes as is (test_to_give_a_program_variables_the_program_passes_them): 2 lines of glue, and the
child gets exactly what the policy let the program read (test_export_under_a_policy_keeps_secrets_out_of_the_child).
Alternatives rejected: a shared file both providers read (couples them, and the policy wouldn't see it); env as a
namespace inside proc (then "env" is a property of a launcher, not a resource). So `set` is honest only as "this
provider's scratch copy"; its doc says so.

### 2. Two providers, one secret: a hidden variable reaches a child process. Closed in lsh, as far as a host can (see the final review below); open for other hosts

Every provider process inherits the host's whole environment by default: `ProcessProvider(argv, stderr)` had no
`env` parameter, so the host couldn't give a provider less (`env=` exists now, fs.md 10; the default is still
everything, and there is no `cwd`). A policy that hides `TOKEN` from `env.get` doesn't stop
`proc.exec({argv: ["printenv", "TOKEN"]})`: cu-proc passes its own environment to its children, and the program reads
the child's output (test_a_hidden_variable_reaches_a_child_unless_the_policy_requires_clear_env). Authority over one
secret lives in two providers, and the policy can only close the gap by looking at exec's *arguments*
(`r.args?.clear_env ?? false`), not in terms of the variable. Proposed fixes: `ProcessProvider(argv, env=...)` so the
administrator decides what each provider inherits (lisse/sdk.py: one parameter passed to Popen; done, fs.md 10, but
only for a host that asks); and cu-proc could
start children with an empty environment unless given one (a provider choice; I left the Unix default so `exec`
behaves like a shell would, and recorded it). The test also shows the workaround: the strict policy plus `export`.

### 3. Revealing names vs values: two actions, the policy picks. Helped

grovy showed every variable's name to everyone and hid non-"plain" values. Here listing (`vars`, Env's Listable,
search by name) asks `env.entry.read` for each variable before revealing even its name, and values (`get`, `open`,
`export`, search by value) need `env.content.read`. A policy can reproduce grovy (allow entry.read for all,
content.read for PLAIN names) or hide names too (test_a_refused_variable_is_never_revealed: neither ls, vars, export
nor tree shows a refused name; refused and unset variables give the same message). grovy's PLAIN list becomes policy
data instead of provider code, which is where it belongs.

### 4. Roots: every provider invents a singleton container. Open (catalogue)

`Listable` is targeted (`list({of})`), so `cu.ls`/`tree`/`du` on "the environment" need a reference to a container:
`ref("Env", "env")` (and cu-proc's `ref("Processes", "all")`). The domain operation `vars({})` says the same thing
in a form no generic consumer uses. A user must know each provider's magic root id. Suggest a discoverable root:
an interface like `cu.tree:Roots` with a domain operation `roots({}) -> List<{ref, name, kind}>`, so `cu.ls_roots()`
(via `interfaces.discover`) shows `/`, `env`, `processes`, every git repo... across providers.

### 5. Text only: names and values that aren't UTF-8 are left out. Open (minor)

A `Ref` id is a `Str`, so a variable whose name isn't UTF-8 can't be named at all; one whose value isn't could have
been served as Bytes through Openable, but Readable and `export` (a `Map<Str>`) couldn't, so such variables are
skipped entirely. Rare on Linux; recorded.

### 6. Writable via the fs workstream's `Out::Writer`. Helped

`create({of})` returns a writer; the value is set when it is closed (nothing changes before, nor if the writer is
abandoned), capped at 1 MiB, refused unless UTF-8 without NUL (test_writable_cp_into_a_variable,
test_write_needs_its_action).

### 7. Small things

- `modified` is `unknown("the environment keeps no times")`: Known made that honest instead of 0.
- Canonicalization is purely syntactic (no `=`, no NUL, not empty), no case folding; whether a variable is set is the
  operation's to say (`not_found`), so a refused name and an unset one are indistinguishable to a refused context.
- Kind "file" for a variable (it has content) works with every consumer; kind "dir" for Env.

## Review round (adversarial review, 2026-12-11)

No cu-env code changed. The reviewer's PoC (`env.get` of `CU_SECRET_TOKEN` denied, `export` leaves it out, but
`proc.exec({argv: ["printenv", "CU_SECRET_TOKEN"]})` prints it) is finding 2 above, still open for the same reason:
cu-proc's children inherit cu-proc's environment, which the host gave it whole. What changed next door (proc.md,
review round R5): cu-proc now refuses loader variables in `env` (`LD_*`, `BASH_ENV`, `PYTHONPATH`...) unless allowed
by its `--allow-loader-env`, and resolves a bare program name on its own PATH, never on a PATH the program passes.
So `export` → `proc.exec({env})` fails with `denied` when the context may read such a variable (e.g. a host whose
own environment has `LD_LIBRARY_PATH`): filter the record first, or run cu-proc with the flag. The general rule
stands and is now written in cu-proc's docs: a policy that lets a program pass `env` must police it key by key.
`test_to_give_a_program_variables_the_program_passes_them` changed with it: it exports under a policy that lets the
program read only `CU_T_*` (it failed under `auth.allow_all` on a host whose environment has `PYTHONPATH`), and now
also checks that an exported `LD_PRELOAD` makes the exec `denied`.

## Final review (2026-12-11): finding 2 in lsh, what is closed and what isn't

Round 2 started cu-proc with `SAFE_ENV` only (consumers.md R10) and called finding 2 closed for lsh. It wasn't: the
environment of a Linux process is also a file. A program cu-proc runs could read its grandparent's (the lsh host's)
`/proc/PID/environ`, and cu-fs could read `/proc/<lsh pid>/environ` or cu-env's, each holding every variable a policy
hides from `env.get` (reviewer's PoC: `env.get TOKEN` denied, `cu.cat(ref("File", "/proc/<lsh>/environ"))` prints it).

Fixed, as far as a host can:

- **lsh and every cu-* provider make themselves not dumpable** at start (`prctl(PR_SET_DUMPABLE, 0)`: lsh's
  `harden_process()` through ctypes, each provider's `not_dumpable()` in `main`; Linux only, best effort). A
  non-dumpable process's `/proc/PID/` files belong to root, so `environ` (and `mem`, `maps`, `fd`...) is readable by
  root only, even to the process itself through its pid. Checked: the PoC's reads now fail `EACCES`.
- **Only cu-env gets the host's whole environment** (`lsh.FULL_ENV`); fs, proc, http, archive and git get `SAFE_ENV`
  (PATH, HOME, LANG..., TMPDIR), so none of them holds a secret to leak in the first place.
- Not done: lsh dropping secrets from its own `os.environ` after starting the providers. It wouldn't help:
  `/proc/PID/environ` shows the environment block the process was started with, which `unsetenv` doesn't change
  (scrubbing it would mean overwriting memory Python doesn't expose), and `restart()` needs the variables to start
  cu-env again. Not being dumpable is what closes that file.

What remains open:

- **Anything same-uid that isn't hardened this way.** `execve` resets the flag, so every program cu-proc runs is
  dumpable again: two such programs can read each other's environment (a program given a secret in exec's `env` can
  have it read by another one, or by cu-fs through `/proc`). So can the user's own shells and tools, and any other
  host that starts these providers without `env=` gives them its whole environment (only the providers' own
  `/proc` files are now closed).
- **Policies.** A policy that hides environment variables must also deny fs reads under `/proc` (`/proc/*/environ`,
  `cmdline`, `/proc/*/root/...`): `/proc` is full of other processes' state, and fs serves it like any folder.
- Costs of not being dumpable: no core dumps of lsh or of a provider, and no `ptrace` attach (`gdb -p`, `strace -p`,
  `py-spy`) without `CAP_SYS_PTRACE`; to debug one, start it under the debugger instead. Nothing in the providers
  reads its own `/proc/self` files (cu-proc reads other processes' `stat` and `cmdline`, which stay world-readable).

Test: `RealProviders.test_no_environment_is_readable_through_proc` (test_consumers.py): `/proc/PID/environ` of the
host and of each provider is refused through cu-fs, and a program reading its parent's and grandparent's gets
nothing, while its own (it is dumpable again) still works. It fails on the code before (every read succeeded).
