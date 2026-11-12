# Delta for execution

## MODIFIED Requirements

### Requirement: VfsExecutePermission

> Previously: the call was `vfs.execute(code, *, namespace_id, principal_id, provider_name, timeout=None, resource_limits=None, cwd="/")`, and any caller could name any principal and any `cwd`.

The system SHALL provide `Session.execute(code, *, provider_name, timeout=None, resource_limits=None)`; every argument after `code` SHALL be keyword-only (file-operations `KeywordOnlyArguments`).
The run SHALL act in the session's namespace, as the session's principal, and its `cwd` SHALL be the session's `cwd` when the call is made (session `CdOperation`).
No other public call SHALL run code.
`Session.execute` uses a two-tier error contract:

**Tier 1 — raises for caller-side errors (before dispatch):**

- `ValueError` for a `cwd` in the trash prefix (file-operations `TrashPrefix`), or unknown provider name.
- `PermissionDeniedError` if the principal does not have `execute` permission on `cwd`, or does not have `read` permission on `cwd`, because a run reads its `cwd` (consistent with every other operation; no code runs and no file is touched).

Both permission checks SHALL run before the provider name is resolved, so a principal that lacks either permission gets `PermissionDeniedError` whatever `provider_name` it passes.

**Tier 2 — returns `ExecutionResult(success=False, ...)` for errors arising during execution.**

If the caller-side checks pass, `Session.execute` SHALL run the code on the named provider with the injected verbs and the FS-port bound to the principal, the namespace, and `cwd`, and SHALL end the run when `timeout` elapses.
Sandbox filesystem access is NOT confined to the execute scope (`cwd`); it is governed by the principal's normal read/write/delete permissions.
The `execute` permission gates entry at a scope; per-operation permissions gate every FS call inside.

Serves: identity-enters-at-one-point, request-code-holds-least-power

#### Scenario: ExecuteRequiresPermission

- **GIVEN** a `Session` whose principal has no `execute` permission in the namespace
- **WHEN** `session.execute(code, provider_name="monty")` is called
- **THEN** `PermissionDeniedError` is raised, no provider is resolved, no code runs, and no file is touched

#### Scenario: ExecuteWithoutReadDeniedBeforeProvider

- **GIVEN** a `Session` with `cwd` `/`, whose principal has `execute` and does not have `read` permission on `/`
- **WHEN** `session.execute(code, provider_name="nonexistent")` is called
- **THEN** `PermissionDeniedError` is raised, not `ValueError`, and no code runs and no file is touched

#### Scenario: ExecuteUnknownProviderRefused

- **GIVEN** a `Session` whose principal has `execute` and `read` permission on `/`
- **WHEN** `session.execute(code, provider_name="nonexistent")` is called
- **THEN** `ValueError` naming the provider is raised and no code runs

#### Scenario: ExecuteGrantedAllows

> Requires the `monty` extra; mark `pytest.mark.skipif(not HAS_MONTY, ...)`.

- **GIVEN** a `Session` whose principal has `execute` and `read` permission on `/workspace/`, after `cd("/workspace/")`
- **WHEN** `session.execute` is called with `MontyExecutionProvider` and a simple expression (`"1 + 1"`)
- **THEN** `ExecutionResult(success=True, output=2)` is returned

#### Scenario: ExecuteCwdDenied

- **GIVEN** a `Session` with `cwd` `/`, whose principal has `execute` permission on `/workspace/` only
- **WHEN** `session.execute(code, provider_name="monty")` is called (cwd not covered by the grant)
- **THEN** `PermissionDeniedError` is raised before any code runs or any file is touched

#### Scenario: ExecuteArgumentsKeywordOnly

- **GIVEN** a `Session` whose principal has `execute` and `read` permission on `/`
- **WHEN** `session.execute(code, "monty")` is called with the provider name as a positional argument
- **THEN** `TypeError` is raised and no provider is resolved
