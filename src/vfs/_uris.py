"""Store URI schemes and the local blob directory a URI names, shared by the VFS and ``ai-vfs-migrate``."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import unquote, urlsplit

#: SQLAlchemy's SQLite URL form: three slashes, then the database path (a fourth slash makes it absolute).
SQLITE_PREFIX = "sqlite:///"

#: The schemes that name the PostgreSQL metadata store.
POSTGRES_SCHEMES = frozenset({"postgresql", "postgres", "postgresql+asyncpg"})

#: The schemes that name the MongoDB metadata store.
MONGO_SCHEMES = frozenset({"mongodb", "mongodb+srv"})


def scheme(uri: str) -> str:
    """Return the scheme of ``uri`` in lower case, or ``""`` when it has none."""
    return urlsplit(uri).scheme


def local_blob_dir(uri: str) -> Path | None:
    """Return the directory a local blob store URI names, or ``None`` when ``uri`` names another store.

    A URI with no scheme is a path, relative to the working directory unless absolute.  A ``file``
    URI names an absolute directory, as RFC 8089 defines.  A relative directory is made absolute
    here, so a later change of working directory does not move the store.

    Raises:
        ValueError: ``uri`` is empty, or it is a ``file`` URI that names a host other than
            ``localhost``, whose decoded path is not absolute, begins with ``//``, or holds a ``.``
            or ``..`` segment, or that has a query or a fragment.  The message gives the spelling
            to use instead.
    """
    if not uri:
        raise ValueError("blob store URI is empty; give a directory path such as ./aifs_blobs/ or an s3:// URI")
    parts = urlsplit(uri)
    if not parts.scheme:
        return Path(uri).absolute()
    if parts.scheme != "file":
        return None
    path = unquote(parts.path)
    segments = path.split("/")
    if (
        parts.netloc.lower() in ("", "localhost")
        and path.startswith("/")
        and not path.startswith("//")
        and not {".", ".."} & set(segments)
        and not parts.query
        and not parts.fragment
    ):
        return Path(path)
    if path.startswith("/./"):
        suggestion = f"the plain path {'.' + path[2:]!r} for a directory under the working directory"
    elif path.startswith("//"):
        suggestion = f"{'file:///' + path.lstrip('/')!r} for the absolute directory"
    else:
        suggestion = (
            "a plain path for a directory under the working directory, or file:///abs/dir/ for an absolute one"
        )
    raise ValueError(
        f"blob store URI {uri!r} does not name one directory: a file URI names an absolute directory on this host "
        f"(RFC 8089), with no query or fragment; write {suggestion} instead"
    )
