"""A fake execution provider, for tests that need ``vfs.execute`` to run without a sandbox."""

from __future__ import annotations

import asyncio
from typing import Any

from vfs.protocols.execution import ExecutionCapabilities, ExecutionResult, ResourceLimits


class FakeProvider:
    """Minimal ExecutionProvider for testing dispatch without pydantic-monty.

    Behaviour is controlled by constructor arguments:
    - ``result``: the ExecutionResult to return on success.
    - ``raise_exc``: if not None, raised from execute() after dispatch.
    - ``sleep_seconds``: if > 0, execute sleeps this long (for timeout tests).
    """

    def __init__(
        self,
        result: ExecutionResult | None = None,
        *,
        raise_exc: BaseException | None = None,
        sleep_seconds: float = 0.0,
    ) -> None:
        self._result = result or ExecutionResult(success=True, output="ok")
        self._raise_exc = raise_exc
        self._sleep_seconds = sleep_seconds
        self.execute_calls: list[tuple[str, Any, Any, ResourceLimits]] = []

    async def execute(
        self, *, code: str, fs_ops: Any, fs_port: Any, resource_limits: ResourceLimits
    ) -> ExecutionResult:
        self.execute_calls.append((code, fs_ops, fs_port, resource_limits))
        if self._sleep_seconds > 0:
            await asyncio.sleep(self._sleep_seconds)
        if self._raise_exc is not None:
            raise self._raise_exc
        return self._result

    def capabilities(self) -> ExecutionCapabilities:
        return ExecutionCapabilities(supports_async=True, language="python", tier="fake")
