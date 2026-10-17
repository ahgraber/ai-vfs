# Proposal: Keyword-only signatures

> Starts after `2026-10-11-spec-outcomes-not-call-paths` is synced, and must sync before `2026-10-11-operation-telemetry` starts.
> Six delta requirements copy the reworded text of spec-outcomes-not-call-paths, not the current baseline; the first task compares them with the synced baseline.

## Intent

Public `VFS`, `Session`, and store protocol methods take several required arguments by position, such as `vfs.move(namespace_id, src, dst, *, principal_id)` and the store's `rename_file(file_id, src_path, dst_path)`.
Where two of those arguments have the same type and no check tells them apart, a swapped pair binds silently: `vfs.move` with `src` and `dst` exchanged moves the wrong file when `replace=True` is set, and the store triples write the wrong row.
Other swaps fail at the call already, because the VFS checks each path before it reads storage, so a namespace passed as a path raises `ValueError`.

The `VFS` puts the namespace first and the path second, while `Session` puts the path first, so the same operation has two call forms.

The baseline makes only optional arguments keyword-only (file-operations `KeywordOnlyArguments`, storage `MetadataStoreProtocol` and `BlobStoreProtocol`).
This change applies one line to every signature: at most one positional parameter, the first, and every other parameter keyword-only.
An operation on a source and a destination, and every method of a protocol that stores and providers implement, takes no argument by position.

## User Stories

### Story: calls-name-their-values

As a builder who embeds ai-vfs, I want every value after the first to be named at the call, so that a swapped source and destination, or any other pair of same-type values, is refused with a `TypeError` instead of moving or writing the wrong file.

Ladders to the north star's design principle 2, "Trust is built in": the builder hands write access to an agent through code they write, and a misbound call acts on a file nobody intended.

### Story: store-contract-by-name

As an author of a metadata store, blob store, or execution provider, I want the VFS to pass every argument by name, so that an implementation whose parameters are in a different order from the protocol still receives each value under its name, and one with a wrong name fails on its first call.

Ladders to the north star's design principle 4, "Portable and embeddable": one contract holds across backends only if an implementation cannot receive a value in the wrong parameter.

## Scope

**In scope:**

- The rule: a function or method takes at most one positional parameter, its first; every other parameter is keyword-only.
- The exemption: a function whose caller is code this project does not own keeps the signature that caller uses.
  Examples are Python data-model methods (`__exit__`), the just-bash filesystem interface and command objects, the Monty `AbstractOS` adapter, the verbs injected into the sandbox, and callbacks registered with a third-party library.
- `VFS` methods that a `Session` method mirrors take the same positional parameter as the `Session` method (the path, query, or code), and `namespace_id` and `principal_id` by keyword, so `vfs.read("/a.md", namespace_id=ns, principal_id=p)` and `session.read("/a.md")` have the same form.
- `copy` and `move` on `VFS` and `Session` take both `src` and `dst` by keyword.
- Every method of a protocol that stores and providers implement (`MetadataStore`, `BlobStore`, `NativeTextSearch`, `ExecutionProvider`, and the FS-port) takes every parameter by keyword.
- Affected capabilities, in build-dependency order: storage (the `MetadataStore` and `BlobStore` protocols and their stores), versioning (the retention queries of the `MetadataStore` protocol), search (the `NativeTextSearch` capability), file-operations (`VFS` and the rule itself), access-control, session, and execution.
- The VFS passes every argument to a store, capability, or provider by name.
- Constructors of the classes that the `vfs` package exports, such as `Session`, and every dataclass (`kw_only=True`).
- Internal functions, methods, and class constructors across `src/` and `demo/backend/`.
- Every call site in `src/`, `tests/`, `demo/`, `notebooks/`, and the docs site.
- The spec states the rule once, in file-operations `KeywordOnlyArguments`.
  The storage and execution protocol requirements refer to it.
  Requirements that only cite a method drop its restated signature; requirements that define a protocol member show the new form.
- The `AGENTS.md` rule, rewritten to this line and to the exemption by caller.
- Parameter renames, so each name is settled before keyword-only makes it part of the contract (design `ParameterNamesStandardized`):
  - `VFS.write` and `Session.write`: `content` becomes `data`, the name the blob store and the FS-port use for bytes; the injected `write` verb takes `data`, as the execution spec states.
  - `list`, `iter_list`, `list_children`, and `iter_children` on `VFS` and `Session`, and the store's `list_dir` and `list_children`: `path_prefix` becomes `directory`.
  - The store's `rename_prefix` becomes `rename_dir`; it, `rename_file`, and `restore_from_trash` take `src` and `dst`.
  - The `parent_path` parameter of the store's search queries and of the `NativeTextSearch` queries becomes `parent_dir`.
  - `NativeTextSearch.regex_candidates`: `batch` becomes `limit`; `fulltext_candidates`: `mode` becomes `match_mode`.
  - The GC lease and cursor methods: `name` becomes `key`, as the reindex cursor methods name it.
  - `MetadataStore.put_file`: `file_meta` becomes `file`.
  - `VFS.resolve_name(display_name, *, entity_type)`.
  - `VFS.grant`: `granter_id` and `target_principal_id` become `grantor_id` and `grantee_id`; `VFS.create_namespace`: `created_by` becomes `principal_id`, recorded as the namespace's creator.
- A breaking-change entry in the CHANGELOG with the migration for callers and store and provider authors.

**Out of scope:**

- Positional-only markers (`/`).
  The rule names which parameters are keyword-only; it does not stop a caller from naming the first parameter.
- Reordering parameters other than the `VFS` methods that `Session` mirrors.
  Protocol methods keep their parameter order; because every parameter is keyword-only, the order is not part of their contract.
- Renaming model fields and database columns, such as `Permission.path_prefix`, `FileMeta.parent_path`, `Namespace.created_by`, and `content_hash`.
  A parameter may differ from the field it is stored in.
- Renaming `scope`: it names a possibly recursive search root, which `directory` would not convey.
- Test functions and pytest fixtures.
  The exemption covers them, because pytest calls them and passes fixtures by name.
  Test helpers that the tests call follow the rule, and a task near the end converts them.

## Consequences for callers

- `VFS` calls change order and name the namespace and principal: `vfs.read("/a.md", namespace_id=ns, principal_id=p)`, `vfs.move(src="/a.md", dst="/b.md", namespace_id=ns, principal_id=p)`, `vfs.execute(code, namespace_id=ns, principal_id=p, provider_name="monty")`.
  Every old call fails with `TypeError` instead of binding silently: it either passes two values by position, or passes the namespace first and names the path, which gives `path` two values.
- `Session` calls keep the path first and name the rest: `session.read("/a.md")`, `session.write("/a.md", data=b"text")`, `session.move(src="/a.md", dst="/b.md")`, `session.rollback("/a.md", target_version=2)`.
- Construction names everything after the first argument: `Session(vfs, namespace_id=ns, principal_id=p)`, `ResourceLimits(timeout_seconds=10)`.
- A store or provider author declares every parameter of a protocol method keyword-only, with the protocol's names: `get_file(self, *, namespace_id, path)`, `put(self, *, content_hash, data)`, `execute(self, *, code, fs_ops, fs_port, resource_limits)`.
- The package version is `0.1.0` and no release exists, so the change ships without deprecation shims.
  `AGENTS.md` requires a migration plan and deprecation schedule only after the first MINOR release.

## Approach

- Change signatures in build-dependency order: dataclasses, protocols and stores, the search pipeline, `VFS`, `Session`, execution, and the demo.
  Update each layer's call sites and tests with it, so the suite passes after each group.
- The scenarios cover the cases the rule names: the first argument by position, an optional argument refused by position, a second required argument refused by position, the namespace refused in first position on `VFS`, and a constructor.
- Internal functions are not in the spec.
  `AGENTS.md` states the rule for them, and review enforces it.
- Measured on 2026-10-12 with ruff `PLR0917` (`max-positional-args = 1`), which checks exactly this rule: 270 functions in `src/` and `demo/backend/` have more than one positional parameter.
  `vfs.py` and `just_bash_provider.py` have 39 each; most in `just_bash_provider.py` fall under the exemption.

## Resolved Questions

- The line is at most one positional parameter, the first (decided with the user on 2026-10-12).
  It replaces a draft line that made every argument keyword-only once a function required two, after an adversarial review found that line stricter than Python practice and uneven across sibling methods.
- `VFS` methods that `Session` mirrors take the path first, with `namespace_id` and `principal_id` by keyword (decided with the user on 2026-10-12).
- Internal functions and methods follow the rule (decided with the user on 2026-10-12).
- No hook or test checks the rule for internal functions; `AGENTS.md` states it and review enforces it (decided with the user on 2026-10-16).
  This replaces the decision that a ruff `PLR0917` hook checks the rule as a low-urgency trial (decided with the user on 2026-10-12).
- The spec states the general rule, replacing the optional-arguments rule (decided with the user on 2026-10-12).
- The exemption covers a function whose caller is code this project does not own, and `AGENTS.md` states it that way (decided with the user on 2026-10-12).
- Every method of a protocol takes every parameter by keyword, replacing the decision that store methods keep their first parameter positional (decided with the user on 2026-10-15).
  A composite-key lookup such as `get_file(namespace_id, path)` has no single subject to leave unnamed, and keyword-only names fix the identifier vocabulary that store and provider authors implement.
  A Fable assessor argued for keeping the namespace first; the user kept this line.
- `copy` and `move` on `VFS` and `Session` take both `src` and `dst` by keyword (decided with the user on 2026-10-15), because a source and a destination have equal standing and their swap is the harm the `calls-name-their-values` story names.
- The FS-port methods that refuse an operation declare `(self, *, path)` (decided with the user on 2026-10-15).
- Test helpers follow the rule, converted in one task near the end (decided with the user on 2026-10-15).
- Parameter renames join the scope, because keyword-only makes every name part of the contract and a later rename breaks callers (decided with the user on 2026-10-15, item by item; the list is in Scope).
- Every function, private helpers included, takes the value it acts on first and the namespace and principal by keyword, so the change leaves one order in the codebase (decided with the user on 2026-10-16).
  The exported `resolve_path` follows the same order, `resolve_path(path, *, cwd)` (decided with the user on 2026-10-16).
- The internal audit helper for a permission change takes `grantor_id` and `grantee_id`, following the convention that a call with two principals names each by its role, and the `permission_change` audit event records the grantee under the detail key `grantee_id` (decided with the user on 2026-10-16).
- The demo backend follows the same naming conventions: its inspector route takes `?directory=` and returns `directory` where it used `prefix`, and its helpers take `namespace_id` where they took `ns_id` (decided with the user on 2026-10-16).
  The demo has no spec; its bundled inspector UI changed with the route.

## Placement

It follows spec-outcomes-not-call-paths, whose deltas copy requirements that state signatures, so this change edits the reworded text once.
It precedes operation-telemetry, so that tracing and its coverage tests are written against the final signatures, and operation-journal, so that the journal's new public methods follow the rule from the start.
