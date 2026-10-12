"""VFS error hierarchy."""


class VFSError(Exception):
    """Base exception for all VFS errors."""


class ConflictError(VFSError):
    """A precondition of the operation no longer held, and the operation changed nothing.

    Raised for an ``expected_version`` mismatch, a duplicate display name, a file that moved
    or changed under the operation, and content that stayed fenced by GC for the whole retry
    budget.  Distinct from :class:`VersionCollisionError`, which the VFS retries.
    """


class RetryableTransactionError(ConflictError):
    """A transaction failed because of a serialization failure or a deadlock.

    A new attempt of the whole transaction can succeed.  Metadata stores raise it in place
    of the database driver's error, and it is the only error from which a caller decides to
    retry a transaction.
    """


class DestinationExistsError(VFSError):
    """A path is already owned by another file.

    Raised for a move destination, and for a ``write`` or ``copy`` with ``expected_version``
    when another writer created the path first.
    """


class VersionCollisionError(VFSError):
    """A publish without expected_version lost a race and should be retried.

    Another writer took the same version number, another version became current after
    this publish read the file, or another writer created the path first.  ``write``,
    ``copy``, ``rollback``, and ``delete`` retry it; it reaches the caller only when the
    retry budget runs out.
    """


class PermissionDeniedError(VFSError):
    """Principal lacks required permission."""


class NotFoundError(VFSError):
    """Requested resource does not exist."""


class ReadBudgetExceededError(VFSError):
    """Content-read budget for a search operation was exhausted."""


class SearchTypeUnsupportedError(VFSError):
    """The requested search type is not supported by the active metadata backend."""


class IndexUnavailableError(VFSError):
    """The native search index is unavailable and the search cannot be served.

    Raised when the index store raises an exception during a search call.
    Run ``vfs.reindex(namespace_id)`` to rebuild the index after the
    underlying store issue is resolved.
    """


class ReindexRequiredError(VFSError):
    """Files in the search scope lack a fresh search index; run ``vfs.reindex`` before searching.

    Raised when any file in the search scope lacks a usable search artifact, rather
    than serving the search from blob reads.
    Run ``vfs.reindex(namespace_id)`` to rebuild the index.
    """


class OperationBudgetExceededError(VFSError):
    """The shell-operations budget for a single execution was exhausted.

    Raised when the number of VFS callback invocations reaches
    ``ResourceLimits.max_operations``.  The underlying VFS operation is NOT invoked when
    this error is raised.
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
