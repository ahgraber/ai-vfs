"""MongoDB-backed metadata store, implemented with Motor's async client.

Importable only when the ``mongo`` extra (``motor``) is installed.  ``motor`` is imported at
module scope, so import this module only after the URI resolver has checked that the driver is
present.

The store matches the observable behavior of ``BaseSqlMetadataStore`` in ``vfs.stores.sql_metadata``,
so files and versions round-trip identically across adapters:

* ``datetime`` fields (``created_at``, ``updated_at``, ``timestamp``) are stored as ISO-8601
  strings through ``datetime.isoformat`` and parsed back as UTC; text with no offset reads as UTC.
  Native BSON datetimes are not used: they lose sub-millisecond precision and time-zone
  information, which would break exact equality with the Pydantic models and diverge from the
  SQL adapters.
* ``search_meta`` (versions) and ``detail`` (audit events) are stored as native subdocuments
  (plain dicts).  A ``search_meta`` field name is its provider key in URL-safe base64
  (``encode_provider_key``), because a key may hold a ``.`` or start with ``$``.
* ``Permission.operations`` (a set) is stored as a sorted list and read back as a ``set``.

Connection model: Motor's ``AsyncIOMotorClient`` is concurrency-safe and owns its connection
pool, so the store has no per-task transaction state.  Concurrent coroutines issue operations
directly against the client.  ``initialize`` creates the client, not ``__init__``, so
constructing the store opens no connection.

Transactions: ``transaction`` yields and opens no session, on every MongoDB deployment.  The
store runs no multi-document transaction, so the VFS orders its writes to make a partial
failure non-destructive.

Compare-and-swap: ``put_version`` inserts the version document, then advances the file's
pointer with an update filtered on ``current_version_number``.  An update that matches nothing
is the conflict, and ``put_version`` deletes the inserted version document.

Path prefixes: a prefix becomes an anchored ``$regex`` after ``re.escape``, so it matches
literally.
"""

from __future__ import annotations

import base64
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
import posixpath
import re
from typing import Any, AsyncIterator

from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorDatabase
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from vfs._paths import TRASH_PREFIX, dir_prefix, in_trash, parent_key, require_canonical
from vfs._timestamps import parse_stored_utc, require_utc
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

#: Matches every path in the trash prefix.
_TRASH_REGEX = f"^{re.escape(TRASH_PREFIX)}"


def encode_provider_key(key: str) -> str:
    """Return the field name under which a version's ``search_meta`` stores the artifact of provider ``key``.

    MongoDB reads a ``.`` in a field path as a nested field and refuses a field name that starts
    with ``$``, and shipped provider keys such as ``vfs.sqlite_fts5`` hold a dot.  The field name
    is the key in URL-safe base64, which holds neither character.

    Examples:
        Find the versions that have no artifact from a provider, in the MongoDB shell or a driver:

        ```python
        field = f"search_meta.{encode_provider_key('vfs.my_search')}"
        missing = versions.find({field: {"$exists": False}})
        ```
    """
    return base64.urlsafe_b64encode(key.encode()).decode()


def decode_provider_key(field: str) -> str:
    """Return the provider key that a ``search_meta`` field name stores; the inverse of ``encode_provider_key``.

    Raises:
        ValueError: ``field`` is not a field name that ``encode_provider_key`` returns.
    """
    return base64.urlsafe_b64decode(field.encode()).decode()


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


def _search_file_clauses(
    scope: str,
    *,
    namespace_id: str,
    parent_dir: str | None,
    read_rules: list[Permission] | None,
) -> list[dict[str, Any]]:
    """Return the ``$and`` clauses selecting live search files in ``scope``, trash only in a trash scope."""
    clauses: list[dict[str, Any]] = [
        {"namespace_id": namespace_id, "is_deleted": False, "path": {"$regex": f"^{re.escape(scope)}"}}
    ]
    if parent_dir is not None:
        clauses.append({"parent_path": parent_key(parent_dir)})
    if not in_trash(scope):
        clauses.append({"path": {"$not": {"$regex": _TRASH_REGEX}}})
    if read_rules is not None:
        clauses.append(_visible_files(read_rules))
    return clauses


def _visible_files(read_rules: list[Permission]) -> dict[str, Any]:
    """Return a query matching files readable under ``read_rules``.

    A trash entry with a recorded former path is governed by it, every other file by its
    own path — the same per-row rule as the SQL adapter's ``_permission_path``.
    """
    trash_with_former = {"path": {"$regex": _TRASH_REGEX}, "former_path": {"$type": "string"}}
    return {
        "$or": [
            {"$and": [{"$nor": [trash_with_former]}, mongo_visible_predicate(read_rules, field="path")]},
            {"$and": [trash_with_former, mongo_visible_predicate(read_rules, field="former_path")]},
        ]
    }


class MongoMetadataStore:
    """``MetadataStore`` on MongoDB through Motor.

    Call ``initialize()`` before reading or writing records, and ``close()`` when done.  The module
    docstring states the connection model, the storage rules for datetimes and subdocuments, and
    the transaction behavior.
    """

    def __init__(self, uri: str) -> None:
        """Store the URI and open no connection.

        ``uri`` is the full URI, for example ``mongodb://host/db``.  The database name is the URI path,
        and ``"aifs"`` when the path is empty.  ``initialize`` creates the client and resolves the database.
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

    async def put_file(self, *, file: FileMeta) -> None:
        """Insert or update the file record, as ``MetadataStore.put_file`` requires.

        One upsert matches the file's identity together with its namespace and path, and keeps
        ``created_at``.  A record that matches nothing is inserted, so a unique index decides any
        conflict: when the file's identity is stored, at another path, the call raises
        ``ConflictError``, also when another file owns this path; when the same record was
        inserted concurrently, the call retries once and updates it; otherwise another file owns
        the path, also when it was created concurrently, and the call raises ``DestinationExistsError``.
        """
        key = {"id": file.id, "namespace_id": file.namespace_id, "path": file.path}
        update = {
            "$set": {
                "parent_path": posixpath.dirname(file.path),
                "former_path": file.former_path,
                "current_version_id": file.current_version_id,
                "current_version_number": file.current_version_number,
                "updated_at": file.updated_at.isoformat(),
                "is_deleted": file.is_deleted,
            },
            "$setOnInsert": {"created_at": file.created_at.isoformat()},
        }
        for attempt in range(2):
            try:
                await self._db.files.update_one(key, update, upsert=True)
            except DuplicateKeyError as exc:
                # Not every server names the violated index, so read the identity to tell the cases apart.
                holder = await self._db.files.find_one({"id": file.id}, {"_id": 0, **dict.fromkeys(key, 1)})
                if holder is None:
                    raise DestinationExistsError(
                        f"path is owned by another file: {file.namespace_id}:{file.path}"
                    ) from exc
                if holder != key:
                    raise ConflictError(f"file {file.id} exists at another path; rename it instead") from exc
                # A concurrent writer inserted this same record first; the retry updates it.
                if attempt == 1:
                    raise ConflictError(f"file {file.id} kept changing during the write") from exc
            else:
                return

    async def get_file(self, *, namespace_id: str, path: str) -> FileMeta | None:
        """Return the file record for namespace_id/path, or None if absent."""
        doc = await self._db.files.find_one({"namespace_id": namespace_id, "path": path})
        if doc is None:
            return None
        return self._doc_to_file(doc)

    async def get_file_by_id(self, *, file_id: str) -> FileMeta | None:
        """Return a file by stable identity, including tombstones."""
        doc = await self._db.files.find_one({"id": file_id})
        return None if doc is None else self._doc_to_file(doc)

    async def lock_files_for_update(self, *, file_ids: list[str]) -> list[FileMeta]:
        """Return the records in id order and lock nothing, as ``MetadataStore.lock_files_for_update`` allows."""
        cursor = self._db.files.find({"id": {"$in": file_ids}}).sort("id", 1)
        return [self._doc_to_file(doc) async for doc in cursor]

    async def rename_file(self, *, file_id: str, src: str, dst: str) -> None:
        """Rename one live file with a compare-and-swap on the observed source path."""
        try:
            result = await self._db.files.update_one(
                {"id": file_id, "path": src, "is_deleted": False},
                {"$set": {"path": dst, "parent_path": posixpath.dirname(dst)}},
            )
        except DuplicateKeyError as exc:
            raise DestinationExistsError(f"destination is already owned: {dst}") from exc
        if result.matched_count == 0:
            raise ConflictError(f"rename source changed for file {file_id}")

    async def rename_dir(self, *, namespace_id: str, src: str, dst: str) -> list[tuple[str, str, str]]:
        """Check every destination, then rename the live files below ``src`` one at a time, shorter source paths first.

        The files move without a transaction.  A destination taken after the check, or a file moved by
        another writer, raises the error of ``rename_file`` and leaves the earlier renames in place.
        """
        cursor = self._db.files.find(
            {
                "namespace_id": namespace_id,
                "path": {"$regex": f"^{re.escape(src)}"},
                "is_deleted": False,
            }
        )
        moved = [(doc["id"], doc["path"], dst + doc["path"][len(src) :]) async for doc in cursor]
        # Shorter source paths move first: when dst is an ancestor of src, a file's new path can
        # be the old path of a shorter source, which then has left it.
        moved.sort(key=lambda item: (len(item[1]), item[2]))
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
        for file_id, old_path, new_path in moved:
            await self.rename_file(file_id=file_id, src=old_path, dst=new_path)
            completed.append((file_id, old_path, new_path))
        return completed

    async def displace_to_trash(self, *, file_id: str, src: str, is_deleted: bool) -> FileMeta:
        """Move an owner from ``src`` to its collision-free trash path while it still has the observed state."""
        trash_path = f"{TRASH_PREFIX}{file_id}/{posixpath.basename(src)}"
        updated = await self._db.files.find_one_and_update(
            {"id": file_id, "path": src, "is_deleted": is_deleted},
            {"$set": {"path": trash_path, "parent_path": posixpath.dirname(trash_path), "former_path": src}},
            return_document=ReturnDocument.AFTER,
        )
        if updated is None:
            raise ConflictError(f"file {file_id} is no longer at {src} with is_deleted={is_deleted}")
        return self._doc_to_file(updated)

    async def restore_from_trash(self, *, file_id: str, src: str, dst: str) -> None:
        """Restore the file with one update filtered on ``(id, src)``, and clear ``former_path``.

        Raises:
            ConflictError: the file is not at ``src``, or no file has the id.
            DestinationExistsError: another file owns ``dst``.
        """
        try:
            result = await self._db.files.update_one(
                {"id": file_id, "path": src},
                {"$set": {"path": dst, "parent_path": posixpath.dirname(dst), "former_path": None}},
            )
        except DuplicateKeyError as exc:
            raise DestinationExistsError(f"destination is already owned: {dst}") from exc
        if result.matched_count == 0:
            raise ConflictError(f"restore source changed for file {file_id}")

    async def list_dir(
        self,
        *,
        namespace_id: str,
        directory: str,
        recursive: bool = False,
        after: str | None = None,
        limit: int,
        include_trash: bool = False,
        read_rules: list[Permission] | None = None,
    ) -> tuple[list[FileMeta], bool]:
        """Return up to ``limit`` live files after path ``after`` in byte order, and whether more follow."""
        query: dict[str, Any] = {"namespace_id": namespace_id, "is_deleted": False}
        if recursive:
            query["path"] = {"$regex": f"^{re.escape(directory)}"}
        else:
            query["parent_path"] = parent_key(directory)
        if not include_trash and not in_trash(directory):
            query.setdefault("$and", []).append({"path": {"$not": {"$regex": _TRASH_REGEX}}})
        if read_rules is not None:
            query.setdefault("$and", []).append(_visible_files(read_rules))
        if after is not None:
            query.setdefault("$and", []).append({"path": {"$gt": after}})
        docs = [doc async for doc in self._db.files.find(query).sort("path", 1).limit(limit + 1)]
        return [self._doc_to_file(doc) for doc in docs[:limit]], len(docs) > limit

    async def list_children(
        self,
        *,
        namespace_id: str,
        directory: str,
        after: tuple[str, bool] | None = None,
        limit: int,
        include_trash: bool = False,
        read_rules: list[Permission] | None = None,
    ) -> tuple[list[FileMeta | DirectoryEntry], bool]:
        """Return direct files and child directories of ``directory`` by name, file first on a tie."""
        prefix = dir_prefix(directory)
        clauses: list[dict[str, Any]] = [
            {"namespace_id": namespace_id, "is_deleted": False, "path": {"$regex": f"^{re.escape(prefix)}"}}
        ]
        if not include_trash and not prefix.startswith(TRASH_PREFIX):
            clauses.append({"path": {"$not": {"$regex": _TRASH_REGEX}}})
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
        *,
        namespace_id: str,
        scope: str,
        parent_dir: str | None = None,
        read_rules: list[Permission] | None = None,
        after: str | None = None,
        limit: int,
    ) -> tuple[list[tuple[FileMeta, VersionMeta]], bool]:
        """Return live files in ``scope`` with their non-tombstone current versions, in path order."""
        clauses = _search_file_clauses(scope, namespace_id=namespace_id, parent_dir=parent_dir, read_rules=read_rules)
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

    # --- Version operations ---

    async def put_version(
        self, *, version: VersionMeta, expected_version: int | None = None, expected_path: str | None = None
    ) -> None:
        """Insert the version, then advance the file's pointer, as ``MetadataStore.put_version`` requires.

        This store has no multi-document transaction.  A concurrent read of the latest version can see
        the new version before the pointer moves, and, on a conflict, before the insert is removed.
        """
        version_doc = self._version_to_doc(version)
        pointer = {
            "current_version_id": version.id,
            "current_version_number": version.version_number,
            "updated_at": version.created_at.isoformat(),
            "is_deleted": version.is_tombstone,
        }

        # Insert before advancing the pointer: with no transaction to roll back, a pointer
        # advanced first would reference a version whose insert then failed. A pointer update
        # that matches no file (concurrently advanced, or missing) deletes the insert instead.
        try:
            await self._db.versions.insert_one(version_doc)
        except DuplicateKeyError as exc:
            raise VersionCollisionError(
                f"version_number collision: file {version.file_id} version {version.version_number}"
            ) from exc
        file_query: dict[str, Any] = {"id": version.file_id}
        if expected_version is not None:
            file_query["current_version_number"] = expected_version
        if expected_path is not None:
            file_query["path"] = expected_path
        result = await self._db.files.update_one(file_query, {"$set": pointer})
        if result.matched_count == 0:
            await self._db.versions.delete_one({"id": version.id})
            if expected_path is not None:
                current = await self._db.files.find_one({"id": version.file_id}, {"_id": 0, "path": 1})
                if current is not None and current["path"] != expected_path:
                    raise VersionCollisionError(f"file {version.file_id} is no longer at {expected_path}")
            raise ConflictError(f"CAS conflict for file {version.file_id}")

    async def get_version(self, *, file_id: str, version_number: int | None = None) -> VersionMeta | None:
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
        *,
        file_id: str,
        after: int | None = None,
        limit: int,
    ) -> tuple[list[VersionMeta], bool]:
        """Return up to ``limit`` versions newest-first below ``after``, and whether more follow."""
        query: dict[str, Any] = {"file_id": file_id}
        if after is not None:
            query["version_number"] = {"$lt": after}
        cursor = self._db.versions.find(query).sort("version_number", -1).limit(limit + 1)
        docs = [doc async for doc in cursor]
        return [self._doc_to_version(doc) for doc in docs[:limit]], len(docs) > limit

    async def get_current_versions(self, *, namespace_id: str, file_ids: list[str]) -> dict[str, VersionMeta]:
        """Return the current version of each file among ``file_ids``."""
        file_docs = self._db.files.find(
            {"namespace_id": namespace_id, "id": {"$in": file_ids}},
            {"current_version_id": 1},
        )
        current_ids = [doc["current_version_id"] async for doc in file_docs]
        result: dict[str, VersionMeta] = {}
        async for doc in self._db.versions.find({"id": {"$in": current_ids}}):
            version = self._doc_to_version(doc)
            result[version.file_id] = version
        return result

    async def list_files_for_reindex(
        self,
        *,
        namespace_id: str,
        scope: str,
        after: str | None,
        limit: int,
    ) -> list[FileMeta]:
        """Return live files in stable identity order for resumable reindexing."""
        path_match: dict[str, Any] = {"$regex": f"^{re.escape(scope)}"}
        if not in_trash(scope):
            path_match["$not"] = {"$regex": _TRASH_REGEX}
        query: dict[str, Any] = {"namespace_id": namespace_id, "path": path_match, "is_deleted": False}
        if after is not None:
            query["id"] = {"$gt": after}
        cursor = self._db.files.find(query).sort("id", 1).limit(limit)
        return [self._doc_to_file(doc) async for doc in cursor]

    # --- Permissions ---

    async def check_permission(self, *, principal_id: str, namespace_id: str, path: str, operation: str) -> bool:
        """Return True if the principal's most-specific matching rule allows operation."""
        return allowed(
            await self.get_permissions(principal_id=principal_id, namespace_id=namespace_id),
            path=path,
            operation=operation,
        )

    async def get_permissions(self, *, principal_id: str, namespace_id: str) -> list[Permission]:
        """Return all permission rules for one principal and namespace."""
        cursor = self._db.permissions.find({"principal_id": principal_id, "namespace_id": namespace_id})
        return [self._doc_to_permission(doc) async for doc in cursor]

    async def set_permission(self, *, permission: Permission) -> None:
        """Insert or replace the grant for ``(principal_id, namespace_id, path_prefix)``.

        Raises:
            ValueError: ``permission.path_prefix`` is not absolute and canonical.
            ConflictError: another grant holds ``permission.id``.
        """
        require_canonical(permission.path_prefix, name="path_prefix")
        key = {
            "principal_id": permission.principal_id,
            "namespace_id": permission.namespace_id,
            "path_prefix": permission.path_prefix,
        }
        values = {
            "id": permission.id,
            "operations": sorted(permission.operations),
            "created_at": permission.created_at.isoformat(),
        }
        for attempt in range(2):
            try:
                await self._db.permissions.update_one(key, {"$set": {**key, **values}}, upsert=True)
            except DuplicateKeyError as exc:
                # Not every server names the violated index, so read the identity to tell the two apart.
                holder = await self._db.permissions.find_one(
                    {"id": permission.id}, {"_id": 0, **dict.fromkeys(key, 1)}
                )
                if holder is not None and holder != key:
                    raise ConflictError(f"grant id {permission.id} belongs to another grant") from exc
                # A concurrent writer inserted the same key first; the retry updates its grant.
                if attempt == 1:
                    raise ConflictError(f"grant for {key} kept changing during the write") from exc
            else:
                return

    async def has_any_admin(self, *, namespace_id: str) -> bool:
        """Return True if any permission in the namespace lists ``admin`` among its operations."""
        doc = await self._db.permissions.find_one({"namespace_id": namespace_id, "operations": "admin"})
        return doc is not None

    # --- Audit ---

    async def append_audit_event(self, *, event: AuditEvent) -> None:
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
        """Return ``None``: this store has no native text index."""
        return None

    async def update_search_artifact(self, *, version_id: str, provider_key: str, artifact: SearchArtifact) -> None:
        """Merge a single provider artifact into the search_meta manifest."""
        # A dotted $set key overwrites only this provider's entry.
        await self._db.versions.update_one(
            {"id": version_id},
            {"$set": {f"search_meta.{encode_provider_key(provider_key)}": artifact.to_dict()}},
        )

    # --- Name resolution ---

    async def set_name(self, *, entity_type: str, entity_id: str, display_name: str) -> None:
        """Register or replace the display name of an entity.

        Raises:
            ConflictError: another entity of the same ``entity_type`` holds ``display_name``.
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

    async def resolve_name(self, *, entity_type: str, display_name: str) -> str | None:
        """Return the entity ID for a display name, or None if not found."""
        doc = await self._db.names.find_one({"entity_type": entity_type, "display_name": display_name})
        return doc["entity_id"] if doc else None

    # --- GC ---

    async def list_reclaimable_versions(
        self,
        *,
        policy: RetentionPolicy,
        namespace_id: str | None = None,
        after: str | None = None,
        limit: int,
    ) -> tuple[list[VersionMeta], str | None]:
        """Return a page of reclaimable versions; see ``MetadataStore.list_reclaimable_versions``."""
        # Versions only append, so the newest content version is the current one, or the last
        # content of a deleted file; keeping at least one means it always survives.
        keep_recent = max(policy.max_recent_versions, 1)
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
            resuming = (file_doc["namespace_id"], file_doc["id"]) == (resume_namespace, resume_file_id)
            reclaimable += await self._reclaimable_in_file(
                file_doc["id"],
                namespace_id=file_doc["namespace_id"],
                keep_recent=keep_recent,
                keep_first_version=policy.keep_first_version,
                below_version=below_version if resuming else None,
                limit=limit - len(reclaimable),
            )
            if len(reclaimable) == limit:
                last = reclaimable[-1]
                return reclaimable, format_version_gc_cursor(
                    namespace_id=last.namespace_id, file_id=last.file_id, version_number=last.version_number
                )
        if len(file_docs) <= limit:
            return reclaimable, None
        last_file = file_docs[limit - 1]
        return reclaimable, format_version_gc_cursor(
            namespace_id=last_file["namespace_id"], file_id=last_file["id"], version_number=None
        )

    async def _reclaimable_in_file(
        self,
        file_id: str,
        *,
        namespace_id: str,
        keep_recent: int,
        keep_first_version: bool,
        below_version: int | None,
        limit: int,
    ) -> list[VersionMeta]:
        """Return up to ``limit`` reclaimable versions of one file, newest first.

        The newest ``keep_recent`` content versions are kept, and version 1 when
        ``keep_first_version``.  ``below_version``, when set, keeps the result below that number.
        """
        content = {"namespace_id": namespace_id, "file_id": file_id, "is_tombstone": False}
        # The oldest of the N most recent content versions; everything below it is excess.
        newest = [
            doc
            async for doc in self._db.versions.find(content, projection=["version_number"])
            .sort("version_number", -1)
            .skip(keep_recent - 1)
            .limit(1)
        ]
        if not newest:
            return []
        clauses: list[dict[str, Any]] = [content, {"version_number": {"$lt": newest[0]["version_number"]}}]
        if keep_first_version:
            clauses.append({"version_number": {"$ne": 1}})
        if below_version is not None:
            clauses.append({"version_number": {"$lt": below_version}})
        return [
            self._doc_to_version(doc)
            async for doc in self._db.versions.find({"$and": clauses}).sort("version_number", -1).limit(limit)
        ]

    async def list_files_for_gc(
        self,
        *,
        namespace_id: str | None,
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
        cursor = (
            format_file_gc_cursor(namespace_id=page[-1].namespace_id, file_id=page[-1].id)
            if len(page) == limit
            else None
        )
        return page, cursor

    async def iter_versions_for_gc(
        self,
        *,
        namespace_id: str,
        file_id: str,
        after: tuple[datetime, int] | None = None,
    ) -> AsyncIterator[VersionMeta]:
        """Yield a file's non-tombstone versions ordered by (created_at, version_number), after ``after``."""
        query: dict[str, Any] = {"namespace_id": namespace_id, "file_id": file_id, "is_tombstone": False}
        if after is not None:
            created_at = require_utc(after[0]).isoformat()
            query["$or"] = [
                {"created_at": {"$gt": created_at}},
                {"created_at": created_at, "version_number": {"$gt": after[1]}},
            ]
        cursor = self._db.versions.find(query).sort([("created_at", 1), ("version_number", 1)])
        async for doc in cursor:
            yield self._doc_to_version(doc)

    async def delete_versions(self, *, version_ids: list[str]) -> int:
        """Hard-delete version records by ID, except each file's current version and newest content version.

        The newest content version numbers are read first, the current pointers second, and the
        delete runs last.  A version numbered below the newest at the first read is either current
        at the second read or never current again, as long as each publish moves the pointer from
        the version number just below its own (the VFS always passes that expected_version):
        the newest version's writer saw the pointer at or past the lower number, and pointers only
        move forward.  Reading the pointers first would miss a pointer that moves between the two
        reads onto a version that a newer, still-pending publish makes look old.
        """
        if not version_ids:
            return 0
        targets = [
            doc
            async for doc in self._db.versions.find(
                {"id": {"$in": version_ids}}, {"_id": 0, "id": 1, "file_id": 1, "version_number": 1}
            )
        ]
        file_ids = list({doc["file_id"] for doc in targets})
        newest_content = {
            doc["_id"]: doc["newest"]
            async for doc in self._db.versions.aggregate(
                [
                    {"$match": {"file_id": {"$in": file_ids}, "is_tombstone": False}},
                    {"$group": {"_id": "$file_id", "newest": {"$max": "$version_number"}}},
                ]
            )
        }
        current_ids = {
            doc["current_version_id"]
            async for doc in self._db.files.find({"id": {"$in": file_ids}}, {"_id": 0, "current_version_id": 1})
        }
        deletable = [
            doc["id"]
            for doc in targets
            if doc["id"] not in current_ids and doc["version_number"] < newest_content.get(doc["file_id"], 0)
        ]
        if not deletable:
            return 0
        return (await self._db.versions.delete_many({"id": {"$in": deletable}})).deleted_count

    async def has_version_references(self, *, content_hash: str) -> bool:
        """Return True if any version record references the given content hash."""
        doc = await self._db.versions.find_one({"content_hash": content_hash})
        return doc is not None

    async def touch_blob(self, *, content_hash: str) -> bool:
        """Register or refresh the blob unless a live reclaim fence owns it.

        The method runs two statements, because MongoDB rejects ``$expr`` in an upsert filter.  It
        returns ``False`` when a live fence owns the row, or when a concurrent writer registered the
        hash between the two statements.
        """
        # MongoDB rejects $expr in an upsert's filter, so the server-clock fence check and the
        # registration are two statements: refresh the row if no live fence holds it, else
        # insert it if absent. The insert leaves an existing (fenced) row unchanged, so a live
        # fence is never overwritten.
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

    async def retouch_blob_in_txn(self, *, content_hash: str) -> bool:
        """Refresh an existing blob unless a live reclaim claim owns it."""
        return await self._refresh_unfenced_blob(content_hash)

    async def _refresh_unfenced_blob(self, content_hash: str) -> bool:
        """Refresh an existing blob row and clear an expired fence.

        Return ``False`` when the row does not exist or a live fence holds it.
        """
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
        *,
        grace: timedelta,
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
        *,
        content_hash: str,
        owner: str,
        ttl: timedelta,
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

    async def verify_and_renew_reclaim(self, *, content_hash: str, owner: str, ttl: timedelta) -> bool:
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

    async def clear_reclaim(self, *, content_hash: str, owner: str) -> None:
        """Clear a reclaim claim only when owned by ``owner``."""
        await self._db.blobs.update_one(
            {"content_hash": content_hash, "reclaim_owner": owner},
            {"$set": {"reclaim_owner": None, "reclaim_expires_at": None}},
        )

    async def delete_blob_row_if_owner(self, *, content_hash: str, owner: str) -> bool:
        """Delete a registry row only while its claim is owned by ``owner``."""
        result = await self._db.blobs.delete_one({"content_hash": content_hash, "reclaim_owner": owner})
        return result.deleted_count > 0

    async def list_registered_blob_hashes(self) -> list[str]:
        """Return every blob-registry hash for consistency repair."""
        cursor = self._db.blobs.find({}, {"content_hash": 1}).sort("content_hash", 1)
        return [doc["content_hash"] async for doc in cursor]

    async def acquire_gc_lease(self, *, key: str, owner: str, ttl: timedelta) -> bool:
        """Acquire an absent, expired, or already-owned GC lease."""
        # As in touch_blob, the server-clock expiry check cannot sit in an upsert's filter:
        # take over an expired or owned lease first, then create an absent one.
        taken = await self._db.gc_leases.update_one(
            {
                "name": key,
                "$or": [{"$expr": {"$lte": ["$expires_at", _server_utc_iso()]}}, {"owner": owner}],
            },
            [{"$set": {"owner": {"$literal": owner}, "expires_at": _server_utc_iso(ttl)}}],
        )
        if taken.matched_count > 0:
            return True
        try:
            created = await self._db.gc_leases.update_one(
                {"name": key},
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

    async def renew_gc_lease(self, *, key: str, owner: str, ttl: timedelta) -> bool:
        """Renew an owned, live GC lease."""
        result = await self._db.gc_leases.update_one(
            {"name": key, "owner": owner, "$expr": {"$gt": ["$expires_at", _server_utc_iso()]}},
            [{"$set": {"expires_at": _server_utc_iso(ttl)}}],
        )
        return result.matched_count > 0

    async def release_gc_lease(self, *, key: str, owner: str) -> None:
        """Release an owned GC lease."""
        await self._db.gc_leases.delete_one({"name": key, "owner": owner})

    async def get_gc_cursor(self, *, key: str) -> str | None:
        """Return a persisted GC cursor."""
        doc = await self._db.gc_progress.find_one({"name": key})
        return None if doc is None else doc.get("cursor")

    async def set_gc_cursor(self, *, key: str, cursor: str | None) -> None:
        """Persist a GC cursor."""
        await self._db.gc_progress.update_one(
            {"name": key},
            {"$set": {"cursor": cursor}, "$setOnInsert": {"name": key}},
            upsert=True,
        )

    async def get_reindex_cursor(self, *, key: str) -> str | None:
        """Return a persisted reindex cursor."""
        doc = await self._db.reindex_progress.find_one({"key": key})
        return None if doc is None else doc.get("cursor")

    async def set_reindex_cursor(self, *, key: str, cursor: str | None) -> None:
        """Persist a reindex cursor."""
        await self._db.reindex_progress.update_one(
            {"key": key},
            {"$set": {"cursor": cursor}, "$setOnInsert": {"key": key}},
            upsert=True,
        )

    async def clear_reindex_cursor(self, *, key: str) -> None:
        """Remove a completed reindex cursor."""
        await self._db.reindex_progress.delete_one({"key": key})

    async def get_index_profile(self, *, provider_key: str) -> tuple[str, set[str]] | None:
        """Return serving and accepted hashes for a provider."""
        doc = await self._db.index_profiles.find_one({"provider_key": provider_key})
        if doc is None:
            return None
        return doc["serving_params_hash"], set(doc["accepted_params_hashes"])

    async def set_index_profile(self, *, provider_key: str, serving: str, accepted: set[str]) -> None:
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

    async def put_namespace(self, *, namespace: Namespace) -> None:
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

    async def put_principal(self, *, principal: Principal) -> None:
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
        """Yield at once: this store is not transactional.

        The store opens no session, even on a replica set.  No multi-document write rolls back as
        a unit, and a write made inside the block can commit over another writer's change.  A
        caller must order its writes so that a partial failure destroys nothing.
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
            created_at=parse_stored_utc(doc["created_at"]),
            updated_at=parse_stored_utc(doc["updated_at"]),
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
            "search_meta": {encode_provider_key(key): value for key, value in version.search_meta.items()},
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
            created_at=parse_stored_utc(doc["created_at"]),
            created_by=doc["created_by"],
            is_tombstone=bool(doc["is_tombstone"]),
            search_meta={decode_provider_key(field): value for field, value in (doc.get("search_meta") or {}).items()},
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
            created_at=parse_stored_utc(doc["created_at"]),
        )
