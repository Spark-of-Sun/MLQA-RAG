"""Auth0 authenticates; PostgreSQL authorizes (blueprint 1.2). Internal trust: context tokens (9)."""

from lmqa_auth.context import (
    ContextClaims,
    ContextMinter,
    ContextTokenError,
    ContextTokenMinter,
    ContextVerifier,
    KmsTrustRoot,
    LocalTrustRoot,
    ReplayCache,
    ReplayStore,
    Signer,
    SignerCertificate,
    ValkeyReplayStore,
    generate_trust_root_pem,
    load_local_trust_root,
    sign_envelope,
    trust_root_from_env,
    verify_envelope,
)
from lmqa_auth.strength import AUTH_STRENGTHS, PHISHING_RESISTANT
from lmqa_auth.verifier import Claims, TokenVerifier, Unauthorized

__all__ = [
    "AUTH_STRENGTHS",
    "PHISHING_RESISTANT",
    "Claims",
    "ContextClaims",
    "ContextMinter",
    "ContextTokenError",
    "ContextTokenMinter",
    "ContextVerifier",
    "KmsTrustRoot",
    "LocalTrustRoot",
    "ReplayCache",
    "ReplayStore",
    "Signer",
    "SignerCertificate",
    "TokenVerifier",
    "Unauthorized",
    "ValkeyReplayStore",
    "generate_trust_root_pem",
    "load_local_trust_root",
    "sign_envelope",
    "trust_root_from_env",
    "verify_envelope",
]
