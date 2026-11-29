# ruff: noqa: INP001 - pytest runs with --import-mode=importlib; tests/ needs no package marker
"""Unit tests for the shared `[chunk_N]` citation tag module (R-46, R-47.1, DEV-07)."""

from __future__ import annotations

import pytest

from lmqa_models import citations as c

pytestmark = [pytest.mark.unit, pytest.mark.stage6]


def test_alias_and_tag_round_trip() -> None:
    aliases = [c.alias(n) for n in (1, 2, 10, 123)]
    assert aliases == ["chunk_1", "chunk_2", "chunk_10", "chunk_123"]
    assert c.format_tags(aliases) == "[chunk_1][chunk_2][chunk_10][chunk_123]"
    assert c.parse_tags(c.format_tags(aliases)) == aliases
    assert [c.alias_index(a) for a in aliases] == [1, 2, 10, 123]


@pytest.mark.parametrize("n", [0, -1, True])
def test_alias_rejects_non_positive(n: int) -> None:
    with pytest.raises(ValueError, match="positive integer"):
        c.alias(n)


@pytest.mark.parametrize(
    "token",
    ["[chunk_1]", "[chunk_42]"],
)
def test_exact_tags(token: str) -> None:
    assert c.is_tag(token)


@pytest.mark.parametrize(
    "token",
    [
        "[chunk_0]",
        "[chunk_01]",
        "[Chunk_1]",
        "[CHUNK_1]",
        "[chunk 1]",
        "[chunk-1]",
        "[ chunk_1]",
        "[chunk_1 ]",
        "[chunk_1, chunk_2]",
        "(chunk_1)",
        "[S1]",
        "chunk_1",
        "[chunk_]",
        "[chunk_1a]",
    ],
)
def test_malformed_tags_are_not_tags_and_are_reported(token: str) -> None:
    assert not c.is_tag(token)
    if token.startswith(("[", "(")):
        parsed = c.split_tags(f"Notice is 30 days {token}.")
        assert parsed.aliases == []
        assert parsed.malformed == [token]
        assert parsed.text == "Notice is 30 days."


def test_alias_validation() -> None:
    assert c.is_alias("chunk_7")
    for bad in ("chunk_0", "chunk_07", "S7", "chunk7", "[chunk_7]", "chunk_7 "):
        assert not c.is_alias(bad)
        with pytest.raises(ValueError, match="not a citation alias"):
            c.alias_index(bad)
        with pytest.raises(ValueError, match="not a citation alias"):
            c.format_tag(bad)


def test_split_tags_dedups_and_keeps_ordinary_brackets() -> None:
    parsed = c.split_tags("See § 2.3(b) [sic] in [2020] [chunk_3][chunk_1] [chunk_3].")
    assert parsed.aliases == ["chunk_3", "chunk_1"]
    assert parsed.malformed == []
    assert parsed.text == "See § 2.3(b) [sic] in [2020]."
    assert (
        c.strip_tags("Paid within 30 days (Section 4) [chunk_2].")
        == "Paid within 30 days (Section 4)."
    )
