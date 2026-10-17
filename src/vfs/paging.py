"""Pages and cursors: how a call that returns a collection hands back its results.

A call such as ``list``, ``list_children``, ``versions``, or ``search`` returns one :class:`Page`, not the whole
collection.  Start with ``VFS.list`` or ``VFS.search``.  A page holds a list of ``items`` and a ``next_cursor``.  To
read the next page, call the same method again with the same arguments and pass ``cursor=next_cursor``. ``next_cursor``
is ``None`` on the last page.  To read every page, use the matching iterator (``iter_list``, ``iter_children``,
``iter_versions``, or ``iter_search``), which follows the cursors.

``limit`` sets the largest number of items in a page.  When a call omits it, the page size is
``VFSConfig.page_size`` (default 100).  A ``limit`` below 1 or above ``VFSConfig.page_max``
(default 10000) raises ``ValueError``.

A cursor works only for the call that produced it.  A call that passes a cursor must pass the
same namespace, principal, and other arguments as that call, except ``limit``.  A cursor from
another method, or from a call with other arguments, raises ``ValueError``.  Treat a cursor as
an opaque string: store it and pass it back, and do not build or edit one.

Cursors are not signed.  An edited cursor only moves the position inside the caller's own
results, and it reveals no path that the principal may not read.

See Also:
    VFS.list: one page of the files under a directory.
    VFS.search: one page of search results.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
import json
from typing import Any, Generic, TypeVar

_CURSOR_VERSION = 1

DEFAULT_PAGE_SIZE: int = 100
"""The number of items in a page when a call gives no ``limit``: 100.

It is the default of ``VFSConfig.page_size`` and of ``ResourceLimits.max_result_items``.
"""

T = TypeVar("T")


@dataclass(frozen=True, kw_only=True)
class Page(Generic[T]):
    """One page of the results of a collection call.

    ``items`` holds the page.  ``next_cursor`` is the cursor that fetches the next page, and it
    is ``None`` exactly on the last page.  ``truncated_by`` names the limit that made the page smaller than the
    caller's ``limit``.  It is ``None`` on every page a ``VFS`` or ``Session`` method returns; only the sandbox verbs
    set it (to ``"max_result_items"``).  See the ``paging`` page for how cursors work.
    """

    items: list[T]
    next_cursor: str | None
    truncated_by: str | None = None


def _canonical(bind: dict[str, Any]) -> str:
    """Return ``bind`` as canonical JSON, so tuples equal lists and ``True`` differs from ``1``."""
    return json.dumps(bind, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


# Cursor format: URL-safe base64 of JSON {"v": 1, "op": ..., "bind": {...}, "key": [...]}.
# "bind" holds the namespace, the principal, and every argument of the minting call other than
# "limit" and "cursor", in plain form, so a refusal can name them.  "key" is the store keyset
# position the next page resumes after.  The key is always a position the principal may read
# and the query stays permission-filtered, so an edited key discloses no hidden path.
def encode_cursor(op: str, *, bind: dict[str, Any], key: list[Any]) -> str:
    """Return the opaque cursor that resumes ``op`` called with ``bind`` after ``key``.

    ``bind`` and ``key`` hold JSON values only; pass an enum as its ``.value``.
    """
    payload = {"v": _CURSOR_VERSION, "op": op, "bind": bind, "key": key}
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    return base64.urlsafe_b64encode(raw).decode()


def decode_cursor(token: str, *, op: str, bind: dict[str, Any]) -> list[Any]:
    """Return the keyset position a cursor holds.

    Raises:
        ValueError: ``token`` is not a cursor of the current version (message ``invalid cursor``), or another
            operation or other arguments minted it.  The second message names the operation and arguments
            that minted the cursor.
    """
    if not isinstance(token, str):
        raise ValueError("invalid cursor")  # noqa: TRY004 — every malformed cursor is a ValueError
    try:
        raw = base64.b64decode(token.encode(), altchars=b"-_", validate=True)
        payload = json.loads(raw.decode())
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise ValueError("invalid cursor") from exc
    if (
        not isinstance(payload, dict)
        or type(payload.get("v")) is not int
        or payload["v"] != _CURSOR_VERSION
        or not isinstance(payload.get("op"), str)
        or not isinstance(payload.get("bind"), dict)
        or not isinstance(payload.get("key"), list)
    ):
        raise ValueError("invalid cursor")
    if payload["op"] != op or _canonical(payload["bind"]) != _canonical(bind):
        args = ", ".join(f"{name}={value!r}" for name, value in payload["bind"].items())
        raise ValueError(f"cursor was minted for {payload['op']}({args})")
    return payload["key"]
