title: What works today — Lisse
# What works today

<p class="lead">Lisse is young. This page separates what is implemented and tested from what is planned or still
being decided. The rest of the site only documents what is implemented, and marks the exceptions.</p>

## Implemented

| | Python | JavaScript | Rust |
|---|---|---|---|
| the language: parser, evaluator, types, modules | yes | yes | no interpreter |
| canonical JSON form, encoding any value | yes | yes | |
| providers in the host's process | yes | yes | |
| contexts, policies, `restrict`, `sudo`, audit | yes | yes | |
| interfaces: `implements`, `resolve`, `discover`, `prefer`, laws | yes | yes | implements, over the protocol |
| async tasks, streams, watches | yes | yes | serves streams and cells |
| providers that call other providers, authority modes, grants | yes | yes | yes, protocol version 1 |
| runtime resources and handles, resource hierarchies, conversions | yes | yes | declares them |
| intrinsics (digests, regular expressions, globs) | yes | yes (sha1 and sha256 where the platform has them) | |
| hosting providers in other processes (`ProcessProvider`) | yes | **no** | |
| writing a provider that runs in its own process | yes (`lisse.sdk.serve`) | no | yes (`lisse-provider`) |
| text library: regular expressions, Unicode text, parsing, civil time, `time.now` | yes | yes | |
| UX experiences (`std.ux`: group, information, collection, action; availability, paging) | yes | yes | declares `readonly` |
| a web frontend for experiences | the explorer's page and server ([examples](../examples/README.md)) | | |

The Python and JavaScript implementations are checked against each other. A shared conformance suite runs the
same programs in both, `tests/test_js_extension.py` compares the extension libraries, and this site's tests run
every tour example in both. [docs/PORTABILITY.md](../docs/PORTABILITY.md) lists the remaining differences, none
of which affects a result.

**How this site is checked.** Every Lisse example that shows a result (`// => ...`) and every Python or
JavaScript block marked as runnable is executed by `tests/test_site.py` and compared with what the page shows. The
tour's examples also run in JavaScript, as in the [playground](repl.md). Fragments without a shown result, such as
the snippets of host code on the guide pages, are excerpts and are not run by themselves.

Also in the repository, as experiments rather than libraries: six Rust providers of shell utilities
(`coreutils/`: files, processes, environment, HTTP, archives, Git) with generic consumers in Lisse, shared indexing
and tagging modules (`coreutils/lib/indexing.lis`, `tagging.lis`), and two applications built on them, a file
explorer and an LLM chats browser ([examples](../examples/README.md)). Their tests run in the release checks; their
interfaces aren't stable.

## Versions and stability

Lisse 0.1.0 is an **experimental** release: a snapshot to measure against, not a stable API. Version 0.2 may change
any API, the surface syntax, the standard library, the provider protocol and the canonical JSON form, with
migration notes.

- **What ships together**: the Python package (`lisse`, 0.1.0), the JavaScript files (`js/`, the same release, no
  npm package) and the Rust provider SDK (`lisse-provider`, 0.1.0), from one Git tag. They are tested together and
  should be used at the same version.
- **Formats versioned on their own**: programs and values in canonical JSON carry `{"lisse": 1, ...}` (`lisse.VERSION`);
  out-of-process providers speak [protocol](../docs/PROTOCOL.md) version 1 and announce it in their manifest
  (version-0 providers still work). Neither number follows the release number.
- **Not released**: the `coreutils` crates (internal, `0.1.0` in their manifests, never published), the examples
  and the tools.
- **Hosts tested**: CPython 3.13 and Node 22 on Linux; the Rust SDK with Rust 1.97. Other recent versions are likely
  to work but aren't checked. Out-of-process providers need a Python host.

## Not yet

These are known gaps. Each is planned or under discussion; none is implemented.

<div class="planned">
<p><strong>A JavaScript host for out-of-process providers.</strong> JavaScript runs in-process providers only, so
Rust providers need a Python host for now.</p>
</div>

<div class="planned">
<p><strong>Packages.</strong> Lisse isn't published on PyPI, npm or crates.io. Install it from the Git
repository, or copy the files.</p>
</div>

<div class="planned">
<p><strong>Stream and watch types.</strong> There is no <code>Stream&lt;T&gt;</code> or
<code>Watch&lt;T&gt;</code> type yet. Operations that return a live value declare their output as
<code>Any</code>.</p>
</div>

<div class="planned">
<p><strong>Encoding bytes and live values.</strong> <code>Bytes</code>, streams, tasks and other live handles
can't be encoded (<code>unencodable</code>). A reference whose id contains bytes is valid, but can't cross a value
envelope.</p>
</div>

<div class="planned">
<p><strong>Approving nested calls.</strong> A <code>sudo</code> approval shows what the program will do. It can't
show the calls a provider makes on the program's behalf, because those are only known at run time. How an approval
UI should present them is undecided.</p>
</div>

<div class="planned">
<p><strong>Caching decisions.</strong> Nothing caches a policy's answer, so every step and every
<code>ctx.allows</code> runs the policy. Canonical references and ancestor chains are cached, decisions are not,
because caching them needs an invalidation story for revocation.</p>
</div>

<div class="planned">
<p><strong>A standard catalogue of interfaces.</strong> Only <code>std.content:Readable</code>,
<code>Writable</code> and <code>Editable</code> are standard. Which other interfaces become standard is open.</p>
</div>

<div class="planned">
<p><strong>Deciding composite operations as a whole.</strong> A provider can register operations written in Lisse.
They are discoverable, but each call inside them is decided separately, never the composite as one step.</p>
</div>

<div class="planned">
<p><strong>A compiler.</strong> Python and JavaScript interpret Lisse. The intrinsics are designed so that a
compiled executor could provide them too, but no compiler exists.</p>
</div>

## Limits that are by design

- **One request at a time per provider process**, unless the provider declares itself concurrent
  (`p.concurrent()` in Rust). A non-concurrent provider refuses a nested call back into itself rather than
  deadlock.
- **No step limit in the language.** Hosts bound programs with `poll` (time) and `max_effects` (operations).
- **Resource hierarchies are at most 64 levels deep.**

## Where the details are

- Open design questions and decisions taken provisionally:
  [docs/dev/OPEN-QUESTIONS.md](../docs/dev/OPEN-QUESTIONS.md).
- What the composition work built and left open:
  [docs/dev/COMPOSITION-REPORT.md](../docs/dev/COMPOSITION-REPORT.md).
- Deviations from the plan: [spec/extension.md](../spec/extension.md) §10.
