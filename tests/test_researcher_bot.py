"""Unit tests for researcher_bot.py orchestration and v1/v2 PDF security & geometry fixes."""

from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path

_JR_DIR = str(Path(__file__).resolve().parents[1] / "scripts" / "JuniorResearcher")
if _JR_DIR not in sys.path:
    sys.path.insert(0, _JR_DIR)

import researcher_bot as rb  # noqa: E402
from pdfgenerator.charts import render_peer_valuation_svg  # noqa: E402
from pdfgenerator.generator import build_html_report_text  # noqa: E402
from pdfgenerator.report_agent import _extract_numeric_values, _is_number_grounded  # noqa: E402
from pdfgenerator.schema import PeerMultipleBar, PeerValuationChartSpec  # noqa: E402


class _FakeStatusMessage:
    def __init__(self, content: str, allowed_mentions=None):
        self.content = content
        self.allowed_mentions = allowed_mentions
        self.edits: list[tuple[str, object]] = []
        self.deleted = False

    async def edit(self, *, content: str, allowed_mentions=None):
        self.content = content
        self.edits.append((content, allowed_mentions))

    async def delete(self):
        self.deleted = True


class _FakeChannel:
    def __init__(self):
        self.history_called = False

    async def history(self, **kwargs):
        self.history_called = True
        if False:
            yield None


class _FakeCtx:
    def __init__(self):
        self.channel = _FakeChannel()
        self.replies: list[tuple[str, object]] = []
        self.sent: list[dict] = []
        self.last_status_msg: _FakeStatusMessage | None = None

    async def reply(self, content: str, *, allowed_mentions=None):
        self.replies.append((content, allowed_mentions))

    async def send(self, content: str = "", *, file=None, allowed_mentions=None):
        if file is None and self.last_status_msg is None and "Fetching live data" in content:
            msg = _FakeStatusMessage(content, allowed_mentions=allowed_mentions)
            self.last_status_msg = msg
            return msg
        self.sent.append(
            {"content": content, "file": file, "allowed_mentions": allowed_mentions}
        )
        return _FakeStatusMessage(content, allowed_mentions=allowed_mentions)


def test_research_rejects_mention_injection_and_invalid_tickers_before_acquire(monkeypatch):
    acquired = []
    orig_acquire = rb._IN_FLIGHT_TICKERS.try_acquire

    def _spy_acquire(t):
        acquired.append(t)
        return orig_acquire(t)

    monkeypatch.setattr(rb._IN_FLIGHT_TICKERS, "try_acquire", _spy_acquire)

    for malicious in ("<@&123456789>", "<@999999>", "BRK/B", "../etc/passwd", ".."):
        ctx = _FakeCtx()
        asyncio.run(rb.research.callback(ctx, malicious))
        assert acquired == []
        assert len(ctx.replies) == 1
        reply_text, mentions = ctx.replies[0]
        assert "Invalid ticker" in reply_text
        assert malicious not in reply_text
        assert mentions is not None and mentions.everyone is False and mentions.users is False and mentions.roles is False


def test_find_recent_report_short_circuits_when_cache_disabled(monkeypatch):
    monkeypatch.setattr(rb, "REPORT_CACHE_DAYS", 0.0)
    ch = _FakeChannel()
    res = asyncio.run(rb.find_recent_report(ch, "NVDA"))
    assert res is None
    assert ch.history_called is False


def test_missing_llm_keys_updates_loading_message_instead_of_orphaning(monkeypatch):
    monkeypatch.setattr(rb, "REPORT_CACHE_DAYS", 0.0)
    monkeypatch.setattr(rb, "GEMINI_API_KEY", None)
    monkeypatch.setattr(rb, "OPENROUTER_API_KEY", None)

    ctx = _FakeCtx()
    asyncio.run(rb.research.callback(ctx, "NVDA"))
    assert ctx.last_status_msg is not None
    assert ctx.last_status_msg.edits
    edited_text, mentions = ctx.last_status_msg.edits[-1]
    assert "G_JuniorResearcherAPI" in edited_text
    assert "OR_JuniorResearcherAPI" in edited_text
    assert mentions is not None and mentions.everyone is False


def test_openrouter_empty_response_and_long_secret_error_are_classified_and_redacted(monkeypatch, capsys):
    monkeypatch.setattr(rb, "REPORT_CACHE_DAYS", 0.0)
    monkeypatch.setattr(rb, "GEMINI_API_KEY", None)
    monkeypatch.setattr(rb, "OPENROUTER_API_KEY", "or-super-secret-token")
    monkeypatch.setattr(rb, "fetch_db_data", lambda t: "SUMMARY\n\nRAW DATA (Use this for fundamental analysis):\n{}")

    # 1. Empty choices from OpenRouter -> classified <=300-char message (no IndexError crash)
    class _EmptyCompletions:
        @staticmethod
        async def create(**kwargs):
            return type("Resp", (), {"choices": []})()

    fake_ai = type("Client", (), {"chat": type("Chat", (), {"completions": _EmptyCompletions()})()})()
    monkeypatch.setattr(rb, "ai_client", fake_ai)

    ctx1 = _FakeCtx()
    asyncio.run(rb.research.callback(ctx1, "NVDA"))
    assert ctx1.last_status_msg is not None
    err_msg, _ = ctx1.last_status_msg.edits[-1]
    assert len(err_msg) <= 300
    assert "empty response" in err_msg

    # 2. 5000-char exception containing API secret -> redacted in server stdout, capped <=300 chars in Discord
    class _ExplodingCompletions:
        @staticmethod
        async def create(**kwargs):
            raise RuntimeError("or-super-secret-token Bearer sk-live-secret99999 " + ("Z" * 5000))

    fake_ai_boom = type("Client", (), {"chat": type("Chat", (), {"completions": _ExplodingCompletions()})()})()
    monkeypatch.setattr(rb, "ai_client", fake_ai_boom)

    ctx2 = _FakeCtx()
    asyncio.run(rb.research.callback(ctx2, "NVDA"))
    captured = capsys.readouterr().out
    assert "or-super-secret-token" not in captured
    assert "sk-live-secret99999" not in captured
    assert "[REDACTED]" in captured

    discord_err, mentions = ctx2.last_status_msg.edits[-1]
    assert len(discord_err) <= 300
    assert "or-super-secret-token" not in discord_err
    assert "ZZZZZ" not in discord_err
    assert mentions is not None and mentions.everyone is False


def test_research_happy_path_archives_with_safe_ticker_and_uploads_pdf(tmp_path, monkeypatch):
    monkeypatch.setattr(rb, "REPORT_CACHE_DAYS", 0.0)
    monkeypatch.setattr(rb, "GEMINI_API_KEY", None)
    monkeypatch.setattr(rb, "OPENROUTER_API_KEY", "or-test-key")
    monkeypatch.setattr(rb, "FACT_CHECK_ENABLED", False)
    monkeypatch.setattr(rb, "REPORT_ARCHIVE_KEEP", 5)
    monkeypatch.setattr(rb, "root_dir", str(tmp_path))
    monkeypatch.setattr(
        rb,
        "fetch_db_data",
        lambda t: 'SUMMARY\n\nRAW DATA (Use this for fundamental analysis):\n{"company_overview":{"exchange":"NYSE","name":"Berkshire Hathaway"}}',
    )
    monkeypatch.setattr(
        rb,
        "load_provider_config",
        lambda: type("Cfg", (), {"enabled": False})(),
    )
    monkeypatch.setattr(rb, "generate_pdf_report_bytes", lambda data, ticker: b"%PDF-1.7-fake")

    class _OkCompletions:
        @staticmethod
        async def create(**kwargs):
            msg = type("M", (), {"content": "## 1. Fundamental Analysis\nSolid.\n## 5. Investment Summary\n- **Final Recommendation:** Buy"})()
            choice = type("C", (), {"message": msg, "finish_reason": "stop"})()
            return type("R", (), {"choices": [choice]})()

    monkeypatch.setattr(
        rb,
        "ai_client",
        type("Client", (), {"chat": type("Chat", (), {"completions": _OkCompletions()})()})(),
    )

    ctx = _FakeCtx()
    asyncio.run(rb.research.callback(ctx, "brk.b"))

    # Uploaded to Discord with sanitized filename and status message cleaned up
    assert len(ctx.sent) == 1
    assert ctx.sent[0]["file"].filename == "BRKB_Research_Report.pdf"
    assert ctx.last_status_msg is not None and ctx.last_status_msg.deleted is True

    # Local archive folder uses safe_ticker("BRK.B") == "BRKB"
    reports_root = tmp_path / "output" / "reports"
    archived_dirs = list(reports_root.iterdir())
    assert len(archived_dirs) == 1
    assert archived_dirs[0].name.startswith("BRKB_")
    assert (archived_dirs[0] / "BRKB_Research_Report.pdf").read_bytes() == b"%PDF-1.7-fake"


def test_v1_generator_sanitizes_running_header_right_css():
    malicious_md = (
        "Stock Ticker / Company Name: NVDA\\22 ;}</style><script>alert(1)</script> — Corp\n"
        "## 1. Fundamental Analysis\nGood.\n"
        "## 5. Investment Summary\n- **Final Recommendation:** Buy\n"
    )
    html = build_html_report_text({"market_report": malicious_md}, "NVDA")
    assert "</style><script>" not in html
    assert "alert(1)" not in html or "<script>" not in html
    # Extract the @top-right CSS content rule and verify no raw backslash or angle brackets remain
    m = re.search(r'@top-right\s*\{[^}]*content:\s*"([^"]*)"', html)
    if m:
        css_val = m.group(1)
        assert "\\" not in css_val
        assert "<" not in css_val
        assert ">" not in css_val


def test_peer_chart_normalizes_bounds_sizes_nm_badge_and_anchors_outlier_ranges():
    chart = PeerValuationChartSpec(
        title="Peer Forward P/E",
        metric_label="Forward P/E",
        peers=[
            PeerMultipleBar(name="NVDA", is_subject=True, value=15.0),
            # Swapped bounds (54 -> 27) should render as a valid range bar, NOT N/M
            PeerMultipleBar(name="SwappedPeer", range_min=54.0, range_max=27.0),
            # Equal positive bounds (22 == 22) should render as a point bar, NOT N/M
            PeerMultipleBar(name="EqualPeer", range_min=22.0, range_max=22.0),
            # Long custom N/M label with annotation should widen badge > 36px and not overlap
            PeerMultipleBar(name="LossPeer", value=-3.0, display_label="N/M (Neg. EPS)", annotation="FY26 loss"),
            # Extreme outlier range where BOTH bounds exceed axis_max
            PeerMultipleBar(name="OutlierRange", range_min=180.0, range_max=240.0),
        ],
    )
    svg = render_peer_valuation_svg(chart)

    # SwappedPeer and EqualPeer must not be misclassified as N/M
    assert "SwappedPeer: 27×–54×" in svg
    assert "EqualPeer: 22×" in svg

    # Dynamic N/M badge width > 36.0 for "N/M (Neg. EPS)"
    nm_rects = [
        (float(x), float(w))
        for x, w in re.findall(r'<rect x="([\d.]+)" y="[\d.]+" width="([\d.]+)" height="18"', svg)
    ]
    assert len(nm_rects) == 1
    badge_x, badge_w = nm_rects[0]
    assert badge_w > 60.0
    ann_match = re.search(r'<text x="([\d.]+)"[^>]*>FY26 loss</text>', svg)
    assert ann_match is not None
    assert float(ann_match.group(1)) >= badge_x + badge_w + 7.5

    # Every bar/highlight rect must stay strictly inside [left_pad=112, left_pad+plot_w=468]
    for x_str, w_str in re.findall(r'<rect x="([\d.]+)" y="[\d.]+" width="([\d.]+)"', svg):
        x_val, w_val = float(x_str), float(w_str)
        assert x_val >= 112.0 - 0.1
        assert x_val + w_val <= 468.0 + 0.1


def test_grounding_parses_accounting_parentheses_and_tightens_small_ratio_tolerance():
    # ($500M) parsed as -500.0, while (from $38.47B) remains +38.47
    toks = dict(_extract_numeric_values("FCF was ($500M), receivables $81.03B (from $38.47B)."))
    assert toks["($500M)"] == -500.0
    assert toks["$38.47B"] == 38.47

    # Positive +500.0 in spec MUST NOT be grounded by accounting negative {-500.0}
    assert _is_number_grounded(500.0, {-500.0}, set()) is False
    assert _is_number_grounded(-500.0, {-500.0}, set()) is True

    # Small ratio Debt/Equity = 0.15x must reject a 40% error (0.21x) while allowing exact/2-dec rounding
    assert _is_number_grounded(0.15, {0.15}, set()) is True
    assert _is_number_grounded(0.154, {0.15}, set()) is True
    assert _is_number_grounded(0.21, {0.15}, set()) is False
