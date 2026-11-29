"""Task 11.3 unit check: the ledger takes request-local aliases only (R-31.3, R-46). No I/O."""

from __future__ import annotations

import pytest

from lmqa_models.rag import Source
from retrieval.service import RetrievalService

pytestmark = [pytest.mark.unit, pytest.mark.stage5]


def _source(alias: str) -> Source:
    return Source(
        chunk_id="c1",
        document_id="d1",
        document_title="t",
        section=None,
        page_start=1,
        page_end=1,
        text="x",
        sha256="0" * 64,
        token_count=1,
        score=0.5,
        alias=alias,
    )


@pytest.mark.parametrize(
    "aliases",
    [["S1"], ["chunk_0"], ["00000000-0000-4000-8000-000000000009"], ["chunk_1", "chunk_1"]],
)
def test_ledger_refuses_anything_but_request_local_aliases(aliases: list[str]) -> None:
    with pytest.raises(ValueError, match="request-local"):
        # The alias check runs before the scope is touched.
        RetrievalService._record_ledger(None, "q", [_source(a) for a in aliases])  # type: ignore[arg-type]  # pyright: ignore[reportPrivateUsage, reportArgumentType]
