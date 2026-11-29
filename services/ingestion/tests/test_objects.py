"""Flag `object_store` off keeps originals on local disk (task 9.1: the S3 adapter is wired but not yet the path)."""

from __future__ import annotations

from typing import Any, cast

import pytest

from ingestion.objects import originals_store
from lmqa_models.contracts import feature_enabled
from lmqa_models.settings import load_settings
from lmqa_objectstore import ObjectStore

pytestmark = [pytest.mark.unit, pytest.mark.stage4]


def test_flag_off_selects_local_disk() -> None:
    if feature_enabled("object_store"):
        pytest.skip("FEATURE_OBJECT_STORE is on in this environment")
    settings = load_settings()
    store = originals_store(settings, cast("Any", None), cast("Any", None))
    assert type(store) is ObjectStore
    u = "00000000-0000-4000-8000-000000000001"
    store.promote(ObjectStore.key(u, u, u, "txt"))  # no-op on disk
