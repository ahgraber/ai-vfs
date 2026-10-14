# Proposal: Specs state outcomes, not call paths

## Intent

Many requirements and scenarios name the internal method, call chain, or private symbol that the implementation uses, instead of the outcome a caller or operator relies on.
Each refactor that keeps the behavior then forces a spec edit, and a spec that misses the edit contradicts code that still meets the contract.
An audit of the specs on 2026-10-11 found 83 such places; this change restates as outcomes the 64 that are, or become at the next sync, baseline text (`design.md`, Finding inventory).
It also states the rule in the spec-authoring guidance, so new requirements do not reintroduce the pattern.

## User Stories

### Story: specs-survive-refactors

As a developer embedding ai-vfs, I want each requirement to state the behavior I can rely on rather than how ai-vfs implements it, so that the specs stay true across releases that change only the internals, and I can trust them as the library's contract.

Ladders to the north star's "It is a library first": a library's specs are the contract its callers build against, so they must describe what callers can observe.

## Scope

Capabilities, in build-dependency order:

**In scope:**

- **storage** — requirements that prescribe adapter techniques (SQL clauses, `find_one_and_update`, escaping helpers, FTS5 and pg_trgm structures) where the requirement's outcome is already stated; the technique moves to `design.md`.
- **access-control** — the permission requirements that name the store method a check uses, and `PermissionCheck`, whose claim of no storage access covers only the trash refusals.
- **file-operations** — the requirements that name internal calls behind a public operation.
- **search** — the requirements that name internal search components or the store calls a search makes.
- **session** — the scenarios that assert delegation ("THEN the VFS receives …", "`vfs.X` is invoked") restate the result a caller observes; the sentences that place a check or a construction inside a specific object become behavior statements.
- **execution** — the shell-verb dispatch lines that name the session call each verb makes ("→ `session.search`"), the `vfs.execute` error-translation and Monty mount sentences that name internal steps, and the medium and low findings in `FsPortContract` and `ShellOperationsLayer`.
- **observability** — scenarios that use a span name to prove which internal operation another component called; each becomes "every store call is made inside a VFS operation span" or the specific observable it stands for.
- **Guidance** — the "Outcomes, not call paths" rule already added to `AGENTS.md` (2026-10-11) is the authoring rule this change applies; no further edit.

**Out of scope:**

- The seven high-severity findings in the protocol-surface-cleanup deltas; that change fixes them before it syncs.
- Findings in other active changes (operation-journal, operation-telemetry); their owners apply the rule in those changes, and the operation-journal recopy at its rebase picks up this change's text.
- Any behavior change.
  Each rewrite keeps the same guarantee; a finding whose outcome wording would change what is guaranteed is reported to the user instead of rewritten.
- Public API, protocol members in the requirement that defines the protocol, and observable names (span, metric, error class, setting); these stay named.
- Renaming requirements; the names stay so links and sync matching keep working.

## Approach

- Input: the finding inventory in `design.md`, which carries the 2026-10-11 audit's in-scope findings.
  The deltas are written against the expected post-sync baseline and copied again from the real baseline after protocol-surface-cleanup syncs (decision `WriteNowRecopyAfterSync`).
- For each finding: copy the requirement into a MODIFIED block and replace the mechanism phrase with the outcome wording (decision `RestateWithoutChangingTheGuarantee`).
- Mechanism that a code reader needs goes into docstrings or the project documentation, not into the specs (decision `MechanismStaysInDesign`).
- Scenarios: a THEN line that asserts a call becomes the observable result of that call; a GIVEN or WHEN line that calls a public method stays.
- Evidence: a scenario whose THEN changes needs its test to assert the same outcome; tests that assert a route (a mock call, a span name used as a probe) change with it.
  A test that already asserts the outcome needs no change.
- Order: storage, access-control, file-operations, search, session, execution, observability; each capability is one task group and one commit.

## Resolved Questions

- **Where mechanism goes** (decided with the user on 2026-10-11).
  In `design.md`, and in docstrings or project documentation where a code reader needs it; the specs gain no new section type, because the SDD procedure does not manage arbitrary baseline sections.
- **When the deltas are written** (decided with the user on 2026-10-11).
  Now, against the expected post-sync baseline; the first task copies them again after protocol-surface-cleanup syncs.
- **Compare-and-swap wording** (decided with the user on 2026-10-13).
  Storage `MetadataCASSemantics` states the compare-and-swap for calls that supply an expected version, and names the current-version pointer (design `CompareAndSwapForExpectedVersionCalls`).
- **The scope of `PermissionCheck`'s storage-free claim** (decided with the user on 2026-10-13).
  It covers only the trash refusals for write, execute, and admin; read and delete checks below the trash root depend on the stored entries (design `PermissionCheckSeparatesTrashRefusals`).
- **First verification findings** (decided with the user on 2026-10-13).
  Fixed in this change: the backend-sameness clause, the nested-span wording, the timeout sentence, and the missing literal-prefix tests; the rest go to a follow-up (design `VerifierFindingsInThisChange`).
  The backend-sameness clause compares backends with the same optional capabilities, and a backend without one adds no store call the others lack.
- **Re-verification findings** (decided with the user on 2026-10-14).
  Fixed in this change: the nested-span wording in observability `ChildSpans` and session `CdTraced`, the access-control scenario `TrashDirectoryCheckFollowsReadableEntry`, and the evidence gaps the re-verification listed (session principal, provider-free import, MongoDB rename and trash prefix, blob registry).
- **Relational transactions** (decided with the user on 2026-10-14).
  The storage contract-floor note says SQLite and Postgres commit or roll back a transaction's writes as one unit, not that they provide true atomic transactions: on SQLite, reads before the first write run outside the transaction.
  A separate change fixes SQLite (design `RelationalTransactionsStateWhatHolds`).
- **Follow-ups after implementation** (decided with the user on 2026-10-14).
  This change takes the remaining call-path checks in tests, the shared event-loop probe, and the budget and rename evidence (design `FollowUpEvidenceInThisChange`); the other follow-ups go to the changes that own them.
