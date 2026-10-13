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

## User Stories

### Story: calls-name-their-values

As a builder who embeds ai-vfs, I want every value after the first to be named at the call, so that a swapped source and destination, or any other pair of same-type values, is refused with a `TypeError` instead of moving or writing the wrong file.

Ladders to the north star's design principle 2, "Trust is built in": the builder hands write access to an agent through code they write, and a misbound call acts on a file nobody intended.

### Story: store-contract-by-name

As an author of a metadata store, blob store, or execution provider, I want the VFS to pass every argument after the first by name, so that an implementation whose parameters are in a different order from the protocol still receives each value under its name, and one with a wrong name fails on its first call.

Ladders to the north star's design principle 4, "Portable and embeddable": one contract holds across backends only if an implementation cannot receive a value in the wrong parameter.

## Scope

**In scope:**

- The rule: a function or method takes at most one positional parameter, its first; every other parameter is keyword-only.
- The exemption: a function whose caller is code this project does not own keeps the signature that caller uses.
  Examples are Python data-model methods (`__exit__`), the just-bash filesystem interface and command objects, the Monty `AbstractOS` adapter, the verbs injected into the sandbox, and callbacks registered with a third-party library.
- `VFS` methods that a `Session` method mirrors take the path (or source path, query, or code) first and `namespace_id` and `principal_id` by keyword, so `vfs.read("/a.md", namespace_id=ns, principal_id=p)` and `session.read("/a.md")` have the same form.
- Affected capabilities, in build-dependency order: storage (the `MetadataStore` and `BlobStore` protocols and their stores), versioning (the retention queries of the `MetadataStore` protocol), file-operations (`VFS` and the rule itself), access-control, session, and execution.
- The VFS passes every argument after the first to a store, capability, or provider by name.
- Constructors of the classes that the `vfs` package exports, such as `Session`, and every dataclass (`kw_only=True`).
- Internal functions, methods, and class constructors across `src/` and `demo/backend/`, checked by ruff `PLR0917`.
- Every call site in `src/`, `tests/`, `demo/`, `notebooks/`, and the docs site.
- The spec states the rule once, in file-operations `KeywordOnlyArguments`.
  The storage and execution protocol requirements refer to it.
  Requirements that only cite a method drop its restated signature; requirements that define a protocol member show the new form.
- The `AGENTS.md` rule, rewritten to this line and to the exemption by caller.
- A breaking-change entry in the CHANGELOG with the migration for callers and store and provider authors.

**Out of scope:**

- Positional-only markers (`/`).
  The rule names which parameters are keyword-only; it does not stop a caller from naming the first parameter.
- Reordering parameters other than the `VFS` methods that `Session` mirrors.
  Store protocol methods keep their order: the first parameter stays first, and the rest become keyword-only.
- Renaming parameters.
  Keyword-only makes parameter names part of the public contract, so a rename after this change is a breaking change.
  This change keeps the current names.
- Test functions and pytest fixtures.
  The exemption covers them, because pytest calls them and passes fixtures by name.
  Test helpers that the tests call follow the rule.

## Consequences for callers

- `VFS` calls change order and name the namespace and principal: `vfs.read("/a.md", namespace_id=ns, principal_id=p)`, `vfs.move("/a.md", dst="/b.md", namespace_id=ns, principal_id=p)`, `vfs.execute(code, namespace_id=ns, principal_id=p, provider_name="monty")`.
  Every old call fails with `TypeError` instead of binding silently: it either passes two values by position, or passes the namespace first and names the path, which gives `path` two values.
- `Session` calls keep the path first and name the rest: `session.read("/a.md")`, `session.write("/a.md", content=b"text")`, `session.move("/a.md", dst="/b.md")`, `session.rollback("/a.md", target_version=2)`.
- Construction names everything after the first argument: `Session(vfs, namespace_id=ns, principal_id=p)`, `ResourceLimits(timeout_seconds=10)`.
- A store or provider author keeps the protocol's first parameter positional and declares the rest keyword-only, with the protocol's names.
- The package version is `0.1.0` and no release exists, so the change ships without deprecation shims.
  `AGENTS.md` requires a migration plan and deprecation schedule only after the first MINOR release.

## Approach

- Change signatures in build-dependency order: dataclasses, protocols and stores, the search pipeline, `VFS`, `Session`, execution, and the demo.
  Update each layer's call sites and tests with it, so the suite passes after each group.
- The scenarios cover the cases the rule names: the first argument by position, an optional argument refused by position, a second required argument refused by position, the namespace refused in first position on `VFS`, and a constructor.
- Internal functions are not in the spec.
  `AGENTS.md` states the rule for them, and ruff `PLR0917` checks it.
- Measured on 2026-10-12 with ruff `PLR0917` (`max-positional-args = 1`), which checks exactly this rule: 270 functions in `src/` and `demo/backend/` have more than one positional parameter.
  `vfs.py` and `just_bash_provider.py` have 39 each; most in `just_bash_provider.py` fall under the exemption.

## Resolved Questions

- The line is at most one positional parameter, the first (decided with the user on 2026-10-12).
  It replaces a draft line that made every argument keyword-only once a function required two, after an adversarial review found that line stricter than Python practice and uneven across sibling methods.
- `VFS` methods that `Session` mirrors take the path first, with `namespace_id` and `principal_id` by keyword (decided with the user on 2026-10-12).
- Internal functions and methods follow the rule (decided with the user on 2026-10-12).
- ruff `PLR0917` checks the rule as a low-urgency trial; the project reassesses the check if meeting it becomes a burden (decided with the user on 2026-10-12).
- The spec states the general rule, replacing the optional-arguments rule (decided with the user on 2026-10-12).
- The exemption covers a function whose caller is code this project does not own, and `AGENTS.md` states it that way (decided with the user on 2026-10-12).

## Placement

It follows spec-outcomes-not-call-paths, whose deltas copy requirements that state signatures, so this change edits the reworded text once.
It precedes operation-telemetry, so that tracing and its coverage tests are written against the final signatures, and operation-journal, so that the journal's new public methods follow the rule from the start.
