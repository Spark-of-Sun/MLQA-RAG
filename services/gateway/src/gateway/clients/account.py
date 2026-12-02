"""`identity.account_api.AccountService` over HTTP (task 23.3, `SERVICE_TRANSPORT=http`).

Same method names as the in-process adapter (`gateway_inprocess.account.Account`), so `gateway.routes.account` does
not change. Over HTTP the open streams run on the answer host, whose `RevocationConsumer` receives identity's
`lmqa_revocation` NOTIFY (and, as fallback, its 10 s principal-version poll) and cuts them (R-23.6).
"""

from __future__ import annotations

from typing import Any

from gateway.clients.base import ServiceClient
from lmqa_models.principal import Principal


class AccountClient:
    def __init__(self, client: ServiceClient) -> None:
        self._c = client

    def authenticators(self, p: Principal) -> dict[str, Any]:
        return self._c.call("GET", "/internal/v1/account/authenticators", p)

    def me_extra(self, p: Principal) -> dict[str, Any]:
        return self._c.call("GET", "/internal/v1/account/me", p)

    def onboarding_status(self, p: Principal) -> dict[str, Any]:
        return self._c.call("GET", "/internal/v1/account/onboarding-status", p)

    def revoke_sessions(self, p: Principal) -> dict[str, Any]:
        return self._c.call("POST", "/internal/v1/account/sessions/revoke", p)
