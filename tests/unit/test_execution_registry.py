"""Unit tests for the execution provider registry (``resolve_execution_provider``).

Covers the ``ExecutionProviderRegistry`` requirement scenarios:
  ExecutionProviderRegistry/UnknownProviderRejected
  ExecutionProviderRegistry/MissingMontyExtraRaises
  ExecutionProviderRegistry/MissingJustBashExtraRaises
  ExecutionProviderRegistry/VfsImportsWithoutAnyProvider

The missing-extra scenarios simulate the absence of an optional dependency by
monkeypatching ``importlib.util.find_spec`` (the lazy-import guard the registry
uses), so they run regardless of which extras are installed in the test env.
"""

from __future__ import annotations

import importlib.util
import inspect
import os
import pathlib
import subprocess
import sys

import pytest

import vfs
from vfs.execution.registry import resolve_execution_provider

# Driver guard modules the registry probes via ``importlib.util.find_spec``.
_MONTY_DRIVER = "pydantic_monty"
_JUST_BASH_DRIVER = "just_bash"


def _find_spec_absent(*absent: str):
    """Return a ``find_spec`` replacement that reports ``absent`` modules missing.

    All other modules resolve through the real ``importlib.util.find_spec`` so
    the rest of the interpreter is unaffected.
    """
    real_find_spec = importlib.util.find_spec

    def fake(name: str, package: str | None = None):
        if name in absent:
            return None
        return real_find_spec(name, package)

    return fake


# ---------------------------------------------------------------------------
# ExecutionProviderRegistry/UnknownProviderRejected
# ---------------------------------------------------------------------------


class TestUnknownProviderRejected:
    """An unknown provider name raises ValueError naming the known providers."""

    def test_unknown_provider_raises_value_error(self):
        with pytest.raises(ValueError, match="nonexistent") as exc_info:
            resolve_execution_provider("nonexistent")
        # The message names the unknown provider and lists the known ones.
        assert "Unknown execution provider" in str(exc_info.value)
        assert "Known providers: " in str(exc_info.value)


# ---------------------------------------------------------------------------
# ExecutionProviderRegistry/MissingMontyExtraRaises
# ---------------------------------------------------------------------------


class TestMissingMontyExtraRaises:
    """A missing ``monty`` extra yields an actionable install message, not a traceback."""

    def test_missing_monty_extra(self, monkeypatch):
        monkeypatch.setattr(importlib.util, "find_spec", _find_spec_absent(_MONTY_DRIVER))
        with pytest.raises(ImportError) as exc_info:
            resolve_execution_provider("monty")
        msg = str(exc_info.value)
        assert "ai-vfs[monty]" in msg
        assert "pip install" in msg
        assert "Traceback" not in msg


# ---------------------------------------------------------------------------
# ExecutionProviderRegistry/MissingJustBashExtraRaises
# ---------------------------------------------------------------------------


class TestMissingJustBashExtraRaises:
    """A missing ``just-bash`` extra yields an actionable install message, not a traceback."""

    def test_missing_just_bash_extra(self, monkeypatch):
        monkeypatch.setattr(importlib.util, "find_spec", _find_spec_absent(_JUST_BASH_DRIVER))
        with pytest.raises(ImportError) as exc_info:
            resolve_execution_provider("just-bash")
        msg = str(exc_info.value)
        assert "ai-vfs[just-bash]" in msg
        assert "pip install" in msg


# ---------------------------------------------------------------------------
# ExecutionProviderRegistry/VfsImportsWithoutAnyProvider
# ---------------------------------------------------------------------------


#: Run in a fresh interpreter: block both execution drivers before ``vfs`` is imported, then
#: import ``vfs`` and do a write and a read.  Prints ``ok`` on success.
_IMPORT_WITHOUT_PROVIDERS = """
import asyncio
import importlib.abc
import sys

BLOCKED = {"pydantic_monty", "just_bash"}


# Raising (instead of returning None) makes any import of a driver fail, including one
# behind importlib.util.find_spec; an import-time availability probe in vfs would fail
# here although a real absence returns None.
class BlockDrivers(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path, target=None):
        if name.split(".")[0] in BLOCKED:
            raise ModuleNotFoundError(name)
        return None


sys.meta_path.insert(0, BlockDrivers())

from vfs import VFS, VFSConfig


async def main(root):
    vfs = VFS(
        VFSConfig(
            metadata_store_uri=f"sqlite:///{root}/test.db",
            blob_store_uri=f"file:///{root}/blobs/",
            otel_enabled=False,
            audit_log_enabled=False,
            blob_cache_enabled=False,
        )
    )
    await vfs.initialize()
    admin = await vfs.create_principal("admin")
    namespace = await vfs.create_namespace("registry", principal_id=admin.id)
    await vfs.bootstrap_admin(principal_id=admin.id, namespace_id=namespace.id)
    await vfs.grant(
        grantor_id=admin.id,
        grantee_id=admin.id,
        namespace_id=namespace.id,
        path_prefix="/",
        operations={"read", "write"},
    )
    await vfs.write("/doc.txt", namespace_id=namespace.id, data=b"hello", principal_id=admin.id)
    assert await vfs.read("/doc.txt", namespace_id=namespace.id, principal_id=admin.id) == b"hello"
    await vfs.close()
    assert not BLOCKED & set(sys.modules)
    print("ok")


asyncio.run(main(sys.argv[1]))
"""


def test_vfs_imports_and_operates_without_any_provider(tmp_path):
    """VfsImportsWithoutAnyProvider: with both execution drivers unimportable from the start, ``vfs``
    imports and a write and a read succeed."""
    src = pathlib.Path(vfs.__file__).parent.parent
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [str(src), os.environ.get("PYTHONPATH")]))}
    result = subprocess.run(  # NOQA: S603 - a fixed script run by this interpreter
        [sys.executable, "-c", _IMPORT_WITHOUT_PROVIDERS, str(tmp_path)],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_resolve_takes_only_the_name():
    """ExecutionProviderRegistry: the provider is resolved from its name alone."""
    assert list(inspect.signature(resolve_execution_provider).parameters) == ["name"]
