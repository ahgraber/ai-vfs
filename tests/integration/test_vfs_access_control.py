"""Integration tests for access control and public API."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timezone

from hypothesis import HealthCheck, given, settings, strategies as st
from pyleak import no_task_leaks
import pytest
import pytest_asyncio
from tests import access_search_contract, paging_properties, prefix_literal_contract
from tests.integration._mongo import mongo_database
from tests.integration._postgres import ICU_COLLATION, migrated_database
from ulid import ULID

from vfs.config import VFSConfig
from vfs.errors import ConflictError, PermissionDeniedError
from vfs.models import Permission, SearchType
from vfs.vfs import VFS


async def check_concurrent_bootstrap_one_wins(vfs: VFS, *, monkeypatch: pytest.MonkeyPatch) -> None:
    """ConcurrentBootstrapOneWins: of two concurrent bootstrap calls, exactly one grants admin.

    The second call starts once the first call has checked for an existing admin, and the first
    call waits there until the second call has checked too or has ended.  The second call may
    instead wait on the first call's locks, so the first call resumes after a short grace period;
    a slow host can only make the test pass falsely, never fail.
    """
    ns = await vfs.create_namespace("bootstrap-race", principal_id="creator")
    p = await vfs.create_principal("bootstrap-p")
    q = await vfs.create_principal("bootstrap-q")

    store = vfs._meta
    has_any_admin = store.has_any_admin
    first_checked, second_progressed = asyncio.Event(), asyncio.Event()
    first: asyncio.Task[None] | None = None

    async def held_has_any_admin(*, namespace_id: str) -> bool:
        result = await has_any_admin(namespace_id=namespace_id)
        if asyncio.current_task() is first:
            first_checked.set()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(second_progressed.wait(), timeout=0.5)
        else:
            second_progressed.set()
        return result

    monkeypatch.setattr(store, "has_any_admin", held_has_any_admin)

    async with no_task_leaks(action="raise"):
        first = asyncio.create_task(vfs.bootstrap_admin(principal_id=p.id, namespace_id=ns.id))
        await asyncio.wait_for(first_checked.wait(), timeout=10)
        second = asyncio.create_task(vfs.bootstrap_admin(principal_id=q.id, namespace_id=ns.id))
        second.add_done_callback(lambda _: second_progressed.set())
        results = await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), timeout=10)

    monkeypatch.undo()
    if results[0] is not None:
        raise results[0]
    assert isinstance(results[1], PermissionDeniedError), repr(results[1])
    holders = [
        principal.id
        for principal in (p, q)
        if await store.check_permission(principal_id=principal.id, namespace_id=ns.id, path="/", operation="admin")
    ]
    assert holders == [p.id]


class TestAccessControl:
    @pytest.mark.asyncio
    async def test_grant_and_use_permission(self, vfs_instance, admin_factory):
        ns = await vfs_instance.create_namespace("ws", principal_id="admin")
        admin = await admin_factory(ns.id)
        bob = await vfs_instance.create_principal("bob")
        await vfs_instance.grant(
            grantor_id=admin.id,
            grantee_id=bob.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"read", "write"},
        )
        await vfs_instance.write("/file.py", namespace_id=ns.id, data=b"hello", principal_id=bob.id)
        content = await vfs_instance.read("/file.py", namespace_id=ns.id, principal_id=bob.id)
        assert content == b"hello"

    @pytest.mark.asyncio
    async def test_cross_namespace_denied(self, vfs_instance, admin_factory):
        ns_a = await vfs_instance.create_namespace("ws-a", principal_id="admin")
        ns_b = await vfs_instance.create_namespace("ws-b", principal_id="admin")
        admin_a = await admin_factory(ns_a.id, display_name="admin-a")
        p = await vfs_instance.create_principal("agent")
        await vfs_instance.grant(
            grantor_id=admin_a.id,
            grantee_id=p.id,
            namespace_id=ns_a.id,
            path_prefix="/",
            operations={"read", "write"},
        )
        await vfs_instance.write("/file.py", namespace_id=ns_a.id, data=b"data", principal_id=p.id)
        with pytest.raises(PermissionDeniedError):
            await vfs_instance.read("/file.py", namespace_id=ns_b.id, principal_id=p.id)

    @pytest.mark.asyncio
    async def test_read_only_principal_cannot_write(self, vfs_instance, admin_factory):
        """ReadOnlyPrincipal: a principal with only read may read a file but neither change it nor create one."""
        ns = await vfs_instance.create_namespace("ws-read-only", principal_id="admin")
        admin = await admin_factory(ns.id)
        author = await vfs_instance.create_principal("author")
        reader = await vfs_instance.create_principal("reader")
        await vfs_instance.grant(
            grantor_id=admin.id,
            grantee_id=author.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"read", "write"},
        )
        await vfs_instance.grant(
            grantor_id=admin.id, grantee_id=reader.id, namespace_id=ns.id, path_prefix="/", operations={"read"}
        )
        await vfs_instance.write("/file.py", namespace_id=ns.id, data=b"original", principal_id=author.id)

        assert await vfs_instance.read("/file.py", namespace_id=ns.id, principal_id=reader.id) == b"original"
        with pytest.raises(PermissionDeniedError):
            await vfs_instance.write("/file.py", namespace_id=ns.id, data=b"changed", principal_id=reader.id)
        with pytest.raises(PermissionDeniedError):
            await vfs_instance.write("/new.py", namespace_id=ns.id, data=b"new", principal_id=reader.id)
        assert await vfs_instance.read("/file.py", namespace_id=ns.id, principal_id=author.id) == b"original"

    @pytest.mark.asyncio
    async def test_admin_grants_subtree(self, vfs_instance, admin_factory):
        ns = await vfs_instance.create_namespace("ws", principal_id="admin")
        admin = await admin_factory(ns.id)
        bob = await vfs_instance.create_principal("bob")
        await vfs_instance.grant(
            grantor_id=admin.id,
            grantee_id=bob.id,
            namespace_id=ns.id,
            path_prefix="/workspace/docs/",
            operations={"write"},
        )
        await vfs_instance.grant(
            grantor_id=admin.id,
            grantee_id=bob.id,
            namespace_id=ns.id,
            path_prefix="/workspace/",
            operations={"read"},
        )
        # Write within docs
        await vfs_instance.write(
            "/workspace/docs/readme.md",
            namespace_id=ns.id,
            data=b"hello",
            principal_id=bob.id,
        )
        # Cannot write outside docs
        with pytest.raises(PermissionDeniedError):
            await vfs_instance.write(
                "/config.yaml",
                namespace_id=ns.id,
                data=b"bad",
                principal_id=bob.id,
            )

    @pytest.mark.asyncio
    async def test_name_resolution_namespace_returns_id(self, vfs_instance):
        ns = await vfs_instance.create_namespace("my-workspace", principal_id="admin")
        resolved = await vfs_instance.resolve_name("my-workspace", entity_type="namespace")
        assert resolved == ns.id

    @pytest.mark.asyncio
    async def test_name_resolution_principal_uuid4(self, vfs_instance):
        import uuid

        p = await vfs_instance.create_principal("agent-bob")
        resolved = await vfs_instance.resolve_name("agent-bob", entity_type="principal")
        assert resolved == p.id
        # Verify it's a valid UUID4
        parsed = uuid.UUID(p.id)
        assert parsed.version == 4

    @pytest.mark.asyncio
    async def test_duplicate_namespace_name_is_atomic(self, vfs_instance):
        """A duplicate display name raises ConflictError and leaves no orphan namespace:
        the name still resolves to the first namespace, and the VFS stays usable."""
        first = await vfs_instance.create_namespace("dup-ws", principal_id="admin")
        with pytest.raises(ConflictError):
            await vfs_instance.create_namespace("dup-ws", principal_id="admin")
        # The first namespace's name mapping is intact (the failed create rolled back).
        assert await vfs_instance.resolve_name("dup-ws", entity_type="namespace") == first.id
        # Store remains usable for subsequent, non-conflicting work.
        other = await vfs_instance.create_namespace("other-ws", principal_id="admin")
        assert await vfs_instance.resolve_name("other-ws", entity_type="namespace") == other.id

    @pytest.mark.asyncio
    async def test_duplicate_principal_name_is_atomic(self, vfs_instance):
        """Duplicate principal display name raises ConflictError without orphaning the row."""
        first = await vfs_instance.create_principal("dup-agent")
        with pytest.raises(ConflictError):
            await vfs_instance.create_principal("dup-agent")
        assert await vfs_instance.resolve_name("dup-agent", entity_type="principal") == first.id
        again = await vfs_instance.create_principal("fresh-agent")
        assert await vfs_instance.resolve_name("fresh-agent", entity_type="principal") == again.id

    @pytest.mark.asyncio
    async def test_duplicate_namespace_no_orphan_on_best_effort_store(self, vfs_instance):
        """With a best-effort no-op transaction(), set_name-before-put_namespace ordering
        (not rollback) prevents an orphan: the uniqueness gate raises ConflictError and writes
        nothing, so the duplicate never persists a namespace row."""
        from contextlib import asynccontextmanager

        # Simulate a best-effort store: transaction() is a no-op, so each write commits on its
        # own — there is no rollback to lean on.
        @asynccontextmanager
        async def _noop_txn():
            yield

        vfs_instance._meta.transaction = _noop_txn

        first = await vfs_instance.create_namespace("dup", principal_id="admin")
        with pytest.raises(ConflictError):
            await vfs_instance.create_namespace("dup", principal_id="admin")

        # Exactly one namespace resolves for "dup", and it is the first id — no orphan written
        # despite the no-op transaction.
        assert await vfs_instance.resolve_name("dup", entity_type="namespace") == first.id

    @pytest.mark.asyncio
    async def test_execute_permission_storable(self, vfs_instance, admin_factory):
        ns = await vfs_instance.create_namespace("ws", principal_id="admin")
        admin = await admin_factory(ns.id)
        p = await vfs_instance.create_principal("agent")
        await vfs_instance.grant(
            grantor_id=admin.id,
            grantee_id=p.id,
            namespace_id=ns.id,
            path_prefix="/workspace/",
            operations={"execute"},
        )
        has_exec = await vfs_instance._meta.check_permission(
            principal_id=p.id, namespace_id=ns.id, path="/workspace/script.sh", operation="execute"
        )
        assert has_exec is True

    @pytest.mark.asyncio
    async def test_admin_permission_storable(self, vfs_instance, admin_factory):
        """OperationGranularity: admin operation can be stored and used to gate further grants."""
        ns = await vfs_instance.create_namespace("ws", principal_id="admin")
        admin = await admin_factory(ns.id)
        delegate = await vfs_instance.create_principal("delegate")
        # admin grants admin on /workspace/ to delegate
        await vfs_instance.grant(
            grantor_id=admin.id,
            grantee_id=delegate.id,
            namespace_id=ns.id,
            path_prefix="/workspace/",
            operations={"admin"},
        )
        # The delegate can now grant within /workspace/
        recipient = await vfs_instance.create_principal("recipient")
        await vfs_instance.grant(
            grantor_id=delegate.id,
            grantee_id=recipient.id,
            namespace_id=ns.id,
            path_prefix="/workspace/",
            operations={"read"},
        )
        has_read = await vfs_instance._meta.check_permission(
            principal_id=recipient.id, namespace_id=ns.id, path="/workspace/file.txt", operation="read"
        )
        assert has_read is True

    @pytest.mark.asyncio
    async def test_non_admin_cannot_grant(self, vfs_instance, admin_factory):
        """PermissionGranting: principal lacking admin on the target subtree cannot grant."""
        ns = await vfs_instance.create_namespace("ws", principal_id="admin")
        admin = await admin_factory(ns.id)
        non_admin = await vfs_instance.create_principal("non-admin")
        recipient = await vfs_instance.create_principal("recipient")
        # non_admin has read+write but no admin
        await vfs_instance.grant(
            grantor_id=admin.id,
            grantee_id=non_admin.id,
            namespace_id=ns.id,
            path_prefix="/workspace/",
            operations={"read", "write"},
        )
        with pytest.raises(PermissionDeniedError):
            await vfs_instance.grant(
                grantor_id=non_admin.id,
                grantee_id=recipient.id,
                namespace_id=ns.id,
                path_prefix="/workspace/",
                operations={"read"},
            )
        # recipient gained no permissions
        has_read = await vfs_instance._meta.check_permission(
            principal_id=recipient.id, namespace_id=ns.id, path="/workspace/file.txt", operation="read"
        )
        assert has_read is False

    @pytest.mark.asyncio
    async def test_bootstrap_admin_creates_first_admin(self, vfs_instance):
        """PermissionGranting: bootstrap_admin creates the initial admin on an empty namespace."""
        ns = await vfs_instance.create_namespace("ws", principal_id="admin")
        first = await vfs_instance.create_principal("first-admin")
        await vfs_instance.bootstrap_admin(principal_id=first.id, namespace_id=ns.id)
        # first now holds admin on /
        has_admin = await vfs_instance._meta.check_permission(
            principal_id=first.id, namespace_id=ns.id, path="/", operation="admin"
        )
        assert has_admin is True
        # first can grant via the normal admin-gated path
        second = await vfs_instance.create_principal("second")
        await vfs_instance.grant(
            grantor_id=first.id,
            grantee_id=second.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"read"},
        )
        has_read = await vfs_instance._meta.check_permission(
            principal_id=second.id, namespace_id=ns.id, path="/file", operation="read"
        )
        assert has_read is True

    @pytest.mark.asyncio
    async def test_bootstrap_admin_rejected_when_admin_exists(self, vfs_instance, admin_factory):
        """PermissionGranting: bootstrap_admin is single-use per namespace."""
        ns = await vfs_instance.create_namespace("ws", principal_id="admin")
        # admin_factory bootstraps the first admin
        await admin_factory(ns.id)
        # Second bootstrap_admin call must fail
        second = await vfs_instance.create_principal("second-admin")
        with pytest.raises(PermissionDeniedError):
            await vfs_instance.bootstrap_admin(principal_id=second.id, namespace_id=ns.id)

    @pytest.mark.asyncio
    async def test_bootstrap_admin_rejected_when_an_admin_exists_without_a_claim(self, vfs_instance):
        """PermissionGranting: bootstrap refuses a namespace that already has an admin, as one granted before claims existed."""
        ns = await vfs_instance.create_namespace("ws", principal_id="admin")
        existing = await vfs_instance.create_principal("existing-admin")
        await vfs_instance._meta.set_permission(
            permission=Permission(
                id=str(ULID()),
                principal_id=existing.id,
                namespace_id=ns.id,
                path_prefix="/",
                operations={"admin"},
                created_at=datetime.now(timezone.utc),
            )
        )
        second = await vfs_instance.create_principal("second-admin")

        with pytest.raises(PermissionDeniedError):
            await vfs_instance.bootstrap_admin(principal_id=second.id, namespace_id=ns.id)

        assert not await vfs_instance._meta.check_permission(
            principal_id=second.id, namespace_id=ns.id, path="/", operation="admin"
        )

    @pytest.mark.asyncio
    async def test_concurrent_bootstrap_one_wins(self, vfs_instance, monkeypatch):
        await check_concurrent_bootstrap_one_wins(vfs_instance, monkeypatch=monkeypatch)

    @pytest.mark.asyncio
    async def test_grant_creates_audit_event(self, vfs_instance, admin_factory):
        """AuditLogStateChanges: grant() emits an audit event with operation='permission_change'."""
        ns = await vfs_instance.create_namespace("ws", principal_id="admin")
        admin = await admin_factory(ns.id)
        recipient = await vfs_instance.create_principal("recipient")
        await vfs_instance.grant(
            grantor_id=admin.id,
            grantee_id=recipient.id,
            namespace_id=ns.id,
            path_prefix="/data/",
            operations={"read"},
        )
        rows = await vfs_instance._meta._execute_fetchall(
            "SELECT operation, principal_id, detail FROM audit_events WHERE namespace_id=? AND operation=?",
            params=(ns.id, "permission_change"),
        )
        assert len(rows) == 1
        assert rows[0][1] == admin.id  # the grantor is the principal_id on the audit event
        import json

        detail = json.loads(rows[0][2])
        assert detail["grantee_id"] == recipient.id
        assert detail["path_prefix"] == "/data/"
        assert detail["operations"] == ["read"]

    @pytest.mark.asyncio
    async def test_bootstrap_admin_creates_audit_event(self, vfs_instance):
        """bootstrap_admin emits an audit event with operation='bootstrap_admin'."""
        ns = await vfs_instance.create_namespace("ws", principal_id="admin")
        admin = await vfs_instance.create_principal("first-admin")
        await vfs_instance.bootstrap_admin(principal_id=admin.id, namespace_id=ns.id)
        rows = await vfs_instance._meta._execute_fetchall(
            "SELECT operation, principal_id FROM audit_events WHERE namespace_id=? AND operation=?",
            params=(ns.id, "bootstrap_admin"),
        )
        assert len(rows) == 1
        assert rows[0][1] == admin.id


#: Search types each server backend runs to its last page; MongoDB has no native search, so
#: its REGEX is the brute-force path and FULLTEXT is unsupported.
_BACKEND_SEARCH_TYPES = {
    "postgres": [SearchType.GLOB, SearchType.REGEX, SearchType.FULLTEXT],
    "mongo": [SearchType.GLOB, SearchType.REGEX],
}


@pytest_asyncio.fixture(params=sorted(_BACKEND_SEARCH_TYPES))
async def backend_vfs(request, tmp_path):
    """A VFS over a fresh Postgres or MongoDB metadata database, with the backend's name.

    The Postgres database has a non-C collation, so a query that orders paths without
    ``COLLATE "C"`` shows up as an ordering failure.
    """
    provision = (
        migrated_database("search_visibility", create_options=ICU_COLLATION)
        if request.param == "postgres"
        else mongo_database("search_visibility")
    )
    async with provision as uri:
        vfs = VFS(
            VFSConfig(metadata_store_uri=uri, blob_store_uri=f"file://{tmp_path / 'blobs'}/", otel_enabled=False)
        )
        await vfs.initialize()
        try:
            yield request.param, vfs
        finally:
            await vfs.close()


@pytest.mark.asyncio
async def test_concurrent_bootstrap_one_wins(backend_vfs, monkeypatch):
    _, vfs = backend_vfs
    await check_concurrent_bootstrap_one_wins(vfs, monkeypatch=monkeypatch)


@pytest.mark.asyncio
async def test_store_pruned_search_matches_per_path_check(backend_vfs):
    """StorePrunedSearchMatchesPerPathCheck on the server backends."""
    backend, vfs = backend_vfs

    await access_search_contract.check_store_pruned_search_matches_per_path_check(
        vfs, search_types=_BACKEND_SEARCH_TYPES[backend]
    )


@pytest.mark.asyncio
async def test_trash_search_visibility_follows_former_path(backend_vfs):
    """TrashSearchVisibilityFollowsFormerPath on the server backends."""
    backend, vfs = backend_vfs

    await access_search_contract.check_trash_search_follows_former_path(
        vfs, search_types=_BACKEND_SEARCH_TYPES[backend]
    )


@pytest.mark.asyncio
async def test_stored_trash_rule_hides_nothing_from_stat(backend_vfs):
    """StoredTrashRuleExposesNothing for ``stat`` on the server backends."""
    _backend, vfs = backend_vfs

    await access_search_contract.check_stored_trash_rule_hides_nothing_from_stat(vfs)


@pytest.mark.asyncio
async def test_scope_is_a_directory(backend_vfs):
    """UnslashedScopeIsADirectory and ScopeNamingReadableFileRefused on the server backends."""
    backend, vfs = backend_vfs

    await access_search_contract.check_scope_is_a_directory(vfs, search_types=_BACKEND_SEARCH_TYPES[backend])


#: One backend database serves every example: each case creates its own namespace.
_MODEL_SETTINGS = settings(
    max_examples=15,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)


@_MODEL_SETTINGS
@given(case=paging_properties.LISTING_CASES)
@pytest.mark.asyncio
async def test_listings_match_model(backend_vfs, case):
    """list and list_children page to the model's entries, in byte order, on the server backends."""
    _, vfs = backend_vfs

    await paging_properties.check_listings_match_model(vfs, case=case)


@_MODEL_SETTINGS
@given(case=paging_properties.VERSIONS_CASES)
@pytest.mark.asyncio
async def test_versions_match_model(backend_vfs, case):
    """versions pages to the model's version numbers on the server backends."""
    _, vfs = backend_vfs

    await paging_properties.check_versions_match_model(vfs, case=case)


@pytest.mark.asyncio
async def test_prefix_spec_examples(backend_vfs):
    """UnderscoreInPrefixMatchesLiterally, PercentInPrefixMatchesLiterally, and a backslash prefix on the server backends."""
    _, vfs = backend_vfs

    await prefix_literal_contract.check_spec_examples(vfs)


@_MODEL_SETTINGS
@given(data=st.data(), directories=prefix_literal_contract.DIRECTORIES)
@pytest.mark.asyncio
async def test_prefix_queries_match_literally(backend_vfs, data, directories):
    """PrefixQueryLiteralMatching: every prefix query returns exactly the paths that start with the prefix as a string."""
    _, vfs = backend_vfs
    prefix = data.draw(st.sampled_from(directories))

    await prefix_literal_contract.check_prefix_queries_match_literally(vfs, directories=directories, prefix=prefix)


@_MODEL_SETTINGS
@given(data=st.data(), directories=access_search_contract.VISIBILITY_DIRECTORIES)
@pytest.mark.asyncio
async def test_visibility_filter_matches_evaluator(backend_vfs, data, directories):
    """InvisiblePruning on the server backends: list and search show exactly the files the evaluator allows."""
    backend, vfs = backend_vfs

    await access_search_contract.check_visibility_filter_matches_evaluator(
        vfs,
        directories=directories,
        displaced=data.draw(st.sets(st.sampled_from(directories))),
        rule_values=data.draw(access_search_contract.visibility_rules(directories)),
        search_types=_BACKEND_SEARCH_TYPES[backend],
    )
