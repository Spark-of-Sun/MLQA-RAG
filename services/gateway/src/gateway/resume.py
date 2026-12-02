"""The SSE serializer and the `Last-Event-ID` resume buffer in Valkey (R-48.9, R-48.10, task 15.10).

* `sse(event, data, event_id)` is the one serializer for every event the gateway streams.
* `EventLog` numbers one request's events 1, 2, 3, ... (the `id:` line) and hands each released event to the buffer.
* `ResumeBuffer` keeps released events for `RESUME_TTL_SECONDS` (10 minutes, R-48.10) in a Valkey list keyed by
  workspace, user and `request_id`, each entry sealed under the workspace content key (purpose `stream.event`, bound
  to the request id and event id). A reconnect with `Last-Event-ID` replays only entries after that id, and only to
  the principal that asked: the key itself names the principal, so another principal finds nothing (404, identical
  to a missing or expired buffer).

What is buffered: `sentence` and `stripped` events, which are emitted only after their signed verdict verified and
their `segment.released` committed, plus the terminal `done` or `error`. `meta` and keep-alives are not buffered, and
no unverified text is ever written here. In both `SERVICE_TRANSPORT` modes the buffer is written and read by the
process that runs `SentenceStream` (the gateway in-process, the answers host over HTTP).

Writes never stop an answer: when Valkey is unreachable the stream goes on and only resuming is lost. Reads fail
closed (503).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import valkey
from valkey.exceptions import ValkeyError

from lmqa_db import Database
from lmqa_keys import Field, FieldCipher
from lmqa_models.errors import Unavailable
from lmqa_models.infra import InfraConfigError
from lmqa_models.principal import Principal

log = logging.getLogger("gateway.resume")
RESUME_TTL_SECONDS = 600  # R-48.10
PURPOSE = "stream.event"
_ERRORS = (ValkeyError, InfraConfigError, OSError)


def sse(event: str, data: dict[str, Any], event_id: int | None = None) -> bytes:
    """One SSE frame: `id:` (when given), `event:` and one compact JSON `data:` line, ended by a blank line."""
    lines = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event}")
    lines.append("data: " + json.dumps(data, separators=(",", ":"), default=str))
    return ("\n".join(lines) + "\n\n").encode()


class ResumeBuffer:
    def __init__(
        self,
        client_factory: Callable[[], valkey.Valkey],
        db: Database,
        keys: FieldCipher,
        *,
        ttl_s: int = RESUME_TTL_SECONDS,
        prefix: str = "sse:",
    ) -> None:
        self._factory = client_factory
        self._client: valkey.Valkey | None = None
        self._db = db
        self._keys = keys
        self.ttl_s = ttl_s
        self.prefix = prefix

    def _valkey(self) -> valkey.Valkey:
        if self._client is None:
            self._client = self._factory()
        return self._client

    def _key(self, p: Principal, request_id: str) -> str:
        m = p.membership
        assert m is not None and m.workspace_id
        return f"{self.prefix}{m.workspace_id}:{p.user_id}:{request_id}"

    @staticmethod
    def _field(p: Principal, request_id: str, event_id: int) -> Field:
        m = p.membership
        assert m is not None and m.workspace_id
        return Field.workspace(PURPOSE, m.org_id, m.workspace_id, f"{request_id}:{event_id}")

    def append(self, p: Principal, request_id: str, event_id: int, frame: bytes) -> None:
        """Seal and buffer one released frame; the TTL restarts with each entry. Failures are logged only."""
        try:
            with self._db.scoped(p.user_id) as scope:
                sealed = self._keys.seal(
                    scope, self._field(p, request_id, event_id), frame.decode()
                )
            assert sealed is not None
            key = self._key(p, request_id)
            pipe = self._valkey().pipeline(transaction=True)
            pipe.rpush(key, str(event_id).encode() + b":" + sealed)
            pipe.expire(key, self.ttl_s)
            pipe.execute()
        except Exception as exc:  # a lost resume entry must never stop a released answer
            log.warning("resume buffer write failed (%s)", type(exc).__name__)

    def replay(self, p: Principal, request_id: str, after: int) -> list[bytes] | None:
        """The buffered frames after event `after`, in order; None when this principal has no buffer for the
        request (missing, expired or someone else's)."""
        try:
            entries: list[bytes] = list(self._valkey().lrange(self._key(p, request_id), 0, -1))  # pyright: ignore[reportUnknownArgumentType]
        except _ERRORS as exc:
            log.warning("resume buffer read failed (%s)", type(exc).__name__)
            raise Unavailable("Resuming the answer is unavailable. Ask again.") from exc
        if not entries:
            return None
        frames: list[bytes] = []
        with self._db.scoped(p.user_id) as scope:
            for entry in entries:
                head, _, blob = entry.partition(b":")
                event_id = int(head)
                if event_id <= after:
                    continue
                text = self._keys.open(scope, self._field(p, request_id, event_id), blob)
                if text is not None:
                    frames.append(text.encode())
        return frames


@dataclass
class EventLog:
    """One request's events: every frame gets the next `id:`; released frames also go to the resume buffer."""

    buffer: ResumeBuffer | None = None
    principal: Principal | None = None
    request_id: str = ""
    last: int = 0
    terminal: bool = False

    def emit(self, event: str, data: dict[str, Any], *, buffered: bool = True) -> bytes:
        self.last += 1
        frame = sse(event, data, self.last)
        if event in {"done", "error"}:
            self.terminal = True
        if buffered and self.buffer is not None and self.principal is not None:
            self.buffer.append(self.principal, self.request_id, self.last, frame)
        return frame
