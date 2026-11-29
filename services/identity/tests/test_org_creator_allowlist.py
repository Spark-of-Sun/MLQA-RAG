"""Unit tests for the organization-creator allow-list (ORG_CREATOR_EMAILS)."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from identity import IdentityService
from lmqa_auth import TokenVerifier
from lmqa_models.errors import Forbidden
from lmqa_models.principal import Principal
from lmqa_models.settings import Settings

pytestmark = [pytest.mark.unit, pytest.mark.stage1]


def service(*emails: str) -> IdentityService:
    return IdentityService(Settings(org_creator_emails=emails), db=None, keys=object())  # type: ignore[arg-type]


def person(email: str | None) -> Principal:
    return Principal("u1", "auth0|1", email, "Ann", None)


def test_empty_list_lets_anyone_create() -> None:
    assert service().may_create_organization(None)
    assert service().me(person("x@example.com"))["can_create_organization"] is True


def test_listed_email_matches_case_insensitively() -> None:
    svc = service("owner@gmail.com")
    assert svc.may_create_organization(" Owner@Gmail.com ")
    assert not svc.may_create_organization("other@gmail.com")
    assert not svc.may_create_organization(None)
    assert svc.me(person("other@gmail.com"))["can_create_organization"] is False


def test_unlisted_email_is_refused_before_any_database_work() -> None:
    with pytest.raises(Forbidden, match="approved accounts"):
        service("owner@gmail.com").create_organization(
            person("x@gmail.com"), "Acme", "legal", "x@gmail.com"
        )


def test_listed_but_unverified_email_is_told_to_verify() -> None:
    with pytest.raises(Forbidden, match="Verify your email"):
        service("owner@gmail.com").create_organization(
            person("owner@gmail.com"), "Acme", "legal", None
        )


@pytest.mark.parametrize(
    ("verified", "expected"), [(True, "a@gmail.com"), (False, None), (None, None)]
)
def test_verified_email_needs_auth0_email_verified(
    monkeypatch: pytest.MonkeyPatch, verified: bool | None, expected: str | None
) -> None:
    def fake_get(*_: Any, **__: Any) -> httpx.Response:
        body: dict[str, Any] = {"email": "a@gmail.com"}
        if verified is not None:
            body["email_verified"] = verified
        return httpx.Response(200, json=body)

    monkeypatch.setattr(httpx, "get", fake_get)
    verifier = TokenVerifier(Settings(auth0_domain="tenant.example"))
    assert verifier.verified_email("token") == expected
