"""Contact-form messages (identity.contact, gateway /v1/contact-messages; public_site, G8.1).

Real PostgreSQL, a scratch database migrated to head and dropped afterwards. The key provider is an in-process AES-GCM
stand-in, so the test needs no OpenBao and creates no provider keys. Checked here: only the address and the two
options are stored (the address sealed, bound to the message id), the limits per visitor and per address, the
one-time delivery report, and what svc_identity and the other roles may do with the table.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import Iterator, Mapping
from typing import Any

import psycopg
import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from psycopg.rows import dict_row

from identity.contact import ContactMessages
from identity.ratelimit import SlidingWindow
from lmqa_db import Claims, Database, connect_role
from lmqa_db.migrate import drop_database, migrate
from lmqa_keys import DecryptionError, Field, FieldCipher, KeyRing
from lmqa_keys.providers import DataKey, KeyState
from lmqa_models.errors import BadRequest, Conflict, NotFound, TooManyRequests
from lmqa_models.settings import Settings, load_settings

pytestmark = [pytest.mark.stage2, pytest.mark.integration]


class LocalProvider:
    """Wraps data keys with one random AES-GCM key held in memory; enough for the key ring's platform keys."""

    name = "openbao"

    def __init__(self) -> None:
        self._aead = AESGCM(AESGCM.generate_key(bit_length=256))

    @staticmethod
    def _aad(context: Mapping[str, str]) -> bytes:
        return repr(sorted(context.items())).encode()

    def create_key(
        self, *, alias: str, tags: Mapping[str, str], drill: bool = False, policy: str | None = None
    ) -> str:
        del tags, drill, policy
        return alias

    def wrap(self, key_ref: str, plaintext: bytes, context: Mapping[str, str]) -> bytes:
        del key_ref
        nonce = secrets.token_bytes(12)
        return nonce + self._aead.encrypt(nonce, plaintext, self._aad(context))

    def unwrap(self, key_ref: str, wrapped: bytes, context: Mapping[str, str]) -> bytes:
        del key_ref
        return self._aead.decrypt(wrapped[:12], wrapped[12:], self._aad(context))

    def generate_data_key(self, key_ref: str, context: Mapping[str, str]) -> DataKey:
        raise NotImplementedError

    def state(self, key_ref: str) -> KeyState:
        del key_ref
        return KeyState.ENABLED

    def disable(self, key_ref: str) -> None: ...
    def enable(self, key_ref: str) -> None: ...
    def schedule_deletion(self, key_ref: str, *, window_days: int) -> None: ...
    def cancel_deletion(self, key_ref: str) -> None: ...


@pytest.fixture(scope="module")
def settings() -> Settings:
    return load_settings()


@pytest.fixture(scope="module")
def database(settings: Settings) -> Iterator[str]:
    name = f"lmqa_scratch_contact_{os.getpid()}"
    try:
        migrate(settings, name)
    except psycopg.OperationalError as exc:  # pragma: no cover - no Postgres running
        pytest.skip(f"PostgreSQL unavailable: {exc}")
    yield name
    drop_database(settings, name)


@pytest.fixture(scope="module")
def db(settings: Settings, database: str) -> Iterator[Database]:
    facade = Database(settings, database=database)
    facade.open()
    yield facade
    facade.close()


@pytest.fixture(scope="module")
def cipher() -> FieldCipher:
    return FieldCipher(KeyRing(LocalProvider()))  # type: ignore[arg-type]


@pytest.fixture
def contact(db: Database, cipher: FieldCipher) -> ContactMessages:
    # Fresh limits per test, so the order of the tests does not matter.
    return ContactMessages(
        db, cipher, per_visitor=SlidingWindow(5, 3600), per_email=SlidingWindow(3, 86400)
    )


def _visitor() -> str:
    return secrets.token_hex(32)


def _row(db: Database, message_id: str) -> dict[str, Any]:
    with db.as_service("identity", Claims(actor="test")) as conn:
        row = conn.execute("select * from contact_messages where id = %s", [message_id]).fetchone()
    assert row is not None
    return dict(row)


def _superuser(settings: Settings, database: str) -> psycopg.Connection[Any]:
    return connect_role(
        settings, "postgres", database=database, autocommit=True, row_factory=dict_row
    )


def test_only_the_sealed_address_and_the_options_are_stored(
    contact: ContactMessages, db: Database, cipher: FieldCipher, settings: Settings, database: str
) -> None:
    out = contact.create("  Priya@AcmeLaw.example ", "legal", "demo", _visitor())
    row = _row(db, out["id"])
    assert (row["product"], row["topic"], row["status"]) == ("legal", "demo", "new")
    assert out["created_at"] == row["created_at"].isoformat()
    assert b"acmelaw" not in bytes(row["email_ct"]).lower()
    with db.as_service("identity", Claims(actor="test")) as conn:
        field = Field.contact("contact_message.email", out["id"])
        assert cipher.open(conn, field, row["email_ct"]) == "Priya@AcmeLaw.example"
        assert bytes(row["email_blind_index"]) == cipher.blind_index(conn, "priya@acmelaw.example")
        # Bound to its own row: the same ciphertext does not open as another message's address.
        other = Field.contact(
            "contact_message.email",
            contact.create("x@y.example", "both", "pilot", _visitor())["id"],
        )
        with pytest.raises(DecryptionError):
            cipher.open(conn, other, row["email_ct"])
    with _superuser(settings, database) as conn:
        columns = {
            r["column_name"]
            for r in conn.execute(
                "select column_name from information_schema.columns where table_name = 'contact_messages'"
            ).fetchall()
        }
    assert not columns & {"name", "organization", "message", "email", "ip", "ip_hash"}


@pytest.mark.parametrize(
    ("email", "product", "topic", "visitor"),
    [
        ("not-an-email", "legal", "demo", "a" * 64),
        ("a@b.example\nBcc: c@d.example", "legal", "demo", "a" * 64),
        ("a@b.example", "dental", "demo", "a" * 64),
        ("a@b.example", "legal", "jobs", "a" * 64),
        ("a@b.example", "legal", "demo", "203.0.113.7"),
        (f"{'a' * 190}@b.example", "legal", "demo", "a" * 64),
    ],
)
def test_invalid_input_is_refused_before_anything_is_stored(
    contact: ContactMessages, email: str, product: str, topic: str, visitor: str
) -> None:
    with pytest.raises(BadRequest):
        contact.create(email, product, topic, visitor)


def test_five_an_hour_per_visitor(contact: ContactMessages) -> None:
    visitor = _visitor()
    for n in range(5):
        contact.create(f"v{n}@example.com", "medical", "pricing", visitor)
    with pytest.raises(TooManyRequests):
        contact.create("v5@example.com", "medical", "pricing", visitor)
    # Another visitor is not blocked.
    contact.create("v5@example.com", "medical", "pricing", _visitor())


def test_three_a_day_per_address_whoever_sends_them(contact: ContactMessages) -> None:
    for _ in range(3):
        contact.create("victim@example.com", "both", "support", _visitor())
    with pytest.raises(TooManyRequests):
        contact.create("VICTIM@example.com ", "both", "support", _visitor())


def test_delivery_is_recorded_once(contact: ContactMessages, db: Database) -> None:
    message = contact.create("d@example.com", "not_sure", "security", _visitor())["id"]
    contact.record_delivery(message, "founder-1", None, "autoreply: HTTP 422")
    row = _row(db, message)
    assert row["founder_email_id"] == "founder-1"
    assert row["founder_notified_at"] is not None
    assert row["autoreply_email_id"] is None
    assert row["autoreply_sent_at"] is None
    assert row["send_error"] == "autoreply: HTTP 422"
    assert row["delivery_recorded_at"] is not None
    with pytest.raises(Conflict):
        contact.record_delivery(message, "founder-2", "auto-2", None)
    assert _row(db, message)["founder_email_id"] == "founder-1"
    with pytest.raises(NotFound):
        contact.record_delivery("00000000-0000-4000-8000-000000000000", "f", "a", None)
    with pytest.raises(BadRequest):
        contact.record_delivery(message, "f" * 101, None, None)


def test_identity_cannot_delete_or_rewrite_and_other_roles_cannot_read(
    contact: ContactMessages, db: Database, settings: Settings, database: str
) -> None:
    message = contact.create("r@example.com", "legal", "demo", _visitor())["id"]
    refused = psycopg.errors.InsufficientPrivilege
    for statement in (
        "delete from contact_messages where id = %s",
        "update contact_messages set email_ct = 'x' where id = %s",
    ):
        with pytest.raises(refused), db.as_service("identity", Claims(actor="test")) as conn:
            conn.execute(statement, [message])
    for role in ("lmqa_app", "svc_ingestion", "svc_gateway", "svc_retrieval"):
        with connect_role(settings, role, database=database) as conn, pytest.raises(refused):
            conn.execute("select count(*) from contact_messages")
    with _superuser(settings, database) as conn:
        forced = conn.execute(
            "select relrowsecurity and relforcerowsecurity as forced from pg_class where relname = 'contact_messages'"
        ).fetchone()
    assert forced and forced["forced"]
