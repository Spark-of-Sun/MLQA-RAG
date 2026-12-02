"""The in-process account adapter (task 23.3): `identity.account_api.AccountService` on the gateway's identity
connection, plus the immediate cut of this process's open streams on "sign out everywhere" (R-23.6).

Attached to `ProductionServices` as `account`; over HTTP the edge uses `gateway.clients.account.AccountClient`.
"""

from __future__ import annotations

from typing import Any

from identity.account_api import AccountService
from identity.auth0_mgmt import management_from_env
from lmqa_models.envfile import merged_env
from lmqa_models.principal import Principal


class Account:
    def __init__(self, prod: Any) -> None:
        self._prod = prod
        # The identity pool of ProductionServices (the same in-process composition).
        self._svc = AccountService(prod._conn, management_from_env(merged_env()))

    def authenticators(self, p: Principal) -> dict[str, Any]:
        return self._svc.authenticators(p)

    def me_extra(self, p: Principal) -> dict[str, Any]:
        return self._svc.me_extra(p)

    def onboarding_status(self, p: Principal) -> dict[str, Any]:
        return self._svc.onboarding_status(p)

    def revoke_sessions(self, p: Principal) -> dict[str, Any]:
        result = self._svc.revoke_sessions(p)
        # The NOTIFY reaches every replica's RevocationConsumer; this process drops its copy and cuts at once.
        result["streams_cut"] = self._prod.principals.revoke(p.user_id)
        return result
