"""Unit tests for the page shape and the cursor codec.

Covers:
  file-operations/CollectionPaging/CursorRefusedForOtherArguments (codec level)
  file-operations/CollectionPaging/CursorRefusedForOtherPrincipal (codec level)
"""

from __future__ import annotations

import base64
import json

import pytest

from vfs.models import DirectoryEntry
from vfs.paging import Page, decode_cursor, encode_cursor

_BIND = {"namespace": "ns1", "principal": "alice", "path": "/src/", "recursive": False}


def test_cursor_round_trips_key():
    """A cursor decodes to the key it was minted with when op and bind match."""
    token = encode_cursor("list", _BIND, ["/src/b.txt"])

    assert decode_cursor(token, "list", dict(_BIND)) == ["/src/b.txt"]


def test_cursor_round_trips_composite_key():
    """Composite keys (score, hash, path) survive the round trip."""
    key = [0.75, "sha256:abc", "/a/é.txt"]
    token = encode_cursor("search", {"namespace": "ns1", "principal": "p"}, key)

    assert decode_cursor(token, "search", {"namespace": "ns1", "principal": "p"}) == key


@pytest.mark.parametrize(
    ("op", "bind"),
    [
        ("search", _BIND),
        ("list", {**_BIND, "namespace": "ns2"}),
        ("list", {**_BIND, "principal": "bob"}),
        ("list", {**_BIND, "path": "/docs/"}),
        ("list", {**_BIND, "recursive": True}),
    ],
    ids=["other-op", "other-namespace", "other-principal", "other-path", "other-argument"],
)
def test_cursor_refused_for_other_op_or_bind(op, bind):
    """A cursor used with another op or argument is refused, naming what it was minted for."""
    token = encode_cursor("list", _BIND, ["/src/b.txt"])

    with pytest.raises(ValueError, match=r"cursor was minted for list\(") as exc_info:
        decode_cursor(token, op, bind)

    message = str(exc_info.value)
    assert "namespace='ns1'" in message
    assert "principal='alice'" in message
    assert "path='/src/'" in message
    assert "recursive=False" in message


def test_cursor_round_trips_tuple_arguments():
    """A bind holding a tuple matches the same bind on decode, although JSON stores a list."""
    bind = {"namespace": "ns1", "principal": "alice", "paths": ("a", "b")}
    token = encode_cursor("search", bind, ["k"])

    assert decode_cursor(token, "search", dict(bind)) == ["k"]


def test_cursor_distinguishes_bool_from_int_arguments():
    """``recursive=True`` and ``recursive=1`` are different arguments."""
    token = encode_cursor("list", _BIND, ["/src/b.txt"])

    with pytest.raises(ValueError, match="minted for"):
        decode_cursor(token, "list", {**_BIND, "recursive": 0})


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode()


@pytest.mark.parametrize(
    "token",
    [
        "not base64 !!",
        "!" + encode_cursor("list", _BIND, ["/a"]),
        _b64(b"\xff\xfe"),
        _b64(json.dumps({"op": "list", "bind": _BIND, "key": ["/a"]}).encode()),
        _b64(json.dumps({"v": 2, "op": "list", "bind": _BIND, "key": ["/a"]}).encode()),
        _b64(json.dumps({"v": True, "op": "list", "bind": _BIND, "key": ["/a"]}).encode()),
        _b64(json.dumps(["/a"]).encode()),
        _b64(b"/src/b.txt"),
        _b64(b"[" * 200_000),
        12345,
    ],
    ids=[
        "non-base64",
        "stray-character",
        "non-utf8",
        "no-version",
        "unknown-version",
        "bool-version",
        "bare-list",
        "legacy-bare-path",
        "deeply-nested",
        "not-a-string",
    ],
)
def test_malformed_and_legacy_cursors_refused(token):
    """Malformed cursors and cursors minted before the versioned format raise ValueError."""
    with pytest.raises(ValueError, match="cursor"):
        decode_cursor(token, "list", _BIND)


def test_page_is_frozen():
    """A page is an immutable value."""
    page: Page[str] = Page(items=["a"], next_cursor=None, truncated_by=None)

    with pytest.raises(AttributeError):
        page.next_cursor = "x"  # type: ignore[misc]


def test_directory_entry_name():
    """A directory entry's path ends in '/' and its name is the child segment."""
    entry = DirectoryEntry(path="/src/lib/")

    assert entry.name == "lib"
    with pytest.raises(ValueError, match="/"):
        DirectoryEntry(path="/src/lib")
