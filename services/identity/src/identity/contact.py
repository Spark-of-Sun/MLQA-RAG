"""Messages from the website's contact form (onekami.site/contact, `public_site` feature).

The website (a Cloudflare Worker) validates the form, sends both emails itself and calls the two gateway routes:

    create(...)           store the visitor's email address and the two options; returns the message id
    record_delivery(...)  store what happened to the two emails (Resend ids or the failure), once per message

Only the email address and the options are stored, the address sealed with the platform contact key. The visitor's
name, organization and message never reach this service. Limits are in memory (single host, like the join-code
limits): 5 messages an hour per visitor and 3 a day per email address, so the form cannot be used to flood an
inbox with acknowledgements. The visitor key is a hash the website computes; no IP address reaches the database.
"""

from __future__ import annotations

import re
import uuid
from typing import Any

from identity.ratelimit import SlidingWindow
from lmqa_db import Claims, Database
from lmqa_keys import Field, FieldCipher, normalize_email
from lmqa_models.errors import BadRequest, Conflict, NotFound, TooManyRequests

PRODUCTS = frozenset({"legal", "medical", "both", "not_sure"})
TOPICS = frozenset({"demo", "pilot", "pricing", "support", "security"})
# Shape only (one @, a dot in the domain, no spaces or control characters); deliverability is Resend's concern.
EMAIL = re.compile(
    r"^[^@\s\x00-\x1f\x7f]{1,64}@[^@\s\x00-\x1f\x7f]{1,190}\.[^@\s\x00-\x1f\x7f.]{2,63}$"
)
VISITOR_KEY = re.compile(r"^[0-9a-f]{64}$")
MAX_EMAIL = 200
MAX_ID = 100
MAX_ERROR = 1000
ACTOR = Claims(actor="identity:contact")


class ContactMessages:
    def __init__(
        self,
        db: Database,
        keys: FieldCipher,
        *,
        per_visitor: SlidingWindow | None = None,
        per_email: SlidingWindow | None = None,
    ) -> None:
        self._db = db
        self._keys = keys
        self._per_visitor = per_visitor or SlidingWindow(5, 60 * 60)
        self._per_email = per_email or SlidingWindow(3, 24 * 60 * 60)

    def create(self, email: str, product: str, topic: str, visitor_key: str) -> dict[str, Any]:
        address = email.strip()
        if len(address) > MAX_EMAIL or not EMAIL.match(address):
            raise BadRequest("Enter a valid email address.")
        if product not in PRODUCTS or topic not in TOPICS:
            raise BadRequest("Choose a product and a topic from the list.")
        if not VISITOR_KEY.match(visitor_key):
            raise BadRequest("Invalid visitor key.")
        # Both windows record the attempt, so retrying while blocked does not reopen the limit sooner.
        over_visitor = self._per_visitor.hit(visitor_key)
        over_email = self._per_email.hit(normalize_email(address))
        if over_visitor or over_email:
            raise TooManyRequests("Too many messages. Please try again later.")
        message_id = uuid.uuid4()
        with self._db.as_service("identity", ACTOR) as conn:
            sealed = self._keys.seal(
                conn, Field.contact("contact_message.email", message_id), address
            )
            row = conn.execute(
                "insert into contact_messages (id, email_ct, email_blind_index, product, topic)"
                " values (%s, %s, %s, %s, %s) returning created_at",
                [message_id, sealed, self._keys.blind_index(conn, address), product, topic],
            ).fetchone()
        assert row is not None
        return {"id": str(message_id), "created_at": row["created_at"].isoformat()}

    def record_delivery(
        self,
        message_id: str,
        founder_email_id: str | None,
        autoreply_email_id: str | None,
        send_error: str | None,
    ) -> None:
        for value, limit in (
            (founder_email_id, MAX_ID),
            (autoreply_email_id, MAX_ID),
            (send_error, MAX_ERROR),
        ):
            if value is not None and len(value) > limit:
                raise BadRequest("Delivery report too long.")
        with self._db.as_service("identity", ACTOR) as conn:
            row = conn.execute(
                "update contact_messages set"
                " founder_email_id = %(founder)s,"
                " founder_notified_at = case when %(founder)s::text is null then null else now() end,"
                " autoreply_email_id = %(autoreply)s,"
                " autoreply_sent_at = case when %(autoreply)s::text is null then null else now() end,"
                " send_error = %(error)s,"
                " delivery_recorded_at = now()"
                " where id = %(id)s and delivery_recorded_at is null returning id",
                {
                    "founder": founder_email_id,
                    "autoreply": autoreply_email_id,
                    "error": send_error,
                    "id": message_id,
                },
            ).fetchone()
            if row is None:
                exists = conn.execute(
                    "select 1 from contact_messages where id = %s", [message_id]
                ).fetchone()
                if exists is None:
                    raise NotFound("No such message.")
                raise Conflict("Delivery already recorded.")
