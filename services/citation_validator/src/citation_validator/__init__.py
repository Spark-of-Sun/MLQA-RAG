"""Citation validator (blueprint 11.6). Deterministic; imports no LLM client, vector store or object store."""

from citation_validator.nli import EntailmentJudge, Judgement, NliJudge, pinned_judge
from citation_validator.validator import (
    Verdict,
    build_result,
    judge_sentence,
    recheck_integrity,
    validate,
)

__all__ = [
    "EntailmentJudge",
    "Judgement",
    "NliJudge",
    "Verdict",
    "build_result",
    "judge_sentence",
    "pinned_judge",
    "recheck_integrity",
    "validate",
]
