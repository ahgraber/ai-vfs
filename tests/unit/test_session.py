"""Unit tests for the Session module."""

from __future__ import annotations

import pytest
from tests import paging_properties
from tests.vfs_world import admin_and_reader, self_admin

from vfs.errors import PermissionDeniedError
from vfs.models import FullTextMatchMode, SearchType
from vfs.paging import Page
from vfs.protocols.search import FindPredicates
from vfs.session import Session, resolve_path


class TestPublicApiSurface:
    """PublicApiSurface — Session and resolve_path are importable from the top-level vfs package."""

    def test_top_level_import(self):
        import vfs
        from vfs import Session as ExportedSession, resolve_path as exported_resolve_path

        assert ExportedSession is Session
        assert exported_resolve_path is resolve_path
        assert "Session" in vfs.__all__
        assert "resolve_path" in vfs.__all__


class TestResolvePath:
    """RelativePathResolution + PathTraversalPrevention — pure path utility."""

    def test_absolute_path_unchanged(self):
        assert resolve_path("/data/file.txt", cwd="/src/") == "/data/file.txt"

    def test_relative_path_joined(self):
        assert resolve_path("utils.py", cwd="/src/") == "/src/utils.py"

    def test_dot_path_resolved(self):
        assert resolve_path("./config.py", cwd="/src/app/") == "/src/app/config.py"

    def test_dotdot_resolved(self):
        assert resolve_path("../lib.py", cwd="/src/app/") == "/src/lib.py"

    def test_dotdot_at_root_clamped(self):
        assert resolve_path("../etc/passwd", cwd="/") == "/etc/passwd"

    def test_deep_traversal_clamped(self):
        assert resolve_path("../../../../etc/passwd", cwd="/workspace/") == "/etc/passwd"

    def test_double_slash_normalized(self):
        assert resolve_path("file.py", cwd="/src//") == "/src/file.py"


class _MockVFS:
    """Minimal VFS stand-in for Session unit tests.

    Grants or denies every permission check based on ``allow``.
    """

    def __init__(self, *, allow: bool = True) -> None:
        self.allow = allow

    async def require_permission(self, path: str, *, namespace_id: str, principal_id: str, operation: str) -> None:
        if not self.allow:
            raise PermissionDeniedError(f"denied: {path}")


class TestSessionConstruction:
    """CWDState — defaults and invariants."""

    def test_default_cwd(self):
        session = Session(_MockVFS(), namespace_id="ns-1", principal_id="principal-1")
        assert session.pwd() == "/"

    @pytest.mark.asyncio
    async def test_cwd_always_absolute(self):
        """CWDIsAbsolute: pwd() begins with '/' across any sequence of cd ops, including failures."""
        denying = _MockVFS(allow=False)
        permissive = _MockVFS(allow=True)
        session = Session(permissive, namespace_id="ns-1", principal_id="principal-1")
        assert session.pwd().startswith("/")

        for target in ["/workspace/", "src/", "./sub/", "../", "/", "..", "deep/nested/path/"]:
            await session.cd(target)
            assert session.pwd().startswith("/"), f"cwd lost absolute prefix after cd({target!r})"

        # A failed cd must not invalidate the invariant.
        session._vfs = denying
        with pytest.raises(PermissionDeniedError):
            await session.cd("/forbidden/")
        assert session.pwd().startswith("/")


class TestSessionPwd:
    """PwdOperation — reflects current cwd."""

    @pytest.mark.asyncio
    async def test_pwd_returns_cwd(self):
        vfs = _MockVFS()
        session = Session(vfs, namespace_id="ns-1", principal_id="principal-1")
        await session.cd("/workspace/")
        assert session.pwd() == "/workspace/"


class TestSessionCd:
    """CdOperation — absolute, relative, dotdot, permission gating."""

    @pytest.mark.asyncio
    async def test_cd_absolute(self):
        vfs = _MockVFS()
        session = Session(vfs, namespace_id="ns-1", principal_id="principal-1")
        await session.cd("/workspace/")
        assert session.pwd() == "/workspace/"

    @pytest.mark.asyncio
    async def test_cd_relative(self):
        vfs = _MockVFS()
        session = Session(vfs, namespace_id="ns-1", principal_id="principal-1")
        await session.cd("/workspace/")
        await session.cd("src/")
        assert session.pwd() == "/workspace/src/"

    @pytest.mark.asyncio
    async def test_cd_dotdot(self):
        vfs = _MockVFS()
        session = Session(vfs, namespace_id="ns-1", principal_id="principal-1")
        await session.cd("/workspace/src/")
        await session.cd("..")
        # cd normalizes targets as directory prefixes so scoped permission grants match.
        assert session.pwd() == "/workspace/"

    @pytest.mark.asyncio
    async def test_cd_at_root_stays_root(self):
        vfs = _MockVFS()
        session = Session(vfs, namespace_id="ns-1", principal_id="principal-1")
        await session.cd("..")
        assert session.pwd() == "/"

    @pytest.mark.asyncio
    async def test_cd_permission_denied(self):
        vfs = _MockVFS(allow=False)
        session = Session(vfs, namespace_id="ns-1", principal_id="principal-1")
        with pytest.raises(PermissionDeniedError):
            await session.cd("/secret/")
        assert session.pwd() == "/"

    @pytest.mark.asyncio
    async def test_cd_updates_only_on_success(self):
        """If the permission check raises, cwd MUST NOT have been mutated."""
        vfs = _MockVFS(allow=False)
        session = Session(vfs, namespace_id="ns-1", principal_id="principal-1")
        # Move to a known location first via a permissive VFS.
        session._vfs = _MockVFS(allow=True)
        await session.cd("/workspace/")
        # Now swap to a denying VFS and attempt a failing cd.
        session._vfs = vfs
        with pytest.raises(PermissionDeniedError):
            await session.cd("/secret/")
        assert session.pwd() == "/workspace/"


class TestSessionPathsOnRealVfs:
    """RelativePathResolution and CdOperation scenarios, run through a session on a real VFS."""

    @staticmethod
    async def _session(vfs) -> tuple[Session, str, str]:
        namespace, admin, reader = await admin_and_reader(
            vfs,
            grants={"/workspace/": {"read"}, "/data/": {"read"}, "/src/": {"read", "write"}},
            namespace_name="session-paths",
        )
        return Session(vfs, namespace_id=namespace.id, principal_id=reader.id), namespace.id, admin.id

    @pytest.mark.asyncio
    async def test_dotdot_resolved(self, vfs_no_audit):
        """DotDotResolved: a write to "../config.py" from "/src/app/" lands at "/src/config.py"."""
        session, namespace_id, admin_id = await self._session(vfs_no_audit)
        await session.cd("/src/app/")

        await session.write("../config.py", data=b"settings")

        assert (
            await vfs_no_audit.read("/src/config.py", namespace_id=namespace_id, principal_id=admin_id) == b"settings"
        )

    @pytest.mark.asyncio
    async def test_absolute_path_passthrough(self, vfs_no_audit):
        """AbsolutePathPassthrough: an absolute path is used as given, whatever the cwd."""
        session, namespace_id, admin_id = await self._session(vfs_no_audit)
        await vfs_no_audit.write("/data/file.txt", namespace_id=namespace_id, data=b"x", principal_id=admin_id)
        await session.cd("/src/")

        assert (await session.stat("/data/file.txt")).path == "/data/file.txt"

    @pytest.mark.asyncio
    async def test_session_acts_as_its_principal(self, vfs_no_audit):
        """SessionProxiesVFS: every proxied file operation decides for the session's principal, not a more privileged one.

        ``execute`` and ``require_permission`` have their own principal tests.
        """
        namespace, admin, reader = await admin_and_reader(
            vfs_no_audit, grants={"/a/": {"read"}}, namespace_name="as-principal"
        )
        for path in ("/a/open.txt", "/b/secret.txt"):
            await vfs_no_audit.write(path, namespace_id=namespace.id, data=b"needle", principal_id=admin.id)
        session = Session(vfs_no_audit, namespace_id=namespace.id, principal_id=reader.id)

        assert await session.read("/a/open.txt") == b"needle"
        for denied in (session.read, session.stat, session.versions):
            with pytest.raises(PermissionDeniedError):
                await denied("/b/secret.txt")
        assert {item.path for item in (await session.list("/", recursive=True)).items} == {"/a/open.txt"}
        found = await session.search("needle", scope="/", search_type=SearchType.REGEX)
        assert {item.path for item in found.items} == {"/a/open.txt"}
        with pytest.raises(PermissionDeniedError):
            await session.write("/a/new.txt", data=b"x")
        assert set(await session.stat_many(["/a/open.txt", "/b/secret.txt"])) == {"/a/open.txt"}
        assert {item.path for item in (await session.list_children("/")).items} == {"/a/"}
        for refused in (
            session.lookup("/b/secret.txt"),
            session.delete("/b/secret.txt"),
            session.rollback("/b/secret.txt", target_version=1),
            session.copy(src="/b/secret.txt", dst="/a/copy.txt"),
            session.move(src="/b/secret.txt", dst="/a/moved.txt"),
        ):
            with pytest.raises(PermissionDeniedError):
                await refused

    @pytest.mark.asyncio
    async def test_cd_permission_denied(self, vfs_no_audit):
        """CdPermissionDenied: cd to a directory the principal may not read raises and keeps the cwd."""
        session, _, _ = await self._session(vfs_no_audit)
        await session.cd("/workspace/")

        with pytest.raises(PermissionDeniedError):
            await session.cd("/secret/")

        assert session.pwd() == "/workspace/"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("target", "expected"),
        [("/workspace/", "/workspace/"), ("src", "/workspace/src/"), ("//", None), ("//a/..", None)],
    )
    async def test_cd_stores_a_cwd_the_principal_may_read(self, vfs_no_audit, target, expected):
        """CdOperation: cd stores a cwd its principal may read, or raises and keeps the cwd.

        Resolving ``//`` twice gives ``///`` and then ``/``, so the rule on ``//`` makes the two
        spellings differ in readability, and a cd that checked the readable one and stored the
        other fails here.  For those spellings either outcome is allowed (``expected`` is None).
        """
        namespace, _, reader = await admin_and_reader(
            vfs_no_audit, grants={"/": {"read"}, "//": set()}, namespace_name="cd-stored"
        )
        session = Session(vfs_no_audit, namespace_id=namespace.id, principal_id=reader.id)
        await session.cd("/workspace/")

        if expected is not None:
            await session.cd(target)
            assert session.pwd() == expected
            return
        try:
            await session.cd(target)
        except PermissionDeniedError:
            assert session.pwd() == "/workspace/"
        else:
            await vfs_no_audit.require_permission(
                session.pwd(), namespace_id=namespace.id, principal_id=reader.id, operation="read"
            )


class TestSessionRequirePermission:
    """SessionProxiesVFS — the permission check resolves through cwd and carries the session identity."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("relative", "resolved"), [("src/a.py", "/workspace/src/a.py"), ("src/", "/workspace/src/")]
    )
    async def test_relative_path_resolved_through_cwd(self, vfs_no_audit, relative, resolved):
        """SessionRequirePermissionResolved: a relative file or directory path is decided as the VFS decides
        the path resolved against cwd, for the session's namespace and principal."""
        namespace, _, reader = await admin_and_reader(
            vfs_no_audit,
            grants={"/workspace/": {"read"}, "/workspace/src/": {"read", "write"}, "/workspace/src/b.py": set()},
            namespace_name="relative-check",
        )
        session = Session(vfs_no_audit, namespace_id=namespace.id, principal_id=reader.id)
        await session.cd("/workspace/")

        await session.require_permission(relative, operation="write")
        await vfs_no_audit.require_permission(
            resolved, namespace_id=namespace.id, principal_id=reader.id, operation="write"
        )
        with pytest.raises(PermissionDeniedError):
            await session.require_permission("a.py", operation="write")
        # A file whose rule differs from its directory's: the check decides on the file itself.
        with pytest.raises(PermissionDeniedError):
            await session.require_permission("src/b.py", operation="write")

    @pytest.mark.asyncio
    async def test_denial_propagates(self):
        """SessionProxiesVFS: a denial from ``VFS.require_permission`` reaches the session caller unchanged."""
        vfs = _MockVFS(allow=False)
        session = Session(vfs, namespace_id="ns-1", principal_id="principal-1")
        with pytest.raises(PermissionDeniedError):
            await session.require_permission("/docs/", operation="admin")

    @pytest.mark.asyncio
    async def test_operation_is_keyword_only(self):
        """SessionProxiesVFS: ``Session.require_permission(path, *, operation)`` refuses ``operation`` passed positionally."""
        session = Session(_MockVFS(), namespace_id="ns-1", principal_id="principal-1")
        with pytest.raises(TypeError):
            await session.require_permission("/docs/", "write")


# --- Collections and iterate-all against a real VFS ---


async def _reader_session(vfs, *, grants: dict[str, set[str]]) -> tuple[Session, str, str]:
    """Return a session for a reader holding ``grants``, its namespace, and an admin that can write."""
    namespace, admin, reader = await admin_and_reader(vfs, grants=grants, namespace_name="iterate-all")
    return Session(vfs, namespace_id=namespace.id, principal_id=reader.id), namespace.id, admin.id


async def _collect(iterator) -> list:
    return [item async for item in iterator]


@pytest.mark.asyncio
async def test_session_collections_return_page(small_page_vfs):
    """SessionCollectionsReturnPage: list, list_children, search, and versions return a Page, with and without limit."""
    session, namespace_id, admin_id = await _reader_session(small_page_vfs, grants={"/": {"read"}})
    for index in range(3):
        await small_page_vfs.write(
            f"/data/{index}.txt", namespace_id=namespace_id, data=b"needle", principal_id=admin_id
        )
        await small_page_vfs.write(
            "/data/0.txt", namespace_id=namespace_id, data=f"needle {index}".encode(), principal_id=admin_id
        )
    calls = {
        "list": lambda **kw: session.list("/data/", recursive=True, **kw),
        "list_children": lambda **kw: session.list_children("/data/", **kw),
        "search": lambda **kw: session.search("needle", scope="/data/", search_type=SearchType.REGEX, **kw),
        "versions": lambda **kw: session.versions("/data/0.txt", **kw),
    }

    for name, call in calls.items():
        for limit in (None, 1):
            page = await call(limit=limit)
            assert isinstance(page, Page), name
            assert len(page.items) == (2 if limit is None else 1), name
            assert page.next_cursor is not None, name
            assert page.truncated_by is None, name


@pytest.mark.asyncio
async def test_iter_list_spans_pages(small_page_vfs):
    """IterListSpansPages: five files at a page size of 2 are yielded once each, in path order."""
    session, namespace_id, admin_id = await _reader_session(small_page_vfs, grants={"/": {"read"}})
    paths = [f"/data/{index}.txt" for index in range(5)]
    for path in reversed(paths):
        await small_page_vfs.write(path, namespace_id=namespace_id, data=b"x", principal_id=admin_id)

    entries = await _collect(session.iter_list("/data/", recursive=True))

    assert [entry.path for entry in entries] == paths


@pytest.mark.asyncio
async def test_iter_list_resolves_a_relative_prefix_through_cwd(small_page_vfs):
    """A relative prefix resolves against ``cwd``: the root-level and sibling-prefix files stay out."""
    session, namespace_id, admin_id = await _reader_session(small_page_vfs, grants={"/": {"read"}})
    paths = [f"/data/sub/{index}.txt" for index in range(3)]
    for path in [*paths, "/data/subway/x.txt", "/sub/x.txt"]:
        await small_page_vfs.write(path, namespace_id=namespace_id, data=b"x", principal_id=admin_id)
    await session.cd("/data")

    entries = await _collect(session.iter_list("sub/", recursive=True))

    assert [entry.path for entry in entries] == paths


@pytest.mark.asyncio
async def test_iter_list_excludes_unreadable(small_page_vfs):
    """IterListExcludesUnreadable: only the files the principal may read are yielded."""
    session, namespace_id, admin_id = await _reader_session(small_page_vfs, grants={"/data/public/": {"read"}})
    for path in ["/data/public/a.txt", "/data/public/b.txt", "/data/public/c.txt", "/data/secret/d.txt"]:
        await small_page_vfs.write(path, namespace_id=namespace_id, data=b"x", principal_id=admin_id)

    entries = await _collect(session.iter_list("/data/", recursive=True))

    assert [entry.path for entry in entries] == ["/data/public/a.txt", "/data/public/b.txt", "/data/public/c.txt"]


@pytest.mark.asyncio
@pytest.mark.parametrize("small_page_vfs", [{"page_size": 100}], indirect=True)
async def test_iter_stops_early(small_page_vfs, monkeypatch):
    """IterStopsEarly: consuming 5 of 1,000 files at a page size of 100 requests exactly one page."""
    from tests.bulk_seed import seed_files

    session, namespace_id, _ = await _reader_session(small_page_vfs, grants={"/": {"read"}})
    await seed_files(
        small_page_vfs._meta,
        namespace_id=namespace_id,
        paths_to_hashes={f"/data/{i:04}.txt": "h0" for i in range(1000)},
        indexed=False,
    )
    page_requests = []
    original = small_page_vfs.list

    async def spy(*args, **kwargs):
        page_requests.append(kwargs.get("cursor"))
        return await original(*args, **kwargs)

    monkeypatch.setattr(small_page_vfs, "list", spy)

    taken = []
    async for entry in session.iter_list("/data/", recursive=True):
        taken.append(entry.path)
        if len(taken) == 5:
            break

    assert taken == [f"/data/{i:04}.txt" for i in range(5)]
    assert page_requests == [None]


#: The iterators other than ``iter_list``: the VFS operation each pages through, and how to start it.
_OTHER_ITERATORS = {
    "iter_children": ("list_children", lambda session: session.iter_children("/data/")),
    "iter_search": (
        "search",
        lambda session: session.iter_search("*.txt", scope="/data/", search_type=SearchType.GLOB),
    ),
    "iter_versions": ("versions", lambda session: session.iter_versions("/data/history.txt")),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("small_page_vfs", [{"page_size": 10}], indirect=True)
@pytest.mark.parametrize("iterator", list(_OTHER_ITERATORS))
async def test_other_iterators_stop_early(small_page_vfs, monkeypatch, iterator):
    """IterStopsEarly: consuming 5 of 30 items at a page size of 10 requests exactly one page."""
    from tests.bulk_seed import seed_files

    session, namespace_id, admin_id = await _reader_session(small_page_vfs, grants={"/": {"read"}})
    await seed_files(
        small_page_vfs._meta,
        namespace_id=namespace_id,
        paths_to_hashes={f"/data/{i:02}.txt": "h0" for i in range(30)},
        indexed=False,
    )
    for number in range(30):
        await small_page_vfs.write(
            "/data/history.txt", namespace_id=namespace_id, data=f"v{number}".encode(), principal_id=admin_id
        )
    operation, start = _OTHER_ITERATORS[iterator]
    page_requests = []
    original = getattr(small_page_vfs, operation)

    async def spy(*args, **kwargs):
        page_requests.append(kwargs.get("cursor"))
        return await original(*args, **kwargs)

    monkeypatch.setattr(small_page_vfs, operation, spy)

    taken = []
    async for item in start(session):
        taken.append(item)
        if len(taken) == 5:
            break

    assert len(taken) == 5
    assert page_requests == [None]


@pytest.mark.asyncio
async def test_iter_matches_paged_results(small_page_vfs):
    """IterMatchesPagedResults: each iterator yields exactly the concatenation of the operation's pages.

    Paths are relative to ``cwd`` and every optional argument takes a value other than its
    default that changes the result, so an iterator that drops an argument or skips path
    resolution yields something else.
    """
    session, namespace_id, admin_id = await _reader_session(small_page_vfs, grants={"/": {"read"}})
    for path in ["/p/b.txt", "/p/a.txt", "/p/a/x.txt", "/p/d.txt", "/p/e.txt"]:
        await small_page_vfs.write(
            path, namespace_id=namespace_id, data=b"alpha needle\nneedle\n", principal_id=admin_id
        )
    await small_page_vfs.write("/p/c/y.txt", namespace_id=namespace_id, data=b"needle", principal_id=admin_id)
    for number in range(5):
        await small_page_vfs.write(
            "/p/b.txt", namespace_id=namespace_id, data=f"alpha needle {number}".encode(), principal_id=admin_id
        )
    await session.cd("/p")
    searches = {
        "glob-direct": ("*.txt", SearchType.GLOB, {"recursive": False}),
        "find-min-size": ("*", SearchType.FIND, {"find_predicates": FindPredicates(size_min=10)}),
        "regex-direct": ("needle", SearchType.REGEX, {"recursive": False}),
        "fulltext-any": ("alpha zzz", SearchType.FULLTEXT, {"match_mode": FullTextMatchMode.ANY}),
    }
    pairs = {
        "list-direct": (
            session.iter_list("./", recursive=False),
            lambda **kw: session.list("./", recursive=False, **kw),
        ),
        "children": (session.iter_children("./"), lambda **kw: session.list_children("./", **kw)),
        "versions": (session.iter_versions("b.txt"), lambda **kw: session.versions("b.txt", **kw)),
        **{
            name: (
                session.iter_search(query, scope="./", search_type=search_type, **options),
                lambda query=query, search_type=search_type, options=options, **kw: session.search(
                    query, scope="./", search_type=search_type, **options, **kw
                ),
            )
            for name, (query, search_type, options) in searches.items()
        },
    }

    for name, (iterator, fetch) in pairs.items():
        pages, _ = await paging_properties.page_all(fetch, page_size=1)
        paged = [item for page in pages for item in page.items]
        assert len(pages) > 2, name
        assert await _collect(iterator) == paged, name


async def _session_in_w(vfs) -> Session:
    """Return an owner's session whose cwd is ``/w/``, over ``/w/a.txt`` (5 bytes) and ``/b.txt``."""
    namespace, admin = await self_admin(
        vfs, operations={"read", "write"}, admin_name="admin", namespace_name="session-stat"
    )
    await vfs.write("/w/a.txt", namespace_id=namespace.id, data=b"hello", principal_id=admin.id)
    await vfs.write("/b.txt", namespace_id=namespace.id, data=b"bee", principal_id=admin.id)
    session = Session(vfs, namespace_id=namespace.id, principal_id=admin.id)
    await session.cd("/w/")
    return session


@pytest.mark.asyncio
async def test_session_stat_reports_size(vfs_no_audit):
    """SessionStatReportsSize: ``stat`` and ``stat_many`` resolve through cwd and report the current size."""
    session = await _session_in_w(vfs_no_audit)

    single = await session.stat("a.txt")
    batched = await session.stat_many(["a.txt"])

    assert (single.path, single.size) == ("/w/a.txt", 5)
    assert {path: stat.size for path, stat in batched.items()} == {"/w/a.txt": 5}


@pytest.mark.asyncio
async def test_session_stat_many_resolves_paths(vfs_no_audit):
    """SessionBatchedStatResolvesPaths: the mapping is keyed by the resolved paths."""
    session = await _session_in_w(vfs_no_audit)

    result = await session.stat_many(["a.txt", "../b.txt"])

    assert set(result) == {"/w/a.txt", "/b.txt"}


def test_search_scope_and_type_are_keyword_only():
    """PositionalScopeRefused: scope and search type cannot be passed by position."""
    session = Session(_MockVFS(), namespace_id="ns-1", principal_id="principal-1")

    with pytest.raises(TypeError):
        session.search("*.py", "/src/", SearchType.GLOB)
    with pytest.raises(TypeError):
        session.search("*.py", "/src/", search_type=SearchType.GLOB)


# --- Call forms: the leading argument by position, every other argument by name ---


async def _session_with_file(vfs) -> tuple[Session, str, str]:
    """Return a session for an admin of a fresh namespace holding ``/a.md`` (two versions), its namespace, and the admin."""
    namespace, admin = await self_admin(
        vfs, operations={"read", "write"}, admin_name="call-form", namespace_name="call-forms"
    )
    for data in (b"one", b"two"):
        await vfs.write("/a.md", namespace_id=namespace.id, principal_id=admin.id, data=data)
    return Session(vfs, namespace_id=namespace.id, principal_id=admin.id), namespace.id, admin.id


@pytest.mark.asyncio
async def test_leading_argument_by_position(vfs_no_audit):
    """LeadingArgumentByPosition: the path passes by position and the data by name."""
    session, _, _ = await _session_with_file(vfs_no_audit)

    version = await session.write("/a.md", data=b"text")

    assert version.version_number == 3
    assert await session.read("/a.md") == b"text"


@pytest.mark.asyncio
async def test_positional_optional_argument_refused(vfs_no_audit):
    """PositionalOptionalArgumentRefused: ``version_number`` passed by position raises TypeError.

    The call fails while binding its arguments, before the coroutine exists, so nothing is read.
    """
    session, _, _ = await _session_with_file(vfs_no_audit)

    with pytest.raises(TypeError, match="positional"):
        await session.read("/a.md", 1)


@pytest.mark.asyncio
async def test_vfs_and_session_share_leading_argument(vfs_no_audit):
    """VfsAndSessionShareLeadingArgument: the VFS and the session read the same file with the path first."""
    session, namespace_id, principal_id = await _session_with_file(vfs_no_audit)

    through_vfs = await vfs_no_audit.read("/a.md", namespace_id=namespace_id, principal_id=principal_id)

    assert through_vfs == await session.read("/a.md") == b"two"


@pytest.mark.asyncio
async def test_constructor_arguments_by_name(vfs_no_audit):
    """ConstructorArgumentsByName: the namespace and principal are refused by position and accepted by name."""
    namespace, admin = await self_admin(vfs_no_audit, operations={"read"}, admin_name="ctor", namespace_name="ctor")

    with pytest.raises(TypeError, match="positional"):
        Session(vfs_no_audit, namespace.id, admin.id)
    session = Session(vfs_no_audit, namespace_id=namespace.id, principal_id=admin.id)

    assert session.pwd() == "/"
