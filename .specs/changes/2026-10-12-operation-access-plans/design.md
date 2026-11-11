# Design: Operation access plans

## Context

Each public VFS operation in `src/vfs/vfs.py` writes out its own checks: a path-policy helper (`_require_writable`, `_require_runnable_cwd`, `_require_grantable`, `_require_movable_paths`), then one or more calls to `_require_perm`.
`require_permission` repeats the policy step in an `if`/`elif` on the operation type.
The past disagreement came from that pairing: a `write` check without the trash rule.

Constraints that shape the design:

- `require_permission` takes one of five operation types, not a VFS operation name, so it shares single requirements with the actions, not whole operation descriptions.
- Today the only path policy that depends on the operation type is the trash prefix.
  Other refusals do not follow from one requirement: path shape (`require_canonical`, `require_file_path`), argument limits, and `move`'s rules on the source and destination together.
- Some checks need stored data: a trash path's former path, `rollback`'s target version, and a directory move's member paths.
- `lookup` and search's file-path guard use a refusal as an answer.
- operation-journal's `undo` approves the checks of every inverse step, then applies the steps (its design, "permission checks for every inverse").
  It does not need to learn which steps would be refused.

## Decisions

### Decision: AccessRequirementCarriesItsPolicy

**Chosen:** An access requirement is a value `(path, operation, scope)`, where `scope` is the path itself or every path beneath it.
A table keyed by operation type gives the path-policy rules for a requirement: today `write` refuses a trash path, `execute` refuses a trash `cwd`, and `admin` refuses a trash prefix; `read` and `delete` have no rule.
The rule functions keep today's messages.

**Rationale:** The rule follows from the requirement, so no builder can list a requirement and omit its rule.
A future reserved prefix or read-only area adds rows to the table, not code in each operation.

**Alternatives considered:**

- Policy rules listed beside the requirements in each description: a builder can still list a `write` requirement without the trash rule, which is the failure this change exists to remove.

### Decision: OneBuilderPerOperation

**Chosen:** A pure function per operation returns its requirements in decision order, plus any rule of the operation's own.
`move`'s own rules (no file mixed with a directory, no destination inside its source, no trash directory as source) stay in its builder.
Path-shape validation stays in the operation, outside the builders: the sandbox's `mkdir` checks a `write` requirement on a directory path through `require_permission`, which requires only a canonical path.
Requirements keep today's order, so the first refusal a caller sees does not change: `copy` decides `read` on `src`, then `write` on `dst`; a file `move` decides `read` and `delete` on `src`, then `write` on `dst`.

**Rationale:** The builders hold the pairing in one place that both the action and `require_permission` use.
Pure functions over paths are cheap to test and import nothing from the stores.

**Alternatives considered:**

- A description object with a decision mode (the draft's full plans): rejected with the user on 2026-11-09; see `ProbesKeepTheirHandling`.

### Decision: RaiseOnlyEvaluator

**Chosen:** One evaluator takes a list of requirements and runs in two steps.
First it runs every rule of every requirement, and every operation rule, before any storage access.
Then it decides the requirements in order and raises on the first refusal, through today's single-requirement decision (`_require_perm`), which keeps the trash-entry `NotFoundError` behavior.
`require_permission(path, operation)` evaluates one requirement.
Subtree requirements (a directory move) are decided together, after the single-path requirements: one read of the principal's grant rules, one check with `_grants_uniform_over_subtree`, and today's combined refusal message.
No builder mixes the two scopes, so this keeps each operation's decision order.

**Rationale:** One evaluator gives every operation the same order: policy, then authorization.
Deciding subtree requirements one at a time would read the grant rules three times and name only the first failing side, which changes the message.

**Alternatives considered:**

- An evaluator that returns decisions: no current caller needs one; see `ProbesKeepTheirHandling`.

### Decision: DataDependentChecksStayInTheOperation

**Chosen:** A requirement that depends on stored data is evaluated later, inside the operation, through the same evaluator.
`rollback` evaluates its `delete` requirement after it reads the target version and finds a tombstone.
A directory move checks each member's destination path inside its transaction with the same `write` rule function the table names.

**Rationale:** A static description cannot know these requirements, and reading storage early to build them would put storage access ahead of policy.

**Alternatives considered:**

- Reading the target version or the subtree before building the description: changes the order of storage access and refusals for every caller, for two operations.

### Decision: ProbesKeepTheirHandling

**Chosen:** `lookup` and search's file-path guard call the evaluator and keep their own `try`/`except`.
The evaluator has no decision mode.

**Rationale:** Both probes treat `PermissionDeniedError` and `NotFoundError` as answers, so a returned decision would be an exception held as a value, which the `try`/`except` already is.
The search guard reads the file before it checks permission by design; it fits a raise-only evaluator called after that read.
A caller that must learn which requirements would be refused, such as a dry run of `undo`, can add a decision function later without changing the builders or the requirements.
Removing a decision mode after operation-journal depended on it would cost more.

**Alternatives considered:**

- A decision mode in the evaluator: two callers today, both served by `try`/`except`.

### Decision: ExecuteDecidesBothNeedsFirst

**Chosen:** `execute`'s builder returns `execute` and `read` on `dir_prefix(cwd)`; the evaluator decides both before the provider is resolved (execution `VfsExecutePermission`).

**Rationale:** `test_no_execute_perm_raises_permission_denied_before_value_error` records the intent that permission precedes provider resolution.
The `read` check, added later after the provider lookup, broke that intent for a principal that lacks only `read`.
Deciding both requirements together restores it and makes `execute` evaluate its requirements like every other operation.
Decided with the user on 2026-11-09.

**Alternatives considered:**

- Two evaluations around the provider lookup: keeps today's order, and keeps `execute` as the one operation whose requirements are split.

### Decision: GrantUsesTheEvaluator

**Chosen:** `grant` decides its `admin` requirement through the evaluator.
It then raises the same message as `require_permission(..., operation="admin")`.

**Rationale:** `grant` calls the store's permission check directly with its own message, the one difference left between the action and the check.
The trash rule for `admin` refuses every trash prefix first, so the trash-entry branch of the single-requirement decision is never reached for `grant`.
No spec or test names either message.
Decided with the user on 2026-11-09.

### Decision: CheckVersusActionTestIsIndependent

**Chosen:** The check-versus-action test does not read the builders.
For each single-path action and each operation type the action decides, it builds a fixture world in which only that one permission is missing, runs the action and `require_permission` for that path and type, and asserts the same error class and message.
It also runs each trash refusal and the trash-entry `NotFoundError` cases.
The expected pairs (action, path, operation type) are written out in the test.

**Rationale:** A test that takes its expected requirements from the builders compares the builders with themselves and cannot catch a builder that omits a requirement.

**Alternatives considered:**

- Deriving the cases from the builders: circular.

### Decision: PruningPropertyTestOnEveryBackend

**Chosen:** A Hypothesis property test generates rule sets and paths (trash paths with former paths included) and asserts, on every backend, that the paths a store's compiled visibility filter admits equal the paths `vfs.access.evaluate.allowed` admits for `read` on the governing path.
It follows the pattern of `tests/prefix_literal_contract.py` and widens `COMPILER_RULE_SETS` from a fixed corpus to generated input.

**Rationale:** `InvisiblePruning` claims the equivalence for any principal and candidate set; a fixed corpus samples a few rule shapes.
Assigned here by the user on 2026-10-14, from spec-outcomes-not-call-paths.

## Architecture

```text
src/vfs/access/requirements.py   (pure: no store imports)
  AccessRequirement(path, operation, scope)
  POLICY_BY_OPERATION: operation type -> rule functions
  <operation>_access(...) -> OperationAccess(requirements, rules)

src/vfs/vfs.py
  VFS._authorize(access, principal, namespace)
     1. run every rule        (no storage access)
     2. decide requirements in order (raise on first refusal)
          single path  -> _require_perm  (trash entries: former path, NotFoundError)
          subtree      -> one rules read, _grants_uniform_over_subtree

  require_permission(path, operation) --> _authorize(one requirement)
  write / read / delete / copy / move /
  versions / rollback / execute / grant --> _authorize(<operation>_access(...))
  rollback (tombstone target)          --> _authorize(delete requirement)   after version read
  move (directory, per member)         --> write rule                  inside transaction
  lookup, search guard                 --> try: _authorize(...) except refusal

operation-journal (later): undo --> _authorize(requirements of every inverse step)
```

## Risks

- **Error order changes without notice.**
  Mitigation: builders keep today's requirement order; the check-versus-action test and the existing operation tests pin error class and message; `execute`'s and `grant`'s changes are the only intended ones.
- **Storage access moves ahead of a policy refusal.**
  Mitigation: the evaluator runs every rule before it decides any requirement; the existing before-storage tests (`test_unknown_operation_refused_before_storage`, the trash refusal tests) keep running.
- **operation-journal emits a `write` requirement on a trash path when it returns a file to the trash.**
  The `write` rule would refuse it.
  Its design authorizes that step by the file's former path through an internal step; this change records the constraint here so the journal keeps to it.

## Baseline Errors

- **Spec:** execution `VfsExecutePermission`, scenario `ExecuteGrantedAllows`.
  **Error:** its GIVEN grants only `execute`, but the requirement also needs `read` on `cwd`.
  **Fix:** the GIVEN grants `execute` and `read` (in this change's delta).
