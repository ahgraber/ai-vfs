"""The shared mandatory-literal extractor that drives both regex candidate prunes.

`NativeTextSearchCapability` requires the accelerated regex result set to equal the
brute-force one.  Pruning candidates on a literal is only sound when every string the
pattern can match contains that literal; a literal extracted from an optional or
alternated branch drops real matches, which the index can never recover.  These tests
pin that invariant for the one extractor SQLite and PostgreSQL now share.
"""

from __future__ import annotations

import re

from hypothesis import HealthCheck, assume, given, settings, strategies as st
import pytest

from vfs.search._literal import MIN_LITERAL_LENGTH, mandatory_literal
from vfs.search._regex import RegexCompileError, compile_line_regex


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        ("import collections", "import collections"),
        # `+` binds to the preceding `o` and requires at least one, so the whole run
        # "foo" is still mandatory; ties keep the first-seen run.
        ("foo+bar", "foo"),
        (r"def \w+ handler", " handler"),
        (r"version\.number", "version.number"),
        ("[0-9]+ apples", " apples"),
        ("abc{2,4}", "abc"),
        ("^settings", "settings"),
    ],
)
def test_extracts_longest_literal_run(pattern, expected):
    assert mandatory_literal(pattern) == expected


@pytest.mark.parametrize(
    "pattern",
    [
        "foo|barbaz",  # alternation: the literal holds for one branch only
        "colou?rful",  # optional char
        "prefix.*suffix",  # zero-or-more
        "(?i)cASEless",  # inline flag group — a case-sensitive prune cannot honor it
        "[0-9]+",  # no literal run at all
        "ab",  # shorter than the trigram floor
        "a.b.c",  # no run reaches the floor
        r"\pLabcd",  # RE2 property class: its letters are not literal text
        r"\Qabc\E",  # RE2 quoted literal: not decoded
    ],
)
def test_refuses_to_prune_when_no_literal_is_mandatory(pattern):
    assert mandatory_literal(pattern) is None


def test_character_class_contents_are_not_literals():
    """``0-9`` inside ``[0-9]`` must not be mistaken for a literal run."""
    assert mandatory_literal("[0-9]") is None
    assert mandatory_literal("[abc]defg") == "defg"


@pytest.mark.parametrize(
    ("pattern", "subject"),
    [
        ("import collections", "import collections\n"),
        ("foo+bar", "fooooobar"),
        (r"version\.number", "version.number here"),
        ("[0-9]+ apples", "12 apples"),
        ("abc{2,4}", "abccc"),
        ("^settings", "settings = {}"),
        (r"def \w+ handler", "def my handler"),
        ("[abc]defg", "bdefg"),
        # A quantifier whose minimum is zero makes its atom optional.
        ("abcd{0,3}", "abc"),
        ("abcd{0}", "abc"),
        ("abcd{,3}", "abc"),
        # Escapes that spell one character in several pattern characters are not literals.
        (r"\x61bcd", "abcd"),
        (r"\141bcd", "abcd"),
        # An escaped ``]`` inside a class does not close it.
        (r"[\]x]abc", "]abc"),
        # A counted quantifier's digits are not literal text.
        ("x{10,20}", "x" * 10),
    ],
)
def test_returned_literal_is_present_in_every_match(pattern, subject):
    """The soundness invariant: a pruned-on literal appears in anything the pattern matches.

    If this fails, the backend prune drops a row the brute-force baseline would return.
    """
    assert re.search(pattern, subject) is not None, "test corpus error: subject must match"

    literal = mandatory_literal(pattern)
    if literal is None:
        return
    assert len(literal) >= MIN_LITERAL_LENGTH
    assert literal in subject


# Weighted toward plain concatenation: a pattern containing any ``?``/``*``/``|`` has no
# mandatory literal, so the property only has work to do when those are the exception.
_QUANTIFIERS = st.one_of(
    st.just(""),
    st.sampled_from(["+", "{1}", "{2}", "{1,3}", "{2,}", "{0}", "{0,2}", "{,2}", "?", "*"]),
)
_ATOMS = st.one_of(
    st.sampled_from(["abc", "bcd", "cab", "a", "b", "c", "d"]),
    st.sampled_from([".", r"\d", r"\.", "[ab]", "[^a]", r"[\]a]", "[]a]", r"\x61", r"\141", "{", "}"]),
)
_PIECES = st.builds(lambda atom, quantifier: atom + quantifier, _ATOMS, _QUANTIFIERS)
_PATTERNS = st.recursive(
    st.lists(_PIECES, min_size=1, max_size=8).map("".join),
    lambda inner: st.one_of(
        st.builds(lambda body, quantifier: f"({body}){quantifier}", inner, _QUANTIFIERS),
        st.builds(lambda left, right: f"{left}|{right}", inner, inner),
        st.lists(inner, min_size=2, max_size=3).map("".join),
    ),
    max_leaves=12,
)


@settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.filter_too_much])
@given(pattern=_PATTERNS, data=st.data())
def test_every_line_the_regex_matches_contains_the_literal(pattern, data):
    """Soundness of the prune: a line RE2 matches always contains the extracted literal.

    Subjects come from the pattern itself, so they are lines the search would return; a
    literal missing from any of them is a real match the index prune would drop.
    """
    try:
        compiled = compile_line_regex(pattern)
        subject_strategy = st.from_regex(pattern)
    except (RegexCompileError, re.error):
        assume(False)
    literal = mandatory_literal(pattern)
    assume(literal is not None)
    subjects = [data.draw(subject_strategy) for _ in range(5)]

    matching_lines = [line for subject in subjects for line in subject.splitlines() if compiled.search(line)]

    assert all(literal in line for line in matching_lines), (literal, matching_lines)
