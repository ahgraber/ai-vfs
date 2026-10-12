"""The VFS errors a sandbox script sees: the same types, with messages that name no principal or namespace.

The VFS error messages carry the namespace ID and, for a denial, the principal ID, for library
callers and operator logs.  A sandbox script already knows the path it used, so the providers
show it these fixed messages instead and keep the original error for ``vfs.execute``.
"""

from __future__ import annotations

from vfs.errors import (
    ConflictError,
    DestinationExistsError,
    NotFoundError,
    PermissionDeniedError,
    RetryableTransactionError,
    VFSError,
)

# First match wins, so a subclass precedes its parent.
_SANDBOX_MESSAGES: tuple[tuple[type[VFSError], str], ...] = (
    (PermissionDeniedError, "Permission denied"),
    (NotFoundError, "No such file or directory"),
    (DestinationExistsError, "Destination already exists"),
    (RetryableTransactionError, "Transaction failed; retry"),
    (ConflictError, "Conflict; re-read and retry"),
)


def sandbox_view(exc: VFSError) -> VFSError:
    """Return the error a sandbox script sees for ``exc``: its type, with a fixed message.

    An error whose own message names no principal or namespace is returned unchanged.
    """
    for error_type, message in _SANDBOX_MESSAGES:
        if isinstance(exc, error_type):
            return type(exc)(message)
    return exc
