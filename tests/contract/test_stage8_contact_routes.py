"""The contact-form routes are public but exist only with the website (public_site, G8.1).

No database: every request here is answered by the route guard or by body validation before a service is called.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import httpx
import pytest

from gateway.app import create_app
from lmqa_models.contracts import features
from lmqa_models.settings import load_settings

pytestmark = [pytest.mark.stage8, pytest.mark.contract]


@pytest.fixture
def site_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("APP_ENV", "local")
    monkeypatch.setenv("FEATURE_PUBLIC_SITE", "on")
    features.cache_clear()
    yield
    features.cache_clear()


@pytest.mark.asyncio
@pytest.mark.usefixtures("site_on")
async def test_contact_routes_need_no_sign_in_and_validate_the_body() -> None:
    app = create_app(load_settings(), resume_jobs=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gw"
    ) as client:
        bad = [
            {},
            {"email": "a@b.example", "product": "dental", "topic": "demo", "visitor_key": "a" * 64},
            {"email": "a@b.example", "product": "legal", "topic": "jobs", "visitor_key": "a" * 64},
            {
                "email": "a@b.example",
                "product": "legal",
                "topic": "demo",
                "visitor_key": "203.0.113.7",
            },
            {"email": "a" * 201, "product": "legal", "topic": "demo", "visitor_key": "a" * 64},
        ]
        for body in bad:
            resp = await client.post("/v1/contact-messages", json=body)
            assert resp.status_code == 422, body  # not 401: visitors are not signed in
        delivery = f"/v1/contact-messages/{uuid.uuid4()}/delivery"
        assert (await client.post(delivery, json={"send_error": "x" * 1001})).status_code == 422
        assert (
            await client.post("/v1/contact-messages/not-a-uuid/delivery", json={})
        ).status_code == 422
        # Everything else still needs a token.
        assert (await client.get("/v1/workspace/members")).status_code == 401
