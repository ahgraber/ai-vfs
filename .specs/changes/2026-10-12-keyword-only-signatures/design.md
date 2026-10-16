# Design: Keyword-only signatures

## Context

The `AGENTS.md` rule makes parameters keyword-only, and the user decided on 2026-10-12 that it covers internal functions as well as the public surface.
The baseline makes only optional arguments keyword-only.

An adversarial review on 2026-10-12 tested a stricter draft line (every argument keyword-only once a function requires two).
It found that line stricter than Python practice, uneven across sibling methods, and costly where swaps already fail at the call.
The user chose the line in `OneLeadingPositional` instead.

The package is at version `0.1.0` and has no release, so a breaking change needs no deprecation schedule.
The project runs no type checker, so the test suite is the main way to find a call that still passes values by position.

Six of the delta requirements are copies of the text that spec-outcomes-not-call-paths writes: `OperationGranularity`, `SessionProxiesVFS`, `ExecutionProtocol`, `FsPortContract`, `FsOperationsFactory`, and `VfsExecutePermission`.
That change has not been applied, so its text can still change before it syncs.

## Decisions

### Decision: OneLeadingPositional

**Chosen:** A function or method takes at most one positional parameter, its first; every other parameter is keyword-only.
The first parameter may be required or optional.
"At most one" includes none: `SourceAndDestinationByName` and `ProtocolsTakeKeywordsOnly` name the functions that take no argument by position.

**Rationale:** This is the common Python form for a verb with options, such as `subprocess.run(args, *, ...)` and `json.dumps(obj, *, ...)`.
Every method then has one predictable call form: only the first value may be unnamed.
It closes the silent swaps this codebase has, because every swappable pair has its second member after the first position: `move` and `copy` (`src`, `dst`), and the store's `rename_file`, `rename_prefix`, and `restore_from_trash`.
The subject that takes the positional slot is a reviewer's judgment, but a wrong choice only makes a call read worse: with at most one positional parameter, no pair can bind silently, so the contradiction that sank the role-based line does not return.
The ruff rule `PLR0917` with `max-positional-args = 1` reports exactly this line, so an audit needs no project code (`InternalsCheckedByReview`).

**Alternatives considered:**

- Every argument keyword-only once a function requires two (the first draft): `session.write(path=..., content=...)` and `vfs.create_namespace(display_name=..., created_by=...)` while `session.read("/a.md")` and `vfs.create_principal("admin", ...)` stay positional; the call form depends on whether the second parameter has a default, and the rule needs a bespoke check because ruff counts positional parameters only.
- A role-based line (the subject positional, any parameter that could be swapped with a neighbor keyword-only): needs a judgment per method about which swaps are refused, and the same judgment led to a contradiction for `move(namespace_id, src, dst)` in the protocol-surface-cleanup change.
- Keep optional-only and add keyword-only for the known pairs: smallest change, but leaves no rule a reviewer can apply to new code.

### Decision: VfsLeadsWithThePath

**Chosen:** Each `VFS` method that a `Session` method mirrors takes the same positional parameter as the `Session` method (the path, the query, or the code), and takes `namespace_id` and `principal_id` by keyword: `read(path, *, namespace_id, principal_id, version_number=None)`, `move(*, src, dst, namespace_id, principal_id, replace=False)`.

**Rationale:** Under `OneLeadingPositional`, the first parameter is the one a caller may leave unnamed, so it should be the value the call is about.
A namespace is context, like the principal; the path names what the call acts on.
With the path first, `vfs.read("/a.md", namespace_id=ns, principal_id=p)` and `session.read("/a.md")` read the same way.
The reorder cannot rebind an old call silently: an old call passes the namespace first and the path second, by position or by name, so it either has two positional values or gives `path` two values, and both raise `TypeError`.

**Alternatives considered:**

- Keep the namespace first: `vfs.read(ns, path="/a.md", principal_id=p)` leaves the least informative value unnamed and keeps two call forms for one operation.

### Decision: ContextByKeyword

**Chosen:** Every function, public or private, that takes a namespace or principal identifier and another value it acts on takes that value first and `namespace_id` and `principal_id` by keyword: `_require_perm(path, *, namespace_id, principal_id, operation)`, `_search_scope_predicates(scope, *, namespace_id, ...)`.
A function that takes a source and a destination takes both by keyword, as in `SourceAndDestinationByName`.
A function that builds a key from the namespace and other identifiers takes no argument by position, as the protocols do (`ProtocolsTakeKeywordsOnly`).
A function whose subject is the namespace keeps `namespace_id` first: `VFS.reindex(namespace_id, *, scope="/")`, whose scope is optional, and the tier GC, whose subject is one namespace or, given `None`, every namespace.
The same order applies to other context: `resolve_path(path, *, cwd)` takes the path first and the working directory by keyword, unlike `posixpath.join(base, path)`, because the name `cwd=` at the call carries what the base-first position would.
The user decided this on 2026-10-16.

**Rationale:** The change leaves one order in the codebase.
`VfsLeadsWithThePath` orders the public methods; a private helper in the old order, such as `_require_perm(principal_id, *, namespace_id, path, operation)`, reads differently from the `require_permission(path, *, namespace_id, principal_id, operation)` that calls it, and a reader learns two conventions.

**Alternatives considered:**

- Order only the public methods: the rule allows any first parameter, but the private helpers keep the namespace-first order the change removes from the public surface.

### Decision: SourceAndDestinationByName

**Chosen:** `copy` and `move` on `VFS` and `Session` take both `src` and `dst` by keyword: `session.move(src="/a.md", dst="/b.md")`.
The user decided this on 2026-10-15.

**Rationale:** A source and a destination have equal standing, so leaving one unnamed (`copy("/a", dst="/b")`) reads lopsided.
Their swap is the harm the `calls-name-their-values` story names: `move` with the two exchanged and `replace=True` overwrites the wrong file.
The convention for their order is clear; the risk is a slip, not an ambiguity, and naming both refuses the slip.
The injected shell verbs keep their shell-style positional arguments under `ExemptionByCaller`, so sandboxed code is unaffected.
The signature pins in `tests/unit/test_protocol_surface.py` check the zero-positional form, which ruff `PLR0917` cannot tell from a one-positional one.

**Alternatives considered:**

- `copy(src, *, dst)`: follows `OneLeadingPositional` mechanically, but names only one of two equal values.
- `copy(src, dst, *, ...)`, as `shutil.copy` and `os.rename` do: keeps the swap this change exists to refuse, and returns to where the protocol-surface-cleanup change left `src` and `dst`.

### Decision: ProtocolsTakeKeywordsOnly

**Chosen:** Every method of a protocol that stores and providers implement takes every parameter by keyword: `MetadataStore`, `BlobStore`, the `NativeTextSearch` capability, `ExecutionProvider`, and the FS-port.
For example `get_file(*, namespace_id, path)`, `put(*, content_hash, data)`, `execute(*, code, fs_ops, fs_port, resource_limits)`, and `read(*, path)`.
The FS-port methods that refuse an operation (`symlink`, `readlink`, `chmod`, `utime`) declare `(self, *, path)`.
Parameter order does not change; with every parameter keyword-only it is not part of the contract.
The VFS and the sandbox adapters pass every argument by name.
A test checks that no protocol method takes a parameter by position.
The user decided this on 2026-10-15, replacing the decision that store methods keep their first parameter positional.

**Rationale:** Many store methods look a value up by a composite key, such as a file by `(namespace_id, path)` or a permission by principal, namespace, and path; no part of the key is the subject, so leaving one part unnamed is arbitrary.
Python practice offers both orders for such keys (`configparser.get(section, option)` against `re.search(pattern, string)`), so convention does not settle it; the closest storage precedent, the boto3 clients, refuses positional arguments outright.
Keyword-only names fix the identifier vocabulary (`namespace_id`, `file_id`, `content_hash`) that every implementation shares.
One rule for every protocol needs no per-method judgment, and a test checks it completely.
The calls are longer, but the VFS and the sandbox adapters write all of them.

**Alternatives considered:**

- Keep the first parameter positional, leading with the key the method looks up by, outermost scope first (`get_file(namespace_id, *, path)`): a Fable assessor recommended it on 2026-10-15 as the "scope, then item" convention; it needs the criterion written where store authors read it, and it leaves one part of a composite key unnamed.
- Lead with the path or scope, as the `VFS` does (`get_file(path, *, namespace_id)`): about a third of the namespace-scoped methods (`check_permission`, `list_search_files`, the native-search candidate queries) have no clear subject and would need the keyword-only form anyway, so it mixes two forms by per-method judgment.
- Keyword-only for the FS-port and `ExecutionProvider` excepted, as verbs on a file or on code: the rule would then depend on classifying each protocol, and the callers are this project's adapters, so the shorter calls buy little.

### Decision: ParameterNamesStandardized

**Chosen:** This change renames the parameters listed in the proposal's Scope, following four conventions:

- A `bytes` parameter is named `data`.
- A parameter that names a directory is named `directory`, or ends in `_dir` in a compound name; `scope` keeps its name, because a search root is possibly recursive.
- A call with one principal names it `principal_id`; a call with two principals names each by its role, as `grant` takes `grantor_id` and `grantee_id`.
- The identifier of a stored progress record is a `key`; a `name` is human-readable.

The user decided each rename on 2026-10-15.
On 2026-10-16 the user extended the two-principal convention to the internal audit helper for a permission change and to the event it records: the `permission_change` detail names the grantee `grantee_id`, and the grantor stays the event's `principal_id`, which every audit event uses for its acting principal.
Events written earlier keep the detail key `target_principal_id`; no code reads that key, and the package has no release, so no migration runs.
The conventions are recorded here, not in `AGENTS.md`.

**Rationale:** Keyword-only makes every parameter name part of the contract, and on the protocols every caller and every implementation writes each name; a rename after this change breaks them, and no release exists yet.
`data` is the blob store's and the FS-port's existing name for bytes, and `text` already names `str` content (`index_text`).
`directory` and `_dir` survive the posix-filesystem-semantics change, which makes directories records: "prefix" describes today's string matching, not the object.
`src` and `dst` are neutral about the object type; the method name (`rename_file`, `rename_dir`) carries it.
The audit log already records every acting principal as `principal_id`.
`dir` alone would shadow a Python builtin, which the project's ruff configuration (`A002`) flags.

**Alternatives considered:**

- Keep the names: freezes `batch` beside `limit`, `mode` beside `match_mode`, and `name` beside `key` for the same roles.
- `content` for bytes everywhere: matches `content_hash`, but the user reads `content` as text.
- `granted_by` and `granted_to`: visually distinct, but drops the `_id` suffix every other identifier has; `grantor` and `grantee` are the established pair, also used by SQL privilege views.
- Rename the model fields with the parameters: needs a schema migration for no caller-visible gain.

The injected `write` verb's code takes `content` while the execution spec states `write(path, data)`; the code changes to match the spec.

### Decision: ExemptionByCaller

**Chosen:** A function whose caller is code this project does not own keeps the signature that caller uses.
This covers:

- Python data-model methods that the interpreter calls (`__exit__`, `__eq__`, `__getitem__`).
- The just-bash filesystem interface (`_JustBashFs`) and command objects (`execute(args, ctx)`), which just-bash calls.
- The Monty `AbstractOS` adapter (`MontyVfsOS`), which pydantic-monty calls.
- The verbs injected into the sandbox (`grep(pattern, path)`, `head(path, n)`), which sandboxed code calls and which replicate shell commands.
- The demo's pydantic-ai tools, which pydantic-ai calls with `ctx` first.
- Callbacks registered with a third-party library, such as SQLAlchemy event listeners and OpenTelemetry hooks.
- pytest test functions and fixtures, which pytest calls by name.

Each exempt function carries `# noqa: PLR0917` on its `def` line.
A class constructor that this project's code calls follows the rule, including the constructors of exception classes.
The user approved this wording on 2026-10-12, and `AGENTS.md` states it.

**Rationale:** The question a reviewer can answer is who writes the call: if this project writes it, the call can name its values.
The `noqa` comment puts the exemption next to the signature it exempts.

**Alternatives considered:**

- The earlier wording ("replicates an existing interface with an identical signature"): leaves dunders, fixtures, and library callbacks to judgment on each review.

### Decision: InternalsCheckedByReview

**Chosen:** No hook or test checks the rule for internal functions.
`AGENTS.md` states the rule, and review enforces it.
The signature pins in `tests/unit/test_protocol_surface.py` check the public surface (file-operations `KeywordOnlyArguments`).
Each exempt function keeps `# noqa: PLR0917`, so an audit by hand reports only the functions that break the rule: `uv run ruff check --no-fix --preview --select PLR0917 --config 'lint.pylint.max-positional-args=1' src/vfs demo/backend`.
The user decided this on 2026-10-16, replacing a ruff `PLR0917` pre-commit hook that the change first planned as a low-urgency trial.

**Rationale:** The rule is a contract only on the public surface, and tests already pin that surface.
For internal functions the rule is a style preference.
A separate hook for one preview rule adds its own configuration, depends on a rule that can change between ruff releases, and runs only at commit time.

**Alternatives considered:**

- A second ruff hook in `.pre-commit-config.yaml` over `src/vfs` and `demo/backend`: the plan this decision replaces.
- `PLR0917` in `.ruff.toml`, with `lint.preview` and `lint.explicit-preview-rules` set so that only named preview rules run: preview mode also changes some stable rules, and the test functions that pytest calls need a per-file ignore.
- A test that runs ruff: hides a lint inside the test suite and slows it.
- An `ast`-based test with a list of exempt functions: needed only for the first draft's line, which ruff cannot express.

### Decision: RuleStatedOnce

**Chosen:** file-operations `KeywordOnlyArguments` states the rule, the public surface, the `VFS`-mirrors-`Session` shape, the source-and-destination form, and the keyword-only protocol methods.
The storage, search, and execution protocol requirements refer to it.
A requirement that only cites a method (`BatchedStat`, `PathLookup`, `PermissionCheck`, `HumanFriendlyNames`) drops its restated signature.
A requirement that defines a protocol member (`ExecutionProtocol`, `FsPortContract`, `FsOperationsFactory`, `TierBasedRetention`, `VfsExecutePermission`, `NativeTextSearchCapability`) shows the new form.

**Rationale:** One statement of the rule cannot drift between capabilities, and a restated signature in a citing requirement goes stale when the code changes.

**Alternatives considered:**

- Repeat the rule in each capability: four copies to keep in step.

### Decision: KeywordOnlyDataclasses

**Chosen:** Every dataclass in `src/vfs` and `demo/backend` declares `kw_only=True`.
Subclasses of pydantic's `BaseModel` accept keyword arguments only, so they do not change.
`VFSConfig` is a pydantic-settings `BaseSettings`, whose inherited constructor takes the settings library's options (`_env_file` and others) by position, so `VFSConfig` declares `__init__(self, **values)`.
A test walks `vfs.__all__` and checks every exported function, constructor, and public method, so a constructor inherited from a library cannot escape the rule unseen.

**Rationale:** A dataclass constructor takes one parameter per field, and a field reordering would change the meaning of a positional construction such as `ResourceLimits(30.0, None, 1000)`.
`kw_only=True` is stricter than the rule (it leaves no positional field), which suits data, and Python 3.11 (the project's minimum) supports it.

**Alternatives considered:**

- A hand-written `__init__` that keeps the first field positional: code to maintain for one unnamed value.

### Decision: NoDeprecationShims

**Chosen:** Change each signature in place, with no wrapper that accepts the old positional form.

**Rationale:** No release exists, so there are no external callers to migrate gradually, and `AGENTS.md` requires a deprecation schedule only after the first MINOR release.

**Alternatives considered:**

- A decorator that accepts positional calls with a `DeprecationWarning`: needed only after a release.

### Decision: CopiedTextRecheckedAtStart

**Chosen:** The requirements that spec-outcomes-not-call-paths rewords are copied from its delta files, not from the baseline.
The first task compares each copy with the synced baseline and copies again any requirement whose text changed.

**Rationale:** The proposal can be written before that change is applied, and the check at the start of apply catches any edit that spec-outcomes-not-call-paths makes during its own apply.

**Alternatives considered:**

- Write the deltas after the sync: delays the proposal for no gain, because the check is needed in either case.

### Decision: CallSitesFoundByTestsAndOneTypeCheck

**Chosen:** The test suite finds the call sites it executes.
For Python the tests do not execute (notebooks, branches without a test), a one-time type-checker run (`uv run ty check src demo/backend notebooks`) reports each call that passes a keyword-only argument by position.
Markdown examples in the docs site are searched by hand.
`ty` is in the `lint` dependency group (decided with the user on 2026-10-16), and no hook or CI step runs it.

**Rationale:** A positional call into a keyword-only function fails only when it runs, and a type checker reports these calls without running them.

**Alternatives considered:**

- Run the type checker in a hook or CI: a separate decision with its own cost in annotation fixes.
- Rely on `grep`: misses indirect calls such as `asyncio.to_thread(func, a, b)` and `functools.partial`.

## Architecture

The groups follow the call graph, from the protocols that other code calls to the callers at the edge.
Each group updates its own call sites and tests, so the suite passes after each group.

```text
dataclasses (models, paging, execution results and limits)
  └─ storage protocols and stores (MetadataStore, BlobStore, retention queries)
       └─ search pipeline and the NativeTextSearch capability (keyword-only)
            └─ VFS (path first) and its internal helpers (access, gc, observability)
                 └─ Session and resolve_path
                      └─ execution (ExecutionProvider, FS-port, fs_operations_for, providers)
                           └─ demo backend, notebooks, docs
```

## Risks

- **A call that the tests do not execute still passes values by position.**
  Mitigation: the one-time type-checker run (`CallSitesFoundByTestsAndOneTypeCheck`), running each notebook, and the integration and `isolate` suites.
- **An indirect caller passes positional values**, such as `asyncio.to_thread(func, a, b)` or `functools.partial`.
  Mitigation: nine such sites exist in `src/vfs` and `demo/backend`; a task reviews each one.
- **The demo agent's tool descriptions or prompts show `VFS` calls in the old order.**
  Mitigation: a task searches the demo's prompt and docstring text.
- **Parameter names become part of the public contract.**
  A later rename breaks callers.
  Mitigation: `ParameterNamesStandardized` settles the inconsistent names before the first release; the names it keeps differ on purpose (`after`, `cursor`, and `start_at` are three kinds of position; `path` and `directory` name different objects), and the CHANGELOG entry lists the renames.
- **New internal functions drift back to several positional parameters.**
  Mitigation: `AGENTS.md` states the rule, and the audit command in `InternalsCheckedByReview` reports each function that breaks it.
- **A third-party store or provider written against the old protocols fails on its first call.**
  Mitigation: the CHANGELOG entry gives the migration, and the package has no release.

## Spec Changes

The spec commit that made protocol methods keyword-only and settled parameter names, on 2026-10-15, edited these scenarios.
Each edit follows a requirement change decided with the user that day, and none narrows a guarantee: each refusal step now refuses more calls than before.

- storage `MinimalAdapterRunsEndToEnd`, `OptionalArgumentIsKeywordOnly`, `EveryArgumentByName` (was `SecondArgumentByName`), `S3AdapterRoundTrip`, and `BlobPutArgumentsByName` (was `BlobPutDataByName`): the steps name every protocol argument.
  Source: decision `ProtocolsTakeKeywordsOnly`.
- execution `ProviderReceivesArgumentsByName`, and the FS-port scenarios `FsPortMkdirRequiresWrite`, `FsPortProbeMissIsNotAnError`, `FsPortMoveKeepsHistory`, `FsPortMoveRefusesOccupiedDestination`, and `FsPortListIncludesChildDirectories`: the steps name every provider and FS-port argument.
  Source: decision `ProtocolsTakeKeywordsOnly`.
- session `CopyBothPathsResolved`: the step calls `session.copy(src=..., dst=...)`.
  Source: decision `SourceAndDestinationByName`.
- file-operations `LeadingArgumentByPosition`: the step calls `session.write("/a.md", data=...)`.
  Source: decision `ParameterNamesStandardized`.

The user approved the commit that made these edits on 2026-10-15.
