import asyncio
import logging
import os
import re
import sys
import tempfile
import traceback
from dotenv import load_dotenv

# Try to import discord and other required libraries, explaining how to install them if missing
try:
    import discord
    from discord.ext import commands
    import openai
    from fpdf import FPDF
except ImportError as e:
    print(f"Error: Missing dependency: {e}")
    print("Please run: pip install discord.py openai fpdf2 python-dotenv")
    if __name__ == "__main__":
        sys.exit(1)
    raise

# Load environment variables (such as DISCORD_BOT_TOKEN)
load_dotenv()

# Configure logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
logger = logging.getLogger("local_bot")

DISCORD_BOT_TOKEN = os.getenv("DISCORD_BOT_TOKEN")
LM_STUDIO_URL = os.getenv("LM_STUDIO_URL", "http://localhost:1234/v1")
LLM_MODEL_NAME = os.getenv("LLM_MODEL_NAME", "llama-model-name")  # LM studio default accepts any string if only one model is loaded
_LLM_TIMEOUT_SECONDS = 60.0
_TICKER_RE = re.compile(r"^[A-Z0-9.\-]{1,10}$")
_SECRET_RE = re.compile(
    r"(Bearer\s+|sk-[A-Za-z0-9_\-]{10,}|(?:api[_-]?key|token|auth|password)=)[^\s&'\"]*",
    re.IGNORECASE,
)


def _redact_secrets(text: object) -> str:
    redacted = str(text)
    if DISCORD_BOT_TOKEN:
        redacted = redacted.replace(DISCORD_BOT_TOKEN, "[REDACTED]")
    return _SECRET_RE.sub(
        lambda m: "[REDACTED]" if m.group(1).lower().startswith("sk-") else f"{m.group(1)}[REDACTED]",
        redacted,
    )


def _validate_ticker(raw: str) -> str | None:
    cleaned = (raw or "").strip().upper()
    if not cleaned or not _TICKER_RE.match(cleaned):
        return None
    if ".." in cleaned or not any(ch.isalnum() for ch in cleaned):
        return None
    return cleaned


def _extract_completion_text(response) -> str:
    choices = getattr(response, "choices", None) or []
    if not choices:
        raise ValueError("Local LLM returned no completion choices")
    message = getattr(choices[0], "message", None)
    content = (getattr(message, "content", None) or "").strip()
    if not content:
        raise ValueError("Local LLM returned empty completion content")
    return content


def _format_discord_error(exc: Exception, ticker: str) -> str:
    if isinstance(exc, (openai.APITimeoutError, TimeoutError, asyncio.TimeoutError)):
        reason = "the local LLM request timed out"
    elif isinstance(exc, openai.APIConnectionError):
        reason = "could not connect to the local LLM server"
    elif isinstance(exc, openai.APIError):
        reason = "the local LLM returned an upstream error"
    elif isinstance(exc, ValueError):
        reason = "the local LLM returned an empty response"
    else:
        reason = "an internal error occurred while generating the report"
    msg = f"❌ Analysis failed for **{ticker}**: {reason}. Check server logs for details."
    return msg[:300]


# Initialize clients
intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents)
ai_client = openai.OpenAI(
    base_url=LM_STUDIO_URL,
    api_key="lm-studio",
    timeout=_LLM_TIMEOUT_SECONDS,
)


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


def generate_pdf_report(ticker: str, content: str, output_path: str):
    """Compiles the text report into a clean PDF."""
    pdf = PDFReport()
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()

    # Title & Metadata
    pdf.set_font("helvetica", "B", 12)
    pdf.cell(0, 10, text=f"Ticker: {ticker}", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("helvetica", "I", 10)
    pdf.cell(
        0, 8, text="Generated via Local LLM (Studio LM + Llama)",
        new_x="LMARGIN", new_y="NEXT",
    )
    pdf.ln(5)

    # Body text
    pdf.set_font("helvetica", size=10)
    # Clean non-latin characters for simple PDF rendering
    cleaned_content = content.encode("latin-1", "replace").decode("latin-1")
    pdf.multi_cell(0, 6, text=cleaned_content)

    pdf.output(output_path)


@bot.event
async def on_ready():
    logger.info(f"Bot connected as {bot.user}")
    print(f"\nSuccessfully logged in as: {bot.user}")
    print("Bot is listening for commands like: !analyze AAPL\n")


@bot.command(name="analyze")
async def analyze(ctx, ticker: str):
    no_mentions = discord.AllowedMentions.none()
    validated = _validate_ticker(ticker)
    if not validated:
        await ctx.send(
            "❌ Invalid ticker symbol. Use 1–10 characters (`A-Z`, `0-9`, `.`, `-`), e.g. `!analyze AAPL`.",
            allowed_mentions=no_mentions,
        )
        return
    ticker = validated

    await ctx.send(
        f"🔍 Starting deep stock research on **{ticker}** using local LLM. This may take a moment...",
        allowed_mentions=no_mentions,
    )

    tmp_path = None
    upload_name = f"{ticker}_Analysis_Report.pdf"
    try:
        # Prompt definition
        system_prompt = (
            "You are a professional financial analyst. Provide a comprehensive stock report. "
            "Include sections for Company Overview, Key Metrics, Financial Health, "
            "Recent News/Catalysts, Technical Analysis summary, and Investment Thesis (Bull & Bear case)."
        )
        user_prompt = f"Please perform a deep analysis on the stock ticker: {ticker}."

        logger.info("Querying local LLM at %s for ticker %s...", LM_STUDIO_URL, ticker)

        response = await asyncio.to_thread(
            ai_client.chat.completions.create,
            model=LLM_MODEL_NAME,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.7,
            max_tokens=2048,
        )

        report_text = _extract_completion_text(response)
        logger.info("Received LLM analysis for %s. Compiling PDF...", ticker)

        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
            tmp_path = tmp.name

        await asyncio.to_thread(generate_pdf_report, ticker, report_text, tmp_path)

        logger.info("Uploading PDF %s to channel...", upload_name)
        with open(tmp_path, "rb") as f:
            discord_file = discord.File(f, filename=upload_name)
            try:
                await ctx.send(
                    content=f"📈 **Research Complete!** Here is your PDF stock report for **{ticker}**:",
                    file=discord_file,
                    allowed_mentions=no_mentions,
                )
            finally:
                discord_file.close()

    except Exception as exc:
        logger.error(
            "Failed to run analysis or generate report for %s:\n%s",
            ticker,
            _redact_secrets(traceback.format_exc()),
        )
        await ctx.send(
            _format_discord_error(exc, ticker),
            allowed_mentions=no_mentions,
        )
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                logger.warning("Could not remove temporary PDF %s", tmp_path)


if __name__ == "__main__":
    if not DISCORD_BOT_TOKEN:
        logger.error("DISCORD_BOT_TOKEN is not set in environment variables.")
        print("Please add 'DISCORD_BOT_TOKEN=your_token_here' to a .env file or your environment.")
        sys.exit(1)
    bot.run(DISCORD_BOT_TOKEN)
