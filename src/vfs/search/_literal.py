"""Mandatory-literal extraction shared by the native-text-search candidate prunes.

Both relational backends prune regex candidates the same way: pull the longest literal
substring that every match of the pattern must contain, hand it to an index that can find
it cheaply (SQLite FTS5 trigram, PostgreSQL ``pg_trgm``), then verify the survivors
line-by-line in process.  The extractor lives here so one definition of "mandatory"
governs both — a backend that pruned on a merely-optional literal would drop real matches.
"""

from __future__ import annotations

import re

#: Shortest literal worth pruning on; a trigram index cannot accelerate anything shorter.
MIN_LITERAL_LENGTH = 3

#: Escape letters that start a multi-character escape (hex, unicode, named, property,
#: quoted); digits (octal, backreference) are checked separately.
_MULTI_CHARACTER_ESCAPES = frozenset("xuUNpPQ")

#: A counted quantifier ``{m}``, ``{m,}``, ``{m,n}`` or ``{,n}``; group 1 is the minimum.
_COUNTED_QUANTIFIER = re.compile(r"\{(\d*)(?:,\d*)?\}")


def _end_of_character_class(pattern: str, *, start: int) -> int:
    """Return the index just past the character class that opens at ``pattern[start]``."""
    i = start + 1
    # A ']' immediately after '[' or '[^' is a literal (part of the class), not the closing
    # bracket — consume it so the scan loop doesn't stop early.
    if i < len(pattern) and pattern[i] == "^":
        i += 1
    if i < len(pattern) and pattern[i] == "]":
        i += 1
    while i < len(pattern) and pattern[i] != "]":
        # An escaped character (``\]`` included) is a class member, never the end.
        i += 2 if pattern[i] == "\\" else 1
    return i + 1 if i < len(pattern) else i


def mandatory_literal(pattern: str) -> str | None:
    r"""Return the longest literal substring (at least ``MIN_LITERAL_LENGTH`` characters) every match contains.

    Returns ``None`` — meaning "do not prune, scan the full candidate set" — when:

    - The pattern contains alternation ``|`` outside a character class, because a literal
      from one branch is not mandatory for every possible match (e.g. ``foo|barbaz``:
      documents matching ``foo`` would be pruned away).
    - The pattern contains ``?`` or ``*`` outside a character class, because an optional
      or zero-or-more quantifier means no extracted literal is guaranteed to be present in
      every matching document.  This also rules out inline flag groups such as ``(?i)``,
      whose case-insensitivity a case-sensitive index prune could not honor.
    - The pattern contains a counted quantifier whose minimum is zero (``{0}``, ``{0,n}``,
      ``{,n}``), for the same reason as ``?`` and ``*``.
    - The pattern contains an escape spelled with more than one character after the
      backslash (``\x61``, ``\141``, ``\pL``, ``\Q...\E``, a backreference): its pattern
      text is not the text it matches, and it is not decoded here.
    - No literal run of ``MIN_LITERAL_LENGTH`` characters or more exists (e.g. ``[0-9]+``).

    The invariant: the returned literal appears in every possible match of the pattern.
    Patterns made of literals and constructs that match at least once (``+``, ``{n}``,
    ``{n,m}`` with n >= 1), with no ``|`` outside a character class, are safe to prune.

    Character classes (``[...]``) are skipped in their entirety so characters inside the
    class are never mistaken for literals (e.g. ``0-9`` inside ``[0-9]+`` must not produce
    the spurious literal "0-9").
    """
    best: list[str] = []
    current: list[str] = []
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "\\" and i + 1 < len(pattern):
            nxt = pattern[i + 1]
            if nxt in r"\.^$*+?{}[]|()":
                # escaped metachar → treat as literal char
                current.append(nxt)
            elif nxt in _MULTI_CHARACTER_ESCAPES or nxt.isdigit():
                return None
            else:
                # shorthand like \d, \w — not a bare literal
                if len(current) > len(best):
                    best = current[:]
                current = []
            i += 2
        elif ch == "[":
            # Character class: skip the entire [...] block — its contents are not literals.
            if len(current) > len(best):
                best = current[:]
            current = []
            i = _end_of_character_class(pattern, start=i)
        elif ch in "|?*":
            # Alternation or optional quantifier: cannot guarantee any extracted literal
            # is mandatory for every possible match — fall back to full scan.
            return None
        elif ch == "{" and (quantifier := _COUNTED_QUANTIFIER.match(pattern, i)):
            if not quantifier.group(1).strip("0"):
                # ``{0}``, ``{0,n}``, ``{,n}``: the preceding atom is optional, like ``?``.
                return None
            # ``{m...}`` with m >= 1 keeps the run before it; its digits are not literals.
            if len(current) > len(best):
                best = current[:]
            current = []
            i = quantifier.end()
        elif ch in r"\.^$+{}()":
            if len(current) > len(best):
                best = current[:]
            current = []
            i += 1
        else:
            current.append(ch)
            i += 1
    if len(current) > len(best):
        best = current
    seq = "".join(best)
    return seq if len(seq) >= MIN_LITERAL_LENGTH else None
