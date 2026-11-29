"""`jti` replay store against the real Valkey (R-28.3). Uses the `test` ACL user and its `lmqa-test:` key space,
so it does not depend on the per-service `~ctx:jti:*` patterns being loaded; skips when Valkey is unreachable."""

from __future__ import annotations

import secrets

import pytest

from lmqa_auth.context import ValkeyReplayStore

pytestmark = [pytest.mark.integration, pytest.mark.stage3]


def test_jti_is_accepted_once_and_expires_with_the_token() -> None:
    probes = pytest.importorskip("lmqa_testing.infra")
    try:
        client = probes.valkey_client("test")
        client.ping()
    except Exception as exc:  # any connection or ACL failure means the store is not available here
        pytest.skip(f"valkey not available for the test user: {type(exc).__name__}")
    prefix = f"lmqa-test:ctx:jti:{secrets.token_hex(4)}:"
    store = ValkeyReplayStore(client, "retrieval", prefix=prefix)
    jti = secrets.token_urlsafe(16)
    try:
        assert store.first_use(jti, exp=1060, now=1000)
        assert not store.first_use(jti, exp=1060, now=1001)
        ttl = client.ttl(f"{prefix}retrieval:{jti}")
        assert 0 < ttl <= 65
    finally:
        client.delete(f"{prefix}retrieval:{jti}")
        client.close()
