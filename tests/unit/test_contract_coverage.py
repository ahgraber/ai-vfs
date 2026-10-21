"""Every shared store-contract check runs against every backend, unless excluded with a reason.

The contract modules hold one ``check_*`` per clause; each backend's test files call them by
hand, so a check added to a contract, or a call left out of one backend, would otherwise go
unnoticed.  This reads the test sources, so it runs without the backends' containers.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

_TESTS = Path(__file__).resolve().parents[1]

# The test files that run contract checks against each backend.
BACKEND_FILES = {
    "sqlite": [
        "unit/test_sqlite_metadata.py",
        "unit/test_boundary_hardening.py",
        "unit/test_cold_index_reindex.py",
        "unit/test_native_text_search.py",
        "unit/test_pagination.py",
        "unit/test_permission_aggregate.py",
        "unit/test_trash.py",
        "unit/test_vfs_uri_resolution.py",
    ],
    "postgres": [
        "integration/test_postgres_metadata.py",
        "integration/test_vfs_access_control.py",
        "integration/test_publish_on_observed_current_version.py",
    ],
    "mongo": [
        "integration/test_mongo_metadata.py",
        "integration/test_vfs_access_control.py",
        "integration/test_publish_on_observed_current_version.py",
    ],
}

CONTRACTS = [
    "store_collection_contract",
    "native_candidate_contract",
    "access_search_contract",
    "publish_contract",
    "transaction_contract",
]

# (backend, contract, check) -> why that backend does not run it.  ``"*"`` excludes every check.
EXCLUDED = {
    ("mongo", "store_collection_contract", "check_sql_read_leaves_no_open_transaction"): "SQL stores only",
    ("mongo", "store_collection_contract", "check_child_listing_issues_one_statement_per_page"): (
        "counts SQL statements; Mongo runs one aggregation pipeline per call"
    ),
    ("mongo", "native_candidate_contract", "*"): "Mongo offers no native text search (native_text_search() is None)",
    ("mongo", "transaction_contract", "*"): "the MongoDB store is not transactional",
}


def _checks(contract: str) -> set[str]:
    tree = ast.parse((_TESTS / f"{contract}.py").read_text())
    return {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("check_")
    }


def _excluded(backend: str, *, contract: str, check: str) -> bool:
    return (backend, contract, check) in EXCLUDED or (backend, contract, "*") in EXCLUDED


@pytest.mark.parametrize("contract", CONTRACTS)
@pytest.mark.parametrize("backend", sorted(BACKEND_FILES))
def test_backend_runs_every_contract_check(backend, contract):
    sources = "\n".join((_TESTS / name).read_text() for name in BACKEND_FILES[backend])
    missing = {
        check
        for check in _checks(contract)
        if f"{check}(" not in sources and not _excluded(backend, contract=contract, check=check)
    }

    assert not missing, f"{backend} never runs {sorted(missing)}"
