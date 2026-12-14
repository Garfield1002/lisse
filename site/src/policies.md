title: Decide what runs — Lisse
# Decide what runs

<p class="lead">Every operation a program reaches is decided by the client's policy, just before it runs. This
guide covers writing policies, asking the user, and the limits a host can set.</p>

## Contexts

A **context** is one client as the host sees it: a name (the **principal**) and a **policy**. The host creates
one per client, typically after checking the client's credentials, and runs that client's programs in it:

```python
alice = rt.create_context("alice", 'r => if r.action == "read" then auth.allow else auth.deny')
rt.execute(plan, context=alice)
```

The policy can be Lisse source text (as above), a Lisse function value, a module name such as
`"policies.client"`, or a Python function of the request that returns `"allow"`, `"ask"` or `"deny"`.

## The request

Before each operation, the host builds a request and passes it to the policy:

| field | example | meaning |
|---|---|---|
| `principal` | `"alice"` | who is asking: the context's name |
| `operation` | `"notes.tag"` | the operation being called |
| `provider` | `"org.example.notes"` | the provider that serves it |
| `action` | `"tag"` | what it does, as the provider declared it |
| `resources` | `[ref("Note", "q3")]` | what it targets, in canonical form |
| `args` | `{of: ref("Note", "q3"), tag: "money"}` | the actual arguments |
| `elevated` | `false` | whether an approved `sudo` is in effect |

Requests carry a few more fields (`locations`, `authority`, `provenance`, `secondary`, `via`) for providers that
call other providers; see [the reference](reference.md#the-request).

## Writing a policy

A policy is a plain function from a request to `auth.allow`, `auth.ask` or `auth.deny`. Anything else, or a policy
that fails, counts as `deny`.

```lisse
let policy = r =>
  if r.action == "read" then auth.allow
  else if r.action == "tag" then auth.ask
  else auth.deny;
[policy({action: "read"}), policy({action: "tag"}), policy({action: "delete"})]
// => [#allow, #ask, #deny]
```

The `auth` module has helpers for common shapes. `auth.rules` takes the first rule that matches, and denies if
none does:

```lisse
let policy = auth.rules([
  [r => r.action == "delete", auth.deny],
  [r => r.provider == "org.example.notes", auth.allow]
]);
[policy({action: "read", provider: "org.example.notes"}), policy({action: "read", provider: "org.example.git"})]
// => [#allow, #deny]
```

| helper | gives |
|---|---|
| `auth.allow_all`, `auth.deny_all` | a policy that always allows, or always denies |
| `auth.when(pred, d)` | `d` when `pred(request)` holds, otherwise deny |
| `auth.rules([[pred, d], ...])` | the first rule whose predicate holds decides; none: deny |
| `auth.both(p, q)`, `auth.all_of([p, ...])` | every policy must agree: the strictest answer wins |
| `auth.on_resources(pred)` | a predicate: the request has resources, and all satisfy `pred` |
| `auth.under(root)`, `auth.any_under(root)` | predicates: every resource, or some resource, lies under `root` (in a hierarchy). Allow with `under`, deny with `any_under`: a copy out of `/secret` has one resource inside and one outside. `root` must be written in canonical form |
| `auth.beneath(root, d)` | `d` for requests whose resources all lie under `root` (in a hierarchy), else deny |

For example, read-only access to public files:

```lisse demo
let public = auth.when(auth.on_resources(f => starts_with(f.ref, "/public/")), auth.allow);
[public({resources: [ref("File", "/public/a.txt")]}), public({resources: [ref("File", "/home/a.txt")]})]
// => [#allow, #deny]
```

Policies are ordinary Lisse, so you can keep them in a module file and test them like any other function.

## Ask the user: `ask` and `sudo`

`auth.ask` means "allowed, if the user approves". A program asks for approval by wrapping a computation in
`extension.sudo`. The host calls the context's `approve` function once, with a description of what the
computation will do. If it returns `True`, every `ask` inside that computation is allowed.

```python run
from examples.tour.demo import runtime

def approve(request):              # your UI: show the user what will happen, and ask
    print("approve?", [step["cmd"] for step in request["effects"]["known"]])
    return True

rt, clients = runtime(approve=approve)
plan = rt.run('''extension.sudo(do {
  hits <- notes.search({query: "budget"});
  _ <- traverse(hits, h => notes.tag({of: h, tag: "money"}));
  tagged <- notes.find({tag: "money"});
  tagged
})''')
print(len(rt.execute(plan, context=clients["careful"])))   # -> approve? ['notes.search']
# -> 2
```

The approval lists only `notes.search`: the tags depend on the search's results, so they aren't known before it
runs (`request["effects"]["dynamic"]` is `True`). One approval still covers them. The rules:

- A `deny` stays a `deny` inside `sudo`.
- Outside an approved `sudo`, `ask` is refused.
- The approval ends when the computation ends, whether it succeeds or fails. Nothing started inside it keeps it.

## Narrow a computation: `restrict`

A program can run part of itself with less authority, for example to run someone else's code read-only:

```lisse demo
extension.restrict(
  r => if r.action == "read" then auth.allow else auth.deny,
  notes.tag({of: ref("Note", "pizza"), tag: "dinner"}))
// => fault denied
```

Decisions combine by **intersection**: deny beats ask, and ask beats allow. A restriction can only remove
authority. Here `alice` may do anything, yet the tag is refused.

## When a step is refused

A refused step stops the program with the fault `denied`, and the operation never runs. To handle the refusal
instead, wrap the step in `attempt`:

```lisse demo reader
do {
  result <- attempt(notes.tag({of: ref("Note", "pizza"), tag: "dinner"}));
  match result { ok(_) => "tagged", err(e) => "skipped: " + e.code }
}
// => "skipped: denied"
```

## Change your mind: revoking

`context.set_policy(new_policy)` applies from the next decision, including steps of programs already running,
streams already open and nested calls in flight.

## Limits

A policy decides *what* runs. The host also controls *how much*:

- `rt.execute(plan, context=ctx, max_effects=1000)` caps the number of operations one execution calls (the
  fault `effects`).
- `lisse.Runtime(poll=f)`: `f` is called regularly while Lisse computes. Raise `lisse.Fault("cancelled", ...)`
  from it to stop a program that runs too long. Lisse has no built-in step limit.

Neither fault can be caught by the program.

## Seeing every decision

`lisse.Runtime(audit=f)` calls `f` with every decision: who, which operation, which resources, and the answer.
Use it for logs, or to show a user what an integration did.

Next: [write generic code](interfaces.md).
