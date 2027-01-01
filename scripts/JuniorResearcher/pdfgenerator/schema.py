"""Pydantic v2 ReportSpec schema and LLM JSON Schema normalizers.

Defines the structured contract between the Report-Builder Agent (LLM) and the
deterministic Jinja2 + inline-SVG HTML/PDF renderer.
"""

from __future__ import annotations

import copy
import functools
import re
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


RATING_KEYWORDS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bstrong\s+buy\b|\baccumulate\b|\bbuy\b|\bbullish\b", re.IGNORECASE), "Buy"),
    (re.compile(r"\breduce\b|\btrim\b|\bsell\b|\bbearish\b", re.IGNORECASE), "Sell"),
    (re.compile(r"\bhold\b|\bneutral\b", re.IGNORECASE), "Hold"),
]

_VERDICT_KEYWORDS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bbullish\b|\bstrong\s+buy\b|\bbuy\b|\baccumulate\b", re.IGNORECASE), "BULLISH"),
    (re.compile(r"\bbearish\b|\bstrong\s+sell\b|\bsell\b|\breduce\b|\btrim\b", re.IGNORECASE), "BEARISH"),
    (re.compile(r"\bneutral\b|\bhold\b|\bmixed\b", re.IGNORECASE), "NEUTRAL"),
]

_NEGATION_PREFIX_RE = re.compile(
    r"(?:\bnot(?:\s+a|\s+an)?|\bno|\bnever|\bavoid|\bdon'?t|\bdo\s+not)\s+$",
    re.IGNORECASE,
)


def _classify_by_keywords(
    text: str, keywords: list[tuple[re.Pattern[str], str]]
) -> Optional[str]:
    """Picks the earliest non-negated keyword match in `text`."""
    best_label: Optional[str] = None
    best_pos: Optional[int] = None
    for pattern, label in keywords:
        for m in pattern.finditer(text):
            prefix = text[max(0, m.start() - 20):m.start()]
            if _NEGATION_PREFIX_RE.search(prefix):
                continue
            if best_pos is None or m.start() < best_pos:
                best_pos = m.start()
                best_label = label
    return best_label


def classify_rating_text(text: str) -> Optional[str]:
    """Maps a short rating phrase (e.g. 'Hold — would buy below $150') to Buy/Sell/Hold."""
    return _classify_by_keywords(str(text or ""), RATING_KEYWORDS)


def classify_verdict_text(text: str) -> Optional[str]:
    """Maps a verdict phrase to BULLISH/BEARISH/NEUTRAL, respecting negation."""
    return _classify_by_keywords(str(text or ""), _VERDICT_KEYWORDS)


CANONICAL_BRAND_NAME = "BarrenWuffet's Research"
CANONICAL_BRAND_UPPER = "BARRENWUFFET'S RESEARCH"

DEFAULT_DISCLAIMER = (
    "This report was prepared by BarrenWuffet's Research for informational and "
    "internal investment-committee research purposes only. It is based on "
    "publicly available filings, market data feeds, and verified research "
    "outputs believed to be reliable, but no guarantee is made as to accuracy "
    "or completeness. Nothing herein constitutes investment advice, a personal "
    "recommendation, or an offer or solicitation to buy or sell any security."
)


class KpiTile(BaseModel):
    """Single metric tile used in the Cover Page Key Stats strip."""

    model_config = ConfigDict(extra="ignore")

    label: str = Field(..., description="Short uppercase-friendly metric label, e.g. 'Forward P/E'.")
    value: str = Field(..., description="Formatted value copied from source, e.g. '8.17×' or '$43.8B'.")
    sublabel: Optional[str] = Field(
        default=None,
        description="Optional short period or comparison context, e.g. 'Q3 FY27' or 'vs. 14.49× Trailing'.",
    )
    tone: Literal["neutral", "positive", "watch", "negative"] = Field(
        default="neutral",
        description="Semantic tone for subtle accenting.",
    )


class TocItem(BaseModel):
    """Clickable cover-page table-of-contents row."""

    model_config = ConfigDict(extra="ignore")

    section_id: str = Field(..., description="HTML anchor id without '#', e.g. 'sec-01'.")
    number: str = Field(..., description="Two-digit section number, e.g. '01'.")
    title: str = Field(..., description="Section heading, e.g. 'Investment Summary'.")
    scope: str = Field(..., description="Concise 4-10 word subtitle describing section scope.")


class CoverSpec(BaseModel):
    """Page 1 institutional cover specification."""

    model_config = ConfigDict(extra="ignore")

    ticker: str = Field(..., description="Ticker symbol in uppercase, e.g. 'NVDA'.")
    exchange: Optional[str] = Field(
        default=None,
        description="Listing exchange if explicitly known or provided in metadata, e.g. 'NASDAQ'.",
    )
    company_name: Optional[str] = Field(
        default=None,
        description="Full legal company name if stated in source or metadata, e.g. 'NVIDIA Corporation'.",
    )
    sector_tag: Optional[str] = Field(
        default=None,
        description="Optional concise sector/industry tag, e.g. 'Semiconductors / AI Infrastructure'.",
    )
    report_date: Optional[str] = Field(
        default=None,
        description="Report date if stated in source; renderer falls back to current date.",
    )
    subtitle: str = Field(
        default="Deep-Dive Equity Research & Recommendation",
        description="Subtitle beneath the company title.",
    )
    rating: Literal["BUY", "HOLD", "SELL"] = Field(
        ...,
        description="Final recommendation mapped strictly to BUY, HOLD, or SELL.",
    )
    current_price: Optional[str] = Field(
        default=None,
        description="Current share price from source, e.g. '$136.67'.",
    )
    price_as_of: Optional[str] = Field(
        default=None,
        description="Optional price timestamp/close date if explicitly present in source.",
    )
    target_price: Optional[str] = Field(
        default=None,
        description="Expected / target share price from source, e.g. '$195.00'.",
    )
    implied_upside: Optional[str] = Field(
        default=None,
        description="Implied upside or downside percentage, e.g. '+42.7%' or '-12.5%'.",
    )
    horizon: str = Field(
        default="10–12 Months",
        description="Expected investment timeframe from source, e.g. '10–12 Months'.",
    )
    conviction: str = Field(
        default="Medium",
        description="Reconciled conviction level, e.g. 'Medium', 'Medium-High', 'High', or 'Low'.",
    )
    conviction_note: Optional[str] = Field(
        default=None,
        description="Single concise sentence reconciling conviction and key risk/volatility factors.",
    )
    key_stats: list[KpiTile] = Field(
        default_factory=list,
        description="Up to 4 headline quantitative KPI tiles for the lower-third cover strip.",
    )
    toc_items: list[TocItem] = Field(
        default_factory=list,
        description="Table of contents entries linking to #sec-01 .. #sec-05.",
    )

    @field_validator("ticker", mode="before")
    @classmethod
    def _normalize_ticker(cls, v: Any) -> str:
        return str(v or "").strip().upper()

    @field_validator("rating", mode="before")
    @classmethod
    def _normalize_rating(cls, v: Any) -> str:
        label = classify_rating_text(str(v or ""))
        return label.upper() if label else "HOLD"


class ThesisPillar(BaseModel):
    """Structured investment summary pillar."""

    model_config = ConfigDict(extra="ignore")

    title: str = Field(..., description="Short pillar title, e.g. 'Mispriced AI Bellwether'.")
    body: str = Field(
        ...,
        description="Concise 1-2 sentence explanation with at most one **bolded** key figure.",
    )
    metric_callout: Optional[str] = Field(
        default=None,
        description="Optional short quantitative badge, e.g. '8.17× Fwd P/E' or '$43.8B Q3 FCF'.",
    )


class InvestmentSummarySpec(BaseModel):
    """Section 01 — Investment Summary."""

    model_config = ConfigDict(extra="ignore")

    lead_summary: Optional[str] = Field(
        default=None,
        description="Optional 1-2 sentence executive takeaway introducing Section 01.",
    )
    thesis_pillars: list[ThesisPillar] = Field(
        default_factory=list,
        description="4-5 parallel thesis pillars summarizing the investment case.",
    )
    valuation_note: Optional[str] = Field(
        default=None,
        description="Optional concise note on price target vs. consensus (if present in source).",
    )


class FinancialRow(BaseModel):
    """Single row in the Fundamentals comparison table."""

    model_config = ConfigDict(extra="ignore")

    metric: str = Field(..., description="Row label, e.g. 'Revenue' or 'GAAP Gross Margin'.")
    values: list[str] = Field(
        ...,
        description="Ordered cell values matching FinancialTableSpec.columns[1:]. Use 'N/A' if missing.",
    )
    highlight: bool = Field(
        default=False,
        description="Highlight key bottom-line rows such as Revenue or Free Cash Flow.",
    )


class FinancialTableSpec(BaseModel):
    """Exhibit: Multi-period financial summary table keeping reporting periods distinct."""

    model_config = ConfigDict(extra="ignore")

    title: str = Field(
        default="Key Financial Performance by Period",
        description="Exhibit title.",
    )
    columns: list[str] = Field(
        ...,
        description="Distinct period column headers (e.g. ['FY26', 'Q3 FY27', 'TTM']); renderer always prepends the 'Metric' label column.",
    )
    rows: list[FinancialRow] = Field(
        default_factory=list,
        description="Financial rows aligned to columns.",
    )
    source_line: Optional[str] = Field(
        default=None,
        description="Attribution line placed beneath the table.",
    )


class ValuationMultipleItem(BaseModel):
    """Compact valuation multiple card/cell replacing raw pipe-delimited text."""

    model_config = ConfigDict(extra="ignore")

    label: str = Field(..., description="Multiple name, e.g. 'Forward P/E' or 'P/FCF'.")
    value: str = Field(..., description="Formatted value, e.g. '8.17×', '~10×', or 'N/A'.")
    footnote_ref: Optional[str] = Field(
        default=None,
        description="Optional footnote number (e.g. '1') explaining unavailable or derived figures.",
    )


class PeerMultipleBar(BaseModel):
    """Single peer bar in the Peer Valuation SVG chart."""

    model_config = ConfigDict(extra="ignore")

    name: str = Field(..., description="Ticker or peer name, e.g. 'NVDA', 'AMD', 'Qualcomm'.")
    is_subject: bool = Field(
        default=False,
        description="True for the report's primary ticker so it receives highlight styling.",
    )
    value: Optional[float] = Field(
        default=None,
        description="Point multiple value (positive float). Leave null if range-only or N/M.",
    )
    range_min: Optional[float] = Field(
        default=None,
        description="Lower bound for a range bar (e.g. 27.0 for AMD ~27x-54x).",
    )
    range_max: Optional[float] = Field(
        default=None,
        description="Upper bound for a range bar (e.g. 54.0 for AMD ~27x-54x).",
    )
    display_label: Optional[str] = Field(
        default=None,
        description="Explicit value label shown beside the bar, e.g. '8.17×', '~27×–54×', or 'N/M'.",
    )
    annotation: Optional[str] = Field(
        default=None,
        description="Optional short parenthetical qualifier, e.g. 'estimate range'.",
    )


class PeerValuationChartSpec(BaseModel):
    """Exhibit: Peer Valuation horizontal bar/range chart."""

    model_config = ConfigDict(extra="ignore")

    title: str = Field(
        default="Peer Valuation Comparison",
        description="Exhibit title, e.g. 'Peer Forward P/E Comparison'.",
    )
    metric_label: str = Field(default="Forward P/E", description="Metric plotted along the X axis.")
    unit_suffix: str = Field(default="×", description="Suffix appended to numeric ticks/labels.")
    peers: list[PeerMultipleBar] = Field(
        default_factory=list,
        description="Ordered list of subject + peer valuation bars.",
    )
    takeaway: Optional[str] = Field(
        default=None,
        description="Optional 1-sentence analytical takeaway under the chart.",
    )
    source_line: Optional[str] = Field(
        default=None,
        description="Source/as-of attribution line.",
    )


class WatchItem(BaseModel):
    """Working-capital or balance-sheet watch callout item."""

    model_config = ConfigDict(extra="ignore")

    label: str = Field(..., description="Watch item name, e.g. 'Net Receivables'.")
    value: str = Field(..., description="Current reported figure, e.g. '$81.03B'.")
    prior_value: Optional[str] = Field(
        default=None,
        description="Prior comparison figure if stated, e.g. 'up from $38.47B (Jan 25, 2026)'.",
    )
    note: Optional[str] = Field(
        default=None,
        description="Short context explaining why this item is flagged.",
    )


class BalanceSheetVisualSpec(BaseModel):
    """Exhibit: Cash/Securities vs. Long-Term Debt bar + Working Capital watch callout."""

    model_config = ConfigDict(extra="ignore")

    title: str = Field(
        default="Balance Sheet Liquidity & Working Capital",
        description="Exhibit title.",
    )
    as_of: Optional[str] = Field(
        default=None,
        description="Balance sheet date if stated in source, e.g. 'As of Oct 25, 2026'.",
    )
    unit: str = Field(default="$B", description="Numeric unit for cash_value and debt_value, e.g. '$B' or '$M'.")
    cash_label: str = Field(default="Cash & Marketable Securities")
    cash_value: Optional[float] = Field(
        default=None,
        description="Numeric value in `unit` (e.g. 97.73 for $97.73B).",
    )
    cash_display: Optional[str] = Field(
        default=None,
        description="Formatted cash value, e.g. '$97.73B'.",
    )
    cash_breakdown: Optional[str] = Field(
        default=None,
        description="Optional breakdown text if stated in source.",
    )
    debt_label: str = Field(default="Long-Term Debt")
    debt_value: Optional[float] = Field(
        default=None,
        description="Numeric value in `unit` (e.g. 32.37 for $32.37B).",
    )
    debt_display: Optional[str] = Field(
        default=None,
        description="Formatted debt value, e.g. '$32.37B'.",
    )
    debt_note: Optional[str] = Field(
        default=None,
        description="Optional lease liability or Debt/Equity note from source.",
    )
    watch_items: list[WatchItem] = Field(
        default_factory=list,
        description="Amber working-capital watch items (e.g. Receivables, Inventory).",
    )
    source_line: Optional[str] = Field(
        default=None,
        description="Attribution line.",
    )


class SubSubBlock(BaseModel):
    """Tier-3 sub-subsection (H3) rendered in mono uppercase slate."""

    model_config = ConfigDict(extra="ignore")

    title: str = Field(..., description="Short sub-subsection label, e.g. 'Cash Generation'.")
    paragraphs: list[str] = Field(
        default_factory=list,
        description="Clean paragraphs with at most one **bolded** figure per paragraph.",
    )
    bullets: list[str] = Field(
        default_factory=list,
        description="Optional parallel bullet items.",
    )


class SubsectionBlock(BaseModel):
    """Tier-2 numbered subsection (H2), e.g. '2.1 Revenue Growth & Margin Trends'."""

    model_config = ConfigDict(extra="ignore")

    title: str = Field(..., description="Subsection title.")
    paragraphs: list[str] = Field(
        default_factory=list,
        description="Introductory or body prose paragraphs (<=1 bolded key figure per paragraph).",
    )
    sub_blocks: list[SubSubBlock] = Field(
        default_factory=list,
        description="Optional H3 child sub-blocks.",
    )


class OwnershipSpec(BaseModel):
    """Insider & institutional ownership summary block."""

    model_config = ConfigDict(extra="ignore")

    institutional_pct: Optional[str] = Field(default=None, description="e.g. '72.91%'.")
    insider_pct: Optional[str] = Field(default=None, description="e.g. '3.78%'.")
    short_interest_pct: Optional[str] = Field(default=None, description="e.g. '1.59% of float'.")
    recent_activity_summary: str = Field(
        ...,
        description="Summary of recent insider transactions; use 'N/A' + footnote instead of raw 'Data unavailable'.",
    )
    missing_data_footnote_ref: Optional[str] = Field(
        default=None,
        description="Optional footnote reference number if granular Form 4 schedules were unavailable.",
    )


class FundamentalsSpec(BaseModel):
    """Section 02 — Fundamental Analysis."""

    model_config = ConfigDict(extra="ignore")

    lead_summary: Optional[str] = Field(
        default=None,
        description="Optional 1-2 sentence opening summary distinct from subsection 2.1 (leave null if exhibits/subsections lead directly).",
    )
    financial_table: Optional[FinancialTableSpec] = Field(
        default=None,
        description="Structured period-separated financial summary table.",
    )
    valuation_multiples: list[ValuationMultipleItem] = Field(
        default_factory=list,
        description="Structured valuation multiples grid replacing raw pipe-separated strings.",
    )
    peer_valuation_chart: Optional[PeerValuationChartSpec] = Field(
        default=None,
        description="Peer valuation bar/range chart data (only when peers exist in source).",
    )
    balance_sheet_visual: Optional[BalanceSheetVisualSpec] = Field(
        default=None,
        description="Cash vs. Debt and working-capital watch visual (only when cash/debt exist in source).",
    )
    subsections: list[SubsectionBlock] = Field(
        default_factory=list,
        description="Numbered fundamental subsections (2.1, 2.2, 2.3...).",
    )
    ownership: Optional[OwnershipSpec] = Field(
        default=None,
        description="Ownership structure and recent insider activity block.",
    )


class ThesisPoint(BaseModel):
    """Single bullish argument or bearish risk card."""

    model_config = ConfigDict(extra="ignore")

    title: str = Field(..., description="Short card heading.")
    summary: str = Field(
        ...,
        description="Concise 1-2 sentence thesis argument or risk overview (<=1 bolded key figure).",
    )
    evidence_bullets: list[str] = Field(
        default_factory=list,
        description="Concise sub-bullets splitting dense multi-factor risks or supporting evidence.",
    )


class ThesisValidationSpec(BaseModel):
    """Section 03 — Thesis Validation (Bull vs. Bear + Final Verdict Band)."""

    model_config = ConfigDict(extra="ignore")

    lead_summary: Optional[str] = Field(
        default=None,
        description="Optional 1-sentence intro kept together with Section 03 header.",
    )
    bull_arguments: list[ThesisPoint] = Field(
        default_factory=list,
        description="Arguments supporting the investment thesis.",
    )
    bear_risks: list[ThesisPoint] = Field(
        default_factory=list,
        description="Counter-arguments and key risks (split run-on risk walls into concise evidence_bullets).",
    )
    verdict_sentiment: Literal["BULLISH", "BEARISH", "NEUTRAL"] = Field(
        ...,
        description="Final thesis verdict sentiment.",
    )
    verdict_rationale: str = Field(
        ...,
        description="Concise justification for the final verdict.",
    )

    @field_validator("verdict_sentiment", mode="before")
    @classmethod
    def _normalize_verdict(cls, v: Any) -> str:
        return classify_verdict_text(str(v or "")) or "NEUTRAL"


class SectorMacroSpec(BaseModel):
    """Section 04 — Sector & Macro View."""

    model_config = ConfigDict(extra="ignore")

    lead_summary: Optional[str] = Field(
        default=None,
        description="Optional 1-sentence framing kept together with Section 04 header.",
    )
    sector_overview: str = Field(..., description="Sector conditions and dynamics.")
    macro_trends: str = Field(..., description="Relevant macroeconomic and geopolitical trends.")
    competitive_positioning: str = Field(..., description="Company moat and competitive positioning.")
    moat_highlights: list[str] = Field(
        default_factory=list,
        description="Optional 2-4 crisp keyword/moat highlights drawn strictly from source.",
    )


class CatalystItem(BaseModel):
    """Single row in the unified Catalyst Watch timeline/table."""

    model_config = ConfigDict(extra="ignore")

    window: str = Field(..., description="Timeframe window, e.g. '0–6 Months' or '6–12+ Months'.")
    horizon_group: Literal["short_term", "long_term"] = Field(
        ...,
        description="Whether this is a short-term or long-term catalyst.",
    )
    catalyst: str = Field(..., description="Concise catalyst title.")
    what_to_watch: str = Field(..., description="Concrete event, filing, or execution milestone to monitor.")
    thesis_impact: str = Field(..., description="Expected impact on valuation, multiple, or growth thesis.")


class CatalystWatchSpec(BaseModel):
    """Section 05 — Catalyst Watch."""

    model_config = ConfigDict(extra="ignore")

    lead_summary: Optional[str] = Field(
        default=None,
        description="Optional 1-sentence intro kept together with Section 05 header.",
    )
    catalysts: list[CatalystItem] = Field(
        default_factory=list,
        description="Unified list of short-term and long-term catalysts rendered in a consistent timeline table.",
    )


class FootnoteItem(BaseModel):
    """Numbered footnote explaining N/A fields or data methodology."""

    model_config = ConfigDict(extra="ignore")

    ref: str = Field(..., description="Short footnote identifier, e.g. '1'.")
    text: str = Field(..., description="Clear explanation of missing/derived data.")


class RatingDefinition(BaseModel):
    """Standard rating definition for the closing colophon."""

    model_config = ConfigDict(extra="ignore")

    rating: str = Field(..., description="'BUY', 'HOLD', or 'SELL'.")
    definition: str = Field(..., description="Concise rating definition over the stated horizon.")


class ClosingSpec(BaseModel):
    """Self-contained closing colophon card (footnotes, rating definitions, sources, disclaimer)."""

    model_config = ConfigDict(extra="ignore")

    footnotes: list[FootnoteItem] = Field(
        default_factory=list,
        description="Footnotes replacing raw 'Data unavailable' strings.",
    )
    rating_definitions: list[RatingDefinition] = Field(
        default_factory=list,
        description="Rating scale definitions (renderer supplies defaults if omitted).",
    )
    sources: list[str] = Field(
        default_factory=list,
        description="Primary data sources cited in the report.",
    )
    disclaimer: str = Field(
        default=DEFAULT_DISCLAIMER,
        description="Canonical BarrenWuffet's Research disclaimer.",
    )


class ReportSpec(BaseModel):
    """Root structured specification for an institutional BarrenWuffet's Research PDF."""

    model_config = ConfigDict(extra="ignore")

    cover: CoverSpec
    investment_summary: InvestmentSummarySpec
    fundamentals: FundamentalsSpec
    thesis_validation: ThesisValidationSpec
    sector_macro: SectorMacroSpec
    catalyst_watch: CatalystWatchSpec
    closing: ClosingSpec = Field(default_factory=ClosingSpec)


# ---------------------------------------------------------------------------
# JSON Schema normalizers for Gemini REST & OpenRouter strict mode
# ---------------------------------------------------------------------------


def _resolve_refs(node: Any, defs: dict[str, Any]) -> Any:
    """Recursively inlines all $ref references against top-level $defs."""
    if isinstance(node, dict):
        if "$ref" in node:
            ref_path = node["$ref"]
            prefix = "#/$defs/"
            if ref_path.startswith(prefix):
                ref_name = ref_path[len(prefix):]
                target = copy.deepcopy(defs[ref_name])
                # Preserve sibling description if the referrer had one
                if "description" in node and "description" not in target:
                    target["description"] = node["description"]
                return _resolve_refs(target, defs)
        return {
            k: _resolve_refs(v, defs)
            for k, v in node.items()
            if k != "$defs"
        }
    if isinstance(node, list):
        return [_resolve_refs(item, defs) for item in node]
    return node


def _normalize_gemini_node(node: Any) -> Any:
    """Cleans a resolved JSON Schema tree for Gemini REST responseJsonSchema.

    - Converts Pydantic v2 nullable anyOf ([<T>, {"type": "null"}]) to
      type-union `["<type>", "null"]` for primitive types or keeps clean anyOf
      for object/array types while stripping unsupported keywords (`title`,
      `default`, `$schema`, `additionalProperties`).
    """
    if isinstance(node, list):
        return [_normalize_gemini_node(item) for item in node]
    if not isinstance(node, dict):
        return node

    # Handle Pydantic v2 Optional[T] -> {"anyOf": [<inner>, {"type": "null"}]}
    if "anyOf" in node and isinstance(node["anyOf"], list):
        branches = [b for b in node["anyOf"] if not (isinstance(b, dict) and b.get("type") == "null")]
        has_null = len(branches) < len(node["anyOf"])
        if has_null and len(branches) == 1:
            inner = _normalize_gemini_node(branches[0])
            if isinstance(inner, dict):
                if "description" in node and "description" not in inner:
                    inner["description"] = node["description"]
                inner_type = inner.get("type")
                if isinstance(inner_type, str):
                    inner["type"] = [inner_type, "null"]
                elif isinstance(inner_type, list) and "null" not in inner_type:
                    inner["type"] = [*inner_type, "null"]
                return inner

    out: dict[str, Any] = {}
    strip_keys = {"title", "default", "$schema", "$defs", "examples", "additionalProperties"}
    for key, val in node.items():
        if key in strip_keys:
            continue
        if key == "properties" and isinstance(val, dict):
            out[key] = {prop: _normalize_gemini_node(sub) for prop, sub in val.items()}
        else:
            out[key] = _normalize_gemini_node(val)
    return out


@functools.lru_cache(maxsize=4)
def _cached_gemini_schema(model_cls: type[BaseModel]) -> dict[str, Any]:
    raw = model_cls.model_json_schema()
    defs = raw.get("$defs", {})
    inlined = _resolve_refs(raw, defs)
    return _normalize_gemini_node(inlined)


def to_gemini_schema(model_cls: type[BaseModel] = ReportSpec) -> dict[str, Any]:
    """Returns an inlined JSON Schema compatible with Gemini REST `responseJsonSchema`."""
    return copy.deepcopy(_cached_gemini_schema(model_cls))


def _normalize_openrouter_node(node: Any) -> Any:
    """Cleans a resolved JSON Schema tree for OpenRouter / OpenAI strict json_schema mode.

    Strict mode requires:
    - No $defs / $ref (inlined)
    - `additionalProperties: false` on every object
    - `required` listing EVERY key present in `properties`
    - No `default` or `title` clutter
    """
    if isinstance(node, list):
        return [_normalize_openrouter_node(item) for item in node]
    if not isinstance(node, dict):
        return node

    out: dict[str, Any] = {}
    strip_keys = {"title", "default", "$schema", "$defs", "examples"}
    for key, val in node.items():
        if key in strip_keys:
            continue
        if key == "properties" and isinstance(val, dict):
            out[key] = {prop: _normalize_openrouter_node(sub) for prop, sub in val.items()}
        else:
            out[key] = _normalize_openrouter_node(val)

    node_type = out.get("type")
    is_object = node_type == "object" or (isinstance(node_type, list) and "object" in node_type)
    if is_object and "properties" in out:
        out["additionalProperties"] = False
        out["required"] = list(out["properties"].keys())

    return out


@functools.lru_cache(maxsize=4)
def _cached_openrouter_schema(model_cls: type[BaseModel]) -> dict[str, Any]:
    raw = model_cls.model_json_schema()
    defs = raw.get("$defs", {})
    inlined = _resolve_refs(raw, defs)
    return _normalize_openrouter_node(inlined)


def to_openrouter_schema(model_cls: type[BaseModel] = ReportSpec) -> dict[str, Any]:
    """Returns an inlined strict JSON Schema compatible with OpenRouter `json_schema` mode."""
    return copy.deepcopy(_cached_openrouter_schema(model_cls))
