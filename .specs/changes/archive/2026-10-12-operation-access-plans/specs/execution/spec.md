# Delta for execution

## MODIFIED Requirements

### Requirement: VfsExecutePermission

> Previously: `vfs.execute` checked `read` on `cwd` after the caller-side checks, so a principal with `execute` and without `read` got `ValueError` for an unknown provider name instead of `PermissionDeniedError`.

The system SHALL provide `vfs.execute(code, *, namespace_id, principal_id, provider_name, timeout=None, resource_limits=None, cwd="/")`; every argument after `code` SHALL be keyword-only (file-operations `KeywordOnlyArguments`).
`cwd` must be a canonical path and defaults to `"/"`.
`vfs.execute` uses a two-tier error contract:

**Tier 1 — raises for caller-side errors (before dispatch):**

- `ValueError` for malformed arguments (non-canonical `cwd`), a `cwd` in the trash prefix (file-operations `TrashPrefix`), or unknown provider name.
- `PermissionDeniedError` if the principal does not have `execute` permission on `cwd`, or does not have `read` permission on `cwd`, because a run reads its `cwd` (consistent with every other VFS operation; no code runs and no file is touched).

Both permission checks SHALL run before the provider name is resolved, so a principal that lacks either permission gets `PermissionDeniedError` whatever `provider_name` it passes.

**Tier 2 — returns `ExecutionResult(success=False, ...)` for errors arising during execution.**

If the caller-side checks pass, `vfs.execute` SHALL run the code on the named provider with the injected verbs and the FS-port bound to the principal, the namespace, and `cwd`, and SHALL end the run when `timeout` elapses.
Sandbox filesystem access is NOT confined to the execute scope (`cwd`); it is governed by the principal's normal read/write/delete permissions.
The `execute` permission gates entry at a scope; per-operation permissions gate every FS call inside.

Serves: check-answers-as-the-action

#### Scenario: ExecuteRequiresPermission

- **GIVEN** a principal with no `execute` permission on the namespace
- **WHEN** `vfs.execute(code, namespace_id=namespace_id, principal_id=principal_id, provider_name="monty")` is called
- **THEN** `PermissionDeniedError` is raised, no provider is resolved, no code runs, and no file is touched

#### Scenario: ExecuteWithoutReadDeniedBeforeProvider

- **GIVEN** a principal with `execute` and without `read` permission on `/w/`
- **WHEN** `vfs.execute(code, namespace_id=namespace_id, principal_id=principal_id, provider_name="nonexistent", cwd="/w/")` is called
- **THEN** `PermissionDeniedError` is raised, not `ValueError`, and no code runs and no file is touched

#### Scenario: ExecuteUnknownProviderRefused

- **GIVEN** a principal with `execute` and `read` permission on `/`
- **WHEN** `vfs.execute(code, namespace_id=namespace_id, principal_id=principal_id, provider_name="nonexistent")` is called
- **THEN** `ValueError` naming the provider is raised and no code runs

#### Scenario: ExecuteGrantedAllows

> Requires the `monty` extra; mark `pytest.mark.skipif(not HAS_MONTY, ...)`.

- **GIVEN** a principal with `execute` and `read` permission on `/workspace/` and `cwd="/workspace/"`
- **WHEN** `vfs.execute` is called with `MontyExecutionProvider` and a simple expression (`"1 + 1"`)
- **THEN** `ExecutionResult(success=True, output=2)` is returned

#### Scenario: ExecuteCwdDenied

- **GIVEN** a principal with `execute` permission on `/workspace/` only
- **WHEN** `vfs.execute(code, namespace_id=namespace_id, principal_id=principal_id, provider_name="monty", cwd="/")` is called (cwd not covered by the grant)
- **THEN** `PermissionDeniedError` is raised before any code runs or any file is touched

#### Scenario: ExecuteArgumentsKeywordOnly

- **GIVEN** a principal with `execute` permission on `/`
- **WHEN** `vfs.execute(code, namespace_id, principal_id=principal_id, provider_name="monty")` is called with the namespace as a positional argument
- **THEN** `TypeError` is raised and no provider is resolved
