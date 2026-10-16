"""Unit tests for the page shape and the cursor codec.

Covers:
  file-operations/CollectionPaging/CursorRefusedForOtherArguments (codec level)
  file-operations/CollectionPaging/CursorRefusedForOtherPrincipal (codec level)
"""

from __future__ import annotations

import base64
import json

from hypothesis import given, strategies as st
import pytest

from vfs.models import DirectoryEntry
from vfs.paging import Page, decode_cursor, encode_cursor

_BIND = {"namespace": "ns1", "principal": "alice", "path": "/src/", "recursive": False}


def test_cursor_round_trips_key():
    """A cursor decodes to the key it was minted with when op and bind match."""
    token = encode_cursor("list", bind=_BIND, key=["/src/b.txt"])

    assert decode_cursor(token, op="list", bind=dict(_BIND)) == ["/src/b.txt"]


def test_cursor_round_trips_composite_key():
    """Composite keys (score, hash, path) survive the round trip."""
    key = [0.75, "sha256:abc", "/a/é.txt"]
    token = encode_cursor("search", bind={"namespace": "ns1", "principal": "p"}, key=key)

    assert decode_cursor(token, op="search", bind={"namespace": "ns1", "principal": "p"}) == key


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
    token = encode_cursor("list", bind=_BIND, key=["/src/b.txt"])

    with pytest.raises(ValueError, match=r"cursor was minted for list\(") as exc_info:
        decode_cursor(token, op=op, bind=bind)

    message = str(exc_info.value)
    assert "namespace='ns1'" in message
    assert "principal='alice'" in message
    assert "path='/src/'" in message
    assert "recursive=False" in message


def test_cursor_round_trips_tuple_arguments():
    """A bind holding a tuple matches the same bind on decode, although JSON stores a list."""
    bind = {"namespace": "ns1", "principal": "alice", "paths": ("a", "b")}
    token = encode_cursor("search", bind=bind, key=["k"])

    assert decode_cursor(token, op="search", bind=dict(bind)) == ["k"]


def test_cursor_distinguishes_bool_from_int_arguments():
    """``recursive=True`` and ``recursive=1`` are different arguments."""
    token = encode_cursor("list", bind=_BIND, key=["/src/b.txt"])

    with pytest.raises(ValueError, match="minted for"):
        decode_cursor(token, op="list", bind={**_BIND, "recursive": 0})


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode()


@pytest.mark.parametrize(
    "token",
    [
        "not base64 !!",
        "!" + encode_cursor("list", bind=_BIND, key=["/a"]),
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
        "bare-path",
        "deeply-nested",
        "not-a-string",
    ],
)
def test_malformed_cursors_refused(token):
    """Malformed and unversioned cursors raise ValueError."""
    with pytest.raises(ValueError, match="cursor"):
        decode_cursor(token, op="list", bind=_BIND)


_JSON_VALUES = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False, allow_infinity=False) | st.text(),
    lambda children: st.lists(children, max_size=3) | st.dictionaries(st.text(max_size=5), children, max_size=3),
    max_leaves=10,
)
_BINDS = st.dictionaries(st.text(max_size=8), _JSON_VALUES, max_size=5)


def _json(value) -> str:
    return json.dumps(value, sort_keys=True)


@given(op=st.text(max_size=8), bind=_BINDS, key=st.lists(_JSON_VALUES, max_size=4))
def test_cursor_round_trips_any_json_key(op, bind, key):
    """Any JSON bind and key survive the round trip when op and bind match."""
    token = encode_cursor(op, bind=bind, key=key)

    assert _json(decode_cursor(token, op=op, bind=json.loads(json.dumps(bind)))) == _json(key)


@st.composite
def _bind_and_other(draw):
    """Draw a bind and a second bind: unrelated, equal, or differing in one argument."""
    bind = draw(_BINDS)
    other = draw(
        st.one_of(
            _BINDS,
            st.just(dict(bind)),
            st.tuples(st.sampled_from(sorted(bind)) if bind else st.text(max_size=8), _JSON_VALUES).map(
                lambda change: {**bind, change[0]: change[1]}
            ),
        )
    )
    return bind, other


@given(binds=_bind_and_other(), key=st.lists(_JSON_VALUES, max_size=4))
def test_cursor_accepted_exactly_for_an_equal_bind(binds, key):
    """A cursor decodes under a bind with the same JSON form and is refused under any other."""
    bind, other = binds
    token = encode_cursor("list", bind=bind, key=key)

    if _json(other) == _json(bind):
        assert _json(decode_cursor(token, op="list", bind=other)) == _json(key)
    else:
        with pytest.raises(ValueError, match=r"cursor was minted for list\("):
            decode_cursor(token, op="list", bind=other)


@given(token=st.text() | st.binary().map(lambda raw: base64.urlsafe_b64encode(raw).decode()))
def test_arbitrary_tokens_raise_only_value_error(token):
    """Decoding arbitrary text or base64 input returns a key or raises ValueError, nothing else."""
    try:
        key = decode_cursor(token, op="list", bind=_BIND)
    except ValueError:
        return
    assert isinstance(key, list)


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
