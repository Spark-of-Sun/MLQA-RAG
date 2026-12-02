"""Workspace admin lists (task 23.4; §15.4, §15.6, §15.7; R-6.9, R-7, R-8, R-72.1, R-74.1, R-75.2).

The service is `prod.lists`: `identity.lists_api.ScopeLists` in process (`gateway_inprocess.lists`), or
`gateway.clients.identity.ListsClient` with `SERVICE_TRANSPORT=http`. Every route is in contracts/authz-matrix.yaml
(block "Task 23.4"): walls, break-glass, matters and emergency access are gated by `matters_walls_tiers`; the admin
drawer is not gated. IDs are opaque UUIDs in the path; the workspace and organization always come from the caller.
"""

# No `from __future__ import annotations`: route signatures use the local alias `P`, which FastAPI must resolve.

import uuid
from typing import Any

from fastapi import FastAPI
from pydantic import BaseModel, Field

from gateway import frozen


class MatterPatch(BaseModel):
    label: str = Field(min_length=1, max_length=200)


def register_lists_routes(app: FastAPI, svc: Any, P: Any) -> None:
    prod: Any = svc.production

    # --- walls and break-glass (§15.6, 5.6, 5.8) -------------------------------------------------------------
    @app.get("/v1/workspace/walls")
    def walls_list(p: P) -> list[dict[str, Any]]:
        # The admin: the workspace's walls (not one on themselves). The Super Admin: opaque rows of open
        # `wall_lift` requests only (R-6.9).
        return prod.lists.list_walls(p)

    @app.get("/v1/workspace/break-glass")
    def break_glass_list(p: P) -> list[dict[str, Any]]:
        return prod.lists.list_break_glass(p)

    # --- matters (§15.6, 5.4) --------------------------------------------------------------------------------
    @app.get("/v1/workspace/matters/{matter_id}")
    def matter_get(p: P, matter_id: uuid.UUID) -> dict[str, Any]:
        return prod.lists.get_matter(p, str(matter_id))

    @app.patch("/v1/workspace/matters/{matter_id}")
    def matter_update(p: P, matter_id: uuid.UUID, body: MatterPatch) -> dict[str, Any]:
        return prod.lists.update_matter(p, str(matter_id), body.label)

    @app.delete("/v1/workspace/matters/{matter_id}")
    def matter_close(p: P, matter_id: uuid.UUID) -> dict[str, Any]:
        # Closing ends the matter's grants; walls, exceptions and documents stay (access only narrows).
        return prod.lists.close_matter(p, str(matter_id))

    # --- emergency access (§15.7, 5.7) -----------------------------------------------------------------------
    @app.get("/v1/access/emergency")
    def emergency_list(p: P) -> list[dict[str, Any]]:
        # A tenant: their own exceptions. The admin: the workspace's.
        return prod.lists.list_emergency(p)

    # --- admin drawer (§15.4) --------------------------------------------------------------------------------
    @app.get("/v1/org/admins/{membership_id}")
    def admin_detail(p: P, membership_id: uuid.UUID) -> dict[str, Any]:
        # Counts only, never tenant identities; usage counts follow the frozen `usage_counts` feature.
        return frozen.admin_rows([prod.lists.admin_detail(p, str(membership_id))])[0]
