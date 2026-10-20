"""Models: the values the VFS returns and takes.

These classes carry data across the public interface.  Each is a plain value; none holds a
connection or does I/O.  To see them in use, start with the values that :meth:`VFS.lookup`
and :meth:`VFS.search` return.

A :class:`FileMeta` describes a file at a path.  A :class:`FileStat` adds the size of the
file's current content, and a :class:`DirectoryEntry` stands for a directory.  Each write adds
a :class:`VersionMeta`.  Earlier versions stay readable until garbage collection reclaims them.

:class:`SearchType` and :class:`FullTextMatchMode` choose how :meth:`VFS.search` matches.
Each hit comes back as a :class:`SearchResult`.  Store authors also work with
:class:`SearchArtifact`, the record of one search index for one version.

A :class:`Namespace` is a separate workspace of files.  A :class:`Principal` is an identity
that acts on files.  A :class:`Permission` grants a principal operations on a path prefix in
a namespace.

A :class:`RetentionPolicy` and its :class:`RetentionTier` entries say which old versions
garbage collection keeps.  A :class:`GCResult` reports what a run reclaimed.

An :class:`AuditEvent` records one operation.

See Also:
    VFS: the entry point that returns these values.
    Session: a VFS bound to one namespace and principal.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
import itertools
from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator
from ulid import ULID

from vfs._timestamps import parse_stored_utc, require_utc

UtcDatetime = Annotated[datetime, AfterValidator(require_utc)]
"""A timezone-aware timestamp held in UTC; a value with no timezone raises ``ValueError``."""

#: Validation on assignment, so a timestamp assigned after a model is built passes the same
#: UTC check as one given to the constructor.
_CHECKED_ON_ASSIGNMENT = ConfigDict(validate_assignment=True)


class SearchType(Enum):
    """The matching strategy of a search.

    ``GLOB`` and ``FIND`` match paths.  ``REGEX`` matches lines of file content.  ``FULLTEXT``
    matches file content by terms and ranks the results.  ``SEMANTIC`` is declared, but
    :meth:`VFS.search` rejects it.
    """

    GLOB = "glob"
    FIND = "find"
    REGEX = "regex"
    FULLTEXT = "fulltext"
    SEMANTIC = "semantic"


class FullTextMatchMode(Enum):
    """How a ``FULLTEXT`` search combines the terms of its query.

    ``ALL`` (the default) requires every term to appear in a file.  ``ANY`` returns every file
    that contains at least one term, ranked by score.  Other search types ignore the mode.
    """

    ALL = "all"
    ANY = "any"


class RetentionTier(BaseModel):
    """One age band of a :class:`RetentionPolicy`, and which versions in it the policy keeps.

    A version's age is the time between its ``created_at`` and the time of the sweep; a version
    dated after the sweep has age 0.  The band starts at the previous tier's ``max_age`` (at age
    0 for the first tier).  It ends just before this tier's ``max_age``, so a version whose age
    equals ``max_age`` belongs to the next tier.  :class:`RetentionPolicy` takes tiers in
    ascending ``max_age`` order and describes how the bands combine.

    ``max_age`` is the age at which the band ends.  ``keep_every`` is the width of the windows
    that divide the band.  ``None`` keeps every version in the band.  A duration keeps the
    oldest version in each window of that width.  Windows are counted from the sweep time, so
    the first window of a band is partial when ``max_age`` of the previous tier is not a
    multiple of ``keep_every``.

    Raises:
        ValueError: ``max_age`` is zero or negative, or ``keep_every`` is zero or negative.
    """

    max_age: timedelta
    keep_every: timedelta | None

    @field_validator("max_age")
    @classmethod
    def _max_age_positive(cls, value: timedelta) -> timedelta:
        if value <= timedelta(0):
            raise ValueError(f"tier max_age must be positive, not {value}")
        return value

    @field_validator("keep_every")
    @classmethod
    def _keep_every_positive(cls, value: timedelta | None) -> timedelta | None:
        if value is not None and value <= timedelta(0):
            raise ValueError(f"tier keep_every must be positive or None, not {value}")
        return value


def _default_tiers() -> list[RetentionTier]:
    """Return the default retention tiers.

    They keep every version under 24 hours old, one per hour to 7 days, one per day to 30 days, and one per week beyond.
    """
    return [
        RetentionTier(max_age=timedelta(hours=24), keep_every=None),
        RetentionTier(max_age=timedelta(days=7), keep_every=timedelta(hours=1)),
        RetentionTier(max_age=timedelta(days=30), keep_every=timedelta(days=1)),
        RetentionTier(max_age=timedelta.max, keep_every=timedelta(weeks=1)),
    ]


class RetentionPolicy(BaseModel):
    """The rules that decide which old versions garbage collection keeps.

    Garbage collection keeps the first version of a file while ``keep_first_version`` is
    ``True``.  It keeps the current version while ``keep_current_version`` is ``True``.  For a
    deleted file, the current version is the last version that holds content.  It never
    reclaims a tombstone version.

    Garbage collection applies one of two rules to the other versions.  The setting
    ``VFSConfig.retention_tiers`` selects the rule: when it is set and not empty, the tier rule
    applies, and otherwise the count rule applies.  A default configuration uses the count rule.

    The count rule keeps the newest ``max_recent_versions`` content versions and reclaims every
    older version that is not always kept.  When ``keep_current_version`` is ``True``, it keeps
    at least one version.

    The tier rule does not use ``max_recent_versions``.  Each tier covers a band of version
    ages, as :class:`RetentionTier` describes.  In a band with ``keep_every=None``, every
    version is kept.  In a band with ``keep_every`` set, the band is cut into consecutive
    windows of that width, counted back from the time of the sweep.  The oldest version in
    each window is kept.  Ties on ``created_at`` go to the lower version number.  The other
    versions in the window are reclaimed unless they are always kept.  A version older than
    the last tier's ``max_age`` is reclaimed unless it is always kept.  With an empty ``tiers``
    list, only the always-kept versions survive.

    The default for ``max_recent_versions`` is 50.  The default ``tiers`` keep every version up
    to 24 hours old, then one per hour up to 7 days, one per day up to 30 days, and one per
    week beyond that.  These tiers apply only when ``VFSConfig.retention_tiers`` is set.

    Notes:
        A window is counted back from the time of the sweep, so the version kept for a window
        can change between sweeps as versions age.

    Raises:
        ValueError: a tier's ``max_age`` is not greater than the previous tier's.

    See Also:
        VFSConfig: the settings that choose the retention policy garbage collection applies.
    """

    max_recent_versions: int = 50
    tiers: list[RetentionTier] = Field(default_factory=_default_tiers)
    keep_first_version: bool = True
    keep_current_version: bool = True

    @field_validator("tiers")
    @classmethod
    def _tiers_ascend(cls, tiers: list[RetentionTier]) -> list[RetentionTier]:
        for previous, tier in itertools.pairwise(tiers):
            if tier.max_age <= previous.max_age:
                raise ValueError(f"tier max_age values must ascend: {tier.max_age} follows {previous.max_age}")
        return tiers


class FileMeta(BaseModel):
    """A file's identity and state, without its content.

    ``id`` is the file's own identifier; it stays the same when the file moves.  ``path`` is
    the absolute path in the namespace ``namespace_id``.  ``current_version_id`` and
    ``current_version_number`` name the version that a read returns.  ``is_deleted`` is
    ``True`` for a deleted file, whose current version is a tombstone.  A file displaced into
    the trash (a path under ``/.trash/``) has ``former_path`` set to the path it occupied
    before.  Otherwise ``former_path`` is ``None``.
    """

    model_config = _CHECKED_ON_ASSIGNMENT

    id: str = Field(default_factory=lambda: str(ULID()))
    namespace_id: str
    path: str
    current_version_id: str
    current_version_number: int
    created_at: UtcDatetime
    updated_at: UtcDatetime
    is_deleted: bool = False
    former_path: str | None = None


class FileStat(FileMeta):
    """A :class:`FileMeta` plus ``size``, the size in bytes of the current version's content.

    A deleted file's current version is its tombstone, so its ``size`` is 0.
    """

    size: int


class DirectoryEntry(BaseModel):
    """A directory, as :meth:`VFS.list_children` and :meth:`VFS.lookup` report it.

    A directory has no record of its own; it exists while a live file lies beneath it.
    ``path`` is the directory's full path and ends in ``/``.  ``name`` is its last path
    segment, the key by which directories interleave with files in a listing.  The value is
    immutable.

    Raises:
        ValueError: ``path`` does not end in ``/``.
    """

    model_config = ConfigDict(frozen=True)

    path: str

    @field_validator("path")
    @classmethod
    def _path_ends_in_slash(cls, value: str) -> str:
        if not value.endswith("/"):
            raise ValueError("directory entry path must end in '/'")
        return value

    @property
    def name(self) -> str:
        """The directory's last path segment, without the trailing ``/``."""
        return self.path.rstrip("/").rsplit("/", 1)[-1]


class VersionMeta(BaseModel):
    """One version of a file: the record of a single write, without the content.

    ``version_number`` counts the versions of the file from 1.  ``content_hash`` identifies the
    content in the blob store, and ``size`` is its size in bytes.  ``created_by`` is the id of
    the principal that made the version.  ``is_tombstone`` marks the version that a delete
    adds; it has no content.  ``parent_version_id`` is set when a rollback makes the version
    and names the earlier version it restores; it is ``None`` otherwise.  ``search_meta``
    maps a search provider key to the serialized :class:`SearchArtifact` for this version.
    """

    model_config = _CHECKED_ON_ASSIGNMENT

    id: str
    file_id: str
    namespace_id: str
    version_number: int
    content_hash: str
    size: int
    created_at: UtcDatetime
    created_by: str
    is_tombstone: bool = False
    search_meta: dict = {}
    parent_version_id: str | None = None


class Permission(BaseModel):
    """A grant of operations to a principal on a path prefix in a namespace.

    ``operations`` holds any of ``read``, ``write``, ``delete``, ``execute``, and ``admin``.
    ``path_prefix`` covers the path itself and every path beneath it.  When several grants
    of a principal cover a path, the one with the longest ``path_prefix`` decides, so a
    narrower grant replaces a wider one instead of adding to it.  The ``admin`` operation
    lets the principal manage grants; it does not give access to file content.
    """

    model_config = _CHECKED_ON_ASSIGNMENT

    id: str
    principal_id: str
    namespace_id: str
    path_prefix: str
    operations: set[str]
    created_at: UtcDatetime


class AuditEvent(BaseModel):
    """A record of one operation, appended to the audit log.

    ``operation`` names the action, such as ``write``, ``delete``, ``rollback``, ``copy``,
    ``move``, ``execute``, ``permission_change``, ``create_namespace``, or ``gc_run``.
    ``principal_id`` is the principal that acted.  ``path`` and ``version_id`` are set when
    the operation concerns one file or version.  ``detail`` holds fields specific to the
    operation.  ``trace_id`` is the OpenTelemetry trace id of the call, in 32 hexadecimal
    digits, or ``None`` when no trace was active.  Events are recorded only when
    ``VFSConfig.audit_log_enabled`` is ``True``, which is the default.
    """

    model_config = _CHECKED_ON_ASSIGNMENT

    event_id: str
    timestamp: UtcDatetime
    namespace_id: str
    principal_id: str
    operation: str
    path: str | None = None
    version_id: str | None = None
    detail: dict = {}
    trace_id: str | None = None


class SearchResult(BaseModel):
    """One hit of a search.

    ``path`` is the matching file.  ``version_number`` names the visible version the hit was
    found in: the file's current version at search time, never the version that first stored
    the matching content.  ``REGEX`` hits set ``line_number`` and ``match_context`` to the
    matching line's number and text.  Other search types leave them ``None``.  ``score`` is the
    rank of a ``FULLTEXT`` hit, and a higher score ranks first.  Other search types leave it
    at 1.0.
    """

    path: str
    version_number: int | None = None
    line_number: int | None = None
    match_context: str | None = None
    score: float = 1.0


class Namespace(BaseModel):
    """A namespace: a separate workspace in which files have paths.

    ``display_name`` is unique among namespaces.  ``created_by`` is the id of the principal
    that created it.  ``retention_policy`` is stored with the namespace, but garbage
    collection does not read it; the policy in ``VFSConfig`` applies to every namespace.
    """

    model_config = _CHECKED_ON_ASSIGNMENT

    id: str
    display_name: str
    created_at: UtcDatetime
    created_by: str
    retention_policy: RetentionPolicy | None = None


class Principal(BaseModel):
    """An identity that acts on files: a user, an agent, or a service.

    ``display_name`` is unique among principals.  ``principal_type`` is a free-form label,
    and :meth:`VFS.create_principal` defaults it to ``"agent"``; the VFS does not interpret it.
    """

    model_config = _CHECKED_ON_ASSIGNMENT

    id: str
    display_name: str
    principal_type: str
    created_at: UtcDatetime


class GCResult(BaseModel):
    """The outcome of one garbage collection run.

    ``versions_reclaimed`` and ``blobs_reclaimed`` count what the run deleted.  When another
    run holds the sweep lease, this run does nothing.  Then ``skipped`` is ``True``, both
    counts are 0, and ``reason`` says why.
    """

    versions_reclaimed: int
    blobs_reclaimed: int
    skipped: bool = False
    reason: str | None = None


@dataclass(frozen=True, kw_only=True)
class SearchArtifact:
    """The record of one search provider's index for one file version.

    Store authors read and write this value; callers of the VFS do not.  The record sits in
    ``VersionMeta.search_meta`` under ``provider_key``.

    ``status`` is ``"ready"``, ``"failed"``, or ``"unsupported"``.  An artifact that is not
    ready can carry ``error_code`` and ``error_message``.  ``storage`` says where the index
    data lives: ``"inline"`` in ``payload``, ``"blob"`` in the blob store, or ``"external"``
    in a system outside the VFS.  ``artifact_ref`` identifies an external artifact.
    ``provider_version`` and ``schema_version`` record the provider and the layout that built
    the artifact.  ``params_hash`` identifies the provider settings.  ``content_hash``
    identifies the content that was indexed.  :meth:`is_usable` decides whether the artifact
    can answer a search.

    Notes:
        Use :meth:`to_dict` and :meth:`from_dict` at the store boundary.  The serialized form
        holds ``created_at`` as an ISO-8601 string.
    """

    status: str
    schema_version: int
    provider_key: str
    provider_version: str
    params_hash: str
    content_hash: str
    created_at: datetime
    storage: str
    payload: Any = None
    artifact_ref: str | None = None
    error_code: str | None = None
    error_message: str | None = None

    def __post_init__(self) -> None:
        # A dataclass checks no field types, so only a datetime is held to the UTC rule.
        if isinstance(self.created_at, datetime):
            object.__setattr__(self, "created_at", require_utc(self.created_at))

    def is_usable(
        self,
        *,
        current_content_hash: str,
        accepted_params_hashes: set[str],
    ) -> bool:
        """Return True iff the artifact can answer a search without re-indexing.

        Usable means ``ready`` status with a current ``content_hash`` and ``params_hash``.
        The text record is content-addressed and resident in the metadata store, so an
        identity-current artifact's record is always present (blob GC never sweeps a
        live-referenced ``content_hash``).
        """
        if self.status != "ready":
            return False
        if self.content_hash != current_content_hash:
            return False
        return self.params_hash in accepted_params_hashes

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-safe dict for storage in the ``search_meta`` manifest.

        ``created_at`` is stored as an ISO-8601 string; all other fields are
        JSON-primitive or ``None``.
        """
        d = dataclasses.asdict(self)
        d["created_at"] = self.created_at.isoformat()
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> SearchArtifact:
        """Reconstruct a :class:`SearchArtifact` from a serialized dict.

        Accepts either an ISO-8601 string or an already-parsed ``datetime`` for
        ``created_at`` so the method is idempotent across store round-trips.
        """
        d = dict(d)
        if isinstance(d.get("created_at"), str):
            d["created_at"] = parse_stored_utc(d["created_at"])
        return cls(**d)
