# Design: Access grants and caller identity

## Context

- The access model is an access control list: a rule gives one principal operations on a path prefix in a namespace, the longest matching prefix decides alone, and no rule means no access.
  This change keeps that model and changes who may store a rule, what a rule holds, and how a caller's identity enters the library.
- One object, `VFS`, carries every call today: 31 public methods, of which 22 take a principal id that nothing checks.
  Calls that pass a principal id to `VFS`: 1,660 in 54 test files, 80 in 4 notebooks, 24 in 2 library files, and 6 in 2 demo files.
- `operation-access-plans` is synced.
  It gives each operation a description of the access it needs and decides every check through one evaluator.
  This change decides a grant, a removal, and the control-right check through that evaluator.
- `operation-journal` starts after this change and is edited for it first (proposal, `Edits required in operation-journal`).
- No release tag exists, so no installation outside development holds data, and no deprecation schedule is required.
  The rules table and the audit record still change shape, so the change carries a migration for each backend.
- Python cannot hide one object from another object in the same process.
  Every separation below limits how far a mistake in host or library code reaches.
  None of it contains hostile code in the host process (proposal, Out of scope).
- Reference systems, read on 2026-11-10: Google Cloud IAM ("Set limits on granting roles"), AWS IAM (permissions boundaries, `sts:AssumeRole`, CloudTrail source identity), and the OWASP Authorization and Logging cheat sheets.
  The OpenTelemetry tracing specification and its naming page were read on 2026-11-11.

## Decisions

### Decision: MechanismsNotPolicy

**Chosen:** ai-vfs provides the mechanisms: rules, the check on every call, and one point where a principal id enters.
The integrator verifies credentials, maps them to a principal id, and decides which rules exist.
The path decision stays in the library.

**Rationale:** An embedding application already has users, roles, and a login.
A second identity system inside a library would have to be mapped to the first one anyway.
The path decision cannot leave the library, because invisible pruning runs inside metadata store queries: a listing must leave out what the principal may not read before a page is built.

**Alternatives considered:**

- ai-vfs verifies credentials: it would own token formats, key storage, and expiry, and none of these is a file-system concern.
- An authorization decision outside ai-vfs (a policy engine called per request): it cannot filter a paged listing without loading every row first.

### Decision: FourPublicObjects

**Chosen:** `VFS`, `Namespace`, `Session`, and `AccessManager`.

| Object          | Obtained from                                | Carries                                                                                                                      |
| --------------- | -------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------- |
| `VFS`           | `VFS(config)`                                | lifecycle, namespace and principal creation, name resolution, maintenance, rules as the operator, access review, `namespace` |
| `Namespace`     | `VFS.namespace(namespace_id=...)`            | `session`, `access_manager`                                                                                                  |
| `Session`       | `Namespace.session(principal_id=...)`        | one principal's file operations, search, and code execution                                                                  |
| `AccessManager` | `Namespace.access_manager(principal_id=...)` | one principal's `grant`, `remove_rule`, `list_rules`, `list_access`, `require_control`                                       |

`VFS` stays the root: the deployment, which contains namespaces.
It keeps its constructor and its administration calls, and loses every call that takes a principal id.
The code that holds the `VFS` is the operator.
The opening calls are named for what they return (`namespace`, `session`, `access_manager`).
The record that `create_namespace` returns is renamed from `Namespace` to `NamespaceMeta`, as the file record is `FileMeta`.
`run_gc` is renamed `gc`.
`VFSConfig` keeps its name.

**Rationale:** Each object holds one kind of authority, so the type that a piece of code receives states what that code can do.
Request-handling code receives a `Namespace` and cannot create a principal, set a rule as the operator, run maintenance, or name another namespace.
An agent's tools receive a `Session` and cannot change access, whatever rules the agent's principal holds.
Every file operation takes one namespace and none spans two, so an object bound to one namespace loses nothing.
`VFS` as the root keeps the meaning the name has today, so `VFS(config)` and the administration calls read as they do now.

**Alternatives considered:**

- Keep the principal id as an argument and add an existence check: a host bug can still pass the wrong id on any call, and every caller still holds every power.
- A root named `Operator` and a one-namespace object named `VFS`: the same structure with other names.
  The root's name would state its authority, but `VFS` would change meaning, and the user reads `VFS` as the deployment (2026-11-11).
- A `VFS` root with a separate `Operator` object for administration: the holder of the root can obtain the `Operator`, so the split adds an object and contains nothing.
- Another word for the one-namespace object (`Workspace`, `Volume`): two words for one concept.
- Grant management on the `Session`: an agent that holds a `Session` for a grant manager could then give access to another agent.
  The user decided on 2026-11-10 that this is a failure and not a feature.

### Decision: EngineAndNamespaceView

**Chosen:** The file operations and the access checks move out of the public methods of the `VFS` class into an internal engine that the `VFS` owns.
A `Namespace` holds a view of the engine that is fixed to one namespace.
A `Session` and an `AccessManager` hold that view and a principal id.
None of the three holds a reference to the `VFS`, the engine, or the metadata store through a public attribute.

**Rationale:** Each object holds a reference only to what it may use (least authority).
A test can then check two properties of the object graph: no public attribute of a `Namespace`, a `Session`, or an `AccessManager` leads to the `VFS`, and no call on them accepts a namespace id.
The sandbox layer reaches through `session._vfs` today to read a page limit, so a shortcut through a private attribute is a mistake that has already happened.

**Alternatives considered:**

- The three objects are thin fronts that hold the `VFS`: one private attribute leads from a `Session` to every power in the deployment.
- One engine without the namespace view: a `Session` holds an object that can act in any namespace.

### Decision: ControlRightWithCeiling

**Chosen:** A rule holds the file operations of its principal and, for a grant manager, a limit: the control right on the prefix, a ceiling (the operations the manager may put in a rule, optionally with the control right), and a self-grant setting that is off unless stated.
`admin` stops being an operation type.
The manager's deciding rule decides a grant alone.

**Rationale:** One operation, `admin`, answered four questions: where a principal may grant, what it may confer, to whom, and whether the grantee may grant onward.
The limit answers each one separately.
A manager that cannot read file content and a manager that can are both expressible, by the self-grant setting and the ceiling.
Google Cloud ("limited IAM admin") and AWS (permissions boundaries) use the same shape, and both document the two mistakes that the requirement forbids: a principal that widens its own limit, and a manager that confers a limit wider than its own.

**Alternatives considered:**

- A manager confers only what it holds (the Kubernetes subset rule, the SQL grant option): a manager that must not hold content access could confer nothing.
- A separate "grant" operation type beside the five: it still does not say what may be conferred.

### Decision: RemovalDecidedLikeAGrant

**Chosen:** A manager may replace or remove a rule only if it could confer that rule, and may remove a rule only if it could also confer the access that results.
A manager cannot remove a rule of its own.
A self-grant keeps the manager's limit unchanged or drops it.

**Rationale:** Three cases widen access by a removal or a replacement.
Removing a narrower rule exposes the wider rule above it.
A manager with a small ceiling could delete a stronger rule that the operator set.
A manager that removes its own narrower rule is then decided by its wider one.
Each case would let a manager pass its ceiling without a grant, so each is refused (decided with the user on 2026-11-11).

**Alternatives considered:**

- Any manager on the prefix may remove any rule under it: simpler, and all three cases stay open.

### Decision: OperatorAboveTheRules

**Chosen:** The operator, which is the code that holds the `VFS`, sets and removes any rule without holding one.
`bootstrap_admin`, its single-use claim, `has_any_admin`, and a last-manager guard are removed.

**Rationale:** The first manager of a namespace must come from outside the rules, and the code that constructs the `VFS` already holds the metadata store.
One operator call repairs a namespace with no manager, where the repair today is a direct write to the store that checks and records nothing.
This reverses the single-use bootstrap claim decided on 2026-10-21 in sqlite-transaction-isolation; that decision existed because no operator concept did.

**Alternatives considered:**

- Keep the bootstrap call and add a guard against removing the last manager: the guard must be decided under concurrency on every backend, and it still leaves an integrator's role sync without a way to set rules.

### Decision: TwoReviewQuestions

**Chosen:** A review answers two separate questions with two calls.
`list_rules` answers which access a manager can manage and which rules it granted: the rules at or under the prefixes it manages.
`list_access` answers who has access to one path.
The operator, and a manager on a prefix that covers the path, may call `list_access`.
For a deciding rule above the manager's own prefixes, the manager sees the principal and its operations on the path, and not the rule's prefix, limit, or grantor.
A principal whose rule above the manager's prefixes holds a limit and no operations is left out of the manager's listing; the operator's listing shows it.

**Rationale:** The story asks for a list of who can reach a path, and an answer that leaves out a principal with access is wrong: the manager could remove the rules it sees and believe the path is closed.
The full rule would tell the manager how far that principal's access goes outside the area it manages.
The principal and its operations on the one path are enough to answer the question (decided with the user on 2026-11-11).

**Alternatives considered:**

- The operator only: a manager cannot answer an access question about its own area.
- The full rule for every principal: it shows a manager the reach of rules it does not manage.
- Leave out every principal whose rule is above the manager's prefixes: the answer is incomplete.

### Decision: GrantorOnTheRuleLabelInTheAuditRecord

**Chosen:** A rule stores its grantor: a principal id, or nothing for the operator.
An operator call takes an optional label; the audit event records it as the actor name, with the reserved name `__operator__` as the default.
An audit event is attributed to a principal or to the operator, never both, so `AuditEvent.principal_id` becomes optional and the event gains an operator actor name.
A span carries no label.
A GC run is an operator act and uses the same actor; it replaces the `__system__` principal id that GC events carry today.

**Rationale:** The grantor serves two needs: a role sync must tell its own rules from a manager's, and a review must find the rules one manager granted after that manager loses the control right.
Google Cloud and AWS store no grantor and rely on an audit log that is always on; ai-vfs can run with the audit log off until operation-journal lands, so the fact must be on the rule.
The label can be a person's id in the integrator's system, so it stays out of telemetry and out of the rules table, as AWS keeps a source identity in CloudTrail.
A label stored in `principal_id` could equal a real principal's id and attribute the act to that principal.

**Alternatives considered:**

- The label on the rule: it puts the integrator's user ids in a table that every review returns.
- The label in `principal_id`: a reader cannot tell an operator act from a principal's act.
- Cascade a removal to the rules the removed manager granted: no dependency tracking exists, and the user decided on 2026-11-11 that revoke does not cascade.

### Decision: OpeningIsCheckedTracedAndAudited

**Chosen:** `Namespace.session` and `Namespace.access_manager` read the principal from the store and raise `NotFoundError` for an unknown id.
Each call has a span, whether it succeeds or is refused.
A successful call writes one audit event when the audit log is on, with the operation name `session` or `access_manager`; a refused call writes none.
Rules are read on every later call, so an open `Session` holds no decision.

**Rationale:** The opening call is the one place a principal id enters, so it is the place to check the id and to record that code began to act as that principal (the same role as `sts:AssumeRole` in CloudTrail).
A refused opening is traced and not audited, as every other refused call is: one rule for every refusal (decided with the user on 2026-11-11).
The audit operation names are the names of the calls (decided with the user on 2026-11-11).

**Alternatives considered:**

- Check existence on every operation: one more store read per call, for a fact that the rules lookup already implies (a principal with no rules is denied).
- Audit a refused opening: it would be the only refused call in the audit log, and its event would have no actor, because the id it names is no principal.
- Audit names in a verb form (`open_session`): they would differ from the call names.

### Decision: SpanNamedByObjectAndMethod

**Chosen:** A span is named `<object>.<method>`, where the object is `vfs`, `namespace`, `session`, or `access_manager`.
Examples: `vfs.gc`, `vfs.namespace`, `namespace.session`, `session.read`, `access_manager.grant`.
The rule has no exception: `run_gc` is renamed `gc`, and no recorded reason for its old exception was found.
The `vfs.operation.name` label of the duration metric is the span name.
Attribute and metric names keep the `vfs.` namespace (`vfs.namespace`, `vfs.principal_id`, `vfs.operation.duration`).

**Rationale:** Four objects now carry calls, and `remove_rule`, `list_rules`, and `list_access` exist on two of them, so a name without the object is ambiguous.
The OpenTelemetry tracing specification asks for a name that identifies the work, gives `get_account` as an example, and requires no library prefix; the tracer name, which is already `vfs`, identifies the library.
Its naming page asks for dot namespaces on attribute and metric names, which the `vfs.` names already follow.
The store spans are already named by component and method (`metadata.<method>`, `blob.<method>`, `search.<method>`).
The spans of the root keep the names they have today, because the object name and the old prefix are the same word.

**Alternatives considered:**

- `vfs.<method>`, as today: same-named methods on two objects share a name.
- `vfs.<object>.<method>`: the root's spans double the word (`vfs.vfs.gc`).

### Decision: ConditionalRuleWrite

**Chosen:** A manager's grant and removal write on a condition: the stored rule is still the one the checks read, or still absent.
The condition is one atomic step in the metadata store, on every backend, keyed on the rule's id, which every write replaces.
When the condition fails, the call reads the rules again and decides again, up to 5 attempts, then raises `ConflictError`.
The audit event is written after the conditional write succeeds, so a call records one event however many attempts it made.
The operator's `set_rule` and `remove_rule` carry no condition.

**Rationale:** A grant is a check followed by a write, and nothing joins them today.
Most interleavings give a result that some legal order of the two calls also gives: for example, the operator narrows a manager's ceiling while that manager's grant is in flight.
Three do not, and in each the check reads the same record that the write replaces or removes: a grant that replaces a rule, a removal, and a grant to oneself on the prefix of one's own deciding rule.
The third restores a limit that the operator just narrowed.
All three concern one record, so a condition on that record closes them without a transaction.
The MongoDB store has no transactions, and every store already gives this kind of condition for a file's current version.
This is the pattern of a write without `expected_version` (file-operations `OptimisticConcurrency`): read, compute, conditional write, read again on a collision, 5 attempts, then the collision error.
It rests on one fact that holds today: no call deletes a principal.

**Alternatives considered:**

- A transaction around the check and the write: it holds on SQLite and PostgreSQL and does nothing on MongoDB, and a contract may promise only what every backend gives.
- Accept the interleavings: a manager could restore its own wider limit.
- Raise `ConflictError` on the first failed condition: the caller passed no expectation about the stored rule, so the failure is not one it can act on.

### Decision: BaselineWordingPassAtSync

**Chosen:** The delta specs restate a baseline requirement only when it is the one that defines a changed contract: which object carries a call, a signature, the span naming rule, or an audit field.
Baseline requirements that use `vfs.<operation>(...)` or "the VFS" as a name for an operation or for the library keep their guarantee; they are reworded when this change syncs, on the baseline as it stands then.
The same pass renames the spans that other requirements mention (`vfs.execute` becomes `session.execute`); observability `OTelSpansOnAllOperations` is the requirement that defines the names.
Until then, read `vfs.<operation>` in baseline prose as that operation on a `Session`.

The requirements to reword at sync, found by search on 2026-11-11: file-operations `TrashPrefix`, `CollectionPaging`, `StatReportsCurrentSize`, `BatchedStat`, `PathLookup`; execution, every requirement that names `vfs.execute` or `vfs.stat_many`; search `FindSearchPredicates`, `FulltextMatchMode`, `SearchResultPaging`; session `CdOperation`, and the session Purpose and Technical Notes.
With `VFS` as the root, the text that names `VFS.close()`, `vfs.reindex`, and "the VFS is initialized" in storage and versioning stays correct.

**Rationale:** A MODIFIED block replaces the baseline requirement whole.
`operation-journal` and `posix-filesystem-semantics` hold their own copies of several of these requirements.
A copy made today would be stale at sync and would have to be made again.
The rewording changes no SHALL, so it is a clarification under the project's rule for spec changes.

**Alternatives considered:**

- Restate every requirement now: about 260 baseline lines name `VFS` or `vfs.`, and each copy would need a second pass at sync.
- Leave the wording as it is: a scenario that calls `vfs.read(..., principal_id=...)` would describe a call that does not exist.

## Architecture

```text
integrator code (startup)                 integrator code (per request)
        |                                           |
        v                                           v
   +----------+   namespace(namespace_id)     +-----------+
   |   VFS    |------------------------------>| Namespace |  one namespace
   +----------+                               +-----------+
        | owns                                  |        |
        v                              session  |        |  access_manager
   +----------+    namespace view               v        v
   |  engine  |<-------------------------+-----------+ +---------------+
   | (private)|                          |  Session  | | AccessManager |
   +----------+                          +-----------+ +---------------+
     |      |                             file ops,      grant, remove_rule,
     v      v                             search,        list_rules, list_access,
 metadata  blob                           execute        require_control
  store    store
```

- The engine holds the stores, the file operations, and the access evaluator of `operation-access-plans`.
- The `VFS` keeps lifecycle, administration, and the operator's rule calls, and passes the rest to the engine.
- The namespace view exposes the engine's operations with the namespace id fixed.
  It exposes no operator call.
- A sandbox receives the FS-port, which holds the `Session`.
  The sandbox layer reads its limits from the view, not through a private attribute of the `Session`.

A grant, a removal, and `require_control` go through the evaluator with the manager's deciding rule as input:

```text
grant(grantee, prefix, rule)
  1. argument refusals (unknown operation, trash prefix)        -> ValueError
  2. grantee exists                                              -> NotFoundError
  3. grantor's deciding rule on prefix holds the control right   -> PermissionDeniedError
  4. rule is conferrable (or the self-grant conditions hold)     -> PermissionDeniedError
  5. a stored rule that the grant replaces is conferrable        -> PermissionDeniedError
  6. store the rule with the grantor; write the audit event
```

Step 6 stores the rule on the condition that the rule step 5 read is still the stored one; when it is not, the call starts again at step 3 (decision `ConditionalRuleWrite`).

### Migration

- **Rules.**
  A stored rule gains a manager limit (control right, ceiling, self-grant setting) and a grantor, all empty for an existing rule.
  A stored rule whose operations list `admin` loses `admin` from its operations and gains a limit with the control right, a ceiling of every operation and the control right, and self-grant allowed.
  That limit confers what `admin` confers today.
- **Audit events.**
  The principal becomes optional and an operator actor name is added.
  Existing GC events with the principal id `__system__` become operator events with the actor name `__operator__`.
- **SQL backends:** one Alembic revision does both.
  **MongoDB:** the migration command rewrites the same documents.
- The schema version of the metadata store rises by one.
- Test plan: a migration test on each backend starts from a store that holds an `admin` rule, a rule without `admin`, and a GC audit event, and checks the three results above.

## Risks

- **The edit is wide.**
  About 1,770 call sites change form.
  Mitigation: the change is mechanical per call (`vfs.read(path, namespace_id=..., principal_id=...)` becomes `session.read(path)`), and the suite runs after each capability's tests are moved.
  The 52 test sites that construct a `VFS` keep their construction and gain the calls that open a `Namespace` and a `Session`; the tasks decide whether shared fixtures do that.
- **`Namespace` changes meaning in code.**
  It is a record today and becomes the one-namespace object; the word appears 29 times in Python code.
  Mitigation: the record is renamed to `NamespaceMeta` in one step, before the new class is added, so no commit holds both meanings.
- **Every span name of a file operation changes.**
  Tests and notebooks that assert `vfs.read` or `vfs.write` change with it.
  Mitigation: no release exists, and the tasks change the span-coverage test first, so a missed name fails a test.
- **A principal becomes deletable later.**
  The conditional rule write covers one record, and it is enough because no call deletes a principal.
  Mitigation: a change that adds principal deletion must decide what happens to that principal's rules and to a grant in flight.
- **`operation-journal` holds decisions that this change invalidates.**
  Mitigation: the five edits are listed in the proposal, each needs the user's approval, and `ORDER.md` places the journal after this change.
- **A review shows a manager the path prefixes of the rules under its own prefix.**
  A directory name can be sensitive, and the manager may hold no `read`.
  Accepted: a manager must see a rule to replace or remove it.
