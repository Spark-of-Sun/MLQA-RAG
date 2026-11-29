"""Unit tests for the provisioning saga's retry rule (Q-31) and the R-12.1 request checks (task 5.2)."""

from __future__ import annotations

import re
import typing

import psycopg
import pytest

from gateway.app import CreateOrg
from identity import IdentityService
from identity.auth0_mgmt import Auth0Error, management_from_env
from identity.saga import (
    DATA_REGIONS,
    MAX_ATTEMPTS,
    OrganizationSaga,
    SagaError,
    auth0_org_name,
    backoff_seconds,
    is_permanent,
)
from lmqa_keys import KeyProviderError
from lmqa_models.errors import BadRequest
from lmqa_models.principal import Principal
from lmqa_models.settings import Settings

pytestmark = [pytest.mark.unit, pytest.mark.stage2]


@pytest.mark.parametrize(
    ("exc", "permanent"),
    [
        (Auth0Error("bad request", 400), True),
        (Auth0Error("forbidden", 403), True),
        (Auth0Error("rate limited", 429), False),
        (Auth0Error("timeout", 408), False),
        (Auth0Error("server", 503), False),
        (Auth0Error("transport", None), False),
        (KeyProviderError("provider down"), False),
        (psycopg.errors.UniqueViolation(), True),
        (psycopg.OperationalError(), False),
        (SagaError("invariant"), True),
    ],
)
def test_error_classes_decide_retry_or_compensate(exc: Exception, permanent: bool) -> None:
    assert is_permanent(exc) is permanent


def test_backoff_doubles_from_the_base_and_is_capped() -> None:
    assert [backoff_seconds(n, 30, 3600) for n in range(6)] == [30, 30, 60, 120, 240, 480]
    assert backoff_seconds(20, 30, 3600) == 3600
    assert MAX_ATTEMPTS == 5


def test_auth0_org_name_is_deterministic_and_valid() -> None:
    a = auth0_org_name("0190-saga", "Hale & Partners LLP")
    assert a == auth0_org_name("0190-saga", "Hale & Partners LLP")
    assert a != auth0_org_name("0190-other", "Hale & Partners LLP")
    assert re.fullmatch(r"[a-z0-9-]{1,50}", a)
    assert re.fullmatch(r"org-[0-9a-f]{12}", auth0_org_name("s", "!!!"))
    assert len(auth0_org_name("s", "x" * 200)) <= 50


def test_saga_needs_at_least_one_attempt() -> None:
    with pytest.raises(ValueError, match="max_attempts"):
        OrganizationSaga(lambda: None, None, None, max_attempts=0)  # type: ignore[arg-type,return-value]


def test_gateway_regions_match_the_saga_and_kind_is_accepted() -> None:
    hint = typing.get_type_hints(CreateOrg)["data_region"]
    assert typing.get_args(hint) == DATA_REGIONS
    body = CreateOrg.model_validate({"name": "Acme", "kind": "medical", "data_region": "eu-west-1"})
    assert body.deployment_type == "medical"
    with pytest.raises(ValueError, match="data_region"):
        CreateOrg.model_validate({"name": "Acme", "deployment_type": "legal"})


def test_auth0_client_only_with_the_flag_on() -> None:
    creds = {
        "AUTH0_DOMAIN": "tenant.example",
        "AUTH0_M2M_CLIENT_ID": "id",
        "AUTH0_M2M_CLIENT_SECRET": "not-a-secret",
    }
    assert management_from_env(creds) is None
    assert management_from_env({**creds, "AUTH0_ORGANIZATIONS": "off"}) is None
    assert management_from_env({"AUTH0_ORGANIZATIONS": "on"}) is None
    assert management_from_env({**creds, "AUTH0_ORGANIZATIONS": "on"}) is not None


@pytest.mark.parametrize("key", ["", "short", "x" * 129])
def test_create_organization_requires_an_idempotency_key(key: str) -> None:
    svc = IdentityService(Settings(), db=None, keys=object())  # type: ignore[arg-type]
    p = Principal("u1", "auth0|1", "a@x.test", "Ann", None)
    with pytest.raises(BadRequest, match="idempotency key"):
        svc.create_organization(p, "Acme", "legal", "us-east-1", key)
