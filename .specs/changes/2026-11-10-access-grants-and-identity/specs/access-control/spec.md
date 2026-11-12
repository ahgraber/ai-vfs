# Delta for access-control

## ADDED Requirements

### Requirement: HandleSeparation

The system SHALL give each kind of caller its own public object, and each object SHALL carry only its own calls:

- The **`VFS`** is the deployment: it is constructed from the configuration, and it contains the namespaces.
  It carries the calls that act on the deployment or on a whole namespace and name no principal: store lifecycle (`initialize`, `close`), `create_namespace`, `create_principal`, `resolve_name`, `gc`, `reindex`, `repair_blob_registry`, index-profile maintenance, setting and removing rules as the operator (`set_rule`, `remove_rule`; `OperatorManagesRules`), reviewing access (`list_rules`, `list_access`; `AccessReview`), and opening a `Namespace` (`namespace`).
- A **`Namespace`** is one namespace of the deployment.
  It carries one kind of call: opening a `Session` (`session`) or an `AccessManager` (`access_manager`) for a principal (`NamespaceObjectScope`).
- A **`Session`** carries the file operations, search, and code execution of one principal in one namespace.
- An **`AccessManager`** carries the grant management of one principal in one namespace: granting (`grant`; `PermissionGranting`), removing a rule (`remove_rule`; `RuleRemoval`), reviewing access (`list_rules`, `list_access`; `AccessReview`), and the check for the control right (`require_control`; `PermissionCheck`).

In this capability, "the operator" is the code that holds the `VFS`.
A `Namespace` SHALL be obtained only from the `VFS`, and a `Session` and an `AccessManager` only from a `Namespace`.
A `Session` SHALL NOT expose a call that sets, removes, or lists rules, and SHALL NOT expose an operator call.
The public calls and attributes of a `Namespace`, a `Session`, and an `AccessManager` SHALL NOT give access to the `VFS` or to the metadata store.
Code that runs inside a sandbox (execution) SHALL reach only the file operations of the `Session` that runs it.
No public call SHALL act as a principal except a call on a `Session` or an `AccessManager` that a `Namespace` opened for that principal.
The library SHALL hold no ambient principal: a call acts as the principal of the object it is made on, and as no other.

Serves: identity-enters-at-one-point, request-code-holds-least-power

#### Scenario: SessionCannotChangeAccess

- **GIVEN** a principal whose rule on `/` gives the control right with a ceiling of every operation, and a `Session` opened for it
- **WHEN** the public calls of the `Session` are examined and each is tried
- **THEN** none sets, removes, or lists a rule, and no rule in the namespace changes

#### Scenario: NamespaceOnlyOpens

- **GIVEN** a `Namespace` opened for namespace N
- **WHEN** its public calls are examined
- **THEN** each one opens a `Session` or an `AccessManager`, and none creates a principal or a namespace, sets a rule, or runs maintenance

#### Scenario: FileOperationNeedsSession

- **GIVEN** the `VFS` and a principal with read on `/`
- **WHEN** the public calls of the `VFS` are examined
- **THEN** none reads, writes, lists, searches, or runs code as that principal; those calls exist on the principal's `Session`

#### Scenario: SandboxReachesOnlyFileOperations

- **GIVEN** a principal whose rule on `/` gives the control right, and code that the principal's `Session` runs in a sandbox
- **WHEN** the code uses every file and shell facility the sandbox offers
- **THEN** no rule changes, and no principal or namespace is created

### Requirement: NamespaceObjectScope

A `Namespace` SHALL belong to the one namespace it was opened for.
Every `Session` and `AccessManager` it opens SHALL act in that namespace only, and no call on the `Namespace` or on an object it opened SHALL read or change another namespace.
Opening a `Namespace` for a namespace id that names no namespace SHALL raise `NotFoundError`.
Opening a `Session` or an `AccessManager` SHALL take a principal id and SHALL take no credential: verifying who the caller is belongs to the code that calls the `Namespace`.

Serves: request-code-holds-least-power, identity-enters-at-one-point

#### Scenario: OpenedSessionStaysInNamespace

- **GIVEN** namespaces A and B, a principal with read and write on `/` in both, and a `Namespace` opened for A
- **WHEN** the `Namespace` opens a `Session` for the principal and the `Session` writes `/a.md`
- **THEN** `/a.md` exists in A and not in B, and no call on the `Namespace` or the `Session` names B

#### Scenario: UnknownNamespaceRefused

- **GIVEN** a namespace id that names no namespace
- **WHEN** the operator opens a `Namespace` for it
- **THEN** `NotFoundError` is raised

### Requirement: PrincipalMustExist

Opening a `Session` or an `AccessManager` for a principal id that names no principal SHALL raise `NotFoundError` and SHALL open nothing.
A grant, and a rule the operator sets, that names a grantee id that names no principal SHALL raise `NotFoundError` and SHALL store nothing.
Opening a `Session` or an `AccessManager` for a principal that exists and holds no rule in the namespace SHALL succeed; `DefaultDeny` then decides each of its calls.

Serves: identity-enters-at-one-point

#### Scenario: UnknownPrincipalRefusedAtOpen

- **GIVEN** a `Namespace` opened for namespace N and the id `"system"`, which names no principal
- **WHEN** the `Namespace` is asked for a `Session`, and then for an `AccessManager`, for `"system"`
- **THEN** both requests raise `NotFoundError`

#### Scenario: UnknownGranteeRefused

- **GIVEN** a grant manager on `/`, and an id that names no principal
- **WHEN** the manager grants read on `/docs/` to that id, and the operator sets the same rule
- **THEN** both raise `NotFoundError`, and no rule is stored

#### Scenario: PrincipalWithoutRulesIsIssuedAndDenied

- **GIVEN** a principal with no rule in namespace N
- **WHEN** the `Namespace` opened for N opens a `Session` for it and the `Session` reads `/a.md`
- **THEN** the `Session` is opened, and the read raises `PermissionDeniedError`

### Requirement: RulesDecideEveryCall

Every call on a `Session` or an `AccessManager` SHALL be decided by the rules stored when the call is made.
Neither SHALL keep a decision from an earlier call or from the time it was opened, so a rule that is set, changed, or removed SHALL apply to the next call on every `Session` and `AccessManager` already opened for its principal.

Serves: review-and-revoke-access

#### Scenario: RemovedRuleStopsLiveSession

- **GIVEN** a principal with read on `/docs/`, and a `Session` for it that has read `/docs/a.md`
- **WHEN** the principal's rule on `/docs/` is removed and the same `Session` reads `/docs/a.md` again
- **THEN** the second read raises `PermissionDeniedError`

#### Scenario: NewRuleReachesLiveSession

- **GIVEN** a principal with no rule, and a `Session` for it whose read of `/docs/a.md` was refused
- **WHEN** the operator sets read on `/docs/` for the principal and the same `Session` reads `/docs/a.md` again
- **THEN** the second read returns the content

### Requirement: GrantManagerLimit

A rule SHALL hold the file operations its principal may perform (`OperationGranularity`) and MAY hold a manager limit.
A manager limit SHALL consist of the control right on the rule's path prefix, a ceiling, and a self-grant setting.
The ceiling SHALL be the set of operation types that the manager may put in a rule, and it MAY also include the control right.
The self-grant setting SHALL state whether the manager may be the grantee of its own grant; a limit that does not state it SHALL bar self-grant.
A principal whose deciding rule for a path prefix holds the control right is a grant manager on that prefix.
The deciding rule (`PathPrefixPermissions`) SHALL alone decide what its principal may grant on a prefix: a wider rule SHALL NOT add to it.

What a manager may confer is a rule whose operations are all in the manager's ceiling and whose limit, if any, is no wider than the manager's own.
A limit is no wider than the manager's own when the manager's ceiling includes the control right, the limit's ceiling holds nothing that the manager's ceiling lacks, and the limit allows self-grant only if the manager's does.

A grant to another principal SHALL be allowed only when all of the following hold; otherwise it SHALL raise `PermissionDeniedError` and store nothing:

- the grantor is a grant manager on the target prefix;
- the new rule is one the grantor may confer;
- when the grant replaces a stored rule of the grantee on that prefix, the stored rule is also one the grantor may confer.

A grant whose grantee is the grantor SHALL be allowed only when all of the following hold; otherwise it SHALL raise `PermissionDeniedError` and store nothing:

- the grantor is a grant manager on the target prefix;
- the grantor's limit allows self-grant;
- every operation of the new rule is in the grantor's ceiling;
- the new rule holds the grantor's limit unchanged, or no limit.

It follows that no principal can widen its own limit, and that no grant gives a limit wider than its grantor's.
The bar on self-grant guards against one principal acting alone; it SHALL NOT be read as a guarantee against two principals that cooperate.
The operator is not bound by this requirement (`OperatorManagesRules`).

Serves: bounded-grant-delegation

#### Scenario: GrantWithinCeiling

- **GIVEN** manager Bob, whose rule on `/team/` holds no operations, the control right, and a ceiling of `read` and `write`
- **WHEN** Bob grants Carol `read` on `/team/docs/`
- **THEN** the rule is stored, and Carol can read under `/team/docs/`

#### Scenario: OperationOutsideCeilingRefused

- **GIVEN** manager Bob as above
- **WHEN** Bob grants Carol `read` and `delete` on `/team/docs/`
- **THEN** `PermissionDeniedError` is raised, and Carol holds no rule

#### Scenario: ControlRightOutsideCeilingRefused

- **GIVEN** manager Bob as above, whose ceiling does not include the control right
- **WHEN** Bob grants Carol a rule on `/team/docs/` that holds the control right with a ceiling of `read`
- **THEN** `PermissionDeniedError` is raised, and Carol holds no rule

#### Scenario: ConferredLimitNoWider

- **GIVEN** manager Erin, whose rule on `/team/` holds the control right, a ceiling of `read`, `write`, and the control right, and no self-grant
- **WHEN** Erin grants Frank the control right on `/team/x/` with a ceiling of `read`, then with a ceiling of `read` and `delete`, then with a ceiling of `read` and self-grant allowed
- **THEN** the first grant is stored, and the second and third raise `PermissionDeniedError`

#### Scenario: SelfGrantBarredByDefault

- **GIVEN** manager Bob as above, whose limit does not state the self-grant setting
- **WHEN** Bob grants himself `read` on `/team/docs/`
- **THEN** `PermissionDeniedError` is raised, and Bob cannot read under `/team/`

#### Scenario: SelfGrantAllowedWithinCeiling

- **GIVEN** manager Dana, whose rule on `/team/` holds no operations, the control right, a ceiling of `read`, and self-grant allowed
- **WHEN** Dana grants herself `read` on `/team/` with her limit unchanged, then `read` and `write` on `/team/`, then `read` on `/team/docs/` with no limit
- **THEN** the first grant is stored and Dana can read under `/team/`, the second raises `PermissionDeniedError`, and the third is stored, after which Dana is not a grant manager on `/team/docs/`

#### Scenario: SelfGrantCannotWidenLimit

- **GIVEN** manager Dana as above
- **WHEN** Dana grants herself a rule on `/team/` whose ceiling is `read` and `write`
- **THEN** `PermissionDeniedError` is raised, and her ceiling is still `read`

#### Scenario: NarrowerRuleWithoutControlRightDecides

- **GIVEN** a principal whose rule on `/team/` holds the control right with a ceiling of every operation, and whose rule on `/team/hr/` holds `read` and no limit
- **WHEN** the principal grants Carol `read` on `/team/hr/files/`
- **THEN** `PermissionDeniedError` is raised, because the rule on `/team/hr/` decides alone

#### Scenario: ReplacingRuleOutsideCeilingRefused

- **GIVEN** manager Bob as above, and Carol, whose rule on `/team/docs/` holds `read` and `delete` and was set by the operator
- **WHEN** Bob grants Carol `read` on `/team/docs/`
- **THEN** `PermissionDeniedError` is raised, and Carol's rule is unchanged

### Requirement: OperatorManagesRules

The operator SHALL be able to set and to remove any rule in any namespace, including a rule's manager limit, without holding a rule itself.
`GrantManagerLimit` and the limits of `RuleRemoval` SHALL NOT apply to the operator.
The refusals of `PermissionGranting` that depend on the path prefix and on the operation names SHALL apply to a rule the operator sets, as they apply to a grant.
A rule the operator sets SHALL record no grantor (`RuleGrantor`).
The first grant manager of a namespace SHALL be a rule the operator sets.
A namespace that holds no grant manager SHALL gain one by one operator call, whatever rules it holds.
No call other than the operator's SHALL store or remove a rule without the checks of `GrantManagerLimit` and `RuleRemoval`.

Serves: operator-manages-rules

#### Scenario: OperatorSetsFirstManager

- **GIVEN** a new namespace with no rules, and a principal P
- **WHEN** the operator sets a rule for P on `/` that holds the control right and a ceiling of `read` and `write`
- **THEN** P can grant `read` on `/docs/` to another principal through its `AccessManager`

#### Scenario: OperatorNotBoundByManagerLimit

- **GIVEN** a namespace whose only manager has a ceiling of `read`
- **WHEN** the operator sets a rule for principal Q on `/` that holds `read`, `write`, `delete`, and `execute`
- **THEN** the rule is stored

#### Scenario: OperatorRuleRefusedInTrash

- **GIVEN** the operator
- **WHEN** it sets a rule on `/.trash/<id>/plan.md`, and a rule on `/docs/` that names the operation `erase`
- **THEN** both raise `ValueError` before any storage access, and no rule is stored

#### Scenario: NamespaceWithoutManagerRepaired

- **GIVEN** a namespace whose only manager's rule was replaced by a rule without the control right
- **WHEN** the operator sets a rule that holds the control right for a principal on `/`
- **THEN** that principal is a grant manager on `/`

### Requirement: RuleGrantor

Every rule SHALL record its grantor: the principal whose grant stored the rule, or no grantor when the operator set it.
A grant or an operator call that replaces a rule SHALL replace its grantor with that of the new rule.
Every listing of rules (`AccessReview`) SHALL show each rule's grantor, so that a caller can tell a rule the operator set from a rule a manager granted, and can find the rules one manager granted.
A name that the integrator supplies for an operator act (observability) SHALL NOT be stored on the rule.

Serves: review-and-revoke-access, operator-manages-rules

#### Scenario: ManagerGrantRecordsGrantor

- **GIVEN** manager Bob on `/team/`
- **WHEN** Bob grants Carol `read` on `/team/docs/` and the rule is listed
- **THEN** its grantor is Bob

#### Scenario: OperatorRuleHasNoGrantor

- **GIVEN** the operator, with or without a name supplied for the act
- **WHEN** it sets a rule for Carol on `/team/docs/` and the rule is listed
- **THEN** the rule has no grantor

#### Scenario: ReplacementChangesGrantor

- **GIVEN** a rule for Carol on `/team/docs/` that Bob granted
- **WHEN** the operator sets a rule for Carol on `/team/docs/`
- **THEN** one rule for Carol on `/team/docs/` is stored, and it has no grantor

### Requirement: RuleRemoval

A grant manager SHALL be able to remove a rule through its `AccessManager`.
A removal SHALL be allowed only when the manager is a grant manager on the rule's prefix, the stored rule is one the manager may confer, and the access that the rule's principal holds on that prefix after the removal is also one the manager may confer, all under `GrantManagerLimit` and the rules as they stand before the removal.
A manager SHALL NOT remove a rule of its own, because the rule that would decide afterward can hold a wider limit; it changes its own access by a grant to itself.
A refused removal SHALL raise `PermissionDeniedError` and change nothing.
Removing a rule that is not stored SHALL raise `NotFoundError`.
After a removal, the principal's access on the prefix SHALL be decided by its remaining rules: the longest that still matches, or `DefaultDeny` when none does.
A removal SHALL remove one rule only: it SHALL NOT remove or change a rule that the removed rule's principal granted.

Serves: review-and-revoke-access, bounded-grant-delegation

#### Scenario: ManagerRemovesRule

- **GIVEN** manager Bob on `/team/` with a ceiling of `read` and `write`, and Carol, whose only rule holds `read` on `/team/docs/`
- **WHEN** Bob removes Carol's rule on `/team/docs/`
- **THEN** the rule is gone, and Carol's read of `/team/docs/a.md` raises `PermissionDeniedError`

#### Scenario: RemovalFallsBackToWiderRule

- **GIVEN** manager Bob as above, and Carol with `read` on `/team/` and a rule with no operations on `/team/docs/`
- **WHEN** Bob removes Carol's rule on `/team/docs/`
- **THEN** the rule is gone, and Carol can read under `/team/docs/` by her rule on `/team/`

#### Scenario: RemovalThatWidensBeyondCeilingRefused

- **GIVEN** manager Bob with a ceiling of `read`, and Carol with `read` and `write` on `/team/` and a rule with `read` on `/team/docs/`
- **WHEN** Bob removes Carol's rule on `/team/docs/`
- **THEN** `PermissionDeniedError` is raised and the rule is unchanged, because the removal would give Carol `write` on `/team/docs/`

#### Scenario: RemovalOfRuleOutsideCeilingRefused

- **GIVEN** manager Bob with a ceiling of `read`, and Dana, whose rule on `/team/x/` holds the control right
- **WHEN** Bob removes Dana's rule on `/team/x/`
- **THEN** `PermissionDeniedError` is raised and the rule is unchanged

#### Scenario: ManagerCannotRemoveOwnRule

- **GIVEN** Dana, whose rule on `/` holds the control right with a ceiling of every operation and self-grant allowed, and whose rule on `/team/` holds the control right with a ceiling of `read`
- **WHEN** Dana removes her own rule on `/team/`
- **THEN** `PermissionDeniedError` is raised and the rule is unchanged, so her ceiling on `/team/` is still `read`

#### Scenario: RemoveAbsentRule

- **GIVEN** manager Bob on `/team/`, and Carol with no rule on `/team/docs/`
- **WHEN** Bob removes a rule for Carol on `/team/docs/`
- **THEN** `NotFoundError` is raised

#### Scenario: RemovalDoesNotCascade

- **GIVEN** manager Frank on `/team/x/`, who granted Carol `read` on `/team/x/docs/`
- **WHEN** the operator removes Frank's rule on `/team/x/`
- **THEN** Frank is no longer a grant manager, and Carol's rule is still stored with Frank as its grantor

### Requirement: RuleChangeDecidedOnCurrentRule

A manager's grant and a manager's removal SHALL be applied only to the stored rule that their checks read: the rule that a grant replaces, or the absence of one, and the rule that a removal removes.
When another writer stored, changed, or removed that rule after the checks read it, the call SHALL NOT apply its decision; it SHALL run its checks again on the rule now stored, without caller action, within a bounded number of attempts.
The call SHALL then store or remove the rule, or raise the error that its checks raise, or raise `ConflictError` when the attempts run out.
A call that succeeds after it decided again SHALL have the effect of one successful call and SHALL record exactly one audit event.
It follows that a manager's grant never replaces, and a manager's removal never removes, a rule that the manager's checks did not pass, and that a grant to oneself never restores a limit that another writer narrowed.
A rule the operator sets or removes carries no such condition: the last operator call decides.

Serves: bounded-grant-delegation, review-and-revoke-access

#### Scenario: StrongerRuleNotOverwritten

- **GIVEN** manager Bob on `/team/` with a ceiling of `read`, and Carol with `read` on `/team/docs/`
- **WHEN** Bob grants Carol `read` on `/team/docs/`, and the operator sets Carol's rule on `/team/docs/` to `read` and `delete` after Bob's checks read her rule and before Bob's grant is stored
- **THEN** Bob's grant raises `PermissionDeniedError`, and Carol's rule holds `read` and `delete` with no grantor

#### Scenario: GrantDecidedAgainAndStored

- **GIVEN** managers Bob and Erin on `/team/`, each with a ceiling of `read` and `write`, and Carol with no rule on `/team/docs/`
- **WHEN** Bob grants Carol `read` and Erin grants Carol `write` on `/team/docs/` at the same time
- **THEN** both grants succeed, Carol holds one rule on `/team/docs/`, which is the rule of the grant that was stored last, and two audit events are recorded

#### Scenario: SelfGrantDoesNotRestoreNarrowedLimit

- **GIVEN** manager Dana, whose rule on `/team/` holds the control right, a ceiling of `read` and `write`, and self-grant allowed
- **WHEN** Dana grants herself `read` on `/team/` with her limit unchanged, and the operator narrows her ceiling on `/team/` to `read` after Dana's checks read her rule and before her grant is stored
- **THEN** Dana's rule on `/team/` holds a ceiling of `read` when both calls have ended

#### Scenario: RemovalOfChangedRuleDecidedAgain

- **GIVEN** manager Bob on `/team/` with a ceiling of `read`, and Carol with `read` on `/team/docs/`
- **WHEN** Bob removes Carol's rule on `/team/docs/`, and the operator sets that rule to hold the control right after Bob's checks read it and before the removal is applied
- **THEN** Bob's removal raises `PermissionDeniedError`, and the operator's rule is still stored

#### Scenario: AttemptsRunOut

- **GIVEN** manager Bob on `/team/`, and a rule of Carol on `/team/docs/` that another writer replaces after every read Bob's grant makes
- **WHEN** Bob grants Carol `read` on `/team/docs/`
- **THEN** `ConflictError` is raised after a bounded number of attempts, and Bob's grant is not stored

### Requirement: AccessReview

A grant manager SHALL be able to list, through its `AccessManager`, the rules of its namespace whose path prefix lies at or under a prefix on which it is a grant manager.
The operator SHALL be able to list the rules of any namespace.
Each listed rule SHALL show its principal, path prefix, operations, manager limit, and grantor.
A listing SHALL accept selection by path prefix, by principal, and by grantor.
A manager's listing SHALL NOT include a rule whose path prefix lies outside every prefix on which it is a grant manager.
A review answers two separate questions.
The listing of rules above answers which access a manager can manage and which rules it granted.
The listing for one path answers who has access to that path.
For one path, the operator SHALL be able to list each principal whose deciding rule for that path holds at least one operation or a manager limit, with that deciding rule.
A manager on a prefix that covers the path SHALL be able to list each principal whose deciding rule for that path holds at least one operation, and each principal whose deciding rule lies at or under a prefix the manager manages and holds a manager limit.
For a deciding rule that lies at or under a prefix the manager manages, the manager's listing SHALL show the rule.
For a deciding rule that lies above every prefix the manager manages, the manager's listing SHALL show the principal and the operations it holds on the path, and SHALL NOT show the rule's path prefix, manager limit, or grantor.
A listing SHALL be paged as file-operations `CollectionPaging` states.

Serves: review-and-revoke-access

#### Scenario: ManagerListsRulesUnderItsPrefix

- **GIVEN** manager Bob on `/team/` only, and rules for other principals on `/team/docs/`, `/team/`, and `/finance/`
- **WHEN** Bob lists rules
- **THEN** the listing holds the rules on `/team/` and `/team/docs/`, each with its principal, operations, limit, and grantor, and does not hold the rule on `/finance/`

#### Scenario: ReviewFindsOneManagersGrants

- **GIVEN** rules on `/team/x/a/` and `/team/x/b/` that Frank granted, and a rule on `/team/x/c/` that the operator set
- **WHEN** the operator lists the rules of the namespace with grantor Frank
- **THEN** the listing holds the rules on `/team/x/a/` and `/team/x/b/` only

#### Scenario: WhoCanReachPath

- **GIVEN** Carol with `read` on `/`, Dan with `read` and `write` on `/team/docs/`, Eve with a rule with no operations on `/team/`, and Fay with no rule
- **WHEN** the operator lists who can reach `/team/docs/a.md`
- **THEN** the listing holds Carol with her rule on `/` and Dan with his rule on `/team/docs/`, and holds neither Eve nor Fay

#### Scenario: ManagerSeesAccessFromAboveWithoutTheRule

- **GIVEN** manager Bob on `/team/` only, Dan with `read` and `write` on `/team/docs/` granted by Bob, Carol with `read` on `/` set by the operator, and Gus, whose rule on `/` holds no operations and a manager limit
- **WHEN** Bob lists who can reach `/team/docs/a.md`, and the operator lists the same
- **THEN** Bob's listing holds Dan with his rule on `/team/docs/`, and Carol with `read` and with no path prefix, manager limit, or grantor, and does not hold Gus; the operator's listing holds Dan, Carol, and Gus, each with the deciding rule

#### Scenario: ReviewListingPaged

- **GIVEN** 250 rules under `/team/` and a page bound of 100
- **WHEN** a manager on `/team/` pages the listing to its end
- **THEN** each rule appears once across three pages

## MODIFIED Requirements

### Requirement: PathPrefixPermissions

> Previously: the canonical-prefix sentence named `set_permission` and `grant` as the two ways a rule is stored.

The system SHALL evaluate permissions by matching the requested path against permission entries' `path_prefix` fields using **segment-boundary precision**, with most-specific-prefix-first (longest prefix) ordering.

A prefix P matches path X if and only if:

- `X == P` (exact match — covers single-file grants), or
- `X` starts with `P + "/"` when P does not end with `"/"`, or
- `X` starts with `P` when P already ends with `"/"`.

This ensures that a grant on `/work` covers `/work` and `/work/file.txt` but does **not** cover `/workspace/file.txt`.

The system SHALL validate that the `path_prefix` of any rule, whether a manager grants it, the operator sets it, or it is written to the metadata store, is canonical (absolute and normpath-equal after stripping at most one trailing `"/"`), raising `ValueError` otherwise.

Serves: bounded-grant-delegation, operator-manages-rules

#### Scenario: MostSpecificPrefixWins

- **GIVEN** principal has read-only on "/" and read-write on "/workspace/"
- **WHEN** the principal writes to "/workspace/file.txt"
- **THEN** the write is allowed (the /workspace/ rule is more specific)

#### Scenario: BroadRuleApplies

- **GIVEN** principal has read-only on "/" and read-write on "/workspace/"
- **WHEN** the principal writes to "/config.yaml"
- **THEN** the write is denied (only the broad "/" rule matches, which is read-only)

#### Scenario: SegmentBoundaryNotBypassed

- **GIVEN** principal has read-write on "/work"
- **WHEN** the principal attempts to read "/workspace/file.txt"
- **THEN** the read is denied (the "/work" grant does not cover "/workspace/")

#### Scenario: ExactGrantCoversFile

- **GIVEN** principal has read-write on "/work"
- **WHEN** the principal reads "/work"
- **THEN** the read is allowed (exact match on the grant path)

#### Scenario: DirectoryGrantCoversChildren

- **GIVEN** principal has read-write on "/work/"
- **WHEN** the principal reads "/work/file.txt"
- **THEN** the read is allowed (path falls under the /work/ subtree)

### Requirement: OperationGranularity

> Previously: `admin` was a fifth operation type that gave permission management on its subtree, and the requirement named `vfs.execute` as the place the `execute` permission is enforced.

The system SHALL support the following operation types: read, write, delete, and execute.
The right to manage grants on a subtree is the control right; it is part of a rule's manager limit (`GrantManagerLimit`) and SHALL NOT be an operation type.
The system SHALL enforce the `execute` permission when a principal runs code.
A principal that does not have `execute` permission on the run's `cwd` SHALL cause the run to raise `PermissionDeniedError` before the provider is resolved and before any code runs or any file is touched, consistent with every other operation.

Serves: bounded-grant-delegation

#### Scenario: ReadOnlyPrincipal

- **GIVEN** a principal with only {read} operations
- **WHEN** the principal attempts a write
- **THEN** a PermissionDeniedError is raised

#### Scenario: ExecutePermissionEnforced

- **GIVEN** a principal with `{read, write}` but not `{execute}` on `/workspace/`
- **WHEN** the principal's `Session` runs code with provider `"monty"` and `cwd="/workspace/"`
- **THEN** `PermissionDeniedError` is raised, no code runs, and no file is touched

#### Scenario: ExecutePermissionStorable

- **GIVEN** a grant manager grants {execute} on /workspace/ to a principal
- **WHEN** the permission is persisted and queried
- **THEN** the {execute} operation is present in the stored operations set

#### Scenario: ControlRightIsNotAnOperation

- **GIVEN** a grant manager on `/` whose ceiling includes the control right
- **WHEN** it grants a rule on `/workspace/` whose operations name `admin`
- **THEN** `ValueError` naming `admin` is raised, and no rule is stored

### Requirement: PermissionGranting

> Previously: any principal with `admin` on a prefix could grant any operation on it to any principal, and a one-time bootstrap call, which checked no caller, created the first admin of a namespace.

The system SHALL allow a grant manager to grant or change a rule for a principal on a path prefix on which it is a grant manager, within its limit (`GrantManagerLimit`), through its `AccessManager`.
The system SHALL deny a grant by a principal that is not a grant manager on the target prefix, with `PermissionDeniedError`.
The system SHALL refuse a grant that names an operation outside the operation types (`OperationGranularity`) with `ValueError`, before the control-right check and before any storage access; the message SHALL name each unknown operation.
The system SHALL refuse a grant whose path prefix lies in the trash prefix (file-operations `TrashPrefix`) with `ValueError`, before the control-right check and before any storage access, because a trash entry keeps the access of the path it held before displacement (`InvisiblePruning`).
The message SHALL tell the caller to restore the file by moving it out of the trash and to grant access on the path it was restored to; for a prefix that names a trash entry it SHALL name the entry's file name, and it SHALL name no other path.
A path prefix that only resembles the trash prefix (`/.trashy/`, `/x/.trash/`) SHALL be granted as usual.
A refused grant SHALL store nothing.
The system SHALL provide no call that gives a principal the control right without a check of the caller, other than the operator's (`OperatorManagesRules`).

Serves: bounded-grant-delegation, operator-manages-rules

<!-- modified-removes: BootstrapInitialAdmin, ConcurrentBootstrapOneWins -->

#### Scenario: GrantPermission

- **GIVEN** a grant manager on / whose ceiling holds read and write
- **WHEN** that principal grants read+write on /workspace/ to another principal
- **THEN** the other principal can read and write under /workspace/

#### Scenario: NonAdminCannotGrant

- **GIVEN** a principal with read+write on /workspace/ whose rule holds no control right
- **WHEN** that principal attempts to grant any operation on /workspace/ to another principal
- **THEN** a PermissionDeniedError is raised and the stored rules are unchanged

#### Scenario: TrashGrantRefused

- **GIVEN** any principal, grant manager or not
- **WHEN** it grants any operation on `/.trash`, `/.trash/`, `/.trash/<id>/`, or `/.trash/<id>/plan.md`
- **THEN** `ValueError` is raised before any storage access, no permission is stored, and for `/.trash/<id>/plan.md` the message reads "plan.md is in the trash.
  Restore it by moving it out of the trash, then grant access on the path you restored it to."

#### Scenario: GrantBesideTrashAccepted

- **GIVEN** a grant manager on / whose ceiling holds read
- **WHEN** it grants read on `/.trashy/` to another principal
- **THEN** the grant is stored

#### Scenario: UnknownOperationRefused

- **GIVEN** a grant manager on / whose ceiling holds every operation
- **WHEN** it grants operations `read` and `erase` on `/workspace/` to another principal
- **THEN** `ValueError` naming `erase` is raised, and no permission is stored

### Requirement: HumanFriendlyNames

> Previously: the requirement placed `resolve_name` on "the VFS API" without saying which caller may use it.

The system SHALL maintain a names table mapping entity identifiers (UUID4 or ULID, depending on the entity type's privacy classification) to human-friendly display names for namespaces, principals, and other entities.
The `VFS` SHALL expose a `resolve_name` helper that returns the underlying identifier (or `None`) for a given entity type and display name.
A `Namespace`, a `Session`, and an `AccessManager` SHALL NOT resolve names, so a principal cannot learn which namespaces and principals exist.
Callers are responsible for translating display names to identifiers at their own boundary before invoking other operations.
The names table stores identifiers as opaque text regardless of format.

> **Note:** File operations (`stat`, `read`, `write`, etc.) accept raw identifiers only.
> Auto-resolution of display names at the operation boundary is not implemented; the lookup-helper pattern is the explicit, predictable primitive.
> A higher-level service surface (Phase 3 RPC/MCP layer) may add request-time name resolution above this API.

Serves: request-code-holds-least-power

#### Scenario: ResolveNameToULID

- **GIVEN** a namespace with ULID `"01JQX..."` and `display_name="my-workspace"`
- **WHEN** a name lookup for `"my-workspace"` is performed
- **THEN** the ULID `"01JQX..."` is returned

#### Scenario: ResolveNameToUUID4

- **GIVEN** a principal with UUID4 `"550e8400-..."` and `display_name="agent-bob"`
- **WHEN** a name lookup for `"agent-bob"` is performed
- **THEN** the UUID4 `"550e8400-..."` is returned

#### Scenario: SessionCannotResolveNames

- **GIVEN** a `Session` and an `AccessManager` for a principal
- **WHEN** their public calls are examined
- **THEN** none returns the identifier of a namespace or a principal for a display name

### Requirement: PermissionCheck

> Previously: `VFS.require_permission` took a namespace and a principal and checked five operation types, of which `admin` answered as `grant` would.

`Session.require_permission` SHALL return `None` when the principal of the `Session` may perform `operation` on `path`.
Otherwise it SHALL raise the error that an operation of that type raises for that principal and path: `PermissionDeniedError`, or `NotFoundError` for a trash path that the principal may not use or that no file holds (`InvisiblePruning`).
For a path in the trash prefix, `operation="write"` SHALL raise the `ValueError` that writing into the trash raises, and `operation="execute"` SHALL raise the `ValueError` that running code there raises (file-operations `TrashPrefix`), each with the same message.
These two refusals depend only on the path and SHALL be raised before any storage access.
A `read` or `delete` check on a path below the trash root depends on the stored entries.
The `read` check for a directory below the trash root, as for `cd` into it (session `CdOperation`), passes exactly when the directory holds an entry the principal may read.
For every principal and path, its decision SHALL equal the permission decision of an operation that addresses that single path with that operation type (for example `stat`, `read`, `versions`, `write`, `rollback`, `delete`, and `cd`).
An operation that decides several operation types on one path, such as a rollback to a tombstone version, which needs `write` and `delete` (versioning `RollbackCreatesNewVersion`), SHALL agree with the check of each of those types; the check of one type makes no claim about the others.
It makes no claim about operations that decide over a set of paths: a directory move checks the whole subtree, and a listing hides what the principal may not read instead of raising.
`operation` SHALL be one of the operation types of `OperationGranularity`; any other value, `admin` included, SHALL be refused with `ValueError` before any storage access.
`path` SHALL be canonical (file-operations `AbsolutePathsOnly`).
Each call SHALL be one VFS operation (observability `OTelSpansOnAllOperations`).

An `AccessManager` SHALL provide the check for the control right on a path prefix as `require_control`.
It SHALL return `None` when its principal is a grant manager on that prefix, and SHALL otherwise raise the error that a grant on that prefix by that principal raises (`PermissionGranting`): `PermissionDeniedError`, or, for a prefix in the trash prefix, the `ValueError` that granting there raises, with the same message and before any storage access.
It answers whether the principal may grant on the prefix at all; it makes no claim about a particular grant, which `GrantManagerLimit` decides from the rule being granted.

Serves: bounded-grant-delegation, identity-enters-at-one-point

#### Scenario: PermittedCheckReturns

- **GIVEN** a principal with read on `/workspace/`
- **WHEN** the principal's `Session` calls `require_permission("/workspace/", operation="read")`
- **THEN** it returns `None`

#### Scenario: CheckMatchesOperationDecision

- **GIVEN** a principal with read but not write on `/workspace/`
- **WHEN** `require_permission` is called for `/workspace/a.md` with `operation="write"`, and `write` is called for the same path
- **THEN** both raise `PermissionDeniedError`

#### Scenario: RollbackToTombstoneAgreesPerType

- **GIVEN** a file `/w/a.md` whose version 2 is a tombstone and whose version 3 has content, and a principal with write but not delete on `/w/`
- **WHEN** the principal calls `require_permission` for `/w/a.md` with `operation="write"` and with `operation="delete"`, and calls `rollback` for `/w/a.md` with `target_version=2`
- **THEN** the `write` check returns `None`, the `delete` check raises `PermissionDeniedError`, and the rollback raises `PermissionDeniedError` and leaves the file unchanged

#### Scenario: ExecuteCheckNeedsReadOnCwd

- **GIVEN** a principal with execute but not read on `/w/`
- **WHEN** `require_permission` is called for `/w/` with `operation="execute"`, and the `Session` runs code with `cwd="/w/"`
- **THEN** both raise `PermissionDeniedError`, because a run reads its `cwd`

#### Scenario: HiddenTrashEntryCheckNotFound

- **GIVEN** a file displaced from `/secret/plan.md` to `/.trash/<id>/plan.md`, a principal with read on `/` and a rule on `/secret/` that holds no operations, and a trash path `/.trash/<other-id>/plan.md` that no file holds
- **WHEN** the principal calls `require_permission` with `operation="read"` for each of the two trash paths
- **THEN** both calls raise `NotFoundError`

#### Scenario: TrashCheckMatchesRefusal

- **GIVEN** the displaced file above and a principal with every operation on `/` that is also a grant manager on `/`
- **WHEN** the principal calls `require_permission` for `/.trash/<id>/plan.md` with `operation="write"` and `"execute"`, and writes to, rolls back, and runs code in that path, and its `AccessManager` checks the control right on, and grants on, that path
- **THEN** each check raises `ValueError` with the message its operations raise, and with `operation="read"` or `operation="delete"` the check returns `None` and reading and deleting the entry succeed

#### Scenario: TrashDirectoryCheckFollowsReadableEntry

- **GIVEN** a file displaced from `/secret/plan.md` to `/.trash/<id>/plan.md`, a principal that may read `/secret/`, and a principal that may not
- **WHEN** each principal calls `require_permission` for `/.trash/<id>/` with `operation="read"`
- **THEN** the check returns `None` for the first principal and raises `NotFoundError` for the second

#### Scenario: UnknownOperationRefused

- **GIVEN** any principal
- **WHEN** `require_permission` is called with `operation="rename"`, and with `operation="admin"`
- **THEN** `ValueError` is raised before any storage access

#### Scenario: ControlRightCheckMatchesGrant

- **GIVEN** manager Bob on `/team/` only, with a ceiling of read, and Carol with read and write on `/team/` and no control right
- **WHEN** each one's `AccessManager` checks the control right on `/team/docs/` and on `/other/`, and each grants read on those prefixes to a third principal
- **THEN** Bob's check returns `None` for `/team/docs/` and raises `PermissionDeniedError` for `/other/`, Carol's check raises `PermissionDeniedError` for both, and each grant is refused exactly where its check raised
