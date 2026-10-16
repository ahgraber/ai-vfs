"""Native text-search candidate contract checks shared by the SQLite and Postgres suites.

Each ``check_*`` coroutine takes an initialized, empty relational metadata store whose
``native_text_search()`` is available, and asserts one scenario of storage
``NativeTextSearchStorage`` or search ``NativeTextSearchCapability``.  Candidate batches
start at a position inclusively, so a walk resumes at the last candidate of the previous
batch and drops it.

``check_page_work_bounded_by_candidates`` and ``check_straggler_between_pages_fails_loud``
instead take an initialized ``VFS`` over such a store and drive the scenario through
``VFS.search``; the first also takes ``monkeypatch`` to install its counting spies.
"""

from __future__ import annotations

import random
from typing import Any

from hypothesis import strategies as st
import pytest
from tests.bulk_seed import seed_files
from tests.paging_properties import page_all
from tests.store_collection_contract import NS, put_file, read_rules, walk_pages
from tests.store_probes import count_blob_reads, set_search_meta
from tests.vfs_world import self_admin
from ulid import ULID

from vfs.errors import ReindexRequiredError
from vfs.models import FullTextMatchMode, Permission, SearchType, VersionMeta
from vfs.vfs import VFS


async def _index(store: Any, *, path: str, content_hash: str, text: str, params_hash: str | None = None, ns: str = NS):
    """Create a file at ``path`` holding ``content_hash`` and index ``text`` for that content."""
    nts = store.native_text_search()
    await put_file(store, path=path, content_hash=content_hash, ns=ns)
    await nts.index_text(
        version_id=str(ULID()), content_hash=content_hash, params_hash=params_hash or nts.params_hash, text=text
    )


async def _walk(fetch: Any, *, key: Any, bound: int) -> list[list[Any]]:
    """Read candidate batches to the end, each batch starting at the last candidate of the previous one."""
    batches: list[list[Any]] = []
    start_at = None
    while True:
        batch = await fetch(start_at=start_at, bound=bound)
        assert len(batch) <= bound
        if batches:
            assert batch[:1] == batches[-1][-1:], "a batch starts at the previous batch's last candidate"
        batches.append(batch)
        if len(batch) < bound:
            return batches
        start_at = key(batch[-1])
        assert len(batches) <= 1 + 10_000 // max(bound - 1, 1), "the walk makes progress"


def _shuffled(count: int) -> list[int]:
    """Return ``range(count)`` in a fixed shuffled order.

    Seeding out of key order keeps a store's insertion order from standing in for the
    ``ORDER BY`` a check asserts.
    """
    return random.Random(count).sample(range(count), count)


def _distinct(batches: list[list[Any]]) -> list[Any]:
    """Return the candidates of a walk with each batch's repeated boundary candidate removed."""
    return [candidate for index, batch in enumerate(batches) for candidate in (batch[1:] if index else batch)]


async def _index_regex_corpus(store: Any) -> None:
    """Index 1,000 contents under ``/r/`` that hold ``needle`` and one that does not."""
    for i in _shuffled(1000):
        await _index(store, path=f"/r/{i:04}.txt", content_hash=f"c{i:04}", text=f"line one\nneedle {i}\n")
    await _index(store, path="/r/other.txt", content_hash="d0000", text="haystack only\n")


async def check_regex_candidates_batched_in_stable_order(store: Any) -> None:
    """RegexCandidatesBatchedInStableOrder: 1,000 admitted contents, batch bound 100."""
    await _index_regex_corpus(store)
    rules = read_rules()
    nts = store.native_text_search()

    batches = await _walk(
        lambda *, start_at, bound: nts.regex_candidates(
            namespace_id=NS, scope="/r/", literal="needle", read_rules=rules, start_at=start_at, limit=bound
        ),
        key=lambda candidate: candidate[0],
        bound=100,
    )

    candidates = _distinct(batches)
    assert [content_hash for content_hash, _ in candidates] == [f"c{i:04}" for i in range(1000)]
    assert all(text == f"line one\nneedle {int(content_hash[1:])}\n" for content_hash, text in candidates)


async def check_regex_candidates_without_literal_admit_every_content(store: Any) -> None:
    """A REGEX candidate query without a mandatory literal admits every visible content in scope."""
    await _index_regex_corpus(store)
    nts = store.native_text_search()

    rules = read_rules()

    everything = await nts.regex_candidates(namespace_id=NS, scope="/r/", literal=None, read_rules=rules, limit=2000)
    batches = await _walk(
        lambda *, start_at, bound: nts.regex_candidates(
            namespace_id=NS, scope="/r/", literal=None, read_rules=rules, start_at=start_at, limit=bound
        ),
        key=lambda candidate: candidate[0],
        bound=100,
    )

    assert len(everything) == 1001
    assert _distinct(batches) == everything
    assert [content_hash for content_hash, _ in everything] == sorted(content_hash for content_hash, _ in everything)


async def check_literal_free_regex_pages_across_candidate_batches(vfs: VFS) -> None:
    """A REGEX pattern with no mandatory literal pages over more candidate contents than one batch.

    150 contents hold one matching line each, and a page of 100 needs more candidates than
    the pipeline reads in one batch, so the page walks the "every visible content" candidate
    query across batches.
    """
    ns, admin = await self_admin(
        vfs,
        operations={"admin", "read", "write"},
        admin_name="literal-free-admin",
        namespace_name="literal-free-namespace",
    )
    nts = vfs._meta.native_text_search()
    contents = {f"/n/{i:03}.txt": f"literal-free-{i:03}" for i in range(150)}
    for i, content_hash in enumerate(contents.values()):
        await nts.index_text(
            version_id=str(ULID()), content_hash=content_hash, params_hash=nts.params_hash, text=f"line {i}"
        )
    await seed_files(vfs._meta, namespace_id=ns.id, paths_to_hashes=contents, indexed=True)

    pages, _ = await page_all(
        lambda **kw: vfs.search(
            "[0-9]+", namespace_id=ns.id, scope="/n/", search_type=SearchType.REGEX, principal_id=admin.id, **kw
        ),
        page_size=100,
    )

    paths = [result.path for page in pages for result in page.items]
    assert sorted(paths) == sorted(contents)
    assert len(paths) == len(set(paths)) == 150


async def check_fulltext_candidates_paged_in_rank_order(store: Any) -> None:
    """FulltextCandidatesPagedInRankOrder: 300 matching contents with tied scores, page bound 100."""
    texts = ["alpha beta gamma", "alpha delta", "beta epsilon zeta eta"]
    for i in _shuffled(300):
        await _index(store, path=f"/f/{i:03}.txt", content_hash=f"c{i:03}", text=texts[i % 3])
    await _index(store, path="/f/none.txt", content_hash="d000", text="omega")
    rules = read_rules()
    nts = store.native_text_search()

    batches = await _walk(
        lambda *, start_at, bound: nts.fulltext_candidates(
            namespace_id=NS,
            scope="/f/",
            query="alpha beta",
            match_mode=FullTextMatchMode.ANY,
            read_rules=rules,
            start_at=start_at,
            limit=bound,
        ),
        key=lambda candidate: (candidate[1], candidate[0]),
        bound=100,
    )

    candidates = _distinct(batches)
    assert sorted(content_hash for content_hash, _ in candidates) == [f"c{i:03}" for i in range(300)]
    assert candidates == sorted(candidates, key=lambda candidate: (-candidate[1], candidate[0]))
    assert len({score for _, score in candidates}) < len(candidates), "the corpus has tied scores"


#: Documents over a two-word vocabulary, so many share a score.
FULLTEXT_TIE_TEXTS = st.lists(
    st.lists(st.sampled_from(["alpha", "beta"]), min_size=1, max_size=3).map(" ".join), min_size=1, max_size=25
)


async def check_fulltext_walk_matches_one_shot(
    store: Any, *, texts: list[str], mode: FullTextMatchMode, bound: int
) -> None:
    """FulltextCandidatesPagedInRankOrder over one drawn corpus: a batched walk equals one ranked read.

    Each call seeds a fresh namespace in shuffled order, so one store serves every example.
    """
    ns = f"ns-{ULID()}"
    for i in _shuffled(len(texts)):
        await _index(store, path=f"/t/{i:02}.txt", content_hash=f"{ns}-{i:02}", text=texts[i], ns=ns)
    rules = read_rules()
    nts = store.native_text_search()

    one_shot = await nts.fulltext_candidates(
        namespace_id=ns, scope="/t/", query="alpha beta", match_mode=mode, read_rules=rules, limit=1000
    )
    batches = await _walk(
        lambda *, start_at, bound: nts.fulltext_candidates(
            namespace_id=ns,
            scope="/t/",
            query="alpha beta",
            match_mode=mode,
            read_rules=rules,
            start_at=start_at,
            limit=bound,
        ),
        key=lambda candidate: (candidate[1], candidate[0]),
        bound=bound,
    )

    assert one_shot == sorted(one_shot, key=lambda candidate: (-candidate[1], candidate[0]))
    assert _distinct(batches) == one_shot


async def _index_scope_corpus(store: Any) -> list[Permission]:
    """Index ``needle`` contents under ``/v/`` and return read rules that hide ``/v/hidden/``.

    Visible: ``c-seen`` and ``c-shared`` directly under ``/v/``, ``c-nested`` below it. Not
    visible: ``c-hidden`` under the hidden prefix, ``c-other-ns`` in another namespace, and
    ``c-old``, a version that ``c-new`` replaced.
    """
    await _index(store, path="/v/seen.txt", content_hash="c-seen", text="needle seen")
    await _index(store, path="/v/deep/nested.txt", content_hash="c-nested", text="needle nested")
    await _index(store, path="/v/hidden/secret.txt", content_hash="c-hidden", text="needle hidden")
    await _index(store, path="/v/shared.txt", content_hash="c-shared", text="needle shared")
    await _index(store, path="/v/hidden/shared.txt", content_hash="c-shared", text="needle shared")
    await _index(store, path="/v/elsewhere.txt", content_hash="c-other-ns", text="needle other", ns="ns2")
    replaced = await put_file(store, path="/v/replaced.txt", content_hash="c-old")
    await store.native_text_search().index_text(
        version_id=str(ULID()),
        content_hash="c-old",
        params_hash=store.native_text_search().params_hash,
        text="needle old",
    )
    await store.put_version(
        version=VersionMeta(
            id=str(ULID()),
            file_id=replaced.id,
            namespace_id=NS,
            version_number=2,
            content_hash="c-new",
            size=1,
            created_at=replaced.created_at,
            created_by="p1",
        )
    )
    return read_rules(denied=("/v/hidden/",))


async def check_candidates_limited_to_visible_scope(store: Any) -> None:
    """CandidatesLimitedToVisibleScope: other namespaces, hidden prefixes, and old versions add no candidates."""
    rules = await _index_scope_corpus(store)
    nts = store.native_text_search()

    regex = await nts.regex_candidates(namespace_id=NS, scope="/v/", literal="needle", read_rules=rules, limit=100)
    fulltext = await nts.fulltext_candidates(
        namespace_id=NS, scope="/v/", query="needle", match_mode=FullTextMatchMode.ALL, read_rules=rules, limit=100
    )

    assert sorted(content_hash for content_hash, _ in regex) == ["c-nested", "c-seen", "c-shared"]
    assert sorted(content_hash for content_hash, _ in fulltext) == ["c-nested", "c-seen", "c-shared"]


async def check_candidates_limited_to_parent_dir(store: Any) -> None:
    """A candidate query with ``parent_dir`` admits only the visible contents of that directory's own files."""
    rules = await _index_scope_corpus(store)
    nts = store.native_text_search()

    direct = await nts.regex_candidates(
        namespace_id=NS, scope="/v/", literal="needle", read_rules=rules, parent_dir="/v/", limit=100
    )

    assert sorted(content_hash for content_hash, _ in direct) == ["c-seen", "c-shared"]


async def check_candidates_prefer_serving_profile_and_accept_previous(store: Any) -> None:
    """MigrationInProgressServesBothProfiles at store level: one row per content, serving text first."""
    nts = store.native_text_search()
    await store.set_index_profile(provider_key=nts.provider_key, serving="p2", accepted={"p1", "p2"})
    await _index(store, path="/m/both.txt", content_hash="c-both", text="needle previous", params_hash="p1")
    await nts.index_text(version_id=str(ULID()), content_hash="c-both", params_hash="p2", text="needle serving")
    await _index(store, path="/m/old.txt", content_hash="c-old", text="needle previous", params_hash="p1")
    rules = read_rules()

    regex = await nts.regex_candidates(namespace_id=NS, scope="/m/", literal="needle", read_rules=rules, limit=100)
    fulltext = await nts.fulltext_candidates(
        namespace_id=NS, scope="/m/", query="needle", match_mode=FullTextMatchMode.ALL, read_rules=rules, limit=100
    )

    assert regex == [("c-both", "needle serving"), ("c-old", "needle previous")]
    assert sorted(content_hash for content_hash, _ in fulltext) == ["c-both", "c-old"]


async def check_accepted_params_hashes_follow_the_profile(store: Any) -> None:
    """Accepted profiles are the serving profile plus the previous ones, or the default without a profile."""
    nts = store.native_text_search()
    steps = [
        (None, {nts.params_hash}),
        (("p2", set()), {"p2"}),
        (("p2", {"p1"}), {"p1", "p2"}),
        (("p2", {"p1", "p2"}), {"p1", "p2"}),
    ]
    for profile, expected in steps:
        if profile is not None:
            serving, accepted_before = profile
            await store.set_index_profile(provider_key=nts.provider_key, serving=serving, accepted=accepted_before)
        accepted = await nts.accepted_params_hashes()
        assert isinstance(accepted, set), f"after profile {profile}"
        assert accepted == expected, f"after profile {profile}"


async def check_page_work_bounded_by_candidates(
    vfs: VFS, *, monkeypatch: pytest.MonkeyPatch, search_type: SearchType
) -> None:
    """RegexPageWorkBoundedByCandidates, StoredTextReadsBoundedByCandidates over ``vfs``'s native store.

    10,000 fresh-indexed files; the query admits 5 contents.  The first REGEX or FULLTEXT
    page (limit=2) reads no blob, and the candidates and occurrence rows it examines number
    about 5, not 10,000.
    """
    ns, admin = await self_admin(
        vfs, operations={"admin", "read", "write"}, admin_name="bounded-admin", namespace_name="bounded-namespace"
    )
    nts = vfs._meta.native_text_search()
    await nts.index_text(
        version_id=str(ULID()), content_hash="filler-hash", params_hash=nts.params_hash, text="filler line"
    )
    matching = {f"/match-{i}.txt": f"match-hash-{i}" for i in range(5)}
    for i, content_hash in enumerate(matching.values()):
        await nts.index_text(
            version_id=str(ULID()), content_hash=content_hash, params_hash=nts.params_hash, text=f"xyzzy {i}"
        )
    await seed_files(
        vfs._meta,
        namespace_id=ns.id,
        paths_to_hashes={f"/filler-{i:05}.txt": "filler-hash" for i in range(9_995)},
        indexed=True,
    )
    await seed_files(vfs._meta, namespace_id=ns.id, paths_to_hashes=matching, indexed=True)
    candidates_read, occurrences_read = [], []
    candidate_query = "regex_candidates" if search_type == SearchType.REGEX else "fulltext_candidates"
    original_candidates, original_occurrences = getattr(nts, candidate_query), nts.visible_occurrences

    async def count_candidates(**kwargs):
        rows = await original_candidates(**kwargs)
        candidates_read.append(len(rows))
        return rows

    async def count_occurrences(**kwargs):
        rows, has_more = await original_occurrences(**kwargs)
        occurrences_read.append(len(rows))
        return rows, has_more

    monkeypatch.setattr(nts, candidate_query, count_candidates)
    monkeypatch.setattr(vfs._meta, "native_text_search", lambda: nts)
    monkeypatch.setattr(nts, "visible_occurrences", count_occurrences)
    blob_reads = count_blob_reads(vfs, monkeypatch=monkeypatch)

    query = r"xyzzy \d" if search_type == SearchType.REGEX else "xyzzy"
    page = await vfs.search(
        query, namespace_id=ns.id, scope="/", search_type=search_type, principal_id=admin.id, limit=2
    )

    assert len(page.items) == 2
    assert page.next_cursor is not None
    assert len(blob_reads) == 0
    assert sum(candidates_read) <= 5
    assert sum(occurrences_read) <= 5


async def check_straggler_between_pages_fails_loud(vfs: VFS, *, search_type: SearchType) -> None:
    """StragglerBetweenPagesFailsLoud: a straggler that appears after page 1 fails page 2 of a native search."""
    ns, admin = await self_admin(
        vfs, operations={"admin", "read", "write"}, admin_name="straggler-admin", namespace_name="straggler-namespace"
    )
    for index in range(3):
        await vfs.write(f"/f{index}.txt", namespace_id=ns.id, data=b"needle\n", principal_id=admin.id)
    first = await vfs.search(
        "needle", namespace_id=ns.id, scope="/", search_type=search_type, principal_id=admin.id, limit=1
    )
    assert first.next_cursor is not None

    straggler = await vfs._meta.get_file(namespace_id=ns.id, path="/f2.txt")
    await set_search_meta(vfs._meta, version_id=straggler.current_version_id, search_meta={})

    with pytest.raises(ReindexRequiredError):
        await vfs.search(
            "needle",
            namespace_id=ns.id,
            scope="/",
            search_type=search_type,
            principal_id=admin.id,
            limit=1,
            cursor=first.next_cursor,
        )


async def check_visible_occurrences_paged(store: Any) -> None:
    """VisibleOccurrencesPaged: one content at 250 visible and 50 hidden paths, bound 100 -> 100, 100, 50."""
    nts = store.native_text_search()
    visible = [f"/o/{i:03}.txt" for i in range(250)]
    for path in reversed(visible):
        await put_file(store, path=path, content_hash="hv")
    for i in range(50):
        await put_file(store, path=f"/o/hidden/{i:02}.txt", content_hash="hv")
    await put_file(store, path="/o/other.txt", content_hash="hz")
    rules = read_rules(denied=("/o/hidden/",))

    pages = await walk_pages(
        lambda **kw: nts.visible_occurrences(
            namespace_id=NS, scope="/o/", content_hashes=["hv"], read_rules=rules, **kw
        ),
        key=lambda item: (item[1].content_hash, item[0].path),
        limit=100,
    )

    assert [len(page) for page in pages] == [100, 100, 50]
    assert [meta.path for page in pages for meta, _ in page] == visible


async def check_visible_occurrences_byte_order(store: Any) -> None:
    """Occurrences page in ``(content_hash, path)`` order, paths in byte order, one entry per page.

    PathOrderIsByteOrder within one content hash.  The paths of the other two hashes sort
    opposite to their hashes (``hu`` at the greatest path, ``hw`` at the least), so an order
    or an ``after`` key on the path alone returns them in the wrong place or skips them.
    """
    nts = store.native_text_search()
    for path in ("/v/a.txt", "/v/B.txt", "/v/_x.txt", "/v/é.txt"):
        await put_file(store, path=path, content_hash="hv")
    await put_file(store, path="/v/ü.txt", content_hash="hu")
    await put_file(store, path="/v/0.txt", content_hash="hw")

    pages = await walk_pages(
        lambda **kw: nts.visible_occurrences(namespace_id=NS, scope="/v/", content_hashes=["hu", "hv", "hw"], **kw),
        key=lambda item: (item[1].content_hash, item[0].path),
        limit=1,
    )

    assert [(version.content_hash, meta.path) for page in pages for meta, version in page] == [
        ("hu", "/v/ü.txt"),
        ("hv", "/v/B.txt"),
        ("hv", "/v/_x.txt"),
        ("hv", "/v/a.txt"),
        ("hv", "/v/é.txt"),
        ("hw", "/v/0.txt"),
    ]


async def check_count_stragglers_respects_parent_dir(store: Any) -> None:
    """A stale descendant is counted only when ``parent_dir`` is absent."""
    nts = store.native_text_search()
    await put_file(store, path="/src/deep/stale.py")
    rules = read_rules()

    recursive = await nts.count_search_stragglers(
        namespace_id=NS, scope="/src/", read_rules=rules, accepted_params_hashes={"p1"}
    )
    direct = await nts.count_search_stragglers(
        namespace_id=NS, scope="/src/", read_rules=rules, accepted_params_hashes={"p1"}, parent_dir="/src/"
    )

    assert recursive == 1
    assert direct == 0


async def check_count_stragglers_ignores_hidden_files(store: Any) -> None:
    """InvisiblePruning: a stale file the read rules hide is not counted as a straggler."""
    nts = store.native_text_search()
    await put_file(store, path="/src/secret/stale.py")

    visible = await nts.count_search_stragglers(
        namespace_id=NS, scope="/src/", read_rules=read_rules(), accepted_params_hashes={"p1"}
    )
    hidden = await nts.count_search_stragglers(
        namespace_id=NS, scope="/src/", read_rules=read_rules(denied=("/src/secret/",)), accepted_params_hashes={"p1"}
    )

    assert (visible, hidden) == (1, 0)


async def check_count_stragglers_matches_freshness(store: Any) -> None:
    """StragglerCountMatchesFreshness: two fresh, one missing, one drifted, one retired profile, one unsupported -> 3."""
    nts = store.native_text_search()

    async def file_with(path: str, *, artifact: dict | None) -> None:
        search_meta = None if artifact is None else {nts.provider_key: artifact}
        await put_file(store, path=path, content_hash=f"c{path}", search_meta=search_meta)

    def artifact(path: str, *, status: str = "ready", content_hash: str | None = None, params_hash: str = "") -> dict:
        return {
            "status": status,
            "content_hash": content_hash or f"c{path}",
            "params_hash": params_hash or nts.params_hash,
        }

    await file_with("/f/fresh1.txt", artifact=artifact("/f/fresh1.txt"))
    await file_with("/f/fresh2.txt", artifact=artifact("/f/fresh2.txt"))
    await file_with("/f/missing.txt", artifact=None)
    await file_with("/f/drifted.txt", artifact=artifact("/f/drifted.txt", content_hash="c-older-content"))
    await file_with("/f/retired.txt", artifact=artifact("/f/retired.txt", params_hash="retired-profile"))
    await file_with("/f/binary.bin", artifact=artifact("/f/binary.bin", status="unsupported"))

    count = await nts.count_search_stragglers(
        namespace_id=NS, scope="/f/", read_rules=read_rules(), accepted_params_hashes={nts.params_hash}
    )

    assert count == 3
