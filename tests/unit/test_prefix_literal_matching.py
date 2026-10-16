"""PrefixQueryLiteralMatching on SQLite: prefix queries treat LIKE, GLOB, and regex characters literally."""

from __future__ import annotations

from hypothesis import HealthCheck, given, settings, strategies as st
import pytest
from tests import prefix_literal_contract


@pytest.mark.asyncio
async def test_spec_examples(vfs_no_audit):
    """UnderscoreInPrefixMatchesLiterally, PercentInPrefixMatchesLiterally, and a backslash prefix."""
    await prefix_literal_contract.check_spec_examples(vfs_no_audit)


@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(data=st.data(), directories=prefix_literal_contract.DIRECTORIES)
@pytest.mark.asyncio
async def test_prefix_queries_match_literally(vfs_no_audit, data, directories):
    """Every prefix query returns exactly the paths that start with the prefix as a string."""
    prefix = data.draw(st.sampled_from(directories))
    await prefix_literal_contract.check_prefix_queries_match_literally(
        vfs_no_audit, directories=directories, prefix=prefix
    )
