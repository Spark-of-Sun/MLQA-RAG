"""Unit tests for join-code format, hashing and the versioned pepper ring (R-16 criteria 1, 2 and 6; task 5.3)."""

from __future__ import annotations

import pytest

from lmqa_security import codes

pytestmark = [pytest.mark.unit, pytest.mark.stage2]

V1 = "11" * 32
V2 = "22" * 32


@pytest.mark.parametrize(("kind", "length"), [("org", 64), ("admin", 32)])
def test_generated_codes_have_the_layout(kind: codes.Kind, length: int) -> None:
    new = codes.generate(kind)
    assert len(new.code) == length
    assert set(new.code) <= set(codes.ALPHABET)
    assert new.lookup_id == new.code[:8]
    assert codes.luhn_valid(new.code)
    assert new.display.split("-") == [new.code[i : i + 8] for i in range(0, length, 8)]
    assert codes.parse(new.display.lower(), kind) == new.code
    assert codes.parse(new.code, "admin" if kind == "org" else "org") is None


def test_a_single_substitution_fails_the_check() -> None:
    code = codes.generate("admin").code
    swapped = ("1" if code[5] != "1" else "2").join([code[:5], code[6:]])
    assert codes.parse(swapped, "admin") is None


def test_lookup_of_keeps_only_a_base32_prefix() -> None:
    assert codes.lookup_of("abcd-efgh-rest") == "ABCDEFGH"
    assert codes.lookup_of("ABC") is None
    assert codes.lookup_of("ABCDEFG!") is None


def test_v1_hash_format_is_unchanged() -> None:
    """Existing rows hold HMAC-SHA-256(pepper, "<kind>:<code>"); the ring must produce the same bytes."""
    code = codes.generate("org").code
    ring = codes.Peppers("v1", (("v1", V1),))
    assert ring.hash_new("org", code) == ("v1", codes.code_hmac(V1, "org", code))


def test_old_versions_still_verify_after_the_current_version_changes() -> None:
    code = codes.generate("admin").code
    _, old_mac = codes.Peppers("v1", (("v1", V1),)).hash_new("admin", code)
    ring = codes.Peppers("v2", (("v1", V1), ("v2", V2)))
    version, new_mac = ring.hash_new("admin", code)
    assert version == "v2"
    assert new_mac != old_mac
    assert ring.verify("admin", code, "v1", old_mac)
    assert ring.verify("admin", code, "v2", new_mac)
    assert not ring.verify("admin", code, "v2", old_mac)  # the stored version decides
    assert not ring.verify("org", code, "v1", old_mac)  # the kind is part of the HMAC input


def test_verify_fails_closed() -> None:
    code = codes.generate("admin").code
    ring = codes.Peppers("v1", (("v1", V1),))
    _, mac = ring.hash_new("admin", code)
    assert not ring.verify("admin", code, "v9", mac)  # unknown version
    assert not ring.verify("admin", code, None, None)  # no row
    assert not ring.verify("admin", code[:-1] + "0", "v1", mac)


def test_missing_current_pepper_names_the_setting_only() -> None:
    ring = codes.Peppers("v2", (("v1", V1),))
    with pytest.raises(codes.PepperMissingError, match="CODE_PEPPER_V2") as exc:
        ring.hash_new("org", codes.generate("org").code)
    assert V1 not in str(exc.value)
    assert V1 not in repr(ring)
