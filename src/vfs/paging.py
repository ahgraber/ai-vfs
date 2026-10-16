"""The page shape and cursor codec shared by every collection operation.

A cursor is URL-safe base64 of JSON ``{"v": 1, "op": ..., "bind": {...}, "key": [...]}``.
``bind`` holds the namespace, the principal, and every argument of the minting call other
than ``limit`` and ``cursor``, in plain form, so a refusal can name them.  ``key`` is the
store keyset position the next page resumes after.

Cursors are not signed.  A tampered key only moves the position inside the caller's own
permission-filtered query, and the key is always a position the principal may read, so a
cursor discloses no hidden path.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
import json
from typing import Any, Generic, TypeVar

_CURSOR_VERSION = 1

DEFAULT_PAGE_SIZE: int = 100
"""Default page size, sandbox result ceiling, and rows per internal store query.

Small enough that a page stays a small part of a model's context; for code, a smaller page
costs round trips, not work, because each page is one index-served query.
"""

T = TypeVar("T")


@dataclass(frozen=True, kw_only=True)
class Page(Generic[T]):
    """One page of a collection operation.

    ``next_cursor`` is ``None`` exactly on the last page.  ``truncated_by`` names the limit
    that made the page smaller than the caller's ``limit`` (for example
    ``"max_result_items"``), or is ``None``.
    """

    items: list[T]
    next_cursor: str | None
    truncated_by: str | None = None


def _canonical(bind: dict[str, Any]) -> str:
    """Return ``bind`` as canonical JSON, so tuples equal lists and ``True`` differs from ``1``."""
    return json.dumps(bind, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def encode_cursor(op: str, *, bind: dict[str, Any], key: list[Any]) -> str:
    """Return the opaque cursor that resumes ``op`` called with ``bind`` after ``key``.

    ``bind`` and ``key`` hold JSON values only; pass an enum as its ``.value``.
    """
    payload = {"v": _CURSOR_VERSION, "op": op, "bind": bind, "key": key}
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    return base64.urlsafe_b64encode(raw).decode()


def decode_cursor(token: str, *, op: str, bind: dict[str, Any]) -> list[Any]:
    """Return the keyset position a cursor holds.

    Raises ``ValueError`` when the token is not a cursor of the current version, or when it
    was minted by another operation or with other arguments; the second message names the
    operation and arguments the cursor was minted for.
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
