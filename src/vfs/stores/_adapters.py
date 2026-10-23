"""The store adapters that need an optional extra, keyed by URI scheme, and how to load one.

Each adapter is described as ``(extra_name, driver_module, adapter_module, class_name)``.  An adapter
loads when the VFS opens its store, so a missing extra fails then with the install command to run.
Driver-backed adapters receive the full URI (SQLAlchemy, motor, and aiobotocore parse it themselves).
"""

from __future__ import annotations

import importlib
import importlib.util

from vfs._uris import MONGO_SCHEMES, POSTGRES_SCHEMES

POSTGRES_ADAPTER = ("postgres", "asyncpg", "vfs.stores.postgres_metadata", "PostgresMetadataStore")

MONGO_ADAPTER = ("mongo", "motor", "vfs.stores.mongo_metadata", "MongoMetadataStore")

METADATA_ADAPTERS = {
    **dict.fromkeys(sorted(POSTGRES_SCHEMES), POSTGRES_ADAPTER),
    **dict.fromkeys(sorted(MONGO_SCHEMES), MONGO_ADAPTER),
}

BLOB_ADAPTERS = {
    "s3": ("s3", "aiobotocore", "vfs.stores.s3_blob", "S3BlobStore"),
}


def load_optional_adapter(scheme: str, *, spec: tuple[str, str, str, str]) -> type:
    """Import and return an optional adapter class, or raise a clear, actionable error.

    Both the driver and the adapter module are probed before import so neither a missing
    optional dependency nor an absent adapter module surfaces as an opaque
    ``ModuleNotFoundError``.
    """
    extra, driver, adapter_module, class_name = spec
    if importlib.util.find_spec(driver) is None:
        raise ImportError(
            f"{scheme!r} support requires the optional {extra!r} extra "
            f"(missing dependency {driver!r}). Install it with: pip install 'ai-vfs[{extra}]'"
        )
    if importlib.util.find_spec(adapter_module) is None:
        raise ImportError(
            f"{scheme!r} support is not available in this build of ai-vfs (adapter {adapter_module!r} is not present)."
        )
    module = importlib.import_module(adapter_module)
    return getattr(module, class_name)
