"""Static unit tests for the Postgres fulltext tsquery construction.

These exercise ``_fulltext_tsquery`` (the tsquery builder behind the Postgres
``NativeTextSearch`` FULLTEXT candidate query) without touching a database.  They guard the
invariants that matter for safety and correctness:

- user terms are carried only as bound parameters (never interpolated into SQL),
- ANY OR-combines one ``plainto_tsquery`` per whitespace-split term,
- a single-term ANY query reduces to exactly one ``plainto_tsquery`` call (identical to ALL),
- an empty/whitespace-only query yields ``None`` so the caller returns no candidates,
- the expression compiles as valid Postgres SQL.

The module imports without ``asyncpg`` (engine creation is deferred), so these run in the
default suite.
"""

from __future__ import annotations

from sqlalchemy.dialects import postgresql

from vfs.models import FullTextMatchMode
from vfs.stores.postgres_metadata import _fulltext_tsquery


def _compile(query: str, *, mode: FullTextMatchMode):
    """Build and compile the tsquery for ``query`` against the Postgres dialect."""
    expression = _fulltext_tsquery(query, match_mode=mode)
    assert expression is not None
    return expression.compile(dialect=postgresql.dialect())


def test_all_mode_single_plainto_tsquery() -> None:
    """ALL mode uses a single plainto_tsquery over the whole query as one bound value."""
    compiled = _compile("hello cloud", mode=FullTextMatchMode.ALL)

    assert str(compiled).count("plainto_tsquery('simple',") == 1
    assert list(compiled.params.values()) == ["hello cloud"]


def test_any_mode_or_combines_per_term() -> None:
    """ANY mode emits one plainto_tsquery per term, OR-combined with ||, one bound value per term."""
    compiled = _compile("hello cloud bucket", mode=FullTextMatchMode.ANY)

    assert str(compiled).count("plainto_tsquery('simple',") == 3
    assert str(compiled).count("||") == 2
    assert list(compiled.params.values()) == ["hello", "cloud", "bucket"]


def test_any_mode_single_term_reduces_to_one_call() -> None:
    """A single-term ANY query reduces to exactly one plainto_tsquery call, like ALL."""
    compiled = _compile("hello", mode=FullTextMatchMode.ANY)

    assert str(compiled).count("plainto_tsquery('simple',") == 1
    assert "||" not in str(compiled)
    assert list(compiled.params.values()) == ["hello"]


def test_empty_query_returns_none() -> None:
    """Empty or whitespace-only queries have no terms and yield None (caller short-circuits)."""
    assert _fulltext_tsquery("", match_mode=FullTextMatchMode.ANY) is None
    assert _fulltext_tsquery("   ", match_mode=FullTextMatchMode.ANY) is None
    assert _fulltext_tsquery("", match_mode=FullTextMatchMode.ALL) is None
    assert _fulltext_tsquery("\t\n ", match_mode=FullTextMatchMode.ALL) is None


def test_terms_are_bound_params_not_interpolated() -> None:
    """User terms never appear in the SQL text, only as bound values."""
    compiled = _compile("DROP TABLE", mode=FullTextMatchMode.ANY)

    assert "DROP" not in str(compiled)
    assert "TABLE" not in str(compiled)
    assert list(compiled.params.values()) == ["DROP", "TABLE"]
