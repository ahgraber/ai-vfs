"""Pure longest-prefix access-control evaluation."""

from __future__ import annotations

from collections.abc import Iterable

from vfs.models import Permission


def prefix_matches(path_prefix: str, path: str) -> bool:
    """Return whether ``path`` is inside ``path_prefix`` at a segment boundary."""
    if path == path_prefix:
        return True
    directory_prefix = path_prefix if path_prefix.endswith("/") else path_prefix + "/"
    return path.startswith(directory_prefix)


def allowed(rules: Iterable[Permission], path: str, operation: str) -> bool:
    """Evaluate the most-specific matching permission rule."""
    matches = [rule for rule in rules if prefix_matches(rule.path_prefix, path)]
    if not matches:
        return False
    most_specific = max(matches, key=lambda rule: len(rule.path_prefix))
    return operation in most_specific.operations


def visible(rules: Iterable[Permission], paths: Iterable[str]) -> set[str]:
    """Return paths readable under the same evaluator used by point checks."""
    materialized = list(rules)
    return {path for path in paths if allowed(materialized, path, "read")}
