# Chats: is search and tagging plug and play? (2026-12-15)

A process provider for LLM conversations (`provider.py`, namespace `chats`, types Project/Chat) implementing only
cu.tree:Listable, cu.entry:Stat, std.content:Readable and its own ops. It names no search, index or tag (a test
checks). coreutils/lib/tagging.lis, indexing.lis and examples/shared/providers/* needed **no change**.
69 tests (`tests/test_chats.py`), 3 screenshots (`shots/`). Written from the chats agent's report.

## Verdict per capability
| Capability | Glue needed |
|---|---|
| Tag / rate / comment chats (sidecar store) | none |
| Tag browsing, tag expressions | none (TagIndex optional; one `implements_any` registration publishes it) |
| Search by content, name, `tag:`, `rating:`, `comment:` | none |
| No leaks to a guest (search and tag browsing, owner-first or guest-first) | none |
| Freshness after a change | the experience calls `indexing.touch` after each change (else up to 10 s stale) |
| Rename / move keeps tags | the experience calls `tagging.move` (the store is keyed by reference) |
| Delete | tags stay orphaned in the store; the published TagIndex hides entries whose Stat says not_found |
| Files and chats in one query | a small Lisse "Place" provider (combined.lis); one table with a type column, each row opens its own node |

*Update (2026-12-16):* the freshness, rename and delete glue above is no longer needed for a provider that implements
`std.change:Journal` (coreutils/lib/interfaces.lis; examples/files/findings/ROUND2.md "As built: change journal"):
the index and the tag store follow its journal themselves. The chats provider doesn't implement it (this example is
left as it is), so its glue stays and keeps working; with a journal, the explicit `tagging.move` would find nothing
left to move (harmless).

## Findings
1. **"Under" means two things.** Tag browsing uses resource locations (`resource_type(parent=)`, `resource.within`);
   search walks Listable. No interface mentions parents, so the two modules can disagree about what is under a
   container.
2. **The index relies on unstated contracts:** container modified times that move when anything below changes,
   unique names per container, kind `"file"` for readable content. None is in the catalogue.
3. **Per-caller listing broke the shared index.** A project list filtered by the caller's policy made a guest's
   refresh hide a project from the owner's later searches. Reverted: guests see project names, open nothing.
4. **Glue makes actions unapprovable (U7).** Wrapping Delete with tag clean-up turns it into a Lisse function whose
   effects are unknown ahead: the owner gets no approval prompt and is refused.
5. **Path-string policies don't compose.** The explorer's policies.lis compares ids as paths regardless of type, so
   it denies every chat; policies should use locations (`auth.under`) and qualified types.
6. Also: tagged items from the store open only as generic nodes (no per-type experience registry: `ux.for` is open);
   `type == "Chat"` checks break once another provider declares a `Chat` (use qualified names); module vs
   server.py name clashes; the explorer page leaves Last-search match columns empty although /api/page returns them.
