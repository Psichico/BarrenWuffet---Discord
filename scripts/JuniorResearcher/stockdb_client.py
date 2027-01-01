import sys
import os
from datetime import date
from dotenv import load_dotenv

try:
    from stockdb.agent_api import get_snapshot
except ImportError:  # pragma: no cover — stockdb is installed in container/runtime
    get_snapshot = None  # type: ignore[assignment]

def fetch_db_data(ticker: str) -> str:
    """
    Fetches data from the HerkshireBathaway stockdb.
    This replaces the need for yfinance or finviz.
    """
    load_dotenv()
    try:
        if get_snapshot is None:
            raise ImportError("stockdb package is not installed")
        # get_snapshot defaults to today's date
        # explicitly enabling ingest_if_missing and refresh_if_stale
        # Widened news window (90 days / up to 1000 items) so catalysts like the
        # last earnings call / guidance don't age out of a narrow default window -
        # build_text_summary() only ever prints the 5 newest headlines, so we also
        # pass a compact slice of the fuller news list through as raw data below.
        snapshot = get_snapshot(ticker, ingest_if_missing=True, refresh_if_stale=True, news_days=90, news_limit=1000)
        if snapshot:
            # We want to give the LLM the summary text AND the raw fundamentals/company data
            # so it doesn't hallucinate missing data (like Q4 2026 revenue).
            summary = snapshot.get("summary_text", "")

            import json

            # Compact news items so a 90-day window doesn't blow up the prompt,
            # while keeping short summaries on the 20 newest items so recent
            # earnings / M&A financing details aren't lost.
            recent_news = []
            for idx, n in enumerate(snapshot.get("news") or []):
                item = {
                    "date": n.get("published_at"),
                    "headline": n.get("headline"),
                    "sentiment": n.get("sentiment_label"),
                }
                if idx < 20 and n.get("summary"):
                    item["summary"] = str(n.get("summary")).strip()[:240]
                recent_news.append(item)

            # Extract important data without flooding context window with 60 days of daily price bars
            extracted = {
                "company_overview": snapshot.get("company"),
                "fundamentals": snapshot.get("fundamentals"),
                "recent_news": recent_news,
            }

            raw_data_str = json.dumps(extracted, separators=(",", ":"))

            return f"{summary}\n\nRAW DATA (Use this for fundamental analysis):\n{raw_data_str}"
            
        return f"No data found in stockDB for {ticker}."
    except Exception as e:
        return f"Error fetching from stockDB: {e}"


def extract_ticker_meta(db_data: str) -> dict:
    """Deterministically extracts cover metadata (exchange, company_name, sector)
    from the RAW DATA JSON block already embedded in fetch_db_data() output."""
    import json

    marker = "RAW DATA (Use this for fundamental analysis):\n"
    idx = db_data.find(marker)
    if idx == -1:
        return {}
    try:
        payload = json.loads(db_data[idx + len(marker):])
    except (ValueError, TypeError):
        return {}

    overview = payload.get("company_overview") or {}
    if not isinstance(overview, dict):
        return {}

    exchange = overview.get("exchange") or overview.get("Exchange")
    company_name = (
        overview.get("name")
        or overview.get("company_name")
        or overview.get("Name")
    )
    sector = overview.get("sector") or overview.get("Sector")
    industry = overview.get("industry") or overview.get("Industry")
    if sector and industry and str(industry).lower() not in str(sector).lower():
        sector_tag = f"{sector} / {industry}"
    else:
        sector_tag = sector or industry

    meta = {}
    if exchange:
        meta["exchange"] = str(exchange).strip().upper()
    if company_name:
        meta["company_name"] = str(company_name).strip()
    if sector_tag:
        meta["sector"] = str(sector_tag).strip()
    return meta
