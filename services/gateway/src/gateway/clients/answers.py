"""HTTP clients for the answer-flow host (`gateway_inprocess.answers`, port 8008), `SERVICE_TRANSPORT=http` (7.6).

Same signatures as the in-process objects the gateway routes call (`QueryFlow`, `Conversations`, `SentenceStream`),
so a route does not know which transport it runs on. The principal travels only in the signed context token.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from gateway.clients.base import ServiceClient
from lmqa_models.errors import NotFound
from lmqa_models.principal import Principal

_NO_INFO: dict[str, Any] = {"llm_configured": False, "model": None, "reranker": None, "missing": []}


class QueriesClient:
    """`QueryFlow.ask` / `QueryFlow.get` over HTTP."""

    def __init__(self, client: ServiceClient) -> None:
        self._c = client

    def ask(
        self, p: Principal, question: str, conversation_id: str | None = None
    ) -> dict[str, Any]:
        result: dict[str, Any] = self._c.call(
            "POST",
            "/internal/v1/queries",
            p,
            json_body={"question": question, "conversation_id": conversation_id},
        )
        return result

    def get(self, p: Principal, query_id: str) -> dict[str, Any] | None:
        try:
            result: dict[str, Any] | None = self._c.call(
                "GET", f"/internal/v1/queries/{query_id}", p
            )
        except NotFound:
            return None
        return result


class ConversationsClient:
    """`Conversations` over HTTP."""

    def __init__(self, client: ServiceClient) -> None:
        self._c = client

    def list(self, p: Principal, limit: int = 50) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = self._c.call(
            "GET", "/internal/v1/conversations", p, params={"limit": limit}
        )
        return rows

    def get(self, p: Principal, conversation_id: str) -> dict[str, Any]:
        conv: dict[str, Any] = self._c.call(
            "GET", f"/internal/v1/conversations/{conversation_id}", p
        )
        return conv

    def rename(self, p: Principal, conversation_id: str, title: str) -> dict[str, Any]:
        conv: dict[str, Any] = self._c.call(
            "PATCH", f"/internal/v1/conversations/{conversation_id}", p, json_body={"title": title}
        )
        return conv

    def delete(self, p: Principal, conversation_id: str) -> None:
        self._c.call("DELETE", f"/internal/v1/conversations/{conversation_id}", p)


class StreamClient:
    """`SentenceStream` over HTTP. `admit` returns the question itself as the opaque admitted value; the host
    admits it again before its stream starts, so a refusal there is still an HTTP status."""

    def __init__(self, client: ServiceClient) -> None:
        self._c = client

    def admit(self, p: Principal, question: str) -> str:
        self._c.call("POST", "/internal/v1/queries/admit", p, json_body={"question": question})
        return question

    def run(self, p: Principal, admitted: str, request_id: str | None = None) -> Iterator[bytes]:
        # The request id travels in the context token and X-Request-Id (from gateway.request_id); `request_id` is
        # accepted for signature parity with SentenceStream.run.
        del request_id
        return self._c.stream(
            "POST", "/internal/v1/queries/stream", p, json_body={"question": admitted}
        )

    def resume(self, p: Principal, query_id: str, after: int) -> Iterator[bytes]:
        return self._c.stream(
            "GET", f"/internal/v1/queries/{query_id}/events?after={int(after)}", p
        )


class AnswersInfo:
    """The host's non-secret names (answer model, reranker) for the gateway's `/v1/health`."""

    def __init__(self, client: ServiceClient) -> None:
        self._c = client

    def info(self) -> dict[str, Any]:
        data = self._c.public("/v1/info")
        if not isinstance(data, dict):
            return dict(_NO_INFO)
        return {**_NO_INFO, **data}
