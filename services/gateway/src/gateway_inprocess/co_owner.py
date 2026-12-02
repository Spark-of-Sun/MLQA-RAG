"""The in-process co-owner service (task 23.2): `identity.co_owner_api.CoOwnerService` on the identity pool of
`gateway_inprocess.production.ProductionServices`, with the `co_owner_set` effect registered on its governance
service. The routes are the edge's (`gateway.routes.co_owner`)."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any

from identity.co_owner_api import CoOwnerService, register_co_owner_effect
from identity.governance import GovernanceService
from identity.service import IdentityService
from lmqa_models.policy import Policy


def co_owner_service(
    identity: IdentityService,
    governance: GovernanceService,
    conn: Callable[[], AbstractContextManager[Any]],
    policy: Policy,
) -> CoOwnerService:
    register_co_owner_effect(governance)
    return CoOwnerService(conn, identity, governance, policy)
