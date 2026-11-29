"""Sentence-gated validation of a streamed draft (blueprint 4.4 rules 2 and 3, 11.6, G7.2, G7.6, G7.7).

The validator, not the gateway, owns segmentation, so the unit validated is exactly the unit released. The
generation stream is text with inline citation tags (`... within 30 days [chunk_2][chunk_5].`, grammar in
`lmqa_models.citations`); `SentenceSegmenter` cuts it
into sentences incrementally and is aware of legal and medical text: abbreviations (U.S.C., Inc., No., e.g., i.e.,
mg., approx.), decimals and amounts (1.5 mg, $1,250.00), section references (§ 2.3(b), Section 4.1), list numbers
and initials, so a period inside those never ends a sentence.

Each completed sentence is validated against the ledger (V1 to V8 from validator.judge_sentence, V6 by the pinned NLI
model and failing closed when it is not provisioned; V3 re-checked against current chunk hashes) and answered with
a **signed verdict** (R-48.5): an ES256 JWS by the validator's ephemeral key, whose certificate the trust root
(KMS, or the dev/CI PEM) issued to `citation_validator`, over (request_id, sentence SHA-256, outcome, checks) plus
the sequence number and the cited chunk hashes. The sentence text travels next to the token. The gateway releases
a sentence only after `check_verdict` verifies the certificate chain, the signature and every bound field for this
request, and only on the signed outcome; it cannot alter a verdict without breaking the signature (R-48.6, G7.6).
"""

from __future__ import annotations

import re
import secrets
import time
from collections.abc import Callable, Container, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, TypeGuard, cast

import jwt
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from citation_validator.nli import EntailmentJudge
from citation_validator.validator import Verdict, judge_sentence, sha256_text
from lmqa_auth.context import (
    ContextTokenError,
    Signer,
    SignerCertificate,
    TrustRoot,
    trust_root_from_env,
)
from lmqa_models import citations
from lmqa_models.rag import Source

_ABBREVIATIONS = frozenset(
    {
        "inc",
        "ltd",
        "llc",
        "co",
        "corp",
        "no",
        "nos",
        "art",
        "arts",
        "sec",
        "secs",
        "ch",
        "para",
        "paras",
        "cl",
        "cls",
        "fig",
        "figs",
        "vol",
        "vols",
        "ed",
        "eds",
        "approx",
        "est",
        "e.g",
        "i.e",
        "etc",
        "vs",
        "v",
        "cf",
        "al",
        "et",
        "u.s",
        "u.s.c",
        "c.f.r",
        "fed",
        "reg",
        "dr",
        "mr",
        "mrs",
        "ms",
        "prof",
        "st",
        "jr",
        "sr",
        "dept",
        "govt",
        "mg",
        "mcg",
        "kg",
        "ml",
        "dl",
        "min",
        "max",
        "hr",
        "hrs",
        "wk",
        "wks",
        "mo",
        "yr",
        "yrs",
        "pt",
        "pts",
        "dx",
        "tx",
        "rx",
        "hx",
        "sx",
        "b.i.d",
        "t.i.d",
        "q.i.d",
        "p.o",
        "i.v",
        "i.m",
        "s.c",
        "q.d",
        "prn",
    }
)
# A sentence ends at terminal punctuation, optionally followed by closing quotes and by citation tags (well-formed
# or not, so a malformed trailing tag stays with its sentence and fails V1 there).
_TERMINAL = re.compile(
    rf"[.!?](?:[\"')\]]*)(?:\s*(?:{citations.TAG_LIKE_PATTERN}))*(?=\s+[A-Z(\"'\[]|\s*$)"
)


def _is_abbreviation(text_before: str) -> bool:
    word = re.findall(r"([A-Za-z][A-Za-z.]*)$", text_before)
    if not word:
        return False
    w = word[0].lower().rstrip(".")
    if w in _ABBREVIATIONS:
        return True
    return len(w) == 1  # initials: "J. Smith", list letters "a."


def _is_number_period(text: str, i: int) -> bool:
    return (
        i + 1 < len(text)
        and text[i] == "."
        and text[i - 1 : i].isdigit()
        and text[i + 1 : i + 2].isdigit()
    )


class SentenceSegmenter:
    """Feed text deltas; get complete sentences (with their trailing tags) as soon as they end."""

    def __init__(self) -> None:
        self._buf = ""

    def feed(self, delta: str) -> list[str]:
        self._buf += delta
        out: list[str] = []
        start = 0
        for m in _TERMINAL.finditer(self._buf):
            end = m.end()
            dot = m.start()
            if self._buf[dot] == "." and (
                _is_abbreviation(self._buf[start:dot]) or _is_number_period(self._buf, dot)
            ):
                continue
            if end == len(self._buf):
                break  # the next delta may still extend this sentence (more tags, a closing quote)
            sentence = self._buf[start:end].strip()
            if sentence:
                out.append(sentence)
            start = end
        self._buf = self._buf[start:]
        return out

    def flush(self) -> list[str]:
        rest, self._buf = self._buf.strip(), ""
        return [rest] if rest else []


def split_tags(sentence: str) -> tuple[str, list[str], list[str]]:
    """(text without tags, well-formed aliases, malformed tag tokens) via the shared tag module."""
    parsed = citations.split_tags(sentence)
    return parsed.text, parsed.aliases, parsed.malformed


# --- signed verdicts (R-48.5, R-48.6) ----------------------------------------------------------------------------

VALIDATOR_IDENTITY = "citation_validator"
VERDICT_TYPE = "lmqa-verdict+jwt"
CHECK_CODES = ("V1", "V2", "V3", "V4", "V5", "V6", "V7", "V8")
OUTCOMES = frozenset({"pass", "fail", "refusal", "heading"})
_VERDICT_CLAIMS = ("rid", "seq", "sha256", "outcome", "checks", "cites", "iat", "jti")


class VerdictError(ContextTokenError):
    """A verdict that does not verify. Subclass of ContextTokenError, so callers that stop on token failures stop
    on verdict failures too (fail closed)."""


def outcome_of(*, ok: bool, refusal: bool, heading: bool) -> str:
    if not ok:
        return "fail"
    if refusal:
        return "refusal"
    return "heading" if heading else "pass"


def check_map(checks: list[dict[str, Any]]) -> dict[str, bool]:
    """The signed form of the check results: code -> passed (a code run twice passes only if both runs passed)."""
    out: dict[str, bool] = {}
    for c in checks:
        code = str(c["code"])
        out[code] = out.get(code, True) and bool(c["ok"])
    return {code: out[code] for code in CHECK_CODES if code in out}


@dataclass
class SignedVerdict:
    seq: int
    text: str
    sha256: str
    ok: bool
    refusal: bool
    citations: list[dict[str, Any]]
    checks: list[dict[str, Any]]
    token: str = ""
    heading: bool = False

    @property
    def outcome(self) -> str:
        return outcome_of(ok=self.ok, refusal=self.refusal, heading=self.heading)


@dataclass(frozen=True)
class VerifiedVerdict:
    """The fields the validator signed. Release decisions use these, never the unsigned carrier."""

    request_id: str
    seq: int
    sentence_sha256: str
    outcome: str
    checks: dict[str, bool]
    cites: list[tuple[str, str, str]]
    kid: str

    @property
    def releasable(self) -> bool:
        return self.outcome != "fail"


def verdict_signer(root: TrustRoot, *, clock: Callable[[], float] = time.time) -> Signer:
    """The validator's ephemeral ES256 key, certified by the trust root for the `citation_validator` identity."""
    return Signer(root, VALIDATOR_IDENTITY, clock=clock)


def verdict_signer_from_env(
    env: Mapping[str, str],
    *,
    kms_provider: str,
    kms_factory: Callable[[str], Any] | None = None,
    allow_ephemeral: bool = False,
) -> Signer:
    """KMS trust root, else `LMQA_TRUST_ROOT_PEM_FILE`, else a per-process root only with `allow_ephemeral`
    (same selection as context tokens, `lmqa_auth.trust_root_from_env`)."""
    root = trust_root_from_env(
        env, kms_provider=kms_provider, kms_factory=kms_factory, allow_ephemeral=allow_ephemeral
    )
    return verdict_signer(root)


def verdict_trust_roots(
    bundle: Iterable[tuple[str, bytes]],
) -> dict[str, ec.EllipticCurvePublicKey]:
    """Trust bundle `(root kid, public PEM)` pairs -> the `roots` mapping `verify_verdict` takes."""
    return {kid: _ec_key(pem) for kid, pem in bundle}


def _ec_key(pem: bytes) -> ec.EllipticCurvePublicKey:
    key = serialization.load_pem_public_key(pem)
    if not isinstance(key, ec.EllipticCurvePublicKey) or key.curve.name != "secp256r1":
        raise ValueError("not an EC P-256 public key")
    return key


def _cite_triples(cites: list[dict[str, Any]]) -> list[list[str]]:
    return [[str(c["alias"]), str(c["chunk_id"]), str(c["chunk_sha256"])] for c in cites]


def sign_verdict(
    signer: Signer, request_id: str, v: SignedVerdict, *, clock: Callable[[], float] = time.time
) -> str:
    """ES256 JWS by the certified ephemeral key over (request_id, sentence SHA-256, outcome, checks), plus the
    sequence number and the cited chunk hashes. The certificate travels in the header."""
    key, cert = signer.current()
    if cert.identity != VALIDATOR_IDENTITY:
        raise ValueError("verdicts are signed only with a citation_validator certificate")
    claims = {
        "rid": request_id,
        "seq": v.seq,
        "sha256": v.sha256,
        "outcome": v.outcome,
        "checks": check_map(v.checks),
        "cites": _cite_triples(v.citations),
        "iat": int(clock()),
        "jti": secrets.token_urlsafe(12),
    }
    return jwt.encode(
        claims,
        key,
        algorithm="ES256",
        headers={"kid": cert.kid, "typ": VERDICT_TYPE, "x5c_lmqa": cert.encode()},
    )


def _verdict_certificate(
    header: Mapping[str, Any],
    roots: Mapping[str, Any],
    now: int,
    revoked: Container[str],
) -> tuple[SignerCertificate, ec.EllipticCurvePublicKey]:
    if header.get("alg") != "ES256" or header.get("typ") != VERDICT_TYPE:
        raise VerdictError("verdict header")
    try:
        cert = SignerCertificate.decode(str(header["x5c_lmqa"]))
    except (
        KeyError,
        TypeError,
        ValueError,
    ) as exc:  # binascii.Error and JSONDecodeError are ValueErrors
        raise VerdictError("verdict certificate malformed") from exc
    if cert.kid != header.get("kid") or cert.kid in revoked:
        raise VerdictError("verdict certificate revoked or mismatched")
    root = roots.get(cert.root_kid)
    if not isinstance(root, ec.EllipticCurvePublicKey):
        raise VerdictError("verdict certificate from an unknown trust root")
    try:
        root.verify(cert.signature, cert.body(), ec.ECDSA(hashes.SHA256()))
        key = _ec_key(cert.public_pem)
    except (InvalidSignature, ValueError) as exc:
        raise VerdictError("verdict certificate signature") from exc
    if cert.identity != VALIDATOR_IDENTITY:
        raise VerdictError("verdict signer identity")
    if not cert.nbf <= now <= cert.exp:
        raise VerdictError("verdict certificate expired")
    return cert, key


def verify_verdict(  # noqa: PLR0913 - every argument is a bound field or the verification context
    token: str,
    *,
    request_id: str,
    text: str,
    roots: Mapping[str, Any],
    seq: int | None = None,
    now: float | None = None,
    revoked: Container[str] = frozenset(),
) -> VerifiedVerdict:
    """Gateway side (R-48.6): the verdict must be signed by a live certificate the trust root issued to
    `citation_validator`, for this request, this sequence number and exactly this text. Any failure raises
    VerdictError; the caller then releases nothing."""
    now_i = int(time.time() if now is None else now)
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as exc:
        raise VerdictError("verdict malformed") from exc
    cert, key = _verdict_certificate(header, roots, now_i, revoked)
    try:
        claims = jwt.decode(
            token,
            key,
            algorithms=["ES256"],
            options={"require": list(_VERDICT_CLAIMS), "verify_iat": False},
        )
    except jwt.PyJWTError as exc:
        raise VerdictError("verdict signature") from exc
    signed_seq, iat = claims["seq"], claims["iat"]
    if (
        claims["rid"] != request_id
        or not _is_int(signed_seq)
        or (seq is not None and signed_seq != seq)
    ):
        raise VerdictError("verdict for another request or sentence")
    if claims["sha256"] != sha256_text(text):
        raise VerdictError("verdict does not match the sentence")
    if not _is_int(iat) or not cert.nbf <= iat <= cert.exp:
        raise VerdictError("verdict signed outside the certificate window")
    outcome, checks, cites = _signed_fields(claims)
    if (outcome == "fail") == all(checks.values()):
        raise VerdictError("verdict outcome contradicts its checks")
    return VerifiedVerdict(
        request_id=request_id,
        seq=signed_seq,
        sentence_sha256=str(claims["sha256"]),
        outcome=outcome,
        checks=checks,
        cites=cites,
        kid=cert.kid,
    )


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _signed_fields(
    claims: Mapping[str, Any],
) -> tuple[str, dict[str, bool], list[tuple[str, str, str]]]:
    """Type-check the signed outcome, checks and citations; anything unexpected raises VerdictError."""
    outcome: object = claims["outcome"]
    raw_checks: object = claims["checks"]
    raw_cites: object = claims["cites"]
    if (
        not isinstance(outcome, str)
        or outcome not in OUTCOMES
        or not isinstance(raw_checks, dict)
        or not isinstance(raw_cites, list)
    ):
        raise VerdictError("verdict fields malformed")
    checks: dict[str, bool] = {}
    for code, passed in cast("dict[object, object]", raw_checks).items():
        if not isinstance(code, str) or code not in CHECK_CODES or not isinstance(passed, bool):
            raise VerdictError("verdict fields malformed")
        checks[code] = passed
    cites: list[tuple[str, str, str]] = []
    for triple in cast("list[object]", raw_cites):
        parts = cast("list[object]", triple) if isinstance(triple, list) else []
        if len(parts) != 3 or not all(isinstance(x, str) for x in parts):
            raise VerdictError("verdict fields malformed")
        alias, chunk_id, chunk_sha = cast("list[str]", parts)
        cites.append((alias, chunk_id, chunk_sha))
    return outcome, checks, cites


def check_verdict(  # noqa: PLR0913 - see verify_verdict
    verdict: SignedVerdict,
    *,
    request_id: str,
    roots: Mapping[str, Any],
    seq: int | None = None,
    now: float | None = None,
    revoked: Container[str] = frozenset(),
) -> VerifiedVerdict:
    """verify_verdict on the carrier's token and text, then require every unsigned field the gateway reads (hash,
    outcome, checks, citations) to equal the signed one."""
    signed = verify_verdict(
        verdict.token,
        request_id=request_id,
        text=verdict.text,
        roots=roots,
        seq=seq,
        now=now,
        revoked=revoked,
    )
    if (
        verdict.sha256 != signed.sentence_sha256
        or verdict.outcome != signed.outcome
        or check_map(verdict.checks) != signed.checks
        or [tuple(t) for t in _cite_triples(verdict.citations)] != signed.cites
    ):
        raise VerdictError("verdict carrier differs from the signed fields")
    return signed


@dataclass
class StreamValidator:
    """One per request. `nli` is the V6 judge (pinned NLI, or the gateway's flag-off LLM judge); None fails V6
    closed."""

    request_id: str
    ledger: dict[str, Source]
    current_hashes: Callable[[list[str]], dict[str, str]]  # chunk_id -> sha256 now, under RLS
    signer: Signer
    nli: EntailmentJudge | None = None
    seq: int = 0
    segmenter: SentenceSegmenter = field(default_factory=SentenceSegmenter)

    def feed(self, delta: str) -> Iterator[SignedVerdict]:
        for sentence in self.segmenter.feed(delta):
            yield self._judge(sentence)

    def finish(self) -> Iterator[SignedVerdict]:
        for sentence in self.segmenter.flush():
            yield self._judge(sentence)

    def _judge(self, raw: str) -> SignedVerdict:
        text, aliases, malformed = split_tags(raw)
        if text:
            v = judge_sentence(self.seq, text, [*aliases, *malformed], self.ledger, self.nli)
        else:
            v = Verdict(index=self.seq, text=text)
            v.fail("V1", "empty sentence")
        # V3 at validation time: every cited chunk must still hash to what retrieval recorded.
        cited = [self.ledger[a] for a in v.aliases if a in self.ledger]
        now = self.current_hashes([s.chunk_id for s in cited]) if cited else {}
        for s in cited:
            if now.get(s.chunk_id) != s.sha256:
                v.fail("V3", "a cited passage changed after retrieval")
                break
        self.seq += 1
        verdict = SignedVerdict(
            seq=self.seq,
            text=v.text,
            sha256=sha256_text(v.text),
            ok=v.ok,
            refusal=v.refusal,
            heading=v.heading,
            citations=[
                {
                    "alias": a,
                    "chunk_id": self.ledger[a].chunk_id,
                    "chunk_sha256": self.ledger[a].sha256,
                    "spans": v.spans.get(a, []),
                }
                for a in v.aliases
                if a in self.ledger
            ],
            checks=[c.as_dict() for c in v.checks],
        )
        verdict.token = sign_verdict(self.signer, self.request_id, verdict)
        return verdict
