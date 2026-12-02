"""In-process organization settings, workspaces and invites (task 23.1): `identity.org_api.OrgAdmin` on the MVP
`IdentityService`, the same object the identity deployable serves over HTTP (`gateway.clients.org.OrgClient`)."""

from __future__ import annotations

from typing import Any

from identity.org_api import OrgAdmin


def attach_org(prod: Any) -> OrgAdmin:
    """`prod` is `gateway_inprocess.production.ProductionServices`; `gateway.routes.org` reads `prod.org`."""
    org = OrgAdmin(prod.mvp.identity)
    prod.org = org
    return org
