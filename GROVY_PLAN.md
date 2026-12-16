# Lisse — Extension Standard Library Specification

## 1. Objective

Lisse Core is implemented. The next step is to establish Lisse as a standard programmable interface for independently developed software components.

The extension standard library should allow native libraries, applications and Lisse modules to expose functionality that can be discovered, composed and executed under restricted permissions.

The central objective is **horizontal extensibility**: adding a provider should extend the functionality available to existing consumers, and adding a generic consumer should extend the functionality available for existing providers.

Lisse remains independent of Grovy.

A shell, editor, agent environment or distributed application is a possible consumer of Lisse, not a foundational language abstraction.

Source files use the `.lis` extension.

## 2. Architectural principles

Maintain three layers:

- **Lisse Core:** pure computation, functions, types, contracts, dictionaries, modules and canonical JSON.
- **Extension standard library and hosting API:** interoperable abstractions for effects, permissions, interfaces, resources, asynchronous computation and streams.
- **Applications and providers:** concrete external functionality.

Implement standard library functionality in Lisse wherever practical. Native implementations provide the necessary external behaviour and trusted enforcement.

Avoid introducing new core language constructs.

Reuse existing first-class functions, types, dependent contracts, partial application, computational dictionaries and serialization mechanisms.

---

## 3. Extension monad

`Extension<T>` is the single public computational abstraction for interacting with the extension environment.

Conceptually:

```text
Extension<T> ≃ Context → Async<Result<T, ExecutionError>>
```

This describes its interpretation semantics, not a mandatory implementation representation.

An Extension is a suspended, context-dependent computation.

It supports ordinary monadic operations:

```lisse
extension.pure(value)
extension.map(computation, f)
extension.flat_map(computation, f)
```

It participates in the existing computational dictionary mechanism and `do` notation.

```lisse
let transfer = (source, destination) => do Extension {
    data <- content.get(source);

    <- content.new({
        of: destination,
        from: data
    })
};
```

Calling `transfer` constructs an Extension. It does not transfer anything.

The host explicitly executes the resulting computation.

There is no separate public `Plan`, `IO` or `Callable` type.

### Representation

Retain the useful properties of the previous Plan abstraction:

- Deferred execution.
- Composability.
- Inspectability where possible.
- Portable serialization.
- Dependent continuations.
- Multiple possible interpreters.

A minimal reified representation may contain:

```text
Pure(value)
Invoke(operation, arguments)
Bind(computation, continuation)
Restrict(policy, computation)
Sudo(computation)
```

These are standard library and interpreter protocol constructs, not Lisse Core special forms.

Computational composition and context propagation should be expressed through Lisse functions and dictionaries wherever possible.

The trusted host implements the irreducible external operations.

### Execution

The hosting API distinguishes:

```text
evaluate(program, environment) → Value

execute(extension, context) → ExecutionOutcome
```

Evaluation never implicitly executes an Extension.

The interpreter supplies the trusted context to the computation. Every actual protected invocation must be mediated.

Execution contexts and authority must not be reconstructed from untrusted serialized data.

---

## 4. Programmable operations

Native and Lisse-defined operations expose the same abstraction:

```text
Fn<Arguments, Extension<Result>>
```

For example:

```lisse
files.read({of: document})
```

Constructs an Extension requesting a registered operation.

A composite operation is an ordinary Lisse function:

```lisse
let backup = (source, destination) => do Extension {
    input <- content.get(source);

    <- content.new({
        of: destination,
        from: input
    })
};
```

Both may be registered as discoverable programmable capabilities.

An operation declaration includes:

- Stable identity and version.
- Argument and return contracts.
- Implementation.
- Relevant interface registrations.
- Authorization semantics.
- Optional documentation.

Use Lisse types and dependent contracts rather than introducing a separate schema language.

Constructing an invocation does not register the operation or confer permission to execute it.

---

## 5. Interfaces and horizontal extensibility

An interface is a semantic contract over a dictionary of operations.

For example:

```lisse
let Readable = T => {
    get: Fn<Ref<T>, Extension<Stream<Bytes>>>
};
```

An implementation is an ordinary dictionary satisfying that contract.

```lisse
let file_readable = {
    get: ref => files.read({of: ref})
};
```

Use the same dictionary abstraction for computational and resource interfaces.

Interfaces participating in cross-package discovery need stable semantic identities. Structural compatibility alone does not establish semantic conformance.

### Open-world registration

A provider may implement an interface it did not define for a resource type it did not define.

```text
Plugin A defines Repository.
Plugin B defines Searchable.
Plugin C implements Searchable for Repository.
```

Neither A nor B needs modification.

Registration must be intentional and performed through the trusted hosting API.

If multiple compatible implementations exist, resolve them through an explicit selection policy or report ambiguity.

Do not silently select implementations based on registration order.

### Resolution and discovery

Live resolution is an Extension:

```lisse
interfaces.resolve(Readable, resource)
```

It may return a resource-bound dictionary through ordinary partial application.

```lisse
{
    get: () => ...
}
```

Discovery returns compatible implementations within the current execution context.

```lisse
interfaces.discover(Searchable)
```

Support partial application and dependent contracts so that applications can discover applicable operations and inspect their remaining arguments.

Keep applicability, argument completeness, type correctness and authorization distinct.

---

## 6. Resource identity

Provide URI and typed reference abstractions in the standard library.

```lisse
URI

Ref<File>

Ref<Document>

Ref<Any>
```

Illustrative resource identifiers:

```text
fs://workstation/home/user/report.pdf
notes://workspace/document/42
session://server/build-agent
```

A URI names a resource. A Ref associates resource identity with type information.

Neither establishes existence, validity or authority.

`Ref<Any>` preserves the concrete runtime resource identity.

URI parsing may be pure. Live resource resolution is an Extension.

Providers define their own URI schemes, canonicalization and identity semantics.

Authorization must use validated resource identities rather than trusting caller-supplied type claims or textual path comparisons.

References may name absent resources. Operations such as create, replace and read enforce their respective existence requirements.

Distinguish durable references from live handles such as subscriptions, streams and running tasks.

---

## 7. Threat model

The administrator, installed plugins and host runtime are trusted.

Users, AI agents, submitted scripts and serialized computations are potentially adversarial.

The administrator establishes restricted execution contexts and controls installed providers.

Assume an untrusted consumer can construct arbitrary Lisse programs, invoke operations directly, forge ordinary records and references, and compose capabilities in unexpected ways.

The security objective is to protect resources from unauthorized operations.

The system must prevent:

- Unauthorized reads and modifications.
- Privilege escalation through composition.
- Forged execution authority.
- Authorization bypass through aliases or alternative interfaces.
- Unauthorized resource enumeration.

General information-flow control is outside the initial scope.

If a consumer is permitted to read data and transmit arbitrary data externally, it may compose those operations.

Protection from malicious installed plugins is outside the threat model.

Availability and native process isolation remain host responsibilities. Do not reintroduce mandatory fuel.

---

## 8. Permissions

Use a minimal permission model:

```lisse
Decision = Allow | Ask | Deny

Policy = Fn<Request, Decision>
```

A Request is an ordinary record describing an operation, its arguments and relevant validated resource identities.

Policies are ordinary pure Lisse functions over trusted request information.

The effective execution context is supplied and maintained by the trusted host.

### Decisions

- **Allow:** the operation may execute normally.
- **Ask:** the operation may execute with approved elevation.
- **Deny:** the operation is forbidden, including under sudo.

Independent policies compose through intersection:

| Intersection | Allow | Ask | Deny |
|---|---|---|---|
| Allow | Allow | Ask | Deny |
| Ask | Ask | Ask | Deny |
| Deny | Deny | Deny | Deny |

Policy evaluation errors or indeterminate security-relevant information must fail closed.

There is no requirement for separate public Grant, Authority, Scope, View or Obligation types.

### Context composition

Extension is context-dependent by construction.

Ordinary monadic composition propagates the same execution context. Calling a plugin does not inherit that plugin's administrative privileges.

Provide a context-restricting combinator:

```lisse
extension.restrict(policy, computation)
```

Conceptually:

```text
restrict(p, m) = run m under intersection(context, p)
```

Restriction cannot amplify authority.

This behaviour should be part of the Extension computational model, not an incidental application convention.

### Sudo

Provide:

```lisse
sudo: Fn<Extension<T>, Extension<T>>
```

Sudo establishes an approved elevated context for a nested computation.

```lisse
sudo(do Extension {
    _ <- project.clean(project);
    _ <- project.build(project);
    <- git.push(project)
})
```

The approval may cover multiple privileged instructions, including dynamically constructed continuations.

Within the approved scope:

- Allow remains allowed.
- Ask may become authorized.
- Deny remains forbidden.

The original principal is preserved.

Sudo resembles a restricted Reader-style context transformation. Unlike unrestricted context replacement, it requires trusted approval.

The host must validate every actual invocation against the current policy and approval scope.

Elevation ends on completion, failure, cancellation or expiry. It must not escape through serialized computations, detached tasks or returned live handles.

No shell-specific elevation mechanism is needed.

---

## 9. Permission-aware composition

Authorization must restrict execution, not rendering.

Consider a generic search:

```lisse
let search = query => do Extension {
    providers <- interfaces.discover(
        Searchable,
        {query: query}
    );

    results <- traverse(
        Extension,
        providers,
        p => p.search(query)
    );

    flatten(results)
};
```

Given:

| Provider | Permission |
|---|---|
| Files | Allow |
| Work emails | Ask |
| Personal emails | Deny |

Ordinary search executes only file search.

Approved elevated search may additionally execute work email search:

```lisse
sudo(search("research"))
```

Personal email search never executes.

The search algorithm does not need explicit permission-handling logic.

### Targeted versus domain operations

Distinguish operations explicitly targeting a resource from operations processing an available domain.

An unauthorized targeted operation must fail.

A generic domain operation selects only authorized resources and implementations.

Broad discovery must not automatically request elevation.

Do not automatically suppress permission errors inside monadic sequencing.

### Restricted providers

Provider-level filtering is insufficient when only some resources within a provider are authorized.

A filesystem search must search only the permitted directories or resources.

Trusted providers must support restricted execution, use individually authorized resource operations, or decline participation if they cannot enforce the restriction.

Do not execute an unrestricted search and discard forbidden results afterwards.

Counts, ranking, pagination and other observable results must also respect the authorized domain.

An authorized provider failing is not equivalent to an empty successful result.

Discovery does not constitute durable authorization. Actual invocations must be checked again.

---

## 10. Known, Option and Result

Preserve the existing distinctions:

```lisse
Option<T>
Result<T, E>
Known<T>
```

- `none`: a value is absent.
- `err(error)`: a domain operation failed.
- `unknown(reason)`: information is unavailable.
- `null`: an ordinary null value.

Known is a pure information abstraction, not asynchronous execution.

```lisse
let busy = state.map(_ == "running");
```

If the state is unknown, the result remains unknown.

Do not implicitly interpret uncertainty as false.

Execution failures remain distinct from domain-level Result values.

Cancellation, permission denial and provider failure must not silently become `none` or empty collections.

---

## 11. Asynchronous computation

A Promise represents one eventual outcome.

```lisse
Promise<T>
```

Unlike Extension, a Promise may already be progressing or settled.

Awaiting a Promise returns an Extension:

```lisse
do Extension {
    task <- async.spawn(operation);

    result <- async.await(task.promise);

    result
}
```

A Task can be an ordinary dictionary exposing a Promise and cancellation functionality.

Provide standard combinators such as:

```lisse
async.spawn(computation)
async.await(promise)
async.poll(promise)
async.cancel(task)
async.all(computations)
async.race(computations)
async.timeout(computation, duration)
```

Promises settle at most once, distinguishing completion, failure and cancellation.

Prefer structured, execution-scoped concurrency initially.

Asynchronous tasks inherit authority and cannot extend the lifetime of elevated permissions.

Cancellation does not undo completed effects.

Promise observation and settlement should be separate capabilities, represented through appropriate dictionaries and host-managed handles.

---

## 12. Reactive state

A Watch represents an observable current value:

```lisse
Watch<T>
```

For example:

```lisse
Watch<Known<SessionState>>
```

A Watch may coalesce intermediate changes.

It is not a complete event history.

Provide:

```lisse
watch.snapshot(w)
watch.next(w, after_revision)
watch.map(w, f)
watch.zip(a, b)
```

Snapshot and change waiting are Extensions.

Derived reactive descriptions may be constructed purely.

Snapshot and revision semantics must prevent missed-change races.

Combining Watches does not imply an atomic snapshot across independent providers.

Separate observation from publication through a Cell or equivalent dictionary contract.

Watch does not need to implement Monad.

Permission-aware Watches must reflect the currently authorized domain. Revocation prevents further unauthorized delivery, including buffered updates.

Subscriptions require explicit lifetime and cleanup semantics.

---

## 13. Streams

Provide generic ordered streams:

```lisse
Stream<T>
```

Examples include byte streams, log entries and resource references.

A Stream is not a List. It may be asynchronous, infinite, large or consumable only once.

Basic Reader and Writer contracts can be ordinary dictionaries.

```lisse
let Reader = T => {
    read: Fn<Null, Extension<Option<T>>>,
    close: Fn<Null, Extension<Null>>
};
```

```lisse
let Writer = T => {
    write: Fn<T, Extension<Null>>,
    close: Fn<Null, Extension<Null>>
};
```

Adapt zero-argument notation to the existing Core implementation.

End-of-stream is distinct from failure.

Provide compositional operations:

```lisse
stream.map(input, f)
stream.filter(input, predicate)
stream.take(input, n)
stream.concat(a, b)
stream.copy(input, output)
stream.collect(input)
```

Transformations must preserve incremental processing.

Use bounded buffering or demand-driven reading. Reliable streams must preserve ordering and report loss explicitly.

Additional stream behaviour should be expressed through interfaces:

- Replayable.
- Seekable.
- Retained.

Retained byte streams support offsets, retention bounds and following appended data. Report retention gaps explicitly.

Stream access remains subject to permissions, cancellation, revocation and handle lifetime.

Separate the JSON control plane from the bulk-data transport. Native providers should be able to transfer binary data directly without routing every byte through the Lisse evaluator.

---

## 14. Native provider SDK

An existing Python or Rust library should be able to expose programmable capabilities without implementing a Lisse interpreter.

The SDK supports registration of:

- Pure functions.
- Extension operations.
- Resource types and resolvers.
- Interface implementations.
- Native value codecs and live handles.

### Python example

Illustrative API:

```python
from lisse import Provider, Ref, Stream, Bytes

provider = Provider("org.example.files")


@provider.effect(
    arguments={"of": Ref("File")},
    returns=Stream(Bytes),
    authorization={
        "action": "content.read",
        "target": "of",
    },
)
async def read(ctx, of):
    return await ctx.resources.open_read(of)


provider.implements(
    resource_type="File",
    interface="std.content:Readable",
    operations={"get": "read"},
)
```

The registered Lisse function constructs an Extension. The native handler executes only through the trusted runtime.

The handler receives a trusted execution context, not one supplied by the caller.

Domain operations must receive enforceable authorized restrictions from the host.

Pure native exports may execute during ordinary evaluation. Installed plugins are trusted to respect their declared purity contracts.

### Rust example

Illustrative equivalent:

```rust
async fn read(
    ctx: EffectContext,
    args: ReadArgs,
) -> Result<Stream<Bytes>, EffectError> {
    ctx.resources()
        .open_read(args.of)
        .await
}
```

```rust
provider.effect(
    "read",
    contracts::read(),
    read,
);

provider.implements(
    "File",
    "std.content:Readable",
    [("get", "read")],
);
```

Both SDKs expose the same portable capability model.

Native type annotations may help generate contracts, but Lisse contracts remain authoritative.

### Provider protocol

Define a common protocol covering:

- Provider and operation identity.
- Portable operation signatures.
- Interface registrations.
- Invocation and results.
- Execution failures.
- Cancellation.
- Live handles and streaming.

Providers may execute in-process, in local services or remotely.

Do not require a complete Rust interpreter for a Rust provider.

Use stable identities and compatible versions when serializing dependencies on native functions.

---

## 15. Hosting and portability

The hosting API manages registration, execution contexts and interpretation.

An illustrative API:

```python
runtime.register(files_provider)
runtime.register(documents_provider)

context = runtime.create_context(
    principal="agent",
    policy=agent_policy,
)

computation = runtime.evaluate(source)

result = await runtime.execute(
    computation,
    context=context,
)
```

Context creation and provider registration are trusted administrative operations.

Reuse the canonical JSON AST and runtime value codec.

Serializable Extensions may contain operation identities, arguments and canonical continuations.

Actual authority is not portable data.

Live handles may be host-local or nonserializable.

Remote execution must respect the receiving host's authorization policy. Local sudo approval does not automatically override remote restrictions.

Do not automatically retry arbitrary effects after ambiguous remote failures.

A complete distributed protocol is not required for the initial local implementation.

---

## 16. Suggested library organization

```text
stdlib/
    extension.lis
    auth.lis
    interfaces.lis
    resource.lis
    known.lis
    async.lis
    watch.lis
    stream.lis

sdk/
    python/
    rust/

conformance/
examples/
```

Reuse existing Core and standard library functionality.

The extension library should remain modular. A host need not support every facility.

Process execution, terminals, shells and application-specific providers remain separate consumers of these abstractions.

---

## 17. Implementation order

1. **Extension:** monadic representation, interpretation, context propagation and native operation registration.
2. **Resources and interfaces:** URI, Ref, dictionary registration, resolution and discovery.
3. **Permissions:** policy composition, restricted contexts, sudo and authorized-domain operations.
4. **Asynchrony and Watch:** promises, tasks, cancellation and reactive state.
5. **Streams:** incremental processing, backpressure, lifetime management and retained streams.
6. **Provider SDK:** portable manifests, Python SDK and an external Rust provider.
7. **Independent demonstration:** generic consumers operating across multiple independently developed providers.
8. **Grovy integration proposal:** only after validating the independent architecture.

Inspect the completed Core implementation first and retain compatible existing work.

Do not modify Grovy without separate approval.

---

## 18. Acceptance criteria

The implementation must demonstrate:

- Constructing an Extension performs no external effect.
- Extension computations compose through ordinary monadic operations.
- Context restriction and sudo are composable standard library operations.
- A single sudo scope can cover an entire multi-operation computation.
- Deny cannot be overridden through sudo.
- Arbitrary serialized values cannot forge authority.
- Generic search never executes forbidden provider operations.
- Installing a compatible provider extends existing generic functionality without modifying consumers.
- Restricted provider operations do not access unauthorized resources.
- Asynchronous execution cannot retain expired elevation.
- Watches and streams respect permissions, revocation and lifecycle contracts.
- Large streams can be processed without full materialization.
- Python and Rust providers expose interoperable capabilities.
- The extension ecosystem has no dependency on Grovy or a shell.

For the permission-aware search test, instrument actual provider invocations. Verifying only the visible search results is insufficient.

Document unresolved implementation choices, security limitations and any necessary deviations from this specification.

The objective is a minimal, coherent extension ecosystem rather than a large collection of unrelated abstractions.

**Write functionality once, expose it through Lisse, and allow every compatible authorized component to compose it.**
