"""Task 7.10: Gateway rate limits, hierarchical quotas, generation concurrency and idempotency keys in Valkey
(R-64.1, R-64.3, R-70.2; closes the Gateway part of DEV-27).

Real Valkey through the `test` ACL user under a per-run `lmqa-test:` prefix; skipped when Valkey is not running.
Timed sequences pass `now_ms`, so no test sleeps.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from typing import Annotated, Any

import httpx
import pytest
import pytest_asyncio
import valkey
from fastapi import Depends, FastAPI, HTTPException, Request
from valkey.exceptions import ValkeyError

from gateway.limits import (
    IdempotencyMiddleware,
    IdempotencyStore,
    IdempotentReplay,
    LimiterUnavailable,
    ValkeyLimits,
    replay_response,
    reserve,
)
from gateway.quotas import QuotaExceeded, Quotas
from lmqa_models.infra import InfraConfigError
from lmqa_testing import infra as probes

pytestmark = [pytest.mark.stage7, pytest.mark.integration]

T0 = 1_900_000_000_000
MIN = 60_000


@pytest.fixture
def client() -> Iterator[tuple[valkey.Valkey, str]]:
    try:
        c = probes.valkey_client("test")
        c.ping()
    except (InfraConfigError, ValkeyError, OSError) as exc:  # pragma: no cover - no Valkey running
        pytest.skip(f"Valkey unavailable: {exc}")
    prefix = f"lmqa-test:gw:{uuid.uuid4().hex[:8]}:"
    yield c, prefix
    for key in c.scan_iter(f"{prefix}*"):
        c.delete(key)
    c.close()


@pytest.fixture
def limits(client: tuple[valkey.Valkey, str]) -> ValkeyLimits:
    c, prefix = client
    return ValkeyLimits(lambda: c, prefix=prefix + "rl:")


@pytest.fixture
def store(client: tuple[valkey.Valkey, str]) -> IdempotencyStore:
    c, prefix = client
    return IdempotencyStore(lambda: c, prefix=prefix + "idem:")


class _QuotaRows:
    """The `quotas` table rows (`queries_per_minute`) as a connection factory: the only query Quotas runs."""

    def __init__(self, rows: dict[tuple[str, str], int]) -> None:
        self.rows = rows

    @contextmanager
    def __call__(self) -> Iterator[Any]:
        yield self

    def execute(self, _sql: str, params: list[str]) -> Any:
        value = self.rows.get((params[0], params[1]))
        return _One(None if value is None else {"queries_per_minute": value})


class _One:
    def __init__(self, row: dict[str, int] | None) -> None:
        self.row = row

    def fetchone(self) -> dict[str, int] | None:
        return self.row


# --- hierarchical admission -------------------------------------------------------------------------------------


def test_a_request_is_admitted_only_when_every_level_has_room(limits: ValkeyLimits) -> None:
    levels = [("t:a", 2), ("w:1", 3), ("o:1", 10)]
    assert [limits.admit(levels, now_ms=T0 + i) for i in range(3)] == [None, None, 0]
    # Another tenant of the same workspace fills the workspace; the refusal names the workspace level.
    assert limits.admit([("t:b", 5), ("w:1", 3), ("o:1", 10)], now_ms=T0 + 3) is None
    assert limits.admit([("t:b", 5), ("w:1", 3), ("o:1", 10)], now_ms=T0 + 4) == 1
    # The window slides: a minute after the first requests there is room again.
    assert limits.admit(levels, now_ms=T0 + MIN + 1) is None


def test_a_refused_request_is_counted_at_no_level(limits: ValkeyLimits) -> None:
    full_ws = [("t:a", 10), ("w:1", 1), ("o:1", 10)]
    assert limits.admit(full_ws, now_ms=T0) is None
    for i in range(5):
        assert limits.admit(full_ws, now_ms=T0 + 1 + i) == 1
    # Tenant `a` and the organization each hold exactly the one admitted request.
    assert limits.admit([("t:a", 2), ("w:2", 10), ("o:1", 2)], now_ms=T0 + 10) is None
    assert limits.admit([("t:a", 2), ("w:2", 10), ("o:1", 10)], now_ms=T0 + 11) == 0


def test_organization_limit_is_the_ceiling_for_workspace_and_tenant(limits: ValkeyLimits) -> None:
    rows = _QuotaRows({("organization", "o"): 3, ("workspace", "w"): 50, ("tenant", "u"): 40})
    quotas = Quotas(limits, rows, tenant_default=20)
    assert quotas.effective_limits(org_id="o", workspace_id="w", user_id="u") == {
        "tenant": 3,
        "workspace": 3,
        "organization": 3,
    }
    got = [
        quotas.admit_query(org_id="o", workspace_id="w", user_id="u", now_ms=T0 + i).scope
        for i in range(4)
    ]
    assert got == [None, None, None, "tenant"]


def test_tenant_default_comes_from_queries_per_minute(limits: ValkeyLimits) -> None:
    quotas = Quotas(limits, _QuotaRows({}), tenant_default=2)
    assert quotas.effective_limits(org_id="o", workspace_id="w", user_id="u")["tenant"] == 2
    for i in range(2):
        assert quotas.admit_query(org_id="o", workspace_id="w", user_id="u", now_ms=T0 + i).allowed
    refused = quotas.admit_query(org_id="o", workspace_id="w", user_id="u", now_ms=T0 + 2)
    assert (refused.allowed, refused.scope) == (False, "tenant")
    assert quotas.admit_query(org_id="o", workspace_id="w", user_id="v", now_ms=T0 + 3).allowed


# --- generation concurrency -------------------------------------------------------------------------------------


def test_generation_slots_are_capped_per_workspace_and_released(limits: ValkeyLimits) -> None:
    quotas = Quotas(limits, _QuotaRows({}), generation_cap=2)
    with quotas.generation_slot("w1"), quotas.generation_slot("w1"):
        with pytest.raises(QuotaExceeded) as exc, quotas.generation_slot("w1"):
            pass
        assert exc.value.scope == "workspace_generation"
        with quotas.generation_slot("w2"):  # other workspaces are unaffected
            pass
    with quotas.generation_slot("w1"):  # both leases came back
        pass


def test_a_stream_holds_its_lease_until_it_ends(limits: ValkeyLimits) -> None:
    quotas = Quotas(limits, _QuotaRows({}), generation_cap=1)
    events = quotas.hold_generation("w1", lambda: iter([b"a", b"b"]))
    with pytest.raises(QuotaExceeded):
        quotas.hold_generation("w1", lambda: iter([]))
    assert list(events) == [b"a", b"b"]
    assert list(quotas.hold_generation("w1", lambda: iter([b"c"]))) == [b"c"]


def test_an_unreleased_lease_expires(limits: ValkeyLimits) -> None:
    assert limits.acquire("gen:w:x", 1, 30.0, now_ms=T0) is not None
    assert limits.acquire("gen:w:x", 1, 30.0, now_ms=T0 + 29_000) is None
    assert limits.acquire("gen:w:x", 1, 30.0, now_ms=T0 + 30_001) is not None


# --- fail closed ------------------------------------------------------------------------------------------------


def _unreachable() -> valkey.Valkey:
    return valkey.Valkey(host="127.0.0.1", port=1, socket_connect_timeout=0.2, socket_timeout=0.2)


def _not_configured() -> valkey.Valkey:
    raise InfraConfigError("VALKEY_USER_GATEWAY is not set")


@pytest.mark.parametrize("factory", [_unreachable, _not_configured])
def test_limits_and_idempotency_fail_closed_without_valkey(factory: Any) -> None:
    with pytest.raises(LimiterUnavailable):
        ValkeyLimits(factory).admit([("t:a", 5)])
    with pytest.raises(LimiterUnavailable):
        ValkeyLimits(factory).acquire("gen:w:x", 1, 1.0)
    with pytest.raises(LimiterUnavailable):
        IdempotencyStore(factory).begin("user", "key-12345", "digest")


# --- idempotency store ------------------------------------------------------------------------------------------


def test_store_replays_a_completed_response_and_refuses_reuse(store: IdempotencyStore) -> None:
    assert store.begin("u1", "key-00001", "d1").outcome == "new"
    assert store.begin("u1", "key-00001", "d1").outcome == "pending"
    assert store.begin("u1", "key-00001", "d2").outcome == "conflict"
    store.complete(
        "u1", "key-00001", "d1", status=201, body=b'{"id":1}', content_type="application/json"
    )
    got = store.begin("u1", "key-00001", "d1")
    assert (got.outcome, got.status, got.body, got.content_type) == (
        "replay",
        201,
        b'{"id":1}',
        "application/json",
    )
    assert store.begin("u2", "key-00001", "d2").outcome == "new"  # scoped per principal


def test_store_release_lets_the_client_retry(store: IdempotencyStore) -> None:
    assert store.begin("u1", "key-00002", "d1").outcome == "new"
    store.release("u1", "key-00002", "d1")
    assert store.begin("u1", "key-00002", "d1").outcome == "new"


# --- the middleware and the route dependency --------------------------------------------------------------------


def _principal(request: Request) -> str:
    """Stands in for the Gateway guard: the authenticated user, or 401 before any idempotency step."""
    user = request.headers.get("x-user")
    if not user:
        raise HTTPException(401, "Unauthorized")
    return user


async def idempotency(request: Request, user: Annotated[str, Depends(_principal)]) -> None:
    await reserve(request.scope, request.body, request.app.state.store, user)


def _app(store: IdempotencyStore) -> tuple[FastAPI, list[str]]:
    effects: list[str] = []
    app = FastAPI()
    app.state.store = store

    @app.exception_handler(IdempotentReplay)
    async def _replay(_: Request, exc: IdempotentReplay) -> Any:
        return replay_response(exc.begun)

    @app.post("/things", status_code=201, dependencies=[Depends(idempotency)])
    def create(body: dict[str, Any]) -> dict[str, Any]:
        effects.append(str(body))
        return {"n": len(effects), **body}

    @app.delete("/things/{n}", status_code=204, dependencies=[Depends(idempotency)])
    def delete(n: int) -> None:
        effects.append(f"delete {n}")

    @app.post("/boom", dependencies=[Depends(idempotency)])
    def boom() -> None:
        effects.append("boom")
        raise HTTPException(503, "down")

    app.add_middleware(IdempotencyMiddleware, store=store)
    return app, effects


@pytest_asyncio.fixture
async def http(store: IdempotencyStore) -> AsyncIterator[tuple[httpx.AsyncClient, list[str]]]:
    app, effects = _app(store)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as c:
        yield c, effects


def _h(key: str | None, user: str = "u1") -> dict[str, str]:
    return {"x-user": user, **({"Idempotency-Key": key} if key else {})}


@pytest.mark.asyncio
async def test_same_key_and_body_has_one_effect_and_the_same_response(
    http: tuple[httpx.AsyncClient, list[str]],
) -> None:
    c, effects = http
    first = await c.post("/things", json={"a": 1}, headers=_h("key-aaaa1"))
    again = await c.post("/things", json={"a": 1}, headers=_h("key-aaaa1"))
    assert (first.status_code, again.status_code) == (201, 201)
    assert first.content == again.content
    assert again.headers["idempotent-replayed"] == "true"
    assert effects == ["{'a': 1}"]


@pytest.mark.asyncio
async def test_same_key_with_a_different_request_is_422(
    http: tuple[httpx.AsyncClient, list[str]],
) -> None:
    c, effects = http
    assert (await c.post("/things", json={"a": 1}, headers=_h("key-bbbb1"))).status_code == 201
    assert (await c.post("/things", json={"a": 2}, headers=_h("key-bbbb1"))).status_code == 422
    assert (await c.delete("/things/1", headers=_h("key-bbbb1"))).status_code == 422
    assert len(effects) == 1


@pytest.mark.asyncio
async def test_keys_are_scoped_per_principal_and_optional(
    http: tuple[httpx.AsyncClient, list[str]],
) -> None:
    c, effects = http
    mine = await c.post("/things", json={"a": 1}, headers=_h("key-cccc1", "u1"))
    theirs = await c.post("/things", json={"a": 1}, headers=_h("key-cccc1", "u2"))
    assert "idempotent-replayed" not in theirs.headers
    assert mine.json()["n"] != theirs.json()["n"]
    for _ in range(2):  # no key: every call runs
        await c.post("/things", json={"a": 1}, headers=_h(None))
    assert len(effects) == 4
    # An unauthenticated call never reaches the store.
    assert (
        await c.post("/things", json={"a": 1}, headers={"Idempotency-Key": "key-cccc1"})
    ).status_code == 401


@pytest.mark.asyncio
async def test_bodiless_delete_replays_its_204(http: tuple[httpx.AsyncClient, list[str]]) -> None:
    c, effects = http
    for _ in range(2):
        assert (await c.delete("/things/7", headers=_h("key-dddd1"))).status_code == 204
    assert effects == ["delete 7"]


@pytest.mark.asyncio
async def test_a_server_error_releases_the_key_and_a_bad_key_is_400(
    http: tuple[httpx.AsyncClient, list[str]],
) -> None:
    c, effects = http
    for _ in range(2):
        assert (await c.post("/boom", headers=_h("key-eeee1"))).status_code == 503
    assert effects == ["boom", "boom"]
    assert (await c.post("/things", json={}, headers=_h("short"))).status_code == 400
