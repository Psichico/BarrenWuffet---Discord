import html as html_lib
import re
import uuid
from datetime import datetime
from pathlib import Path

import markdown
from bs4 import BeautifulSoup, NavigableString, Tag
from playwright.sync_api import sync_playwright


_RATING_KEYWORDS = [
    (re.compile(r"\bstrong\s+buy\b|\baccumulate\b|\bbuy\b|\bbullish\b", re.IGNORECASE), "Buy"),
    (re.compile(r"\breduce\b|\btrim\b|\bsell\b|\bbearish\b", re.IGNORECASE), "Sell"),
    (re.compile(r"\bhold\b|\bneutral\b", re.IGNORECASE), "Hold"),
]


def _strip_markdown(text: str) -> str:
    """Removes inline markdown syntax and surrounding list/header markers."""
    if not text:
        return ""
    cleaned = text.strip()
    cleaned = re.sub(r"^\s*(?:[-*•]+|\d+\.)\s+", "", cleaned)
    cleaned = re.sub(r"^#+\s*", "", cleaned)
    cleaned = re.sub(r"\*{1,3}([^*]+?)\*{1,3}", r"\1", cleaned)
    cleaned = re.sub(r"_{1,2}([^_]+?)_{1,2}", r"\1", cleaned)
    cleaned = cleaned.replace("**", "").replace("__", "").replace("`", "")
    # Remove any stray unmatched leading/trailing asterisks
    cleaned = re.sub(r"^\*+|\*+$", "", cleaned).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned.strip()


def _clean_section_md(text: str) -> str:
    """Cleans section markdown: strips stray horizontal rules and empty bullets."""
    if not text:
        return ""
    lines = text.splitlines()
    cleaned_lines = []
    for line in lines:
        stripped = line.strip()
        # Drop stray horizontal rule lines
        if re.match(r"^[-*_]{3,}$", stripped):
            continue
        # Drop completely empty bullet items
        if re.match(r"^[-*•◦]\s*$", stripped):
            continue
        # Normalize unicode bullet characters at line start to markdown dashes
        line = re.sub(r"^(\s*)[•◦]\s+", r"\1- ", line)
        cleaned_lines.append(line)
    return "\n".join(cleaned_lines).strip()


def _expand_inline_numbered_lists(md_text: str) -> str:
    """Splits inline numbered sequences like 'Header: 1. **A:** ... 2. **B:** ...'
    into proper markdown headings and ordered list lines."""
    if not md_text:
        return ""

    out_lines = []
    for line in md_text.splitlines():
        # Check if a single paragraph contains an inline numbered list starting with "1. "
        # and at least "2. " later in the same line.
        if re.search(r"(?:^|[:.\s])1\.\s+", line) and re.search(r"\s2\.\s+", line):
            # Split off any leading label before "1. "
            lead_match = re.match(r"^(.*?)(?<!\d)(1\.\s+.*)$", line.strip())
            if lead_match:
                lead = lead_match.group(1).strip()
                rest = lead_match.group(2).strip()
                if lead:
                    # Clean trailing colon from lead-in heading
                    lead_clean = _strip_markdown(lead).rstrip(":").strip()
                    if lead_clean:
                        out_lines.append(f"\n#### {lead_clean}\n")
                # Split items at boundaries like " 2. ", " 3. " (followed by bold or uppercase)
                items = re.split(r"\s+(?=\d+\.\s+(?:\*\*|[A-Z]))", rest)
                for item in items:
                    out_lines.append(item.strip())
                out_lines.append("")
                continue
        out_lines.append(line)

    text = "\n".join(out_lines)

    # Ensure a blank line before bullet lists or ordered lists when preceded by non-list text
    lines = text.splitlines()
    spaced_lines = []
    for line in lines:
        is_list_item = bool(re.match(r"^\s*(?:[-*]\s+|\d+\.\s+)", line))
        if is_list_item and spaced_lines:
            prev = spaced_lines[-1]
            prev_is_blank = prev.strip() == ""
            prev_is_list = bool(re.match(r"^\s*(?:[-*]\s+|\d+\.\s+)", prev))
            if not prev_is_blank and not prev_is_list:
                spaced_lines.append("")
        spaced_lines.append(line)

    return "\n".join(spaced_lines)


def _extract_leading_bold_label(li_tag: Tag):
    """If an <li> begins with a <strong>Label:</strong> (or <strong>Label</strong>:),
    returns (label_text, remaining_nodes_list). Otherwise returns (None, None)."""
    # Unwrap single <p> wrapper if markdown produced loose list items
    container = li_tag
    direct_children = [c for c in li_tag.contents if not (isinstance(c, NavigableString) and not c.strip())]
    if direct_children and isinstance(direct_children[0], Tag) and direct_children[0].name == "p":
        container = direct_children[0]
        extra_siblings = direct_children[1:]
    else:
        extra_siblings = []

    contents = list(container.contents)
    # Skip leading whitespace
    idx = 0
    while idx < len(contents) and isinstance(contents[idx], NavigableString) and not contents[idx].strip():
        idx += 1
    if idx >= len(contents):
        return None, None

    first = contents[idx]
    if not (isinstance(first, Tag) and first.name in ("strong", "b")):
        return None, None

    label_raw = first.get_text(" ", strip=True)
    rest = contents[idx + 1:] + extra_siblings

    has_colon = label_raw.endswith(":")
    if not has_colon and rest and isinstance(rest[0], NavigableString) and rest[0].lstrip().startswith(":"):
        has_colon = True
        rest = [NavigableString(rest[0].lstrip()[1:].lstrip())] + rest[1:]

    if not has_colon:
        return None, None

    label = label_raw.rstrip(":").strip()
    if not label or len(label) > 90:
        return None, None

    return label, rest


def _postprocess_section_html(raw_html: str) -> str:
    """Cleans up rendered markdown HTML:
    - Drops empty list items and stray <hr> tags
    - Promotes parent header bullets (e.g., 'Valuation vs. Sector Peers:' + nested list)
      to clean <h4> subheadings + top-level lists
    - Promotes long prose paragraphs trapped inside top-level bullets into
      clean <h4> subheadings + <p> blocks
    - Styles 'Final Verdict:' paragraphs as callout boxes
    """
    if not raw_html:
        return ""

    soup = BeautifulSoup(raw_html, "html.parser")

    # 0. Sanitize raw HTML that may have been injected via LLM output or web data:
    #    strip executable/active/external-resource tags and unsafe attributes.
    _FORBIDDEN_TAGS = (
        "script", "style", "iframe", "object", "embed", "form", "input",
        "button", "textarea", "select", "link", "meta", "base", "svg",
        "math", "img", "video", "audio", "source",
    )
    for bad in soup.find_all(_FORBIDDEN_TAGS):
        bad.decompose()
    for tag in soup.find_all(True):
        for attr in list(tag.attrs):
            attr_l = attr.lower()
            if attr_l.startswith("on") or attr_l == "style":
                del tag.attrs[attr]
            elif attr_l in ("href", "src", "xlink:href"):
                val = str(tag.attrs[attr]).strip().lower()
                if not (val.startswith("http://") or val.startswith("https://")):
                    del tag.attrs[attr]

    # 1. Remove stray <hr> elements
    for hr in soup.find_all("hr"):
        hr.decompose()

    # 2. Remove empty <li> elements (bottom-up)
    for li in reversed(soup.find_all("li")):
        if not li.get_text(strip=True):
            li.decompose()
    for lst in reversed(soup.find_all(["ul", "ol"])):
        if not lst.find("li"):
            lst.decompose()

    # 3. Promote standalone bold-only paragraphs like <p><strong>3 Supporting Arguments:</strong></p>
    #    before a list into <h4 class="subsection-heading">
    for p in list(soup.find_all("p")):
        if p.parent != soup:
            continue
        text_full = p.get_text(" ", strip=True)
        # Check for Final Verdict callout
        verdict_match = re.match(
            r"^Final\s+Verdict\s*:\s*(Bullish|Bearish|Neutral)?\s*[:.\-–—]?\s*(.*)$",
            text_full,
            re.IGNORECASE,
        )
        if verdict_match:
            sentiment = (verdict_match.group(1) or "").strip()
            sentiment_cls = sentiment.lower() if sentiment else ""
            verdict_div = soup.new_tag("div", **{"class": f"verdict-box {sentiment_cls}".strip()})
            label_div = soup.new_tag("div", **{"class": "verdict-label"})
            label_div.string = f"Final Verdict · {sentiment.upper()}" if sentiment else "Final Verdict"
            verdict_div.append(label_div)

            body_text = verdict_match.group(2).strip()
            if body_text:
                body_p = soup.new_tag("p")
                body_p.string = body_text
                verdict_div.append(body_p)
            p.replace_with(verdict_div)
            continue

        # Bold-only heading paragraph ending with colon
        non_empty = [c for c in p.contents if not (isinstance(c, NavigableString) and not c.strip())]
        if (
            len(non_empty) == 1
            and isinstance(non_empty[0], Tag)
            and non_empty[0].name in ("strong", "b")
            and text_full.endswith(":")
            and len(text_full) <= 90
        ):
            h4 = soup.new_tag("h4", **{"class": "subsection-heading"})
            h4.string = text_full.rstrip(":").strip()
            p.replace_with(h4)

    # 4. Promote structural top-level <ul> items into clean subheadings/blocks
    for ul in list(soup.find_all("ul", recursive=False)):
        new_nodes = []
        current_ul = None

        for li in list(ul.find_all("li", recursive=False)):
            label, rest = _extract_leading_bold_label(li)
            nested_lists = [n for n in (rest or []) if isinstance(n, Tag) and n.name in ("ul", "ol")]
            prose_nodes = [n for n in (rest or []) if n not in nested_lists]
            prose_text = "".join(
                n.get_text(" ", strip=True) if isinstance(n, Tag) else str(n) for n in prose_nodes
            ).strip()

            # Check if this <li> is a Final Verdict bullet
            if label and label.lower() == "final verdict":
                if current_ul is not None:
                    new_nodes.append(current_ul)
                    current_ul = None
                verdict_match = re.match(r"^(Bullish|Bearish|Neutral)\b\s*[:.\-–—]?\s*(.*)$", prose_text, re.IGNORECASE)
                sentiment = verdict_match.group(1) if verdict_match else ""
                body_text = verdict_match.group(2).strip() if verdict_match else prose_text
                verdict_div = soup.new_tag("div", **{"class": f"verdict-box {sentiment.lower()}".strip()})
                label_div = soup.new_tag("div", **{"class": "verdict-label"})
                label_div.string = f"Final Verdict · {sentiment.upper()}" if sentiment else "Final Verdict"
                verdict_div.append(label_div)
                if body_text:
                    body_p = soup.new_tag("p")
                    body_p.string = body_text
                    verdict_div.append(body_p)
                new_nodes.append(verdict_div)
                continue

            # Case A: Parent bullet with nested list (e.g., Valuation vs. Sector Peers, Short-Term Catalysts, 5-Bullet Thesis)
            if label and nested_lists:
                if current_ul is not None:
                    new_nodes.append(current_ul)
                    current_ul = None
                h4 = soup.new_tag("h4", **{"class": "subsection-heading"})
                h4.string = label
                new_nodes.append(h4)
                if prose_text:
                    p_intro = soup.new_tag("p")
                    for node in prose_nodes:
                        p_intro.append(node.extract() if isinstance(node, Tag) else NavigableString(str(node)))
                    # Strip leading whitespace from first text node
                    if p_intro.contents and isinstance(p_intro.contents[0], NavigableString):
                        p_intro.contents[0].replace_with(NavigableString(str(p_intro.contents[0]).lstrip()))
                    new_nodes.append(p_intro)
                for nlist in nested_lists:
                    new_nodes.append(nlist.extract())
                continue

            # Case B: Long prose paragraph (>= 150 chars) behind a top-level topic bullet
            if label and not nested_lists and len(prose_text) >= 150:
                if current_ul is not None:
                    new_nodes.append(current_ul)
                    current_ul = None
                block = soup.new_tag("div", **{"class": "topic-block"})
                h4 = soup.new_tag("h4", **{"class": "subsection-heading"})
                h4.string = label
                block.append(h4)
                p_body = soup.new_tag("p")
                for node in prose_nodes:
                    p_body.append(node.extract() if isinstance(node, Tag) else NavigableString(str(node)))
                if p_body.contents and isinstance(p_body.contents[0], NavigableString):
                    p_body.contents[0].replace_with(NavigableString(str(p_body.contents[0]).lstrip()))
                block.append(p_body)
                new_nodes.append(block)
                continue

            # Otherwise keep as a clean bullet item
            if current_ul is None:
                current_ul = soup.new_tag("ul")
            current_ul.append(li.extract())

        if current_ul is not None:
            new_nodes.append(current_ul)

        # Replace original <ul> with transformed sequence
        for node in new_nodes:
            ul.insert_before(node)
        ul.decompose()

    return str(soup)


def parse_markdown_to_html(md_text: str) -> str:
    """Converts markdown text to clean, structured HTML."""
    if not md_text:
        return ""
    cleaned = _clean_section_md(md_text)
    cleaned = _expand_inline_numbered_lists(cleaned)
    raw_html = markdown.markdown(cleaned, extensions=["extra", "sane_lists"])
    return _postprocess_section_html(raw_html)


def extract_section(text: str, start_header: str, next_header: str | None = None) -> str:
    """Extracts a section of text between two markdown headers."""
    pattern = rf"(?s){start_header}(.*?)" + (rf"(?={next_header})" if next_header else r"$")
    match = re.search(pattern, text, re.IGNORECASE)
    if match:
        return _clean_section_md(match.group(1))
    return ""


_NEGATION_PREFIX_RE = re.compile(
    r"(?:\bnot(?:\s+a|\s+an)?|\bno|\bnever|\bavoid|\bdon'?t|\bdo\s+not)\s+$",
    re.IGNORECASE,
)


def _classify_rating_text(text: str):
    """Maps a short rating phrase (e.g. 'Strong Buy', 'Hold — would buy below $150')
    to Buy/Sell/Hold by picking the earliest non-negated rating keyword."""
    best_label = None
    best_pos = None
    for pattern, label in _RATING_KEYWORDS:
        for m in pattern.finditer(text):
            prefix = text[max(0, m.start() - 20):m.start()]
            if _NEGATION_PREFIX_RE.search(prefix):
                continue
            if best_pos is None or m.start() < best_pos:
                best_pos = m.start()
                best_label = label
    return best_label


def extract_rating(summary_text: str, raw_text: str, ticker: str = "UNKNOWN"):
    """Extracts the final Buy/Hold/Sell rating, preferring the Investment Summary
    section and falling back to the full report text. Returns (rating, rating_class)."""
    label_pattern = (
        r"(?:^|\n)\s*(?:[-*•]\s*)?(?:\d+\.\s*)?\*{0,2}"
        r"(?:Final\s+)?(?:Recommendation|Rating|Verdict)\*{0,2}\s*:?\s*\*{0,2}\s*(.*?)$"
    )

    for candidate_text in (summary_text, raw_text):
        if not candidate_text:
            continue
        match = re.search(label_pattern, candidate_text, re.MULTILINE | re.IGNORECASE)
        if match:
            rating_phrase = re.sub(r"[\*`|]+", " ", match.group(1)).strip()
            label = _classify_rating_text(rating_phrase)
            if label:
                return label, label.lower()

    if summary_text:
        last_label, last_pos = None, -1
        for pattern, label in _RATING_KEYWORDS:
            for m in pattern.finditer(summary_text):
                if m.start() > last_pos:
                    last_pos, last_label = m.start(), label
        if last_label:
            return last_label, last_label.lower()

    print(
        f"WARNING: Could not parse a rating for {ticker} from LLM output; defaulting to Hold. "
        f"Summary snippet: {(summary_text or raw_text or '')[:200]!r}"
    )
    return "Hold", "hold"


def _parse_ticker_and_company(raw_text: str):
    """Extracts (ticker_full, ticker_only, company_name) cleanly without markdown artifacts."""
    line_match = re.search(
        r"(?:^|\n)\s*(?:[-*•]\s*)?(?:\*{0,2}|#+\s*)Stock Ticker\s*/\s*Company Name\*{0,2}\s*:?\s*(.*?)$",
        raw_text,
        re.MULTILINE | re.IGNORECASE,
    )
    if not line_match:
        return "", "", ""

    val = _strip_markdown(line_match.group(1))
    if "/" in val:
        left, right = val.split("/", 1)
        left = left.strip()
        right = right.strip()
        # Handle "NYSE: ZETA" or "NASDAQ: NVDA" or just "ZETA"
        if ":" in left:
            exchange, sym = left.split(":", 1)
            ticker_only = sym.strip().upper()
            ticker_full = f"{exchange.strip().upper()}: {ticker_only}"
        else:
            ticker_only = left.strip().upper()
            ticker_full = ticker_only
        return ticker_full, ticker_only, right

    parts = val.split()
    if not parts:
        return "", "", ""
    ticker_only = parts[0].upper()
    company_name = " ".join(parts[1:]) if len(parts) > 1 else ticker_only
    return ticker_only, ticker_only, company_name


def _parse_confidence(raw_text: str):
    """Extracts (confidence_level, confidence_note) without raw markdown."""
    match = re.search(
        r"(?:^|\n)\s*(?:[-*•]\s*)?(?:\d+\.\s*)?\*{0,2}Confidence\s+Level\*{0,2}\s*:?\s*(.*?)$",
        raw_text,
        re.MULTILINE | re.IGNORECASE,
    )
    if not match:
        return "Medium", ""

    val = _strip_markdown(match.group(1))
    # Split parenthetical note if present, e.g. "Medium (High fundamental conviction...)"
    paren_match = re.match(r"^([A-Za-z\-]+(?:\s+[A-Za-z\-]+)?)\s*\((.+)\)\s*$", val)
    if paren_match:
        return paren_match.group(1).strip().title(), paren_match.group(2).strip()
    return val.strip().title() if len(val) <= 20 else val.strip(), ""


_COMBINED_PRICE_LINE_RE = re.compile(
    r"(?:^|\n)\s*(?:[-*•◦]\s*)?(?:\d+\.\s*)?\*{0,2}"
    r"Current(?:\s+Stock)?\s+Price\s+vs\.?\s+Expected(?:\s+Stock)?\s+Price[^:\n]*:?\*{0,2}\s*(.*?)$",
    re.MULTILINE | re.IGNORECASE,
)

_CURRENT_PRICE_LINE_RE = re.compile(
    r"(?:^|\n)\s*(?:[-*•◦]\s*)?(?:\d+\.\s*)?\*{0,2}"
    r"Current(?:\s+Stock)?\s+Price(?:\s*\([^)]*\))?\*{0,2}\s*:\s*(.*?)$",
    re.MULTILINE | re.IGNORECASE,
)

_EXPECTED_PRICE_LINE_RE = re.compile(
    r"(?:^|\n)\s*(?:[-*•◦]\s*)?(?:\d+\.\s*)?\*{0,2}"
    r"(?:Expected(?:\s+Stock)?\s+Price(?:\s*\([^)]*\))?"
    r"|(?:10\s*[-–—]\s*12|12)\s*[- ]?Months?\s+(?:Price\s+Target|Target\s+Price|Expected\s+(?:Stock\s+)?Price)"
    r"|(?:Price\s+Target|Target\s+Price)(?:\s*\([^)]*\))?)"
    r"\*{0,2}\s*:\s*(.*?)$",
    re.MULTILINE | re.IGNORECASE,
)

_UPSIDE_LINE_RE = re.compile(
    r"(?:^|\n)\s*(?:[-*•◦]\s*)?(?:\d+\.\s*)?\*{0,2}"
    r"(?:Implied\s+)?(?:Upside|Downside)(?:\s*/\s*(?:Upside|Downside))?\*{0,2}\s*:\s*(.*?)$",
    re.MULTILINE | re.IGNORECASE,
)


def _compute_upside(current_price: str, target_price: str) -> str:
    """Computes implied upside/downside percentage from two dollar price strings."""
    try:
        cur = float(current_price.replace("$", "").replace(",", ""))
        tgt = float(target_price.replace("$", "").replace(",", ""))
        if cur <= 0:
            return ""
        pct = (tgt - cur) / cur * 100.0
        sign = "+" if pct >= 0 else ""
        direction = "upside" if pct >= 0 else "downside"
        return f"{sign}{pct:.1f}% {direction}"
    except ValueError:
        return ""


def _extract_as_of(val: str, price: str) -> str:
    """Extracts an optional parenthetical date/exchange note right after a price."""
    if not price:
        return ""
    as_of_match = re.search(re.escape(price) + r"\s*\(([^)]+)\)", val)
    if not as_of_match:
        return ""
    note = as_of_match.group(1).strip()
    if re.search(r"\b(?:upside|downside|implies)\b", note, re.IGNORECASE):
        return ""
    return note


def _parse_price_target(raw_text: str, summary_text: str = ""):
    """Extracts (current_price, price_as_of, target_price, upside_text) if present.
    Supports both a combined 'Current Stock Price vs. Expected Stock Price' line
    and separate 'Current Stock Price:' / 'Expected Stock Price:' (or Price Target) lines.
    Prefers matches inside summary_text when provided."""
    candidates = [t for t in (summary_text, raw_text) if t]

    # Pass 1: Combined single line
    for text in candidates:
        match = _COMBINED_PRICE_LINE_RE.search(text)
        if match:
            val = _strip_markdown(match.group(1))
            prices = re.findall(r"\$[\d,]+(?:\.\d+)?", val)
            current_price = prices[0] if len(prices) >= 1 else ""
            target_price = prices[1] if len(prices) >= 2 else ""
            as_of = _extract_as_of(val, current_price)

            upside = ""
            upside_match = re.search(r"([+\-−]?\d+(?:\.\d+)?%\s*(?:upside|downside)?)", val, re.IGNORECASE)
            if upside_match:
                upside = upside_match.group(1).strip()
            if not upside and current_price and target_price:
                upside = _compute_upside(current_price, target_price)

            if current_price or target_price:
                return current_price, as_of, target_price, upside

    # Pass 2: Separate Current Price and Expected / Target Price lines
    for text in candidates:
        cur_match = _CURRENT_PRICE_LINE_RE.search(text)
        tgt_match = _EXPECTED_PRICE_LINE_RE.search(text)
        if not cur_match and not tgt_match:
            continue

        current_price, as_of = "", ""
        if cur_match:
            cur_val = _strip_markdown(cur_match.group(1))
            cur_prices = re.findall(r"\$[\d,]+(?:\.\d+)?", cur_val)
            if cur_prices:
                current_price = cur_prices[0]
                as_of = _extract_as_of(cur_val, current_price)

        target_price, upside = "", ""
        if tgt_match:
            tgt_val = _strip_markdown(tgt_match.group(1))
            tgt_prices = re.findall(r"\$[\d,]+(?:\.\d+)?", tgt_val)
            if tgt_prices:
                # Always take the first price on the target line (ignore later consensus references)
                target_price = tgt_prices[0]
            upside_match = re.search(r"([+\-−]?\d+(?:\.\d+)?%\s*(?:upside|downside)?)", tgt_val, re.IGNORECASE)
            if upside_match:
                upside = upside_match.group(1).strip()

        if not upside:
            up_match = _UPSIDE_LINE_RE.search(text)
            if up_match:
                up_val = _strip_markdown(up_match.group(1))
                upside_match = re.search(r"([+\-−]?\d+(?:\.\d+)?%\s*(?:upside|downside)?)", up_val, re.IGNORECASE)
                if upside_match:
                    upside = upside_match.group(1).strip()

        if not upside and current_price and target_price:
            upside = _compute_upside(current_price, target_price)

        if current_price or target_price:
            return current_price, as_of, target_price, upside

    return "", "", "", ""


def parse_report_data(raw_text: str) -> dict:
    """Extracts variables and sections from the LLM markdown output."""
    data = {
        "ticker_full": "",
        "ticker_only": "",
        "company_name": "",
        "timeframe": "12 months",
        "confidence": "Medium",
        "confidence_note": "",
        "rating": "Hold",
        "rating_class": "hold",
        "current_price": "",
        "price_as_of": "",
        "target_price": "",
        "upside_text": "",
        "one_line_thesis": "",
        "fundamentals_md": "",
        "thesis_validation_md": "",
        "sector_macro_md": "",
        "catalysts_md": "",
        "investment_summary_md": "",
    }

    # 1. Extract Cover Metadata
    ticker_full, ticker_only, company_name = _parse_ticker_and_company(raw_text)
    data["ticker_full"] = ticker_full
    data["ticker_only"] = ticker_only
    data["company_name"] = company_name

    timeframe_match = re.search(
        r"(?:^|\n)\s*(?:[-*•]\s*)?(?:\d+\.\s*)?\*{0,2}Expected\s+Timeframe\*{0,2}\s*:?\s*(.*?)$",
        raw_text,
        re.MULTILINE | re.IGNORECASE,
    )
    if not timeframe_match:
        timeframe_match = re.search(
            r"(?:^|\n)\s*(?:[-*•]\s*)?(?:\*{0,2}|#+\s*)Investment\s+Thesis\*{0,2}\s*:?\s*(.*?)$",
            raw_text,
            re.MULTILINE | re.IGNORECASE,
        )
    if timeframe_match:
        tf = _strip_markdown(timeframe_match.group(1))
        if tf:
            data["timeframe"] = tf

    data["confidence"], data["confidence_note"] = _parse_confidence(raw_text)

    # 2. Extract Sections (Lenient matching of headers)
    data["fundamentals_md"] = extract_section(
        raw_text,
        r"(?:^|\n)\s*(?:\#+\s*)?(?:\*{0,2})(?:1\.\s*)?Fundamental Analysis(?:\*{0,2})",
        r"(?:^|\n)\s*(?:\#+\s*)?(?:\*{0,2})(?:2\.\s*)?Thesis Validation",
    )
    data["thesis_validation_md"] = extract_section(
        raw_text,
        r"(?:^|\n)\s*(?:\#+\s*)?(?:\*{0,2})(?:2\.\s*)?Thesis Validation(?:\*{0,2})",
        r"(?:^|\n)\s*(?:\#+\s*)?(?:\*{0,2})(?:3\.\s*)?Sector\s*&\s*Macro View",
    )
    data["sector_macro_md"] = extract_section(
        raw_text,
        r"(?:^|\n)\s*(?:\#+\s*)?(?:\*{0,2})(?:3\.\s*)?Sector\s*&\s*Macro View(?:\*{0,2})",
        r"(?:^|\n)\s*(?:\#+\s*)?(?:\*{0,2})(?:4\.\s*)?Catalyst Watch",
    )
    data["catalysts_md"] = extract_section(
        raw_text,
        r"(?:^|\n)\s*(?:\#+\s*)?(?:\*{0,2})(?:4\.\s*)?Catalyst Watch(?:\*{0,2})",
        r"(?:^|\n)\s*(?:\#+\s*)?(?:\*{0,2})(?:5\.\s*)?Investment Summary",
    )

    summary_raw = extract_section(
        raw_text,
        r"(?:^|\n)\s*(?:\#+\s*)?(?:\*{0,2})(?:5\.\s*)?Investment Summary(?:\*{0,2})",
        r"(?:^|\n)\s*(?:#+\s*\*{0,2}Conclusion\*{0,2}\b|\*{2}Conclusion\*{2}\s*:?\s*(?=\n|$))",
    )
    if not summary_raw:
        summary_raw = extract_section(
            raw_text,
            r"(?:^|\n)\s*(?:\#+\s*)?(?:\*{0,2})(?:5\.\s*)?Investment Summary(?:\*{0,2})",
        )

    data["rating"], data["rating_class"] = extract_rating(
        summary_raw, raw_text, ticker=data["ticker_only"] or "UNKNOWN"
    )
    (
        data["current_price"],
        data["price_as_of"],
        data["target_price"],
        data["upside_text"],
    ) = _parse_price_target(raw_text, summary_text=summary_raw)

    # Grab a clean one-line thesis preview for the cover page (prefer Final Verdict sentence)
    verdict_line = re.search(
        r"(?:^|\n)\s*(?:[-*•]\s*)?\*{0,2}Final\s+Verdict\*{0,2}\s*:?\s*(.*?)$",
        data["thesis_validation_md"] or raw_text,
        re.MULTILINE | re.IGNORECASE,
    )
    if verdict_line:
        vt = _strip_markdown(verdict_line.group(1))
        vt = re.sub(r"^(?:Bullish|Bearish|Neutral)\s*[:.\-–—]?\s*", "", vt, flags=re.IGNORECASE).strip()
        if vt:
            data["one_line_thesis"] = vt

    if not data["one_line_thesis"] and summary_raw:
        for line in summary_raw.splitlines():
            s = line.strip()
            if re.match(r"^[-*•◦]\s+", s) and not re.search(
                r"(?:5-Bullet|Thesis Summary|Stock Ticker|Final Recommendation|Confidence Level|Expected Timeframe|Current Stock Price)",
                s,
                re.IGNORECASE,
            ):
                data["one_line_thesis"] = _strip_markdown(s)
                break

    # Clean metadata lines already promoted to Cover Page from Investment Summary
    # (Strip the ENTIRE line including bullet markers so no blank bullets remain!)
    metadata_line_patterns = [
        r"^\s*(?:[-*•◦]\s*)?(?:\d+\.\s*)?\*{0,2}Stock\s+Ticker\s*/\s*Company\s+Name\*{0,2}\s*:?.*$",
        r"^\s*(?:[-*•◦]\s*)?(?:\d+\.\s*)?\*{0,2}(?:Final\s+Recommendation|Final\s+Verdict)\*{0,2}\s*:?.*$",
        r"^\s*(?:[-*•◦]\s*)?(?:\d+\.\s*)?\*{0,2}Confidence\s+Level\*{0,2}\s*:?.*$",
        r"^\s*(?:[-*•◦]\s*)?(?:\d+\.\s*)?\*{0,2}Expected\s+Timeframe\*{0,2}\s*:?.*$",
        r"^\s*(?:[-*•◦]\s*)?(?:\d+\.\s*)?\*{0,2}Current(?:\s+Stock)?\s+Price\s+vs\.?\s+Expected(?:\s+Stock)?\s+Price.*$",
        r"^\s*(?:[-*•◦]\s*)?(?:\d+\.\s*)?\*{0,2}Current(?:\s+Stock)?\s+Price(?:\s*\([^)]*\))?\*{0,2}\s*:.*$",
        r"^\s*(?:[-*•◦]\s*)?(?:\d+\.\s*)?\*{0,2}(?:Expected(?:\s+Stock)?\s+Price(?:\s*\([^)]*\))?|(?:10\s*[-–—]\s*12|12)\s*[- ]?Months?\s+(?:Price\s+Target|Target\s+Price|Expected\s+(?:Stock\s+)?Price)|(?:Price\s+Target|Target\s+Price)(?:\s*\([^)]*\))?)\*{0,2}\s*:.*$",
        r"^\s*(?:[-*•◦]\s*)?(?:\d+\.\s*)?\*{0,2}(?:Implied\s+)?(?:Upside|Downside)(?:\s*/\s*(?:Upside|Downside))?\*{0,2}\s*:.*$",
    ]
    summary_clean = summary_raw
    for pat in metadata_line_patterns:
        summary_clean = re.sub(pat, "", summary_clean, flags=re.MULTILINE | re.IGNORECASE)
    data["investment_summary_md"] = _clean_section_md(summary_clean)

    return data


def _build_metrics_strip_html(data: dict) -> str:
    """Builds the Cover Page Key Metrics Strip if price/target data is available."""
    cells = []
    if data["current_price"]:
        sub = f'<div class="metric-sub">{html_lib.escape(data["price_as_of"])}</div>' if data["price_as_of"] else ""
        cells.append(
            f'<div class="metric-cell">'
            f'<div class="metric-label">Current Price</div>'
            f'<div class="metric-value">{html_lib.escape(data["current_price"])}</div>'
            f'{sub}</div>'
        )
    if data["target_price"]:
        cells.append(
            f'<div class="metric-cell">'
            f'<div class="metric-label">Expected Price</div>'
            f'<div class="metric-value">{html_lib.escape(data["target_price"])}</div>'
            f'<div class="metric-sub">{html_lib.escape(data["timeframe"])}</div>'
            f'</div>'
        )
    if data["upside_text"]:
        is_neg = "-" in data["upside_text"] or "−" in data["upside_text"] or "downside" in data["upside_text"].lower()
        val_cls = "negative" if is_neg else "positive"
        label = "Implied Downside" if is_neg else "Implied Upside"
        # Split e.g. "+23.6% upside" into "+23.6%" and "Upside"
        pct_match = re.match(r"^([+\-−]?\d+(?:\.\d+)?%)\s*(.*)$", data["upside_text"])
        pct_val = pct_match.group(1) if pct_match else data["upside_text"]
        if not is_neg and pct_val and not pct_val.startswith("+"):
            pct_val = f"+{pct_val}"
        pct_sub = "vs. Current Price"
        cells.append(
            f'<div class="metric-cell">'
            f'<div class="metric-label">{label}</div>'
            f'<div class="metric-value {val_cls}">{html_lib.escape(pct_val)}</div>'
            f'<div class="metric-sub">{html_lib.escape(pct_sub)}</div>'
            f'</div>'
        )
    if not cells:
        return ""
    return f'<div class="metrics-strip">{"".join(cells)}</div>'


def build_html_report_text(
    final_state_or_data: dict,
    ticker: str,
    config=None,
    run_metadata: dict | None = None,
) -> str:
    """Reads template and populates it with parsed markdown data, returning populated HTML."""
    resources_root = Path(__file__).parent / "resources"
    template_path = resources_root / "investor-report-template.html"

    if not template_path.exists():
        raise FileNotFoundError(f"Required report template not found at {template_path}")

    html_template = template_path.read_text(encoding="utf-8")
    raw_text = final_state_or_data.get("market_report", "")
    data = parse_report_data(raw_text)

    if not data["ticker_only"]:
        data["ticker_only"] = ticker.upper()
        data["ticker_full"] = ticker.upper()
        data["company_name"] = ticker.upper()

    date_str = datetime.now().strftime("%d %B %Y").upper()

    confidence_note_html = ""
    if data["confidence_note"]:
        confidence_note_html = (
            f'<p class="conviction-note">{html_lib.escape(data["confidence_note"])}</p>'
        )

    metrics_strip_html = _build_metrics_strip_html(data)
    running_header_right = f'{data["ticker_full"]}  ·  {date_str}'.replace('"', "'")

    subs = {
        "{{DATE}}": html_lib.escape(date_str),
        "{{RUNNING_HEADER_RIGHT}}": running_header_right,
        "{{TICKER_FULL}}": html_lib.escape(data["ticker_full"]),
        "{{COMPANY_NAME}}": html_lib.escape(data["company_name"]),
        "{{TICKER_ONLY}}": html_lib.escape(data["ticker_only"]),
        "{{RATING_CLASS}}": html_lib.escape(data["rating_class"]),
        "{{RATING}}": html_lib.escape(data["rating"].upper()),
        "{{TIMEFRAME}}": html_lib.escape(data["timeframe"]),
        "{{CONFIDENCE}}": html_lib.escape(data["confidence"]),
        "{{CONFIDENCE_NOTE_HTML}}": confidence_note_html,
        "{{METRICS_STRIP_HTML}}": metrics_strip_html,
        "{{FUNDAMENTALS}}": parse_markdown_to_html(data["fundamentals_md"]),
        "{{THESIS_VALIDATION}}": parse_markdown_to_html(data["thesis_validation_md"]),
        "{{SECTOR_MACRO}}": parse_markdown_to_html(data["sector_macro_md"]),
        "{{CATALYSTS}}": parse_markdown_to_html(data["catalysts_md"]),
        "{{INVESTMENT_SUMMARY}}": parse_markdown_to_html(data["investment_summary_md"]),
    }

    for k, v in subs.items():
        html_template = html_template.replace(k, str(v))

    return html_template


def generate_pdf_report(
    final_state_or_data: dict,
    ticker: str,
    output_path,
    config=None,
    run_metadata: dict | None = None,
):
    """Populates HTML and prints PDF via Playwright directly to output_path."""
    pdf_bytes = generate_pdf_report_bytes(
        final_state_or_data, ticker, config, run_metadata=run_metadata
    )
    Path(output_path).write_bytes(pdf_bytes)


def _render_html_to_pdf_bytes(
    html_content: str,
    ticker: str,
    debug_html_path: str | Path | None = None,
    *,
    tagged: bool = True,
    outline: bool = True,
) -> bytes:
    """Renders HTML content to PDF via Playwright Chromium using a temporary local file:// URI
    inside resources/ so local @font-face WOFF2/TTF files load cleanly under strict route
    sandboxing. Awaits document.fonts.ready and closes Chromium in finally for 0 MB idle RAM."""
    resources_root = Path(__file__).parent / "resources"
    safe_ticker = re.sub(r"[^A-Za-z0-9_-]", "", str(ticker or "REPORT")) or "REPORT"
    temp_html_path = (
        resources_root
        / f"temp_report_{safe_ticker}_{datetime.now().strftime('%Y%m%d%H%M%S%f')}_{uuid.uuid4().hex[:6]}.html"
    )
    temp_html_path.write_text(html_content, encoding="utf-8")
    if debug_html_path:
        debug_p = Path(debug_html_path)
        debug_p.parent.mkdir(parents=True, exist_ok=True)
        debug_p.write_text(html_content, encoding="utf-8")

    file_url = temp_html_path.resolve().as_uri()
    allowed_prefix = resources_root.resolve().as_uri().rstrip("/") + "/"

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(args=["--disable-dev-shm-usage"])
            context = None
            try:
                context = browser.new_context()
                page = context.new_page()
                # Block all network requests and any file:// access outside resources_root
                # so injected HTML cannot exfiltrate local files or phone home.
                page.route(
                    "**/*",
                    lambda route: route.continue_()
                    if route.request.url.startswith(allowed_prefix)
                    else route.abort(),
                )
                page.goto(file_url, wait_until="networkidle")
                page.evaluate("() => document.fonts.ready")
                pdf_bytes = page.pdf(
                    width="8.5in",
                    height="11in",
                    print_background=True,
                    prefer_css_page_size=True,
                    outline=outline,
                    tagged=tagged,
                )
                return pdf_bytes
            finally:
                if context is not None:
                    context.close()
                browser.close()
    finally:
        if temp_html_path.exists():
            temp_html_path.unlink()


def generate_pdf_report_bytes(
    final_state_or_data: dict,
    ticker: str,
    config=None,
    run_metadata: dict | None = None,
) -> bytes:
    """Legacy fallback renderer: populates v1 HTML from raw markdown and prints PDF via Playwright."""
    html_content = build_html_report_text(
        final_state_or_data, ticker, config, run_metadata=run_metadata
    )
    return _render_html_to_pdf_bytes(html_content, ticker)


def generate_pdf_from_spec_bytes(
    spec,
    debug_html_path: str | Path | None = None,
    *,
    report_date: str | None = None,
) -> bytes:
    """Institutional v2 renderer: renders a validated ReportSpec to tagged, bookmarked PDF bytes."""
    from pdfgenerator.renderer import render_report_html

    html_content = render_report_html(spec, report_date=report_date)
    return _render_html_to_pdf_bytes(
        html_content,
        spec.cover.ticker.upper(),
        debug_html_path=debug_html_path,
        tagged=True,
        outline=True,
    )


def generate_pdf_from_spec(
    spec,
    output_path,
    debug_html_path: str | Path | None = None,
    *,
    report_date: str | None = None,
) -> Path:
    """Renders a validated ReportSpec and writes the resulting PDF to output_path."""
    pdf_bytes = generate_pdf_from_spec_bytes(
        spec,
        debug_html_path=debug_html_path,
        report_date=report_date,
    )
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(pdf_bytes)
    return out
