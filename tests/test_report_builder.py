"""Comprehensive unit and integration tests for the Report-Builder Agent,
ReportSpec schema & normalizers, deterministic SVG exhibits, Jinja2 v2
renderer, dedicated provider routing, CLI --from-spec, and fallback paths."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import httpx
import pytest

_JR_DIR = str(Path(__file__).resolve().parents[1] / "scripts" / "JuniorResearcher")
if _JR_DIR not in sys.path:
    sys.path.insert(0, _JR_DIR)

from pdfgenerator.build_report import main as cli_main  # noqa: E402
from pdfgenerator.charts import (  # noqa: E402
    render_balance_sheet_svg,
    render_peer_valuation_svg,
)
from pdfgenerator.renderer import (  # noqa: E402
    _normalize_financial_table_columns,
    _normalize_footnotes,
    format_prose_html,
    render_report_html,
    typographic_quotes,
)
from pdfgenerator.report_agent import (  # noqa: E402
    ProviderConfig,
    _apply_ticker_meta_and_defaults,
    _provider_order,
    build_report_spec,
    build_report_spec_async,
    load_provider_config,
    verify_numbers_in_source,
)
from pdfgenerator.schema import (  # noqa: E402
    BalanceSheetVisualSpec,
    CatalystItem,
    CatalystWatchSpec,
    ClosingSpec,
    CoverSpec,
    FinancialRow,
    FinancialTableSpec,
    FootnoteItem,
    FundamentalsSpec,
    InvestmentSummarySpec,
    KpiTile,
    OwnershipSpec,
    PeerMultipleBar,
    PeerValuationChartSpec,
    ReportSpec,
    SectorMacroSpec,
    SubSubBlock,
    SubsectionBlock,
    ThesisPillar,
    ThesisPoint,
    ThesisValidationSpec,
    ValuationMultipleItem,
    WatchItem,
    to_gemini_schema,
    to_openrouter_schema,
)
from stockdb_client import extract_ticker_meta  # noqa: E402


def _sample_nvda_spec() -> ReportSpec:
    return ReportSpec(
        cover=CoverSpec(
            ticker="NVDA",
            exchange="NASDAQ",
            company_name="NVIDIA Corporation",
            sector_tag="Semiconductors / AI Infrastructure",
            rating="Buy",
            current_price="$136.67",
            price_as_of="Dec 31, 2026",
            target_price="$195.00",
            implied_upside="+42.7%",
            horizon="10–12 Months",
            conviction="Medium-High",
            conviction_note="Strong fundamental trajectory tempered by governance/legal volatility and 2.38 Beta.",
            key_stats=[
                KpiTile(label="Forward P/E", value="8.17×", sublabel="vs. 17×–54× peers", tone="positive"),
                KpiTile(label="Gross Margin", value="74.9%", sublabel="Q3 FY27 non-GAAP", tone="positive"),
                KpiTile(label="Quarterly FCF", value="$43.8B", sublabel="Q3 FY27 reported", tone="neutral"),
                KpiTile(label="Net Receivables", value="$81.0B", sublabel="Up from $38.5B", tone="watch"),
            ],
        ),
        investment_summary=InvestmentSummarySpec(
            lead_summary="NVIDIA combines **8.17×** forward valuation with hyper-scale AI revenue growth and $43.8B in quarterly FCF.",
            thesis_pillars=[
                ThesisPillar(
                    title="Mispriced AI Bellwether",
                    body="Trading at **8.17×** forward P/E despite generating $115.8B in quarterly revenue and 74.9% gross margins.",
                    metric_callout="8.17× Fwd P/E",
                ),
                ThesisPillar(
                    title="Cash Flow Fortress",
                    body="Generates **$43.8B** in quarterly FCF alongside $97.7B in cash and marketable securities, funding $22.1B in Q3 FY27 buybacks.",
                    metric_callout="$97.7B Cash",
                ),
                ThesisPillar(
                    title="China Risk Priced In",
                    body="After a **44%** drawdown from highs, the market effectively models China revenue at zero under U.S. export curbs.",
                ),
                ThesisPillar(
                    title="Clearing Events Ahead",
                    body="Internal-control remediation from the Dec 9 Form 10-Q and receivables collection clarity should drive a **1H 2027** valuation re-rating.",
                ),
            ],
            valuation_note="Expected $195.00 target (+42.7% upside) remains conservative relative to Wall Street's $223.88 consensus target.",
        ),
        fundamentals=FundamentalsSpec(
            lead_summary="NVIDIA's operational momentum remains exceptional despite a **44%** drawdown from its October 2026 high ($243.37).",
            financial_table=FinancialTableSpec(
                title="Financial Performance Snapshot (Distinct Periods)",
                columns=["Metric", "FY26", "Q3 FY27", "TTM"],
                rows=[
                    FinancialRow(metric="Total Revenue", values=["$215.94B", "$115.84B", "N/A"], highlight=True),
                    FinancialRow(metric="GAAP Gross Margin", values=["71.07%", "74.82%", "74.92%"]),
                    FinancialRow(metric="Operating Margin", values=["60.38%", "66.92%", "66.08%"]),
                    FinancialRow(metric="Company-Reported FCF", values=["$96.58B", "$43.78B", "N/A"], highlight=True),
                    FinancialRow(metric="Share Repurchases", values=["$40.09B", "$22.12B", "N/A"]),
                ],
                source_line="Source: Company SEC filings via BarrenWuffet's Research pipeline · As of 31 Dec 2026",
            ),
            valuation_multiples=[
                ValuationMultipleItem(label="Trailing P/E", value="14.49×"),
                ValuationMultipleItem(label="Forward P/E", value="8.17×"),
                ValuationMultipleItem(label="P/S (TTM)", value="8.95×"),
                ValuationMultipleItem(label="P/FCF", value="21.76×"),
                ValuationMultipleItem(label="P/B", value="12.17×"),
                ValuationMultipleItem(label="Peer EV/EBITDA", value="N/A", footnote_ref="1"),
            ],
            peer_valuation_chart=PeerValuationChartSpec(
                title="Semiconductor Peer Forward P/E Comparison",
                metric_label="Forward P/E",
                unit_suffix="×",
                peers=[
                    PeerMultipleBar(name="NVDA", is_subject=True, value=8.17, display_label="8.17×"),
                    PeerMultipleBar(name="Micron", value=4.0, display_label="~4×"),
                    PeerMultipleBar(name="Qualcomm", value=17.0, display_label="~17×"),
                    PeerMultipleBar(name="AMD", range_min=27.0, range_max=54.0, display_label="~27×–54×"),
                ],
                takeaway="NVDA trades at a steep discount to AMD and Qualcomm despite superior gross margins.",
                source_line="Source: Market reports via BarrenWuffet's Research pipeline · AMD shown as estimate range",
            ),
            balance_sheet_visual=BalanceSheetVisualSpec(
                title="Balance Sheet Liquidity & Working Capital",
                as_of="As of Oct 25, 2026",
                unit="$B",
                cash_label="Cash & Marketable Securities",
                cash_value=97.73,
                cash_display="$97.73B",
                cash_breakdown="$29.09B cash · $24.42B debt sec. · $44.22B equity sec.",
                debt_label="Long-Term Debt",
                debt_value=32.37,
                debt_display="$32.37B",
                debt_note="$38.71B incl. $6.34B lease liabilities · Debt/Equity 0.15×",
                watch_items=[
                    WatchItem(
                        label="Net Receivables",
                        value="$81.03B",
                        prior_value="up from $38.47B Jan 25, 2026",
                        note="Reflects extended customer payment terms (e.g. reported 364-day terms for Amazon).",
                    ),
                    WatchItem(
                        label="Inventory",
                        value="$39.72B",
                        prior_value="up from $21.40B Jan 25, 2026",
                        note="Driven by Blackwell/B300 supply-chain buildouts.",
                    ),
                ],
                source_line="Source: Q3 FY27 Form 10-Q (as of Oct 25, 2026)",
            ),
            subsections=[
                SubsectionBlock(
                    title="Revenue Growth & Margin Trends",
                    paragraphs=[
                        "Q3 FY27 revenue reached **$115.84B** (exceeding a $460B annualized run-rate), with GAAP diluted EPS of $2.70 (+108% YoY) and non-GAAP EPS of $2.68 (+8.5% beat vs. $2.47 consensus)."
                    ],
                    sub_blocks=[
                        SubSubBlock(
                            title="Cash Generation",
                            paragraphs=[
                                "Q3 FY27 operating cash flow reached **$48.25B** against $4.42B in capital expenditures and $0.05B in principal payments, yielding $43.78B in company-reported FCF."
                            ],
                        )
                    ],
                ),
            ],
            ownership=OwnershipSpec(
                institutional_pct="72.91%",
                insider_pct="3.78%",
                short_interest_pct="1.59% of float",
                recent_activity_summary=(
                    "CEO Jensen Huang's family trust gifted 933,000 shares (~$126M) to charity on Dec 22, 2026; "
                    "granular Form 4 open-market schedules for other executives are Data unavailable."
                ),
                missing_data_footnote_ref="2",
            ),
        ),
        thesis_validation=ThesisValidationSpec(
            bull_arguments=[
                ThesisPoint(
                    title="Extreme Valuation Dislocation",
                    summary="At **8.17×** forward earnings, NVDA is priced for an earnings collapse that is not occurring; a re-rating to 11×–12× implies >40% upside.",
                ),
                ThesisPoint(
                    title="Hyperscaler & Sovereign Demand",
                    summary="Big Tech AI CapEx consensus sits at **$1.5T–$1.9T** for 2027, led by SpaceX's reported $250B order and ramping B300 deployments.",
                ),
                ThesisPoint(
                    title="Balance Sheet Insulation",
                    summary="A **$97.7B** cash/securities war chest and $43.8B quarterly FCF can absorb legal fines without impairing R&D or buybacks.",
                ),
            ],
            bear_risks=[
                ThesisPoint(
                    title="Governance, Legal & Export Overhangs",
                    summary="Multiple concurrent legal and regulatory probes weigh on the valuation multiple:",
                    evidence_bullets=[
                        "Megaspeed China smuggling probe and Super Micro inspector lawsuit.",
                        "Material weakness in internal controls disclosed in Dec 9 Form 10-Q.",
                        "S&P Global downgrade to 'AA-' (Negative outlook) on Dec 22, 2026.",
                        "Export Controls Modernization Act (S. 6088) barring advanced AI chip sales to China.",
                    ],
                ),
                ThesisPoint(
                    title="Custom Silicon & Financing Risk",
                    summary="Broadcom ($15.7B Oracle deal), Google TPUs, and AMD are capturing incremental share while **$81.0B** in receivables raises \"circular AI funding\" scrutiny.",
                ),
            ],
            verdict_sentiment="BULLISH",
            verdict_rationale=(
                "Governance headlines and China export bans are largely priced in after a 44% selloff. "
                "With technicals stabilizing near the $118.25 52-week low and MACD turning positive (+2.96), "
                "12-month risk/reward skews heavily upward."
            ),
        ),
        sector_macro=SectorMacroSpec(
            sector_overview="Despite a **38%** pullback in the iShares Semiconductor ETF, leading-edge silicon remains supply-constrained across TSMC CoWoS packaging and HBM4E memory.",
            macro_trends="Restrictive Fed policy (**4.00%–4.25%**) and U.S. export controls (S. 6088 / MATCH Act) create persistent multiple and supply-chain friction.",
            competitive_positioning="NVIDIA maintains the industry's widest full-stack moat through **CUDA** and NVLink as clusters scale beyond 1M+ GPUs.",
            moat_highlights=["CUDA Ecosystem", "NVLink Interconnect", "Rack-Scale AI Factories"],
        ),
        catalyst_watch=CatalystWatchSpec(
            catalysts=[
                CatalystItem(
                    window="0–6 Months",
                    horizon_group="short_term",
                    catalyst="CES 2027 & Q4 FY27 Earnings",
                    what_to_watch="B300 ramp cadence, 2027 order visibility, and gross margin floor.",
                    thesis_impact="Rebuilds institutional confidence in post-China revenue durability.",
                ),
                CatalystItem(
                    window="0–6 Months",
                    horizon_group="short_term",
                    catalyst="10-Q Control Remediation & Testimony",
                    what_to_watch="Audit remediation milestones and CEO testimony before Congress.",
                    thesis_impact="Primary clearing event for the governance valuation discount.",
                ),
                CatalystItem(
                    window="6–12+ Months",
                    horizon_group="long_term",
                    catalyst="2027 Hyperscaler & SpaceX CapEx",
                    what_to_watch="Conversion of SpaceX's reported $250B order and $1.5T+ Big Tech CapEx.",
                    thesis_impact="Validates sustained FY28 earnings power above consensus.",
                ),
            ]
        ),
        closing=ClosingSpec(
            footnotes=[
                FootnoteItem(
                    ref="1",
                    text="Peer EV/EBITDA multiples were unavailable in the source dataset; NVDA run-rate EV/EBITDA (~10×) is implied from Q3 FY27 annualized EBITDA.",
                ),
                FootnoteItem(
                    ref="2",
                    text="Granular Form 4 open-market schedules for non-CEO executives were unavailable in the source feed.",
                ),
            ],
            sources=[
                "BarrenWuffet's Research data pipeline",
                "NVIDIA Q3 FY27 Form 10-Q & FY26 filings",
            ],
        ),
    )


# --- 1. Schema validation & normalizers (Gemini REST & OpenRouter strict) ---

def _walk_objects(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk_objects(v)
    elif isinstance(node, list):
        for item in node:
            yield from _walk_objects(item)


def test_gemini_schema_inlines_defs_and_strips_unsupported_keywords():
    schema = to_gemini_schema()
    serialized = json.dumps(schema)
    assert "$defs" not in serialized
    assert "$ref" not in serialized
    for obj in _walk_objects(schema):
        if "type" in obj or "properties" in obj or "items" in obj:
            assert "default" not in obj
            assert "title" not in obj
            assert "additionalProperties" not in obj
    # Optional cover fields should allow null
    cover_props = schema["properties"]["cover"]["properties"]
    assert "null" in cover_props["exchange"]["type"]
    assert "null" in cover_props["sector_tag"]["type"]
    assert "null" in cover_props["price_as_of"]["type"]


def test_openrouter_schema_enforces_strict_mode_on_all_objects():
    schema = to_openrouter_schema()
    serialized = json.dumps(schema)
    assert "$defs" not in serialized
    assert "$ref" not in serialized
    object_count = 0
    for obj in _walk_objects(schema):
        if obj.get("type") == "object" and isinstance(obj.get("properties"), dict):
            object_count += 1
            assert obj.get("additionalProperties") is False
            assert set(obj.get("required", [])) == set(obj["properties"].keys())
    assert object_count >= 12


def test_cover_rating_and_verdict_normalization():
    spec = _sample_nvda_spec()
    assert spec.cover.rating == "BUY"
    assert spec.thesis_validation.verdict_sentiment == "BULLISH"

    c_sell = CoverSpec(ticker="abc", rating="Strong Sell")
    assert c_sell.ticker == "ABC"
    assert c_sell.rating == "SELL"

    tv = ThesisValidationSpec(verdict_sentiment="bearish", verdict_rationale="Margin compression.")
    assert tv.verdict_sentiment == "BEARISH"


# --- 2. Optional CoverSpec metadata & Zero-New-Facts grounding check --------

def test_optional_cover_fields_degrade_cleanly_without_duplicate_ticker():
    spec = _sample_nvda_spec()
    spec.cover.exchange = None
    spec.cover.company_name = None
    spec.cover.sector_tag = None
    spec.cover.price_as_of = None
    html = render_report_html(spec, report_date="31 DECEMBER 2026")
    # Should NOT render an identity-pill duplicating bare NVDA above the H1 NVDA title
    assert 'class="identity-pill"' not in html
    assert '<h1 class="cover-title">NVDA</h1>' in html


def test_deterministic_ticker_meta_fills_missing_cover_fields():
    spec = _sample_nvda_spec()
    spec.cover.exchange = None
    spec.cover.company_name = None
    spec.cover.sector_tag = None
    spec.cover.implied_upside = None
    updated = _apply_ticker_meta_and_defaults(
        spec,
        "NVDA",
        {"exchange": "nasdaq", "company_name": "NVIDIA Corporation", "sector": "Technology", "industry": "Semiconductors"},
    )
    assert updated.cover.exchange == "NASDAQ"
    assert updated.cover.company_name == "NVIDIA Corporation"
    assert updated.cover.sector_tag == "Technology / Semiconductors"
    assert updated.cover.implied_upside == "+42.7%"


def test_verify_numbers_in_source_passes_grounded_and_flags_hallucinations():
    md_source = (
        "Current Stock Price: $136.67. Expected Stock Price: $195.00.\n"
        "Forward P/E 8.17x, Trailing P/E 14.49x, P/S 8.95x, P/FCF 21.76x, P/B 12.17x.\n"
        "FY26 revenue $215.94B, gross margin 71.07%, operating margin 60.38%, FCF $96.58B, buybacks $40.09B.\n"
        "Q3 FY27 revenue $115.84B, GAAP gross margin 74.82%, non-GAAP 74.9%, TTM gross margin 74.92%, "
        "operating margin 66.92%, TTM operating margin 66.08%, FCF $43,777M, buybacks $22.12B.\n"
        "Cash & marketable securities $97.73B, long-term debt $32.37B, net receivables $81.03B (from $38.47B), "
        "inventory $39.72B, Debt/Equity 0.15x.\n"
        "Institutional ownership 72.91%, insider ownership 3.78%, short interest 1.59%.\n"
        "Peers: Micron ~4x, Qualcomm ~17x, AMD ~27x-54x.\n"
    )
    spec = _sample_nvda_spec()
    # Notice +42.7% is NOT explicitly in md_source (computed from $136.67 -> $195.00)
    # and $43.78B / $43.8B converts cleanly from $43,777M!
    assert verify_numbers_in_source(spec, md_source) == []

    # Inject a hallucinated target price and verify grounding check catches it
    spec.cover.target_price = "$288.50"
    warnings = verify_numbers_in_source(spec, md_source)
    assert any("288.5" in w for w in warnings)


def test_verify_numbers_in_source_catches_sign_flips():
    spec = _sample_nvda_spec()
    spec.cover.key_stats[0].value = "$500M"
    # Source only has a NEGATIVE $500M -> positive $500M in the spec is a sign flip.
    warnings = verify_numbers_in_source(spec, "Free cash flow was -$500M this year.")
    assert any("cover.key_stats[0]" in w for w in warnings)

    # Negative spec value grounded by prose magnitude ("declined") is allowed.
    spec.cover.key_stats[0].value = "-5.2%"
    warnings = verify_numbers_in_source(spec, "Revenue declined 5.2% year over year.")
    assert not any("cover.key_stats[0]" in w for w in warnings)

    # Matching negative sign on both sides is allowed.
    spec.cover.key_stats[0].value = "-$500M"
    warnings = verify_numbers_in_source(spec, "Free cash flow was -$500M this year.")
    assert not any("cover.key_stats[0]" in w for w in warnings)


# --- 3. Dedicated API keys, provider routing & timeout failover -------------

def test_provider_config_prefers_dedicated_keys_and_routing(monkeypatch):
    monkeypatch.setenv("REPORT_BUILDER_ENABLED", "1")
    monkeypatch.delenv("REPORT_BUILDER_PROVIDER", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "shared-gemini")
    monkeypatch.setenv("GEMINI_REPORT_BUILDER_API_KEY", "legacy-dedicated-gemini")
    monkeypatch.setenv("G_ReportBuilderAPI", "dedicated-g-report-builder")
    monkeypatch.setenv("OR_JuniorResearcherAPI", "shared-or")
    monkeypatch.setenv("OR_ReportBuilderAPI", "dedicated-or")
    monkeypatch.setenv("OPENROUTER_REPORT_BUILDER_MODEL", "nvidia/nemotron-3.5-super-vl:free,openrouter/free")
    monkeypatch.setenv("GEMINI_REPORT_BUILDER_MODEL", "gemini-helium")
    monkeypatch.setenv("REPORT_BUILDER_TIMEOUT_SECONDS", "75")

    cfg = load_provider_config()
    assert cfg.enabled is True
    # Defaults to OpenRouter primary -> Gemini secondary
    assert cfg.primary_provider == "openrouter"
    assert cfg.openrouter_api_key == "dedicated-or"
    assert cfg.gemini_api_key == "dedicated-g-report-builder"
    assert cfg.timeout_seconds == 75.0
    assert _provider_order(cfg) == ["openrouter", "gemini"]


def test_provider_config_falls_back_to_shared_keys(monkeypatch):
    monkeypatch.setenv("REPORT_BUILDER_PROVIDER", "gemini")
    monkeypatch.delenv("G_ReportBuilderAPI", raising=False)
    monkeypatch.delenv("GEMINI_REPORT_BUILDER_API_KEY", raising=False)
    monkeypatch.delenv("OR_ReportBuilderAPI", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "shared-gemini")
    monkeypatch.setenv("OR_JuniorResearcherAPI", "shared-or")

    cfg = load_provider_config()
    assert cfg.gemini_api_key == "shared-gemini"
    assert cfg.openrouter_api_key == "shared-or"
    assert _provider_order(cfg) == ["gemini", "openrouter"]


def test_per_component_gemini_key_precedence(monkeypatch):
    from src.filter.claude_filter import _resolve_gemini_api_key as nf_key
    from scripts.cadbury_bot.composer import _resolve_gemini_api_key as cb_key

    monkeypatch.setenv("GEMINI_API_KEY", "shared-g")
    monkeypatch.delenv("G_NewsFilterAPI", raising=False)
    monkeypatch.delenv("G_CadburySummaryAPI", raising=False)
    assert nf_key() == "shared-g"
    assert cb_key() == "shared-g"

    monkeypatch.setenv("G_NewsFilterAPI", "dedicated-nf")
    monkeypatch.setenv("G_CadburySummaryAPI", "dedicated-cb")
    assert nf_key() == "dedicated-nf"
    assert cb_key() == "dedicated-cb"


def test_build_report_spec_fails_over_on_timeout_and_raises_when_all_fail(monkeypatch):
    calls: list[str] = []
    sample_json = _sample_nvda_spec().model_dump_json()

    class _FakeResp:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    class _FailoverClient:
        def __init__(self, timeout=None):
            self.timeout = timeout

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, json=None):
            calls.append(url)
            if "generativelanguage.googleapis.com" in url:
                raise httpx.ReadTimeout("35s timeout")
            return _FakeResp({"choices": [{"message": {"content": sample_json}}]})

    monkeypatch.setattr(httpx, "Client", _FailoverClient)
    cfg = ProviderConfig(
        enabled=True,
        primary_provider="gemini",
        gemini_api_key="g-key",
        gemini_model="gemini-helium",
        openrouter_api_key="or-key",
        openrouter_model="test/model",
        timeout_seconds=35.0,
    )
    spec, _warnings = build_report_spec("NVDA report $136.67 $195.00", "NVDA", config=cfg)
    assert spec.cover.ticker == "NVDA"
    assert len(calls) == 2
    assert "generativelanguage.googleapis.com" in calls[0]
    assert "openrouter.ai" in calls[1]

    # When both fail, RuntimeError is raised so caller can fall back cleanly
    class _AlwaysTimeoutClient(_FailoverClient):
        def post(self, url, headers=None, json=None):
            raise httpx.ReadTimeout("35s timeout")

    monkeypatch.setattr(httpx, "Client", _AlwaysTimeoutClient)
    with pytest.raises(RuntimeError, match="All Report-Builder providers failed"):
        build_report_spec("NVDA report", "NVDA", config=cfg)


def test_openrouter_free_model_chain_downgrades_strict_schema_and_strips_think(monkeypatch):
    seen_requests: list[tuple[str, str]] = []
    sample_json = _sample_nvda_spec().model_dump_json()

    class _FakeResp:
        def __init__(self, status_code: int, payload=None, text: str = ""):
            self.status_code = status_code
            self._payload = payload or {}
            self.text = text

        def raise_for_status(self):
            if self.status_code >= 400:
                req = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
                raise httpx.HTTPStatusError("err", request=req, response=self)

        def json(self):
            return self._payload

    class _FreeCompatClient:
        def __init__(self, timeout=None):
            self.timeout = timeout

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, json=None):
            model = json["model"]
            fmt_type = json["response_format"]["type"]
            seen_requests.append((model, fmt_type))
            # Model 1 hits 429 rate limit
            if model == "z-ai/glm-5.3:free":
                return _FakeResp(429)
            # Model 2 rejects strict json_schema with 400, then succeeds with json_object + <think> tags
            if model == "google/gemma-4-31b-it:free" and fmt_type == "json_schema":
                return _FakeResp(400)
            return _FakeResp(
                200,
                {"choices": [{"message": {"content": f"<think>extracting</think>\n```json\n{sample_json}\n```"}}]},
            )

    monkeypatch.setattr(httpx, "Client", _FreeCompatClient)
    cfg = ProviderConfig(
        enabled=True,
        primary_provider="openrouter",
        gemini_api_key="",
        gemini_model="gemini-helium",
        openrouter_api_key="or-free-key",
        openrouter_model="z-ai/glm-5.3:free,google/gemma-4-31b-it:free",
        timeout_seconds=35.0,
    )
    spec, _warnings = build_report_spec("NVDA $136.67 $195.00", "NVDA", config=cfg)
    assert spec.cover.ticker == "NVDA"
    assert seen_requests == [
        ("z-ai/glm-5.3:free", "json_schema"),
        ("google/gemma-4-31b-it:free", "json_schema"),
        ("google/gemma-4-31b-it:free", "json_object"),
    ]


# --- 4. Deterministic SVG Chart Edge Cases ----------------------------------

def test_peer_valuation_svg_handles_point_bars_ranges_nm_and_outliers():
    chart = PeerValuationChartSpec(
        title="Peer Forward P/E",
        metric_label="Forward P/E",
        peers=[
            PeerMultipleBar(name="NVDA", is_subject=True, value=8.17, display_label="8.17×"),
            PeerMultipleBar(name="AMD", range_min=27.0, range_max=54.0, display_label="~27×–54×"),
            PeerMultipleBar(name="LossCo", value=-5.0, display_label="N/M"),
            PeerMultipleBar(name="OutlierCo", value=250.0, display_label="250×"),
        ],
    )
    svg = render_peer_valuation_svg(chart)
    assert svg.startswith("<svg")
    assert 'role="img"' in svg
    # Floating range bar (no 0->range_min fill) with end-caps and midpoint marker dot
    assert 'opacity="0.22"' not in svg
    assert "<circle " in svg
    # N/M badge for negative multiple and NO negative rect widths
    assert ">N/M<" in svg
    widths = [float(w) for w in re.findall(r'width="(-?[\d.]+)"', svg)]
    assert all(w >= 0 for w in widths)
    # Outlier broken-bar notch polygon and // marker present
    assert "<polygon " in svg
    assert ">//<" in svg


def test_balance_sheet_svg_renders_cash_vs_debt_and_handles_empty():
    bs = _sample_nvda_spec().fundamentals.balance_sheet_visual
    assert bs is not None
    svg = render_balance_sheet_svg(bs)
    assert svg.startswith("<svg")
    assert "#0F5132" in svg
    assert "NET CASH" in svg
    assert "$97.73B" in svg
    assert "$32.37B" in svg

    empty_bs = BalanceSheetVisualSpec(cash_value=None, debt_value=None)
    assert render_balance_sheet_svg(empty_bs) == ""


# --- 5. Renderer hygiene, brand consistency, WCAG AAA, bold cap, escaping ---

def test_renderer_enforces_brand_aaa_tokens_scrubber_bold_cap_and_escaping():
    spec = _sample_nvda_spec()
    spec.investment_summary.thesis_pillars[0].body = (
        'Trading at **8.17×** forward P/E with **$115.8B** revenue and **74.9%** margin '
        'and "quoted" text. <script>alert("xss")</script>'
    )
    html = render_report_html(spec, report_date="31 DECEMBER 2026")

    # Canonical brand everywhere (never "BARRENWUFFET RESEARCH" missing 'S, and no HTML entity leak in CSS @page)
    assert 'content: "BARRENWUFFET\'S RESEARCH";' in html
    assert "BarrenWuffet\u2019s Research" in html
    assert "BARRENWUFFET RESEARCH" not in html

    # True WCAG AAA hex tokens present
    assert "#0F172A" in html
    assert "#243447" in html
    assert "#1E3A5F" in html
    assert "#475569" in html
    assert "#0F5132" in html
    assert "#78350F" in html
    assert "#991B1B" in html

    # Raw 'Data unavailable' scrubbed to N/A pill
    assert "Data unavailable" not in html
    assert 'class="na-pill">N/A</span>' in html

    # XSS safely escaped
    assert "<script>" not in html
    assert "&lt;script&gt;" in html

    # Bold spam stripped: only 1 <strong> inside that pillar paragraph
    pillar_match = re.search(r'<p class="pillar-body">(.*?)</p>', html, re.DOTALL)
    assert pillar_match is not None
    assert pillar_match.group(1).count("<strong>") == 1

    # Typographic quotes applied
    assert "\u201cquoted\u201d" in pillar_match.group(1)
    assert typographic_quotes('"circular AI funding"') == "\u201ccircular AI funding\u201d"

    # Clickable TOC anchors present
    for i in range(1, 6):
        assert f'href="#sec-0{i}"' in html
        assert f'id="sec-0{i}"' in html

    # Keep-together lead wrapper present & outer bull-bear-grid NOT marked break-inside: avoid
    assert 'class="section-lead"' in html
    bb_css = re.search(r"\.bull-bear-grid\s*\{([^}]*)\}", html)
    assert bb_css is not None
    assert "break-inside" not in bb_css.group(1)


def test_format_prose_html_enforces_single_bold_and_na_pill():
    out = str(format_prose_html("First **10%** then **20%** and Data unavailable."))
    assert out.count("<strong>") == 1
    assert "<strong>10%</strong>" in out
    assert "20%" in out
    assert '<span class="na-pill">N/A</span>' in out
    assert "Data unavailable" not in out


# --- 6. stockdb metadata extraction -----------------------------------------

def test_extract_ticker_meta_parses_raw_data_json():
    db_data = (
        "Summary text\n\nRAW DATA (Use this for fundamental analysis):\n"
        + json.dumps({
            "company_overview": {
                "exchange": "nasdaq",
                "name": "NVIDIA Corporation",
                "sector": "Technology",
                "industry": "Semiconductors",
            }
        })
    )
    meta = extract_ticker_meta(db_data)
    assert meta == {
        "exchange": "NASDAQ",
        "company_name": "NVIDIA Corporation",
        "sector": "Technology / Semiconductors",
    }


# --- 7. End-to-end CLI --from-spec & --fallback paths -----------------------

def test_cli_from_spec_generates_valid_pdf_and_debug_html(tmp_path, monkeypatch):
    monkeypatch.setattr("pdfgenerator.build_report._load_env_files", lambda: None)
    spec_path = tmp_path / "nvda_spec.json"
    out_pdf = tmp_path / "nvda_out.pdf"
    spec_path.write_text(_sample_nvda_spec().model_dump_json(indent=2), encoding="utf-8")

    rc = cli_main([
        "--from-spec", str(spec_path),
        "-o", str(out_pdf),
        "--debug",
    ])
    assert rc == 0
    assert out_pdf.exists()
    pdf_bytes = out_pdf.read_bytes()
    assert pdf_bytes.startswith(b"%PDF-")
    assert len(pdf_bytes) > 20_000
    assert (tmp_path / "report-v2.html").exists()


def test_cli_fallback_to_legacy_renderer_on_agent_failure(tmp_path, monkeypatch):
    monkeypatch.setattr("pdfgenerator.build_report._load_env_files", lambda: None)
    md_path = tmp_path / "BE_report.md"
    out_pdf = tmp_path / "BE_fallback.pdf"
    md_path.write_text(
        "**Stock Ticker / Company Name:** BE / Bloom Energy\n"
        "### 1. Fundamental Analysis\nStrong revenue growth.\n"
        "### 2. Thesis Validation\nFinal Verdict: Bullish.\n"
        "### 3. Sector & Macro View\nPower demand rising.\n"
        "### 4. Catalyst Watch\nUpcoming earnings.\n"
        "### 5. Investment Summary\n- Final Recommendation: Buy\n",
        encoding="utf-8",
    )

    def _boom(*args, **kwargs):
        raise RuntimeError("simulated 35s timeout")

    monkeypatch.setattr("pdfgenerator.build_report.build_report_spec", _boom)
    rc = cli_main([str(md_path), "-o", str(out_pdf), "--ticker", "BE", "--fallback"])
    assert rc == 0
    assert out_pdf.exists()
    assert out_pdf.read_bytes().startswith(b"%PDF-")


# --- 8. Code-review regression tests ----------------------------------------

def test_cover_rating_and_verdict_respect_negation_and_earliest_keyword():
    assert CoverSpec(ticker="NVDA", rating="Hold — would buy below $150").rating == "HOLD"
    assert CoverSpec(ticker="NVDA", rating="Not a buy — Sell on rallies").rating == "SELL"
    assert CoverSpec(ticker="NVDA", rating="Sell (do not hold)").rating == "SELL"

    tv_neutral = ThesisValidationSpec(
        verdict_sentiment="Neutral — not bullish yet", verdict_rationale="Mixed signals."
    )
    assert tv_neutral.verdict_sentiment == "NEUTRAL"

    tv_bear = ThesisValidationSpec(
        verdict_sentiment="Not bullish; bearish near term", verdict_rationale="Margin pressure."
    )
    assert tv_bear.verdict_sentiment == "BEARISH"


def test_balance_sheet_backfill_scales_m_vs_b_units_accurately():
    spec = _sample_nvda_spec()
    bs = spec.fundamentals.balance_sheet_visual
    assert bs is not None
    bs.unit = "$B"
    bs.cash_value = None
    bs.cash_display = "$97.73B"
    bs.debt_value = None
    bs.debt_display = "$850M"

    updated = _apply_ticker_meta_and_defaults(spec, "NVDA")
    assert updated.fundamentals.balance_sheet_visual is not None
    assert updated.fundamentals.balance_sheet_visual.cash_value == pytest.approx(97.73)
    assert updated.fundamentals.balance_sheet_visual.debt_value == pytest.approx(0.85)
    svg = render_balance_sheet_svg(updated.fundamentals.balance_sheet_visual)
    assert "NET CASH" in svg
    assert "NET DEBT" not in svg


def test_deterministic_price_target_backfill_from_md_text():
    spec = _sample_nvda_spec()
    spec.cover.current_price = None
    spec.cover.target_price = None
    spec.cover.price_as_of = None
    spec.cover.implied_upside = None

    md = (
        "## 5. Investment Summary\n"
        "- **Current Stock Price:** $136.67 (Dec 31, 2026 close)\n"
        "- **Expected Stock Price (10–12 Months):** $195.00\n"
    )
    updated = _apply_ticker_meta_and_defaults(spec, "NVDA", md_text=md)
    assert updated.cover.current_price == "$136.67"
    assert updated.cover.target_price == "$195.00"
    assert updated.cover.price_as_of == "Dec 31, 2026 close"
    assert updated.cover.implied_upside == "+42.7%"


def test_build_report_spec_async_downgrades_reasoning_and_strict_without_redundant_retry(monkeypatch):
    import asyncio

    seen: list[tuple[str, str, bool]] = []
    sample_json = _sample_nvda_spec().model_dump_json()

    class _FakeResp:
        def __init__(self, status_code: int, payload=None, text: str = ""):
            self.status_code = status_code
            self._payload = payload or {}
            self.text = text

        def raise_for_status(self):
            if self.status_code >= 400:
                req = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
                raise httpx.HTTPStatusError("err", request=req, response=self)

        def json(self):
            return self._payload

    class _AsyncRetryClient:
        def __init__(self, timeout=None):
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            model = json["model"]
            fmt = json["response_format"]["type"]
            disable_rsn = "reasoning" in json
            seen.append((model, fmt, disable_rsn))
            # Reject reasoning-disable first, then reject strict json_schema, then succeed
            if disable_rsn:
                return _FakeResp(400, text="This model requires reasoning to remain enabled.")
            if fmt == "json_schema":
                return _FakeResp(400, text="json_schema strict mode not supported")
            return _FakeResp(200, {"choices": [{"message": {"content": sample_json}}]})

    monkeypatch.setattr(httpx, "AsyncClient", _AsyncRetryClient)
    cfg = ProviderConfig(
        enabled=True,
        primary_provider="openrouter",
        gemini_api_key="",
        gemini_model="gemini-helium",
        openrouter_api_key="or-key",
        openrouter_model="test/free-reasoning:free",
        timeout_seconds=35.0,
    )
    spec, _warnings = asyncio.run(
        build_report_spec_async("NVDA $136.67 $195.00", "NVDA", config=cfg)
    )
    assert spec.cover.ticker == "NVDA"
    # Exactly 3 attempts (never re-enables disable_reasoning after it was rejected)
    assert seen == [
        ("test/free-reasoning:free", "json_schema", True),
        ("test/free-reasoning:free", "json_schema", False),
        ("test/free-reasoning:free", "json_object", False),
    ]


def test_renderer_normalizes_columns_footnotes_and_strips_css_newlines():
    spec = _sample_nvda_spec()
    assert spec.fundamentals.financial_table is not None
    spec.fundamentals.financial_table.columns = ["/period", "/metric", "FY26", "Q3 FY27", "TTM"]
    assert _normalize_financial_table_columns(spec) == ["FY26", "Q3 FY27", "TTM"]

    # Also handles LLM omitting 'Metric' completely (never shifts left or fabricates 'Period 3')
    spec.fundamentals.financial_table.columns = ["FY26", "Q3 FY27", "TTM"]
    assert _normalize_financial_table_columns(spec) == ["FY26", "Q3 FY27", "TTM"]

    spec.closing.footnotes = [
        FootnoteItem(ref=",", text="First note"),
        FootnoteItem(ref="2.", text="Second note"),
    ]
    assert _normalize_footnotes(spec.closing.footnotes) == [
        {"ref": "1", "text": "First note"},
        {"ref": "2", "text": "Second note"},
    ]

    spec.cover.report_date = "31 DEC 2026\n} body { display: none; }"
    html = render_report_html(spec)
    top_right = re.search(r"@top-right\s*\{[^}]*content:\s*\"([^\"]*)\"", html)
    assert top_right is not None
    assert "\n" not in top_right.group(1)
    assert "\r" not in top_right.group(1)


def test_report_builder_enabled_flag_handles_false_off_and_no(monkeypatch):
    for val in ("0", "false", "False", "no", "off"):
        monkeypatch.setenv("REPORT_BUILDER_ENABLED", val)
        assert load_provider_config().enabled is False
    monkeypatch.setenv("REPORT_BUILDER_ENABLED", "1")
    assert load_provider_config().enabled is True


# --- 9. v2.1 design-review regression tests ---------------------------------

def test_v21_exhibit1_headers_never_shift_and_missing_cells_use_muted_dash():
    spec = _sample_nvda_spec()
    assert spec.fundamentals.financial_table is not None
    spec.fundamentals.financial_table.columns = ["FY26", "Q3 FY27", "TTM"]
    html = render_report_html(spec, report_date="JANUARY 1, 2027")

    assert '<th class="col-metric">Metric</th>' in html
    assert "PERIOD 3" not in html.upper()
    assert 'class="na-dash"' in html
    assert "As of January 1, 2027" in html


def test_v21_dedupes_repeated_section_leads_prunes_orphan_footnotes_and_strips_blockquote():
    spec = _sample_nvda_spec()
    # Duplicate Sector lead == Sector Overview
    spec.sector_macro.lead_summary = spec.sector_macro.sector_overview
    # Duplicate Thesis lead == Investment Summary lead
    spec.thesis_validation.lead_summary = spec.investment_summary.lead_summary
    # Raw Markdown '> ' prefix + run-in label in 2.1
    spec.fundamentals.subsections[0].paragraphs = [
        "> Explosive Top-Line Scale: Revenue reached **$115.84B** in Q3 FY27."
    ]
    # Unreferenced orphan Footnote [3] + circular self-citation source
    spec.closing.footnotes.append(
        FootnoteItem(ref="3", text="Orphan footnote claiming ownership numbers were missing.")
    )
    spec.closing.sources = ["BarrenWuffet's Research — Equity Research Report: NVIDIA Corp (NASDAQ: NVDA)"]

    html = render_report_html(spec, report_date="JANUARY 1, 2027")

    # Sector overview text appears only once (not duplicated in lead + 4.1)
    assert html.count("iShares Semiconductor ETF") == 1
    # Thesis lead dropped because it duplicated Investment Summary lead
    assert html.count("hyper-scale AI revenue growth") == 1
    # Raw '> ' stripped and run-in label bolded
    assert "&gt; Explosive" not in html
    assert '<strong class="lead-in">Explosive Top-Line Scale:</strong>' in html
    # Orphan footnote [3] pruned while cited [1] and [2] remain
    assert "[1]" in html
    assert "[2]" in html
    assert "Orphan footnote" not in html
    # Circular self-citation replaced with concrete default sources
    assert "Equity Research Report: NVIDIA Corp" not in html
    assert "SEC filings" in html


def test_v21_ownership_backfill_and_chart_axis_and_prior_value_polish():
    spec = _sample_nvda_spec()
    assert spec.fundamentals.ownership is not None
    spec.fundamentals.ownership.institutional_pct = None
    spec.fundamentals.ownership.insider_pct = None
    spec.fundamentals.ownership.short_interest_pct = None
    spec.fundamentals.ownership.recent_activity_summary = (
        "Insider ownership stands at 3.78%, with institutional ownership at 72.91% "
        "and a low short float of 1.59%."
    )
    updated = _apply_ticker_meta_and_defaults(spec, "NVDA")
    assert updated.fundamentals.ownership is not None
    assert updated.fundamentals.ownership.institutional_pct == "72.91%"
    assert updated.fundamentals.ownership.insider_pct == "3.78%"
    assert updated.fundamentals.ownership.short_interest_pct == "1.59%"

    # Exhibit 3: $97.73B should cap at $100B (not $125B)
    assert updated.fundamentals.balance_sheet_visual is not None
    bs_svg = render_balance_sheet_svg(updated.fundamentals.balance_sheet_visual)
    assert "$100B" in bs_svg
    assert "$125B" not in bs_svg

    # Exhibit 2: fiscal-year offset normalized on X-axis
    assert updated.fundamentals.peer_valuation_chart is not None
    updated.fundamentals.peer_valuation_chart.metric_label = "Forward P/E (FY2027E/NTM)"
    peer_svg = render_peer_valuation_svg(updated.fundamentals.peer_valuation_chart)
    assert "NTM CONSENSUS" in peer_svg
    assert "FY2027E" not in peer_svg

    # Working Capital Watch avoids accounting parentheses around prior baseline
    updated.fundamentals.balance_sheet_visual.watch_items[0].prior_value = "$38.47B"
    html = render_report_html(updated, report_date="JANUARY 1, 2027")
    assert "($38.47B)" not in html
    assert "vs. $38.47B" in html
    # Catalyst table uses horizon group rows
    assert 'class="catalyst-group-row"' in html
