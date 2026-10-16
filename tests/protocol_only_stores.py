"""Stores that expose exactly the members of their protocol, for protocol-surface tests.

Each class is built from the protocol's members and delegates each member, and nothing
else, to a real store.  Each member accepts exactly the protocol member's parameters, so a
value passed by position where the protocol declares it keyword-only raises ``TypeError``.
The class defines no ``__getattr__``, so a VFS call to a member the protocol does not
declare raises ``AttributeError``.
"""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any

from typing_extensions import get_protocol_members

from vfs.config import VFSConfig
from vfs.protocols.blob import BlobStore
from vfs.protocols.metadata import MetadataStore
from vfs.stores.local_blob import LocalFSBlobStore
from vfs.stores.sqlite_metadata import SQLiteMetadataStore
from vfs.vfs import VFS


def _delegate(protocol: type, *, name: str) -> Any:
    """Return a method that checks its arguments against the protocol member's signature and forwards ``name``
    to ``self._inner``, async when the protocol's member is."""
    signature = inspect.signature(getattr(protocol, name))
    if inspect.iscoroutinefunction(getattr(protocol, name)):

        async def forward_async(self: Any, *args: Any, **kwargs: Any) -> Any:
            signature.bind(self, *args, **kwargs)
            return await getattr(self._inner, name)(*args, **kwargs)

        return forward_async

    def forward(self: Any, *args: Any, **kwargs: Any) -> Any:
        signature.bind(self, *args, **kwargs)
        return getattr(self._inner, name)(*args, **kwargs)

    return forward


async def _counted_close(self: Any) -> None:
    self.close_calls += 1
    await self._inner.close()


def _protocol_only_class(name: str, *, protocol: type, overrides: dict[str, Any]) -> type:
    members = {member: _delegate(protocol, name=member) for member in get_protocol_members(protocol)}
    return type(name, (), {**members, **overrides, "close": _counted_close})


def _init_metadata(self: Any, db_path: str | Path) -> None:
    self._inner = SQLiteMetadataStore(str(db_path), pool_size=1)
    self.close_calls = 0


def _init_blob(self: Any, base_path: str | Path) -> None:
    self._inner = LocalFSBlobStore(base_path)
    self.close_calls = 0


ProtocolOnlyMetadataStore = _protocol_only_class(
    "ProtocolOnlyMetadataStore",
    protocol=MetadataStore,
    overrides={"__init__": _init_metadata, "native_text_search": lambda self: None},
)
ProtocolOnlyMetadataStore.__doc__ = "A ``MetadataStore`` over SQLite with no ``NativeTextSearch`` and no other member."

ProtocolOnlyBlobStore = _protocol_only_class(
    "ProtocolOnlyBlobStore", protocol=BlobStore, overrides={"__init__": _init_blob}
)
ProtocolOnlyBlobStore.__doc__ = "A ``BlobStore`` over the local filesystem with no other member."


async def protocol_only_vfs(tmp_path: Path) -> VFS:
    """Return an initialized VFS over a ``ProtocolOnlyMetadataStore`` and a ``ProtocolOnlyBlobStore`` in ``tmp_path``.

    The configured store URIs are never opened.
    """
    vfs = VFS(
        VFSConfig(
            metadata_store_uri=f"sqlite:///{tmp_path / 'unused.db'}",
            blob_store_uri=f"file:///{tmp_path / 'unused'}/",
            blob_cache_enabled=False,
            otel_enabled=False,
        )
    )
    vfs._meta = ProtocolOnlyMetadataStore(tmp_path / "meta.db")
    vfs._blob = ProtocolOnlyBlobStore(tmp_path / "blobs")
    await vfs.initialize()
    return vfs
