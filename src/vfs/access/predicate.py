"""Compile read-visibility rules for relational and document stores."""

from __future__ import annotations

from collections.abc import Iterable
import re
from typing import Any

import sqlalchemy as sa

from vfs.access.evaluate import prefix_matches
from vfs.models import Permission
from vfs.stores.schema import path_startswith


def _directory_prefix(prefix: str) -> str:
    """Return ``prefix`` with a trailing slash, the form ``prefix_matches`` compares against."""
    return prefix if prefix.endswith("/") else prefix + "/"


def _sql_prefix(path_column: Any, prefix: str) -> Any:
    """Compile ``prefix_matches(prefix, path)`` to SQL for ``path_column``.

    Mirrors the evaluator's two arms exactly: the path equals the prefix, or the path is
    under the prefix at a segment boundary.  The ``LIKE`` pattern is escaped so a ``_`` or
    ``%`` in a granted prefix matches literally instead of acting as a wildcard.
    """
    return sa.or_(
        path_column == prefix,
        path_startswith(path_column, _directory_prefix(prefix)),
    )


def sql_visible_predicate(rules: Iterable[Permission], path_column: Any) -> Any:
    """Return a SQL expression equivalent to longest-prefix read evaluation."""
    materialized = list(rules)
    clauses = []
    for rule in materialized:
        if "read" not in rule.operations:
            continue
        shadowing_denies = [
            candidate
            for candidate in materialized
            if "read" not in candidate.operations
            and len(candidate.path_prefix) > len(rule.path_prefix)
            and prefix_matches(rule.path_prefix, candidate.path_prefix)
        ]
        clause = _sql_prefix(path_column, rule.path_prefix)
        if shadowing_denies:
            clause = sa.and_(
                clause,
                *[sa.not_(_sql_prefix(path_column, deny.path_prefix)) for deny in shadowing_denies],
            )
        clauses.append(clause)
    return sa.or_(*clauses) if clauses else sa.false()


def _mongo_prefix_pattern(prefix: str) -> str:
    """Compile ``prefix_matches(prefix, path)`` to a regex, matching the evaluator's two arms.

    The path equals the prefix, or it starts with the prefix's directory form.  Both arms
    are escaped, so a ``.`` or other regex metacharacter in a granted prefix matches
    literally.  A prefix that already ends in a slash never matches the bare path above it.
    """
    return f"^(?:{re.escape(prefix)}$|{re.escape(_directory_prefix(prefix))})"


def mongo_visible_predicate(rules: Iterable[Permission], field: str = "path") -> dict[str, Any]:
    """Return a Mongo query equivalent to longest-prefix read evaluation."""
    materialized = list(rules)
    clauses: list[dict[str, Any]] = []
    for rule in materialized:
        if "read" not in rule.operations:
            continue
        shadowing_denies = [
            candidate
            for candidate in materialized
            if "read" not in candidate.operations
            and len(candidate.path_prefix) > len(rule.path_prefix)
            and prefix_matches(rule.path_prefix, candidate.path_prefix)
        ]
        clause: dict[str, Any] = {field: {"$regex": _mongo_prefix_pattern(rule.path_prefix)}}
        if shadowing_denies:
            clause = {
                "$and": [
                    clause,
                    *[
                        {field: {"$not": {"$regex": _mongo_prefix_pattern(deny.path_prefix)}}}
                        for deny in shadowing_denies
                    ],
                ]
            }
        clauses.append(clause)
    return {"$or": clauses} if clauses else {"_id": {"$exists": False}}
