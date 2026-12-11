//! cu-env: environment variables as Lisse resources (coreutils/PLAN.md, findings/env.md).
//!
//! Whose environment: this provider's own, which it inherited from the host that started it. It is a snapshot
//! taken at start, held in memory: `set` and `remove` change that copy and nothing else (not the host, not another
//! provider, not a program another provider runs, not the user's shell). To give a program variables, a Lisse
//! program reads them here and passes them to that program's launcher (`proc.exec({argv, env})`): `export` gives the
//! variables this context may read as a record for exactly that.
//!
//! Resource types:
//!
//! * `Var`: a variable, by its name (any text without `=` or NUL; case-sensitive). Readable (its value), Openable
//!   (its value as one byte chunk), Stat (kind file, size: the value's bytes), Removable (unset, in this copy).
//! * `Env`: the environment as a container (only id `env`): Listable (the variables this context may see), Stat.
//!
//! A variable whose name or value isn't UTF-8 is left out (a Lisse Str is text).

use lisse_provider::{Ctx, Effect, EffectError, Item, Json, Out, Provider};
use std::cell::RefCell;
use std::collections::BTreeMap;
use std::rc::Rc;

const NAME_MAX: usize = 4096;
const VALUE_MAX: usize = 1 << 20;

fn err(code: &str, msg: &str) -> EffectError {
    EffectError::new(code, msg)
}
fn known(v: Json) -> Json {
    Json::obj(&[("$tag", Json::str("known")), ("value", v)])
}
fn unknown(reason: &str) -> Json {
    Json::obj(&[("$tag", Json::str("unknown")), ("value", Json::str(reason))])
}
fn stat_record(kind: &str, size: Json, modified: Json, name: &str) -> Json {
    Json::obj(&[("kind", Json::str(kind)), ("size", size), ("modified", modified), ("name", Json::str(name))])
}

/// A variable's name as it is (no case folding: Unix names are case-sensitive), refused when no variable could
/// have it. Pure: whether it is set is the operation's to say.
fn canon_var(name: &str) -> Option<String> {
    if name.is_empty() || name.len() > NAME_MAX || name.contains('=') || name.contains('\0') {
        None
    } else {
        Some(name.to_string())
    }
}

type Vars = Rc<RefCell<BTreeMap<String, String>>>;

/// A writer of a variable's new value: set when the writer is closed (nothing changes before, nor if abandoned).
struct VarSink {
    vars: Vars,
    name: String,
    buf: Vec<u8>,
}
impl lisse_provider::Sink for VarSink {
    fn write(&mut self, item: Item) -> Result<(), EffectError> {
        let b = match item {
            Item::Bytes(b) => b,
            Item::Value(Json::Str(s)) => s.into_bytes(),
            _ => return Err(err("arg", "a variable's writer takes Bytes (or text)")),
        };
        if self.buf.len() + b.len() > VALUE_MAX {
            return Err(err("failed", "a value is at most 1 MiB"));
        }
        self.buf.extend_from_slice(&b);
        Ok(())
    }
    fn finish(self: Box<Self>) -> Result<(), EffectError> {
        let v = String::from_utf8(self.buf).map_err(|_| err("failed", "a variable's value is text (UTF-8)"))?;
        if v.contains('\0') {
            return Err(err("failed", "a value has no NUL character"));
        }
        self.vars.borrow_mut().insert(self.name, v);
        Ok(())
    }
}

fn value(vars: &Vars, args: &Json) -> Result<String, EffectError> {
    let name = args.get("of")?.ref_id()?;
    vars.borrow().get(name).cloned().ok_or_else(|| err("not_found", &format!("{name} isn't set")))
}

/// The names this context may see, each asked (`action` on the Var) before it is revealed.
fn visible(ctx: &mut Ctx, vars: &Vars, action: &str) -> Vec<String> {
    let names: Vec<String> = vars.borrow().keys().cloned().collect();
    names.into_iter().filter(|n| ctx.allows(action, "Var", n)).collect()
}

const ENTRIES: &str = "List<{ref: Any, name: Str, kind: Str}>";
const STAT: &str = "{kind: Str, size: Known<Int>, modified: Known<Num>, name: Str}";

/// Make this process not dumpable (Linux, best effort): its /proc/PID/environ, mem, maps... become readable by root
/// only, so a program of the same user (one cu-proc runs, a file cu-fs reads) can't read this provider's environment
/// (findings/env.md 2). Reset by execve: the programs a provider starts are dumpable again. Also: no core dumps, no
/// ptrace attach (gdb, strace -p) without CAP_SYS_PTRACE.
#[cfg(target_os = "linux")]
fn not_dumpable() {
    extern "C" {
        fn prctl(option: i32, ...) -> i32;
    }
    const PR_SET_DUMPABLE: i32 = 4;
    unsafe { prctl(PR_SET_DUMPABLE, 0u64, 0u64, 0u64, 0u64) };
}
#[cfg(not(target_os = "linux"))]
fn not_dumpable() {}

fn main() {
    not_dumpable();
    let mut p = Provider::new("org.lisse.coreutils.env", "env", "0.1");
    p.resource_type("Var", Some(canon_var));
    p.resource_type("Env", Some(|id: &str| if id == "env" { Some(id.to_string()) } else { None }));
    let vars: Vars = Rc::new(RefCell::new(
        std::env::vars_os().filter_map(|(k, v)| Some((k.into_string().ok()?, v.into_string().ok()?))).collect(),
    ));

    let v = vars.clone();
    p.effect(
        Effect::new("get", "{of: Ref<Var>}", "Str").action("env.content.read").target("of")
            .doc("Its value (not_found when it isn't set)."),
        move |_, args| Ok(Out::Value(Json::Str(value(&v, args)?))),
    );
    let v = vars.clone();
    p.effect(
        Effect::new("open", "{of: Ref<Var>}", "Any").action("env.content.read").target("of")
            .doc("Its value as a byte stream (one chunk)."),
        move |_, args| {
            let bytes = value(&v, args)?.into_bytes();
            let items: Vec<Item> = if bytes.is_empty() { vec![] } else { vec![Item::Bytes(bytes)] };
            Ok(Out::Stream(Box::new(items.into_iter())))
        },
    );
    let v = vars.clone();
    p.effect(
        Effect::new("stat", "{of: Ref<Var>}", STAT).action("env.entry.read").target("of")
            .doc("kind file, size: its value's length in bytes, modified unknown (the environment keeps no times)."),
        move |_, args| {
            let name = args.get("of")?.ref_id()?.to_string();
            let len = value(&v, args)?.len();
            Ok(Out::Value(stat_record("file", known(Json::Num(len as f64)),
                                      unknown("the environment keeps no times"), &name)))
        },
    );
    let v = vars.clone();
    p.effect(
        Effect::new("set", "{of: Ref<Var>, value: Str}", "Null").action("env.content.write").target("of")
            .doc("Set it in this provider's copy of the environment only (see `export` to pass it to a program)."),
        move |_, args| {
            let name = args.get("of")?.ref_id()?.to_string();
            let val = args.get("value")?.as_str()?;
            if val.contains('\0') || val.len() > VALUE_MAX {
                return Err(err("arg", "a value has no NUL character and at most 1 MiB"));
            }
            v.borrow_mut().insert(name, val.to_string());
            Ok(Out::Value(Json::Null))
        },
    );
    let v = vars.clone();
    p.effect(
        Effect::new("create", "{of: Ref<Var>}", "Any").action("env.content.write").target("of")
            .doc("A writer of its new value, set (in this provider's copy only) when the writer is closed."),
        move |_, args| {
            let name = args.get("of")?.ref_id()?.to_string();
            Ok(Out::Writer(Box::new(VarSink { vars: v.clone(), name, buf: vec![] })))
        },
    );
    let v = vars.clone();
    p.effect(
        Effect::new("remove", "{of: Ref<Var>}", "Null").action("env.entry.remove").target("of")
            .doc("Unset it, in this provider's copy of the environment only (not_found when it isn't set)."),
        move |_, args| {
            let name = args.get("of")?.ref_id()?;
            match v.borrow_mut().remove(name) {
                Some(_) => Ok(Out::Value(Json::Null)),
                None => Err(err("not_found", &format!("{name} isn't set"))),
            }
        },
    );
    let v = vars.clone();
    p.effect(
        Effect::new("vars", "{}", ENTRIES).action("env.tree.read").domain()
            .doc("The variables this context may see (each asked as env.entry.read before it is revealed)."),
        move |ctx, _| {
            let out = visible(ctx, &v, "env.entry.read").iter()
                .map(|n| Json::obj(&[("ref", Json::reference("Var", n)), ("name", Json::str(n)),
                                     ("kind", Json::str("file"))]))
                .collect();
            Ok(Out::Value(Json::Arr(out)))
        },
    );
    let v = vars.clone();
    p.effect(
        Effect::new("list", "{of: Ref<Env>}", ENTRIES).action("env.tree.read").target("of")
            .doc("The environment as a container: the variables this context may see."),
        move |ctx, _| {
            let out = visible(ctx, &v, "env.entry.read").iter()
                .map(|n| Json::obj(&[("ref", Json::reference("Var", n)), ("name", Json::str(n)),
                                     ("kind", Json::str("file"))]))
                .collect();
            Ok(Out::Value(Json::Arr(out)))
        },
    );
    let v = vars.clone();
    p.effect(
        Effect::new("env_stat", "{of: Ref<Env>}", STAT).action("env.entry.read").target("of"),
        move |_, _| {
            let _ = &v;
            Ok(Out::Value(stat_record("dir", unknown("an environment has no content of its own"),
                                      unknown("the environment keeps no times"), "env")))
        },
    );
    let v = vars.clone();
    p.effect(
        Effect::new("export", "{}", "Map<Str>").action("env.content.read").domain()
            .doc("The variables this context may read (each asked as env.content.read), as a record of values: what \
                  to give proc.exec's env to run a program in this environment."),
        move |ctx, _| {
            let names = visible(ctx, &v, "env.content.read");
            let vars = v.borrow();
            let m: BTreeMap<String, Json> =
                names.into_iter().filter_map(|n| Some((n.clone(), Json::Str(vars.get(&n)?.clone())))).collect();
            // a record with a key starting with $ must be escaped (docs/PROTOCOL.md)
            let rec = Json::Obj(m);
            let escape = matches!(&rec, Json::Obj(m) if m.keys().any(|k| k.starts_with('$')));
            Ok(Out::Value(if escape { Json::obj(&[("$record", rec)]) } else { rec }))
        },
    );

    let v = vars.clone();
    p.effect(
        Effect::new("search", "{query: Str}", "List<{ref: Any, title: Str}>").action("env.search").domain()
            .doc("Variables whose name contains the query (env.entry.read asked first), or whose value does (only \
                  where env.content.read is allowed too)."),
        move |ctx, args| {
            let q = args.get("query")?.as_str()?.to_string();
            let mut out = vec![];
            for n in visible(ctx, &v, "env.entry.read") {
                let hit = n.contains(&q) || (ctx.allows("env.content.read", "Var", &n)
                                             && v.borrow().get(&n).is_some_and(|x| x.contains(&q)));
                if hit {
                    out.push(Json::obj(&[("ref", Json::reference("Var", &n)), ("title", Json::str(&n))]));
                }
            }
            Ok(Out::Value(Json::Arr(out)))
        },
    );

    p.implements("Var", "std.content:Readable", &[("get", "get")]);
    p.implements("Var", "cu.content:Openable", &[("open", "open")]);
    p.implements("Var", "cu.entry:Stat", &[("stat", "stat")]);
    p.implements("Var", "cu.content:Writable", &[("create", "create")]);
    p.implements("Var", "cu.entry:Removable", &[("remove", "remove")]);
    p.implements("Var", "std.search:Searchable", &[("search", "search")]);
    p.implements("Env", "cu.tree:Listable", &[("list", "list")]);
    p.implements("Env", "cu.entry:Stat", &[("stat", "env_stat")]);
    p.serve();
}
