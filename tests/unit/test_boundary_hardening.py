"""Tests for VFS boundary behavior.

Covers:
  1. Canonical-path enforcement at the VFS boundary.
  2. Segment-aware permission prefix matching.
  3. LIKE wildcard escaping in SQL prefix queries.
  4. No-CAS publish retry on VersionCollisionError (write, copy, rollback, delete).
"""

from __future__ import annotations

import asyncio
import contextlib
import posixpath

from pyleak import no_task_leaks
import pytest
import pytest_asyncio
from tests import store_collection_contract
from tests.publish_contract import (
    CREATE_OPERATIONS,
    PUBLISH_OPERATIONS,
    check_concurrent_create_lands_as_next_version,
    check_create_race_with_expected_version_raises_destination_exists,
    check_current_version_moved_before_every_attempt_exhausts,
    check_expected_version_ahead_of_the_read_conflicts,
    check_expected_version_publish_after_move_conflicts,
    check_publish_after_displacing_move_lands_on_the_path_owner,
    check_rollback_to_tombstone_after_move_conflicts,
    check_stale_publish_does_not_hide_newer_version,
    check_write_after_move_lands_at_named_path,
    check_write_after_move_onto_new_owner,
)
from tests.store_builders import create_file, make_version, utc_now

from vfs._paths import require_canonical
from vfs.config import VFSConfig
from vfs.errors import ConflictError, PathRefusedError, PermissionDeniedError, VersionCollisionError
from vfs.models import FileMeta, Permission, VersionMeta
from vfs.session import resolve_path
from vfs.stores.sqlite_metadata import SQLiteMetadataStore
from vfs.vfs import VFS

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _perm(ns: str, *, principal: str, prefix: str, ops: set[str], pid: str = "pid1") -> Permission:
    return Permission(
        id=pid,
        principal_id=principal,
        namespace_id=ns,
        path_prefix=prefix,
        operations=ops,
        created_at=utc_now(),
    )


def _version(ns: str, *, file_id: str, num: int, content_hash: str = "h1") -> VersionMeta:
    return make_version(ns, file_id=file_id, num=num, content_hash=content_hash, size=10, created_by="writer")


# ---------------------------------------------------------------------------
# Canonical absolute paths
# ---------------------------------------------------------------------------


class TestRequireCanonical:
    """AbsolutePathsOnly/DotDotPathRejected, DoubleSlashRejected,
    TrailingSlashDirectoryArgAccepted — unit tests for the guard function."""

    def test_relative_path_raises(self):
        with pytest.raises(ValueError, match="absolute"):
            require_canonical("relative/path")

    def test_relative_dot_raises(self):
        with pytest.raises(ValueError, match="absolute"):
            require_canonical("./something")

    def test_dotdot_segment_raises(self):
        with pytest.raises(ValueError, match="canonical"):
            require_canonical("/public/../secret/x")

    def test_dot_segment_raises(self):
        with pytest.raises(ValueError, match="canonical"):
            require_canonical("/foo/./bar")

    def test_double_slash_middle_raises(self):
        with pytest.raises(ValueError, match="canonical"):
            require_canonical("/foo//bar")

    def test_root_accepted(self):
        require_canonical("/")

    def test_bare_absolute_path_accepted(self):
        require_canonical("/foo/bar/baz")

    def test_trailing_slash_accepted(self):
        require_canonical("/src/")

    def test_nested_trailing_slash_accepted(self):
        require_canonical("/workspace/src/")

    @pytest.mark.parametrize("path", ["/", "/foo", "/foo/bar", "/foo/", "/foo/bar/"])
    def test_canonical_path_accepted(self, path: str):
        require_canonical(path)

    @pytest.mark.parametrize("path", [".", "", "relative/path", "/a/.", "/a/../b", "/a//b", "/./foo"])
    def test_non_canonical_path_raises(self, path: str):
        with pytest.raises(ValueError):
            require_canonical(path)


class TestVFSCanonicalEnforcement:
    """VFS operations reject non-canonical paths before any permission or storage access."""

    @pytest.mark.asyncio
    async def test_stat_rejects_dotdot(self, vfs_no_audit):
        with pytest.raises(ValueError):
            await vfs_no_audit.stat("/public/../secret", namespace_id="ns", principal_id="p")

    @pytest.mark.asyncio
    async def test_write_rejects_dotdot(self, vfs_no_audit):
        with pytest.raises(ValueError):
            await vfs_no_audit.write("/a/../b", namespace_id="ns", data=b"data", principal_id="p")

    @pytest.mark.asyncio
    async def test_read_rejects_double_slash(self, vfs_no_audit):
        with pytest.raises(ValueError):
            await vfs_no_audit.read("/foo//bar", namespace_id="ns", principal_id="p")

    @pytest.mark.asyncio
    async def test_list_rejects_dotdot(self, vfs_no_audit):
        with pytest.raises(ValueError):
            await vfs_no_audit.list("/src/../etc/", namespace_id="ns", principal_id="p")

    @pytest.mark.asyncio
    async def test_delete_rejects_dotdot(self, vfs_no_audit):
        with pytest.raises(ValueError):
            await vfs_no_audit.delete("/a/../b", namespace_id="ns", principal_id="p")

    @pytest.mark.asyncio
    async def test_copy_rejects_dotdot_src(self, vfs_no_audit):
        with pytest.raises(ValueError):
            await vfs_no_audit.copy(namespace_id="ns", src="/a/../b", dst="/c", principal_id="p")

    @pytest.mark.asyncio
    async def test_copy_rejects_dotdot_dst(self, vfs_no_audit):
        with pytest.raises(ValueError):
            await vfs_no_audit.copy(namespace_id="ns", src="/a", dst="/b/../c", principal_id="p")

    @pytest.mark.asyncio
    async def test_move_rejects_dotdot_src(self, vfs_no_audit):
        with pytest.raises(ValueError):
            await vfs_no_audit.move(namespace_id="ns", src="/a/../b", dst="/c", principal_id="p")

    FILE_ONLY_CALLS = {
        "read": lambda v, **ids: v.read("/x/", **ids),
        "write": lambda v, **ids: v.write("/x/", data=b"data", **ids),
        "stat": lambda v, **ids: v.stat("/x/", **ids),
        "stat_many": lambda v, **ids: v.stat_many(["/y", "/x/"], **ids),
        "delete": lambda v, **ids: v.delete("/x/", **ids),
        "versions": lambda v, **ids: v.versions("/x/", **ids),
        "rollback": lambda v, **ids: v.rollback("/x/", target_version=1, **ids),
        "copy src": lambda v, **ids: v.copy(src="/x/", dst="/y", **ids),
        "copy dst": lambda v, **ids: v.copy(src="/y", dst="/x/", **ids),
    }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("call", FILE_ONLY_CALLS)
    async def test_file_argument_rejects_trailing_slash(self, vfs_no_audit, call):
        """TrailingSlashFileArgRejected: an argument that only names a file refuses a trailing slash.

        The namespace and principal do not exist, so a ``ValueError`` rather than a permission
        error shows that the check runs before any permission check or storage access.
        """
        with pytest.raises(PathRefusedError, match="trailing"):
            await self.FILE_ONLY_CALLS[call](vfs_no_audit, namespace_id="ns", principal_id="p")

    @pytest.mark.asyncio
    async def test_write_to_slashed_path_stores_nothing(self, vfs_no_audit):
        """TrailingSlashFileArgRejected: a principal with write on ``/`` writing ``/x/`` is refused, and no file exists."""
        from tests.vfs_world import self_admin

        ns, writer = await self_admin(
            vfs_no_audit, operations={"read", "write"}, admin_name="writer", namespace_name="slash"
        )
        ids = {"namespace_id": ns.id, "principal_id": writer.id}

        with pytest.raises(PathRefusedError, match="trailing"):
            await vfs_no_audit.write("/x/", data=b"data", **ids)

        listing = await vfs_no_audit.list("/", recursive=True, **ids)
        assert listing.items == []
        assert await vfs_no_audit.lookup("/x", **ids) is None

    @pytest.mark.asyncio
    async def test_list_trailing_slash_accepted(self, vfs_no_audit):
        """A directory-style path like /src/ must not be rejected."""
        # No permission is set up, but the ValueError must not be the reason for the stop.
        # We expect PermissionDeniedError or an empty list, not ValueError.
        from vfs.errors import PermissionDeniedError

        with contextlib.suppress(PermissionDeniedError, Exception):
            try:
                await vfs_no_audit.list("/src/", namespace_id="ns", principal_id="p")
            except ValueError:
                pytest.fail("ValueError raised for /src/ — trailing slash should be accepted")


class TestGrantRejectsNonCanonicalPrefix:
    """grant() must validate path_prefix is canonical."""

    @pytest.mark.asyncio
    async def test_grant_rejects_dotdot_prefix(self, vfs_no_audit):
        admin = await vfs_no_audit.create_principal("admin")
        ns = await vfs_no_audit.create_namespace("ns", principal_id=admin.id)
        await vfs_no_audit.bootstrap_admin(principal_id=admin.id, namespace_id=ns.id)
        with pytest.raises(ValueError):
            await vfs_no_audit.grant(
                grantor_id=admin.id,
                grantee_id="other",
                namespace_id=ns.id,
                path_prefix="/a/../b",
                operations={"read"},
            )

    @pytest.mark.asyncio
    async def test_grant_accepts_canonical_prefix(self, vfs_no_audit):
        admin = await vfs_no_audit.create_principal("admin2")
        ns = await vfs_no_audit.create_namespace("ns2", principal_id=admin.id)
        await vfs_no_audit.bootstrap_admin(principal_id=admin.id, namespace_id=ns.id)
        other = await vfs_no_audit.create_principal("other2")
        # Should not raise.
        await vfs_no_audit.grant(
            grantor_id=admin.id,
            grantee_id=other.id,
            namespace_id=ns.id,
            path_prefix="/workspace/",
            operations={"read"},
        )


class TestGrantRefusesUnknownOperations:
    """PermissionGranting: a grant names only the five operation types."""

    @pytest.mark.asyncio
    async def test_unknown_operation_refused(self, vfs_no_audit):
        """UnknownOperationRefused: ``erase`` is named in the error and nothing is stored."""
        admin = await vfs_no_audit.create_principal("admin")
        ns = await vfs_no_audit.create_namespace("ns", principal_id=admin.id)
        await vfs_no_audit.bootstrap_admin(principal_id=admin.id, namespace_id=ns.id)
        other = await vfs_no_audit.create_principal("other")

        with pytest.raises(ValueError, match="erase"):
            await vfs_no_audit.grant(
                grantor_id=admin.id,
                grantee_id=other.id,
                namespace_id=ns.id,
                path_prefix="/workspace/",
                operations={"read", "erase"},
            )

        with pytest.raises(PermissionDeniedError):
            await vfs_no_audit.require_permission(
                "/workspace/a.md", namespace_id=ns.id, principal_id=other.id, operation="read"
            )

    @pytest.mark.asyncio
    async def test_every_unknown_operation_named(self, vfs_no_audit):
        """UnknownOperationRefused: with two unknown operations, the error names both."""
        admin = await vfs_no_audit.create_principal("admin")
        ns = await vfs_no_audit.create_namespace("ns", principal_id=admin.id)
        await vfs_no_audit.bootstrap_admin(principal_id=admin.id, namespace_id=ns.id)

        with pytest.raises(ValueError) as refusal:
            await vfs_no_audit.grant(
                grantor_id=admin.id,
                grantee_id=admin.id,
                namespace_id=ns.id,
                path_prefix="/",
                operations={"read", "erase", "chmod"},
            )

        assert "erase" in str(refusal.value) and "chmod" in str(refusal.value)

    @pytest.mark.asyncio
    async def test_unknown_operation_refused_before_the_admin_check(self, vfs_no_audit, monkeypatch):
        """A caller without admin gets the same ValueError, and the call reads no grant."""
        caller = await vfs_no_audit.create_principal("caller")
        reads = []

        async def record_check(**kwargs):
            reads.append(kwargs)
            return False

        monkeypatch.setattr(vfs_no_audit._meta, "check_permission", record_check)

        with pytest.raises(ValueError, match="erase"):
            await vfs_no_audit.grant(
                grantor_id=caller.id,
                grantee_id="other",
                namespace_id="ns",
                path_prefix="/workspace/",
                operations={"erase"},
            )

        assert reads == []


class TestSessionResolvePathIsCanonical:
    """resolve_path output always satisfies the canonical rule."""

    @pytest.mark.parametrize(
        "cwd,path",
        [
            ("/", "../../etc"),
            ("/foo/", "../bar"),
            ("/workspace/", "./src/"),
            ("/a/b/c/", "../../.."),
            ("/", "src/app/../lib/"),
            ("/workspace/", ""),  # empty relative → stays at cwd; normpath handles it
        ],
    )
    def test_resolve_is_canonical(self, cwd: str, path: str):
        result = resolve_path(path, cwd=cwd)
        check = result[:-1] if (result.endswith("/") and result != "/") else result
        assert check == posixpath.normpath(check), f"resolve_path({path!r}, cwd={cwd!r}) = {result!r} is not canonical"

    def test_resolve_absolute_path_unchanged_and_canonical(self):
        result = resolve_path("/data/file.txt", cwd="/src/")
        check = result[:-1] if result.endswith("/") and result != "/" else result
        assert check == posixpath.normpath(check)


# ---------------------------------------------------------------------------
# Shared prefix_matches
# ---------------------------------------------------------------------------


class TestHelperParity:
    """The shared prefix_matches evaluator must be segment-aware."""

    @pytest.mark.parametrize(
        "prefix,path,expected",
        [
            # Exact match
            ("/team/", "/team/", True),
            ("/team", "/team", True),
            ("/", "/", True),
            # Child under directory-style prefix
            ("/team/", "/team/file.txt", True),
            ("/team", "/team/file.txt", True),
            # Root covers everything
            ("/", "/any/path", True),
            ("/", "/a", True),
            # Segment boundary: /work must NOT match /workspace
            ("/work", "/workspace/file.txt", False),
            ("/work/", "/workspace/file.txt", False),
            # Unrelated prefix
            ("/other/", "/team/file.txt", False),
        ],
    )
    def test_prefix_matches_parity(self, prefix: str, path: str, expected: bool):
        """The shared evaluator preserves segment-aware prefix behavior."""
        from vfs.access.evaluate import prefix_matches

        assert prefix_matches(prefix, path=path) is expected


# ---------------------------------------------------------------------------
# Segment-aware permission prefix matching
# ---------------------------------------------------------------------------


class TestSegmentAwarePermissions:
    """PathPrefixPermissions/SegmentBoundaryNotBypassed."""

    @pytest.mark.asyncio
    async def test_prefix_without_slash_does_not_match_longer_sibling(self, sqlite_store):
        """Grant on /work must NOT cover /workspace/file."""
        await sqlite_store.set_permission(permission=_perm("ns", principal="p1", prefix="/work", ops={"read"}))
        result = await sqlite_store.check_permission(
            principal_id="p1", namespace_id="ns", path="/workspace/file.txt", operation="read"
        )
        assert result is False

    @pytest.mark.asyncio
    async def test_prefix_without_slash_matches_exact(self, sqlite_store):
        """Grant on /work covers /work exactly (single-file grant)."""
        await sqlite_store.set_permission(permission=_perm("ns", principal="p1", prefix="/work", ops={"read"}))
        result = await sqlite_store.check_permission(
            principal_id="p1", namespace_id="ns", path="/work", operation="read"
        )
        assert result is True

    @pytest.mark.asyncio
    async def test_prefix_without_slash_matches_child(self, sqlite_store):
        """Grant on /work covers /work/file.txt."""
        await sqlite_store.set_permission(permission=_perm("ns", principal="p1", prefix="/work", ops={"read"}))
        result = await sqlite_store.check_permission(
            principal_id="p1", namespace_id="ns", path="/work/file.txt", operation="read"
        )
        assert result is True

    @pytest.mark.asyncio
    async def test_prefix_with_slash_matches_child(self, sqlite_store):
        """Grant on /workspace/ covers /workspace/file.txt."""
        await sqlite_store.set_permission(permission=_perm("ns", principal="p1", prefix="/workspace/", ops={"read"}))
        result = await sqlite_store.check_permission(
            principal_id="p1", namespace_id="ns", path="/workspace/file.txt", operation="read"
        )
        assert result is True

    @pytest.mark.asyncio
    async def test_prefix_with_slash_does_not_match_sibling(self, sqlite_store):
        """Grant on /workspace/ does NOT cover /workspacex/file.txt."""
        await sqlite_store.set_permission(permission=_perm("ns", principal="p1", prefix="/workspace/", ops={"read"}))
        result = await sqlite_store.check_permission(
            principal_id="p1", namespace_id="ns", path="/workspacex/file.txt", operation="read"
        )
        assert result is False

    @pytest.mark.asyncio
    async def test_root_grant_covers_everything(self, sqlite_store):
        """Grant on / covers any absolute path."""
        await sqlite_store.set_permission(permission=_perm("ns", principal="p1", prefix="/", ops={"read"}))
        assert (
            await sqlite_store.check_permission(
                principal_id="p1", namespace_id="ns", path="/any/path/here", operation="read"
            )
            is True
        )

    @pytest.mark.asyncio
    async def test_store_check_permission_safe_for_canonical_paths(self, sqlite_store):
        """The store's check_permission is correct for canonical paths.

        The VFS boundary (require_canonical) rejects non-canonical paths before any
        store call, so the store does NOT apply normpath — doing so would strip trailing
        slashes and break exact-match grants like '/team/'.  A canonical file path
        '/public/secret' must not match a grant on '/other/' — segment boundary is enforced.
        """
        await sqlite_store.set_permission(
            permission=_perm("ns", principal="p1", prefix="/other/", ops={"read"}, pid="p1a")
        )
        # Canonical path outside the grant prefix must be rejected.
        result = await sqlite_store.check_permission(
            principal_id="p1", namespace_id="ns", path="/public/secret", operation="read"
        )
        assert result is False

    @pytest.mark.asyncio
    async def test_set_permission_rejects_non_canonical_prefix(self, sqlite_store):
        await store_collection_contract.check_set_permission_rejects_a_non_canonical_prefix(sqlite_store)

    @pytest.mark.asyncio
    async def test_trailing_slash_admin_grant_self_check_passes(self, vfs_no_audit):
        """A non-root admin whose only grant is '/team/' passes
        check_permission(..., '/team/', 'admin'), so VFS.grant() on that prefix succeeds.

        The trailing slash is preserved: normalizing '/team/' to '/team' would fail the
        exact-match and make grant() raise PermissionDeniedError.
        """
        from vfs.errors import PermissionDeniedError

        admin = await vfs_no_audit.create_principal("root_admin")
        team_admin = await vfs_no_audit.create_principal("team_admin")
        user = await vfs_no_audit.create_principal("team_user")
        ns = await vfs_no_audit.create_namespace("team-ns", principal_id=admin.id)
        await vfs_no_audit.bootstrap_admin(principal_id=admin.id, namespace_id=ns.id)
        # Grant team_admin admin rights on '/team/' only (not root).
        await vfs_no_audit.grant(
            grantor_id=admin.id,
            grantee_id=team_admin.id,
            namespace_id=ns.id,
            path_prefix="/team/",
            operations={"admin", "write", "read"},
        )
        # team_admin must be able to grant on '/team/' without PermissionDeniedError.
        try:
            await vfs_no_audit.grant(
                grantor_id=team_admin.id,
                grantee_id=user.id,
                namespace_id=ns.id,
                path_prefix="/team/",
                operations={"read"},
            )
        except PermissionDeniedError:
            pytest.fail(
                "team_admin with '/team/' admin grant could not grant on '/team/' "
                "(check_permission must not strip the trailing slash)"
            )


# ---------------------------------------------------------------------------
# LIKE wildcard escaping
# ---------------------------------------------------------------------------


class TestLikeEscaping:
    """PrefixQueryLiteralMatching: _ and % in paths must not act as wildcards."""

    @pytest.mark.asyncio
    async def test_underscore_not_matched_as_wildcard(self, sqlite_store):
        """Files under /my_dir/ must NOT appear when listing /myXdir/."""
        now = utc_now()
        await sqlite_store.put_file(
            file=FileMeta(
                namespace_id="ns",
                path="/my_dir/report.txt",
                current_version_id="v1",
                current_version_number=1,
                created_at=now,
                updated_at=now,
            )
        )
        # List a prefix where _ would match any character as a wildcard.
        results, _ = await sqlite_store.list_dir(namespace_id="ns", directory="/myXdir/", recursive=True, limit=10_000)
        assert results == [], f"Expected empty list, got {[r.path for r in results]}"

        # Regression guard: list with the underscore-containing prefix and verify a sibling
        # path (same length, different char) is NOT returned. Without LIKE escaping,
        # '/my_dir/%' treats '_' as a single-char SQL wildcard and would also match
        # '/myZdir/file.txt', producing a false positive.
        await sqlite_store.put_file(
            file=FileMeta(
                namespace_id="ns",
                path="/myZdir/file.txt",
                current_version_id="v2",
                current_version_number=1,
                created_at=now,
                updated_at=now,
            )
        )
        results2, _ = await sqlite_store.list_dir(
            namespace_id="ns", directory="/my_dir/", recursive=True, limit=10_000
        )
        paths2 = [r.path for r in results2]
        assert "/myZdir/file.txt" not in paths2, "underscore in prefix acted as SQL wildcard — LIKE escaping is broken"

    @pytest.mark.asyncio
    async def test_underscore_prefix_finds_own_file(self, sqlite_store):
        """Listing /my_dir/ must return files actually under /my_dir/."""
        now = utc_now()
        await sqlite_store.put_file(
            file=FileMeta(
                namespace_id="ns",
                path="/my_dir/report.txt",
                current_version_id="v1",
                current_version_number=1,
                created_at=now,
                updated_at=now,
            )
        )
        results, _ = await sqlite_store.list_dir(namespace_id="ns", directory="/my_dir/", recursive=True, limit=10_000)
        paths = [r.path for r in results]
        assert "/my_dir/report.txt" in paths

    @pytest.mark.asyncio
    async def test_percent_in_prefix_matches_literally(self, sqlite_store):
        """A path containing '%' is found when listed by its exact prefix."""
        now = utc_now()
        await sqlite_store.put_file(
            file=FileMeta(
                namespace_id="ns",
                path="/data%2F/file.txt",
                current_version_id="v1",
                current_version_number=1,
                created_at=now,
                updated_at=now,
            )
        )
        results, _ = await sqlite_store.list_dir(
            namespace_id="ns", directory="/data%2F/", recursive=True, limit=10_000
        )
        paths = [r.path for r in results]
        assert "/data%2F/file.txt" in paths

    @pytest.mark.asyncio
    async def test_percent_does_not_match_arbitrary_paths(self, sqlite_store):
        """Listing /data%2F/ must not return paths that merely satisfy /data??/."""
        now = utc_now()
        await sqlite_store.put_file(
            file=FileMeta(
                namespace_id="ns",
                path="/dataXYZ/file.txt",
                current_version_id="v1",
                current_version_number=1,
                created_at=now,
                updated_at=now,
            )
        )
        results, _ = await sqlite_store.list_dir(
            namespace_id="ns", directory="/data%2F/", recursive=True, limit=10_000
        )
        assert results == [], f"Expected empty, got {[r.path for r in results]}"

        # Regression guard: a path whose prefix matches only when '%' is treated as a
        # SQL wildcard must NOT be returned. Without LIKE escaping, the pattern
        # '/data%2F/%' would match '/data/2F/extra.txt' because '%' matches any sequence.
        await sqlite_store.put_file(
            file=FileMeta(
                namespace_id="ns",
                path="/data/2F/extra.txt",
                current_version_id="v2",
                current_version_number=1,
                created_at=now,
                updated_at=now,
            )
        )
        results2, _ = await sqlite_store.list_dir(
            namespace_id="ns", directory="/data%2F/", recursive=True, limit=10_000
        )
        paths2 = [r.path for r in results2]
        assert "/data/2F/extra.txt" not in paths2, "percent in prefix acted as SQL wildcard — LIKE escaping is broken"


# ---------------------------------------------------------------------------
# No-CAS write retry on version collision
# ---------------------------------------------------------------------------


class _InjectRaceStore(SQLiteMetadataStore):
    """SQLiteMetadataStore subclass that injects a competing put_version the first time
    get_file is called for a specific path, simulating a version-number race."""

    def __init__(self, db_path: str, *, inject_path: str) -> None:
        super().__init__(db_path)
        self._inject_path = inject_path
        self._injected = False

    async def get_file(self, *, namespace_id: str, path: str) -> FileMeta | None:
        result = await super().get_file(namespace_id=namespace_id, path=path)
        if path == self._inject_path and not self._injected and result is not None:
            self._injected = True
            # Insert the next version so the caller will collide on version_number.
            competing = _version(
                namespace_id, file_id=result.id, num=result.current_version_number + 1, content_hash="race"
            )
            await super().put_version(version=competing)
        return result


@contextlib.asynccontextmanager
async def _racing_vfs(tmp_path, *, store_class: type[_InjectRaceStore], inject_path: str):
    """Yield a VFS whose metadata store is ``store_class`` racing on ``inject_path``."""
    config = VFSConfig(
        metadata_store_uri=f"sqlite:///{tmp_path / 'race.db'}",
        blob_store_uri=f"file://{tmp_path / 'blobs'}/",
        otel_enabled=False,
        audit_log_enabled=False,
    )
    vfs = VFS(config)
    # Swap the metadata store with the racing version before initialize().
    vfs._meta = store_class(str(tmp_path / "race.db"), inject_path=inject_path)
    await vfs._meta.initialize()
    try:
        yield vfs
    finally:
        await vfs._meta.close()


@pytest_asyncio.fixture
async def racing_vfs(tmp_path):
    """VFS instance backed by the racing store."""
    async with _racing_vfs(tmp_path, store_class=_InjectRaceStore, inject_path="/a.txt") as vfs:
        yield vfs


class TestVersionCollisionError:
    """NoCASVersionCollision — stores expose VersionCollisionError, VFS retries."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation", PUBLISH_OPERATIONS)
    async def test_stale_publish_does_not_hide_newer_version(self, vfs_no_audit, operation):
        """StalePublishDoesNotHideNewerVersion / StaleCopyRollbackDeleteRetry on SQLite."""
        await check_stale_publish_does_not_hide_newer_version(
            vfs_no_audit, operation=operation, namespace_name=f"stale-{operation}"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation", PUBLISH_OPERATIONS)
    async def test_current_version_moved_before_every_attempt_exhausts(self, vfs_no_audit, operation):
        """PublishCollisionRetriesExhausted when another version is current before every attempt."""
        await check_current_version_moved_before_every_attempt_exhausts(
            vfs_no_audit, operation=operation, namespace_name=f"moved-{operation}"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation", CREATE_OPERATIONS)
    async def test_concurrent_create_lands_as_next_version(self, vfs_no_audit, operation):
        """ConcurrentCreateBothSucceed on SQLite."""
        await check_concurrent_create_lands_as_next_version(
            vfs_no_audit, operation=operation, namespace_name=f"create-{operation}"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation", CREATE_OPERATIONS)
    async def test_create_race_with_expected_version_raises_destination_exists(self, vfs_no_audit, operation):
        await check_create_race_with_expected_version_raises_destination_exists(
            vfs_no_audit, operation=operation, namespace_name=f"create-cas-{operation}"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation", PUBLISH_OPERATIONS)
    async def test_publish_after_displacing_move_lands_on_the_path_owner(self, vfs_no_audit, operation):
        await check_publish_after_displacing_move_lands_on_the_path_owner(
            vfs_no_audit, operation=operation, namespace_name=f"displaced-{operation}"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation", CREATE_OPERATIONS)
    async def test_expected_version_ahead_of_the_read_conflicts(self, vfs_no_audit, operation):
        await check_expected_version_ahead_of_the_read_conflicts(
            vfs_no_audit, operation=operation, namespace_name=f"cas-ahead-{operation}"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation", CREATE_OPERATIONS)
    async def test_expected_version_publish_after_move_conflicts(self, vfs_no_audit, operation):
        await check_expected_version_publish_after_move_conflicts(
            vfs_no_audit, operation=operation, namespace_name=f"cas-moved-{operation}"
        )

    @pytest.mark.asyncio
    async def test_rollback_to_tombstone_after_move_conflicts(self, vfs_no_audit):
        await check_rollback_to_tombstone_after_move_conflicts(vfs_no_audit, namespace_name="tombstone-moved")

    @pytest.mark.asyncio
    async def test_write_after_move_lands_at_named_path(self, vfs_no_audit):
        await check_write_after_move_lands_at_named_path(vfs_no_audit, namespace_name="moved-away")

    @pytest.mark.asyncio
    async def test_write_after_move_onto_new_owner(self, vfs_no_audit):
        await check_write_after_move_onto_new_owner(vfs_no_audit, namespace_name="new-owner")

    @pytest.mark.asyncio
    async def test_compare_and_swap_publish_of_an_existing_number_raises_version_collision(self, sqlite_store):
        """A put_version conditioned on the current version whose version number already exists raises
        VersionCollisionError, not IntegrityError, and leaves the file unchanged."""
        file_meta = await create_file(sqlite_store, ns="ns", path="/a.txt")
        await sqlite_store.put_version(version=_version("ns", file_id=file_meta.id, num=1))
        await sqlite_store.put_version(version=_version("ns", file_id=file_meta.id, num=2), expected_version=1)

        with pytest.raises(VersionCollisionError):
            await sqlite_store.put_version(version=_version("ns", file_id=file_meta.id, num=2), expected_version=2)

        current = await sqlite_store.get_file_by_id(file_id=file_meta.id)
        assert current.current_version_number == 2

    @pytest.mark.asyncio
    async def test_store_raises_version_collision_on_duplicate_version_number(self, sqlite_store):
        """BaseSqlMetadataStore.put_version must raise VersionCollisionError (not
        IntegrityError) when two no-CAS writes collide on the same version_number."""
        file_meta = await create_file(sqlite_store, ns="ns", path="/a.txt")
        v1 = _version("ns", file_id=file_meta.id, num=1)
        await sqlite_store.put_version(version=v1)

        # Simulate a racing writer: insert a version with the same number using
        # a separate VersionMeta (different id, same version_number).
        from ulid import ULID

        v2 = VersionMeta(
            id=str(ULID()),
            file_id=file_meta.id,
            namespace_id="ns",
            version_number=2,
            content_hash="h_racer",
            size=10,
            created_at=utc_now(),
            created_by="racer",
        )
        await sqlite_store.put_version(version=v2)

        # Now try to insert another v2 — must get VersionCollisionError.
        from ulid import ULID as _ULID

        duplicate = VersionMeta(
            id=str(_ULID()),
            file_id=file_meta.id,
            namespace_id="ns",
            version_number=2,
            content_hash="h_duplicate",
            size=10,
            created_at=utc_now(),
            created_by="racer2",
        )
        with pytest.raises(VersionCollisionError):
            await sqlite_store.put_version(version=duplicate)

    @pytest.mark.asyncio
    async def test_cas_conflict_raises_conflict_error(self, sqlite_store):
        """expected_version mismatch must raise ConflictError, not VersionCollisionError."""
        file_meta = await create_file(sqlite_store, ns="ns", path="/b.txt")
        v1 = _version("ns", file_id=file_meta.id, num=1)
        await sqlite_store.put_version(version=v1)
        v2 = _version("ns", file_id=file_meta.id, num=2)
        with pytest.raises(ConflictError):
            await sqlite_store.put_version(version=v2, expected_version=99)

    @pytest.mark.asyncio
    async def test_vfs_write_retries_on_injected_race(self, racing_vfs):
        """VFS.write retries when the store signals VersionCollisionError, and the
        write ultimately lands at version N+2 after the race at N+1."""
        admin = await racing_vfs.create_principal("admin")
        ns = await racing_vfs.create_namespace("ns-race", principal_id=admin.id)
        await racing_vfs.bootstrap_admin(principal_id=admin.id, namespace_id=ns.id)
        await racing_vfs.grant(
            grantor_id=admin.id,
            grantee_id=admin.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"write"},
        )

        # First write: creates version 1.
        v1 = await racing_vfs.write("/a.txt", namespace_id=ns.id, data=b"v1", principal_id=admin.id)
        assert v1.version_number == 1

        # Second write: the racing metadata store will inject a competing version 2 between
        # get_file and put_version, forcing a VersionCollisionError on the first
        # attempt. The retry reads version 2 (from the injected racer) and
        # successfully writes version 3.
        async with no_task_leaks(action="raise"):
            v_retry = await racing_vfs.write("/a.txt", namespace_id=ns.id, data=b"v_retry", principal_id=admin.id)
        # The injected racer took version 2; VFS retry lands at 3.
        assert v_retry.version_number == 3

    @pytest.mark.asyncio
    async def test_vfs_rollback_retries_on_injected_race(self, racing_vfs):
        """RollbackCollisionRetries: a rollback that loses the version number to a racing
        writer retries and lands on top of it, restoring the target's content."""
        admin = await racing_vfs.create_principal("admin")
        ns = await racing_vfs.create_namespace("ns-race", principal_id=admin.id)
        await racing_vfs.bootstrap_admin(principal_id=admin.id, namespace_id=ns.id)
        await racing_vfs.grant(
            grantor_id=admin.id,
            grantee_id=admin.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"read", "write"},
        )
        v1 = await racing_vfs.write("/a.txt", namespace_id=ns.id, data=b"v1", principal_id=admin.id)

        async with no_task_leaks(action="raise"):
            restored = await racing_vfs.rollback("/a.txt", namespace_id=ns.id, target_version=1, principal_id=admin.id)

        assert restored.version_number == 3
        assert restored.parent_version_id == v1.id
        assert await racing_vfs.read("/a.txt", namespace_id=ns.id, principal_id=admin.id) == b"v1"

    @pytest.mark.asyncio
    async def test_vfs_delete_retries_on_injected_race(self, racing_vfs):
        """DeleteCollisionRetries: a delete that loses the version number to a racing
        writer retries and tombstones the file on top of it."""
        admin = await racing_vfs.create_principal("admin")
        ns = await racing_vfs.create_namespace("ns-race", principal_id=admin.id)
        await racing_vfs.bootstrap_admin(principal_id=admin.id, namespace_id=ns.id)
        await racing_vfs.grant(
            grantor_id=admin.id,
            grantee_id=admin.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"write", "delete"},
        )
        await racing_vfs.write("/a.txt", namespace_id=ns.id, data=b"v1", principal_id=admin.id)

        async with no_task_leaks(action="raise"):
            tombstone = await racing_vfs.delete("/a.txt", namespace_id=ns.id, principal_id=admin.id)

        assert tombstone.version_number == 3
        assert tombstone.is_tombstone

    @pytest.mark.asyncio
    async def test_vfs_copy_retries_on_injected_race(self, tmp_path):
        """CopyCollisionRetries: a copy onto an existing file that loses the version number to a
        racing writer retries and lands on top of it."""
        async with _racing_vfs(tmp_path, store_class=_InjectRaceStore, inject_path="/b.txt") as vfs:
            admin = await vfs.create_principal("admin")
            ns = await vfs.create_namespace("ns-race", principal_id=admin.id)
            await vfs.bootstrap_admin(principal_id=admin.id, namespace_id=ns.id)
            await vfs.grant(
                grantor_id=admin.id,
                grantee_id=admin.id,
                namespace_id=ns.id,
                path_prefix="/",
                operations={"read", "write"},
            )
            await vfs.write("/a.txt", namespace_id=ns.id, data=b"source", principal_id=admin.id)
            await vfs.write("/b.txt", namespace_id=ns.id, data=b"old", principal_id=admin.id)

            async with no_task_leaks(action="raise"):
                copied = await vfs.copy(namespace_id=ns.id, src="/a.txt", dst="/b.txt", principal_id=admin.id)

            assert copied.version_number == 3
            assert await vfs.read("/b.txt", namespace_id=ns.id, principal_id=admin.id) == b"source"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("replacement", ["another file", "no file"])
    async def test_vfs_rollback_refuses_a_path_no_longer_holding_its_file(self, tmp_path, replacement):
        """RollbackKeepsFileIdentity: when the retry finds a different file or no file at the
        path, the rollback raises ConflictError and publishes no version."""

        class _ReplacedAfterRaceStore(_InjectRaceStore):
            async def get_file(self, *, namespace_id: str, path: str) -> FileMeta | None:
                injected_before = self._injected
                result = await super().get_file(namespace_id=namespace_id, path=path)
                if injected_before and result is not None and path == self._inject_path:
                    return None if replacement == "no file" else result.model_copy(update={"id": "another-file"})
                return result

        async with _racing_vfs(tmp_path, store_class=_ReplacedAfterRaceStore, inject_path="/a.txt") as vfs:
            admin = await vfs.create_principal("admin")
            ns = await vfs.create_namespace("ns-race", principal_id=admin.id)
            await vfs.bootstrap_admin(principal_id=admin.id, namespace_id=ns.id)
            await vfs.grant(
                grantor_id=admin.id,
                grantee_id=admin.id,
                namespace_id=ns.id,
                path_prefix="/",
                operations={"write"},
            )
            await vfs.write("/a.txt", namespace_id=ns.id, data=b"v1", principal_id=admin.id)

            with pytest.raises(ConflictError):
                await vfs.rollback("/a.txt", namespace_id=ns.id, target_version=1, principal_id=admin.id)

            file_meta = await SQLiteMetadataStore.get_file(vfs._meta, namespace_id=ns.id, path="/a.txt")
            history, _ = await vfs._meta.list_versions(file_id=file_meta.id, limit=10)
            assert [version.version_number for version in history] == [2, 1]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation", ["write", "rollback", "delete"])
    async def test_vfs_publish_raises_collision_when_retries_run_out(self, tmp_path, operation):
        """PublishCollisionRetriesExhausted: a racer that takes the next version number on every
        attempt exhausts the retry budget, and the collision reaches the caller."""

        class _AlwaysRacingStore(_InjectRaceStore):
            async def get_file(self, *, namespace_id: str, path: str) -> FileMeta | None:
                self._injected = False
                return await super().get_file(namespace_id=namespace_id, path=path)

        async with _racing_vfs(tmp_path, store_class=_AlwaysRacingStore, inject_path="/a.txt") as vfs:
            admin = await vfs.create_principal("admin")
            ns = await vfs.create_namespace("ns-race", principal_id=admin.id)
            await vfs.bootstrap_admin(principal_id=admin.id, namespace_id=ns.id)
            await vfs.grant(
                grantor_id=admin.id,
                grantee_id=admin.id,
                namespace_id=ns.id,
                path_prefix="/",
                operations={"write", "delete"},
            )
            await vfs.write("/a.txt", namespace_id=ns.id, data=b"v1", principal_id=admin.id)
            calls = {
                "write": lambda: vfs.write("/a.txt", namespace_id=ns.id, data=b"v2", principal_id=admin.id),
                "rollback": lambda: vfs.rollback(
                    "/a.txt", namespace_id=ns.id, target_version=1, principal_id=admin.id
                ),
                "delete": lambda: vfs.delete("/a.txt", namespace_id=ns.id, principal_id=admin.id),
            }

            with pytest.raises(VersionCollisionError):
                await calls[operation]()

    @pytest.mark.asyncio
    async def test_vfs_write_cas_conflict_not_retried(self, vfs_no_audit):
        """ConflictError from expected_version CAS must propagate immediately."""
        admin = await vfs_no_audit.create_principal("admin3")
        ns = await vfs_no_audit.create_namespace("ns-cas", principal_id=admin.id)
        await vfs_no_audit.bootstrap_admin(principal_id=admin.id, namespace_id=ns.id)
        await vfs_no_audit.grant(
            grantor_id=admin.id,
            grantee_id=admin.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"write"},
        )

        await vfs_no_audit.write("/c.txt", namespace_id=ns.id, data=b"v1", principal_id=admin.id)
        await vfs_no_audit.write("/c.txt", namespace_id=ns.id, data=b"v2", principal_id=admin.id)

        with pytest.raises(ConflictError):
            await vfs_no_audit.write(
                "/c.txt", namespace_id=ns.id, data=b"stale", principal_id=admin.id, expected_version=1
            )

    @pytest.mark.asyncio
    async def test_concurrent_no_cas_writes_both_succeed(self, vfs_no_audit):
        """Two concurrent no-CAS writes on the same file both succeed with
        distinct version numbers (last-writer-wins semantics with retry)."""
        admin = await vfs_no_audit.create_principal("admin4")
        ns = await vfs_no_audit.create_namespace("ns-concurrent", principal_id=admin.id)
        await vfs_no_audit.bootstrap_admin(principal_id=admin.id, namespace_id=ns.id)
        await vfs_no_audit.grant(
            grantor_id=admin.id,
            grantee_id=admin.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"write"},
        )

        # Seed the file.
        await vfs_no_audit.write("/d.txt", namespace_id=ns.id, data=b"seed", principal_id=admin.id)

        async with no_task_leaks(action="raise"):
            results = await asyncio.gather(
                vfs_no_audit.write("/d.txt", namespace_id=ns.id, data=b"writer_a", principal_id=admin.id),
                vfs_no_audit.write("/d.txt", namespace_id=ns.id, data=b"writer_b", principal_id=admin.id),
            )

        version_numbers = {r.version_number for r in results}
        seed_version = 1
        assert len(version_numbers) == 2, f"Expected two distinct version numbers, got {version_numbers}"
        assert all(v > seed_version for v in version_numbers), (
            f"Both results must have version numbers > seed ({seed_version}), got {version_numbers}"
        )
