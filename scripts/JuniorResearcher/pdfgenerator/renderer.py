"""Jinja2 HTML renderer for institutional BarrenWuffet's Research v2 reports.

Combines a validated ReportSpec with pure-Python inline SVG exhibits and
safe typography helpers (typographic quotes, single-bold prose rendering,
styled N/A pills, and strict HTML escaping).
"""

from __future__ import annotations

import functools
import html as html_lib
import re
from datetime import datetime
from pathlib import Path
from typing import Optional

from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup

from pdfgenerator.charts import render_balance_sheet_svg, render_peer_valuation_svg
from pdfgenerator.schema import (
    CANONICAL_BRAND_NAME,
    CANONICAL_BRAND_UPPER,
    DEFAULT_DISCLAIMER,
    RatingDefinition,
    ReportSpec,
    TocItem,
)

RESOURCES_DIR = Path(__file__).parent / "resources"
TEMPLATE_V2_NAME = "investor-report-v2.html"

DEFAULT_TOC_ITEMS = [
    TocItem(
        section_id="sec-01",
        number="01",
        title="Investment Summary",
        scope="Core thesis pillars, valuation anchor & conviction drivers",
    ),
    TocItem(
        section_id="sec-02",
        number="02",
        title="Fundamental Analysis",
        scope="Multi-period financials, peer valuation, liquidity & ownership",
    ),
    TocItem(
        section_id="sec-03",
        number="03",
        title="Thesis Validation",
        scope="Bull vs. bear evidence matrix and directional verdict",
    ),
    TocItem(
        section_id="sec-04",
        number="04",
        title="Sector & Macro View",
        scope="Industry cycle, macro backdrop & competitive moat",
    ),
    TocItem(
        section_id="sec-05",
        number="05",
        title="Catalyst Watch",
        scope="Near-term clearing events & long-term value drivers",
    ),
]

DEFAULT_RATING_DEFINITIONS = [
    RatingDefinition(
        rating="BUY",
        definition="Expected total return meaningfully exceeds risk-adjusted hurdle over the stated horizon.",
    ),
    RatingDefinition(
        rating="HOLD",
        definition="Risk/reward appears balanced; expected return roughly tracks sector benchmark.",
    ),
    RatingDefinition(
        rating="SELL",
        definition="Downside risk or valuation compression outweighs fundamental upside over the stated horizon.",
    ),
]

_DATA_UNAVAILABLE_RE = re.compile(r"\bData\s+unavailable\b", re.IGNORECASE)
_BOLD_SPAN_RE = re.compile(r"\*\*([^*]+?)\*\*")
_NA_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9/])N/A(?![A-Za-z0-9/])")


def typographic_quotes(text: str) -> str:
    """Converts straight double/single quotes and double hyphens to typographic punctuation."""
    if not text:
        return ""
    s = str(text)
    # Replace -- with em-dash (outside HTML tags, since input is plain text)
    s = re.sub(r"\s--\s", " — ", s)
    # Opening double quote: at start or after whitespace / opening bracket / em-dash
    s = re.sub(r'(^|[\s(\[—–/])"', r"\1" + "\u201c", s)
    # Remaining double quotes -> closing
    s = s.replace('"', "\u201d")
    # Apostrophes / contractions between letters or before digits ('26)
    s = re.sub(r"(?<=[A-Za-z0-9])'(?=[A-Za-z0-9])", "\u2019", s)
    # Opening single quote
    s = re.sub(r"(^|[\s(\[—–])'", r"\1" + "\u2018", s)
    # Remaining single quotes -> closing
    s = s.replace("'", "\u2019")
    return s


def scrub_data_unavailable(text: str) -> str:
    """Replaces raw 'Data unavailable' literals with clean 'N/A'."""
    if not text:
        return ""
    return _DATA_UNAVAILABLE_RE.sub("N/A", str(text))


def _strip_stray_leading_slash(text: str) -> str:
    """Removes stray leading '/' artifacts sometimes emitted by free LLMs (e.g. '/Metric')."""
    if not text:
        return ""
    s = str(text).strip()
    if s.startswith("/") and not s.startswith("//"):
        return s[1:].lstrip()
    return s


def format_prose_html(text: str, *, max_bold: int = 1) -> Markup:
    """Safely escapes prose text, applies typographic quotes, allows up to `max_bold`
    **bolded** spans, and styles standalone N/A tokens as accessible inline pills."""
    if not text:
        return Markup("")

    cleaned = typographic_quotes(scrub_data_unavailable(_strip_stray_leading_slash(str(text))))
    # Escape all raw HTML first so LLM content can never inject tags or scripts
    escaped = html_lib.escape(cleaned, quote=False)

    # Convert **...** to <strong>...</strong>, capping bold spans at `max_bold`
    bold_count = 0

    def _replace_bold(match: re.Match) -> str:
        nonlocal bold_count
        inner = match.group(1)
        if bold_count < max_bold:
            bold_count += 1
            return f"<strong>{inner}</strong>"
        return inner

    rendered = _BOLD_SPAN_RE.sub(_replace_bold, escaped)
    # Remove any stray unmatched **
    rendered = rendered.replace("**", "")
    # Style standalone N/A tokens cleanly
    rendered = _NA_TOKEN_RE.sub('<span class="na-pill">N/A</span>', rendered)
    return Markup(rendered)


def format_cell_html(text: str) -> Markup:
    """Formats a table or metric cell safely with typographic quotes and N/A pill styling."""
    if text is None or not str(text).strip():
        return Markup('<span class="na-pill">N/A</span>')
    cleaned = typographic_quotes(scrub_data_unavailable(_strip_stray_leading_slash(str(text))))
    if cleaned.upper() in ("N/A", "N/M"):
        return Markup(f'<span class="na-pill">{html_lib.escape(cleaned.upper())}</span>')
    escaped = html_lib.escape(cleaned, quote=False)
    escaped = _NA_TOKEN_RE.sub('<span class="na-pill">N/A</span>', escaped)
    return Markup(escaped)


def format_plain_text(text: str) -> str:
    """Escaped-safe plain text with typographic quotes and scrubbed Data unavailable."""
    if not text:
        return ""
    return typographic_quotes(scrub_data_unavailable(_strip_stray_leading_slash(str(text))))


def _rating_css_class(rating: str) -> str:
    r = (rating or "HOLD").strip().upper()
    if r == "BUY":
        return "buy"
    if r == "SELL":
        return "sell"
    return "hold"


def _verdict_css_class(sentiment: str) -> str:
    s = (sentiment or "NEUTRAL").strip().upper()
    if s == "BULLISH":
        return "bullish"
    if s == "BEARISH":
        return "bearish"
    return "neutral"


def _upside_tone(implied_upside: Optional[str]) -> str:
    if not implied_upside:
        return "neutral"
    val = implied_upside.strip().lower()
    if val.startswith(("-", "−")) or "downside" in val:
        return "negative"
    if val.startswith("+") or "upside" in val:
        return "positive"
    return "neutral"


def _build_cover_identity(spec: ReportSpec) -> tuple[Optional[str], str, str]:
    """Returns (eyebrow_identity, hero_title, running_ticker_label) without duplicating the ticker."""
    ticker = spec.cover.ticker.strip().upper()
    exchange = (spec.cover.exchange or "").strip().upper()
    company = (spec.cover.company_name or "").strip()

    ticker_with_ex = f"{exchange}: {ticker}" if exchange else ticker

    if company and company.upper() != ticker:
        eyebrow_identity: Optional[str] = f"{ticker_with_ex} · {company}"
        hero_title = company
    else:
        # Avoid repeating bare ticker directly above the giant ticker headline
        eyebrow_identity = ticker_with_ex if exchange else None
        hero_title = ticker

    return eyebrow_identity, hero_title, ticker_with_ex


def _normalize_toc_items(raw_items: list[TocItem]) -> list[TocItem]:
    """Ensures TOC always matches the exact rendered section order (#sec-01 .. #sec-05),
    preserving any LLM-provided scope subtitles matched by section title."""
    scope_by_title: dict[str, str] = {}
    for item in raw_items or []:
        key = re.sub(r"[^a-z]+", "", (item.title or "").lower())
        if key and item.scope and item.scope.strip():
            scope_by_title[key] = item.scope.strip()

    normalized: list[TocItem] = []
    for default in DEFAULT_TOC_ITEMS:
        key = re.sub(r"[^a-z]+", "", default.title.lower())
        normalized.append(
            TocItem(
                section_id=default.section_id,
                number=default.number,
                title=default.title,
                scope=scope_by_title.get(key, default.scope),
            )
        )
    return normalized


def _normalize_financial_table_columns(spec: ReportSpec) -> list[str]:
    """Ensures financial_table column headers match `1 + len(row.values)` so misaligned
    LLM headers (e.g. ['/period', '/metric', 'FY26', 'Q3 FY27', 'TTM']) never shift values."""
    ft = spec.fundamentals.financial_table
    if not ft or not ft.rows:
        return list(ft.columns) if ft else []

    max_vals = max((len(r.values) for r in ft.rows), default=0)
    expected = max_vals + 1
    cleaned = [_strip_stray_leading_slash(c) for c in ft.columns]

    # Drop redundant leading 'Period'/'Category' when followed immediately by 'Metric'
    if (
        len(cleaned) == expected + 1
        and cleaned[0].lower() in ("period", "item", "category", "label")
        and cleaned[1].lower() in ("metric", "measure", "line item")
    ):
        cleaned = cleaned[1:]

    if len(cleaned) > expected:
        cleaned = cleaned[:expected]
    elif len(cleaned) < expected:
        while len(cleaned) < expected:
            cleaned.append(f"Period {len(cleaned)}")
    return cleaned


def _normalize_footnotes(raw_footnotes) -> list[dict[str, str]]:
    """Normalizes footnote refs to clean alphanumeric strings (fixing stray ',' or blank refs)."""
    out: list[dict[str, str]] = []
    for idx, fn in enumerate(raw_footnotes or [], start=1):
        ref_clean = re.sub(r"[^A-Za-z0-9]", "", str(fn.ref or ""))
        if not ref_clean:
            ref_clean = str(idx)
        text_clean = str(fn.text or "").strip()
        if text_clean:
            out.append({"ref": ref_clean, "text": text_clean})
    return out


def _sanitize_css_string(text: str) -> str:
    """Strips quotes, backslashes, angle brackets, and control/newline chars for CSS content literals."""
    cleaned = re.sub(r"[\r\n\x00-\x1f]+", " ", str(text or ""))
    return (
        cleaned.replace('"', "'")
        .replace("\\", "")
        .replace("<", "")
        .replace(">", "")
        .strip()
    )


@functools.lru_cache(maxsize=4)
def _cached_jinja_env(resolved_dir: str) -> Environment:
    env = Environment(
        loader=FileSystemLoader(resolved_dir),
        autoescape=select_autoescape(["html", "xml"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters["prose"] = format_prose_html
    env.filters["cell"] = format_cell_html
    env.filters["typo"] = format_plain_text
    return env


def _create_jinja_env(resources_dir: Path = RESOURCES_DIR) -> Environment:
    return _cached_jinja_env(str(Path(resources_dir).resolve()))


def render_report_html(
    spec: ReportSpec,
    *,
    report_date: Optional[str] = None,
    resources_dir: Path = RESOURCES_DIR,
) -> str:
    """Renders a validated ReportSpec into institutional v2 HTML ready for Chromium PDF export."""
    env = _create_jinja_env(resources_dir)
    template = env.get_template(TEMPLATE_V2_NAME)

    date_display = (
        (report_date or spec.cover.report_date or datetime.now().strftime("%d %B %Y"))
        .strip()
        .upper()
    )

    eyebrow_identity, hero_title, ticker_with_ex = _build_cover_identity(spec)

    # Safe CSS string literals for @page margin boxes (HTML entities are NOT decoded inside CSS content:"...")
    running_header_right = _sanitize_css_string(f"{ticker_with_ex}  ·  {date_display}")
    css_brand_upper = Markup(_sanitize_css_string(CANONICAL_BRAND_UPPER))
    css_running_header_right = Markup(running_header_right)

    doc_title_entity = (
        f"{spec.cover.ticker} ({spec.cover.company_name})"
        if spec.cover.company_name and spec.cover.company_name.upper() != spec.cover.ticker
        else spec.cover.ticker
    )
    doc_title = f"{doc_title_entity} — {spec.cover.subtitle} ({date_display})"

    # Inline SVG exhibits (Markup-wrapped because SVG is deterministic & HTML-escaped internally)
    peer_chart_svg = ""
    if spec.fundamentals.peer_valuation_chart and spec.fundamentals.peer_valuation_chart.peers:
        peer_chart_svg = Markup(render_peer_valuation_svg(spec.fundamentals.peer_valuation_chart))

    balance_sheet_svg = ""
    if spec.fundamentals.balance_sheet_visual:
        svg_str = render_balance_sheet_svg(spec.fundamentals.balance_sheet_visual)
        if svg_str:
            balance_sheet_svg = Markup(svg_str)

    toc_items = _normalize_toc_items(spec.cover.toc_items)
    footnotes = _normalize_footnotes(spec.closing.footnotes)
    financial_table_columns = _normalize_financial_table_columns(spec)
    rating_defs = (
        spec.closing.rating_definitions
        if len(spec.closing.rating_definitions) >= 3
        else DEFAULT_RATING_DEFINITIONS
    )
    sources = (
        spec.closing.sources
        if spec.closing.sources
        else [f"{CANONICAL_BRAND_NAME} data pipeline", "Company SEC filings & earnings releases"]
    )
    disclaimer = spec.closing.disclaimer.strip() if spec.closing.disclaimer else DEFAULT_DISCLAIMER
    if CANONICAL_BRAND_NAME.lower() not in disclaimer.lower():
        disclaimer = f"{CANONICAL_BRAND_NAME}: {disclaimer}"

    return template.render(
        spec=spec,
        brand_name=CANONICAL_BRAND_NAME,
        brand_upper=CANONICAL_BRAND_UPPER,
        doc_title=doc_title,
        date_display=date_display,
        eyebrow_identity=eyebrow_identity,
        hero_title=hero_title,
        ticker_with_ex=ticker_with_ex,
        running_header_right=running_header_right,
        css_brand_upper=css_brand_upper,
        css_running_header_right=css_running_header_right,
        rating_class=_rating_css_class(spec.cover.rating),
        verdict_class=_verdict_css_class(spec.thesis_validation.verdict_sentiment),
        upside_tone=_upside_tone(spec.cover.implied_upside),
        toc_items=toc_items,
        footnotes=footnotes,
        financial_table_columns=financial_table_columns,
        peer_chart_svg=peer_chart_svg,
        balance_sheet_svg=balance_sheet_svg,
        rating_defs=rating_defs,
        sources=sources,
        disclaimer=disclaimer,
    )
