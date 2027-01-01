from collections import deque
import hmac
import json
import logging
import os
import re
import sys
import tempfile
import threading
import requests
from dotenv import load_dotenv

try:
    from fastapi import Depends, FastAPI, Header, HTTPException, BackgroundTasks
    from pydantic import BaseModel, Field
    from fpdf import FPDF
except ImportError as e:
    print(f"Error: Missing dependency: {e}")
    print("Please run: pip install fastapi uvicorn fpdf2 pydantic requests python-dotenv")
    if __name__ == "__main__":
        sys.exit(1)
    raise

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
logger = logging.getLogger("server_service")

DISCORD_NEWS_WEBHOOK_URL = os.getenv("DISCORD_NEWS_WEBHOOK_URL")
TRADING_AGENTS_API_KEY = os.getenv("TRADING_AGENTS_API_KEY", "").strip()
_TICKER_RE = re.compile(r"^[A-Z0-9.\-]{1,10}$")


def _require_api_key(x_api_key: str = Header(default="", alias="X-API-Key")) -> None:
    if not TRADING_AGENTS_API_KEY:
        raise HTTPException(status_code=503, detail="Server API key not configured")
    if not hmac.compare_digest(x_api_key, TRADING_AGENTS_API_KEY):
        raise HTTPException(status_code=401, detail="Unauthorized")


def _validate_ticker(raw: str) -> str:
    ticker = (raw or "").upper().strip()
    if not _TICKER_RE.match(ticker) or ".." in ticker or not any(ch.isalnum() for ch in ticker):
        raise HTTPException(status_code=400, detail="Invalid ticker symbol")
    return ticker

app = FastAPI(title="Stock Analysis Queue Server")

# Bounded, thread-safe in-memory queue (in production, use SQLite/PostgreSQL/Redis)
MAX_PENDING_TICKERS = max(1, int(os.getenv("MAX_PENDING_TICKERS", "100")))
PENDING_TICKERS: deque[str] = deque()
_QUEUE_LOCK = threading.Lock()


class AnalysisRequest(BaseModel):
    ticker: str


class AnalysisSubmission(BaseModel):
    ticker: str
    report_text: str = Field(..., min_length=1, max_length=200_000)


class PDFReport(FPDF):
    """Simple PDF styling helper using FPDF2."""
    def header(self):
        self.set_font("helvetica", "B", 15)
        self.cell(
            0, 10, text="Stock Analysis Report", border=False,
            new_x="LMARGIN", new_y="NEXT", align="C",
        )
        self.ln(5)

    def footer(self):
        self.set_y(-15)
        self.set_font("helvetica", "I", 8)
        self.cell(0, 10, text=f"Page {self.page_no()}/{{nb}}", align="C")


def send_to_discord(ticker: str, report_text: str):
    """Compiles the report to PDF and sends it via Discord Webhook."""
    if not DISCORD_NEWS_WEBHOOK_URL:
        logger.error("DISCORD_NEWS_WEBHOOK_URL is not configured.")
        return

    safe_ticker = _TICKER_RE.match(ticker) and ticker or "UNKNOWN"
    upload_name = f"{safe_ticker}_Analysis_Report.pdf"
    tmp_path = None

    # Generate PDF in a safe temporary file (never using raw user input as a path)
    try:
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
            tmp_path = tmp.name

        pdf = PDFReport()
        pdf.set_auto_page_break(auto=True, margin=15)
        pdf.add_page()
        
        pdf.set_font("helvetica", "B", 12)
        pdf.cell(0, 10, text=f"Ticker: {safe_ticker}", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("helvetica", "I", 10)
        pdf.cell(
            0, 8, text="Generated via Local LLM (Studio LM + Llama)",
            new_x="LMARGIN", new_y="NEXT",
        )
        pdf.ln(5)

        pdf.set_font("helvetica", size=10)
        cleaned_content = report_text.encode("latin-1", "replace").decode("latin-1")
        pdf.multi_cell(0, 6, text=cleaned_content)
        pdf.output(tmp_path)

        # Post to Discord Webhook
        payload = {"content": f"📊 **New Analysis Report Available!** Here is the deep research for **{safe_ticker}**:"}
        with open(tmp_path, "rb") as f:
            files = {
                "payload_json": (None, json.dumps(payload), "application/json"),
                "file": (upload_name, f, "application/pdf"),
            }
            logger.info("Sending PDF for %s to Discord webhook...", safe_ticker)
            resp = requests.post(DISCORD_NEWS_WEBHOOK_URL, files=files, timeout=30)
            if resp.status_code >= 300:
                logger.error("Discord API returned status code %s: %s", resp.status_code, resp.text)
            else:
                logger.info("Successfully posted report to Discord.")

    except Exception:
        logger.exception("Error generating or sending PDF report")
    finally:
        # Clean up local PDF file
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)


@app.post("/request-analysis", dependencies=[Depends(_require_api_key)])
def request_analysis(req: AnalysisRequest):
    """Endpoint called by user's script to queue a ticker."""
    ticker = _validate_ticker(req.ticker)

    with _QUEUE_LOCK:
        if len(PENDING_TICKERS) >= MAX_PENDING_TICKERS:
            raise HTTPException(
                status_code=429,
                detail=f"Analysis queue is full (max {MAX_PENDING_TICKERS})",
            )
        PENDING_TICKERS.append(ticker)
        position = len(PENDING_TICKERS)
    logger.info("Queued analysis request for: %s (position %d)", ticker, position)
    return {"status": "queued", "ticker": ticker, "position": position}


@app.get("/pending-analysis", dependencies=[Depends(_require_api_key)])
def get_pending():
    """Endpoint polled by the home laptop to get work."""
    with _QUEUE_LOCK:
        ticker = PENDING_TICKERS.popleft() if PENDING_TICKERS else None
    if ticker is not None:
        logger.info("Dispatched ticker %s to client", ticker)
        return {"ticker": ticker}
    return {"ticker": None}


@app.post("/submit-report", dependencies=[Depends(_require_api_key)])
def submit_report(submission: AnalysisSubmission, background_tasks: BackgroundTasks):
    """Endpoint called by the home laptop to upload the report."""
    ticker = _validate_ticker(submission.ticker)
    logger.info(f"Received completed report for {ticker}")
    # Run PDF generation & discord post asynchronously in background
    background_tasks.add_task(send_to_discord, ticker, submission.report_text)
    return {"status": "accepted"}


if __name__ == "__main__":
    import uvicorn
    # In Render, port is supplied via the PORT environment variable
    port = int(os.getenv("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
