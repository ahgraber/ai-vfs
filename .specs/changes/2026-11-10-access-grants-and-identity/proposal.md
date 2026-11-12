# Proposal: Access grants and caller identity

> Uses the evaluator of `2026-10-12-operation-access-plans`, which is synced, and must sync before `2026-10-02-operation-journal` starts.
> The journal's proposal, design, and delta specs need the edits listed under `Edits required in operation-journal` before it starts.

## Intent

The access model is an identity-based access control list: a rule gives one principal a set of operations on a path prefix in a namespace, the longest matching prefix decides, and no rule means no access.
Four gaps weaken the containment and attribution that north star principle 2 promises.

1. **Caller identity is not checked.**
   Every `VFS` file operation takes a principal id from its caller and does not check that the principal exists.
   `bootstrap_admin`, `create_namespace`, and `create_principal` check no caller, and the maintenance calls (`run_gc`, `reindex`, and others) are open to any code that holds the `VFS` object.
   The phase1-core design (decision D15) left authentication to a later service layer, but no baseline spec states the boundary.
2. **One operation, `admin`, answers four separate questions about a grant:** on which prefixes a principal may grant, which operations it may confer, to whom, and whether the grantee may grant onward.
   A principal with `admin` on a prefix can confer any operation on it to any principal, itself included.
   The docstrings say `admin` "does not read or write files", which is true for one call and false after a self-grant.
3. **A rule cannot be removed and access cannot be reviewed.**
   The metadata store contract can set a rule and list one principal's rules.
   A narrower rule that overrides a wider one can be changed but not lifted, and no call answers "which principals can reach this path?".
4. **A namespace can lose its last admin.**
   `grant` replaces the grantee's operations, so an admin that grants itself a set without `admin` on `/` locks the namespace, and `bootstrap_admin` is single-use.
   The documented repair is a direct write to the metadata store, which checks nothing and records nothing.

## User Stories

### Story: identity-enters-at-one-point

As an operator who embeds ai-vfs, I want a principal's identity to enter the library at one checked and recorded point, so that a host bug cannot act as the wrong principal and so that I can put my own authentication or a service boundary in front of that point without changing the file operations.

Ladders to north star principle 2 (attributable, contained) and principle 4 (embeddable, no lock-in).

### Story: request-code-holds-least-power

As an operator, I want the code that serves requests to hold only the power to act as principals in one namespace, so that a fault in that code cannot create principals, change rules as the operator, run maintenance, or reach another namespace.

Ladders to north star principle 2 (contained).

### Story: bounded-grant-delegation

As an operator, I want to give a principal the right to manage grants on a subtree with a stated limit on what it can confer, and to choose whether that principal can give itself access to file content, so that delegating grant management does not hand over everything beneath the prefix.

Ladders to north star principle 2 (contained).

### Story: review-and-revoke-access

As an operator or a grant manager, I want to list who can reach a path, to see who granted each rule, and to remove a rule, so that I can answer an access question and withdraw access without leaving an override behind.

Ladders to north star principle 2 (attributable, contained).

### Story: operator-manages-rules

As an operator whose application has its own roles, I want to set and remove rules myself, with each act recorded under a name I supply, so that I can copy my roles into rules, leave a manager's grants untouched, and repair a namespace that has no grant manager without writing to the metadata store.

Ladders to north star principle 2 (attributable, contained) and principle 4 (embeddable).

## Scope

**In scope:**

- **storage:** the metadata store contract gains reads of a principal and a namespace, rule removal, and the listing that an access review needs, on every declared backend (a contract-floor change).
  A stored rule gains its manager limit (control right, ceiling, self-grant setting) and its grantor; this is a schema migration.
  A rule can be stored or removed on the condition that the stored rule is still the one the caller read.
  `has_any_admin` leaves the contract.
- **access-control:** the four public objects (`VFS`, `Namespace`, `Session`, and `AccessManager`) and which calls each one carries; the existence check on a principal; the grant model; rule removal and access review; the removal of `bootstrap_admin`; the actor of an operator act.
  `PermissionCheck` covers `read`, `write`, `delete`, and `execute` on a `Session`, and the control-right check on the `AccessManager`.
- **session:** the `Session` is the only holder of a principal's file operations and carries nothing about rules; a `Session` is obtained from a `Namespace`, and the package exports the four public objects.
- **file-operations, execution:** the requirements that state the signature of a call that takes a principal id (`KeywordOnlyArguments`, `VfsExecutePermission`) are restated for the `Session`.
- **observability:** every public call of the four objects that reaches a store is traced, under a span named `<object>.<method>`; opening a `Session` or an `AccessManager` writes an audit record when the audit log is on; an operator act records the integrator's label, or a reserved operator name, as its actor.
- **Wording of the other baseline requirements:** many requirements in file-operations, execution, search, versioning, and storage use `vfs.<operation>` or "the VFS" as a name for the operation or for the library, and their guarantees do not change.
  They are reworded when this change syncs, on the baseline as it stands then, because other active changes hold their own copies of the same requirements (`design.md`, decision `BaselineWordingPassAtSync`).

**Out of scope:**

- Roles and groups.
  The embedding application maps its roles to rules.
  The original design document listed roles as a possible expansion; this change does not take it up.
- Authentication.
  The integrator verifies credentials and maps them to a principal, in its own code or its own service boundary; ai-vfs provides the `Namespace` that this code calls.
- An authorization decision made outside ai-vfs.
  Invisible pruning runs inside metadata store queries, so the path decision stays in the library; the integrator controls access by managing rules.
- Defense against the host process.
  Code that holds the `VFS` also holds the metadata store, so the library cannot contain it.
- A rule that tells an agent from a person.
  `principal_type` is a label the library does not read; whether an agent's tools receive an `AccessManager` is the integrator's choice.
- A `Session` restricted to part of its principal's grants.
- Cascading revoke and dependency tracking between rules.
- A `Namespace` object that spans more than one namespace.
- A call that reads the audit log, and the rules for who sees which record; operation-journal owns both.

## Approach

### Public objects

Four public objects replace the one `VFS` object of today.

The **`VFS`** stays the root: the deployment, which the integrator constructs from the configuration and which contains the namespaces.
It keeps the calls that act on the deployment or on a whole namespace and name no principal: `initialize`, `close`, `create_namespace`, `create_principal`, `resolve_name`, `gc` (today `run_gc`), `reindex`, `repair_blob_registry`, `index_profile_migrate`, and `index_profile_retire`.
It loses every call that takes a principal id.
It sets and removes rules without acting as a principal, it reviews access, and it opens a `Namespace`.
The code that holds the `VFS` is the operator; no secret is involved, and holding the `VFS` is the authority.

A **`Namespace`** is one namespace of the deployment.
The record that `create_namespace` returns, which has this name today, becomes `NamespaceMeta`.
It opens a `Session` and an `AccessManager` for a principal in that namespace, and does nothing else.
Request-handling code holds a `Namespace`, not the `VFS`.
The `Namespace` takes a principal id, not a credential; the integrator's authentication code, or a service boundary, maps a credential to a principal and calls the `Namespace`, and nothing behind it changes.
The library holds no ambient principal: no global or context variable names the caller.
Opening a `Session` or an `AccessManager` refuses a principal id that names no principal.
It is a traced call whether it succeeds or is refused, and a successful call writes an audit record when the audit log is on.

A **`Session`** carries every file operation of its principal (19 of the 22 methods of today's `VFS` that take a principal are on `Session` already) and nothing about rules.
The forms of these calls that take a principal id stop existing.
The rules are checked on every call, as today, so a removed rule takes effect on a `Session` that already exists.

An **`AccessManager`** carries a principal's grant management: grant, remove a rule, review access, and the check for the control right.
Code that holds only a `Session` cannot change access, whatever its principal holds.

```python
vfs = VFS(config)
await vfs.initialize()
meta = await vfs.create_namespace("team-a")  # NamespaceMeta
namespace = await vfs.namespace(namespace_id=meta.id)
session = await namespace.session(principal_id=principal.id)
access = await namespace.access_manager(principal_id=principal.id)
```

Reference: AWS (`sts:AssumeRole`) and Google Cloud (the Service Account Token Creator role) both separate the right to act as an identity from the right to administer policy, limit it to named identities, and, in AWS, record each request (<https://docs.aws.amazon.com/IAM/latest/UserGuide/cloudtrail-integration.html>).

### Grant model

A rule has two parts: the file operations its principal may perform (`read`, `write`, `delete`, `execute`), and, for a grant manager, a limit.
The limit is the control right on the prefix, a ceiling (the operations the manager may confer, which can include the control right), and a self-grant setting (whether the manager may be its own grantee; without the setting it may not).
Both kinds of manager are supported in one namespace: one that can gain access to file content, and one that cannot.

A principal's longest matching rule decides a grant alone, in four checks: it gives the control right; every conferred operation is inside its ceiling; if the grantee is the grantor, the rule allows self-grant and the grant leaves the grantor's limit unchanged; and a conferred limit is no wider than the grantor's own (ceiling and self-grant setting).

Three rules keep a limit from being widened:

- A principal cannot widen or remove its own limit.
- A manager cannot confer a limit wider than its own.
- The bar on self-grant depends on principal creation being an operator act.
  It guards against a single principal; two principals that cooperate can still pass access.

The operator is above these rules.
The first grant manager of a namespace is an operator-set rule, so `bootstrap_admin`, its single-use claim, and a last-admin guard are not needed; a namespace without a manager is repaired with one operator call.

Reference conventions, checked against their documentation on 2026-11-10; each documents the first two rules as the mistakes to avoid:

- Google Cloud IAM, "Set limits on granting roles" (a limited IAM admin): <https://cloud.google.com/iam/docs/setting-limits-on-granting-roles>
- AWS IAM, "Permissions boundaries for IAM entities": <https://docs.aws.amazon.com/IAM/latest/UserGuide/access_policies_boundaries.html>
- OpenAFS, the `a` (administer) right, as an example of a control right on a directory: <https://docs.openafs.org/Reference/1/fs_setacl.html>

Models considered and not followed: the Kubernetes RBAC subset rule with an override right (`escalate`, `bind`), and the SQL per-privilege grant option.
Under either, a manager that must not hold content access could confer nothing.

### Grantor, removal, and review

Each rule records its grantor: the id of the granting principal, or nothing when the operator set the rule.
A rule has one grantor, because a new rule for the same principal, namespace, and prefix replaces the old one.
A role sync manages only the rules the operator set; a review can list the rules one manager granted.
Removing a manager's control right does not remove the rules that manager granted; an operator finds them through the review and removes them.

An operator call takes an optional label from the integrator, such as the id of the person in its application who caused the act.
The audit record names that label as the actor; without a label it names a reserved operator name.
The label is in the audit record only, as AWS records a source identity in CloudTrail and not on the policy (<https://docs.aws.amazon.com/IAM/latest/UserGuide/id_credentials_temp_control-access_monitor.html>).

### Size and migration

Calls that pass a principal to `VFS` today: 1,660 in 54 test files, 80 in 4 notebooks, 24 in 2 library files, and 6 in 2 demo files.
The edit is wide and mechanical.
No release tag exists, so no deprecation schedule is required.
The rules table changes, so the change carries a schema migration for each backend and a version bump of the schema.

## Edits required in operation-journal

Operation-journal starts after this change and must be edited for it first.
Each edit needs the user's approval, because the journal's decisions are locked.

- Its `history` and `undo` calls are specified on `VFS` with a principal id; they move to the object that carries them, and their span and audit names follow the rules of this change.
- It decides who sees a permission change by `admin` on the path prefix, and who sees namespace creation, GC runs, and other principals' execute outcomes by `admin` on `/`.
  A manager with a ceiling could not have made every permission change under its prefix, namespace-wide authority is now the operator, and a session carries nothing about rules.
  The replacement rule is decided when the journal is edited (decided with the user on 2026-11-11).
- Its fixed list of operation names has no name for a `Session` or an `AccessManager` being opened, a rule being removed, or a rule the operator sets.
- It makes the audit log mandatory, so each opened `Session` and `AccessManager` writes one permanent record.
- It journals `bootstrap_admin` as a permission change; that call no longer exists.

## Open Questions

None.

## Resolved Questions

All decided with the user.
Entries dated before the names were decided use the working terms: the operator handle is the `VFS`, an issuer is a `Namespace`, and a grant handle is an `AccessManager`.

- 2026-11-10 ai-vfs provides mechanisms; the integrator owns authentication and decides which rules exist.
- 2026-11-10 Caller identity: refuse unknown principal ids, and issue file operations only through a handle from one entry point.
- 2026-11-10 The code that constructs the `VFS` receives an operator handle; request-handling code does not.
- 2026-11-10 The operator handle sets and removes rules without acting as a principal; `bootstrap_admin` and the last-admin guard are not needed.
  This replaces the single-use bootstrap claim decided on 2026-10-21 (sqlite-transaction-isolation, `SingleUseBootstrapClaim`), which existed because no operator concept did.
- 2026-11-10 The calls that name no principal, `resolve_name` included, move to the operator handle.
- 2026-11-10 Grant model: a control right with a ceiling on what its holder may confer.
- 2026-11-10 Separation of duty is supported and optional: a grant manager can be barred from gaining content access, or allowed to gain it.
- 2026-11-10 The spec cites Google Cloud's limited IAM admin and AWS permissions boundaries, and AFS as an example of a control right on a directory.
- 2026-11-10 Grant management is separate from the `Session`.
  An agent that gives another agent access through its session is a failure, not a feature; whether an agent's tools receive a grant handle is the integrator's choice.
- 2026-11-10 This is one change, not several; it starts after operation-access-plans and syncs before operation-journal starts.
- 2026-11-11 The check for the control right lives on the grant handle; a `Session` checks `read`, `write`, `delete`, and `execute` only.
- 2026-11-11 Each rule records its grantor in one field; revoke does not cascade.
  Google Cloud IAM and AWS IAM store no grantor on a grant and rely on an audit log that is always on; ai-vfs keeps the grantor on the rule because its audit log can be off until operation-journal lands, and no call reads the log before then.
- 2026-11-11 The actor of an operator act is a label the integrator passes, with a reserved operator name as the default; the label is stored in the audit record, not on the rule.
- 2026-11-11 Issuing a handle is a traced call and writes an audit record when the audit log is on.
- 2026-11-11 A separate issuer, limited to one namespace, issues sessions and grant handles; there is no issuer for every namespace.
  Every handle, rule, and audit record is per namespace, no operation spans two, and access-control `NamespaceBoundary` requires isolation between them.
- 2026-11-11 A principal cannot widen or remove its own limit.
  The earlier wording, "cannot change its own rule", would stop a manager that is allowed to grant to itself.
- 2026-11-11 Each rule that gives the control right states whether its holder may grant to itself; without the setting, the holder may not.
- 2026-11-11 A manager cannot confer a limit wider than its own, so only a manager that may grant to itself can let another manager do so.
- 2026-11-11 Who sees which audit record is decided when operation-journal is edited.
- 2026-11-11 A removal is decided like a grant: the manager must be able to confer the rule it removes and the access that results, because removing a narrower rule can widen access.
- 2026-11-11 A manager may replace or remove a rule only if it could have conferred that rule, as Google Cloud limits the roles a principal can "grant and revoke".
- 2026-11-11 A manager cannot remove its own rule, because the rule that decides afterward can hold a wider limit; a self-grant on a narrower prefix carries the manager's limit unchanged or no limit.
- 2026-11-11 Structure: the file operations and the access checks live in an internal engine.
  The operator handle owns the engine; an issuer and the handles it issues hold a view of the engine that is fixed to their namespace, and hold no reference to the operator handle.
  Python cannot hide one object from another, so this limits how far a mistake reaches and does not stop hostile host code.
  Chosen for the safest design, not the smallest change.
- 2026-11-11 The public objects are `VFS` (the root: the deployment, which contains namespaces and keeps lifecycle, administration, and the operator's rule calls), `Namespace` (one namespace; it opens the two objects below), `Session` (one principal's file operations), and `AccessManager` (one principal's grant management).
  `Namespace` is the public form of the namespace-bound view in the structure decision above.
  There is no separate operator object: lifecycle and administration stay on one object, because the holder of either could obtain the other.
  An earlier choice the same day named the root `Operator` and the one-namespace object `VFS`; the user replaced it.
- 2026-11-11 The record that `create_namespace` returns is renamed from `Namespace` to `NamespaceMeta`, so that one word names one thing.
- 2026-11-11 The opening calls are named for what they return: `vfs.namespace(namespace_id=...)`, `namespace.session(principal_id=...)`, and `namespace.access_manager(principal_id=...)`.
- 2026-11-11 A span is named `<object>.<method>` (`vfs.gc`, `namespace.session`, `session.read`, `access_manager.grant`), with no library prefix.
  The OpenTelemetry tracing specification, read on 2026-11-11, requires no prefix on a span name, and the tracer name already identifies the library.
- 2026-11-11 The audit operation names for an opened `Session` and `AccessManager` are `session` and `access_manager`, the names of the calls.
- 2026-11-11 A refused request to open a `Session` or an `AccessManager` is traced and writes no audit record, as every other refused call does.
- 2026-11-11 A review answers two separate questions: which access a manager can manage or has granted, and who has access to a given path.
  The operator, and a manager on a prefix that covers the path, may ask the second.
  For a rule that lies above the manager's own prefixes, the manager sees the principal and its operations on the path, and not the rule's prefix, limit, or grantor.
  A principal whose rule above the manager's prefixes holds a manager limit and no operations is left out of the manager's listing and shown in the operator's.
- 2026-11-11 The method `run_gc` is renamed `gc`, so its span needs no exception to the span naming rule.
  No recorded reason for the exception was found.
- 2026-11-11 A manager's grant and removal are written on the condition that the stored rule is still the one their checks read, on every backend.
  When the condition fails, the call decides again, up to a fixed number of attempts, and then raises `ConflictError`.
  This is the pattern that a write without `expected_version` already follows.
- 2026-11-11 The migration turns a stored rule that lists `admin` into a manager limit with every operation and the control right in its ceiling and self-grant allowed.
  No installation exists outside development.
