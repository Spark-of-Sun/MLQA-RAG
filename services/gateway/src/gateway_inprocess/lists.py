"""In-process workspace admin lists (task 23.4): `identity.lists_api.ScopeLists` on the production services' identity
connection, the same object the identity deployable serves over HTTP (`gateway.clients.identity.ListsClient`)."""

from __future__ import annotations

from typing import Any

from identity.lists_api import ScopeLists


def attach_lists(prod: Any) -> ScopeLists:
    """`prod` is `gateway_inprocess.production.ProductionServices`; its `_conn` runs as the identity service."""
    lists = ScopeLists(prod._conn)
    prod.lists = lists
    return lists
