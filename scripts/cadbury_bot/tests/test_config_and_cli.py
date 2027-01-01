"""Unit tests for cadbury_bot config, CLI (__main__), timeutil fallback, and API key guards."""

from __future__ import annotations

import datetime
import logging

import pytest

import scripts.cadbury_bot.__main__ as cli_mod
import scripts.cadbury_bot.composer as composer_mod
import scripts.cadbury_bot.config as config_mod
from scripts.cadbury_bot.config import CadburyConfig, load_cadbury_config
from scripts.cadbury_bot.timeutil import _tz
from src.config import LLMConfig
from src.filter.claude_filter import ClaudeFilter
from src.models import NewsItem


def test_load_cadbury_config_null_model_and_env_recipients(tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        "cadbury_bot:\n"
        "  enabled: true\n"
        "  gemini_model: null\n"
        "  model: null\n"
        "  recipients:\n"
        "    - yaml@example.com\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(config_mod, "load_dotenv", lambda *a, **k: False)
    monkeypatch.delenv("CADBURY_RECIPIENTS", raising=False)
    cfg = load_cadbury_config(str(cfg_file))
    assert cfg is not None
    # Finding #12: YAML `model: null` must become "" (so `cfg.model or "openrouter/auto"` works), NOT "None"
    assert cfg.model == ""
    assert cfg.gemini_model == ""
    assert cfg.recipients == ["yaml@example.com"]

    # CADBURY_RECIPIENTS env var overrides YAML list
    monkeypatch.setenv("CADBURY_RECIPIENTS", "one@example.com, two@example.com ")
    cfg_env = load_cadbury_config(str(cfg_file))
    assert cfg_env is not None
    assert cfg_env.recipients == ["one@example.com", "two@example.com"]


def test_load_cadbury_config_missing_file_or_block(tmp_path):
    assert load_cadbury_config(str(tmp_path / "missing.yaml")) is None

    no_block = tmp_path / "empty.yaml"
    no_block.write_text("poll_interval_seconds: 300\n", encoding="utf-8")
    assert load_cadbury_config(str(no_block)) is None


def test_cadbury_cli_main_exit_codes(monkeypatch):
    # Disabled bot -> exit code 1
    monkeypatch.setattr(cli_mod, "build_cadbury", lambda cfg, db: None)
    assert cli_mod.main(["--config", "c.yaml", "--db", "d.db"]) == 1

    calls = []

    class _StubBot:
        def __init__(self, result: bool):
            self._result = result

        def run_now(self, *, force: bool = False, day=None) -> bool:
            calls.append((force, day))
            return self._result

    monkeypatch.setattr(cli_mod, "build_cadbury", lambda cfg, db: _StubBot(True))
    assert cli_mod.main(["--force", "--date", "2026-08-26"]) == 0
    assert calls[-1] == (True, "2026-08-26")

    monkeypatch.setattr(cli_mod, "build_cadbury", lambda cfg, db: _StubBot(False))
    assert cli_mod.main([]) == 2


def test_timeutil_logs_warning_on_invalid_timezone(caplog):
    with caplog.at_level(logging.WARNING):
        tz = _tz("Invalid/NoSuchZone_12345")
    assert tz == datetime.timezone(datetime.timedelta(hours=-4))
    assert any("falling back to fixed UTC-4" in rec.message for rec in caplog.records)


def test_openrouter_client_never_falls_back_to_openai_api_key_and_sets_timeouts(monkeypatch):
    """Regression test for Findings #5 and #7 across ClaudeFilter and cadbury composer."""
    monkeypatch.delenv("DISABLE_FILTERING", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-secret-that-must-never-leak-to-openrouter")
    monkeypatch.delenv("OR_NewsFilterAPI", raising=False)
    monkeypatch.delenv("OR_CadburySummaryAPI", raising=False)
    monkeypatch.delenv("G_NewsFilterAPI", raising=False)
    monkeypatch.delenv("G_CadburySummaryAPI", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    created_clients = []

    class _SpyOpenAI:
        def __init__(self, **kwargs):
            created_clients.append(kwargs)
            raise AssertionError("OpenAI SDK should not have been instantiated without OR_* key")

    import openai
    monkeypatch.setattr(openai, "OpenAI", _SpyOpenAI)

    # 1. ClaudeFilter._get_client raises RuntimeError and process() fails closed without instantiating OpenAI
    flt = ClaudeFilter(LLMConfig(gemini_model="", model="openrouter/auto"))
    with pytest.raises(RuntimeError, match="OR_NewsFilterAPI"):
        flt._get_client()

    items = [NewsItem(id="1", source="s", headline="Test", url="u")]
    flt.process(items)
    assert items[0].keep is False
    assert created_clients == []

    # 2. cadbury composer._get_client raises RuntimeError and compose() falls back to raw list
    with pytest.raises(RuntimeError, match="OR_CadburySummaryAPI"):
        composer_mod._get_client(None)

    body = composer_mod.compose(
        CadburyConfig(enabled=True, gemini_model="", model="openrouter/auto"),
        [{"ticker": "NVDA", "headline": "Beat"}],
        datetime.datetime(2026, 8, 26, 16, 30),
    )
    assert "auto-summary unavailable" in body
    assert created_clients == []

    # 3. When OR_CadburySummaryAPI IS set, explicit timeout=60.0 and max_retries=1 are configured
    captured = {}

    class _ValidSpyOpenAI:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(openai, "OpenAI", _ValidSpyOpenAI)
    monkeypatch.setenv("OR_CadburySummaryAPI", "or-dedicated-key")
    composer_mod._get_client(None)
    assert captured["api_key"] == "or-dedicated-key"
    assert captured["timeout"] == 60.0
    assert captured["max_retries"] == 1
