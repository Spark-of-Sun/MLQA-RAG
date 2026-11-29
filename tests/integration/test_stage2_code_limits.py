"""Task 5.6: join-code attempt limits and the per-lookup-ID breaker in Valkey (R-16.7, Q-33 defaults).

Real Valkey. The limiter tests use the `test` ACL user under `lmqa-test:*`; the service test uses the identity ACL
user under `code:*` with a per-run prefix. Timed sequences pass `now_ms`, so no test sleeps.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
import valkey
from valkey.exceptions import ValkeyError

from identity.code_limits import CodeAttemptLimiter, LimiterUnavailable
from lmqa_models.infra import InfraConfigError
from lmqa_testing import infra as probes

pytestmark = [pytest.mark.stage2, pytest.mark.integration]

MIN = 60_000
T0 = 1_900_000_000_000


@pytest.fixture
def limiter() -> Iterator[CodeAttemptLimiter]:
    try:
        client = probes.valkey_client("test")
        client.ping()
    except (InfraConfigError, ValkeyError) as exc:  # pragma: no cover - no Valkey running
        pytest.skip(f"Valkey unavailable: {exc}")
    prefix = f"lmqa-test:code:{uuid.uuid4().hex[:8]}:"
    yield CodeAttemptLimiter(lambda: client, prefix=prefix)
    for key in client.scan_iter(f"{prefix}*"):
        client.delete(key)
    client.close()


def test_user_is_refused_after_five_failures_for_fifteen_minutes(
    limiter: CodeAttemptLimiter,
) -> None:
    for i in range(4):
        limiter.record_failure("u1", f"ip{i}", None, now_ms=T0 + i)
    assert limiter.refusal("u1", "ipX", None, now_ms=T0 + 10) is None
    limiter.record_failure("u1", "ip4", None, now_ms=T0 + 4)
    assert limiter.refusal("u1", "ipX", None, now_ms=T0 + 10) == "user"
    assert limiter.refusal("u2", "ipX", None, now_ms=T0 + 10) is None  # other users unaffected
    # The first failure has aged out of the 15-minute window.
    assert limiter.refusal("u1", "ipX", None, now_ms=T0 + 15 * MIN) is None


def test_ip_is_refused_after_twenty_failures_for_an_hour(limiter: CodeAttemptLimiter) -> None:
    for i in range(20):
        limiter.record_failure(f"user{i}", "ip-a", None, now_ms=T0 + i)
    assert limiter.refusal("fresh", "ip-a", None, now_ms=T0 + 59 * MIN) == "ip"
    assert limiter.refusal("fresh", "ip-b", None, now_ms=T0 + 59 * MIN) is None
    assert limiter.refusal("fresh", "ip-a", None, now_ms=T0 + 60 * MIN + 1) is None


def test_breaker_opens_per_lookup_id_and_closes_fifteen_minutes_later(
    limiter: CodeAttemptLimiter,
) -> None:
    opened = [
        limiter.record_failure(f"u{i}", f"ip{i}", "ABCDEFGH", now_ms=T0 + i * MIN)
        for i in range(10)
    ]
    assert opened == [False] * 9 + [True]
    opened_at = T0 + 9 * MIN
    assert limiter.refusal("new", "ip-new", "ABCDEFGH", now_ms=opened_at + 1) == "breaker"
    assert limiter.refusal("new", "ip-new", "ZZZZZZZZ", now_ms=opened_at + 1) is None
    assert limiter.refusal("new", "ip-new", None, now_ms=opened_at + 1) is None
    assert limiter.refusal("new", "ip-new", "ABCDEFGH", now_ms=opened_at + 15 * MIN) is None


def test_breaker_counts_only_failures_within_fifteen_minutes(limiter: CodeAttemptLimiter) -> None:
    for i in range(10):  # one failure every 2 minutes: never 10 inside one 15-minute window
        assert not limiter.record_failure(f"u{i}", f"ip{i}", "QRSTVWXY", now_ms=T0 + i * 2 * MIN)
    assert limiter.refusal("new", "ip-new", "QRSTVWXY", now_ms=T0 + 18 * MIN + 1) is None


def test_unreachable_valkey_fails_closed() -> None:
    def closed_port() -> valkey.Valkey:
        return valkey.Valkey(host="127.0.0.1", port=1, socket_connect_timeout=0.5)

    dead = CodeAttemptLimiter(closed_port, prefix="lmqa-test:code:dead:")
    with pytest.raises(LimiterUnavailable):
        dead.refusal("u", "ip", "ABCDEFGH")
    assert dead.record_failure("u", "ip", "ABCDEFGH") is False

    def unconfigured() -> valkey.Valkey:
        raise InfraConfigError("VALKEY_USER_IDENTITY is not set. Run: make setup")

    with pytest.raises(LimiterUnavailable):
        CodeAttemptLimiter(unconfigured).refusal("u", "ip", None)
