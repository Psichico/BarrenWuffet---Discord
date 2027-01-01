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
_LEADING_MD_PREFIX_RE = re.compile(r"^(?:>\s*|[-*•]\s+)+")
_RUN_IN_LEAD_RE = re.compile(r"^([A-Z][A-Za-z0-9&/\-–— ]{2,55}:)\s+(.+)$", re.DOTALL)
_WORD_TOKEN_RE = re.compile(r"[a-z0-9]+")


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
    """Safely escapes prose text, strips stray Markdown blockquote/bullet prefixes,
    styles run-in lead-in labels, applies typographic quotes, allows up to `max_bold`
    **bolded** spans, and styles standalone N/A tokens as accessible inline pills."""
    if not text:
        return Markup("")

    raw = _LEADING_MD_PREFIX_RE.sub("", _strip_stray_leading_slash(str(text))).strip()
    cleaned = typographic_quotes(scrub_data_unavailable(raw))
    # Escape all raw HTML first so LLM content can never inject tags or scripts
    escaped = html_lib.escape(cleaned, quote=False)

    # Style run-in lead-in labels like "Explosive Top-Line Scale: ..." cleanly
    lead_prefix = ""
    lead_match = _RUN_IN_LEAD_RE.match(escaped)
    if lead_match and "**" not in lead_match.group(1) and "." not in lead_match.group(1):
        lead_prefix = f'<strong class="lead-in">{lead_match.group(1)}</strong> '
        escaped = lead_match.group(2)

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
    return Markup(lead_prefix + rendered)


def format_cell_html(text: str) -> Markup:
    """Formats a metric card cell safely with typographic quotes and N/A pill styling."""
    if text is None or not str(text).strip():
        return Markup('<span class="na-pill">N/A</span>')
    cleaned = typographic_quotes(scrub_data_unavailable(_strip_stray_leading_slash(str(text))))
    if cleaned.upper() in ("N/A", "N/M"):
        return Markup(f'<span class="na-pill">{html_lib.escape(cleaned.upper())}</span>')
    escaped = html_lib.escape(cleaned, quote=False)
    escaped = _NA_TOKEN_RE.sub('<span class="na-pill">N/A</span>', escaped)
    return Markup(escaped)


def format_table_cell_html(text: str) -> Markup:
    """Formats a financial table cell, using a quiet muted em-dash for missing values
    so N/A chips do not visually dominate dense multi-period tables."""
    if text is None or not str(text).strip():
        return Markup('<span class="na-dash" aria-label="Not available">—</span>')
    cleaned = typographic_quotes(scrub_data_unavailable(_strip_stray_leading_slash(str(text))))
    if cleaned.upper() in ("N/A", "N/M", "-", "—"):
        return Markup('<span class="na-dash" aria-label="Not available">—</span>')
    escaped = html_lib.escape(cleaned, quote=False)
    return Markup(escaped)


def format_prior_value(text: str) -> str:
    """Formats a working-capital prior baseline without accounting parentheses
    (which denote negative values in financial statements)."""
    if not text:
        return ""
    s = format_plain_text(text).strip()
    if s.startswith("(") and s.endswith(")"):
        s = s[1:-1].strip()
    if re.match(r"^(?:vs\.?|up\s+from|down\s+from|from)\b", s, re.IGNORECASE):
        return s
    return f"vs. {s}"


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
    """Returns ONLY the period column headers aligned 1:1 with `row.values` (template
    always renders hardcoded 'Metric' as cell 0). Strips any leading 'Metric'/'Period'
    label column emitted by the LLM so period headers can never shift left."""
    ft = spec.fundamentals.financial_table
    if not ft or not ft.rows:
        return []

    max_vals = max((len(r.values) for r in ft.rows), default=0)
    if max_vals == 0:
        return []

    cleaned = [_strip_stray_leading_slash(c) for c in ft.columns if str(c).strip()]
    label_headers = {"metric", "measure", "line item", "period", "item", "category", "label"}
    while len(cleaned) > max_vals and cleaned[0].lower() in label_headers:
        cleaned = cleaned[1:]
    # Also strip a leading 'Metric' even if len == max_vals + 1 was already handled above
    if cleaned and cleaned[0].lower() in ("metric", "measure", "line item") and len(cleaned) > 1:
        cleaned = cleaned[1:]

    if len(cleaned) > max_vals:
        cleaned = cleaned[:max_vals]
    elif len(cleaned) < max_vals:
        while len(cleaned) < max_vals:
            cleaned.append(f"Period {len(cleaned) + 1}")
    return cleaned


def _word_overlap(a: Optional[str], b: Optional[str]) -> float:
    """Computes word-set containment overlap between two strings (0.0 to 1.0)."""
    if not a or not b:
        return 0.0
    wa = set(_WORD_TOKEN_RE.findall(a.lower()))
    wb = set(_WORD_TOKEN_RE.findall(b.lower()))
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / min(len(wa), len(wb))


def _dedup_lead(candidate: Optional[str], *against: Optional[str], threshold: float = 0.60) -> Optional[str]:
    """Drops a section lead paragraph if it duplicates any reference paragraph."""
    if not candidate or not candidate.strip():
        return None
    for ref in against:
        if ref and _word_overlap(candidate, ref) >= threshold:
            return None
    return candidate


def _collect_referenced_footnote_refs(spec: ReportSpec) -> set[str]:
    """Collects all footnote ref IDs actually cited by structured fields or inline [n] tags."""
    refs: set[str] = set()
    for mult in spec.fundamentals.valuation_multiples:
        if mult.footnote_ref:
            clean = re.sub(r"[^A-Za-z0-9]", "", str(mult.footnote_ref))
            if clean:
                refs.add(clean)
    if spec.fundamentals.ownership and spec.fundamentals.ownership.missing_data_footnote_ref:
        clean = re.sub(r"[^A-Za-z0-9]", "", str(spec.fundamentals.ownership.missing_data_footnote_ref))
        if clean:
            refs.add(clean)
    return refs


def _normalize_footnotes(raw_footnotes, referenced_refs: Optional[set[str]] = None) -> list[dict[str, str]]:
    """Normalizes footnote refs to clean alphanumeric strings and prunes unreferenced orphans."""
    out: list[dict[str, str]] = []
    for idx, fn in enumerate(raw_footnotes or [], start=1):
        ref_clean = re.sub(r"[^A-Za-z0-9]", "", str(fn.ref or ""))
        if not ref_clean:
            ref_clean = str(idx)
        text_clean = str(fn.text or "").strip()
        if not text_clean:
            continue
        if referenced_refs is not None and ref_clean not in referenced_refs:
            continue
        out.append({"ref": ref_clean, "text": text_clean})
    return out


def _clean_sources(raw_sources: list[str], ticker: str) -> list[str]:
    """Removes circular self-citations (citing the report itself) and supplies defaults."""
    cleaned: list[str] = []
    for src in raw_sources or []:
        s = str(src or "").strip()
        if not s:
            continue
        if re.search(r"equity\s+research\s+report\s*:", s, re.IGNORECASE):
            continue
        cleaned.append(s)
    if not cleaned:
        return [
            f"{CANONICAL_BRAND_NAME} data pipeline (stockdb)",
            f"{ticker.upper()} SEC filings (Form 10-K / 10-Q) & earnings releases",
        ]
    return cleaned


def _format_title_date(raw_date: str) -> str:
    """Converts 'JANUARY 1, 2027' or '31 DECEMBER 2026' into clean title case."""
    s = str(raw_date or "").strip()
    if not s:
        return ""
    return re.sub(r"[A-Za-z]+", lambda m: m.group(0).capitalize(), s)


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
    env.filters["table_cell"] = format_table_cell_html
    env.filters["prior"] = format_prior_value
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
    date_title_display = _format_title_date(date_display)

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
    referenced_fn_refs = _collect_referenced_footnote_refs(spec)
    footnotes = _normalize_footnotes(spec.closing.footnotes, referenced_refs=referenced_fn_refs)
    financial_table_columns = _normalize_financial_table_columns(spec)
    rating_defs = (
        spec.closing.rating_definitions
        if len(spec.closing.rating_definitions) >= 3
        else DEFAULT_RATING_DEFINITIONS
    )
    sources = _clean_sources(spec.closing.sources, spec.cover.ticker)
    disclaimer = spec.closing.disclaimer.strip() if spec.closing.disclaimer else DEFAULT_DISCLAIMER
    if CANONICAL_BRAND_NAME.lower() not in disclaimer.lower():
        disclaimer = f"{CANONICAL_BRAND_NAME}: {disclaimer}"

    # Deterministic fuzzy-dedup of section lead paragraphs
    first_sub_para = (
        spec.fundamentals.subsections[0].paragraphs[0]
        if spec.fundamentals.subsections and spec.fundamentals.subsections[0].paragraphs
        else None
    )
    fundamentals_lead = _dedup_lead(spec.fundamentals.lead_summary, first_sub_para)
    thesis_lead = _dedup_lead(
        spec.thesis_validation.lead_summary,
        spec.investment_summary.lead_summary,
        spec.thesis_validation.verdict_rationale,
    )
    sector_lead = _dedup_lead(spec.sector_macro.lead_summary, spec.sector_macro.sector_overview)

    # Group catalysts by horizon while preserving order so repeated window badges don't clutter the table
    catalyst_groups: list[dict] = []
    for cat in spec.catalyst_watch.catalysts:
        group_key = (cat.horizon_group, cat.window.strip())
        if not catalyst_groups or catalyst_groups[-1]["key"] != group_key:
            catalyst_groups.append(
                {
                    "key": group_key,
                    "horizon_group": cat.horizon_group,
                    "window": cat.window,
                    "items": [cat],
                }
            )
        else:
            catalyst_groups[-1]["items"].append(cat)

    return template.render(
        spec=spec,
        brand_name=CANONICAL_BRAND_NAME,
        brand_upper=CANONICAL_BRAND_UPPER,
        doc_title=doc_title,
        date_display=date_display,
        date_title_display=date_title_display,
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
        fundamentals_lead=fundamentals_lead,
        thesis_lead=thesis_lead,
        sector_lead=sector_lead,
        catalyst_groups=catalyst_groups,
        peer_chart_svg=peer_chart_svg,
        balance_sheet_svg=balance_sheet_svg,
        rating_defs=rating_defs,
        sources=sources,
        disclaimer=disclaimer,
    )
