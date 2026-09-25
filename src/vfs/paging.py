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

T = TypeVar("T")


@dataclass(frozen=True)
class Page(Generic[T]):
    """One page of a collection operation.

    ``next_cursor`` is ``None`` exactly on the last page.  ``truncated_by`` names the limit
    that made the page smaller than the caller's ``limit`` (for example
    ``"max_result_items"``), or is ``None``.
    """

    items: list[T]
    next_cursor: str | None
    truncated_by: str | None = None


def encode_cursor(op: str, bind: dict[str, Any], key: list[Any]) -> str:
    """Return the opaque cursor that resumes ``op`` called with ``bind`` after ``key``."""
    payload = {"v": _CURSOR_VERSION, "op": op, "bind": bind, "key": key}
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    return base64.urlsafe_b64encode(raw).decode()


def decode_cursor(token: str, op: str, bind: dict[str, Any]) -> list[Any]:
    """Return the keyset position a cursor holds.

    Raises ``ValueError`` when the token is not a cursor of the current version, or when it
    was minted by another operation or with other arguments; the second message names the
    operation and arguments the cursor was minted for.
    """
    try:
        payload = json.loads(base64.urlsafe_b64decode(token.encode()).decode())
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError("invalid cursor") from exc
    if (
        not isinstance(payload, dict)
        or payload.get("v") != _CURSOR_VERSION
        or not isinstance(payload.get("op"), str)
        or not isinstance(payload.get("bind"), dict)
        or not isinstance(payload.get("key"), list)
    ):
        raise ValueError("invalid cursor")
    if payload["op"] != op or payload["bind"] != bind:
        args = ", ".join(f"{name}={value!r}" for name, value in payload["bind"].items())
        raise ValueError(f"cursor was minted for {payload['op']}({args})")
    return payload["key"]
