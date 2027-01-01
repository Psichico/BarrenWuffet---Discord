import os
import sys
import time
import logging
from dotenv import load_dotenv

try:
    import requests
    import openai
except ImportError as e:
    print(f"Error: Missing dependency: {e}")
    print("Please run: pip install requests openai python-dotenv")
    if __name__ == "__main__":
        sys.exit(1)
    raise

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
logger = logging.getLogger("local_client")

# Configuration
SERVER_URL = os.getenv("SERVER_URL", "http://your-render-server.onrender.com")
TRADING_AGENTS_API_KEY = os.getenv("TRADING_AGENTS_API_KEY", "").strip()
LM_STUDIO_URL = os.getenv("LM_STUDIO_URL", "http://localhost:1234/v1")
LLM_MODEL_NAME = os.getenv("LLM_MODEL_NAME", "llama-model-name")
POLL_INTERVAL_SECONDS = int(os.getenv("POLL_INTERVAL_SECONDS", 10))
_LLM_TIMEOUT_SECONDS = 60.0

ai_client = openai.OpenAI(
    base_url=LM_STUDIO_URL,
    api_key="lm-studio",
    timeout=_LLM_TIMEOUT_SECONDS,
)


def _extract_completion_text(response) -> str:
    choices = getattr(response, "choices", None) or []
    if not choices:
        raise ValueError("Local LLM returned no completion choices")
    message = getattr(choices[0], "message", None)
    content = (getattr(message, "content", None) or "").strip()
    if not content:
        raise ValueError("Local LLM returned empty completion content")
    return content


def poll_once() -> bool:
    """Executes a single poll/compute/submit iteration. Returns True if a report was uploaded."""
    try:
        # 1. Poll the server for work
        auth_headers = {"X-API-Key": TRADING_AGENTS_API_KEY} if TRADING_AGENTS_API_KEY else {}
        poll_endpoint = f"{SERVER_URL.rstrip('/')}/pending-analysis"
        resp = requests.get(poll_endpoint, headers=auth_headers, timeout=10)

        if resp.status_code == 200:
            data = resp.json()
            ticker = data.get("ticker")

            if ticker:
                logger.info("🔔 Found pending analysis request for: %s", ticker)

                # 2. Query Local LLM
                system_prompt = (
                    "You are a professional financial analyst. Provide a comprehensive stock report. "
                    "Include sections for Company Overview, Key Metrics, Financial Health, "
                    "Recent News/Catalysts, Technical Analysis summary, and Investment Thesis (Bull & Bear case)."
                )
                user_prompt = f"Please perform a deep analysis on the stock ticker: {ticker}."

                logger.info("Running LLM analysis on local laptop using %s...", LLM_MODEL_NAME)

                response = ai_client.chat.completions.create(
                    model=LLM_MODEL_NAME,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    temperature=0.7,
                    max_tokens=2048,
                )
                report_text = _extract_completion_text(response)
                logger.info("LLM analysis generated successfully.")

                # 3. Submit report back to the server
                submit_endpoint = f"{SERVER_URL.rstrip('/')}/submit-report"
                submit_data = {
                    "ticker": ticker,
                    "report_text": report_text,
                }

                logger.info("Uploading analysis back to server %s...", submit_endpoint)
                submit_resp = requests.post(
                    submit_endpoint, json=submit_data, headers=auth_headers, timeout=15
                )

                if submit_resp.status_code == 200:
                    logger.info("✓ Analysis for %s successfully uploaded and queued for Discord delivery.", ticker)
                    return True
                logger.error("Failed to upload analysis: %s | %s", submit_resp.status_code, submit_resp.text)
        else:
            logger.error("Failed to poll server: %s", resp.status_code)

    except requests.RequestException as e:
        logger.error("Network error: %s", e)
    except Exception:
        logger.exception("Unexpected error in main polling loop")
    return False


def poll_and_process():
    """Polls the server queue and processes any tickers found."""
    logger.info("Starting local polling daemon (polling %s every %ss)...", SERVER_URL, POLL_INTERVAL_SECONDS)

    while True:
        poll_once()
        time.sleep(POLL_INTERVAL_SECONDS)


if __name__ == "__main__":
    if SERVER_URL == "http://your-render-server.onrender.com" or not SERVER_URL:
        print("Please configure your 'SERVER_URL' in a .env file first.")
        sys.exit(1)

    poll_and_process()
