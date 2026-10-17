# Tasks: Keyword-only signatures

Prerequisite: `2026-10-11-spec-outcomes-not-call-paths` is synced and archived.
Each group is one commit, and the full unit suite passes after each group.
A test that pins a signature shape changes with the signature, because this change's deltas change the contract it evidences.

## 0. Recopy after the earlier sync

- [x] 0.1 For each MODIFIED block copied from spec-outcomes-not-call-paths (`OperationGranularity`, `SessionProxiesVFS`, `ExecutionProtocol`, `FsPortContract`, `FsOperationsFactory`, `VfsExecutePermission`), diff the block's source text (this change's text minus its edits) against the requirement now in `.specs/specs/`; where the baseline differs, copy it again and apply this change's edits again (design `CopiedTextRecheckedAtStart`).
  Result: `ExecutionProtocol` differed only in line wrapping and now has one sentence per line, as in the baseline.
  `PermissionCheck` (copied from the baseline) was copied again, because the sync added the trash-refusal sentences and the scenario `TrashDirectoryCheckFollowsReadableEntry`.
  The other blocks match the baseline.
- [x] 0.2 Search the synced baseline for call examples and restated signatures that pass a second value by position or put the namespace before the path in a `VFS` call, and add a MODIFIED block for each one that this change's deltas do not cover.
  Result: no block added.
  Each remaining example is a sandbox verb (execution `ShellOperationsLayer`, exempt by caller), a scenario that shows a refused call (`PositionalScopeRefused`, `ReindexTakesNoProviderArgument`), or a call that already follows the rule.
- [x] 0.3 Run `check_spec_format.py` on this change's specs and `check_modified_completeness.py .specs --change 2026-10-12-keyword-only-signatures`.

## 1. Dataclasses

- [x] 1.1 Add `kw_only=True` to every `@dataclass` in `src/vfs` and `demo/backend` (16 classes, including `ExecutionResult`, `ExecutionCapabilities`, `ResourceLimits`, `FsOperations`, `SearchArtifact`, and `Page`), and update each construction that passes fields by position (design `KeywordOnlyDataclasses`).
- [x] 1.2 Test: `tests/unit/test_protocol_surface.py::test_exported_dataclasses_refuse_positional_fields` — constructing each exported dataclass with a positional field raises `TypeError`.
  Evidences file-operations `KeywordOnlyArguments` for class constructors.

## 2. Storage and retention queries

- [x] 2.1 Make every `MetadataStore` protocol method take every parameter by keyword in `src/vfs/protocols/metadata.py`, including `get_file(*, namespace_id, path)`, `rename_file(*, file_id, src, dst)`, `check_permission(*, principal_id, namespace_id, path, operation)`, and `iter_versions_for_gc(*, namespace_id, file_id, after=None)` (design `ProtocolsTakeKeywordsOnly`).
  Apply the renames (design `ParameterNamesStandardized`): `rename_prefix` becomes `rename_dir`, and it, `rename_file`, and `restore_from_trash` take `src` and `dst`; `list_dir` and `list_children` take `directory`; `list_search_files` takes `parent_dir`; the GC lease and cursor methods take `key`; `put_file` takes `file`.
- [x] 2.2 Make every `BlobStore` protocol method take every parameter by keyword in `src/vfs/protocols/blob.py`, including `put(*, content_hash, data)` and `get(*, content_hash)`.
- [x] 2.3 Change the SQLite, Postgres, Mongo, and shared SQL metadata stores (`sqlite_metadata.py`, `postgres_metadata.py`, `mongo_metadata.py`, `sql_metadata.py`, `schema.py`, `_gc_cursor.py`) to the protocol's signatures, and make their internal helpers follow the rule.
- [x] 2.4 Change the local, S3, and cached blob stores (`local_blob.py`, `s3_blob.py`, `cached_blob.py`) to the protocol's signatures.
  Leave the `asyncio.to_thread` calls into the disk cache unchanged, because the cache library owns those signatures.
- [x] 2.5 Update every call to a store method in `src/vfs` (VFS, GC, search, access) to pass every argument by name.
- [x] 2.6 Update the protocol-only test stores in `tests/protocol_only_stores.py`, the store fakes in the tests, and the shared contract helpers (`store_collection_contract.py`, `store_builders.py`, `store_probes.py`, `publish_contract.py`) to the new signatures and calls.
- [x] 2.7 Test: rewrite `tests/unit/test_protocol_surface.py::test_protocol_keyword_only_parameters` to check that no `MetadataStore` or `BlobStore` method takes a parameter by position, and to pin their shapes.
  Evidences storage `MetadataStoreProtocol`, `BlobStoreProtocol`, and versioning `TierBasedRetention`.
- [x] 2.8 Test: add `EveryArgumentByName` (`get_file(N, path="/a.md")` raises `TypeError`; `get_file(namespace_id=N, path="/a.md")` returns the file) and `OptionalArgumentIsKeywordOnly`, on SQLite in `tests/unit/test_sqlite_metadata.py` and on Postgres and MongoDB in `tests/integration/test_postgres_metadata.py` and `tests/integration/test_mongo_metadata.py`.
- [x] 2.9 Test: add `BlobPutArgumentsByName` for the local store in `tests/unit/test_local_blob.py` and the S3 store in `tests/integration/test_s3_blob.py`, and change `S3AdapterRoundTrip` to `put(content_hash=content_hash, data=data)`.
- [x] 2.10 Test: in `tests/unit/test_protocol_surface.py`, the minimal third-party store in `MinimalAdapterRunsEndToEnd` accepts exactly the protocol's keyword-only parameters, and the run raises no `TypeError`.
  Evidences that the VFS passes every argument by name, and story `store-contract-by-name`.
- [x] 2.11 Test: `tests/unit/test_gc.py` — `iter_versions_for_gc` refuses a positional argument, and tier-based retention runs over `iter_versions_for_gc(namespace_id=..., file_id=...)` on SQLite.
  Evidences versioning `TierBasedRetention`.

## 3. Search pipeline

- [x] 3.1 Make every `NativeTextSearch` method take every parameter by keyword in `src/vfs/protocols/search.py` and in the SQLite and Postgres capabilities, and update the calls in `src/vfs/search/` and the native-search tests (design `ProtocolsTakeKeywordsOnly`).
  Apply the renames: `regex_candidates` takes `limit`, `fulltext_candidates` takes `match_mode`, and the candidate, occurrence, and straggler queries take `parent_dir`.
- [x] 3.2 Make the internal functions in `src/vfs/search/` (`_pipeline.py`, `_indexing.py`, `_builtin.py`, `_regex.py`, `_literal.py`) follow the rule, and update their callers.
- [x] 3.3 Test: change the `_NATIVE_SEARCH_SHAPES` pins in `tests/unit/test_protocol_surface.py` to the keyword-only shapes, and check that no `NativeTextSearch` method takes a parameter by position.
  Evidences search `NativeTextSearchCapability`.

## 4. VFS

- [x] 4.1 Reorder each `VFS` method that a `Session` method mirrors so it takes by position the same parameter as the `Session` method (the path, query, or code), with `namespace_id` and `principal_id` keyword-only, and make every other parameter keyword-only, in `src/vfs/vfs.py` (design `VfsLeadsWithThePath`).
  `copy` and `move` take `src` and `dst` by keyword (design `SourceAndDestinationByName`).
  Apply the renames: `write` takes `data`; `list`, `iter_list`, `list_children`, and `iter_children` take `directory`; `resolve_name(display_name, *, entity_type)`; `grant` takes `grantor_id` and `grantee_id`; `create_namespace` takes `principal_id`, and its docstring says the principal is recorded as the namespace's creator.
- [x] 4.2 Make the internal functions and methods in `src/vfs/vfs.py`, `src/vfs/access/`, `src/vfs/gc.py`, `src/vfs/paging.py`, `src/vfs/_paths.py`, and `src/vfs/observability/` follow the rule, and update their callers.
  Order every function that takes a namespace or principal and a value it acts on with that value first and the context by keyword, private helpers included (design `ContextByKeyword`); `audit_permission_change` takes `grantor_id` and `grantee_id`.
- [x] 4.3 Update every `VFS` call in `src/` and `tests/` to the new order and named arguments.
- [x] 4.4 Test: rewrite the `VFS` half of `tests/unit/test_protocol_surface.py::test_vfs_and_session_keyword_only_parameters` to pin the new shapes.
  Evidences file-operations `KeywordOnlyArguments`, `BatchedStat`, `PathLookup`, and access-control `PermissionCheck`, `HumanFriendlyNames`.
- [x] 4.5 Test: `SecondArgumentRefusedByPosition` — `vfs.move("/a.md", "/b.md", namespace_id=..., principal_id=...)` raises `TypeError`, both paths are unchanged, and no audit event is recorded.
  Evidences file-operations `KeywordOnlyArguments` and story `calls-name-their-values`.
- [x] 4.6 Test: `NamespaceRefusedByPosition` — `vfs.read(namespace_id, "/a.md", principal_id=...)` raises `TypeError` and reads nothing.
- [x] 4.7 Test: update `tests/unit/test_permission_check.py` (`PermittedCheckReturns`) and the `OperationGranularity` execute test in `tests/unit/test_execute.py` to the calls their scenarios show.

## 5. Session

- [x] 5.1 Make `Session` follow the rule in `src/vfs/session.py`: the constructor takes `vfs` first and `namespace_id` and `principal_id` by keyword; `write` and `rollback` take their second argument by keyword; `copy` and `move` take `src` and `dst` by keyword; `resolve_path(path, *, cwd)` takes `cwd` by keyword (design `ContextByKeyword`).
  Apply the renames: `write` takes `data`; `list`, `iter_list`, `list_children`, and `iter_children` take `directory`.
- [x] 5.2 Update every `Session` and `resolve_path` call in `src/`, `tests/`, `demo/`, and `notebooks/` to the new forms.
- [x] 5.3 Test: rewrite the `Session` half of `test_vfs_and_session_keyword_only_parameters` to pin the new shapes.
  Evidences session `SessionProxiesVFS`.
- [x] 5.4 Test: add `LeadingArgumentByPosition`, `PositionalOptionalArgumentRefused` (`session.read("/a.md", 1)`), `VfsAndSessionShareLeadingArgument`, and `ConstructorArgumentsByName` to `tests/unit/test_session.py`.
  Evidences file-operations `KeywordOnlyArguments`.
- [x] 5.5 Test: change the copy test in `tests/integration/test_session_operations.py` to `CopyBothPathsResolved`'s call, `session.copy(src="a.py", dst="../archive/a.py")`.

## 6. Execution

- [x] 6.1 Make `ExecutionProvider.execute(*, code, fs_ops, fs_port, resource_limits)` in `src/vfs/protocols/execution.py`, and change the Monty and just-bash providers and the call in `vfs.execute` to match.
- [x] 6.2 Make every `FsPort` method take every parameter by keyword in `src/vfs/protocols/fs_port.py` and `src/vfs/execution/fs_port.py` (`read(*, path)`, `write(*, path, data)`, `move(*, src, dst, replace=False)`); declare the refusing methods (`symlink`, `readlink`, `chmod`, `utime`) as `(self, *, path)`; and change the calls in `monty_os.py` and `just_bash_provider.py`, including the just-bash refusal helper, to name every argument.
- [x] 6.3 Make `fs_operations_for(session, *, resource_limits)` and the internal functions in `src/vfs/execution/` follow the rule.
  Leave the methods that sandboxed code, Monty, and just-bash call (the injected verbs, the `MontyVfsOS` `path_*` methods, the `_JustBashFs` filesystem methods, and the command classes' `execute(args, ctx)`) unchanged, each with `# noqa: PLR0917` (design `ExemptionByCaller`).
  Their constructors, which this project calls, follow the rule.
  Rename the injected `write` verb's second parameter from `content` to `data`, as execution `ShellOperationsLayer` states.
- [x] 6.4 Test: `tests/unit/test_execute.py::test_execute_arguments_keyword_only` — `vfs.execute(code, namespace_id, principal_id=..., provider_name="monty")` raises `TypeError` and resolves no provider; update the other execute tests to the new calls.
  Evidences execution `VfsExecutePermission`.
- [x] 6.5 Test: `ProviderReceivesArgumentsByName` — a registered test provider whose `execute` declares every parameter keyword-only runs through `vfs.execute` and returns its result.
  Evidences execution `ExecutionProtocol` and story `store-contract-by-name`.
- [x] 6.6 Test: `FsPortMoveDestinationByName` in `tests/unit/test_fs_port.py` — `move("/a.md", "/b.md")` raises `TypeError` and moves nothing; update the FS-port tests to name every argument, such as `move(src="/a.md", dst="/b.md")`.
  Check that no `FsPort` or `ExecutionProvider` method takes a parameter by position.
  Evidences execution `FsPortContract`.
- [x] 6.7 Test: update the factory tests to `fs_operations_for(session, resource_limits=...)`.
  Evidences execution `FsOperationsFactory`.
- [x] 6.8 Run the `isolate` suite (`uv run pytest -m isolate`) and the just-bash tests; record the result.
  Result (2026-10-16): the `isolate` run selects no tests, because none carry the marker; the just-bash tests run in the full suite, which passes.

## 7. Demo backend

- [x] 7.1 Make the functions in `demo/backend/` follow the rule, and update their calls to `VFS`, `Session`, and their own helpers.
  Mark the pydantic-ai tools, which pydantic-ai calls with `ctx` first, with `# noqa: PLR0917`.
  The FastAPI route handlers follow the rule without an exemption, because FastAPI calls them by keyword.
- [x] 7.2 Search the demo agent's tool docstrings and prompt text for `VFS` calls in the old order or with a positional second value, and rewrite each one.
  Result (2026-10-16): no tool docstring or prompt text shows a `VFS` or `Session` call, so nothing changed.
- [x] 7.3 Run `uv run pytest demo/tests`; record the result.
  Result (2026-10-16): 60 passed.
  No test starts the demo through `demo/backend/__main__.py`; a positional call there through `asyncio.to_thread` was found by reading the code, not by a test.

## 8. Notebooks and documentation

- [x] 8.1 Run the type checker once over Python the tests do not cover (`uv run ty check src demo/backend notebooks`), and fix each reported call that passes a keyword-only argument by position (design `CallSitesFoundByTestsAndOneTypeCheck`).
  Result (2026-10-16): no call passes a keyword-only argument by position; the earlier groups fixed each one.
- [x] 8.2 Update the calls in `notebooks/01_vfs_tour.py`, `02_remote_backends.py`, `03_pydantic_ai_codemode.py`, and `langgraph_smoke.py`, and run each notebook that needs no external service.
  Result (2026-10-16): the earlier groups updated the calls; the `list()` prose in `01_vfs_tour.py` names `directory`.
  `01_vfs_tour.py`, `03_pydantic_ai_codemode.py`, and `langgraph_smoke.py` (run with `uv run --with langgraph`) ran to the end with top-level `await`.
  `02_remote_backends.py` needs the Postgres and MinIO demo stack and did not run.
- [x] 8.3 Search the docs site pages and `notebooks/README.md` for call examples, and update each one.
  Result (2026-10-16): the docs site builds from `README.md` and the docstrings; `README.md` names the `list` parameter `directory` and passes `move` its `src` and `dst` by keyword.
  `notebooks/README.md` shows no call.
- [x] 8.4 Update docstrings in `src/vfs` and `demo/backend` that show a call in the old form.
  Result (2026-10-16): the two docstrings in `access/predicate.py` show `prefix_matches(prefix, path=path)`.
  The other call forms in docstrings and comments already match the current signatures, or are SQL, standard library calls, or sandbox verbs, which keep their positional shape.

## 9. Test helpers

- [x] 9.1 Run ruff `PLR0917` (`max-positional-args = 1`) over `tests/` and `demo/tests/`, and make every test helper it reports follow the rule; leave test functions, fixtures, and callbacks registered with a third-party library unchanged (design `ExemptionByCaller`).
  The storage group already converted the helpers it touched (`store_builders.py`, `store_probes.py`, `publish_contract.py`, `store_collection_contract.py`, and the store fakes).
  Order each helper's parameters as design `ContextByKeyword` describes.
  Result (2026-10-16): ruff reported 429 functions: 309 test functions, 11 fixtures, 1 pytest hook, and 108 other functions.
  Of the 108, 98 now follow the rule.
  A helper that works through a `VFS`, store, session, or exporter keeps that object first, as the storage group's helpers do.
  A helper whose first parameter was a principal or a test tool takes the value it acts on first.
  The lambda callbacks that the tests call with several positional arguments follow the rule too, although ruff does not check lambdas.
  Helper parameters named `ns_id`, `content`, and `contents` are now `namespace_id`, `data`, and `data_items`, following design `ParameterNamesStandardized`.
  `lock_in_order` takes its two files by keyword as `first` and `second`.
  The other 10 functions keep their signatures.
  Six are stand-ins for third-party callables: a pydantic-ai `FunctionModel` function, three SQLAlchemy cursor listeners, `fnmatch.fnmatchcase`, and `importlib.util.find_spec`.
  Four are module-level or nested methods whose `self` ruff counts as a positional parameter.
- [x] 9.2 Update the callers of each changed helper, and run the full suite.
  Result (2026-10-16): the integration suite found one call that the rewrite missed, through the `admin_factory` fixture, and it is fixed.
- [x] 9.3 Test: add a smoke test in `demo/tests/` that runs the demo's startup in `demo/backend/__main__.py` with the model endpoint, the web server, and tracing replaced, and checks the arguments each startup call receives.
  No test runs that startup today, so a call there that the rewrite misses (such as one made through `asyncio.to_thread`) fails only when the demo starts.
  Result (2026-10-16): `demo/tests/test_demo_startup.py` runs `serve` with the world, agent, and app real.
  With the `asyncio.to_thread` call reverted to positional arguments, the test fails with a `TypeError`.

## 10. Audit

- [x] 10.1 Run the audit command in design `InternalsCheckedByReview` over `src/vfs` and `demo/backend`.
  Add `# noqa: PLR0917` to each exempt function it reports (data-model methods and the functions in design `ExemptionByCaller`), and fix every other function it reports.
  Result (2026-10-16): the audit reported only the six SQLAlchemy `@compiles` functions in `stores/schema.py`, which SQLAlchemy calls as `(element, compiler, **kw)`.
  Each now carries `# noqa: PLR0917`, and the audit reports nothing.
  The earlier groups had already fixed or marked every other function.
- [x] 10.2 Run the hooks on the files this change touched (`prek run --files $(git diff --name-only <base>..HEAD)`).
  Result (2026-10-16): every hook passes on the 176 files changed since the commit before this change's proposal.

## 11. Changelog

- [x] 11.1 Add a breaking-change entry under `[Unreleased]` in `CHANGELOG.md`: the rule, the new `VFS` order (path first, `namespace_id` and `principal_id` by keyword), `copy` and `move` with both paths by keyword, the `Session` and constructor call forms, `resolve_path(path, *, cwd)` with the path first, the parameter renames, and the migration for store and provider authors (every protocol parameter keyword-only, with the protocol's names).
  Rewrite the existing "Keyword-only store protocol arguments" entry, which states signatures this change replaces (`check_permission(principal_id, namespace_id, path, *, operation)`, and `rename_file` pairs that stay positional).
  State that the `permission_change` audit event records the grantee under the detail key `grantee_id`, and that earlier events keep `target_principal_id`.
  Result (2026-10-16): the entries "One positional argument, the first", "Keyword-only protocol methods", "Parameter renames", and the `permission_change` detail key replace the two earlier keyword-only entries.
  The earlier `VFS` and `Session` entry showed a `grant` call with `granter_id` and `target_principal_id`, which this change renames.
  The new entries also name the `resolve_name` reorder, the keyword-only `run_gc`, and the store's `directory` rename, and an older entry's `reindex` call now passes the namespace.

## 12. Verification

- [x] 12.1 Run `uv run pytest -n auto`, and the integration suite through `podman compose`; record the results.
  Result (2026-10-16): after the fixes that verification found, the full suite gives 2105 passed and 5 skipped, and the integration suite gives 307 passed against live PostgreSQL, MongoDB, and MinIO.
  The 5 skips need a missing optional dependency, which this environment has installed.
- [x] 12.2 Run the hooks on the changed files and `uv run ruff check --no-fix`; record the results.
  Result (2026-10-16): every hook passes on the 177 files changed since the commit before this change's proposal, and `uv run ruff check --no-fix` passes.
  The audit command in design `InternalsCheckedByReview` reports nothing.
- [x] 12.3 Run `sdd-verify` on this change.
  Result (2026-10-16): the report found `VFSConfig` taking the settings library's options by position, FS-port calls in the Monty adapter and two cache-store methods that no test ran, and scenario edits with no record in design.md.
  Each is fixed: `VFSConfig` takes every argument by name, a test walks every export, new tests run the Monty and cache paths, and design.md lists the scenario edits.
  The report also found that access-control `ReadOnlyPrincipal`, which this change did not edit, had no test; it now has one.
  The rerun on the fixed code found no blocking finding: 2106 passed and 5 skipped, including 308 integration tests, and every line of the Monty adapter that calls the FS-port now runs in a test.

## 13. Elective (user)

- [x] 13.1 Docstring audit: review the docstrings of the whole codebase for slop, then elicit and follow the user's guidance on quality.
  Result (2026-10-17): the docstrings that render on the docs site were rewritten as reference pages, and the docs site parses them as labeled sections.
  The docstrings that do not render (`src/vfs` and the demo backend, except agent tools and route handlers) were reviewed for a maintainer reader: protocol implementations name the protocol method and state only what differs, and private docstrings keep only what the body does not show.
  Only docstrings and comments changed; 2106 passed and 5 skipped.
