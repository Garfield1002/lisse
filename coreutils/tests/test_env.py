"""cu-env (coreutils/providers/env) driven from Lisse: a variable through the generic consumers of lib/cu.lis
(written once, against interfaces only), the environment as a container under policies (a variable the policy
refuses is never revealed, not even its name), and what `set` means for a provider that is a separate process.
Findings: coreutils/findings/env.md. Needs cargo."""

import os
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from test_proc import BIN, build, modules       # noqa: E402

import lisse                                   # noqa: E402
from lisse import Fault                        # noqa: E402
from lisse.sdk import ProcessProvider          # noqa: E402

# what the provider inherits: ProcessProvider has no env parameter, so a test can only set the host's own
# environment before starting it (findings/env.md)
VARS = {"CU_T_PLAIN": "alpha beta\ngamma\n", "CU_T_TOKEN": "s3cret-token", "CU_T_EMPTY": ""}

READ_ONLY_PLAIN = '''r => if r.action == "env.tree.read" then auth.allow
  else if (r.action == "env.entry.read" || r.action == "env.content.read")
          && all(r.resources, x => x.type == "Var" && starts_with(x.ref, "CU_T_") && !contains(x.ref, "TOKEN"))
       then auth.allow
  else if r.action == "proc.exec" then auth.allow
  else if all(r.resources, x => x.type == "Exec" || x.type == "Output") then auth.allow
  else auth.deny'''


class Env(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build("cu-env", "cu-proc")

    def setUp(self):
        self.saved = {k: os.environ.get(k) for k in VARS}
        os.environ.update(VARS)
        self.rt = lisse.Runtime(modules=modules())
        self.env = ProcessProvider([os.path.join(BIN, "cu-env")])
        self.proc = ProcessProvider([os.path.join(BIN, "cu-proc")])
        for k, v in self.saved.items():                         # the host's own environment is left as it was
            if v is None:
                os.environ.pop(k)
            else:
                os.environ[k] = v
        self.rt.register(self.env)
        self.rt.register(self.proc)
        self.ctx = self.rt.create_context("alice", "auth.allow_all")

    def tearDown(self):
        for p in (self.env, self.proc):
            p.close()
            p.proc.stdout.close()

    def go(self, src, ctx=None):
        return self.rt.execute(self.rt.run(src), context=ctx or self.ctx)

    def fault(self, src, ctx=None):
        with self.assertRaises(Fault) as cm:
            self.go(src, ctx)
        return cm.exception

    # ---- the generic consumers

    def test_cat_head_grep_wc_stat_zero_glue(self):
        v = self.go('do Extension { let r = ref("Var", "CU_T_PLAIN"); a <- cu.cat(r); b <- cu.head(r, 1); '
                    'c <- cu.grep(r, "gam"); d <- cu.wc(r); e <- cu.stat(r); f <- cu.tail(r, 1); '
                    '<- Extension.pure([a, b, c, d, e, f]) }')
        a, b, c, d, e, f = v
        self.assertEqual(a, VARS["CU_T_PLAIN"])
        self.assertEqual(b, ["alpha beta"])
        self.assertEqual(c, [{"n": 2, "text": "gamma"}])
        self.assertEqual(d, {"lines": 2, "words": 3, "chars": 17, "bytes": 17})
        self.assertEqual((e["kind"], e["name"], e["size"].value, e["modified"].tag), ("file", "CU_T_PLAIN", 17,
                                                                                     "unknown"))
        self.assertEqual(f, ["gamma"])

    def test_empty_and_unset(self):
        self.assertEqual(self.go('cu.cat(ref("Var", "CU_T_EMPTY"))'), "")
        self.assertEqual(self.go('cu.wc(ref("Var", "CU_T_EMPTY"))')["bytes"], 0)
        for src in ('cu.cat(ref("Var", "CU_T_UNSET"))', 'cu.stat(ref("Var", "CU_T_UNSET"))',
                    'cu.rm(ref("Var", "CU_T_UNSET"))'):
            self.assertEqual(self.fault(src).code, "not_found", src)

    def test_a_name_no_variable_can_have_is_refused_like_a_deny(self):
        for name in ("A=B", ""):
            f = self.fault(f'cu.cat(ref("Var", "{name}"))')
            self.assertEqual(f.code, "denied")

    def test_ls_tree_du_over_the_environment(self):
        v = self.go('do Extension { ks <- cu.ls(ref("Env", "env")); t <- cu.tree(ref("Env", "env")); '
                    'd <- cu.du(ref("Env", "env")); s <- cu.stat(ref("Env", "env")); '
                    '<- Extension.pure([filter(map(ks, k => k.name), n => starts_with(n, "CU_T_")), '
                    'filter(t, n => starts_with(n, "CU_T_")), d.files == len(ks), s.kind]) }')
        self.assertEqual(v, [sorted(VARS), sorted(VARS), True, "dir"])

    # ---- policies: names are revealed only when allowed

    def test_a_refused_variable_is_never_revealed(self):
        ctx = self.rt.create_context("alice", READ_ONLY_PLAIN)
        for src in ('Extension.map(cu.ls(ref("Env", "env")), ks => map(ks, k => k.name))',
                    'Extension.map(env.vars({}), ks => map(ks, k => k.name))',
                    'Extension.map(env.export({}), keys)',
                    'Extension.map(cu.tree(ref("Env", "env")), x => x)'):
            names = self.go(src, ctx)
            self.assertEqual(sorted(names), ["CU_T_EMPTY", "CU_T_PLAIN"], src)    # not TOKEN, not HOME, ...
        self.assertEqual(self.fault('cu.cat(ref("Var", "CU_T_TOKEN"))', ctx).code, "denied")
        # refused and unset are worded alike: no existence oracle
        self.assertEqual(self.fault('cu.cat(ref("Var", "CU_T_TOKEN"))', ctx).message,
                         self.fault('env.get({of: ref("Var", "CU_T_TOKEN_UNSET")})', ctx).message
                         .replace("env.get", "env.open"))

    def test_export_reads_values_under_their_own_action(self):
        ctx = self.rt.create_context("alice", '''r => if r.action == "env.content.read"
            && all(r.resources, x => x.ref == "CU_T_PLAIN") then auth.allow else auth.deny''')
        self.assertEqual(self.go('env.export({})', ctx), {"CU_T_PLAIN": VARS["CU_T_PLAIN"]})

    # ---- set: this provider's copy only

    def test_set_and_remove_change_this_providers_copy_only(self):
        v = self.go('do Extension { _ <- env.set({of: ref("Var", "CU_T_NEW"), value: "v1"}); '
                    'a <- cu.cat(ref("Var", "CU_T_NEW")); _ <- cu.rm(ref("Var", "CU_T_PLAIN")); '
                    'b <- attempt(cu.cat(ref("Var", "CU_T_PLAIN"))); '
                    # a program cu-proc starts has cu-proc's environment: the host's, not cu-env's copy
                    'j <- proc.exec({argv: ["sh", "-c", "echo ${CU_T_NEW-unset} ${CU_T_PLAIN+set}"]}); '
                    'c <- cu.cat(j.stdout); <- Extension.pure([a, b, c]) }')
        self.assertEqual(v[0], "v1")
        self.assertEqual(v[1].value["code"], "not_found")
        self.assertEqual(v[2], "unset set\n")
        self.assertNotIn("CU_T_NEW", os.environ)                   # the host is untouched
        other = ProcessProvider([os.path.join(BIN, "cu-env")])     # and so is another instance of the provider
        try:
            rt = lisse.Runtime(modules=modules())
            rt.register(other)
            f = rt.execute(rt.run('attempt(env.get({of: ref("Var", "CU_T_NEW")}))'),
                           context=rt.create_context("x", "auth.allow_all"))
            self.assertEqual(f.value["code"], "not_found")
        finally:
            other.close()
            other.proc.stdout.close()

    def test_to_give_a_program_variables_the_program_passes_them(self):
        # the composition `set` can't be: read here, hand to the launcher (two lines of glue in the program)
        only_cu = ('r => if r.action == "env.entry.read" || r.action == "env.content.read" then '
                   '(if all(r.resources, x => starts_with(x.ref, "CU_T_")) then auth.allow else auth.deny) '
                   'else auth.allow')
        export_exec = ('do Extension { e <- env.export({}); '
                       'j <- proc.exec({argv: ["printenv", "CU_T_NEW"], env: e, clear_env: true}); <- cu.cat(j.stdout) }')
        self.go('env.set({of: ref("Var", "CU_T_NEW"), value: "v1"})')
        self.assertEqual(self.go(export_exec, self.rt.create_context("alice", only_cu)), "v1\n")
        # the whole environment can carry a loader variable (LD_*, PYTHONPATH...): cu-proc refuses it in env
        # (findings/proc.md R5), so a program exports only what it means to pass (here: what the policy lets it read)
        self.go('env.set({of: ref("Var", "LD_PRELOAD"), value: ""})')
        e = self.fault(export_exec)
        self.assertEqual(e.code, "denied")
        self.assertIn("--allow-loader-env", str(e))

    def test_export_under_a_policy_keeps_secrets_out_of_the_child(self):
        ctx = self.rt.create_context("alice", READ_ONLY_PLAIN)
        v = self.go('do Extension { e <- env.export({}); j <- proc.exec({argv: ["env"], env: e, clear_env: true}); '
                    '<- cu.cat(j.stdout) }', ctx)
        self.assertEqual(v, "CU_T_EMPTY=\nCU_T_PLAIN=alpha beta\ngamma\n\n")      # nothing else: no HOME, no TOKEN

    def test_a_hidden_variable_reaches_a_child_unless_the_policy_requires_clear_env(self):
        # findings/env.md "Two providers, one secret": every provider process inherits the host's environment, so a
        # child cu-proc starts has the variable cu-env's policy hides; only a policy that looks at exec's arguments
        # closes that (no target, no resource: it can't be said in terms of the variable)
        ctx = self.rt.create_context("alice", READ_ONLY_PLAIN)
        self.assertEqual(self.fault('cu.cat(ref("Var", "CU_T_TOKEN"))', ctx).code, "denied")
        leak = self.go('Extension.flat_map(proc.exec({argv: ["printenv", "CU_T_TOKEN"]}), j => cu.cat(j.stdout))', ctx)
        self.assertEqual(leak, "s3cret-token\n")
        strict = self.rt.create_context("alice", READ_ONLY_PLAIN.replace(
            'r.action == "proc.exec" then auth.allow',
            'r.action == "proc.exec" then (if r.args?.clear_env ?? false then auth.allow else auth.deny)'))
        self.assertEqual(self.fault('proc.exec({argv: ["printenv", "CU_T_TOKEN"]})', strict).code, "denied")
        self.assertEqual(self.go('do Extension { e <- env.export({}); j <- proc.exec({argv: ["printenv", "CU_T_TOKEN"], '
                                 'env: e, clear_env: true}); s <- proc.wait({of: j.exec, seconds: 10}); '
                                 'o <- cu.cat(j.stdout); <- Extension.pure([o, s.code]) }', strict)[0], "")

    def test_writable_cp_into_a_variable(self):
        v = self.go('do Extension { j <- proc.exec({argv: ["printf", "from a program"]}); '
                    '_ <- cu.cp(j.stdout, ref("Var", "CU_T_COPY")); _ <- cu.cp(ref("Var", "CU_T_COPY"), '
                    'ref("Var", "CU_T_COPY2")); a <- cu.cat(ref("Var", "CU_T_COPY2")); '
                    '<- Extension.pure(a) }')
        self.assertEqual(v, "from a program")

    def test_write_needs_its_action(self):
        ctx = self.rt.create_context("alice", READ_ONLY_PLAIN)
        for src in ('env.set({of: ref("Var", "CU_T_PLAIN"), value: "x"})', 'cu.rm(ref("Var", "CU_T_PLAIN"))',
                    'Extension.flat_map(interfaces.resolve(iface.Writable, ref("Var", "CU_T_PLAIN")), w => w.create())'):
            self.assertEqual(self.fault(src, ctx).code, "denied", src)
        self.assertEqual(self.go('cu.cat(ref("Var", "CU_T_PLAIN"))', ctx), VARS["CU_T_PLAIN"])

    def test_one_search_reaches_variables_and_processes(self):
        # cu.search discovers every Searchable: this provider's variables and cu-proc's processes, neither named
        got = self.go('do Extension { j <- proc.exec({argv: ["sleep", "30"]}); hits <- cu.search("CU_T_PLAIN"); '
                      'ps <- cu.search("sleep"); _ <- cu.stop(j.exec); '
                      '<- Extension.pure([map(hits, h => [h.ref.type, h.ref.ref]), '
                      'len(filter(ps, h => h.ref.type == "Process")) >= 1]) }')
        self.assertEqual(got[0], [["Var", "CU_T_PLAIN"]])
        self.assertTrue(got[1])
        # under a policy: only what it allows (the token's value is never searched)
        ctx = self.rt.create_context("alice", READ_ONLY_PLAIN.replace(
            'r.action == "env.tree.read"', 'r.action == "env.search" || r.action == "env.tree.read"'))
        self.assertEqual(self.go('Extension.map(cu.search("s3cret"), hs => len(hs))', ctx), 0)
        self.assertEqual(self.go('Extension.map(cu.search("CU_T_"), hs => map(hs, h => h.ref.ref))', ctx),
                         ["CU_T_EMPTY", "CU_T_PLAIN"])


if __name__ == "__main__":
    unittest.main()
