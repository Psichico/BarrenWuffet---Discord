"""Dedicated Report-Builder Agent (Markdown -> validated ReportSpec).

Supports dedicated API keys and provider routing (Gemini REST / OpenRouter),
a hard 35-second timeout, strict JSON Schema structured output, Zero New Facts
prompt guardrails, and deterministic numeric grounding verification.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Optional

import httpx

from pdfgenerator.schema import (
    CANONICAL_BRAND_NAME,
    ReportSpec,
    to_gemini_schema,
    to_openrouter_schema,
)

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS = 35.0
DEFAULT_GEMINI_MODEL = "gemini-helium"
DEFAULT_OPENROUTER_MODEL = "nvidia/nemotron-3.5-super-vl:free,openrouter/free"


@dataclass(frozen=True)
class ProviderConfig:
    """Resolved provider settings for the Report-Builder Agent."""

    enabled: bool
    primary_provider: str  # "gemini" | "openrouter"
    gemini_api_key: str
    gemini_model: str
    openrouter_api_key: str
    openrouter_model: str
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS


def load_provider_config(timeout_seconds: Optional[float] = None) -> ProviderConfig:
    """Reads Report-Builder env vars with dedicated-key precedence and clean fallbacks.

    Defaults to OpenRouter primary (`OR_ReportBuilderAPI`) and Gemini secondary
    (`G_ReportBuilderAPI` -> `GEMINI_REPORT_BUILDER_API_KEY` -> `GEMINI_API_KEY`).
    """
    enabled_raw = os.getenv("REPORT_BUILDER_ENABLED", "1").strip().lower()
    enabled = enabled_raw not in ("0", "false", "no", "off")

    primary = os.getenv("REPORT_BUILDER_PROVIDER", "openrouter").strip().lower()
    if primary not in ("gemini", "openrouter"):
        primary = "openrouter"

    gemini_key = (
        os.getenv("G_ReportBuilderAPI", "").strip()
        or os.getenv("GEMINI_REPORT_BUILDER_API_KEY", "").strip()
        or os.getenv("GEMINI_API_KEY", "").strip()
    )
    gemini_model = (
        os.getenv("GEMINI_REPORT_BUILDER_MODEL", DEFAULT_GEMINI_MODEL).strip()
        or DEFAULT_GEMINI_MODEL
    )

    openrouter_key = (
        os.getenv("OR_ReportBuilderAPI", "").strip()
        or os.getenv("OR_JuniorResearcherAPI", "").strip()
    )
    openrouter_model = (
        os.getenv("OPENROUTER_REPORT_BUILDER_MODEL", DEFAULT_OPENROUTER_MODEL).strip()
        or DEFAULT_OPENROUTER_MODEL
    )

    if timeout_seconds is None:
        raw_timeout = os.getenv("REPORT_BUILDER_TIMEOUT_SECONDS", "").strip()
        try:
            resolved_timeout = float(raw_timeout) if raw_timeout else DEFAULT_TIMEOUT_SECONDS
        except ValueError:
            resolved_timeout = DEFAULT_TIMEOUT_SECONDS
    else:
        resolved_timeout = float(timeout_seconds)

    return ProviderConfig(
        enabled=enabled,
        primary_provider=primary,
        gemini_api_key=gemini_key,
        gemini_model=gemini_model,
        openrouter_api_key=openrouter_key,
        openrouter_model=openrouter_model,
        timeout_seconds=resolved_timeout,
    )


def _provider_order(cfg: ProviderConfig) -> list[str]:
    """Returns ordered list of configured providers (primary first, secondary failover)."""
    candidates = (
        ["gemini", "openrouter"]
        if cfg.primary_provider == "gemini"
        else ["openrouter", "gemini"]
    )
    order: list[str] = []
    for name in candidates:
        if name == "gemini" and cfg.gemini_api_key:
            order.append("gemini")
        elif name == "openrouter" and cfg.openrouter_api_key:
            order.append("openrouter")
    return order


SYSTEM_PROMPT = f"""You are an institutional equity research report architect for {CANONICAL_BRAND_NAME}.
Your sole job is to transform a verified equity research Markdown report into a clean, structured ReportSpec JSON object for PDF publication.

STRICT ZERO-NEW-FACTS RULES (MANDATORY):
1. NEVER invent, estimate, extrapolate, or add any number, date, share price, price target, multiple, peer company, financial metric, or factual claim that does not appear verbatim in the source Markdown (or the supplied ticker_meta JSON).
2. If a field or exhibit (such as peer_valuation_chart, balance_sheet_visual, financial_table, exchange, price_as_of, or sector_tag) does not have supporting facts in the source Markdown or ticker_meta, set it to null or an empty list — NEVER guess.
3. Keep reporting periods STRICTLY DISTINCT in financial_table columns (e.g., separate 'FY26', 'Q3 FY27', 'TTM' columns; never mix quarterly and annual figures in the same column). Only include a period column (such as 'TTM') if at least half of the table rows have values for that period — otherwise use a crisp 2-period FY vs. Latest Quarter table and cite TTM ratios in prose or valuation_multiples.
4. In peer_valuation_chart, preserve estimate ranges using range_min and range_max (e.g. AMD ~27x–54x -> range_min: 27, range_max: 54, value: null, display_label: "~27×–54×"). Use value: null and display_label: "N/M" for negative/meaningless multiples.
5. Reconcile cover.conviction and cover.conviction_note so they do not contradict each other (e.g., avoid saying "Medium" alongside "High conviction" without framing it clearly as "Medium-High — strong fundamentals tempered by governance/volatility risk").
6. Strip "bold spam": move clusters of numbers into cover.key_stats (up to 4 headline tiles), financial_table, valuation_multiples, and exhibits. In any prose paragraph, bold AT MOST ONE key figure using **...**.
7. Split run-on or multi-event risks/arguments (especially in thesis_validation.bear_risks and bull_arguments) into a crisp 1-2 sentence summary plus concise parallel evidence_bullets.
8. Replace any raw "Data unavailable" placeholder strings with styled "N/A" and add a numbered entry in closing.footnotes explaining what was missing from the dataset. Never leak the literal phrase "Data unavailable" into prose or tables.
9. Normalize ALL items in catalyst_watch.catalysts into uniform structured rows (window, horizon_group, catalyst, what_to_watch, thesis_impact) covering both short-term and long-term catalysts.
10. Use the exact canonical brand name "{CANONICAL_BRAND_NAME}" in sources and disclaimer.
11. You may compute cover.implied_upside purely from current_price and target_price if both are present in the source and upside is not already stated.
12. ALWAYS populate cover.current_price, cover.target_price, and cover.implied_upside whenever prices appear in the source (do NOT put Current Price or Target Price in cover.key_stats — reserve cover.key_stats for 4 distinct fundamental/valuation stats like Forward P/E, Gross Margin, Quarterly FCF, Receivables/Cash). Keep cover.subtitle as "Deep-Dive Equity Research & Recommendation".
13. Whenever the source states cash/marketable securities AND long-term debt, ALWAYS populate fundamentals.balance_sheet_visual (including numeric cash_value, debt_value, and any receivables/inventory watch_items) and fundamentals.ownership (institutional_pct, insider_pct, short_interest_pct).
14. Use plain clean titles/labels with NO leading slash ("/") or Markdown ">" blockquote characters, and use clean sequential footnote refs ("1", "2", ...).
15. NEVER repeat or copy-paste the same paragraph across sections (e.g., investment_summary.lead_summary, fundamentals.lead_summary, thesis_validation.lead_summary, verdict_rationale, and sector_macro.lead_summary/sector_overview MUST all be distinct). Leave optional lead_summary fields null if an exhibit or subsection leads directly.
16. Make thesis_validation.verdict_rationale a crisp 1-2 sentence synthesis of rating, target-multiple math, catalyst timing, and what would break the thesis — never a copy of Section 01.
17. Keep sector_macro.moat_highlights to 2-4 short keyword tags (2-4 words each, e.g. "CUDA Ecosystem", "NVLink Interconnect" — never full sentences).
18. Only include entries in closing.footnotes that are explicitly referenced via a footnote_ref or missing_data_footnote_ref field. In closing.sources, list upstream data sources (e.g. SEC filings, earnings releases, "{CANONICAL_BRAND_NAME} data pipeline") — never cite the report itself.
"""


def _build_user_prompt(
    md_text: str,
    ticker: str,
    ticker_meta: Optional[dict[str, Any]] = None,
) -> str:
    meta_block = ""
    if ticker_meta:
        clean_meta = {k: v for k, v in ticker_meta.items() if v is not None and str(v).strip()}
        if clean_meta:
            meta_block = (
                "\nDETERMINISTIC TICKER METADATA (trusted upstream stockdb fields — use when present):\n"
                + json.dumps(clean_meta, ensure_ascii=False, indent=2)
                + "\n"
            )
    return (
        f"Transform the following verified equity research report for ticker {ticker.upper()} "
        f"into a complete ReportSpec JSON object adhering strictly to the schema and Zero New Facts rules.\n"
        f"{meta_block}\n"
        f"SOURCE MARKDOWN REPORT:\n"
        f"<<<BEGIN_REPORT>>>\n{md_text.strip()}\n<<<END_REPORT>>>"
    )


def _strip_json_fences(raw: str) -> str:
    text = raw.strip()
    # Strip inline <think>...</think> blocks emitted by some reasoning models
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _parse_report_spec_json(raw_text: str) -> ReportSpec:
    cleaned = _strip_json_fences(raw_text)
    data = json.loads(cleaned)
    return ReportSpec.model_validate(data)


def _build_gemini_request(
    cfg: ProviderConfig,
    user_prompt: str,
) -> tuple[str, dict[str, str], dict[str, Any]]:
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{cfg.gemini_model}:generateContent"
    )
    headers = {
        "x-goog-api-key": cfg.gemini_api_key,
        "Content-Type": "application/json",
    }
    payload = {
        "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": {
            "temperature": 0.1,
            "maxOutputTokens": 12000,
            "responseMimeType": "application/json",
            "responseJsonSchema": to_gemini_schema(ReportSpec),
        },
    }
    return url, headers, payload


def _extract_gemini_text(body: dict[str, Any]) -> str:
    candidates = body.get("candidates") or []
    if not candidates:
        raise ValueError(f"Gemini returned no candidates: {body}")
    cand = candidates[0]
    parts = (cand.get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
    if not text:
        finish = cand.get("finishReason", "UNKNOWN")
        raise ValueError(f"Gemini returned empty text (finishReason={finish})")
    return text


def _parse_openrouter_models(model_spec: str) -> list[str]:
    """Splits comma-separated OpenRouter model slugs for automatic fallback."""
    models = [m.strip() for m in str(model_spec or "").split(",") if m.strip()]
    return models or [DEFAULT_OPENROUTER_MODEL]


def _build_openrouter_request(
    cfg: ProviderConfig,
    user_prompt: str,
    *,
    model: Optional[str] = None,
    strict_schema: bool = True,
    disable_reasoning: bool = True,
) -> tuple[str, dict[str, str], dict[str, Any]]:
    url = "https://openrouter.ai/api/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {cfg.openrouter_api_key}",
        "Content-Type": "application/json",
    }
    schema = to_openrouter_schema(ReportSpec)
    chosen_model = (model or _parse_openrouter_models(cfg.openrouter_model)[0]).strip()

    if strict_schema:
        response_format: dict[str, Any] = {
            "type": "json_schema",
            "json_schema": {
                "name": "report_spec",
                "strict": True,
                "schema": schema,
            },
        }
        prompt_text = user_prompt
    else:
        # Compatibility mode for :free / third-party OpenRouter endpoints that
        # support json_object but reject strict json_schema.
        response_format = {"type": "json_object"}
        prompt_text = (
            user_prompt
            + "\n\nREQUIRED JSON SCHEMA (return ONLY a single valid JSON object conforming strictly to this schema):\n"
            + json.dumps(schema, separators=(",", ":"))
        )

    payload: dict[str, Any] = {
        "model": chosen_model,
        "temperature": 0.1,
        "max_tokens": 12000,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt_text},
        ],
        "response_format": response_format,
    }
    if disable_reasoning:
        payload["reasoning"] = {"enabled": False}
    return url, headers, payload


def _extract_openrouter_text(body: dict[str, Any]) -> str:
    choices = body.get("choices") or []
    if not choices:
        raise ValueError(f"OpenRouter returned no choices: {body}")
    msg = choices[0].get("message") or {}
    content = (msg.get("content") or "").strip()
    if not content:
        raise ValueError("OpenRouter returned empty message content")
    return content


def _parse_dollar(val: Optional[str]) -> Optional[float]:
    if not val:
        return None
    m = re.search(r"[-−]?\$?\s*([\d,]+(?:\.\d+)?)", str(val))
    if not m:
        return None
    try:
        num = float(m.group(1).replace(",", ""))
        if str(val).strip().startswith(("-", "−")):
            num = -num
        return num
    except ValueError:
        return None


_UNIT_SCALE: dict[str, float] = {
    "K": 1e3,
    "M": 1e6,
    "B": 1e9,
    "T": 1e12,
}


def _parse_scaled_dollar(val: Optional[str], target_unit: str) -> Optional[float]:
    """Parses a formatted currency string (e.g. '$850M', '$97.73B') and scales it
    into `target_unit` (e.g. '$B' -> 0.85, 97.73). Returns None if unparseable."""
    if not val:
        return None
    m = re.search(r"([+\-−]?)\s*\$?\s*([\d,]+(?:\.\d+)?)\s*([KMBTkmb]?)\b", str(val))
    if not m:
        return None
    try:
        num = float(m.group(2).replace(",", ""))
    except ValueError:
        return None
    if m.group(1) in ("-", "−"):
        num = -num

    src_suffix = m.group(3).upper()
    tgt_match = re.search(r"([KMBT])", str(target_unit or "").upper())
    tgt_suffix = tgt_match.group(1) if tgt_match else ""

    if src_suffix and tgt_suffix:
        return round(num * (_UNIT_SCALE[src_suffix] / _UNIT_SCALE[tgt_suffix]), 4)
    if src_suffix and not tgt_suffix:
        return num * _UNIT_SCALE[src_suffix]
    return num


def _apply_ticker_meta_and_defaults(
    spec: ReportSpec,
    ticker: str,
    ticker_meta: Optional[dict[str, Any]] = None,
    *,
    md_text: str = "",
) -> ReportSpec:
    """Applies deterministic upstream metadata, price-target backfill, and numeric defaults."""
    from pdfgenerator.generator import _parse_price_target

    spec.cover.ticker = (ticker or spec.cover.ticker).strip().upper()

    # Keep institutional cover subtitle if LLM pasted a raw timeframe string
    if not spec.cover.subtitle or len(spec.cover.subtitle) < 22:
        spec.cover.subtitle = "Deep-Dive Equity Research & Recommendation"

    if ticker_meta:
        exchange = str(ticker_meta.get("exchange") or "").strip().upper()
        company_name = str(ticker_meta.get("company_name") or ticker_meta.get("name") or "").strip()
        sector = str(ticker_meta.get("sector") or "").strip()
        industry = str(ticker_meta.get("industry") or "").strip()
        price_as_of = str(ticker_meta.get("price_as_of") or "").strip()

        if exchange and not spec.cover.exchange:
            spec.cover.exchange = exchange
        if company_name and not spec.cover.company_name:
            spec.cover.company_name = company_name
        if not spec.cover.sector_tag:
            if sector and industry and industry.lower() != sector.lower():
                spec.cover.sector_tag = f"{sector} / {industry}"
            elif sector or industry:
                spec.cover.sector_tag = sector or industry
        if price_as_of and not spec.cover.price_as_of:
            spec.cover.price_as_of = price_as_of

    # Backfill cover current_price / target_price / upside deterministically from md_text
    # if an LLM left them null or buried them in key_stats.
    if md_text and (not spec.cover.current_price or not spec.cover.target_price):
        cur_p, as_of_p, tgt_p, up_p = _parse_price_target(md_text)
        if cur_p and not spec.cover.current_price:
            spec.cover.current_price = cur_p
        if tgt_p and not spec.cover.target_price:
            spec.cover.target_price = tgt_p
        if as_of_p and not spec.cover.price_as_of:
            spec.cover.price_as_of = as_of_p
        if up_p and not spec.cover.implied_upside:
            m_pct = re.match(r"^([+\-−]?\d+(?:\.\d+)?%)", up_p.strip())
            spec.cover.implied_upside = m_pct.group(1) if m_pct else up_p

    # Derive implied upside deterministically if current & target exist
    if not spec.cover.implied_upside and spec.cover.current_price and spec.cover.target_price:
        cur = _parse_dollar(spec.cover.current_price)
        tgt = _parse_dollar(spec.cover.target_price)
        if cur and cur > 0 and tgt is not None:
            pct = (tgt - cur) / cur * 100.0
            sign = "+" if pct >= 0 else ""
            spec.cover.implied_upside = f"{sign}{pct:.1f}%"

    # Backfill numeric cash_value / debt_value from display strings (scaled to bs.unit)
    bs = spec.fundamentals.balance_sheet_visual
    if bs is not None:
        if bs.cash_value is None and bs.cash_display:
            bs.cash_value = _parse_scaled_dollar(bs.cash_display, bs.unit)
        if bs.debt_value is None and bs.debt_display:
            bs.debt_value = _parse_scaled_dollar(bs.debt_display, bs.unit)

    # Backfill structured ownership percentages from prose if LLM left them null
    own = spec.fundamentals.ownership
    if own is not None:
        own_text = f"{own.recent_activity_summary or ''}\n{md_text or ''}"
        if not own.institutional_pct:
            m = re.search(
                r"institutional(?:\s+ownership)?\s+(?:stands\s+at|is|at|of|:)?\s*~?(\d+(?:\.\d+)?%)",
                own_text,
                re.IGNORECASE,
            )
            if m:
                own.institutional_pct = m.group(1)
        if not own.insider_pct:
            m = re.search(
                r"insider(?:\s+ownership)?\s+(?:stands\s+at|is|at|of|:)?\s*~?(\d+(?:\.\d+)?%)",
                own_text,
                re.IGNORECASE,
            )
            if m:
                own.insider_pct = m.group(1)
        if not own.short_interest_pct:
            m = re.search(
                r"short\s+(?:interest|float)(?:\s+(?:stands\s+at|is|at|of|:))?\s*(?:a\s+low\s+)?~?(\d+(?:\.\d+)?%(?:\s+of\s+float)?)",
                own_text,
                re.IGNORECASE,
            )
            if m:
                own.short_interest_pct = m.group(1)

    return spec


# ---------------------------------------------------------------------------
# Deterministic numeric grounding verification
# ---------------------------------------------------------------------------

_NUMBER_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])([+\-−]?\$?\d[\d,]*(?:\.\d+)?)\s*(%|x|×|[BMKTbmkt])?(?![A-Za-z0-9_])"
)


def _extract_numeric_values(text: str) -> list[tuple[str, float]]:
    """Extracts (raw_token, float_value) pairs from a text string.

    Recognizes accounting parenthesized currency negatives like ``($500M)`` or
    ``($1.25)`` as negative values so sign-flip grounding checks cannot be bypassed.
    """
    results: list[tuple[str, float]] = []
    if not text:
        return results
    s = str(text)
    for m in _NUMBER_TOKEN_RE.finditer(s):
        raw_num = m.group(1)
        unit = m.group(2) or ""
        full = f"{raw_num}{unit}"
        # Skip likely calendar years (1990-2040) when bare integers
        clean = raw_num.replace("$", "").replace(",", "").replace("−", "-").replace("+", "")
        try:
            val = float(clean)
        except ValueError:
            continue
        if not unit and "." not in clean and 1990 <= abs(val) <= 2040:
            continue
        # Accounting parentheses around an unsigned dollar figure, e.g. ($500M) or ($0.42)
        if raw_num.startswith("$"):
            left_idx = m.start() - 1
            while left_idx >= 0 and s[left_idx] in (" ", "\t"):
                left_idx -= 1
            right_idx = m.end()
            while right_idx < len(s) and s[right_idx] in (" ", "\t"):
                right_idx += 1
            if left_idx >= 0 and s[left_idx] == "(" and right_idx < len(s) and s[right_idx] == ")":
                val = -abs(val)
                full = f"({full})"
        results.append((full, val))
    return results


def _collect_source_numbers(md_text: str) -> set[float]:
    """Builds a set of *signed* numeric values present in md_text (including unit conversions).

    Signs are preserved so that a negative source figure (e.g. ``-$500M`` FCF) cannot
    silently ground a positive ReportSpec value (``$500M``).
    """
    nums: set[float] = set()
    for _raw, val in _extract_numeric_values(md_text):
        nums.add(val)
        # Support M <-> B and B <-> T scale conversions (e.g. $43,777M <-> $43.78B)
        if abs(val) >= 100.0:
            nums.add(val / 1000.0)
        if 0 < abs(val) < 1000.0:
            nums.add(val * 1000.0)
    return nums


def _is_number_grounded(val: float, source_nums: set[float], derived_nums: set[float]) -> bool:
    """Checks whether `val` matches any source or allowed derived number within rounding tolerance.

    Sign rules for source numbers:
    - Same sign always matches.
    - A *negative* spec value may match a positive source magnitude, because prose
      routinely expresses negatives without a minus sign ("declined 5%", "a loss of
      $2B", accounting "($500M)").
    - A *positive* spec value never matches a negative-only source figure (sign flip).
    Derived numbers are computed by us, so they match on magnitude.
    """
    if not source_nums and not derived_nums:
        return False
    av = abs(val)
    # Relative + rounding tolerance:
    # - For |val| >= 1.0: allow 1-decimal rounding (e.g. 43.78 -> 43.8, 97.73 -> 97.7)
    # - For |val| < 1.0: tighten absolute floor so small ratios (e.g. 0.15x) cannot drift by 40%
    tol = max(0.006, av * 0.02) if av < 1.0 else max(0.06, av * 0.006)
    for src in source_nums:
        if abs(val - src) <= tol:
            return True
        if val < 0 and src > 0 and abs(av - src) <= tol:
            return True
    for d in derived_nums:
        if abs(av - abs(d)) <= tol:
            return True
    return False


def verify_numbers_in_source(spec: ReportSpec, md_text: str) -> list[str]:
    """Deterministically verifies numeric literals in structured ReportSpec fields against md_text.

    Allows:
    - Exact or rounded values present in `md_text` (including M<->B unit conversions)
    - Computed implied upside % derived from `current_price` and `target_price`
    - Computed net cash/debt derived from `balance_sheet_visual.cash_value - debt_value`

    Returns a list of human-readable warning strings for any ungrounded numbers.
    """
    source_nums = _collect_source_numbers(md_text)
    derived_nums: set[float] = set()

    # Allow computed implied upside % from cover prices
    cur = _parse_dollar(spec.cover.current_price)
    tgt = _parse_dollar(spec.cover.target_price)
    if cur and cur > 0 and tgt is not None:
        upside = (tgt - cur) / cur * 100.0
        derived_nums.add(round(upside, 2))
        derived_nums.add(abs(round(upside, 2)))

    # Allow computed net cash/debt from balance sheet cash & debt
    bs = spec.fundamentals.balance_sheet_visual
    if bs and bs.cash_value is not None and bs.debt_value is not None:
        net = bs.cash_value - bs.debt_value
        derived_nums.add(net)
        derived_nums.add(abs(net))

    fields_to_check: list[tuple[str, str]] = []

    if spec.cover.current_price:
        fields_to_check.append(("cover.current_price", spec.cover.current_price))
    if spec.cover.target_price:
        fields_to_check.append(("cover.target_price", spec.cover.target_price))
    if spec.cover.implied_upside:
        fields_to_check.append(("cover.implied_upside", spec.cover.implied_upside))
    for i, tile in enumerate(spec.cover.key_stats):
        fields_to_check.append((f"cover.key_stats[{i}].value", tile.value))

    ft = spec.fundamentals.financial_table
    if ft:
        for r_idx, row in enumerate(ft.rows):
            for c_idx, cell in enumerate(row.values):
                fields_to_check.append((f"fundamentals.financial_table.rows[{r_idx}].values[{c_idx}]", cell))

    for i, mult in enumerate(spec.fundamentals.valuation_multiples):
        fields_to_check.append((f"fundamentals.valuation_multiples[{i}].value", mult.value))

    chart = spec.fundamentals.peer_valuation_chart
    if chart:
        for i, peer in enumerate(chart.peers):
            if peer.value is not None and peer.value > 0:
                fields_to_check.append((f"peer_valuation_chart.peers[{i}].value", str(peer.value)))
            if peer.range_min is not None and peer.range_min > 0:
                fields_to_check.append((f"peer_valuation_chart.peers[{i}].range_min", str(peer.range_min)))
            if peer.range_max is not None and peer.range_max > 0:
                fields_to_check.append((f"peer_valuation_chart.peers[{i}].range_max", str(peer.range_max)))

    if bs:
        if bs.cash_value is not None:
            fields_to_check.append(("balance_sheet_visual.cash_value", str(bs.cash_value)))
        if bs.cash_display:
            fields_to_check.append(("balance_sheet_visual.cash_display", bs.cash_display))
        if bs.debt_value is not None:
            fields_to_check.append(("balance_sheet_visual.debt_value", str(bs.debt_value)))
        if bs.debt_display:
            fields_to_check.append(("balance_sheet_visual.debt_display", bs.debt_display))
        for i, wi in enumerate(bs.watch_items):
            fields_to_check.append((f"balance_sheet_visual.watch_items[{i}].value", wi.value))

    own = spec.fundamentals.ownership
    if own:
        if own.institutional_pct:
            fields_to_check.append(("ownership.institutional_pct", own.institutional_pct))
        if own.insider_pct:
            fields_to_check.append(("ownership.insider_pct", own.insider_pct))
        if own.short_interest_pct:
            fields_to_check.append(("ownership.short_interest_pct", own.short_interest_pct))

    ungrounded: list[str] = []
    for path, text in fields_to_check:
        # Ignore bare N/A or N/M strings
        if not text or text.strip().upper() in ("N/A", "N/M", "—", "-"):
            continue
        for raw_tok, val in _extract_numeric_values(text):
            if not _is_number_grounded(val, source_nums, derived_nums):
                ungrounded.append(f"{path}: {raw_tok!r} ({val}) not found in source markdown")

    if ungrounded:
        logger.warning(
            "Report-Builder grounding check flagged %d ungrounded number(s) for %s: %s",
            len(ungrounded),
            spec.cover.ticker,
            "; ".join(ungrounded[:10]),
        )
    return ungrounded


# ---------------------------------------------------------------------------
# Sync & Async entry points
# ---------------------------------------------------------------------------


def _next_openrouter_retry(
    exc: httpx.HTTPStatusError,
    *,
    strict: bool,
    disable_rsn: bool,
    model: str,
    ticker: str,
) -> Optional[tuple[bool, bool]]:
    """Computes the next (strict_schema, disable_reasoning) retry state for HTTP 400/422,
    or returns None if this model should be abandoned without repeating rejected flags."""
    status = exc.response.status_code if exc.response is not None else 0
    err_body = (exc.response.text if exc.response is not None else "")[:200].lower()
    if status in (400, 422):
        if "reasoning" in err_body and disable_rsn:
            logger.info(
                "OpenRouter model %s requires reasoning enabled; retrying without reasoning disable",
                model,
            )
            return (strict, False)
        if strict:
            logger.info(
                "OpenRouter model %s rejected strict json_schema (HTTP %s) for %s; retrying with json_object",
                model,
                status,
                ticker,
            )
            return (False, disable_rsn)
    logger.warning("OpenRouter model %s failed (HTTP %s) for %s", model, status, ticker)
    return None


def _update_client_timeout(client: Any, remaining: float) -> None:
    """Applies remaining deadline budget to real httpx clients without breaking test mocks."""
    if isinstance(client, (httpx.Client, httpx.AsyncClient)):
        client.timeout = httpx.Timeout(max(1.0, remaining))


def _call_openrouter_sync(
    cfg: ProviderConfig,
    user_prompt: str,
    ticker: str,
) -> ReportSpec:
    """Calls OpenRouter across configured comma-separated models within `cfg.timeout_seconds`,
    validating ReportSpec inside the loop and downgrading strict json_schema / reasoning-disable
    when a :free endpoint returns HTTP 400/422."""
    models = _parse_openrouter_models(cfg.openrouter_model)
    last_err: Optional[Exception] = None
    deadline = time.monotonic() + max(1.0, cfg.timeout_seconds)

    with httpx.Client(timeout=cfg.timeout_seconds) as client:
        for model in models:
            state: Optional[tuple[bool, bool]] = (True, True)
            seen_states: set[tuple[bool, bool]] = set()
            while state is not None and state not in seen_states:
                remaining = deadline - time.monotonic()
                if remaining <= 0.5:
                    raise TimeoutError(
                        f"OpenRouter deadline ({cfg.timeout_seconds:.1f}s) exhausted for {ticker}"
                    )
                _update_client_timeout(client, remaining)
                strict, disable_rsn = state
                seen_states.add(state)
                url, headers, payload = _build_openrouter_request(
                    cfg,
                    user_prompt,
                    model=model,
                    strict_schema=strict,
                    disable_reasoning=disable_rsn,
                )
                try:
                    resp = client.post(url, headers=headers, json=payload)
                    resp.raise_for_status()
                    body = resp.json()
                    raw_text = _extract_openrouter_text(body)
                    spec = _parse_report_spec_json(raw_text)
                    logger.info(
                        "Report-Builder OpenRouter succeeded for %s via %s (strict=%s)",
                        ticker,
                        body.get("model", model),
                        strict,
                    )
                    return spec
                except httpx.HTTPStatusError as exc:
                    last_err = exc
                    state = _next_openrouter_retry(
                        exc, strict=strict, disable_rsn=disable_rsn, model=model, ticker=ticker
                    )
                except Exception as exc:
                    last_err = exc
                    logger.warning("OpenRouter model %s failed for %s: %s", model, ticker, exc)
                    break
    raise RuntimeError(f"OpenRouter failed across {models}: {last_err}") from last_err


async def _call_openrouter_async(
    cfg: ProviderConfig,
    user_prompt: str,
    ticker: str,
) -> ReportSpec:
    """Async counterpart to _call_openrouter_sync; closes AsyncClient before returning."""
    models = _parse_openrouter_models(cfg.openrouter_model)
    last_err: Optional[Exception] = None
    deadline = time.monotonic() + max(1.0, cfg.timeout_seconds)

    async with httpx.AsyncClient(timeout=cfg.timeout_seconds) as client:
        for model in models:
            state: Optional[tuple[bool, bool]] = (True, True)
            seen_states: set[tuple[bool, bool]] = set()
            while state is not None and state not in seen_states:
                remaining = deadline - time.monotonic()
                if remaining <= 0.5:
                    raise TimeoutError(
                        f"OpenRouter deadline ({cfg.timeout_seconds:.1f}s) exhausted for {ticker}"
                    )
                _update_client_timeout(client, remaining)
                strict, disable_rsn = state
                seen_states.add(state)
                url, headers, payload = _build_openrouter_request(
                    cfg,
                    user_prompt,
                    model=model,
                    strict_schema=strict,
                    disable_reasoning=disable_rsn,
                )
                try:
                    resp = await client.post(url, headers=headers, json=payload)
                    resp.raise_for_status()
                    body = resp.json()
                    raw_text = _extract_openrouter_text(body)
                    spec = _parse_report_spec_json(raw_text)
                    logger.info(
                        "Report-Builder OpenRouter succeeded for %s via %s (strict=%s)",
                        ticker,
                        body.get("model", model),
                        strict,
                    )
                    return spec
                except httpx.HTTPStatusError as exc:
                    last_err = exc
                    state = _next_openrouter_retry(
                        exc, strict=strict, disable_rsn=disable_rsn, model=model, ticker=ticker
                    )
                except Exception as exc:
                    last_err = exc
                    logger.warning("OpenRouter model %s failed for %s: %s", model, ticker, exc)
                    break
    raise RuntimeError(f"OpenRouter failed across {models}: {last_err}") from last_err


def build_report_spec(
    md_text: str,
    ticker: str,
    ticker_meta: Optional[dict[str, Any]] = None,
    *,
    config: Optional[ProviderConfig] = None,
) -> tuple[ReportSpec, list[str]]:
    """Synchronously builds and validates a ReportSpec from source Markdown.

    Returns (spec, ungrounded_warnings). Raises RuntimeError if disabled,
    unconfigured, or all configured providers fail/time out.
    """
    cfg = config or load_provider_config()
    if not cfg.enabled:
        raise RuntimeError("Report-Builder Agent is disabled (REPORT_BUILDER_ENABLED=0).")

    providers = _provider_order(cfg)
    if not providers:
        raise RuntimeError(
            "No Report-Builder API key configured "
            "(set GEMINI_REPORT_BUILDER_API_KEY / GEMINI_API_KEY or OR_ReportBuilderAPI / OR_JuniorResearcherAPI)."
        )

    user_prompt = _build_user_prompt(md_text, ticker, ticker_meta=ticker_meta)
    last_err: Optional[Exception] = None

    for provider in providers:
        try:
            if provider == "gemini":
                url, headers, payload = _build_gemini_request(cfg, user_prompt)
                with httpx.Client(timeout=cfg.timeout_seconds) as client:
                    resp = client.post(url, headers=headers, json=payload)
                    resp.raise_for_status()
                    raw_text = _extract_gemini_text(resp.json())
                spec = _parse_report_spec_json(raw_text)
            else:
                spec = _call_openrouter_sync(cfg, user_prompt, ticker)

            spec = _apply_ticker_meta_and_defaults(
                spec, ticker, ticker_meta=ticker_meta, md_text=md_text
            )
            warnings = verify_numbers_in_source(spec, md_text)
            return spec, warnings
        except Exception as exc:
            logger.warning(
                "Report-Builder provider %s failed for %s: %s", provider, ticker, exc
            )
            last_err = exc

    raise RuntimeError(f"All Report-Builder providers failed for {ticker}: {last_err}") from last_err


async def build_report_spec_async(
    md_text: str,
    ticker: str,
    ticker_meta: Optional[dict[str, Any]] = None,
    *,
    config: Optional[ProviderConfig] = None,
) -> tuple[ReportSpec, list[str]]:
    """Asynchronously builds and validates a ReportSpec from source Markdown.

    Closes the httpx.AsyncClient completely before returning so Chromium can be
    spawned afterward with minimal peak RAM on e2-micro.
    """
    cfg = config or load_provider_config()
    if not cfg.enabled:
        raise RuntimeError("Report-Builder Agent is disabled (REPORT_BUILDER_ENABLED=0).")

    providers = _provider_order(cfg)
    if not providers:
        raise RuntimeError(
            "No Report-Builder API key configured "
            "(set GEMINI_REPORT_BUILDER_API_KEY / GEMINI_API_KEY or OR_ReportBuilderAPI / OR_JuniorResearcherAPI)."
        )

    user_prompt = _build_user_prompt(md_text, ticker, ticker_meta=ticker_meta)
    last_err: Optional[Exception] = None

    for provider in providers:
        try:
            if provider == "gemini":
                url, headers, payload = _build_gemini_request(cfg, user_prompt)
                async with httpx.AsyncClient(timeout=cfg.timeout_seconds) as client:
                    resp = await client.post(url, headers=headers, json=payload)
                    resp.raise_for_status()
                    raw_text = _extract_gemini_text(resp.json())
                spec = _parse_report_spec_json(raw_text)
            else:
                spec = await _call_openrouter_async(cfg, user_prompt, ticker)

            spec = _apply_ticker_meta_and_defaults(
                spec, ticker, ticker_meta=ticker_meta, md_text=md_text
            )
            warnings = verify_numbers_in_source(spec, md_text)
            return spec, warnings
        except Exception as exc:
            logger.warning(
                "Report-Builder provider %s failed for %s: %s", provider, ticker, exc
            )
            last_err = exc

    raise RuntimeError(f"All Report-Builder providers failed for {ticker}: {last_err}") from last_err
