"""Regression tests for code-review fixes across orchestrator, filter, sources,
sinks, cadbury_bot, and PDF report generator."""

import datetime
import sqlite3
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from src.config import LLMConfig
from src.dedupe import SeenStore
from src.filter.base import Filter
from src.filter.claude_filter import ClaudeFilter
from src.models import NewsItem
from src.orchestrator import Orchestrator
from src.sinks.base import Sink
from src.sinks.discord import DiscordSink, _redact_webhook
from src.sources.finviz import FinvizNewsSource, _redact_secrets
from scripts.cadbury_bot.bot import CadburyBot
from scripts.cadbury_bot.config import CadburyConfig
from scripts.cadbury_bot.store import CadburyStore

# Import generator from scripts/JuniorResearcher
_JR_DIR = str(Path(__file__).resolve().parents[1] / "scripts" / "JuniorResearcher")
if _JR_DIR not in sys.path:
    sys.path.insert(0, _JR_DIR)
from pdfgenerator.generator import (  # noqa: E402
    _classify_rating_text,
    build_html_report_text,
    parse_markdown_to_html,
    parse_report_data,
)


# --- Finding #4: cover rating parsing ---------------------------------------

def test_rating_prefers_earliest_non_negated_keyword():
    assert _classify_rating_text("Hold — would buy below $150") == "Hold"
    assert _classify_rating_text("Not a buy — Hold for now") == "Hold"
    assert _classify_rating_text("Strong Buy on weakness") == "Buy"
    assert _classify_rating_text("Sell (do not hold)") == "Sell"


# --- Finding #12: "Conclusion" prose must not cut off Investment Summary -----

def test_conclusion_prose_does_not_truncate_investment_summary():
    report = (
        "## 5. Investment Summary\n"
        "- Bullet 1: Strong growth.\n"
        "Conclusion of the merger is expected in Q3.\n"
        "- Bullet 2: Margin expansion.\n"
        "- **Final Recommendation:** Buy\n"
    )
    data = parse_report_data(report)
    assert "Bullet 2" in data["investment_summary_md"]
    assert data["rating"] == "Buy"


def test_conclusion_heading_still_ends_investment_summary():
    report = (
        "## 5. Investment Summary\n"
        "- Bullet 1: Strong growth.\n"
        "## Conclusion\n"
        "Trailing boilerplate.\n"
    )
    data = parse_report_data(report)
    assert "Bullet 1" in data["investment_summary_md"]
    assert "Trailing boilerplate" not in data["investment_summary_md"]


def test_split_current_and_expected_price_promoted_to_cover_metrics():
    report = (
        "## 5. Investment Summary\n"
        "- **Mispriced AI Bellwether:** Trading at 8.17x forward P/E.\n"
        "- **Final Recommendation:** Buy\n"
        "- **Confidence Level:** Medium\n"
        "- **Expected Timeframe:** 10–12 Months\n"
        "- **Current Stock Price:** $136.67\n"
        "- **Expected Stock Price (10–12 Months):** $195.00 *(Implies +42.7% upside; conservative relative to Wall Street's $223.88 consensus target)*\n"
    )
    data = parse_report_data(report)
    assert data["current_price"] == "$136.67"
    assert data["target_price"] == "$195.00"
    assert data["upside_text"] == "+42.7% upside"
    assert "Current Stock Price" not in data["investment_summary_md"]
    assert "Expected Stock Price" not in data["investment_summary_md"]

    rendered = build_html_report_text({"market_report": report}, "NVDA")
    assert 'class="metrics-strip"' in rendered
    assert "Current Price" in rendered
    assert "$136.67" in rendered
    assert "Expected Price" in rendered
    assert "$195.00" in rendered
    assert "Implied Upside" in rendered
    assert "+42.7%" in rendered


def test_combined_price_target_and_computed_upside():
    report = (
        "## 5. Investment Summary\n"
        "- **Final Recommendation:** Buy\n"
        "- **Expected Timeframe:** 12 Months\n"
        "- **Current Stock Price vs. Expected Stock Price (10-12 Months):** $100.00 (Dec 30, 2026 close) vs. $125.00\n"
    )
    data = parse_report_data(report)
    assert data["current_price"] == "$100.00"
    assert data["price_as_of"] == "Dec 30, 2026 close"
    assert data["target_price"] == "$125.00"
    assert data["upside_text"] == "+25.0% upside"
    assert "Current Stock Price" not in data["investment_summary_md"]


# --- Finding #16: HTML sanitization -----------------------------------------

def test_parse_markdown_to_html_sanitizes_injected_html():
    md = (
        "Normal **bold** text.\n\n"
        '<script>alert("xss")</script>'
        '<iframe src="file:///etc/passwd"></iframe>'
        '<img src="https://evil.example/leak.png" onerror="fetch(1)">'
        '<a href="javascript:alert(1)" onclick="bad()">click</a>'
    )
    rendered = parse_markdown_to_html(md)
    assert "<script" not in rendered
    assert "<iframe" not in rendered
    assert "<img" not in rendered
    assert "onerror" not in rendered
    assert "onclick" not in rendered
    assert "javascript:" not in rendered
    assert "<strong>bold</strong>" in rendered


# --- Finding #8: secret redaction in error logs -----------------------------

def test_secret_redaction_helpers():
    finviz_err = "ReadTimeout for https://elite.finviz.com/export/news?auth=SECRET123&v=1"
    redacted_fv = _redact_secrets(finviz_err)
    assert "SECRET123" not in redacted_fv
    assert "auth=REDACTED" in redacted_fv

    discord_err = "ConnectionError: https://discord.com/api/webhooks/12345/SUPER_SECRET_TOKEN"
    redacted_dc = _redact_webhook(discord_err)
    assert "SUPER_SECRET_TOKEN" not in redacted_dc
    assert "/12345/REDACTED" in redacted_dc


# --- Finding #9: failed warm start does not flood on recovery ---------------

def test_failed_warm_start_defers_source_until_first_success(tmp_path):
    class _KeepFilter(Filter):
        def process(self, items):
            for it in items:
                it.keep = True
                it.urgency = "high"
            return items

    class _GoodSource:
        name = "good_feed"
        last_fetch_ok = True
        def fetch(self):
            return [NewsItem(id="g1", source="good_feed", headline="Good", url="g1")]

    class _FlakySource:
        name = "flaky_feed"
        def __init__(self):
            self.calls = 0
            self.last_fetch_ok = True
        def fetch(self):
            self.calls += 1
            if self.calls == 1:
                self.last_fetch_ok = False
                return []
            self.last_fetch_ok = True
            return [
                NewsItem(id=f"old-{i}", source="flaky_feed", headline=f"Old {i}", url=f"old-{i}")
                for i in range(5)
            ]

    class _Sink(Sink):
        name = "discord_news"
        def __init__(self):
            self.delivered = []
        def accepts(self, item):
            return True
        def deliver(self, item):
            self.delivered.append(item.id)
            return True

    store = SeenStore(str(tmp_path / "seen.db"))
    sink = _Sink()
    orch = Orchestrator(
        sources=[_GoodSource(), _FlakySource()],
        filter_=_KeepFilter(),
        sinks=[sink],
        store=store,
        poll_interval_seconds=300,
        batch_size=20,
        warm_start=True,
    )
    orch._warm_start()
    assert store.has_seen("g1")

    # Next poll: flaky_feed recovers, but its backlog must be warm-started (not flooded)
    orch._run_once()
    assert sink.delivered == []
    assert store.has_seen("old-0")
    assert store.has_seen("old-4")


# --- Finding #10: timezone-aware Finviz parsing & Discord timestamps --------

def test_finviz_pm_date_parsed_as_16_et_and_discord_includes_offset():
    dt = FinvizNewsSource._parse_date("07/01/2026 04:05:00 PM")
    assert dt is not None
    assert dt.hour == 16
    assert dt.minute == 5
    assert dt.tzinfo == ZoneInfo("America/New_York")

    sink = DiscordSink(name="news", webhook_env_var="UNUSED_WEBHOOK")
    payload = sink._build_payload(
        NewsItem(
            id="u1", source="finviz_market", headline="Test",
            url="https://example.com", published_at=dt,
        )
    )
    ts = payload["embeds"][0]["timestamp"]
    assert ts.endswith("-04:00")  # July is EDT (UTC-4)


# --- Finding #23: string "false" must not count as keep=True ----------------

def test_string_false_is_not_treated_as_keep():
    resp = (
        '[{"index": 0, "keep": "false", "urgency": "low", "reason": "noise", "rewrite": ""},'
        ' {"index": 1, "keep": "true", "urgency": "high", "reason": "earnings", "rewrite": "r"}]'
    )
    msg = type("_Msg", (), {"content": resp})()
    choice = type("_Choice", (), {"message": msg, "finish_reason": "stop"})()
    r = type("_Resp", (), {"choices": [choice]})()
    comps = type("_Comps", (), {"create": staticmethod(lambda **kw: r)})()
    client = type("_Client", (), {"chat": type("_Chat", (), {"completions": comps})()})()

    cfg = LLMConfig(model="", batch_size=20, rewrite=True,
                    interest_profile="p", urgency_guidance="g", rewrite_style="s")
    items = [
        NewsItem(id="1", source="s", headline="Noise", url="u1"),
        NewsItem(id="2", source="s", headline="Beat", url="u2"),
    ]
    ClaudeFilter(cfg, client=client).process(items)
    assert items[0].keep is False
    assert items[1].keep is True


# --- Finding #24: Sunday 17:55 ET caps sleep at 18:00 ET --------------------

def test_sunday_evening_sleep_capped_at_futures_reopen(monkeypatch):
    # Sunday 17:55 ET -> 5 minutes (300s) until 18:00 ET, not 10800s.
    target_dt = datetime.datetime(2026, 7, 5, 17, 55, 0, tzinfo=ZoneInfo("America/New_York"))

    class FakeDatetime:
        @classmethod
        def now(cls, tz=None):
            return target_dt

    monkeypatch.setattr(datetime, "datetime", FakeDatetime)
    orch = Orchestrator(
        sources=[], filter_=None, sinks=[], store=None,
        poll_interval_seconds=300, batch_size=20,
        poll_interval_weekend_seconds=10800,
    )
    assert orch._get_sleep_duration() == 300


# --- Findings #6 & #22: cadbury_bot window & mail-failure caching -----------

def test_cadbury_covers_after_hours_and_weekend_since_last_send(tmp_path):
    db = str(tmp_path / "seen.db")
    store = CadburyStore(db)
    store.record(item_id="fri-1", day="2026-08-21", ticker="NVDA",
                 headline="Fri daytime", rewritten=None, urgency="high", url="u1")
    store.mark_run("2026-08-21")

    # Backdate Friday run to 16:30 ET (20:30 UTC), and record Fri after-hours + Sat + Mon items.
    conn = sqlite3.connect(db)
    conn.execute("UPDATE cadbury_runs SET sent_at = ? WHERE day = ?",
                 ("2026-08-21T20:30:00+00:00", "2026-08-21"))
    conn.execute("UPDATE cadbury_kept_items SET created_at = ? WHERE id = ?",
                 ("2026-08-21T19:00:00+00:00", "fri-1"))
    conn.commit()
    conn.close()

    store.record(item_id="fri-ah", day="2026-08-21", ticker="AAPL",
                 headline="Fri after-hours", rewritten=None, urgency="high", url="u2")
    store.record(item_id="sat-1", day="2026-08-22", ticker="TSLA",
                 headline="Sat news", rewritten=None, urgency="medium", url="u3")
    store.record(item_id="mon-1", day="2026-08-24", ticker="AMD",
                 headline="Mon news", rewritten=None, urgency="high", url="u4")

    last_sent = store.last_sent_at()
    items = store.kept_items_since(last_sent)
    assert [r["id"] for r in items] == ["fri-ah", "sat-1", "mon-1"]


def test_cadbury_skips_llm_when_unconfigured_and_caches_on_smtp_failure(tmp_path):
    store = CadburyStore(str(tmp_path / "seen.db"))
    store.record(item_id="m1", day="2026-08-26", ticker="NVDA",
                 headline="Beat", rewritten=None, urgency="high", url="u1")

    compose_calls = 0

    def _composer(cfg, items, now, client=None, total=None):
        nonlocal compose_calls
        compose_calls += 1
        return "RECAP BODY"

    class _UnconfiguredMailer:
        def is_configured(self):
            return False
        def send(self, subject, body):
            raise AssertionError("send should not be called")

    cfg = CadburyConfig(enabled=True, timezone="America/New_York",
                        send_hour=16, send_minute=30)
    now = datetime.datetime(2026, 8, 26, 16, 35)

    # 1. Unconfigured mailer -> 0 LLM calls
    bot = CadburyBot(cfg=cfg, store=store, recorder=None,
                     composer=_composer, mailer=_UnconfiguredMailer())
    bot.tick(now=now)
    assert compose_calls == 0

    # 2. Configured mailer failing repeatedly -> LLM called only ONCE, body reused
    class _FailingThenWorkingMailer:
        def __init__(self):
            self.attempts = 0
        def is_configured(self):
            return True
        def send(self, subject, body):
            self.attempts += 1
            return self.attempts >= 3

    mailer = _FailingThenWorkingMailer()
    bot2 = CadburyBot(cfg=cfg, store=store, recorder=None,
                      composer=_composer, mailer=mailer)
    bot2.tick(now=now)
    bot2.tick(now=now)
    bot2.tick(now=now)
    assert compose_calls == 1
    assert mailer.attempts == 3
    assert store.has_run("2026-08-26")
