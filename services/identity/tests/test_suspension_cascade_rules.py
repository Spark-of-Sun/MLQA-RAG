"""Task 5.11: the cascade helpers follow the `membership` machine (R-17.1, R-17.2) without a database."""

from __future__ import annotations

import pytest

from identity.lifecycle import CASCADE_REASONS, cascade_suspend_tenants, restore_cascade_suspended
from lmqa_models.contracts import Machine

pytestmark = [pytest.mark.stage2, pytest.mark.unit]


def test_cascade_pairs_belong_to_the_system_actor_only() -> None:
    m = Machine.load("membership")
    assert m.check("system", "active", "suspended", {"scope_frozen": True}).action == (
        "cascade_suspend"
    )
    assert m.check("system", "suspended", "active", {"cascade_suspended": True}).action == (
        "cascade_reactivate"
    )
    assert "system" not in m.transitions["suspend"].actors
    assert "system" not in m.transitions["reactivate"].actors


def test_workspace_freeze_declares_the_cascade_effects() -> None:
    freeze = Machine.load("workspace").transitions["freeze"]
    assert {"disable_admin_code", "cascade_suspend_tenants"} <= set(freeze.effects)
    assert (
        "restore_cascade_suspended" in Machine.load("workspace").transitions["reactivate"].effects
    )


def test_helpers_refuse_reasons_that_are_not_cascades() -> None:
    assert frozenset({"workspace_frozen", "org_frozen"}) == CASCADE_REASONS
    with pytest.raises(ValueError, match="cascade reason"):
        cascade_suspend_tenants(object(), "ws", "suspended_by_admin")
    with pytest.raises(ValueError, match="cascade reasons"):
        restore_cascade_suspended(object(), "ws", frozenset({"suspended_by_admin"}))
