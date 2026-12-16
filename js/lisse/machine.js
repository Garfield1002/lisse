/* The evaluator: a CEK-style machine over the canonical AST (spec/core.md). Port of lisse/machine.py (the reference).
 *
 * The continuation is an explicit stack of frames, so a call in tail position replaces the current state (proper
 * tail calls) and non-tail recursion is limited by memory, never by the JavaScript stack.
 *
 * Natives that call Lisse functions are generator functions: they yield Call(f, args) or Eval(expr, env) requests
 * and receive the result; the machine keeps the suspended generator in a frame. A fault unwinds the stack; each
 * suspended generator on the way gets it thrown in (that is how attempt catches). A generator, or a plain native,
 * may finish with TailCall/TailEval to continue in tail position.
 *
 * A prepared AST (core.js): free identifiers are Global instances, local ones strings, records and let groups Maps,
 * a parameter a string or a Map {name, type?, default?}, quoted data Lisse values.
 *
 * A run may be sliced (call_sliced, resume): every POLL_EVERY steps, once the clock passes the run's deadline, the
 * machine stops and gives a Paused (its whole state), which resume continues later: cooperative scheduling for the
 * asynchronous executor (spec/embedding.md §5). Only the outermost run of a call_sliced pauses.
 */
(function () {
  "use strict";
  const L = globalThis.Lisse || (globalThis.Lisse = {});
  const { RUNNING, Fault, Tagged, Closure, Native, Partial, Param, NOPAY, ABSENT, describe, quote, equal, kind } = L.values;
  const { Global } = L.core;

  const POLL_EVERY = 1024;
  const now = typeof performance === "object" && performance !== null && typeof performance.now === "function"
    ? () => performance.now() / 1000 : () => Date.now() / 1000;      // seconds, monotonic where the platform has it

  /* A sliced run stopped at its deadline: the loop's registers and stack, continued by Machine.resume. */
  class Paused {
    constructor(regs, stack) {
      this.regs = regs;
      this.stack = stack;
    }

    /* Abandon the run: close its suspended generators, innermost first (their cleanups run now). */
    close() {
      const stack = this.stack || [];
      this.stack = null;
      for (let i = stack.length - 1; i >= 0; i--) {
        if (stack[i] instanceof GenF) {
          try { stack[i].gen.return(); } catch (e) { /* abandoned regardless */ }
        }
      }
    }
  }

  class Env {
    /* A scope frame. vars: a Map. top: the frame where Global identifiers are looked up (see machine.py). */
    constructor(vars_, parent, top = false) {
      this.vars = vars_;
      this.parent = parent;
      this.top = (top || parent === null || parent === undefined) ? this : parent.top;
    }
  }

  const UNINIT = { toString() { return "<uninitialized>"; } };     // a letrec name before its initializer returned

  function lookup(env, name) {
    while (env !== null && env !== undefined) {
      const vs = env.vars;
      if (vs.has(name)) {
        const v = vs.get(name);
        if (v === UNINIT)
          throw new Fault("uninitialized", `${quote(name)} is read before its recursive definition is complete`);
        return v;
      }
      env = env.parent;
    }
    throw new Fault("unbound", `unbound name ${quote(name)}`);
  }

  // ----------------------------------------------------------------------------------------------------- requests

  class Call {
    constructor(fn, args, named = null) { this.fn = fn; this.args = args; this.named = named; }
  }

  class Eval {
    constructor(expr, env) { this.expr = expr; this.env = env; }
  }

  class TailCall extends Call {}

  class TailEval extends Eval {}

  // ------------------------------------------------------------------------------------------------------- frames

  class AppF { constructor(e, env) { this.e = e; this.env = env; this.vals = []; } }
  class RecF { constructor(e, keys, env) { this.e = e; this.keys = keys; this.env = env; this.acc = new Map(); this.i = 0; } }
  class IfF { constructor(e, env) { this.e = e; this.env = env; } }
  class LetF { constructor(e, keys, env) { this.e = e; this.keys = keys; this.env = env; this.acc = new Map(); this.i = 0; } }
  class LetrecF { constructor(e, keys, env) { this.e = e; this.keys = keys; this.env = env; this.i = 0; } }
  class MatchF { constructor(e, env) { this.e = e; this.env = env; } }
  class GenF { constructor(gen) { this.gen = gen; } }

  const EVAL = 0, RET = 1, APPLY = 2;

  function make_closure(e, env) {
    const params = [];
    for (const p of e[1]) {
      if (typeof p === "string") params.push(new Param(p));
      else params.push(new Param(p.get("name"), p.has("type") ? p.get("type") : ABSENT,
        p.has("default") ? p.get("default") : ABSENT));
    }
    const ret = e.length === 4 && e[3].has("returns") ? e[3].get("returns") : ABSENT;
    return new Closure(params, e[2], ret, env, e);
  }

  function fn_name(f) {
    if (f instanceof Native) return f.name;
    if (f instanceof Partial) return fn_name(f.fn);
    const name = f !== null && typeof f === "object" ? f.name : undefined;      // a host command
    return typeof name === "string" ? name : "function";
  }

  function native_args(f, pos, named) {
    /* Arrange a native's arguments by its parameter list (positional fill the unbound parameters in order). */
    const params = f.params;
    const has_named = named && named.size > 0;
    if (has_named) {
      const names = new Set(params.map(p => p[0]));
      for (const k of named.keys())
        if (!names.has(k)) throw new Fault("arg", `${f.name} has no parameter ${quote(k)}`);
    }
    const out = [];
    let i = 0;
    for (const [name, required] of params) {
      if (has_named && named.has(name)) out.push(named.get(name));
      else if (i < pos.length) out.push(pos[i++]);
      else if (required) throw new Fault("arity", `${f.name}: missing argument ${name}`);
      else out.push(NOPAY);
    }
    if (i < pos.length) {
      if (f.rest) {
        out.push(pos.slice(i));
        return out;
      }
      throw new Fault("arity", `${f.name}: too many arguments (${pos.length} given)`);
    }
    if (f.rest) out.push([]);
    return out;
  }

  function internal(ex) {
    const name = ex && ex.constructor ? ex.constructor.name : typeof ex;
    const f = new Fault("internal", `internal error (${name}: ${ex && ex.message !== undefined ? ex.message : ex})`);
    f.cause = ex;
    return f;
  }

  class Machine {
    /* One evaluation context: the global environment and hooks. check / conforms: the library's natives. */
    constructor(globals_env, poll = null) {
      this.globals = globals_env;
      this.poll = poll;
      this.check = null;
      this.conforms = null;
      this.steps = 0;
    }

    run(expr, env = null) {
      const top = new Env(new Map(), env || this.globals, true);
      try {
        return this._run(EVAL, expr, top, null, null);
      } catch (ex) {
        if (ex instanceof Fault) throw ex;
        if (ex instanceof RangeError && /call stack/i.test(String(ex.message)))
          throw new Fault("internal", "host stack exhausted (a bug: evaluation must not recurse)");
        throw internal(ex);
      }
    }

    call(f, args, named = null) {
      try {
        return this._run(APPLY, null, null, f, [Array.from(args), named]);
      } catch (ex) {
        if (ex instanceof Fault) throw ex;
        throw internal(ex);
      }
    }

    /* call, stopping once now() (seconds) passes `deadline` (checked every POLL_EVERY steps): gives the result, or a
       Paused to pass to resume. */
    call_sliced(f, args, deadline) {
      try {
        return this._run(APPLY, null, null, f, [Array.from(args), null], null, null, deadline);
      } catch (ex) {
        if (ex instanceof Fault) throw ex;
        throw internal(ex);
      }
    }

    /* Continue a Paused run until it ends (its result) or passes the new deadline (a Paused again). */
    resume(paused, deadline) {
      const stack = paused.stack;
      paused.stack = null;
      if (stack === null || stack === undefined) throw new Fault("internal", "this paused run was already resumed");
      const [mode, e, env, fn, args, named, val] = paused.regs;
      try {
        return this._run(mode, e, env, fn, [args, named], stack, val, deadline);
      } catch (ex) {
        if (ex instanceof Fault) throw ex;
        throw internal(ex);
      }
    }

    _run(mode, e, env, fn, argpack, stack = null, val = null, deadline = null) {
      const prev = RUNNING.poll;
      RUNNING.poll = this.poll;
      try {
        return this._loop(mode, e, env, fn, argpack, stack, val, deadline);
      } finally {
        RUNNING.poll = prev;
      }
    }

    _loop(mode, e, env, fn, argpack, stack0 = null, val = null, deadline = null) {
      const stack = stack0 === null ? [] : stack0;
      let [args, named] = argpack ? argpack : [null, null];
      let steps = this.steps;
      const poll = this.poll === undefined ? null : this.poll;
      // the next check point (a multiple of POLL_EVERY), or never: one comparison per step
      let check = poll !== null || deadline !== null ? steps - steps % POLL_EVERY + POLL_EVERY : -1;
      let r;
      for (;;) {
        try {
          for (;;) {
            steps++;
            if (steps === check) {
              check += POLL_EVERY;
              if (poll !== null) poll();
              if (deadline !== null && now() >= deadline) {
                this.steps = steps;
                return new Paused([mode, e, env, fn, args, named, val], stack);
              }
            }
            if (mode === EVAL) {
              if (e instanceof Global) {
                val = lookup(env.top, e.name);
                mode = RET;
              } else if (typeof e === "string") {
                val = lookup(env, e);
                mode = RET;
              } else if (Array.isArray(e)) {
                const h = e[0];
                if (h === "quote") {
                  val = e[1];
                  mode = RET;
                } else if (h === "if") {
                  stack.push(new IfF(e, env));
                  e = e[1];
                } else if (h === "fn") {
                  val = make_closure(e, env);
                  mode = RET;
                } else if (h === "let") {
                  const keys = Array.from(e[1].keys());
                  if (keys.length) {
                    stack.push(new LetF(e, keys, env));
                    e = e[1].get(keys[0]);
                  } else e = e[2];
                } else if (h === "letrec") {
                  const keys = Array.from(e[1].keys());
                  env = new Env(new Map(keys.map(k => [k, UNINIT])), env);
                  if (keys.length) {
                    stack.push(new LetrecF(e, keys, env));
                    e = e[1].get(keys[0]);
                  } else e = e[2];
                } else if (h === "match") {
                  stack.push(new MatchF(e, env));
                  e = e[1];
                } else {
                  // fast path: every part is a name or a scalar (no frame needed)
                  let vals = [];
                  for (const x of e) {
                    if (x instanceof Global) vals.push(lookup(env.top, x.name));
                    else if (typeof x === "string") vals.push(lookup(env, x));
                    else if (Array.isArray(x) || x instanceof Map) { vals = null; break; }
                    else vals.push(x);
                  }
                  if (vals === null) {
                    stack.push(new AppF(e, env));
                    e = h;
                  } else {
                    fn = vals[0]; args = vals.slice(1); named = null;
                    mode = APPLY;
                  }
                }
              } else if (e instanceof Map) {
                if (e.size) {
                  const keys = Array.from(e.keys());
                  stack.push(new RecF(e, keys, env));
                  e = e.get(keys[0]);
                } else {
                  val = new Map();
                  mode = RET;
                }
              } else {
                val = e;
                mode = RET;
              }
            } else if (mode === RET) {
              if (!stack.length) {
                this.steps = steps;
                return val;
              }
              const fr = stack[stack.length - 1];
              if (fr instanceof AppF) {
                const vals = fr.vals;
                vals.push(val);
                const n = vals.length;
                if (n < fr.e.length) {
                  e = fr.e[n]; env = fr.env;
                  mode = EVAL;
                } else {
                  stack.pop();
                  fn = vals[0]; args = vals.slice(1); named = null;
                  mode = APPLY;
                }
              } else if (fr instanceof RecF) {
                fr.acc.set(fr.keys[fr.i], val);
                fr.i++;
                if (fr.i < fr.keys.length) {
                  e = fr.e.get(fr.keys[fr.i]); env = fr.env;
                  mode = EVAL;
                } else {
                  stack.pop();
                  val = fr.acc;
                }
              } else if (fr instanceof IfF) {
                stack.pop();
                if (val === true) e = fr.e[2];
                else if (val === false) e = fr.e[3];
                else throw new Fault("type", `if: the condition must be a Bool, got ${describe(val)}`);
                env = fr.env;
                mode = EVAL;
              } else if (fr instanceof LetF) {
                fr.acc.set(fr.keys[fr.i], val);
                fr.i++;
                if (fr.i < fr.keys.length) {
                  e = fr.e[1].get(fr.keys[fr.i]); env = fr.env;
                } else {
                  stack.pop();
                  e = fr.e[2]; env = new Env(fr.acc, fr.env);
                }
                mode = EVAL;
              } else if (fr instanceof LetrecF) {
                fr.env.vars.set(fr.keys[fr.i], val);
                fr.i++;
                if (fr.i < fr.keys.length) e = fr.e[1].get(fr.keys[fr.i]);
                else {
                  stack.pop();
                  e = fr.e[2];
                }
                env = fr.env;
                mode = EVAL;
              } else if (fr instanceof MatchF) {
                stack.pop();
                const gen = this._match(val, fr.e, fr.env);
                stack.push(new GenF(gen));
                [mode, e, env, fn, args, named, val] = this._resume(stack, gen, null);
              } else if (fr instanceof GenF) {
                [mode, e, env, fn, args, named, val] = this._resume(stack, fr.gen, val);
              } else {
                throw new Fault("internal", `unknown frame ${fr.constructor.name}`);
              }
            } else {    // APPLY
              if (fn instanceof Closure) {
                if (fn.simple && !(named && named.size)) {
                  const ps = fn.params;
                  if (args.length !== ps.length)
                    throw new Fault("arity", `expected ${ps.length} argument${ps.length !== 1 ? "s" : ""}, ` +
                      `got ${args.length}`);
                  const vs = new Map();
                  for (let i = 0; i < ps.length; i++) if (ps[i].name !== "_") vs.set(ps[i].name, args[i]);
                  e = fn.body; env = new Env(vs, fn.env);
                  mode = EVAL;
                } else {
                  const gen = this._bind(fn, args, named);
                  stack.push(new GenF(gen));
                  [mode, e, env, fn, args, named, val] = this._resume(stack, gen, null);
                }
              } else if (fn instanceof Native) {
                const argv = (!(named && named.size) && !fn.rest && args.length === fn.params.length)
                  ? args : native_args(fn, args, named);
                if (fn.gen) {
                  const gen = fn.impl(...argv);
                  stack.push(new GenF(gen));
                  [mode, e, env, fn, args, named, val] = this._resume(stack, gen, null);
                } else {
                  [mode, e, env, fn, args, named, val] = Machine._result(fn.impl(...argv));
                }
              } else if (fn instanceof Partial) {
                if (named && named.size) {
                  for (const k of named.keys())
                    if (fn.bound.has(k)) throw new Fault("rebind", `${quote(k)} is already bound`);
                  named = new Map([...fn.bound, ...named]);
                } else named = fn.bound;
                fn = fn.fn;
              } else {
                const ap = fn !== null && typeof fn === "object" && typeof fn.apply === "function" ? fn : null;
                if (ap === null) throw new Fault("type", `can't call ${describe(fn)}`);
                [mode, e, env, fn, args, named, val] = Machine._result(ap.apply(this, args, named));
              }
            }
          }
        } catch (ex) {
          this.steps = steps;
          let fault = ex;
          if (!(fault instanceof Fault)) throw fault;
          if (fault.fatal) throw fault;
          // unwind to the nearest suspended generator that handles the fault
          for (;;) {
            if (!stack.length) throw fault;
            const fr = stack.pop();
            if (!(fr instanceof GenF)) continue;
            stack.push(fr);
            try {
              [mode, e, env, fn, args, named, val] = this._resume(stack, fr.gen, null, fault);
              break;
            } catch (f2) {
              if (!(f2 instanceof Fault) || f2.fatal) throw f2;
              fault = f2;       // _resume has popped the generator's frame
            }
          }
        }
      }
    }

    // ------------------------------------------------------------------------------------------- generator frames

    static _result(r) {
      if (r instanceof TailCall) return [APPLY, null, null, r.fn, Array.from(r.args), r.named, null];
      if (r instanceof TailEval) return [EVAL, r.expr, r.env, null, null, null, null];
      return [RET, null, null, null, null, null, r];
    }

    _resume(stack, gen, value, fault = null) {
      let step;
      try {
        step = fault !== null ? gen.throw(fault) : gen.next(value);
      } catch (ex) {
        stack.pop();
        throw ex;
      }
      if (step.done) {
        stack.pop();
        return Machine._result(step.value);
      }
      const req = step.value;
      if (req instanceof Call) return [APPLY, null, null, req.fn, Array.from(req.args), req.named, null];
      if (req instanceof Eval) return [EVAL, req.expr, req.env, null, null, null, null];
      throw new Fault("internal", `a native yielded ${req === null ? "null" : typeof req}`);
    }

    // ------------------------------------------------------------------------------------------ calls and match

    * _bind(f, pos, named) {
      const params = f.params;
      named = named || new Map();
      const names = new Set(params.filter(p => p.name !== "_").map(p => p.name));
      for (const k of named.keys()) if (!names.has(k)) throw new Fault("arg", `no parameter ${quote(k)}`);
      let free = 0;
      for (const p of params) if (!named.has(p.name) || p.name === "_") free++;
      if (pos.length > free)
        throw new Fault("arity", `expected at most ${free} argument${free !== 1 ? "s" : ""}, got ${pos.length}`);
      const env = new Env(new Map(), f.env);
      let i = 0;
      for (const p of params) {
        let v;
        if (p.name !== "_" && named.has(p.name)) v = named.get(p.name);
        else if (i < pos.length) v = pos[i++];
        else if (p.default !== ABSENT) v = yield new Eval(p.default, env);
        else throw new Fault("arity", `missing argument ${p.name}`);
        if (p.type !== ABSENT) {
          const t = yield new Eval(p.type, env);
          v = yield new Call(this.check, [v, t, `parameter ${p.name}`]);
        }
        if (p.name !== "_") env.vars.set(p.name, v);
      }
      if (f.ret === ABSENT) return new TailEval(f.body, env);
      const r = yield new Eval(f.body, env);
      const t = yield new Eval(f.ret, env);
      return yield new Call(this.check, [r, t, "the result"]);
    }

    * _match(v, e, env) {
      for (const [pat, body] of e.slice(2)) {
        const binds = new Map();
        const work = [[pat, v]];
        let ok = true;
        while (work.length && ok) {
          const [p, x] = work.pop();
          if (typeof p === "string") {
            if (p !== "_") binds.set(p, x);
          } else if (p instanceof Map) {
            if (!(x instanceof Map)) ok = false;
            else {
              for (const k of p.keys()) if (!x.has(k)) { ok = false; break; }
              if (ok) {
                const parts = Array.from(p.keys()).map(k => [p.get(k), x.get(k)]);
                for (let j = parts.length - 1; j >= 0; j--) work.push(parts[j]);
              }
            }
          } else if (Array.isArray(p)) {
            const h = p[0];
            if (h === "quote") ok = _data_equal(p[1], x);
            else if (h === "list") {
              if (!Array.isArray(x) || x.length !== p.length - 1) ok = false;
              else for (let j = x.length - 1; j >= 0; j--) work.push([p[j + 1], x[j]]);
            } else if (h === "tag") {
              if (!(x instanceof Tagged) || x.tag !== p[1]) ok = false;
              else if (p.length === 3) {
                if (!x.has_value) ok = false;
                else work.push([p[2], x.value]);
              }
            } else if (h === "check") {
              const t = yield new Eval(p[1], env);
              const r = yield new Call(this.conforms, [x, t]);
              if (r === true) work.push([p[2], x]);
              else ok = false;
            } else {    // as
              binds.set(p[1], x);
              work.push([p[2], x]);
            }
          } else {      // a scalar literal
            ok = kind(p) === kind(x) && equal(p, x);
          }
        }
        if (ok) return new TailEval(body, binds.size ? new Env(binds, env) : env);
      }
      throw new Fault("no_match", `no pattern matches ${describe(v)}`);
    }
  }

  function _data_equal(d, x) {
    try {
      return equal(d, x);
    } catch (f) {
      if (f instanceof Fault && f.code === "no_equality") return false;
      throw f;
    }
  }

  L.machine = {
    POLL_EVERY, Paused, now, Env, UNINIT, lookup, Call, Eval, TailCall, TailEval, AppF, RecF, IfF, LetF, LetrecF, MatchF, GenF,
    EVAL, RET, APPLY, make_closure, fn_name, native_args, Machine, _data_equal,
  };
})();
