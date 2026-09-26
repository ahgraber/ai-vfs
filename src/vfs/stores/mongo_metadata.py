"""MongoDB-backed metadata store, implemented with Motor's async client.

Importable only when the ``mongo`` extra (``motor``) is installed; the URI resolver guards
the import and raises an actionable error otherwise. ``motor`` is imported at module scope,
so this module must not be imported unless the driver is present.

Mirrors the observable behavior of :class:`~vfs.stores.sql_metadata.BaseSqlMetadataStore`
so files and versions round-trip identically across adapters:

* ``datetime`` fields (``created_at``, ``updated_at``, ``timestamp``) are stored as ISO-8601
  strings via :meth:`datetime.isoformat` and parsed back with
  :meth:`datetime.fromisoformat`. Native BSON datetimes are deliberately *not* used because
  they lose sub-millisecond precision and tz fidelity, which would break exact equality with
  the Pydantic models and diverge from the SQL adapters.
* ``search_meta`` (versions) and ``detail`` (audit events) are stored as native subdocuments
  (plain dicts) — the explicit cross-adapter requirement for Mongo.
* ``Permission.operations`` (a set) is stored as a sorted list and read back as a ``set``.

Connection model: unlike the SQL base store, Motor's ``AsyncIOMotorClient`` is
concurrency-safe and owns its own connection pool, so this store needs **no**
``asyncio.Lock`` and **no** transaction ContextVar — concurrent coroutines can issue
operations directly against the client. The client is created lazily in :meth:`initialize`
(not in ``__init__``), so constructing the store opens no connection.

Transactions: :meth:`transaction` is a documented best-effort no-op on standalone MongoDB
(see :meth:`transaction`). Multi-document callers must order writes so partial failure is
non-destructive (see the file-operations ``MoveFile`` design); this store does not thread a
session through operations or use replica-set transactions.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import posixpath
import re
from typing import Any, AsyncIterator

from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorDatabase
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from vfs.access.evaluate import allowed
from vfs.access.predicate import mongo_visible_predicate
from vfs.errors import ConflictError, DestinationExistsError, VersionCollisionError
from vfs.models import (
    AuditEvent,
    DirectoryEntry,
    FileMeta,
    Namespace,
    Permission,
    Principal,
    RetentionPolicy,
    SearchArtifact,
    VersionMeta,
)
from vfs.stores._gc_cursor import (
    format_file_gc_cursor,
    format_version_gc_cursor,
    parse_file_gc_cursor,
    parse_version_gc_cursor,
)

#: Database name used when the URI path is empty (e.g. ``mongodb://localhost``).
_DEFAULT_DB_NAME = "aifs"


def _require_canonical(path: str) -> None:
    """Raise ValueError if path is not absolute or not canonical (no '..' / '.' / '//')."""
    if not path.startswith("/"):
        raise ValueError(f"path_prefix must be absolute, got {path!r}")
    check = path[:-1] if (path.endswith("/") and path != "/") else path
    if check != posixpath.normpath(check):
        raise ValueError(f"path_prefix must be canonical (no '..' or '.' segments, no repeated slashes); got {path!r}")


def _server_utc_iso(offset: timedelta = timedelta(0)) -> dict[str, Any]:
    """Return an aggregation expression for the server's UTC time plus ``offset`` as ISO text.

    Coordination timestamps (blob touches, reclaim fences, GC leases) use the MongoDB
    server clock (``$$NOW``), not the application clock, so replicas whose host clocks drift
    still agree on grace windows and expiries.  The text has the same shape as
    ``datetime.isoformat()`` so it sorts against values these fields already hold.
    """
    return {
        "$dateToString": {
            "date": {"$add": ["$$NOW", int(offset.total_seconds() * 1000)]},
            "format": "%Y-%m-%dT%H:%M:%S.%L000+00:00",
            "timezone": "UTC",
        }
    }


def _fence_released() -> list[dict[str, Any]]:
    """Return ``$or`` branches for "no live reclaim fence holds this blob", on the server clock."""
    return [
        {"reclaim_owner": None},
        {"reclaim_owner": {"$exists": False}},
        {"$expr": {"$lte": ["$reclaim_expires_at", _server_utc_iso()]}},
    ]


def _scope_is_trash(scope: str) -> bool:
    """Return whether ``scope`` is the trash prefix or below it, where trash entries are listed."""
    return scope == "/.trash" or scope.startswith("/.trash/")


def _parent_key(directory: str) -> str:
    """Return the stored ``parent_path`` key for a directory: ``/src/`` and ``/src`` give ``/src``."""
    return directory.rstrip("/") or "/"


def _search_file_clauses(
    namespace_id: str,
    scope: str,
    parent_path: str | None,
    read_rules: list[Permission] | None,
) -> list[dict[str, Any]]:
    """Return the ``$and`` clauses selecting live search files in ``scope``, trash only in a trash scope."""
    clauses: list[dict[str, Any]] = [
        {"namespace_id": namespace_id, "is_deleted": False, "path": {"$regex": f"^{re.escape(scope)}"}}
    ]
    if parent_path is not None:
        clauses.append({"parent_path": _parent_key(parent_path)})
    if not _scope_is_trash(scope):
        clauses.append({"path": {"$not": {"$regex": "^/\\.trash/"}}})
    if read_rules is not None:
        clauses.append(_visible_files(read_rules))
    return clauses


def _visible_files(read_rules: list[Permission]) -> dict[str, Any]:
    """Return a query matching files readable under ``read_rules``.

    A trash entry with a recorded former path is governed by it, every other file by its
    own path — the same per-row rule as the SQL adapter's ``_permission_path``.
    """
    trash_with_former = {"path": {"$regex": "^/\\.trash/"}, "former_path": {"$type": "string"}}
    return {
        "$or": [
            {"$and": [{"$nor": [trash_with_former]}, mongo_visible_predicate(read_rules, "path")]},
            {"$and": [trash_with_former, mongo_visible_predicate(read_rules, "former_path")]},
        ]
    }


class MongoMetadataStore:
    """MetadataStore implementation backed by MongoDB via Motor.

    See the module docstring for the connection model, datetime/subdocument storage rules,
    and the best-effort ``transaction()`` contract.
    """

    def __init__(self, uri: str) -> None:
        """Store the URI; open no connection.

        The resolver passes the full URI (e.g. ``mongodb://host/db``). The client and the
        resolved database are created in :meth:`initialize`, not here — the URI-resolution
        unit test asserts no connection is opened at construction. The database name carried
        in the URI path is resolved from the client in :meth:`initialize` via the stable
        public ``get_default_database`` API (defaulting to ``"aifs"`` when the path is empty),
        which avoids depending on the deprecated ``pymongo.uri_parser`` internals.
        """
        self._uri = uri
        self._client: AsyncIOMotorClient | None = None
        self._database: AsyncIOMotorDatabase | None = None

    # --- Lifecycle ---

    async def initialize(self) -> None:
        """Create the Motor client, resolve the database, and create indexes."""
        self._client = AsyncIOMotorClient(self._uri)
        # get_default_database reads the db from the URI path; fall back to _DEFAULT_DB_NAME.
        self._database = self._client.get_default_database(default=_DEFAULT_DB_NAME)
        db = self._db
        await db.files.create_index([("namespace_id", 1), ("path", 1)], unique=True)
        await db.files.create_index([("id", 1)], unique=True)
        await db.files.create_index([("namespace_id", 1), ("parent_path", 1)])
        await db.versions.create_index([("file_id", 1), ("version_number", 1)], unique=True)
        await db.versions.create_index([("file_id", 1), ("version_number", -1)])
        await db.versions.create_index([("content_hash", 1)])
        await db.permissions.create_index([("principal_id", 1), ("namespace_id", 1), ("path_prefix", 1)], unique=True)
        await db.names.create_index([("entity_type", 1), ("entity_id", 1)], unique=True)
        await db.names.create_index([("entity_type", 1), ("display_name", 1)], unique=True)
        # Enforce the domain primary keys the SQL schema declares (see vfs.stores.schema):
        # each entity's id is unique within its collection.
        await db.versions.create_index([("id", 1)], unique=True)
        await db.audit_events.create_index([("event_id", 1)], unique=True)
        await db.namespaces.create_index([("id", 1)], unique=True)
        await db.principals.create_index([("id", 1)], unique=True)
        await db.permissions.create_index([("id", 1)], unique=True)
        await db.blobs.create_index([("content_hash", 1)], unique=True)
        await db.gc_leases.create_index([("name", 1)], unique=True)
        await db.gc_progress.create_index([("name", 1)], unique=True)
        await db.reindex_progress.create_index([("key", 1)], unique=True)
        await db.index_profiles.create_index([("provider_key", 1)], unique=True)

    async def close(self) -> None:
        """Close the Motor client; safe to call when never initialized."""
        if self._client is not None:
            self._client.close()
            self._client = None
            self._database = None

    @property
    def _db(self) -> AsyncIOMotorDatabase:
        if self._database is None:
            raise RuntimeError(f"{type(self).__name__} is not initialized; call initialize() first")
        return self._database

    # --- File operations ---

    async def put_file(self, file_meta: FileMeta) -> None:
        """Insert or replace a file record, keyed by (namespace_id, path).

        On update only the mutable pointer/state fields are overwritten; ``created_at`` is
        preserved via ``$setOnInsert`` so re-putting an existing path keeps its original
        creation time. This mirrors the SQL base store, whose upsert ``set_`` list excludes
        ``created_at``.
        """
        owner = await self._db.files.find_one(
            {"namespace_id": file_meta.namespace_id, "path": file_meta.path},
            {"id": 1},
        )
        if owner is not None and owner["id"] != file_meta.id:
            raise DestinationExistsError(f"path is owned by another file: {file_meta.namespace_id}:{file_meta.path}")
        await self._db.files.update_one(
            {"id": file_meta.id},
            {
                "$set": {
                    "namespace_id": file_meta.namespace_id,
                    "path": file_meta.path,
                    "parent_path": posixpath.dirname(file_meta.path),
                    "former_path": file_meta.former_path,
                    "current_version_id": file_meta.current_version_id,
                    "current_version_number": file_meta.current_version_number,
                    "updated_at": file_meta.updated_at.isoformat(),
                    "is_deleted": file_meta.is_deleted,
                },
                "$setOnInsert": {
                    "id": file_meta.id,
                    "created_at": file_meta.created_at.isoformat(),
                },
            },
            upsert=True,
        )

    async def get_file(self, namespace_id: str, path: str) -> FileMeta | None:
        """Return the file record for namespace_id/path, or None if absent."""
        doc = await self._db.files.find_one({"namespace_id": namespace_id, "path": path})
        if doc is None:
            return None
        return self._doc_to_file(doc)

    async def get_file_by_id(self, file_id: str) -> FileMeta | None:
        """Return a file by stable identity, including tombstones."""
        doc = await self._db.files.find_one({"id": file_id})
        return None if doc is None else self._doc_to_file(doc)

    async def lock_files_for_update(self, file_ids: list[str]) -> list[FileMeta]:
        """Return files in identity order; Mongo uses document-level atomic CAS on writes."""
        cursor = self._db.files.find({"id": {"$in": file_ids}}).sort("id", 1)
        return [self._doc_to_file(doc) async for doc in cursor]

    async def rename_file(self, file_id: str, src_path: str, dst_path: str) -> None:
        """Rename one file with a compare-and-swap on the observed source path."""
        try:
            result = await self._db.files.update_one(
                {"id": file_id, "path": src_path},
                {"$set": {"path": dst_path, "parent_path": posixpath.dirname(dst_path)}},
            )
        except DuplicateKeyError as exc:
            raise DestinationExistsError(f"destination is already owned: {dst_path}") from exc
        if result.matched_count == 0:
            raise ConflictError(f"rename source changed for file {file_id}")

    async def rename_prefix(self, namespace_id: str, src_prefix: str, dst_prefix: str) -> list[tuple[str, str, str]]:
        """Rename live prefix members in destination order on the best-effort store."""
        cursor = self._db.files.find(
            {
                "namespace_id": namespace_id,
                "path": {"$regex": f"^{re.escape(src_prefix)}"},
                "is_deleted": False,
            }
        )
        moved = [(doc["id"], doc["path"], dst_prefix + doc["path"][len(src_prefix) :]) async for doc in cursor]
        moved.sort(key=lambda item: item[2])
        source_ids = [file_id for file_id, _, _ in moved]
        destinations = [dst for _, _, dst in moved]
        occupied = await self._db.files.find_one(
            {
                "namespace_id": namespace_id,
                "path": {"$in": destinations},
                "id": {"$nin": source_ids},  # typos:disable
            }
        )
        if occupied is not None:
            raise DestinationExistsError(f"destination is already owned: {occupied['path']}")
        completed = []
        for file_id, src, dst in moved:
            await self.rename_file(file_id, src, dst)
            completed.append((file_id, src, dst))
        return completed

    async def displace_to_trash(self, file_id: str) -> FileMeta:
        """Move an owner to its collision-free trash path."""
        doc = await self._db.files.find_one({"id": file_id})
        if doc is None:
            raise ConflictError(f"file identity {file_id!r} does not exist")
        trash_path = f"/.trash/{file_id}/{posixpath.basename(doc['path'])}"
        updated = await self._db.files.find_one_and_update(
            {"id": file_id, "path": doc["path"]},
            {
                "$set": {
                    "path": trash_path,
                    "parent_path": posixpath.dirname(trash_path),
                    "former_path": doc["path"],
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        if updated is None:
            raise ConflictError(f"displacement source changed for file {file_id}")
        return self._doc_to_file(updated)

    async def restore_from_trash(self, file_id: str, src_path: str, dst_path: str) -> None:
        """Restore a displaced file from its observed trash path and clear its former path.

        One conditional update on ``(id, src_path)``, so a concurrent move of the entry
        raises ``ConflictError`` instead of being overridden.
        """
        try:
            result = await self._db.files.update_one(
                {"id": file_id, "path": src_path},
                {"$set": {"path": dst_path, "parent_path": posixpath.dirname(dst_path), "former_path": None}},
            )
        except DuplicateKeyError as exc:
            raise DestinationExistsError(f"destination is already owned: {dst_path}") from exc
        if result.matched_count == 0:
            raise ConflictError(f"restore source changed for file {file_id}")

    async def delete_file(self, namespace_id: str, path: str) -> None:
        """Hard-delete the file record (use put_version with is_tombstone for soft delete)."""
        await self._db.files.delete_one({"namespace_id": namespace_id, "path": path})

    async def list_dir(
        self,
        namespace_id: str,
        path_prefix: str,
        *,
        recursive: bool = False,
        after: str | None = None,
        limit: int,
        include_trash: bool = False,
        read_rules: list[Permission] | None = None,
    ) -> tuple[list[FileMeta], bool]:
        """Return up to ``limit`` live files after path ``after`` in byte order, and whether more follow."""
        query: dict[str, Any] = {"namespace_id": namespace_id, "is_deleted": False}
        if recursive:
            query["path"] = {"$regex": f"^{re.escape(path_prefix)}"}
        else:
            query["parent_path"] = _parent_key(path_prefix)
        if not include_trash and not _scope_is_trash(path_prefix):
            query.setdefault("$and", []).append({"path": {"$not": {"$regex": "^/\\.trash/"}}})
        if read_rules is not None:
            query.setdefault("$and", []).append(_visible_files(read_rules))
        if after is not None:
            query.setdefault("$and", []).append({"path": {"$gt": after}})
        docs = [doc async for doc in self._db.files.find(query).sort("path", 1).limit(limit + 1)]
        return [self._doc_to_file(doc) for doc in docs[:limit]], len(docs) > limit

    async def list_children(
        self,
        namespace_id: str,
        path_prefix: str,
        *,
        after: tuple[str, bool] | None = None,
        limit: int,
        include_trash: bool = False,
        read_rules: list[Permission] | None = None,
    ) -> tuple[list[FileMeta | DirectoryEntry], bool]:
        """Return direct files and child directories of ``path_prefix`` by name, file first on a tie."""
        prefix = path_prefix if path_prefix.endswith("/") else path_prefix + "/"
        clauses: list[dict[str, Any]] = [
            {"namespace_id": namespace_id, "is_deleted": False, "path": {"$regex": f"^{re.escape(prefix)}"}}
        ]
        if not include_trash and not prefix.startswith("/.trash/"):
            clauses.append({"path": {"$not": {"$regex": "^/\\.trash/"}}})
        if read_rules is not None:
            clauses.append(_visible_files(read_rules))
        pipeline: list[dict[str, Any]] = [
            {"$match": {"$and": clauses}},
            {
                "$addFields": {
                    "_ls_remainder": {
                        "$substrCP": ["$path", len(prefix), {"$subtract": [{"$strLenCP": "$path"}, len(prefix)]}]
                    }
                }
            },
            {"$addFields": {"_ls_slash": {"$indexOfCP": ["$_ls_remainder", "/"]}}},
            {
                "$addFields": {
                    "_ls_is_dir": {"$gte": ["$_ls_slash", 0]},
                    "_ls_name": {
                        "$cond": [
                            {"$gte": ["$_ls_slash", 0]},
                            {"$substrCP": ["$_ls_remainder", 0, "$_ls_slash"]},
                            "$_ls_remainder",
                        ]
                    },
                }
            },
        ]
        if after is not None:
            after_name, after_is_dir = after
            pipeline.append(
                {
                    "$match": {
                        "$or": [
                            {"_ls_name": {"$gt": after_name}},
                            {"_ls_name": after_name, "_ls_is_dir": {"$gt": after_is_dir}},
                        ]
                    }
                }
            )
        pipeline += [
            {"$sort": {"path": 1}},
            {"$group": {"_id": {"name": "$_ls_name", "is_dir": "$_ls_is_dir"}, "entry": {"$first": "$$ROOT"}}},
            {"$replaceRoot": {"newRoot": "$entry"}},
            {"$sort": {"_ls_name": 1, "_ls_is_dir": 1}},
            {"$limit": limit + 1},
        ]
        docs = [doc async for doc in self._db.files.aggregate(pipeline)]
        items: list[FileMeta | DirectoryEntry] = [
            DirectoryEntry(path=f"{prefix}{doc['_ls_name']}/") if doc["_ls_is_dir"] else self._doc_to_file(doc)
            for doc in docs[:limit]
        ]
        return items, len(docs) > limit

    async def list_search_files(
        self,
        namespace_id: str,
        scope: str,
        *,
        parent_path: str | None = None,
        read_rules: list[Permission] | None = None,
        after: str | None = None,
        limit: int,
    ) -> tuple[list[tuple[FileMeta, VersionMeta]], bool]:
        """Return live files in ``scope`` with their non-tombstone current versions, in path order."""
        clauses = _search_file_clauses(namespace_id, scope, parent_path, read_rules)
        if after is not None:
            clauses.append({"path": {"$gt": after}})
        pipeline: list[dict[str, Any]] = [
            {"$match": {"$and": clauses}},
            {"$sort": {"path": 1}},
            {
                "$lookup": {
                    "from": "versions",
                    "localField": "current_version_id",
                    "foreignField": "id",
                    "as": "_current",
                }
            },
            {"$unwind": "$_current"},
            {"$match": {"_current.is_tombstone": False}},
            {"$limit": limit + 1},
        ]
        docs = [doc async for doc in self._db.files.aggregate(pipeline)]
        return [(self._doc_to_file(doc), self._doc_to_version(doc["_current"])) for doc in docs[:limit]], (
            len(docs) > limit
        )

    async def visible_occurrences(
        self,
        namespace_id: str,
        scope: str,
        content_hashes: list[str],
        *,
        parent_path: str | None = None,
        read_rules: list[Permission] | None = None,
        after: tuple[str, str] | None = None,
        limit: int,
    ) -> tuple[list[tuple[FileMeta, VersionMeta]], bool]:
        """Return live files in ``scope`` whose current version holds one of ``content_hashes``.

        The query starts from the versions that hold the hashes (indexed on ``content_hash``)
        and keeps those that are their file's current version.
        """
        if not content_hashes:
            return [], False
        clauses = _search_file_clauses(namespace_id, scope, parent_path, read_rules)
        clauses.append({"$expr": {"$eq": ["$current_version_id", "$_current.id"]}})
        clauses.append({"_current.is_tombstone": False})
        if after is not None:
            after_hash, after_path = after
            clauses.append(
                {
                    "$or": [
                        {"_current.content_hash": {"$gt": after_hash}},
                        {"_current.content_hash": after_hash, "path": {"$gt": after_path}},
                    ]
                }
            )
        pipeline: list[dict[str, Any]] = [
            {"$match": {"namespace_id": namespace_id, "content_hash": {"$in": list(content_hashes)}}},
            {"$lookup": {"from": "files", "localField": "file_id", "foreignField": "id", "as": "_file"}},
            {"$unwind": "$_file"},
            {"$replaceRoot": {"newRoot": {"$mergeObjects": ["$_file", {"_current": "$$ROOT"}]}}},
            {"$match": {"$and": clauses}},
            {"$sort": {"_current.content_hash": 1, "path": 1}},
            {"$limit": limit + 1},
        ]
        docs = [doc async for doc in self._db.versions.aggregate(pipeline)]
        return [(self._doc_to_file(doc), self._doc_to_version(doc["_current"])) for doc in docs[:limit]], (
            len(docs) > limit
        )

    # --- Version operations ---

    async def put_version(self, version: VersionMeta, *, expected_version: int | None = None) -> None:
        """Persist a new version and advance the file's current-version pointer.

        When ``expected_version`` is set, the version document is INSERTED FIRST, then the
        pointer is advanced with an atomic ``find_one_and_update`` filtered by
        ``current_version_number == expected_version``. Insert-before-pointer ordering matters
        because there is no transaction to roll back on standalone MongoDB: were the pointer
        advanced first and the insert then failed (e.g. the unique
        ``(namespace_id, file_path, version_number)`` index, or a transient error), the
        pointer would reference a version that was never inserted. With insert-first the
        version always exists before the pointer moves. If the CAS matches no file document —
        the file was concurrently advanced, or does not exist — the just-inserted version is
        deleted and :class:`~vfs.errors.ConflictError` is raised, preserving the
        no-orphan-on-conflict contract.

        Between the insert and the pointer advance a concurrent latest-version read may
        briefly observe the new version before it is pointed-to (or, on conflict, before it
        is removed). This is an accepted best-effort-store tradeoff — the spec declares
        standalone MongoDB non-atomic for multi-document writes — not present on the SQL
        adapters, which serialize on a single connection.
        """
        version_doc = self._version_to_doc(version)
        pointer = {
            "current_version_id": version.id,
            "current_version_number": version.version_number,
            "updated_at": version.created_at.isoformat(),
            "is_deleted": version.is_tombstone,
        }

        try:
            await self._db.versions.insert_one(version_doc)
        except DuplicateKeyError as exc:
            raise VersionCollisionError(
                f"version_number collision: file {version.file_id} version {version.version_number}"
            ) from exc
        file_query: dict[str, Any] = {"id": version.file_id}
        if expected_version is not None:
            file_query["current_version_number"] = expected_version
        result = await self._db.files.update_one(file_query, {"$set": pointer})
        if result.matched_count == 0:
            await self._db.versions.delete_one({"id": version.id})
            raise ConflictError(f"CAS conflict for file {version.file_id}")

    async def get_version(self, file_id: str, version_number: int | None = None) -> VersionMeta | None:
        """Return the specified version, or the latest for a stable file identity."""
        query: dict[str, Any] = {"file_id": file_id}
        if version_number is not None:
            query["version_number"] = version_number
        doc = await self._db.versions.find_one(query, sort=[("version_number", -1)])
        if doc is None:
            return None
        return self._doc_to_version(doc)

    async def list_versions(
        self,
        file_id: str,
        *,
        version_before: int | None = None,
        after: int | None = None,
        limit: int,
    ) -> tuple[list[VersionMeta], bool]:
        """Return up to ``limit`` versions newest-first below both bounds, and whether more follow."""
        query: dict[str, Any] = {"file_id": file_id}
        bounds = [bound for bound in (version_before, after) if bound is not None]
        if bounds:
            query["version_number"] = {"$lt": min(bounds)}
        cursor = self._db.versions.find(query).sort("version_number", -1).limit(limit + 1)
        docs = [doc async for doc in cursor]
        return [self._doc_to_version(doc) for doc in docs[:limit]], len(docs) > limit

    async def get_current_versions(
        self,
        namespace_id: str,
        file_ids: list[str],
    ) -> dict[str, VersionMeta]:
        """Fetch current versions for file identities in chunks of 500."""
        result: dict[str, VersionMeta] = {}
        for offset in range(0, len(file_ids), 500):
            chunk = file_ids[offset : offset + 500]
            files_cursor = self._db.files.find(
                {"namespace_id": namespace_id, "id": {"$in": chunk}},
                {"id": 1, "path": 1, "current_version_id": 1},
            )
            file_docs = [doc async for doc in files_cursor]
            by_version = {doc["current_version_id"]: doc for doc in file_docs}
            version_cursor = self._db.versions.find({"id": {"$in": list(by_version)}})
            async for doc in version_cursor:
                version = self._doc_to_version(doc)
                file_doc = by_version[version.id]
                result[file_doc["id"]] = version
        return result

    async def list_files_for_reindex(
        self,
        namespace_id: str,
        scope: str,
        *,
        after: str | None,
        limit: int,
    ) -> list[FileMeta]:
        """Return live files in stable identity order for resumable reindexing.

        Trash entries are included exactly when ``scope`` is in the trash, matching the set
        ``count_search_stragglers`` checks for the same scope.
        """
        path_match: dict[str, Any] = {"$regex": f"^{re.escape(scope)}"}
        if not _scope_is_trash(scope):
            path_match["$not"] = {"$regex": "^/\\.trash/"}
        query: dict[str, Any] = {"namespace_id": namespace_id, "path": path_match, "is_deleted": False}
        if after is not None:
            query["id"] = {"$gt": after}
        cursor = self._db.files.find(query).sort("id", 1).limit(limit)
        return [self._doc_to_file(doc) async for doc in cursor]

    async def count_search_stragglers(
        self,
        namespace_id: str,
        scope: str,
        read_rules: list[Permission],
        provider_key: str,
        accepted_params_hashes: set[str],
        *,
        parent_path: str | None = None,
    ) -> int:
        """Count stale current artifacts in the visible scope with one aggregation."""
        clauses = _search_file_clauses(namespace_id, scope, parent_path, read_rules)
        pipeline: list[dict[str, Any]] = [
            {"$match": {"$and": clauses}},
            {
                "$lookup": {
                    "from": "versions",
                    "localField": "current_version_id",
                    "foreignField": "id",
                    "as": "current",
                }
            },
            {"$unwind": "$current"},
            {
                "$project": {
                    "content_hash": "$current.content_hash",
                    "artifact": {"$getField": {"field": provider_key, "input": "$current.search_meta"}},
                }
            },
            {
                "$match": {
                    "$nor": [
                        {
                            "$expr": {
                                "$and": [
                                    {"$eq": ["$artifact.content_hash", "$content_hash"]},
                                    {"$in": ["$artifact.params_hash", sorted(accepted_params_hashes)]},
                                    {"$in": ["$artifact.status", ["ready", "failed", "unsupported"]]},
                                ]
                            }
                        }
                    ]
                }
            },
            {"$count": "stragglers"},
        ]
        result = [doc async for doc in self._db.files.aggregate(pipeline)]
        return result[0]["stragglers"] if result else 0

    # --- Permissions ---

    async def check_permission(self, principal_id: str, namespace_id: str, path: str, operation: str) -> bool:
        """Return True if the principal's most-specific matching rule allows operation."""
        return allowed(await self.get_permissions(principal_id, namespace_id), path, operation)

    async def get_permissions(self, principal_id: str, namespace_id: str) -> list[Permission]:
        """Return all permission rules for one principal and namespace."""
        cursor = self._db.permissions.find({"principal_id": principal_id, "namespace_id": namespace_id})
        return [self._doc_to_permission(doc) async for doc in cursor]

    async def set_permission(self, permission: Permission) -> None:
        """Insert or replace the permission entry for the (principal, namespace, path_prefix) scope."""
        _require_canonical(permission.path_prefix)
        await self._db.permissions.update_one(
            {
                "principal_id": permission.principal_id,
                "namespace_id": permission.namespace_id,
                "path_prefix": permission.path_prefix,
            },
            {
                "$set": {
                    "id": permission.id,
                    "principal_id": permission.principal_id,
                    "namespace_id": permission.namespace_id,
                    "path_prefix": permission.path_prefix,
                    "operations": sorted(permission.operations),
                    "created_at": permission.created_at.isoformat(),
                }
            },
            upsert=True,
        )

    async def has_any_admin(self, namespace_id: str) -> bool:
        """Return True if any permission in the namespace lists `admin` among its operations."""
        doc = await self._db.permissions.find_one({"namespace_id": namespace_id, "operations": "admin"})
        return doc is not None

    # --- Audit ---

    async def append_audit_event(self, event: AuditEvent) -> None:
        """Append an immutable audit record."""
        await self._db.audit_events.insert_one(
            {
                "event_id": event.event_id,
                "timestamp": event.timestamp.isoformat(),
                "namespace_id": event.namespace_id,
                "principal_id": event.principal_id,
                "operation": event.operation,
                "path": event.path,
                "version_id": event.version_id,
                "detail": event.detail,
                "trace_id": event.trace_id,
            }
        )

    # --- Search metadata ---

    def native_text_search(self):
        """Return None; MongoDB does not expose the NativeTextSearch capability.

        MongoDB has no native FTS5/tsvector equivalent accessible through this adapter.
        Regex and fulltext searches on a MongoDB backend are permanently deferred for this
        phase: fulltext is rejected as unsupported; regex is unavailable via the
        accelerated path and no brute-force fallback is provided for Mongo this phase.
        """
        return None

    async def update_search_meta(self, version_id: str, search_meta: dict) -> None:
        """Update the search_meta field on a version record."""
        await self._db.versions.update_one({"id": version_id}, {"$set": {"search_meta": search_meta}})

    async def get_search_meta_batch(self, version_ids: list[str]) -> dict[str, dict]:
        """Return the search_meta manifest for each of the given version IDs.

        Version IDs with no matching record are omitted from the result.
        """
        if not version_ids:
            return {}
        cursor = self._db.versions.find(
            {"id": {"$in": version_ids}},
            projection={"id": 1, "search_meta": 1},
        )
        return {doc["id"]: (doc.get("search_meta") or {}) async for doc in cursor}

    async def update_search_artifact(self, version_id: str, provider_key: str, artifact: SearchArtifact) -> None:
        """Merge a single provider artifact into the search_meta manifest.

        Uses ``$set`` with a dotted key so only the named provider key is
        overwritten; other provider keys in the manifest are preserved.
        """
        await self._db.versions.update_one(
            {"id": version_id},
            {"$set": {f"search_meta.{provider_key}": artifact.to_dict()}},
        )

    # --- Name resolution ---

    async def set_name(self, entity_type: str, entity_id: str, display_name: str) -> None:
        """Register or replace the display name for an entity.

        Registering or renaming the *same* entity updates its display name (the upsert is
        keyed by ``(entity_type, entity_id)``). Claiming a ``display_name`` already held by a
        *different* entity of the same ``entity_type`` violates the unique
        ``(entity_type, display_name)`` index; the resulting
        :class:`~pymongo.errors.DuplicateKeyError` is translated to
        :class:`~vfs.errors.ConflictError`. There is no transaction to poison on standalone
        MongoDB, so the store stays usable after the rejected write.
        """
        try:
            await self._db.names.update_one(
                {"entity_type": entity_type, "entity_id": entity_id},
                {"$set": {"display_name": display_name}},
                upsert=True,
            )
        except DuplicateKeyError as exc:
            raise ConflictError(
                f"display name {display_name!r} is already in use for entity_type {entity_type!r}"
            ) from exc

    async def resolve_name(self, entity_type: str, display_name: str) -> str | None:
        """Return the entity ID for a display name, or None if not found."""
        doc = await self._db.names.find_one({"entity_type": entity_type, "display_name": display_name})
        return doc["entity_id"] if doc else None

    # --- GC ---

    async def list_reclaimable_versions(
        self,
        policy: RetentionPolicy,
        namespace_id: str | None = None,
        *,
        after: str | None = None,
        limit: int | None = None,
    ) -> list[VersionMeta] | tuple[list[VersionMeta], str | None]:
        """Return reclaimable versions in pages of at most ``limit`` versions.

        Files are visited in ``(namespace_id, id)`` order and each file's excess versions
        newest-first, so a page may stop inside one file's history; the cursor then names
        that file and the last version returned. A call also visits at most ``limit`` files,
        so a page's work is bounded whatever the length of any one history.
        """
        if limit is None:
            reclaimable: list[VersionMeta] = []
            cursor = None
            while True:
                page, cursor = await self.list_reclaimable_versions(policy, namespace_id, after=cursor, limit=1000)
                reclaimable.extend(page)
                if cursor is None:
                    return reclaimable
        # Versions only append, so the newest content version is the current one, or the last
        # content of a deleted file; keeping at least one honors ``keep_current_version``.
        keep_recent = max(policy.max_recent_versions, 1 if policy.keep_current_version else 0)
        resume_namespace, resume_file_id, below_version = parse_version_gc_cursor(after)
        file_query: dict[str, Any] = {}
        if namespace_id:
            file_query["namespace_id"] = namespace_id
        if resume_namespace is not None:
            # An unfinished file is visited again, from below its last returned version.
            same_file = {"$gte" if below_version is not None else "$gt": resume_file_id}
            file_query["$or"] = [
                {"namespace_id": {"$gt": resume_namespace}},
                {"namespace_id": resume_namespace, "id": same_file},
            ]
        file_docs = [
            doc
            async for doc in self._db.files.find(file_query, projection=["namespace_id", "id"])
            .sort([("namespace_id", 1), ("id", 1)])
            .limit(limit + 1)
        ]

        reclaimable = []
        for file_doc in file_docs[:limit]:
            content = {"namespace_id": file_doc["namespace_id"], "file_id": file_doc["id"], "is_tombstone": False}
            clauses: list[dict[str, Any]] = [content]
            if keep_recent > 0:
                # The oldest of the N most recent content versions; everything below it is excess.
                newest = [
                    doc
                    async for doc in self._db.versions.find(content, projection=["version_number"])
                    .sort("version_number", -1)
                    .skip(keep_recent - 1)
                    .limit(1)
                ]
                if not newest:
                    continue
                clauses.append({"version_number": {"$lt": newest[0]["version_number"]}})
            if policy.keep_first_version:
                clauses.append({"version_number": {"$ne": 1}})
            if (file_doc["namespace_id"], file_doc["id"]) == (
                resume_namespace,
                resume_file_id,
            ) and below_version is not None:
                clauses.append({"version_number": {"$lt": below_version}})
            reclaimable.extend(
                [
                    self._doc_to_version(doc)
                    async for doc in self._db.versions.find({"$and": clauses})
                    .sort("version_number", -1)
                    .limit(limit - len(reclaimable))
                ]
            )
            if len(reclaimable) == limit:
                last = reclaimable[-1]
                return reclaimable, format_version_gc_cursor(last.namespace_id, last.file_id, last.version_number)
        if len(file_docs) <= limit:
            return reclaimable, None
        last_file = file_docs[limit - 1]
        return reclaimable, format_version_gc_cursor(last_file["namespace_id"], last_file["id"], None)

    async def list_files_for_gc(
        self,
        namespace_id: str | None,
        *,
        after: str | None,
        limit: int,
    ) -> tuple[list[FileMeta], str | None]:
        """Return files, live or deleted, in ``(namespace_id, id)`` order for resumable GC."""
        query: dict[str, Any] = {}
        if namespace_id:
            query["namespace_id"] = namespace_id
        if after is not None:
            after_namespace, after_file_id = parse_file_gc_cursor(after)
            query["$or"] = [
                {"namespace_id": {"$gt": after_namespace}},
                {"namespace_id": after_namespace, "id": {"$gt": after_file_id}},
            ]
        docs = [doc async for doc in self._db.files.find(query).sort([("namespace_id", 1), ("id", 1)]).limit(limit)]
        page = [self._doc_to_file(doc) for doc in docs]
        cursor = format_file_gc_cursor(page[-1].namespace_id, page[-1].id) if len(page) == limit else None
        return page, cursor

    async def iter_versions_for_gc(
        self,
        namespace_id: str,
        file_id: str,
        *,
        after: tuple[datetime, int] | None = None,
    ) -> AsyncIterator[VersionMeta]:
        """Yield a file's non-tombstone versions ordered by (created_at, version_number).

        ``after`` resumes strictly after that position. Designed as a coarse enumerator for
        the tier-window evaluator in :class:`~vfs.gc.GarbageCollector`; adapters stay
        agnostic about tier semantics.
        """
        query: dict[str, Any] = {"namespace_id": namespace_id, "file_id": file_id, "is_tombstone": False}
        if after is not None:
            created_at = after[0].isoformat()
            query["$or"] = [
                {"created_at": {"$gt": created_at}},
                {"created_at": created_at, "version_number": {"$gt": after[1]}},
            ]
        cursor = self._db.versions.find(query).sort([("created_at", 1), ("version_number", 1)])
        async for doc in cursor:
            yield self._doc_to_version(doc)

    async def delete_versions(self, version_ids: list[str]) -> None:
        """Hard-delete version records by ID."""
        if not version_ids:
            return
        await self._db.versions.delete_many({"id": {"$in": version_ids}})

    async def has_version_references(self, content_hash: str) -> bool:
        """Return True if any version record references the given content hash."""
        doc = await self._db.versions.find_one({"content_hash": content_hash})
        return doc is not None

    async def touch_blob(self, content_hash: str) -> bool:
        """Register or refresh a blob unless a live reclaim claim owns it.

        MongoDB rejects ``$expr`` in an upsert's filter, so the server-clock fence check and
        the registration are two statements: refresh the row if no live fence holds it;
        otherwise insert the row if it is absent.  The insert leaves an existing (fenced)
        row unchanged, so a live fence is never overwritten; a race with a concurrent
        writer or an expiring fence returns ``False`` and the caller retries.
        """
        if await self._refresh_unfenced_blob(content_hash):
            return True
        try:
            result = await self._db.blobs.update_one(
                {"content_hash": content_hash},
                [
                    {
                        "$set": {
                            "first_seen_at": {"$ifNull": ["$first_seen_at", _server_utc_iso()]},
                            "last_touched_at": {"$ifNull": ["$last_touched_at", _server_utc_iso()]},
                        }
                    }
                ],
                upsert=True,
            )
        except DuplicateKeyError:
            return False
        return result.upserted_id is not None

    async def retouch_blob_in_txn(self, content_hash: str) -> bool:
        """Refresh an existing blob unless a live reclaim claim owns it."""
        return await self._refresh_unfenced_blob(content_hash)

    async def _refresh_unfenced_blob(self, content_hash: str) -> bool:
        """Refresh an existing blob row and clear an expired fence; false if a live fence holds it."""
        result = await self._db.blobs.update_one(
            {"content_hash": content_hash, "$or": _fence_released()},
            [
                {
                    "$set": {
                        "last_touched_at": _server_utc_iso(),
                        "reclaim_owner": None,
                        "reclaim_expires_at": None,
                    }
                }
            ],
        )
        return result.matched_count > 0

    async def list_reclaimable_blobs(
        self,
        grace: timedelta,
        *,
        after: str | None,
        limit: int,
    ) -> list[str]:
        """Return unreferenced, old, unfenced hashes in stable keyset order."""
        match: dict[str, Any] = {
            "$expr": {"$lt": ["$last_touched_at", _server_utc_iso(-grace)]},
            "$or": _fence_released(),
        }
        if after is not None:
            match["content_hash"] = {"$gt": after}
        pipeline = [
            {"$match": match},
            {"$sort": {"content_hash": 1}},
            {
                "$lookup": {
                    "from": "versions",
                    "localField": "content_hash",
                    "foreignField": "content_hash",
                    "as": "references",
                }
            },
            {"$match": {"references": {"$size": 0}}},
            {"$limit": limit},
            {"$project": {"content_hash": 1}},
        ]
        return [doc["content_hash"] async for doc in self._db.blobs.aggregate(pipeline)]

    async def claim_blob_for_reclaim(
        self,
        content_hash: str,
        owner: str,
        ttl: timedelta,
        *,
        grace: timedelta,
    ) -> bool:
        """Claim a hash when its touch is outside grace and no live claim exists."""
        result = await self._db.blobs.update_one(
            {
                "content_hash": content_hash,
                "$expr": {"$lt": ["$last_touched_at", _server_utc_iso(-grace)]},
                "$or": _fence_released(),
            },
            [{"$set": {"reclaim_owner": {"$literal": owner}, "reclaim_expires_at": _server_utc_iso(ttl)}}],
        )
        return result.matched_count > 0

    async def verify_and_renew_reclaim(self, content_hash: str, owner: str, ttl: timedelta) -> bool:
        """Renew a still-live reclaim claim owned by ``owner``."""
        result = await self._db.blobs.update_one(
            {
                "content_hash": content_hash,
                "reclaim_owner": owner,
                "$expr": {"$gt": ["$reclaim_expires_at", _server_utc_iso()]},
            },
            [{"$set": {"reclaim_expires_at": _server_utc_iso(ttl)}}],
        )
        return result.matched_count > 0

    async def clear_reclaim(self, content_hash: str, owner: str) -> None:
        """Clear a reclaim claim only when owned by ``owner``."""
        await self._db.blobs.update_one(
            {"content_hash": content_hash, "reclaim_owner": owner},
            {"$set": {"reclaim_owner": None, "reclaim_expires_at": None}},
        )

    async def delete_blob_row_if_owner(self, content_hash: str, owner: str) -> bool:
        """Delete a registry row only while its claim is owned by ``owner``."""
        result = await self._db.blobs.delete_one({"content_hash": content_hash, "reclaim_owner": owner})
        return result.deleted_count > 0

    async def list_registered_blob_hashes(self) -> list[str]:
        """Return every blob-registry hash for consistency repair."""
        cursor = self._db.blobs.find({}, {"content_hash": 1}).sort("content_hash", 1)
        return [doc["content_hash"] async for doc in cursor]

    async def acquire_gc_lease(self, name: str, owner: str, ttl: timedelta) -> bool:
        """Acquire an absent, expired, or already-owned GC lease.

        As in :meth:`touch_blob`, the server-clock expiry check cannot sit in an upsert's
        filter: take over an expired or owned lease first, then create an absent one.
        """
        taken = await self._db.gc_leases.update_one(
            {
                "name": name,
                "$or": [{"$expr": {"$lte": ["$expires_at", _server_utc_iso()]}}, {"owner": owner}],
            },
            [{"$set": {"owner": {"$literal": owner}, "expires_at": _server_utc_iso(ttl)}}],
        )
        if taken.matched_count > 0:
            return True
        try:
            created = await self._db.gc_leases.update_one(
                {"name": name},
                [
                    {
                        "$set": {
                            "owner": {"$ifNull": ["$owner", {"$literal": owner}]},
                            "expires_at": {"$ifNull": ["$expires_at", _server_utc_iso(ttl)]},
                        }
                    }
                ],
                upsert=True,
            )
        except DuplicateKeyError:
            return False
        return created.upserted_id is not None

    async def renew_gc_lease(self, name: str, owner: str, ttl: timedelta) -> bool:
        """Renew an owned, live GC lease."""
        result = await self._db.gc_leases.update_one(
            {"name": name, "owner": owner, "$expr": {"$gt": ["$expires_at", _server_utc_iso()]}},
            [{"$set": {"expires_at": _server_utc_iso(ttl)}}],
        )
        return result.matched_count > 0

    async def release_gc_lease(self, name: str, owner: str) -> None:
        """Release an owned GC lease."""
        await self._db.gc_leases.delete_one({"name": name, "owner": owner})

    async def get_gc_cursor(self, name: str) -> str | None:
        """Return a persisted GC cursor."""
        doc = await self._db.gc_progress.find_one({"name": name})
        return None if doc is None else doc.get("cursor")

    async def set_gc_cursor(self, name: str, cursor: str | None) -> None:
        """Persist a GC cursor."""
        await self._db.gc_progress.update_one(
            {"name": name},
            {"$set": {"cursor": cursor}, "$setOnInsert": {"name": name}},
            upsert=True,
        )

    async def get_reindex_cursor(self, key: str) -> str | None:
        """Return a persisted reindex cursor."""
        doc = await self._db.reindex_progress.find_one({"key": key})
        return None if doc is None else doc.get("cursor")

    async def set_reindex_cursor(self, key: str, cursor: str | None) -> None:
        """Persist a reindex cursor."""
        await self._db.reindex_progress.update_one(
            {"key": key},
            {"$set": {"cursor": cursor}, "$setOnInsert": {"key": key}},
            upsert=True,
        )

    async def clear_reindex_cursor(self, key: str) -> None:
        """Remove a completed reindex cursor."""
        await self._db.reindex_progress.delete_one({"key": key})

    async def get_index_profile(self, provider_key: str) -> tuple[str, set[str]] | None:
        """Return serving and accepted hashes for a provider."""
        doc = await self._db.index_profiles.find_one({"provider_key": provider_key})
        if doc is None:
            return None
        return doc["serving_params_hash"], set(doc["accepted_params_hashes"])

    async def set_index_profile(self, provider_key: str, serving: str, accepted: set[str]) -> None:
        """Persist serving and accepted hashes for a provider."""
        await self._db.index_profiles.update_one(
            {"provider_key": provider_key},
            {
                "$set": {
                    "serving_params_hash": serving,
                    "accepted_params_hashes": sorted(accepted),
                },
                "$setOnInsert": {"provider_key": provider_key},
            },
            upsert=True,
        )

    # --- Entity persistence ---

    async def put_namespace(self, namespace: Namespace) -> None:
        """Persist a namespace record, keyed by id."""
        retention = namespace.retention_policy.model_dump() if namespace.retention_policy else None
        await self._db.namespaces.update_one(
            {"id": namespace.id},
            {
                "$set": {
                    "id": namespace.id,
                    "display_name": namespace.display_name,
                    "created_at": namespace.created_at.isoformat(),
                    "created_by": namespace.created_by,
                    "retention_policy": retention,
                }
            },
            upsert=True,
        )

    async def put_principal(self, principal: Principal) -> None:
        """Persist a principal record, keyed by id."""
        await self._db.principals.update_one(
            {"id": principal.id},
            {
                "$set": {
                    "id": principal.id,
                    "display_name": principal.display_name,
                    "principal_type": principal.principal_type,
                    "created_at": principal.created_at.isoformat(),
                }
            },
            upsert=True,
        )

    # --- Transactions ---

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        """Best-effort no-op transaction on every MongoDB deployment.

        This yields without opening a session, so multi-document writes are not rolled back
        as a unit, even on a replica set that could support a transaction. Callers performing
        multi-document mutations MUST NOT rely on rollback for non-destructiveness; they MUST
        order writes so partial failure is non-destructive (see the file-operations ``MoveFile`` design). This is the
        deliberate Phase 2 design decision — no session is threaded through operations.
        """
        yield

    # --- Document mapping helpers ---

    @staticmethod
    def _doc_to_file(doc: dict[str, Any]) -> FileMeta:
        return FileMeta(
            id=doc["id"],
            namespace_id=doc["namespace_id"],
            path=doc["path"],
            current_version_id=doc["current_version_id"],
            current_version_number=doc["current_version_number"],
            created_at=datetime.fromisoformat(doc["created_at"]),
            updated_at=datetime.fromisoformat(doc["updated_at"]),
            is_deleted=bool(doc["is_deleted"]),
            former_path=doc.get("former_path"),
        )

    @staticmethod
    def _version_to_doc(version: VersionMeta) -> dict[str, Any]:
        return {
            "id": version.id,
            "file_id": version.file_id,
            "namespace_id": version.namespace_id,
            "version_number": version.version_number,
            "content_hash": version.content_hash,
            "size": version.size,
            "created_at": version.created_at.isoformat(),
            "created_by": version.created_by,
            "is_tombstone": version.is_tombstone,
            "search_meta": version.search_meta,
            "parent_version_id": version.parent_version_id,
        }

    @staticmethod
    def _doc_to_version(doc: dict[str, Any]) -> VersionMeta:
        return VersionMeta(
            id=doc["id"],
            file_id=doc["file_id"],
            namespace_id=doc["namespace_id"],
            version_number=doc["version_number"],
            content_hash=doc["content_hash"],
            size=doc["size"],
            created_at=datetime.fromisoformat(doc["created_at"]),
            created_by=doc["created_by"],
            is_tombstone=bool(doc["is_tombstone"]),
            search_meta=doc["search_meta"] if doc.get("search_meta") else {},
            parent_version_id=doc.get("parent_version_id"),
        )

    @staticmethod
    def _doc_to_permission(doc: dict[str, Any]) -> Permission:
        return Permission(
            id=doc["id"],
            principal_id=doc["principal_id"],
            namespace_id=doc["namespace_id"],
            path_prefix=doc["path_prefix"],
            operations=set(doc["operations"]),
            created_at=datetime.fromisoformat(doc["created_at"]),
        )
