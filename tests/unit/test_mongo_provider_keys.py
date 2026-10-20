"""The MongoDB store's provider-key encoding, which keeps ``.`` and ``$`` out of field names."""

from __future__ import annotations

import pytest

pytest.importorskip("motor")

from vfs.stores.mongo_metadata import decode_provider_key, encode_provider_key  # noqa: E402


@pytest.mark.parametrize("key", ["vfs.sqlite_fts5", "$a", 'a"b', "a\\b", "é.ü"])
def test_provider_key_round_trips(key: str) -> None:
    """Decoding an encoded key returns the key, and the encoded form holds no ``.`` and no leading ``$``."""
    stored = encode_provider_key(key)

    assert decode_provider_key(stored) == key
    assert "." not in stored
    assert not stored.startswith("$")
