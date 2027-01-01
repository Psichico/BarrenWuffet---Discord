"""Shared pytest configuration keeping local .env toggles from polluting unit tests."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolate_filter_env(monkeypatch):
    # Ensure a developer's local `.env` (e.g. DISABLE_FILTERING=1) loaded by any
    # module import cannot override filter drop behavior in unit tests.
    monkeypatch.delenv("DISABLE_FILTERING", raising=False)
