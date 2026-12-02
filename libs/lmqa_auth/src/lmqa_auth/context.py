"""Context tokens, signer certificates and signed job envelopes (blueprint 9.1 to 9.3, D29, G3.3, G3.5, G4.7).

Trust chain, without a KMS call per request:

    trust root (KMS asymmetric key, never exported)
      signs, about once per instance per hour -> SignerCertificate {kid, public JWK, issuer identity, nbf, exp}
        whose ephemeral ES256 private key signs, per call -> context token (JWT, one audience, 60 s, jti)

`TrustRoot` is a protocol with two real implementations: KMS (`lmqa_keys.AwsKmsProvider.sign`) in AWS
environments, and a locally generated P-256 key in dev/CI whose public half is the published trust bundle (the
same verification code runs in both). Verifiers hold the trust root's public key(s) and a deny list of revoked
certificate IDs (published on Valkey `revocation:signer`, applied within 2 s).
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import os
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import jwt
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from lmqa_auth.strength import normalize

ISSUER = "lmqa-gateway"
TOKEN_TTL = 60
CERT_TTL = 3600
CLOCK_SKEW = 5
SERVICES = (
    "identity",
    "ingestion",
    "retrieval",
    "generation",
    "citation_validator",
    "audit",
    "ops",
    "answers",  # the answer flow host (task 7.6, gateway_inprocess.answers)
)
_RESERVED = frozenset(
    {
        "iss",
        "aud",
        "sub",
        "org_id",
        "workspace_id",
        "role",
        "auth_strength",
        "scope_hash",
        "scope_version",
        "pv",
        "request_id",
        "jti",
        "iat",
        "nbf",
        "exp",
    }
)


_REQUIRED = _RESERVED - {"workspace_id", "nbf"}


class ContextTokenError(Exception):
    """Any verification failure. One message, so a caller learns nothing about which check failed."""

    def __init__(self, reason: str) -> None:
        super().__init__("invalid context token")
        self.reason = reason  # for logs and alerts only


class TrustRoot(Protocol):
    key_id: str

    def sign(self, message: bytes) -> bytes: ...  # DER ECDSA P-256 SHA-256
    def public_pem(self) -> bytes: ...


class LocalTrustRoot:
    """dev/CI trust root: a P-256 key held by the gateway process; its public PEM is the trust bundle."""

    def __init__(self, private_pem: bytes | None = None, key_id: str = "local-trust-root") -> None:
        key = (
            serialization.load_pem_private_key(private_pem, password=None)
            if private_pem
            else ec.generate_private_key(ec.SECP256R1())
        )
        if not isinstance(key, ec.EllipticCurvePrivateKey) or key.curve.name != "secp256r1":
            raise TypeError("trust root must be an EC P-256 key")
        self._key: ec.EllipticCurvePrivateKey = key
        self.key_id = key_id

    def sign(self, message: bytes) -> bytes:
        return self._key.sign(message, ec.ECDSA(hashes.SHA256()))

    def public_pem(self) -> bytes:
        return self._key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )


def _fingerprint(public_pem: bytes) -> str:
    der = _ec_public(public_pem).public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return "root-" + hashlib.sha256(der).hexdigest()[:16]


def load_local_trust_root(path: str | Path) -> LocalTrustRoot:
    """The dev/CI trust root from `LMQA_TRUST_ROOT_PEM_FILE`. Its key ID is the public key's fingerprint, so every
    process that loads the same file (or only its public half) agrees on the `root_kid` in signer certificates."""
    pem = Path(path).read_bytes()
    root = LocalTrustRoot(pem)
    root.key_id = _fingerprint(root.public_pem())
    return root


def generate_trust_root_pem(path: str | Path) -> str:
    """Write a new P-256 dev/CI trust root (PKCS#8 PEM, mode 0600) and return its key ID. Refuses to overwrite."""
    target = Path(path)
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(pem)
    return _fingerprint(
        key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )


def trust_root_from_env(
    env: Mapping[str, str],
    *,
    kms_provider: str,
    kms_factory: Callable[[str], Any] | None = None,
    allow_ephemeral: bool = False,
) -> TrustRoot:
    """Choose the trust root (9.1, G3.5).

    * `KMS_PROVIDER=aws` and `KMS_TRUST_ROOT_ID` set: the KMS asymmetric key. `kms_factory(region)` builds the
      provider (the caller passes `lmqa_keys.AwsKmsProvider`; `lmqa_auth` does not depend on `lmqa_keys`).
    * `LMQA_TRUST_ROOT_PEM_FILE` set: the dev/CI key in that file.
    * neither: a per-process key only when `allow_ephemeral` (single-process MVP); otherwise an error, because
      verifiers in other processes could never trust it.
    """
    if kms_provider == "aws" and env.get("KMS_TRUST_ROOT_ID"):
        if kms_factory is None:
            raise ValueError("KMS trust root needs a kms_factory (lmqa_keys.AwsKmsProvider)")
        provider = kms_factory(env.get("AWS_REGION", "us-east-1"))
        return KmsTrustRoot(provider, env["KMS_TRUST_ROOT_ID"])
    pem_file = env.get("LMQA_TRUST_ROOT_PEM_FILE", "").strip()
    if pem_file:
        return load_local_trust_root(pem_file)
    if allow_ephemeral:
        return LocalTrustRoot()
    raise ValueError(
        "no trust root: set KMS_TRUST_ROOT_ID (AWS) or LMQA_TRUST_ROOT_PEM_FILE (dev/CI)"
    )


class KmsTrustRoot:
    """Trust root in AWS KMS (ECC_NIST_P256, SIGN_VERIFY). One Sign call per signer certificate (G3.5)."""

    def __init__(self, provider: Any, key_ref: str) -> None:
        self._provider = provider
        self.key_id = key_ref
        self._public: bytes | None = None

    def sign(self, message: bytes) -> bytes:
        return self._provider.sign(self.key_id, message)

    def public_pem(self) -> bytes:
        if self._public is None:
            der = self._provider.public_key(self.key_id)
            key = serialization.load_der_public_key(der)
            if not isinstance(key, ec.EllipticCurvePublicKey) or key.curve.name != "secp256r1":
                raise TypeError("KMS trust root must be ECC_NIST_P256")
            self._public = key.public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
        return self._public


def _ec_public(pem: bytes) -> ec.EllipticCurvePublicKey:
    key = serialization.load_pem_public_key(pem)
    if not isinstance(key, ec.EllipticCurvePublicKey):
        raise ValueError("not an EC public key")
    return key


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


@dataclass(frozen=True)
class SignerCertificate:
    kid: str
    public_pem: bytes
    identity: str  # workload identity of the instance that holds the private key (gateway, citation_validator)
    nbf: int
    exp: int
    root_kid: str
    signature: bytes

    def body(self) -> bytes:
        return json.dumps(
            {
                "kid": self.kid,
                "pub": self.public_pem.decode(),
                "id": self.identity,
                "nbf": self.nbf,
                "exp": self.exp,
                "root": self.root_kid,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()

    def encode(self) -> str:
        return _b64(self.body()) + "." + _b64(self.signature)

    @classmethod
    def decode(cls, text: str) -> SignerCertificate:
        body_b64, _, sig_b64 = text.partition(".")
        data = json.loads(_unb64(body_b64))
        return cls(
            data["kid"],
            data["pub"].encode(),
            data["id"],
            int(data["nbf"]),
            int(data["exp"]),
            data["root"],
            _unb64(sig_b64),
        )


class Signer:
    """An instance's ephemeral ES256 key, re-certified by the trust root every `CERT_TTL` seconds."""

    def __init__(
        self,
        root: TrustRoot,
        identity: str,
        *,
        cert_ttl: int = CERT_TTL,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._root = root
        self._identity = identity
        self._ttl = cert_ttl
        self._clock = clock
        self._lock = threading.Lock()
        self._key: ec.EllipticCurvePrivateKey | None = None
        self._cert: SignerCertificate | None = None
        self.certifications = 0

    def current(self) -> tuple[ec.EllipticCurvePrivateKey, SignerCertificate]:
        now = int(self._clock())
        with self._lock:
            if self._cert is None or self._key is None or self._cert.exp - 120 <= now:
                key = ec.generate_private_key(ec.SECP256R1())
                pub = key.public_key().public_bytes(
                    serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
                )
                unsigned = SignerCertificate(
                    secrets.token_hex(8),
                    pub,
                    self._identity,
                    now - CLOCK_SKEW,
                    now + self._ttl,
                    self._root.key_id,
                    b"",
                )
                cert = dataclasses.replace(unsigned, signature=self._root.sign(unsigned.body()))
                self._key, self._cert = key, cert
                self.certifications += 1
            return self._key, self._cert


@dataclass(frozen=True)
class ContextClaims:
    sub: str
    org_id: str
    workspace_id: str | None
    role: str
    auth_strength: str
    scope_hash: str
    scope_version: int
    pv: int
    request_id: str
    aud: str
    jti: str
    iat: int
    exp: int
    extra: Mapping[str, Any] = field(default_factory=dict[str, Any])


class ContextMinter:
    def __init__(
        self, signer: Signer, *, ttl: int = TOKEN_TTL, clock: Callable[[], float] = time.time
    ) -> None:
        self._signer = signer
        self._ttl = ttl
        self._clock = clock

    def mint(  # noqa: PLR0913 - one linear flow; splitting it is a DEV-33 follow-up
        self,
        *,
        audience: str,
        sub: str,
        org_id: str,
        workspace_id: str | None,
        role: str,
        auth_strength: str,
        scope_hash: str,
        scope_version: int,
        pv: int,
        request_id: str,
        extra: Mapping[str, Any] | None = None,
    ) -> str:
        if audience not in SERVICES:
            raise ValueError(f"unknown audience {audience}")
        if extra and set(extra) & _RESERVED:
            raise ValueError("extra claims may not override standard claims")
        key, cert = self._signer.current()
        now = int(self._clock())
        claims = {
            "iss": ISSUER,
            "aud": audience,
            "sub": sub,
            "org_id": org_id,
            "workspace_id": workspace_id,
            "role": role,
            "auth_strength": auth_strength,
            "scope_hash": scope_hash,
            "scope_version": scope_version,
            "pv": pv,
            "request_id": request_id,
            "jti": secrets.token_urlsafe(16),
            "iat": now,
            "nbf": now - CLOCK_SKEW,
            "exp": now + self._ttl,
            **(extra or {}),
        }
        return jwt.encode(
            claims, key, algorithm="ES256", headers={"kid": cert.kid, "x5c_lmqa": cert.encode()}
        )


class ContextTokenMinter:
    """Mint a Context_Token from a `principal_v` row (R-28.1): `scope_hash`, `scope_version` and `pv`
    (`principal_version`) come from the view, never from the caller; `auth_strength` comes from the verified
    Auth0 token. One audience per token, 60 s lifetime, fresh `jti`."""

    def __init__(
        self, signer: Signer, *, ttl: int = TOKEN_TTL, clock: Callable[[], float] = time.time
    ) -> None:
        if not 0 < ttl <= TOKEN_TTL:
            raise ValueError(f"context token lifetime must be 1..{TOKEN_TTL} s")
        self._minter = ContextMinter(signer, ttl=ttl, clock=clock)

    def mint(
        self,
        principal: Mapping[str, Any],
        *,
        audience: str,
        auth_strength: str,
        request_id: str,
        extra: Mapping[str, Any] | None = None,
    ) -> str:
        if principal.get("membership_status") == "suspended":
            raise ValueError("suspended principal")
        workspace = principal.get("workspace_id")
        return self._minter.mint(
            audience=audience,
            sub=str(principal["user_id"]),
            org_id=str(principal["org_id"]),
            workspace_id=None if workspace is None else str(workspace),
            role=str(principal["role"]),
            auth_strength=normalize(auth_strength),
            scope_hash=str(principal["scope_hash"]),
            scope_version=int(principal["scope_version"]),
            pv=int(principal["principal_version"]),
            request_id=request_id,
            extra=extra,
        )


class ReplayStore(Protocol):
    def first_use(self, jti: str, exp: int, now: int) -> bool: ...


class _SetNx(Protocol):
    def set(self, name: str, value: str, *, nx: bool = ..., ex: int | None = ...) -> Any: ...


class ValkeyReplayStore:
    """Cross-replica `jti` reuse detection (R-28.3): `SET <prefix><aud>:<jti> 1 NX EX <ttl>`, kept until the
    token's expiry plus clock skew. Any Valkey error propagates, and the verifier then rejects (fails closed)."""

    def __init__(self, client: _SetNx, audience: str, *, prefix: str = "ctx:jti:") -> None:
        self._client = client
        self._prefix = f"{prefix}{audience}:"

    def first_use(self, jti: str, exp: int, now: int) -> bool:
        ttl = max(1, exp - now + CLOCK_SKEW)
        return bool(self._client.set(self._prefix + jti, "1", nx=True, ex=ttl))


class ReplayCache:
    """jti reuse detection for state-changing calls; entries live until the token's expiry. Single process; the
    services that need cross-replica replay protection back it with Valkey (`SETNX ctx:jti:<jti>`)."""

    def __init__(self, max_entries: int = 200_000) -> None:
        self._seen: OrderedDict[str, int] = OrderedDict()
        self._max = max_entries
        self._lock = threading.Lock()

    def first_use(self, jti: str, exp: int, now: int) -> bool:
        with self._lock:
            while self._seen and next(iter(self._seen.values())) < now:
                self._seen.popitem(last=False)
            if jti in self._seen:
                return False
            self._seen[jti] = exp
            while len(self._seen) > self._max:
                self._seen.popitem(last=False)
            return True


def _check_times(claims: Mapping[str, Any], now: int) -> None:
    """exp, nbf and lifetime against the verifier's clock (with `CLOCK_SKEW`)."""
    try:
        exp, iat = int(claims["exp"]), int(claims["iat"])
        nbf = int(claims.get("nbf", iat))
    except (TypeError, ValueError) as exc:
        raise ContextTokenError("time claims") from exc
    if now > exp + CLOCK_SKEW:
        raise ContextTokenError("ExpiredSignatureError")
    if now + CLOCK_SKEW < nbf:
        raise ContextTokenError("ImmatureSignatureError")
    if exp - iat > TOKEN_TTL + CLOCK_SKEW:
        raise ContextTokenError("lifetime")


class ContextVerifier:
    """Used by every internal service. Accepts only tokens for `audience`, from a certificate the trust root
    signed for the gateway identity, inside both validity windows, not on the deny list."""

    def __init__(  # noqa: PLR0913 - one linear flow; splitting it is a DEV-33 follow-up
        self,
        audience: str,
        trust_bundle: Iterable[tuple[str, bytes]],
        *,
        issuer_identity: str = "gateway",
        replay: ReplayStore | None = None,
        clock: Callable[[], float] = time.time,
        on_foreign_identity: Callable[[str], None] | None = None,
    ) -> None:
        self._aud = audience
        self._roots = {kid: _ec_public(pem) for kid, pem in trust_bundle}
        self._identity = issuer_identity
        self._replay = replay or ReplayCache()
        self._clock = clock
        self._denied: set[str] = set()
        self._alert = on_foreign_identity
        self._certs: dict[str, tuple[SignerCertificate, ec.EllipticCurvePublicKey]] = {}

    def deny(self, kid: str) -> None:
        self._denied.add(kid)
        self._certs.pop(kid, None)

    def _check_replay(self, jti: str, exp: int, now: int) -> None:
        try:
            first = self._replay.first_use(jti, exp, now)
        except Exception as exc:  # replay store down: fail closed
            raise ContextTokenError("replay store unavailable") from exc
        if not first:
            raise ContextTokenError("replay")

    def _certificate(self, header: Mapping[str, Any], now: int) -> ec.EllipticCurvePublicKey:
        kid = str(header.get("kid", ""))
        if kid in self._denied:
            raise ContextTokenError("certificate revoked")
        if kid in self._certs:
            cert, key = self._certs[kid]
        else:
            try:
                cert = SignerCertificate.decode(str(header.get("x5c_lmqa", "")))
            except (
                ValueError,
                KeyError,
                TypeError,
            ) as exc:  # binascii.Error and JSONDecodeError are ValueErrors
                raise ContextTokenError("certificate malformed") from exc
            root = self._roots.get(cert.root_kid)
            if root is None or cert.kid != kid:
                raise ContextTokenError("unknown trust root")
            try:
                root.verify(cert.signature, cert.body(), ec.ECDSA(hashes.SHA256()))
            except InvalidSignature as exc:
                raise ContextTokenError("certificate signature") from exc
            try:
                key = _ec_public(cert.public_pem)
            except ValueError as exc:
                raise ContextTokenError("certificate key") from exc
            self._certs[kid] = (cert, key)
        if cert.identity != self._identity:
            if self._alert:
                self._alert(cert.identity)
            raise ContextTokenError("certificate identity")
        if not cert.nbf <= now <= cert.exp:
            raise ContextTokenError("certificate expired")
        return key

    def verify(
        self, token: str, *, state_changing: bool = False, expected_pv: int | None = None
    ) -> ContextClaims:
        now = int(self._clock())
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise ContextTokenError("malformed") from exc
        if header.get("alg") != "ES256":
            raise ContextTokenError("algorithm")
        key = self._certificate(header, now)
        try:
            claims = jwt.decode(
                token,
                key,
                algorithms=["ES256"],
                audience=self._aud,
                issuer=ISSUER,
                leeway=CLOCK_SKEW,
                # Time claims are checked below against this verifier's clock, not PyJWT's wall clock.
                options={
                    "require": sorted(_REQUIRED),
                    "verify_exp": False,
                    "verify_iat": False,
                    "verify_nbf": False,
                },
            )
        except jwt.PyJWTError as exc:
            raise ContextTokenError(type(exc).__name__) from exc
        _check_times(claims, now)
        if state_changing:
            self._check_replay(str(claims["jti"]), int(claims["exp"]), now)
        if expected_pv is not None and int(claims["pv"]) != expected_pv:
            raise ContextTokenError("principal version")
        known = _RESERVED
        return ContextClaims(
            sub=str(claims["sub"]),
            org_id=str(claims["org_id"]),
            workspace_id=claims.get("workspace_id"),
            role=str(claims["role"]),
            auth_strength=str(claims["auth_strength"]),
            scope_hash=str(claims["scope_hash"]),
            scope_version=int(claims["scope_version"]),
            pv=int(claims["pv"]),
            request_id=str(claims["request_id"]),
            aud=str(claims["aud"]),
            jti=str(claims["jti"]),
            iat=int(claims["iat"]),
            exp=int(claims["exp"]),
            extra={k: v for k, v in claims.items() if k not in known},
        )


# --- signed job envelope (9.3) ---------------------------------------------------------------------------------


def sign_envelope(
    signer: Signer, payload: Mapping[str, Any], *, ttl: int = 24 * 3600
) -> dict[str, Any]:
    key, cert = signer.current()
    body = {**payload, "exp": int(time.time()) + ttl}
    data = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str).encode()
    return {
        "body": body,
        "kid": cert.kid,
        "cert": cert.encode(),
        "sig": _b64(key.sign(data, ec.ECDSA(hashes.SHA256()))),
    }


def verify_envelope(
    envelope: Mapping[str, Any],
    trust_bundle: Iterable[tuple[str, bytes]],
    *,
    identities: Iterable[str],
    now: float | None = None,
) -> dict[str, Any]:
    now_i = int(now or time.time())
    roots = {kid: _ec_public(pem) for kid, pem in trust_bundle}
    try:
        cert = SignerCertificate.decode(str(envelope["cert"]))
        roots[cert.root_kid].verify(cert.signature, cert.body(), ec.ECDSA(hashes.SHA256()))
        if cert.identity not in set(identities):
            raise ContextTokenError("envelope signer identity")
        body = dict(envelope["body"])
        data = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str).encode()
        _ec_public(cert.public_pem).verify(
            _unb64(str(envelope["sig"])), data, ec.ECDSA(hashes.SHA256())
        )
    except (KeyError, ValueError, InvalidSignature) as exc:
        raise ContextTokenError("envelope signature") from exc
    if int(body.get("exp", 0)) < now_i:
        raise ContextTokenError("envelope expired")
    # The certificate may have expired since signing (jobs wait in queues); the envelope's own expiry governs.
    return body


def request_digest(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode()).hexdigest()
