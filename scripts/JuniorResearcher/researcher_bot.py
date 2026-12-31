import os
import discord
from discord.ext import commands
from openai import AsyncOpenAI
import httpx
import asyncio
import io
from datetime import datetime, timedelta, timezone
from dotenv import load_dotenv

# Ensure we can import the copied pdfgenerator
import sys
# The prompt is still in the root, so we go up twice to reach the root for the prompt path.
root_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, root_dir)

# Import pdfgenerator from the current directory
from pdfgenerator.generator import generate_pdf_report_bytes
from stockdb_client import fetch_db_data

load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))
load_dotenv() # Load root .env for discord token if needed

TOKEN = os.getenv("DISCORD_BOT_TOKEN")
# Primary LLM: Google AI Studio (Gemini OpenAI-compatible API).
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-4-neon").strip() or "gemini-4-neon"
# Step-2 web-grounded fact-checker (uses Google Search grounding via Gemini REST API).
FACT_CHECK_ENABLED = os.getenv("FACT_CHECK_ENABLED", "1").strip() != "0"
GEMINI_FACT_CHECK_MODEL = os.getenv("GEMINI_FACT_CHECK_MODEL", "gemini-helium").strip() or "gemini-helium"
# Fallback LLM: OpenRouter (OpenAI-compatible API).
OPENROUTER_API_KEY = os.getenv("OR_JuniorResearcherAPI")
# Fallback model on OpenRouter (slug, alias, or "@preset/<name>").
OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", "~deepseek/deepseek-pro-latest").strip() or "~deepseek/deepseek-pro-latest"
# low|medium|high|minimal for reasoning models; "" / unset ⇒ don't send it.
REASONING_EFFORT = os.getenv("OPENROUTER_REASONING_EFFORT", "").strip().lower()
REPORT_CACHE_DAYS = float(os.getenv("REPORT_CACHE_DAYS", "3"))

# Initialize Discord Bot
intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents)

# Primary (Gemini) and fallback (OpenRouter) LLM clients. Fall back to a
# placeholder key so import never crashes; `!research` checks keys cleanly.
gemini_client = AsyncOpenAI(
    base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
    api_key=GEMINI_API_KEY or "not-set",
)
ai_client = AsyncOpenAI(
    base_url="https://openrouter.ai/api/v1",
    api_key=OPENROUTER_API_KEY or "not-set",
)

@bot.event
async def on_ready():
    print(f'Logged in as {bot.user.name}', flush=True)
    if GEMINI_API_KEY:
        print(f'Primary LLM: Google AI Studio ({GEMINI_MODEL}); Fallback: OpenRouter ({OPENROUTER_MODEL}).', flush=True)
    else:
        print(f'Primary LLM: OpenRouter ({OPENROUTER_MODEL}) (GEMINI_API_KEY not set).', flush=True)

def _report_filename(ticker: str) -> str:
    return f"{ticker}_Research_Report.pdf"

async def find_recent_report(channel, ticker: str):
    """
    Look back through this channel's recent history for a PDF report the bot
    already posted for this ticker within REPORT_CACHE_DAYS. Sourcing this from
    Discord itself (rather than a local index) means it stays correct across
    restarts/redeploys with no extra persistence needed.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=REPORT_CACHE_DAYS)
    target_filename = _report_filename(ticker).upper()
    async for message in channel.history(after=cutoff, limit=1000, oldest_first=False):
        if message.author.id != bot.user.id:
            continue
        for attachment in message.attachments:
            if attachment.filename.upper() == target_filename:
                return message
    return None

async def fact_check_report(ticker: str, draft_report: str) -> str:
    """
    Runs a post-draft, web-grounded fact-check pass using Gemini + Google Search
    grounding right before PDF generation. Performs surgical factual fixes
    (latest GAAP/non-GAAP EPS, company-reported FCF, M&A closing/financing
    status, exchange, 52-week high/low) while preserving the draft's depth,
    structure, and numbers. Falls back cleanly to `draft_report` on any error.
    """
    if not FACT_CHECK_ENABLED or not GEMINI_API_KEY:
        return draft_report

    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_FACT_CHECK_MODEL}:generateContent"
    )
    system_prompt = (
        "You are a meticulous equity research fact-checker with live Google Search access. "
        "You MUST use Google Search to verify factual claims in the draft report against current "
        "filings, earnings releases, and press releases, then make ONLY surgical factual corrections "
        "without dropping analysis, peer comps, or introducing typos."
    )
    user_prompt = (
        f"Today's date is {today_str}. Fact-check the following equity research draft for {ticker} "
        f"using Google Search BEFORE it is rendered to PDF.\n\n"
        f"MANDATORY CHECKS (verify each via Google Search):\n"
        f"1. Latest reported quarter earnings: verify BOTH GAAP and non-GAAP diluted EPS vs. consensus "
        f"estimate (beat vs. miss) — do not trust stale/incorrect EPS numbers in the draft.\n"
        f"2. Latest quarter Free Cash Flow: verify company-reported FCF (note if capitalized software "
        f"or similar items are deducted from OCF minus CapEx).\n"
        f"3. M&A / acquisitions / major deals mentioned: verify whether the deal is still pending or "
        f"already CLOSED, the exact closing date, and any disclosed cash/stock financing mix.\n"
        f"4. Exchange, current share price, and 52-week high/low: fix any wrong exchange or technical "
        f"resistance level that exceeds the actual 52-week high.\n\n"
        f"STRICT EDITING RULES:\n"
        f"- Output ONLY the corrected full markdown report (no preamble, no changelog, no meta-commentary).\n"
        f"- Make SURGICAL edits only: preserve ALL existing depth (peer comps, valuation math, indicators, "
        f"negative signs like -$31.51M, analyst Buy/Hold/Sell counts, and exact dates).\n"
        f"- Preserve ALL 5 exact section headers (1. Fundamental Analysis, 2. Thesis Validation, "
        f"3. Sector & Macro View, 4. Catalyst Watch, 5. Investment Summary) and all required fields "
        f"(Stock Ticker / Company Name, Final Recommendation, Confidence Level, Expected Timeframe).\n"
        f"- Update thesis/summary bullets ONLY where directly affected by a corrected fact.\n\n"
        f"DRAFT REPORT:\n{draft_report}"
    )
    payload = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "tools": [{"google_search": {}}],
        "generationConfig": {
            "temperature": 0.1,
            "maxOutputTokens": 16000,
        },
    }

    try:
        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(
                url,
                headers={"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"},
                json=payload,
            )
            resp.raise_for_status()
            body = resp.json()

        candidates = body.get("candidates") or []
        cand = candidates[0] if candidates else {}
        finish_reason = (cand.get("finishReason") or "").upper()
        parts = (cand.get("content") or {}).get("parts") or []
        checked = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
        queries = (cand.get("groundingMetadata") or {}).get("webSearchQueries") or []

        required_headers = ("Fundamental Analysis", "Thesis Validation", "Investment Summary")
        if (
            finish_reason == "STOP"
            and checked
            and len(checked) >= len(draft_report) * 0.5
            and all(h.lower() in checked.lower() for h in required_headers)
        ):
            print(
                f"Fact-check pass ({GEMINI_FACT_CHECK_MODEL}) for {ticker}: "
                f"draft={len(draft_report)} chars -> checked={len(checked)} chars, "
                f"finish_reason={finish_reason}, search_queries={queries}",
                flush=True,
            )
            return checked

        print(
            f"WARNING: Fact-check output for {ticker} failed sanity check "
            f"(finish_reason={finish_reason or 'MISSING'}, checked={len(checked)} chars, "
            f"search_queries={queries}); using original draft.",
            flush=True,
        )
        return draft_report
    except Exception as fc_err:
        print(
            f"WARNING: Fact-check pass failed for {ticker}: {fc_err} — using original draft.",
            flush=True,
        )
        return draft_report


@bot.command(name="research")
async def research(ctx, ticker: str):
    """Researches a stock ticker using an LLM and generates a PDF report."""
    ticker = ticker.upper()

    cached_message = await find_recent_report(ctx.channel, ticker)
    if cached_message:
        await cached_message.reply(
            f"📄 Here you go! **{ticker}** was already researched in the last "
            f"{REPORT_CACHE_DAYS:g} days — no need to regenerate."
        )
        return

    default_msg = "🔍 Fetching live data, cleaning, and computing for **{ticker}**. This might take a while..."
    custom_msg = os.getenv("DISCORD_LOADING_MESSAGE", default_msg)
    msg_text = custom_msg.replace("{ticker}", ticker)
    msg = await ctx.send(msg_text)

    try:
        # Load prompt template from the same directory as the script
        prompt_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "research_prompt_input.txt")
        with open(prompt_path, "r", encoding="utf-8") as f:
            prompt_template = f.read()
        
        # Fetch live data from the database without blocking Discord's event loop
        db_data = await asyncio.to_thread(fetch_db_data, ticker)

        # fetch_db_data() returns a plain sentinel string (rather than raising)
        # when stockDB has nothing for this symbol or is unreachable. Distinguish
        # DB outages from invalid tickers and log the real error.
        if db_data.startswith("Error fetching from stockDB:"):
            print(f"ERROR: stockDB failure for {ticker}: {db_data}", flush=True)
            await msg.delete()
            await ctx.reply(
                f"⚠️ The market database is temporarily unavailable while looking up "
                f"**{ticker}**. Please try again in a few minutes."
            )
            return
        if db_data.startswith("No data found in stockDB for"):
            await msg.delete()
            await ctx.reply(
                f"❌ **{ticker}** doesn't look like a valid ticker to me — I couldn't find any "
                f"market data for it. Double-check the symbol and try again."
            )
            return

        # Inject data into prompt
        prompt = prompt_template.replace("{TICKER}", ticker)
        prompt = prompt.replace("{FINVIZ_DATA}", db_data)

        # Call the LLM: Gemini primary -> OpenRouter automatic fallback.
        if not GEMINI_API_KEY and not OPENROUTER_API_KEY:
            await ctx.send("❌ Error: neither GEMINI_API_KEY nor OR_JuniorResearcherAPI is set.")
            return

        max_tokens = int(os.getenv("OPENROUTER_MAX_TOKENS", "8000"))
        messages = [
            {"role": "system", "content": "You are a professional equity research analyst."},
            {"role": "user", "content": prompt},
        ]
        response = None
        if GEMINI_API_KEY and GEMINI_MODEL:
            try:
                g_kwargs = dict(
                    model=GEMINI_MODEL,
                    messages=messages,
                    temperature=0.3,
                    max_tokens=max_tokens,
                )
                if REASONING_EFFORT:
                    g_kwargs["reasoning_effort"] = REASONING_EFFORT
                response = await gemini_client.chat.completions.create(**g_kwargs)
                if not (response.choices and response.choices[0].message.content):
                    raise ValueError("empty response from Gemini")
            except Exception as g_err:
                print(f"Gemini ({GEMINI_MODEL}) failed for {ticker}: {g_err} — falling back to OpenRouter")
                response = None
                if not OPENROUTER_API_KEY:
                    raise

        if response is None:
            create_kwargs = dict(
                model=OPENROUTER_MODEL,
                messages=messages,
                temperature=0.3,
                # Counts reasoning + visible tokens; give reasoning models room so the
                # report isn't cut off mid-section.
                max_tokens=max_tokens,
            )
            if REASONING_EFFORT:
                create_kwargs["extra_body"] = {"reasoning": {"effort": REASONING_EFFORT}}
            response = await ai_client.chat.completions.create(**create_kwargs)

        choice = response.choices[0]
        llm_output = choice.message.content
        if getattr(choice, "finish_reason", "") == "length":
            await ctx.send(
                f"⚠️ **{ticker}**: the model hit its token limit and the report may be "
                f"truncated. Raise OPENROUTER_MAX_TOKENS or lower OPENROUTER_REASONING_EFFORT."
            )

        # Post-draft web-grounded fact-check pass before PDF generation
        if FACT_CHECK_ENABLED and GEMINI_API_KEY:
            await msg.edit(content=f"🔎 Fact-checking **{ticker}** report against live web data...")
            llm_output = await fact_check_report(ticker, llm_output)

        # Generate PDF Bytes using generator
        await msg.edit(content=f"📄 Generating PDF report for **{ticker}**...")
        
        # The generator expects raw reports text mapped to one of its expected categories, 
        # or it can distill the raw text itself. Passing it as 'market_report' works.
        data = {"market_report": llm_output}
        
        # Run synchronous Playwright PDF generation in a thread
        pdf_bytes = await asyncio.to_thread(generate_pdf_report_bytes, data, ticker)
        
        # Save both MD and PDF to local output directory
        dt_str = datetime.now().strftime("%Y%m%d_%H%M%S")
        report_dir = os.path.join(root_dir, "output", "reports", f"{ticker}_{dt_str}")
        os.makedirs(report_dir, exist_ok=True)
        
        md_path = os.path.join(report_dir, f"{ticker}_Research_Report.md")
        with open(md_path, "w", encoding="utf-8") as f:
            f.write(llm_output)
            
        pdf_path = os.path.join(report_dir, f"{ticker}_Research_Report.pdf")
        with open(pdf_path, "wb") as f:
            f.write(pdf_bytes)
            
        print(f"Saved {ticker} reports to {report_dir}", flush=True)
        
        # Send back to Discord BEFORE deleting the status message so upload
        # errors can still edit the status message to inform the user.
        pdf_file = discord.File(fp=io.BytesIO(pdf_bytes), filename=_report_filename(ticker))
        await ctx.send(content=f"✅ Here is your research report for **{ticker}**:", file=pdf_file)
        try:
            await msg.delete()
        except discord.HTTPException:
            pass

    except Exception as e:
        err_text = f"❌ An error occurred while researching **{ticker}**: {str(e)}"
        try:
            await msg.edit(content=err_text)
        except discord.HTTPException:
            await ctx.send(err_text)
        print(f"Error researching {ticker}: {e}", flush=True)

if __name__ == "__main__":
    if not TOKEN:
        print("ERROR: DISCORD_BOT_TOKEN environment variable not set.")
    else:
        print("Starting bot...")
        bot.run(TOKEN)
