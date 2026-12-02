"""Grants preview for the workspace admin's grants editor (task 23.6; §15.6; R-4.1, R-5.2, R-6.2, R-81.4).

`POST /v1/workspace/tenants/{user_id}/grants/preview` (not in §15) answers, for proposed grants, how many matter
documents the tenant could retrieve and their metadata, applying the access rules of R-4.1 in order:

1. the tenant's membership, the workspace and the organization must be `active` (`effective_now`; a pending tenant is
   previewed as if approved, so the approve dialog can show it);
2. a live wall on the matter denies every document of it, the tenant's own included;
3. the tenant's own `matter` documents are retrievable (`basis: owner`);
5. otherwise the proposed or existing unexpired grant must cover the document's tier (`basis: grant`).

Rule 4 and rule 7 are admin rules and rule 6 (emergency) is not a grant, so none of them adds a document here; rule 8
denies the rest. Private documents are never considered (no private document is listed or counted) and no chunk text
is read: the documents are read in the admin's own RLS transaction (`Database.scoped`), metadata columns only, so
the preview can only ever be a subset of what the admin may already see. An admin walled on a matter does not see
that matter's documents and the preview undercounts them rather than reveal them.

Membership, grants, walls and matters are control tables, read through the identity connection the composition root
passes in (`conn`), always bound to the admin's own workspace.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from typing import Any

from lmqa_db import Database
from lmqa_models.errors import BadRequest, NotFound
from lmqa_models.principal import Principal

ConnFactory = Callable[[], AbstractContextManager[Any]]
TitleOpener = Callable[[Any, dict[str, Any]], str | None]
MAX_LISTED = 200
MAX_PROPOSED = 200


def _uuid(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise NotFound("Not found") from None


class GrantsPreview:
    def __init__(self, db: Database, conn: ConnFactory, title_of: TitleOpener) -> None:
        self._db = db
        self._conn = conn
        self._title_of = title_of

    def preview(  # noqa: C901, PLR0912 - the rules of R-4.1 in order
        self,
        p: Principal,
        tenant_user_id: str,
        proposed: list[dict[str, Any]],
        *,
        include_existing: bool = True,
    ) -> dict[str, Any]:
        m = p.membership
        if m is None or m.role != "admin" or not m.active or not m.workspace_id:
            raise NotFound("Not found")
        org_id, ws = m.org_id, m.workspace_id
        tenant = _uuid(tenant_user_id)
        if len(proposed) > MAX_PROPOSED:
            raise BadRequest(f"At most {MAX_PROPOSED} proposed grants.")
        now = datetime.now(UTC)
        with self._conn() as conn:
            member = conn.execute(
                "select m.status, w.status as workspace_status, o.status as org_status from memberships m"
                " join workspaces w on w.id = m.workspace_id join organizations o on o.id = m.org_id"
                " where m.user_id = %s and m.workspace_id = %s and m.org_id = %s and m.role = 'tenant'"
                " and m.status in ('pending_approval', 'active')",
                [tenant, ws, org_id],
            ).fetchone()
            if member is None:
                raise NotFound("Not found")
            matters = {
                str(r["id"]): r["label"]
                for r in conn.execute(
                    "select id, label from matters where workspace_id = %s and org_id = %s and closed_at is null",
                    [ws, org_id],
                ).fetchall()
            }
            walled = {
                str(r["matter_id"])
                for r in conn.execute(
                    "select matter_id from matter_walls where user_id = %s and workspace_id = %s"
                    " and lifted_at is null and effective_from <= now()",
                    [tenant, ws],
                ).fetchall()
            }
            existing = (
                {
                    str(r["matter_id"]): int(r["max_tier"])
                    for r in conn.execute(
                        "select matter_id, max_tier from matter_grants where user_id = %s and workspace_id = %s"
                        " and (expires_at is null or expires_at > now())",
                        [tenant, ws],
                    ).fetchall()
                }
                if include_existing
                else {}
            )
        grants = {k: v for k, v in existing.items() if k in matters}
        for g in proposed:
            matter = _uuid(str(g.get("matter_id")))
            if matter not in matters:
                raise NotFound("Not found")
            tier, expires = g.get("max_tier"), g.get("expires_at")
            if tier is None or (isinstance(expires, datetime) and expires <= now):
                grants.pop(matter, None)
            else:
                grants[matter] = int(tier)
        with self._db.scoped(p.user_id) as scope:
            rows = scope.execute(
                "select d.id, d.org_id, d.workspace_id, d.matter_id, d.owner_id, d.tier, d.page_count,"
                " d.created_at, d.title_ct from documents d where d.workspace_id = %s and d.org_id = %s"
                " and d.visibility = 'matter' and d.status = 'ready'"
                " and (d.matter_id = any(%s::uuid[]) or d.owner_id = %s) order by d.created_at desc",
                [ws, org_id, list(grants), tenant],
            ).fetchall()
            documents: list[dict[str, Any]] = []
            per_matter: dict[str, int] = {}
            for r in rows:
                matter = str(r["matter_id"]) if r["matter_id"] else None
                if matter is None or matter not in matters or matter in walled:
                    continue  # rule 2 (walls) before rule 3 (owner)
                if str(r["owner_id"]) == tenant:
                    basis = "owner"
                elif matter in grants and grants[matter] >= int(r["tier"]):
                    basis = "grant"
                else:
                    continue  # rule 8
                per_matter[matter] = per_matter.get(matter, 0) + 1
                if len(documents) < MAX_LISTED:
                    documents.append(
                        {
                            "document_id": str(r["id"]),
                            "title": self._title_of(scope, dict(r)),
                            "matter_id": matter,
                            "matter_label": matters[matter],
                            "tier": int(r["tier"]),
                            "page_count": r["page_count"],
                            "created_at": r["created_at"].isoformat(),
                            "basis": basis,
                        }
                    )
        listed = sorted(set(grants) | walled & set(matters) | set(per_matter))
        return {
            "user_id": tenant,
            "count": sum(per_matter.values()),
            "truncated": sum(per_matter.values()) > len(documents),
            "effective_now": member["status"] == "active"
            and member["workspace_status"] == "active"
            and member["org_status"] == "active",
            "membership_status": member["status"],
            "matters": [
                {
                    "matter_id": mid,
                    "label": matters[mid],
                    "max_tier": grants.get(mid),
                    "walled": mid in walled,
                    "count": per_matter.get(mid, 0),
                }
                for mid in listed
                if mid in matters
            ],
            "documents": documents,
        }
