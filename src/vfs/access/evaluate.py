"""Pure longest-prefix access-control evaluation."""

from __future__ import annotations

from collections.abc import Iterable

from vfs._paths import dir_prefix
from vfs.models import Permission


def prefix_matches(path_prefix: str, *, path: str) -> bool:
    """Return whether ``path`` is inside ``path_prefix`` at a segment boundary."""
    if path == path_prefix:
        return True
    return path.startswith(dir_prefix(path_prefix))


def allowed(rules: Iterable[Permission], *, path: str, operation: str) -> bool:
    """Return whether the rule with the longest matching ``path_prefix`` grants ``operation`` on ``path``.

    The longest matching rule decides alone: a shorter rule that grants ``operation`` does not apply
    when the longest rule omits it.  Among rules with the same prefix, the first in iteration order
    decides; their operations are not merged.  Returns ``False`` when no rule matches.
    """
    matches = [rule for rule in rules if prefix_matches(rule.path_prefix, path=path)]
    if not matches:
        return False
    most_specific = max(matches, key=lambda rule: len(rule.path_prefix))
    return operation in most_specific.operations


def visible(rules: Iterable[Permission], *, paths: Iterable[str]) -> set[str]:
    """Return the members of ``paths`` on which ``allowed`` grants ``read``."""
    materialized = list(rules)
    return {path for path in paths if allowed(materialized, path=path, operation="read")}
