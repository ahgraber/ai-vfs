# Proposal: Operation access plans

> Starts after `2026-10-11-operation-telemetry` is synced, and must sync before `2026-10-02-operation-journal` starts, whose `undo` composes these checks.

## Intent

Every public VFS operation applies two kinds of check before it acts: path policy (whether the operation can happen at the path for anyone, such as no write into the trash) and authorization (whether this principal may do it there).
Each operation spells out its own sequence of these checks, and `require_permission`, whose contract is to answer exactly as the action would (access-control `PermissionCheck`), repeats the same sequence by hand.
A forgotten step makes the check and the action disagree; this happened once (a write into the trash was approved by the check and refused by the write) and was fixed case by case.
This change gives each operation one shared description of its checks, so the check and the action agree by construction, and adds the tests that show they agree.

## User Stories

### Story: check-answers-as-the-action

As an agent or an admin preparing an action, I want the permission check to give the same answer as the action for every path the action names, so that I never plan work on a "yes" that the action then refuses, or skip work on a "no" that the action would allow.

Ladders to north star principle 2, "Trust is built in": a check that disagrees with the action misleads the caller about what it may do.

## Scope

**In scope:**

- **access-control:** each single-path operation and `require_permission` decide their checks from one shared description per operation.
  `PermissionCheck` states that an operation that decides several operation types on one path agrees with the check of each type.
- **execution:** `vfs.execute` checks `read` on `cwd` together with `execute`, before it resolves the provider (`VfsExecutePermission`).
- `grant` refuses with the same message as `require_permission(..., operation="admin")`.
- Evidence for `PermissionCheck`: a test that compares each check an action makes with `require_permission` over the same fixtures.
- Evidence for `InvisiblePruning`: a property test on every backend, over generated rule sets and paths, that the visibility filter a store compiles admits exactly the paths the in-process evaluator allows (assigned here by the user on 2026-10-14, from spec-outcomes-not-call-paths).

**Out of scope:**

- A check that returns a refusal instead of raising it.
  `lookup` and search's file-path guard keep their own handling.
- Filtering a set of paths (listing, `stat_many`, search results); `InvisiblePruning` covers it.
- Instrumentation: operation-telemetry's `@traced` decorator owns the span and the metric.
- Which permissions `execute` needs on `cwd` (protocol-surface-cleanup) and how many permission operations a run records (operation-telemetry); this change moves only when the `read` check runs.
- The definition of directory access: posix-filesystem-semantics.
- The journal: operation-journal composes `undo`'s checks from these descriptions.

## Approach

Per-operation builders return an operation's access requirements; one evaluator decides them.
Each requirement takes its path-policy rules from its operation type, so a builder cannot list a requirement without its policy.
`design.md` holds the mechanism and the irregular cases.

## Resolved Questions

- 2026-11-09 Design shape: per-operation builders whose requirements bring their own path-policy rules; no decision mode.
  Decided with the user.
- 2026-11-09 `execute` checks `read` on `cwd` before it resolves the provider, so a principal with `execute` and without `read` gets `PermissionDeniedError` for an unknown provider, not `ValueError`; `test_unknown_provider_raises_value_error` grants `read` as well.
  Decided with the user.
- 2026-11-09 `grant` raises the shared `admin` refusal message; no spec text names either message.
  Decided with the user.
- 2026-11-10 `PermissionCheck` states agreement per operation type for an operation that decides several types on one path, such as a rollback to a tombstone.
  Decided with the user.
