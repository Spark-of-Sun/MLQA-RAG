"""Citation tags `[chunk_N]` and request-local aliases `chunk_1..n` (design KD-8, §9.4, §11.5, V1; R-46, R-47.1).

This is the one place that formats and parses citation tags. Retrieval names ledger entries with `alias(n)`,
generation writes aliases into prompts, and the validator parses the model's output with `split_tags` and checks
V1 with `is_alias` / `is_tag`. Nothing else may build or match tag strings by hand.

Grammar: an alias is `chunk_` followed by a positive integer without leading zeros; a tag is that alias in square
brackets with nothing else inside. `[chunk_0]`, `[chunk_01]`, `[Chunk_1]`, `[chunk_1, chunk_2]`, `[ chunk_1 ]` and
the MVP form `[S1]` are not tags: `split_tags` reports them as malformed so V1 fails the sentence instead of the
text silently keeping a broken citation.

Pending Q-12: the design default (`chunk_N`) is used. If Q-12 settles on another spelling, only `ALIAS_PREFIX`
and the patterns below change.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

ALIAS_PREFIX = "chunk_"
_N = r"[1-9]\d*"
ALIAS_PATTERN = rf"chunk_{_N}"
TAG_PATTERN = rf"\[{ALIAS_PATTERN}\]"

_ALIAS = re.compile(rf"chunk_({_N})")
_TAG = re.compile(rf"\[({ALIAS_PATTERN})\]")
# Anything a model plausibly meant as a citation: a bracket or parenthesis that opens with "chunk" followed by a
# number or underscore (any case, any separator), or with the MVP "S<digits>" form. "[sic]", "(b)", "(Section 4)"
# and "[2020]" are ordinary text and are not matched.
TAG_LIKE_PATTERN = r"[\[(]\s*(?i:chunk(?=[\s_-]*\d|_)|s(?=\s*\d))[^\[\]()\n]{0,60}[\])]"
_TAG_LIKE = re.compile(TAG_LIKE_PATTERN)
_STRIP = re.compile(rf"\s*{TAG_LIKE_PATTERN}")


def alias(n: int) -> str:
    """The alias of the n-th ledger entry (1-based)."""
    if isinstance(n, bool) or not isinstance(n, int) or n < 1:  # pyright: ignore[reportUnnecessaryIsInstance]
        raise ValueError(f"alias index must be a positive integer, got {n!r}")
    return f"{ALIAS_PREFIX}{n}"


def is_alias(value: str) -> bool:
    return _ALIAS.fullmatch(value) is not None


def alias_index(value: str) -> int:
    """`chunk_7` -> 7. Raises ValueError for anything that is not an alias."""
    m = _ALIAS.fullmatch(value)
    if m is None:
        raise ValueError(f"not a citation alias: {value!r}")
    return int(m.group(1))


def is_tag(value: str) -> bool:
    """True only for exactly `[chunk_N]` (V1)."""
    return _TAG.fullmatch(value) is not None


def format_tag(value: str) -> str:
    if not is_alias(value):
        raise ValueError(f"not a citation alias: {value!r}")
    return f"[{value}]"


def format_tags(aliases: Iterable[str]) -> str:
    """`["chunk_2", "chunk_5"]` -> `[chunk_2][chunk_5]`."""
    return "".join(format_tag(a) for a in aliases)


def parse_tags(text: str) -> list[str]:
    """Aliases of the well-formed tags in `text`, in order, duplicates kept (inverse of `format_tags`)."""
    return _TAG.findall(text)


@dataclass(frozen=True)
class ParsedSentence:
    text: str  # the sentence with every tag and tag-like token removed, whitespace collapsed
    aliases: list[str]  # well-formed aliases, first occurrence order, no duplicates
    malformed: list[str]  # tag-like tokens that are not exactly `[chunk_N]`, as written


def split_tags(sentence: str) -> ParsedSentence:
    aliases: list[str] = []
    malformed: list[str] = []
    for m in _TAG_LIKE.finditer(sentence):
        token = m.group(0)
        if is_tag(token):
            aliases.append(token[1:-1])
        else:
            malformed.append(token)
    return ParsedSentence(
        strip_tags(sentence), list(dict.fromkeys(aliases)), list(dict.fromkeys(malformed))
    )


def strip_tags(text: str) -> str:
    """Remove tags and tag-like tokens (with the whitespace before them) and collapse whitespace."""
    return " ".join(_STRIP.sub("", text).split())
