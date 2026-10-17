"""Find and load an execution provider by name.

A provider needs an optional extra, so its adapter module is imported only when
``resolve_execution_provider`` asks for it.  A missing extra then raises an error that names the
extra to install, not a bare ``ModuleNotFoundError``.

``_EXECUTION_PROVIDERS`` maps each provider name to the extra, the driver module that the extra
installs, the adapter module, and the adapter class.  To add a provider, add a row.
"""

from __future__ import annotations

import importlib
import importlib.util
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from vfs.protocols.execution import ExecutionProvider

#: Provider name → (extra_name, driver_module, adapter_module, class_name).
#: ``driver_module`` is the importable guard for the optional dependency.
_EXECUTION_PROVIDERS: dict[str, tuple[str, str, str, str]] = {
    "monty": (
        "monty",
        "pydantic_monty",
        "vfs.execution.monty_provider",
        "MontyExecutionProvider",
    ),
    "just-bash": (
        "just-bash",
        "just_bash",
        "vfs.execution.just_bash_provider",
        "JustBashExecutionProvider",
    ),
}


def resolve_execution_provider(name: str) -> ExecutionProvider:
    """Return a new execution provider for ``name``: ``"monty"`` or ``"just-bash"``.

    ``VFS.execute`` calls this with its ``provider_name``.  A missing extra fails here, not at
    import time.

    Raises:
        ValueError: ``name`` is not a registered provider; the message lists the known names.
        ImportError: the provider's extra is not installed, and the message gives the
            ``pip install 'ai-vfs[extra]'`` command; or the provider's adapter module is absent
            from the build.

    See Also:
        VFS.execute: run code with a provider.
        execution: the providers and their extras.
    """
    spec = _EXECUTION_PROVIDERS.get(name)
    if spec is None:
        known = ", ".join(sorted(_EXECUTION_PROVIDERS))
        raise ValueError(f"Unknown execution provider {name!r}. Known providers: {known or '(none registered)'}.")

    extra, driver, adapter_module, class_name = spec
    if importlib.util.find_spec(driver) is None:
        raise ImportError(
            f"Execution provider {name!r} requires the optional {extra!r} extra "
            f"(missing dependency {driver!r}). "
            f"Install it with: pip install 'ai-vfs[{extra}]'"
        )
    if importlib.util.find_spec(adapter_module) is None:
        raise ImportError(
            f"Execution provider {name!r} is not available in this build of ai-vfs "
            f"(adapter {adapter_module!r} is not present)."
        )
    module = importlib.import_module(adapter_module)
    cls = getattr(module, class_name)
    return cls()
