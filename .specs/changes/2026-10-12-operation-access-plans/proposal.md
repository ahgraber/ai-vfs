# Proposal: Operation access plans

> DRAFT placeholder. Scope, stories, and decisions are pending scoping with the user. Do not write delta specs, design, or tasks from this draft.
>
> Starts after `2026-10-11-operation-telemetry` is synced, and must sync before `2026-10-02-operation-journal` starts, whose `undo` composes these checks.

## Intent

Every public VFS operation applies two kinds of check before it acts: path policy (whether the operation can happen at the path for anyone, such as no write into the trash) and authorization (whether this principal may do it there).
Each operation spells out its own sequence of these checks, and `require_permission`, whose contract is to answer exactly as the action would (access-control `PermissionCheck`), repeats the same sequence by hand.
A forgotten step makes the check and the action disagree; this happened once (a write into the trash was approved by the check and refused by the write) and was fixed case by case.
This change makes the checks one shared description per operation, so the check and the action agree by construction.

## User Stories

### Story: check-answers-as-the-action

As an agent or an admin preparing an action, I want the permission check to give the same answer as the action for every path the action names, so that I never plan work on a "yes" that the action then refuses, or skip work on a "no" that the action would allow.

Ladders to north star principle 2, "Trust is built in": a check that disagrees with the action misleads the caller about what it may do.

## Scope

**In scope (to confirm when scoping):**

- **access-control** — each operation's checks described as data: its path-policy checks, then its access needs as `(path, operation, scope)`, where scope is the path itself or every path beneath it (a directory move).
  One authorizer evaluates a description: it applies the policy checks before any storage access, then decides each need in order, and either raises or returns the decision (for `lookup`, which uses a denial as information).
- **access-control** — `require_permission` builds its description from the same per-operation builders the actions use.
- A test that runs `require_permission` and each single-path action over the same fixture world and asserts the same outcome class and refusal message.
- A property test on every backend over generated rule sets and paths: the visibility filter a store compiles for listing and search admits exactly the paths the in-process permission evaluator allows (assigned here by the user on 2026-10-14, from spec-outcomes-not-call-paths).
  Today `COMPILER_RULE_SETS` is a fixed corpus; `tests/prefix_literal_contract.py` shows the Hypothesis pattern on every backend.

**Out of scope:**

- Instrumentation: operation-telemetry's `@traced` decorator owns the span and the metric; this change only supplies the checks inside the call.
- What `execute` checks on `cwd` (`execute`, then `read`) is decided in protocol-surface-cleanup; whether a run records one permission operation or two is decided in operation-telemetry.
- The definition of directory access: posix-filesystem-semantics.
- The journal: operation-journal composes `undo`'s checks from these builders.

## Approach

- Patterns: a parameter object for one access need, a specification (policy) object for an operation's checks, and one authorizer that evaluates them.
- After `2026-10-11-spec-outcomes-not-call-paths` syncs, no requirement names the internal check methods, so this change needs little or no delta text; its evidence is the check-versus-action test.
- A data-dependent policy (a directory move whose members would land in the trash) stays inside the operation's work, after the subtree is read and before any file changes path.
