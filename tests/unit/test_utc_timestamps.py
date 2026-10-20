"""Storage ``TimestampsAreUtc``: models refuse naive timestamps and hold every other one in UTC."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from vfs.models import AuditEvent, FileMeta, Namespace, Permission, Principal, SearchArtifact, VersionMeta

NAIVE = datetime(2026, 10, 17, 12, 0)
PLUS_TWO = datetime(2026, 10, 17, 12, 0, tzinfo=timezone(timedelta(hours=2)))


def _file(when: datetime) -> FileMeta:
    return FileMeta(
        namespace_id="ns",
        path="/a.md",
        current_version_id="v",
        current_version_number=1,
        created_at=when,
        updated_at=when,
    )


def _version(when: datetime) -> VersionMeta:
    return VersionMeta(
        id="v",
        file_id="f",
        namespace_id="ns",
        version_number=1,
        content_hash="h",
        size=1,
        created_at=when,
        created_by="p",
    )


def _permission(when: datetime) -> Permission:
    return Permission(
        id="g", principal_id="p", namespace_id="ns", path_prefix="/", operations={"read"}, created_at=when
    )


def _event(when: datetime) -> AuditEvent:
    return AuditEvent(event_id="e", timestamp=when, namespace_id="ns", principal_id="p", operation="write")


def _namespace(when: datetime) -> Namespace:
    return Namespace(id="ns", display_name="n", created_at=when, created_by="p")


def _principal(when: datetime) -> Principal:
    return Principal(id="p", display_name="p", principal_type="agent", created_at=when)


def _artifact(when: datetime) -> SearchArtifact:
    return SearchArtifact(
        status="ready",
        schema_version=1,
        provider_key="k",
        provider_version="1",
        params_hash="ph",
        content_hash="h",
        created_at=when,
        storage="inline",
    )


BUILDERS = {
    "FileMeta": (_file, ("created_at", "updated_at")),
    "VersionMeta": (_version, ("created_at",)),
    "Permission": (_permission, ("created_at",)),
    "AuditEvent": (_event, ("timestamp",)),
    "Namespace": (_namespace, ("created_at",)),
    "Principal": (_principal, ("created_at",)),
    "SearchArtifact": (_artifact, ("created_at",)),
}


@pytest.mark.parametrize("name", BUILDERS)
def test_naive_timestamp_refused(name: str) -> None:
    """NaiveTimestampRefused: building a record with a timestamp that has no timezone raises ValueError."""
    build, _fields = BUILDERS[name]
    with pytest.raises(ValueError, match="timezone"):
        build(NAIVE)


@pytest.mark.parametrize("name", BUILDERS)
def test_offset_timestamp_held_as_utc(name: str) -> None:
    """A timestamp at +02:00 becomes the same instant in UTC."""
    build, fields = BUILDERS[name]
    record: Any = build(PLUS_TWO)
    for field in fields:
        value = getattr(record, field)
        assert value == datetime(2026, 10, 17, 10, 0, tzinfo=timezone.utc)
        assert value.utcoffset() == timedelta(0)


MUTABLE = [name for name in BUILDERS if name != "SearchArtifact"]
"""The records whose fields can be assigned after they are built; ``SearchArtifact`` is frozen."""

UTC_NOON = datetime(2026, 10, 17, 12, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize("name", MUTABLE)
def test_naive_timestamp_assignment_refused(name: str) -> None:
    """NaiveTimestampAssignmentRefused: assigning a naive timestamp raises ValueError and keeps the old value."""
    build, fields = BUILDERS[name]
    record: Any = build(UTC_NOON)
    for field in fields:
        with pytest.raises(ValueError, match="timezone"):
            setattr(record, field, NAIVE)
        assert getattr(record, field) == UTC_NOON


@pytest.mark.parametrize("name", MUTABLE)
def test_offset_timestamp_assigned_as_utc(name: str) -> None:
    """OffsetTimestampAssignedAsUtc: a timestamp at +02:00 assigned to a field becomes the same instant in UTC."""
    build, fields = BUILDERS[name]
    record: Any = build(UTC_NOON)
    for field in fields:
        setattr(record, field, PLUS_TWO)
        assert getattr(record, field).utcoffset() == timedelta(0)
        assert getattr(record, field) == datetime(2026, 10, 17, 10, 0, tzinfo=timezone.utc)


def test_artifact_from_stored_text_without_offset_reads_as_utc() -> None:
    """Stored artifact text with no offset is read as UTC, not refused."""
    stored = _artifact(PLUS_TWO).to_dict() | {"created_at": "2026-10-17T10:00:00"}
    assert SearchArtifact.from_dict(stored).created_at == datetime(2026, 10, 17, 10, 0, tzinfo=timezone.utc)
