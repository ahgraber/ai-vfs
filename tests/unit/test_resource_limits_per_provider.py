"""Every filesystem ``ResourceLimits`` field, breached through every provider.

Covers ``FsPortEnforcesResourceLimits`` and ``FsOperationsRateLimiting``: the limits hold
whichever sandbox surface the script reaches the VFS through.
"""

from __future__ import annotations

import dataclasses
import importlib.util

from pyleak import no_task_leaks
import pytest
import pytest_asyncio

from vfs.protocols.execution import ResourceLimits

_PROVIDER_MODULES = {"just-bash": "just_bash", "monty": "pydantic_monty"}

# A script per (provider, limit) that breaches a limit of 1 on a 6-byte file ``/a.txt``.
BREACHES = {
    ("just-bash", "max_operations"): "cat /a.txt; cat /a.txt",
    ("just-bash", "max_read_bytes"): "cat /a.txt",
    ("just-bash", "max_write_bytes"): "echo hello > /w.txt",
    ("monty", "max_operations"): "await cat('/a.txt')\nawait cat('/a.txt')",
    ("monty", "max_read_bytes"): "from pathlib import Path\nPath('/a.txt').read_text()",
    ("monty", "max_write_bytes"): "from pathlib import Path\nPath('/w.txt').write_text('hello')",
}

# ``ResourceLimits`` fields this file does not breach, with where they are covered.
COVERED_ELSEWHERE = {
    "timeout_seconds": "test_execute.py TestTimeoutReturnsStructuredResult and the provider timeout tests",
    "max_memory_bytes": "honored by Monty only, a queryable capability (test_execution_protocol.py)",
    "max_result_items": "the ceiling tests over every listing verb (test_just_bash_provider.py, test_pagination.py)",
}


def test_every_limit_field_is_breached_or_covered_elsewhere():
    fields = {field.name for field in dataclasses.fields(ResourceLimits)}
    assert fields == {limit for _provider, limit in BREACHES} | COVERED_ELSEWHERE.keys()


def test_every_provider_breaches_every_filesystem_limit():
    limits = {limit for _provider, limit in BREACHES}
    assert set(BREACHES) == {(provider, limit) for provider in _PROVIDER_MODULES for limit in limits}


@pytest_asyncio.fixture
async def world(vfs_no_audit):
    from tests.vfs_world import admin_and_reader

    ns, admin, agent = await admin_and_reader(
        vfs_no_audit, grants={"/": {"read", "write", "execute"}}, namespace_name="limits"
    )
    await vfs_no_audit.write("/a.txt", namespace_id=ns.id, data=b"hello\n", principal_id=admin.id)
    return vfs_no_audit, ns, agent


@pytest.mark.asyncio
@pytest.mark.parametrize(("provider", "limit"), sorted(BREACHES))
async def test_breached_limit_ends_the_run_as_budget_exceeded(world, provider, limit):
    if importlib.util.find_spec(_PROVIDER_MODULES[provider]) is None:
        pytest.skip(f"{provider} not installed")
    vfs, ns, agent = world

    async with no_task_leaks(action="raise"):
        result = await vfs.execute(
            BREACHES[provider, limit],
            namespace_id=ns.id,
            principal_id=agent.id,
            provider_name=provider,
            resource_limits=ResourceLimits(**{limit: 1}),
        )

    assert (result.success, result.error_type) == (False, "budget_exceeded")
