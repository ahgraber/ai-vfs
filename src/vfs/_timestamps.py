"""The UTC rule for timestamps: refuse a value with no timezone, and hold every other one in UTC."""

from __future__ import annotations

from datetime import datetime, timezone


def require_utc(value: datetime) -> datetime:
    """Return ``value`` as the same instant in UTC.

    Raises:
        ValueError: ``value`` has no timezone.
    """
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"timestamp {value.isoformat()} has no timezone")
    return value.astimezone(timezone.utc)


def parse_stored_utc(text: str) -> datetime:
    """Parse ISO-8601 text read from a store, reading text with no offset as UTC.

    ai-vfs writes every timestamp with ``+00:00``; text without an offset comes from a row
    another tool wrote, and refusing it would make that row unreadable.
    """
    value = datetime.fromisoformat(text)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)
