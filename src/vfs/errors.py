"""VFS error hierarchy."""


class VFSError(Exception):
    """Base class of the errors the VFS raises.

    Catching it handles any VFS failure.  A malformed path or argument raises a plain
    ``ValueError`` instead.
    """


class ConflictError(VFSError):
    """A precondition of the operation no longer held, and the operation changed nothing.

    Raised in these cases:

    - A ``write`` or ``copy`` with ``expected_version`` finds another version current.
    - A display name is already in use for the same entity type.
    - A file moved or changed while the operation ran, for example during a rollback.
    - The file identity a write or move needs no longer exists.
    - Content stayed fenced for reclamation through the whole retry budget.

    ``VersionCollisionError`` is a separate error that the VFS retries itself.
    """


class RetryableTransactionError(ConflictError):
    """A database transaction failed with a serialization failure or a deadlock.

    The SQL metadata store raises it in place of the database driver's error.  A move retries
    on it; any other call lets it reach the caller.  The caller can run the whole call again.
    """


class DestinationExistsError(VFSError):
    """A path is already owned by another file.

    Raised for a move destination, and for a ``write`` or ``copy`` with ``expected_version``
    when another writer created the path first.
    """


class VersionCollisionError(VFSError):
    """A write lost a race with another writer, and the retries did not succeed.

    Raised by ``write`` and ``copy`` without ``expected_version``, and by ``rollback`` and
    ``delete``, when another writer took the same version number, made another version current, or created the
    path first.  The VFS retries these calls, so the error reaches the caller only when the
    retry budget runs out.  A new call can succeed.
    """


class PermissionDeniedError(VFSError):
    """The principal has no grant for the operation on the path.

    Raised by a call on a path where the principal's grants do not include the operation.
    A move of a directory raises it unless the grants allow read and delete across the whole
    source and write across the whole destination.  ``grant`` raises it when the grantor lacks
    ``admin`` on the path prefix.  ``bootstrap_admin`` raises it when the namespace already has
    an admin.
    """


class NotFoundError(VFSError):
    """The file, version, or blob does not exist.

    Raised by a call that needs an existing file, such as ``read``, ``stat``, ``delete``,
    ``copy``, ``move``, or ``rollback``, when no live file is at the path or the version is
    missing.  A trash path that the principal may not read raises it, the same as an absent
    one.  ``lookup`` returns ``None`` for a missing path instead of raising.
    """


class ReadBudgetExceededError(VFSError):
    """A REGEX search read 10 files and found no match, so it stopped.

    Raised only when the metadata store has no native search index.  Such a search reads file
    content to find matches, and a page that reads 10 files without a match raises this error.
    A narrower ``scope`` or pattern avoids it.
    """


class SearchTypeUnsupportedError(VFSError):
    """The metadata store cannot serve the requested search type.

    Raised by a FULLTEXT search on a store without a native search index.
    """


class IndexUnavailableError(VFSError):
    """The native search index store failed during a search.

    Raised by a REGEX or FULLTEXT search when the index store raises an error, for example
    when it cannot be reached.  The message holds the cause.  A search can succeed once the
    store works again; :meth:`VFS.reindex` rebuilds a damaged index.
    """


class ReindexRequiredError(VFSError):
    """Files in the search scope lack a current search index.

    Raised by a REGEX or FULLTEXT search on a store with a native index when a file that the
    page covers has no current index entry.  The search does not read blobs as a substitute.
    :meth:`VFS.reindex` over the scope named in the message brings the index up to date.
    """


class OperationBudgetExceededError(VFSError):
    """Code run by ``execute`` used all of its VFS operations.

    Raised inside the sandbox when a call would pass ``ResourceLimits.max_operations``
    (default 1000; ``VFSConfig.default_max_operations`` sets the default for a run that passes
    no limits).  The operation does not run.
    ``VFS.execute`` reports it as a result with ``error_type`` ``"budget_exceeded"``.
    """


class ResourceLimitExceededError(VFSError):
    """A single content read or write, or a whole-directory listing, exceeded its ``ResourceLimits`` cap.

    Raised by ``SessionFsPort`` when a native-mount read exceeds
    ``ResourceLimits.max_read_bytes``, a write exceeds ``max_write_bytes``, or a
    directory listing would hold more than ``max_result_items`` entries.
    Unlike the injected ``cat``/``head``/``tail`` verbs — which return a
    structured ``oversized_read`` result — the whole-file FS-port read/write
    surface must raise, since its contract returns raw ``bytes``/version numbers.
    The size check for reads is performed via ``stat`` before the blob is
    fetched, so an oversized file never lands in host memory.
    """


class PathRefusedError(ValueError):
    """The VFS refusing an operation on well-formed paths for where they lie or what they name.

    Examples are a write into the trash, a move of a directory into itself, and a search scope
    that names a file; a malformed path or argument raises a plain ``ValueError``.  Callers see
    a ``ValueError``; the sandbox matches this subtype so that a refusal fails only its command,
    while any other ``ValueError``, such as one a store raises, ends the run.  It is not a
    ``VFSError``, because callers catch refusals as ``ValueError``.
    """


class UnsupportedOperationError(VFSError):
    """A filesystem operation with no VFS equivalent was requested.

    The VFS has no symbolic links, permission modes, or modification-time
    metadata, so the FS-port raises this rather than silently succeeding when a
    sandbox requests ``symlink``/``readlink``/``chmod``/``utime`` and similar.
    """
