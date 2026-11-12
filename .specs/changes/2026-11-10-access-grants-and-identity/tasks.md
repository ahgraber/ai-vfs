# Tasks: Access grants and caller identity

Groups are in build order: each group uses only what earlier groups built.
Within a group, a test task comes before the task that makes it pass.

## 1. Records and schema

- [ ] 1.1 Rename the record class `Namespace` to `NamespaceMeta` in `src/vfs/models.py` and at every use in `src/`, `tests/`, `demo/`, and `notebooks/`; run the suite, which passes unchanged.
- [ ] 1.2 Add `ManagerLimit` (control right, ceiling, self-grant setting, off by default) to `src/vfs/models.py`, and give `Permission` an optional `manager_limit` and an optional `grantor_id`; refuse `admin` in `Permission.operations` and in a ceiling's operations.
- [ ] 1.3 Make `AuditEvent.principal_id` optional and add `operator_actor`; validate that exactly one of the two is set.
- [ ] 1.4 Extend `tests/unit/test_models.py`: a `Permission` with and without a limit and a grantor; `admin` refused as an operation; an `AuditEvent` with both actors or with neither refused.
- [ ] 1.5 Add the columns for the limit and the grantor to `permissions`, and the operator actor to `audit_events` with a nullable principal, in `src/vfs/stores/schema.py`.
- [ ] 1.6 Write `tests/unit/test_migrations.py` cases, which fail first: from a store at revision 0006 that holds a rule with `admin`, a rule without it, and a GC audit event with principal `__system__`, the migration gives a limit with the control right, a ceiling of every operation and the control right, and self-grant allowed; an unchanged second rule with no limit and no grantor; and an operator event with the actor name `__operator__`.
- [ ] 1.7 Add Alembic revision `0007_grant_limit_and_operator_actor.py` that makes task 1.6 pass on SQLite and PostgreSQL.
- [ ] 1.8 Add the same rewrite for MongoDB documents to the migration command in `src/vfs/migrate.py`, with the task 1.6 cases in `tests/integration/test_mongo_metadata.py`.
- [ ] 1.9 Raise the metadata schema version by one where the stores record it.

## 2. Metadata store contract

- [ ] 2.1 Add a contract module `tests/grant_store_contract.py`, following `tests/store_collection_contract.py`, with one test per scenario of storage `GrantRecordAndQueries`: round trip with and without a limit and a grantor, removal, removal of an absent grant, listing by prefix, by covering path, by principal, and by grantor, paging to the end, existence of a principal and a namespace, and the three conditional-write scenarios.
- [ ] 2.2 Wire the contract to SQLite in `tests/unit/test_sqlite_metadata.py` and to PostgreSQL and MongoDB in `tests/integration/`; run it, it fails.
- [ ] 2.3 In `src/vfs/protocols/metadata.py`: give `set_permission` a condition (none, absent, or the id of the grant read), add `remove_permission` with the same condition, add `list_permissions` as a paged collection query, and add `principal_exists` and `namespace_exists`; every parameter by keyword.
- [ ] 2.4 Remove `has_any_admin` and the `bootstrap` claim type from the protocol, from both store families, and from `tests/protocol_only_stores.py`.
- [ ] 2.5 Implement task 2.3 in `src/vfs/stores/sql_metadata.py`: the conditional store and removal as one statement each, raising `ConflictError` when no row matches.
- [ ] 2.6 Implement task 2.3 in `src/vfs/stores/mongo_metadata.py`: the conditional store and removal as one `update_one` or `delete_one` filtered on the grant id, and an insert under the unique index for the absent condition.
- [ ] 2.7 Add the indexes that the prefix, covering-path, and grantor listings need on each backend; run task 2.2's contract on all three backends, it passes.
- [ ] 2.8 Update `tests/unit/test_protocol_surface.py` for the added and removed protocol members.

## 3. Grant decision (pure)

- [ ] 3.1 Write `tests/unit/test_grant_decision.py`, which fails first, with one case per scenario of access-control `GrantManagerLimit` and `RuleRemoval` that needs no store: within and outside the ceiling, the control right outside the ceiling, a conferred limit no wider, self-grant barred by default, self-grant with the limit unchanged and with no limit, self-grant that widens, a narrower deciding rule without the control right, replacement of a rule outside the ceiling, removal that widens beyond the ceiling, removal of a rule outside the ceiling, and removal of one's own rule.
- [ ] 3.2 Add `src/vfs/access/grants.py` with pure functions over rules: whether a rule is conferrable under a limit, the decision for a grant to another principal, the decision for a grant to oneself, and the decision for a removal, which computes the access that results from the principal's remaining rules; import nothing from `vfs.stores`; task 3.1 passes.
- [ ] 3.3 Reduce the operation types in `src/vfs/access/requirements.py` to `read`, `write`, `delete`, and `execute`; replace the `admin` requirement and its rules with a control-right requirement that keeps the trash refusal and its message; update `tests/unit/test_access_requirements.py`.

## 4. Engine and namespace view

- [ ] 4.1 Add a test to `tests/unit/test_session.py`, which fails first: starting from a `Session`, no public attribute of it, or of any object a public attribute returns, is the `VFS` or a metadata store.
- [ ] 4.2 Move the file operations, search, code execution, `require_permission`, and the access evaluator call from `VFS` in `src/vfs/vfs.py` into a private engine module; the `VFS` constructs and owns the engine; the suite passes unchanged.
- [ ] 4.3 Add a private namespace view that exposes the engine's principal operations with the namespace id fixed and exposes no operator call.
- [ ] 4.4 Make `Session` hold the namespace view and a principal id in place of the `VFS`; task 4.1 passes.
- [ ] 4.5 Give the view the page limit that `src/vfs/execution/fs_ops.py` reads through `session._vfs._page_limit`, and remove both reach-throughs.

## 5. Public objects

- [ ] 5.1 Write `tests/unit/test_public_objects.py`, which fails first, for access-control `HandleSeparation`, `NamespaceObjectScope`, and `PrincipalMustExist`, and session `PublicApiSurface`: the public calls of each object are exactly its list; a `Namespace` opens only a `Session` and an `AccessManager`; a `Session` opened in namespace A writes nothing in B; an unknown namespace id and an unknown principal id raise `NotFoundError`; a principal with no rule gets a `Session` and is denied; the five names are in `vfs.__all__`.
- [ ] 5.2 Add `Namespace` in `src/vfs/namespace.py` with `session(principal_id=...)` and `access_manager(principal_id=...)`, each checking that the principal exists, and add `VFS.namespace(namespace_id=...)`, which checks that the namespace exists.
- [ ] 5.3 Add `AccessManager` in `src/vfs/access_manager.py` with `grant`, `remove_rule`, `list_rules`, `list_access`, and `require_control`, each deciding through `src/vfs/access/grants.py` and the evaluator; `grant` and an operator rule refuse a grantee id that names no principal.
- [ ] 5.4 Write the conditional write loop for `grant` and `remove_rule`: read, decide, write on the condition that the rule read is still stored, and decide again on `ConflictError`, up to 5 attempts; write the audit event after the write succeeds.
- [ ] 5.5 Add `VFS.set_rule`, `VFS.remove_rule`, `VFS.list_rules`, and `VFS.list_access`, each with an optional actor label; the two writes carry no condition and record no grantor.
- [ ] 5.6 Remove `VFS.grant`, `VFS.bootstrap_admin`, and every public `VFS` method that takes a principal id, the four `iter_*` methods included; remove the `principal_id` parameter of `VFS.create_namespace`; rename `VFS.run_gc` to `VFS.gc`.
- [ ] 5.7 Refuse `operation="admin"` in `Session.require_permission`, and update `tests/unit/test_execute.py` and `tests/unit/test_permission_check.py` for the scenarios of execution `VfsExecutePermission` and access-control `PermissionCheck` as restated.
- [ ] 5.8 Export `Namespace` and `AccessManager` from `src/vfs/__init__.py`; task 5.1 passes.
- [ ] 5.9 Add `tests/unit/test_access_manager.py` with one test per store-backed scenario of `PermissionGranting`, `OperatorManagesRules`, `RuleGrantor`, `RuleRemoval`, `AccessReview` (the listing above the manager's prefix and the paged listing included), `RulesDecideEveryCall`, and `PermissionCheck`'s `ControlRightCheckMatchesGrant` and `TrashCheckMatchesRefusal`.
- [ ] 5.10 Add `tests/unit/test_grant_races.py` with `tests/armed_race_store.py`, one test per scenario of `RuleChangeDecidedOnCurrentRule`: a stronger rule stored between the check and the write, two managers granting at once, a self-grant against a narrowed limit, a removal of a changed rule, and attempts that run out; assert one audit event per successful call.
- [ ] 5.11 Run task 5.10's scenarios on PostgreSQL and MongoDB from `tests/integration/test_vfs_access_control.py`.
- [ ] 5.12 Add a sandbox test to `tests/unit/test_fs_ops.py` and `tests/unit/test_monty_mount.py`: code run by a `Session` whose principal is a grant manager changes no rule and creates no principal or namespace (`SandboxReachesOnlyFileOperations`).

## 6. Spans, metrics, and audit records

- [ ] 6.1 Change `tests/unit/test_span_coverage.py` first: every public method of `VFS`, `Namespace`, `Session`, and `AccessManager` except `initialize`, `close`, and the iterators has one span named `<object>.<method>`; it fails.
- [ ] 6.2 Give `traced` in `src/vfs/observability/tracing.py` the object name, name each span `<object>.<method>`, set `vfs.operation.name` to the span name, and decorate the methods of the four objects; task 6.1 passes.
- [ ] 6.3 Set the span attributes as `OTelSpansOnAllOperations` states: the namespace of the `Namespace` on every call beneath it, the principal on `Session` and `AccessManager` calls, the named id on `namespace.session` and `namespace.access_manager`, and no principal and no label on `VFS` calls.
- [ ] 6.4 Update `tests/unit/test_observability.py` and `tests/integration/test_observability_backends.py` for the new span names and metric labels, and add the scenarios `OpenSessionSpan`, `OperatorRuleSpanNamesNoPrincipal`, and `CreateNamespaceSpan` without a principal.
- [ ] 6.5 In `src/vfs/observability/audit.py`: attribute an event to a principal or to the operator; record the label or `__operator__` for namespace creation, operator rules, and GC runs; record a rule's principal, prefix, stored-or-removed, operations, and limit for a permission change; add the `session` and `access_manager` events for a successful opening.
- [ ] 6.6 Add audit tests for `SessionOpeningAudited` (the refused request writes none), `OperatorRuleAuditedUnderLabel` (a label equal to a principal id stays an operator event), `ManagerRuleRemovalAudited`, and `NamespaceCreationAudited`.

## 7. Call sites

- [ ] 7.1 Change the builders in `tests/vfs_world.py`, `tests/conftest.py`, and `tests/store_builders.py` to open a `Namespace` and a `Session`, and to set the first rules with `VFS.set_rule` in place of `bootstrap_admin`.
- [ ] 7.2 Move the unit tests to the new calls, one file per commit-sized step, running each file after its move; write the counting script's result (zero calls that pass `principal_id` to a `VFS`) into the last step.
- [ ] 7.3 Move the integration tests to the new calls; run `just test integration`.
- [ ] 7.4 Move `demo/backend/vfs_setup.py`, `demo/backend/app.py`, and `demo/backend/agent.py` to the new objects: the app holds a `Namespace` per request, and each agent tool holds a `Session`; start the demo and run one chat turn that reads and writes a file.
- [ ] 7.5 Move the four notebooks in `notebooks/` to the new calls and run each one.
- [ ] 7.6 Update `tests/unit/test_consumer_samples.py` and `tests/unit/test_contract_coverage.py` for the new public surface.

## 8. Documentation

- [ ] 8.1 Rewrite the docstrings of `VFS`, `Namespace`, `Session`, and `AccessManager` for the reader of the generated reference: what each object is for, how to obtain it, and which object carries a call that moved.
- [ ] 8.2 Update `README.md` for the four objects, the grant model with one worked example of a limited manager, and the statement that the integrator verifies credentials.
- [ ] 8.3 Update `user_guide/telemetry.qmd` for an operator who reads traces and metrics: the span names (`<object>.<method>`, with `vfs.gc` for the method `gc`), the `vfs.operation.name` label as the full span name, the spans of the opening calls and of the rule calls, which spans carry `vfs.principal_id`, the refusals that name `grant` and `bootstrap_admin`, and the section on failed `vfs.read` spans, which become `session.read`.
- [ ] 8.4 Mark the commits that remove or rename public calls and span names as breaking (`feat!:` with a `BREAKING CHANGE:` footer that names the replacement), because `uv-ship` builds the changelog from commit messages.

## 9. Before sync

- [ ] 9.1 Reword the baseline requirements listed in `design.md` decision `BaselineWordingPassAtSync` on the baseline as it stands, and list each as a clarification in the sync commit body.
- [ ] 9.2 Run `check_modified_completeness.py` and the spec-drift check against the proposal commit.
- [ ] 9.3 Run the code review of the whole change and resolve its findings.
- [ ] 9.4 Present the five edits to `2026-10-02-operation-journal` (proposal, `Edits required in operation-journal`) to the user, one question each, and apply the approved ones before that change starts.

## 10. Formal verification (optional)

Start this group only after every task above is done and the code review of task 9.3 passes.
It is not required for sync, and it replaces no test above.

- [ ] 10.1 With the `formal-verification` skill, write a model of rules, manager limits, grants to another principal, grants to oneself, removals, operator calls, and two concurrent writers with the conditional rule write.
- [ ] 10.2 Check two invariants for every sequence up to a stated bound: no principal widens its own limit, and no grant gives a limit wider than its grantor's (access-control `GrantManagerLimit`, `RuleRemoval`, `RuleChangeDecidedOnCurrentRule`).
- [ ] 10.3 Check that the model does not pass vacuously: remove the conditional write from the model and confirm that the checker finds the self-grant that restores a narrowed limit.
- [ ] 10.4 Report each counterexample to the user as a finding against the requirement it breaks; change no spec text without approval.
