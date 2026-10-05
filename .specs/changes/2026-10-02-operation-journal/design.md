# Design: Operation journal

## Context

- `NORTH-STAR.md` principle 2 makes reversibility and attributability product features.
  Today both hold per file through the version chain; neither holds per operation or per namespace, because a move creates no version and the file's path is a mutable attribute (`MoveFile`, `VersionsKeyedByFileIdentity`).
- The audit log (`src/vfs/observability/audit.py`, `audit_events` table) is appended after the state change commits, is gated by `VFSConfig.audit_log_enabled`, orders only by ULID and ISO timestamp, and has no read method on `MetadataStore` (`append_audit_event` only).
- The contract floor (`MetadataTransactions`) excludes multi-document atomicity: SQLite and Postgres have transactions; MongoDB's `transaction()` is a no-op on every deployment.
  Every mechanism below is designed at that floor and states what the relational family adds.
- Prerequisites on `main`, delivered by `2026-10-01-concurrent-publish-retry`: `VFS._publish(version, *, observed, expected_version=None)` is the single publish point and passes the observed version to the store's compare-and-swap (commit `bcf081a`); `VFS._create_file` turns a losing concurrent create into a retry; `write`, `copy`, and `rollback` each define an `attempt(n)` closure (re-read outside the transaction, fresh ULID, then one `transaction()` block ending in `_create_file` and `_publish`) and hand it to `VFS._publish_with_retries(attempt, *, content_hash, refresh, expected_version)`, which owns the retry policy (`bc8f5f1`, `dcf9b52`).
  `delete` still has its own loop and no transaction.
  This change rebases onto them (fast-forward only) before implementation; journal emission goes inside each operation's `attempt` transaction block, the path-ownership mismatch is one `except` clause in the helper, and `delete` gains a transaction and joins the helper.
  `observed` is the `FileMeta` the attempt read (a record at version 0 for a file being created), so the path condition reads `observed.path` and no new parameter is needed.
- The predecessor of every published version is the head the writer observed, by construction of `_publish`; the journal records it from there, never by arithmetic on `version_number`.
- Decisions were taken with the product owner on 2026-10-02 and are listed in `proposal.md`; this document records how each is realized and why the alternatives were not taken.

## Decisions

### Decision: JournalIsAuthoritativeForOperationsAndPaths

**Chosen:** Versions remain the authority on content.
The journal is the authority on operations as units and on path history.
Neither is rebuilt from the other; both are backup data.

**Rationale:** A move has no version representation, so after several renames nothing but the journal can say where a file was.
Calling the journal "derived" or "write-ahead" would tell operators it can be dropped from backups; it cannot.

**Alternatives considered:**

- Event sourcing (journal authoritative, tables rebuilt by replay): rejected.
  It would make read-your-writes depend on projection timing on the document floor, collide with tiered retention (the log would need compaction, which the version table already is), and change every adapter's contract.
- Self-describing state (path-history table plus copy-source field on versions): rejected.
  It cannot group a subtree move or an `execute` invocation as one unit, which the undo stories require.

### Decision: HeaderPlusEffectRows

**Chosen:** `audit_events` stays the header table and the `AuditEvent` model stays the header type.
Three nullable columns are added to the header: `order_key`, `invocation_id`, `format_version`.
A new table `journal_effects` holds one row per file identity an entry changed, with the identity's before and after state and two precomputed governing paths.
A new table `journal_namespaces` holds the per-namespace order counter and coverage marker.

**Rationale:** Keeping the header table avoids copying data and renaming the model.
Effect rows bound the size of a subtree-move entry (one MongoDB document has a 16 MB ceiling), let the store prune visibility inside the query the way `list_dir` does with `read_rules`, and make "entries after key K that name identity F" an indexed lookup, which the undo conflict rule needs.
Legacy rows keep `order_key IS NULL`; the uniqueness index is partial on non-null keys, so legacy rows never collide.

**Alternatives considered:**

- One JSON document per entry (today's `detail.moved` shape): no size bound, no per-effect pruning, conflict check becomes a scan.
- A new `journal_entries` table beside `audit_events`: two tables for one log; readers would union them forever.

### Decision: NamespaceCounterOrderKey

**Chosen:** `order_key` is allocated from `journal_namespaces.next_order_key` for the entry's namespace.
On SQLite and Postgres the allocation is an `UPDATE ... RETURNING` inside the publishing transaction, issued after all file work and immediately before the effect and header inserts, so the row lock is held only from allocation to commit.
On MongoDB the allocation is a `find_one_and_update` with `$inc`, atomic but not transactional with the inserts.

**Rationale:** The counter is the simplest key that gives exact visibility order on transactional stores.
Timestamp order is free but lets two processes with skewed clocks misorder a move away from `/x` and a write to `/x`, the case reconstruction and the conflict rule must get right.

**Scaling note (required by the product owner; the allocation method's docstring carries the same text):** Allocation serializes every publisher in a namespace from allocation to commit.
The namespace's sustainable publish rate is therefore bounded by commit latency: about ten per second at 100 ms commits, about one hundred at 10 ms. More concurrent publishers consume pool connections without raising that bound; GC and undo publish too and count against it.
Signals that this key must change: per-namespace publish rate approaching the commit-latency ceiling, pool exhaustion under bursts, or lock-wait time on `journal_namespaces` showing in Postgres metrics.
The replacement at that point is a key that does not serialize at commit (a timestamp-plus-tiebreaker with explicit tolerance for misordered interacting entries, or per-identity sequencing with a merge order), and it requires re-keying the table.
Today's deployments publish far below the bound; the choice is made knowing where it breaks.

**Alternatives considered:**

- `(timestamp, event_id)`: no write-time cost; wrong under clock skew for interacting entries.
- Global Postgres `SEQUENCE`: allocation order, not commit order (a transaction that took 5 can commit after 6), so it has the document-floor semantics on a store that can do better.

### Decision: StateFirstHeaderLast

**Chosen:** On SQLite and Postgres the state change, the order key, the effects, and the header are one transaction.
On MongoDB the order is: state change, key allocation, effect documents, header document.
An entry exists only when its header exists; effect documents without a header are never returned.

**Rationale:** State is the source of truth, so a crash must leave state without an entry rather than an entry without state: a phantom entry would make `undo` act on a change that never happened, and the collision retry would mint one phantom per attempt.
Header-last makes "the entry exists" a single-document fact on the document floor, which is the only atomic unit it has.

**Alternatives considered:**

- Entry first, then state: rejected for the phantom reason above.
- Effects embedded in the header document on MongoDB only: rejected; one shape for all backends keeps the protocol at the floor.

### Decision: JournalMandatory

**Chosen:** `VFSConfig.audit_log_enabled` is removed.
A `model_validator` on `VFSConfig` raises when `AIFS_AUDIT_LOG_ENABLED` is present in the environment, naming the removed setting, because pydantic-settings ignores unknown prefixed variables silently.
The `audit_log_enabled` keyword is removed from every helper in `audit.py`.

**Rationale:** `undo` and `history` depend on the journal; a switch that turns it off creates an undetectable gap.
The costs are accepted and stated in the spec: indefinite retention of principals and paths under `JournalEntriesImmutable`, and fail-closed writes on transactional stores when the append fails.

### Decision: CoverageMarkerPerNamespace

**Chosen:** `journal_namespaces.coverage_key` is the first order key from which the namespace's journal is complete on its backend's terms.
`create_namespace` creates the row with `next_order_key = 1`, allocates key 1 for the creation entry, and sets `coverage_key = 1`.
A legacy namespace gets its row lazily at its first publish after upgrade (`INSERT ... ON CONFLICT DO NOTHING`, then the allocation), with `coverage_key` set to that first key.
Legacy rows (`order_key IS NULL`) sort before the marker by timestamp and are flagged `invertible=False`.
`history` returns the marker on every page (`HistoryPage.coverage_key`).

**Rationale:** Completeness must never be inferred from the earliest visible key or from contiguity: pruning hides entries and the document-floor counter leaves gaps, and a caller cannot tell those apart.

### Decision: EffectRecordsPriorAndPostState

**Chosen:** `JournalEffect(file_id, before, after, before_governing_path, after_governing_path)` where `before` and `after` are `EffectState(version_id, version_number, path, former_path, is_deleted) | None`.
`before` is `None` when the operation created the file.
A governing path is the state's path, or its former path when the path is in the trash prefix.
The write path builds the `before` state from the `FileMeta` it observed (the same one `_publish` conditions on) and the `after` state from the version it published; move builds them from the rename results it already collects for `audit_move`.

**Rationale:** The inverse is chosen by prior state, not by operation type, so the effect must carry the whole prior state.
Precomputed governing paths let the store prune in-query with `sql_visible_predicate`.

### Decision: InverseByPriorState

**Chosen:** `undo` dispatches per effect on `before`:

| `before`                                       | inverse                                                                                       |
| ---------------------------------------------- | --------------------------------------------------------------------------------------------- |
| content version                                | publish a new version with `before.content_hash`, `parent_version_id = before.version_id`     |
| tombstone, or `None`                           | publish a tombstone                                                                           |
| path differs from `after.path`, not trash      | `rename_file(file_id, after.path, before.path)`                                               |
| path in trash (undo of a trash restoration)    | `return_to_trash(file_id, after.path, before.path, before.former_path)` (new store primitive) |
| `after.path` in trash (undo of a displacement) | `restore_from_trash(file_id, after.path, before.path)` (existing primitive)                   |

Version and path inverses for one effect are applied together.
For a move entry, renames of moved files are applied before restorations of displaced occupants, so vacated destinations are free when the occupant returns.
Content inverses go through the same blob registration and fence as `rollback` (`_touch_existing_blob`, `_retouch_blob_or_raise`) before publishing, so GC during an undo cannot leave an unreadable version.

**Rationale:** A tombstone cannot be "rolled back to" (its hash is empty); a file created by the entry has no prior version; a trashed file must go back with its former path or its visibility changes.
Public `move` refuses trash destinations (`TrashPrefix`), so the trash inverse needs an internal primitive.

### Decision: CompensationAwareConflictRule

**Chosen:** For each effect of entry E, `undo` reads the entries after E's key that name the identity (`entries_for_identity_after`).
It walks them in order with a stack: a non-undo entry pushes; an undo entry whose `undo_of` is the top pops; any other undo entry pushes.
The effect is compensated when the stack is empty.
If any effect's stack is non-empty, `undo` raises `ConflictError` naming the stack's entries that are visible to the principal and counting the rest, and says to undo them first.
The inverse then publishes through `_publish` with the observed head and path, so a writer that slips in after the walk is caught by the store's compare-and-swap and retried from the walk.

**Rationale:** Undo appends versions, so "unchanged since E" would make multi-step undo impossible; the stack rule treats a later entry and its undo as a cancelled pair.
Content equality is never consulted because A, B, A histories would let `undo` step over real work.

**Alternatives considered:**

- A `force` option: deferred; the refusal is the default either way, so adding it later changes no contract.
- Content equality as compensation: rejected, periodic histories.

### Decision: UndoEntryShape

**Chosen:** An undo is journaled with `operation="undo"`, `undo_of=<entry id>`, and effects of its own built like any operation's.
An entry is "reversed" when the latest undo entry targeting it has not itself been undone (the same stack walk, applied to the entry rather than an identity).
`undo` of a reversed entry raises `ValueError`; `undo` of the undo entry restores the original change.

**Rationale:** Redo falls out of undo without a second primitive, and double-undo cannot stack tombstones.

### Decision: UndoAtomicityAtTheFloor

**Chosen:** On SQLite and Postgres the whole undo (walks, inverses, entry) is one transaction.
On MongoDB the inverses are applied in the order above; on failure the undo entry is still written with the effects that completed and `detail.partial = True`, as `audit_move` does for partial moves.
No version is ever lost: every file remains at its before path, its after path, or its trash path.

### Decision: VisibilityByGoverningAuthority

**Chosen:** Entries with effects are visible when every effect's `before_governing_path` and `after_governing_path` are readable (`sql_visible_predicate` over the effect rows, `NOT EXISTS` an unreadable one).
Entries without effects are visible by the authority they concern: permission change to an `admin` on its `path_prefix`; execute outcome to its principal or an `admin` on `/`; namespace creation and GC run to an `admin` on `/`.
The store receives `read_rules`, the principal's admin prefixes, and the principal id, and applies the predicate in the query so the page bound counts visible entries.
The outcome entry carries cwd, provider, outcome, and `error_type` only.

**Rationale:** Settled in a recorded two-round debate with a second model (`._scratch/history-visibility-debate.md`).
Read on a directory is authority over its files, not over other principals' activity in it; a run's `cwd` does not bound what the run touched (`VfsExecutePermission`), so the admin of `cwd` has no standing over the run.
The admin of a `path_prefix` could have made the permission change, so may see it.

**Alternatives considered:**

- All effect-less entries admin-on-`/` only: too strict for delegated permission admins.
- Execute outcome governed by `cwd`: rejected, see above.
- Visible to the principal a permission change concerns: no story needs it; the principal learns of a revocation from `PermissionDeniedError`.

### Decision: OperationVocabulary

**Chosen:** The `operation` field takes exactly ten values: `write`, `delete`, `rollback`, `copy`, `move`, `undo`, `permission_change`, `create_namespace`, `gc_run`, `execute`.
`bootstrap_admin` is journaled as `permission_change` with `detail.bootstrap = True`.

**Rationale:** Readers filter `history` on `operation`, so the vocabulary is a public interface and belongs in the spec.
Granting the first admin is a permission change; a reader auditing grants must see it under the same name as every other grant.
The existing strings are kept so legacy rows need no rewrite.

### Decision: InvocationIdFromContextVar

**Chosen:** `vfs.execute` allocates `invocation_id = str(ULID())` before dispatch and sets a `contextvars.ContextVar` for the duration of the invocation.
`audit()` reads the variable and stamps `invocation_id` on every entry.
The outcome entry uses the invocation id as its `event_id`, so inner entries point at it.
No foreign key: an invocation that is cancelled or crashes leaves inner entries whose parent never appears.

**Rationale:** `trace_id` is `None` when OTel is disabled, and the outcome entry's id exists only after dispatch today.
A context variable follows the task through `Session` and `FsOperations` without threading a parameter through the FS-port.

### Decision: PathConditionedPublish

**Chosen:** `put_version` gains `observed_path: str`; the pointer update's `WHERE` (relational) or filter (document) includes `path = observed_path` alongside the version-number condition.
A mismatch is `VersionCollisionError`, and the existing retry loops re-resolve the path, so a write lands on the current owner of the named path or creates a new file at a vacated path.
`_publish` passes the observed `FileMeta.path`.

**Rationale:** A one-shot `write(path)` must not deliver content to a file that a concurrent move relocated, least of all into the trash.
The effect's `after.path` is then always the path the caller named.
`rollback` keeps its identity anchor (it names a version); its existing refusal when the path changes owner stands.

### Decision: SchemaUpgradePerBackend

**Chosen:**

- Postgres: Alembic migration `0007_operation_journal` adds the three header columns, the partial unique index on `(namespace_id, order_key) WHERE order_key IS NOT NULL`, `journal_effects` with indexes on `(namespace_id, file_id, order_key)` and `(event_id)`, and `journal_namespaces`; `REQUIRED_SCHEMA_REVISION` becomes `0007_operation_journal`.
- SQLite: `initialize()` runs `create_all` (new tables), then inspects `audit_events` and issues `ALTER TABLE ... ADD COLUMN` for each missing header column, then creates the partial unique index.
  Idempotent; a fresh database takes the `create_all` path only.
- MongoDB: `initialize()` creates a partial unique index on `(namespace_id, order_key)` with `partialFilterExpression: {order_key: {$exists: true}}`, the `journal_effects` collection with its indexes, and `journal_namespaces`.
  Legacy audit documents are untouched.
- `format_version = 1` on every new entry; readers raise on a version greater than the one they support.

**Rationale:** Postgres refuses to start unmigrated by contract; SQLite is the development profile and refusing would strand every local database.

### Decision: ModuleLayout

**Chosen:** `src/vfs/observability/audit.py` keeps the emission helpers and gains effect construction; `src/vfs/journal.py` (new) holds the models' helpers, the stack walk, and the visibility predicate inputs; `src/vfs/undo.py` (new) holds the undo algorithm as a function over the VFS's store and blob helpers.
`VFS.history` and `VFS.undo` in `vfs.py` are thin.

**Rationale:** `vfs.py` is 1,700 lines; the undo algorithm is the largest new unit and tests cleanly as a module.

### Decision: DemoToolUnchangedHere

**Chosen:** The demo's `undo(path)` tool (rollback-based toggle) is not changed by this change.

**Rationale:** The library surface lands first; the demo tool redesign is tracked separately and should adopt `history` and `undo` with the docstring guidance this change requires.

## Architecture

```text
write/delete/rollback/copy/move                      execute
  │ observe FileMeta (head, path)                      │ invocation_id = ULID(); ContextVar.set
  │ _publish(version, observed=…)                       │ provider.execute → inner ops (above)
  │   ├─ store.put_version(…, observed_path)            │ outcome entry: event_id = invocation_id
  │   ├─ effects = build_effects(before=observed, after=version)
  │   ├─ key = store.allocate_order_key(ns)   ← last in txn; row lock to commit
  │   ├─ store.append_entry(header, effects) ← effects first, header last
  │   └─ commit  (SQLite/Postgres: one txn; Mongo: sequential)
  │
history(ns, principal, after, until, principal_filter, invocation, limit, cursor)
  └─ store.list_entries(ns, filters, read_rules, admin_prefixes, principal, limit)
       visible(entry) =
         effects: NOT EXISTS effect with unreadable governing path
         permission change: admin on path_prefix
         execute outcome: entry.principal == principal OR admin on /
         namespace creation, GC: admin on /
       returns HistoryPage(items, next_cursor, coverage_key)

undo(ns, entry_id, principal)
  ├─ entry = resolve(entry_id) under visibility; invertible? (effects, order_key, not reversed)
  ├─ for each effect: later = store.entries_for_identity_after(ns, file_id, entry.order_key)
  │     stack-walk(later) must be empty, else ConflictError(naming visible blockers)
  ├─ permission checks for every inverse
  ├─ apply inverses: renames back → trash restorations → version/tombstone publishes
  │     each via _publish / rename_file / restore_from_trash / return_to_trash
  └─ journal undo entry (undo_of=entry_id, own effects)        [one txn on SQL; partial flag on Mongo]
```

Tables (relational; collections mirror them):

```text
audit_events(event_id PK, timestamp, namespace_id, principal_id, operation, path, version_id,
             detail JSON, trace_id, order_key NULL, invocation_id NULL, format_version NULL)
  unique (namespace_id, order_key) WHERE order_key IS NOT NULL
journal_effects(event_id FK, namespace_id, order_key, file_id,
                before_version_id, before_version_number, before_path, before_former_path, before_deleted,
                after_version_id,  after_version_number,  after_path,  after_former_path,  after_deleted,
                before_governing_path, after_governing_path)
  index (namespace_id, file_id, order_key); index (event_id)
journal_namespaces(namespace_id PK, next_order_key, coverage_key)
```

## Risks

- **Counter contention on Postgres**: bounded by commit latency per namespace; allocation is the last statement before the inserts, and the docstring and this document state the signals that call for a different key.
- **Torn entries on MongoDB**: header-last makes a torn entry invisible; a reconciliation job that deletes orphan effect documents is deferred and harmless to omit (orphans are never read).
- **Undo conflict walk cost**: proportional to the entries naming one identity after E, indexed; a namespace with thousands of writes to one file pays a longer walk, not a scan.
- **Legacy journals**: upgraded namespaces have no effects before the coverage marker; `history` shows them as not invertible rather than guessing.
- **Upgrade with running writers**: old workers write headers without `order_key` after new ones start; the upgrade is specified as stopped-writer, and such rows are legacy rows by definition.
- **Integration coverage**: Postgres and MongoDB scenarios run only when that infrastructure is configured (`podman compose` in the devenv), as every existing document-floor scenario does; SQLite covers every scenario in unit tests.
- **Spec header prose**: the `observability` baseline's "Why" note still describes the audit log; `sdd-sync` must move that note to `journal/spec.md`.
