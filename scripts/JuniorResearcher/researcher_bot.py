import asyncio
import io
import os
import traceback
from datetime import datetime, timedelta, timezone
import discord
from discord.ext import commands
from dotenv import load_dotenv
import httpx
from openai import AsyncOpenAI

# Ensure we can import the copied pdfgenerator
import sys
# The prompt is still in the root, so we go up twice to reach the root for the prompt path.
root_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, root_dir)

# Import pdfgenerator from the current directory
from pdfgenerator.generator import generate_pdf_from_spec_bytes, generate_pdf_report_bytes
from pdfgenerator.report_agent import build_report_spec_async, load_provider_config
from stockdb_client import extract_ticker_meta, fetch_db_data
from bot_helpers import (
    InFlightTickers,
    classify_research_error,
    extract_chat_content,
    prune_report_archive,
    redact_secrets,
    safe_ticker,
    validate_ticker,
)

load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))
load_dotenv() # Load root .env for discord token if needed

TOKEN = os.getenv("DISCORD_BOT_TOKEN")
# Stage 1 (Research Draft): Google AI Studio primary -> OpenRouter fallback.
# Dedicated keys preferred; shared GEMINI_API_KEY remains a clean fallback.
GEMINI_API_KEY = (
    os.getenv("G_JuniorResearcherAPI", "").strip()
    or os.getenv("GEMINI_API_KEY", "").strip()
    or None
)
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-4-neon").strip() or "gemini-4-neon"
# Stage 2 (Web-grounded Fact-Checker): Google AI Studio (Google Search) primary
# -> OpenRouter web-search plugin fallback (OR_FactCheckerAPI).
FACT_CHECK_ENABLED = os.getenv("FACT_CHECK_ENABLED", "1").strip() != "0"
GEMINI_FACT_CHECK_API_KEY = (
    os.getenv("G_FactCheckerAPI", "").strip()
    or os.getenv("GEMINI_API_KEY", "").strip()
    or None
)
GEMINI_FACT_CHECK_MODEL = os.getenv("GEMINI_FACT_CHECK_MODEL", "gemini-helium").strip() or "gemini-helium"
OPENROUTER_FACT_CHECK_API_KEY = os.getenv("OR_FactCheckerAPI", "").strip() or None
OPENROUTER_FACT_CHECK_MODEL = (
    os.getenv("OPENROUTER_FACT_CHECK_MODEL", "~deepseek/deepseek-v4-flash-latest").strip()
    or "~deepseek/deepseek-v4-flash-latest"
)
# Fallback LLM for Stage 1: OpenRouter (OpenAI-compatible API).
OPENROUTER_API_KEY = os.getenv("OR_JuniorResearcherAPI")
# Fallback model on OpenRouter (slug, alias, or "@preset/<name>").
OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", "~deepseek/deepseek-pro-latest").strip() or "~deepseek/deepseek-pro-latest"
# low|medium|high|minimal for reasoning models; "" / unset ⇒ don't send it.
REASONING_EFFORT = os.getenv("OPENROUTER_REASONING_EFFORT", "").strip().lower()
REPORT_CACHE_DAYS = float(os.getenv("REPORT_CACHE_DAYS", "3"))
# How many report folders to keep under output/reports/ (oldest pruned first).
# 0 disables local archiving entirely (the PDF is still posted to Discord).
REPORT_ARCHIVE_KEEP = max(0, int(os.getenv("REPORT_ARCHIVE_KEEP", "20")))

# Only one headless Chromium render at a time: each launch costs ~250-400 MB RSS
# on a 1 GB e2-micro shared with Postgres and news-bot.
_PDF_RENDER_SEMAPHORE = asyncio.Semaphore(1)
# Tickers currently being researched, so duplicate `!research X` requests don't
# run the whole LLM + render pipeline twice.
_IN_FLIGHT_TICKERS = InFlightTickers()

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
        print(f'Primary LLM: OpenRouter ({OPENROUTER_MODEL}) (G_JuniorResearcherAPI / GEMINI_API_KEY not set).', flush=True)


def _known_secrets() -> tuple[str | None, ...]:
    return (
        TOKEN,
        GEMINI_API_KEY,
        OPENROUTER_API_KEY,
        GEMINI_FACT_CHECK_API_KEY,
        OPENROUTER_FACT_CHECK_API_KEY,
    )


def _report_filename(ticker: str) -> str:
    return f"{safe_ticker(ticker)}_Research_Report.pdf"


async def find_recent_report(channel, ticker: str):
    """
    Look back through this channel's recent history for a PDF report the bot
    already posted for this ticker within REPORT_CACHE_DAYS. Sourcing this from
    Discord itself (rather than a local index) means it stays correct across
    restarts/redeploys with no extra persistence needed.
    """
    if REPORT_CACHE_DAYS <= 0:
        return None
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
    Runs a post-draft, web-grounded fact-check pass right before PDF generation.
    Primary: Gemini REST + Google Search grounding (`G_FactCheckerAPI` -> `GEMINI_API_KEY`).
    Fallback: OpenRouter + web plugin (`OR_FactCheckerAPI`).
    Falls back cleanly to `draft_report` on any error.
    """
    if not FACT_CHECK_ENABLED or (not GEMINI_FACT_CHECK_API_KEY and not OPENROUTER_FACT_CHECK_API_KEY):
        return draft_report

    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    system_prompt = (
        "You are a meticulous equity research fact-checker with live web search access. "
        "You MUST use web search to verify factual claims in the draft report against current "
        "filings, earnings releases, and press releases, then make ONLY surgical factual corrections "
        "without dropping analysis, peer comps, or introducing typos."
    )
    user_prompt = (
        f"Today's date is {today_str}. Fact-check the following equity research draft for {ticker} "
        f"using live web search BEFORE it is rendered to PDF.\n\n"
        f"MANDATORY CHECKS (verify each via web search):\n"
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

    required_headers = ("Fundamental Analysis", "Thesis Validation", "Investment Summary")

    def _passes_sanity(checked_text: str) -> bool:
        return (
            bool(checked_text)
            and len(checked_text) >= len(draft_report) * 0.5
            and all(h.lower() in checked_text.lower() for h in required_headers)
        )

    # 1. Primary: Google AI Studio (Gemini REST + Google Search grounding)
    if GEMINI_FACT_CHECK_API_KEY:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{GEMINI_FACT_CHECK_MODEL}:generateContent"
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
                    headers={"x-goog-api-key": GEMINI_FACT_CHECK_API_KEY, "Content-Type": "application/json"},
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

            if finish_reason == "STOP" and _passes_sanity(checked):
                print(
                    f"Fact-check pass ({GEMINI_FACT_CHECK_MODEL}) for {ticker}: "
                    f"draft={len(draft_report)} chars -> checked={len(checked)} chars, "
                    f"finish_reason={finish_reason}, search_queries={queries}",
                    flush=True,
                )
                return checked

            print(
                f"WARNING: Gemini fact-check output for {ticker} failed sanity check "
                f"(finish_reason={finish_reason or 'MISSING'}, checked={len(checked)} chars, "
                f"search_queries={queries}).",
                flush=True,
            )
        except Exception as fc_err:
            print(
                f"WARNING: Gemini fact-check pass failed for {ticker}: "
                f"{redact_secrets(fc_err, _known_secrets())}.",
                flush=True,
            )

    # 2. Fallback: OpenRouter with web-search plugin (`OR_FactCheckerAPI`)
    if OPENROUTER_FACT_CHECK_API_KEY:
        try:
            or_payload = {
                "model": OPENROUTER_FACT_CHECK_MODEL,
                "temperature": 0.1,
                "max_tokens": 16000,
                "plugins": [{"id": "web"}],
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            }
            async with httpx.AsyncClient(timeout=120.0) as client:
                resp = await client.post(
                    "https://openrouter.ai/api/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {OPENROUTER_FACT_CHECK_API_KEY}",
                        "Content-Type": "application/json",
                    },
                    json=or_payload,
                )
                resp.raise_for_status()
                body = resp.json()

            choices = body.get("choices") or []
            choice0 = choices[0] if choices else {}
            finish_reason = str(choice0.get("finish_reason") or "").lower()
            checked = ((choice0.get("message") or {}).get("content") or "").strip()

            if finish_reason == "stop" and _passes_sanity(checked):
                print(
                    f"Fact-check fallback (OpenRouter {OPENROUTER_FACT_CHECK_MODEL}) for {ticker}: "
                    f"draft={len(draft_report)} chars -> checked={len(checked)} chars",
                    flush=True,
                )
                return checked

            print(
                f"WARNING: OpenRouter fact-check output for {ticker} failed sanity check "
                f"(finish_reason={finish_reason or 'MISSING'}, checked={len(checked)} chars); "
                f"using original draft.",
                flush=True,
            )
        except Exception as or_err:
            print(
                f"WARNING: OpenRouter fact-check fallback failed for {ticker}: "
                f"{redact_secrets(or_err, _known_secrets())} — using original draft.",
                flush=True,
            )

    return draft_report


@bot.command(name="research")
async def research(ctx, ticker: str):
    """Researches a stock ticker using an LLM and generates a PDF report."""
    no_mentions = discord.AllowedMentions.none()
    validated = validate_ticker(ticker)
    if not validated:
        await ctx.reply(
            "❌ Invalid ticker symbol. Please pass 1–10 characters (`A-Z`, `0-9`, `.`, `-`), e.g. `!research NVDA`.",
            allowed_mentions=no_mentions,
        )
        return
    ticker = validated

    # try_acquire has no await inside, so this is race-free on the event loop.
    if not _IN_FLIGHT_TICKERS.try_acquire(ticker):
        await ctx.reply(
            f"⏳ **{ticker}** is already being researched — hang tight, the report "
            f"will be posted here shortly.",
            allowed_mentions=no_mentions,
        )
        return
    try:
        await _run_research(ctx, ticker)
    finally:
        _IN_FLIGHT_TICKERS.release(ticker)


async def _run_research(ctx, ticker: str):
    no_mentions = discord.AllowedMentions.none()
    cached_message = await find_recent_report(ctx.channel, ticker)
    if cached_message:
        await cached_message.reply(
            f"📄 Here you go! **{ticker}** was already researched in the last "
            f"{REPORT_CACHE_DAYS:g} days — no need to regenerate.",
            allowed_mentions=no_mentions,
        )
        return

    default_msg = "🔍 Fetching live data, cleaning, and computing for **{ticker}**. This might take a while..."
    custom_msg = os.getenv("DISCORD_LOADING_MESSAGE", default_msg)
    msg_text = custom_msg.replace("{ticker}", ticker)
    msg = await ctx.send(msg_text, allowed_mentions=no_mentions)

    try:
        # Fail fast before hitting stockDB if no Stage 1 LLM key is configured,
        # and update `msg` so the loading message is never orphaned.
        if not GEMINI_API_KEY and not OPENROUTER_API_KEY:
            await msg.edit(
                content=(
                    "❌ Configuration error: neither `G_JuniorResearcherAPI` "
                    "(or `GEMINI_API_KEY`) nor `OR_JuniorResearcherAPI` is set."
                ),
                allowed_mentions=no_mentions,
            )
            return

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
            print(
                f"ERROR: stockDB failure for {ticker}: {redact_secrets(db_data, _known_secrets())}",
                flush=True,
            )
            try:
                await msg.delete()
            except discord.HTTPException:
                pass
            await ctx.reply(
                f"⚠️ The market database is temporarily unavailable while looking up "
                f"**{ticker}**. Please try again in a few minutes.",
                allowed_mentions=no_mentions,
            )
            return
        if db_data.startswith("No data found in stockDB for"):
            try:
                await msg.delete()
            except discord.HTTPException:
                pass
            await ctx.reply(
                f"❌ **{ticker}** doesn't look like a valid ticker to me — I couldn't find any "
                f"market data for it. Double-check the symbol and try again.",
                allowed_mentions=no_mentions,
            )
            return

        # Inject data into prompt
        prompt = prompt_template.replace("{TICKER}", ticker)
        prompt = prompt.replace("{FINVIZ_DATA}", db_data)

        max_tokens = int(os.getenv("OPENROUTER_MAX_TOKENS", "8000"))
        messages = [
            {"role": "system", "content": "You are a professional equity research analyst."},
            {"role": "user", "content": prompt},
        ]
        llm_output: str | None = None
        finish_reason = ""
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
                llm_output, finish_reason = extract_chat_content(response, "Gemini")
            except Exception as g_err:
                print(
                    f"Gemini ({GEMINI_MODEL}) failed for {ticker}: "
                    f"{redact_secrets(g_err, _known_secrets())} — falling back to OpenRouter",
                    flush=True,
                )
                llm_output = None
                if not OPENROUTER_API_KEY:
                    raise

        if llm_output is None:
            if not OPENROUTER_API_KEY:
                raise RuntimeError("OR_JuniorResearcherAPI is not set")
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
            llm_output, finish_reason = extract_chat_content(response, "OpenRouter")

        if finish_reason == "length":
            await ctx.send(
                f"⚠️ **{ticker}**: the model hit its token limit and the report may be "
                f"truncated. Raise OPENROUTER_MAX_TOKENS or lower OPENROUTER_REASONING_EFFORT.",
                allowed_mentions=no_mentions,
            )

        # Post-draft web-grounded fact-check pass before PDF generation
        if FACT_CHECK_ENABLED and (GEMINI_FACT_CHECK_API_KEY or OPENROUTER_FACT_CHECK_API_KEY):
            await msg.edit(
                content=f"🔎 Fact-checking **{ticker}** report against live web data...",
                allowed_mentions=no_mentions,
            )
            llm_output = await fact_check_report(ticker, llm_output)

        # Step 3: Dedicated Report-Builder Agent -> institutional v2 PDF
        # (httpx finishes and closes strictly before Playwright Chromium launches).
        report_spec = None
        grounding_warnings: list[str] = []
        ticker_meta = extract_ticker_meta(db_data)
        if load_provider_config().enabled:
            await msg.edit(
                content=f"🎨 Designing institutional PDF report for **{ticker}**...",
                allowed_mentions=no_mentions,
            )
            try:
                report_spec, grounding_warnings = await build_report_spec_async(
                    llm_output, ticker, ticker_meta=ticker_meta or None
                )
                if grounding_warnings:
                    print(
                        f"WARNING: Report-Builder grounding audit flagged "
                        f"{len(grounding_warnings)} number(s) for {ticker}: "
                        f"{'; '.join(grounding_warnings[:5])}",
                        flush=True,
                    )
            except Exception as rb_err:
                print(
                    f"WARNING: Report-Builder Agent failed for {ticker}: "
                    f"{redact_secrets(rb_err, _known_secrets())} — falling back to legacy markdown renderer.",
                    flush=True,
                )
                report_spec = None

        # Generate PDF Bytes via Playwright in a worker thread, one render at a time.
        if _PDF_RENDER_SEMAPHORE.locked():
            await msg.edit(
                content=f"⏳ Another report is rendering — **{ticker}** is queued and will start next...",
                allowed_mentions=no_mentions,
            )
        async with _PDF_RENDER_SEMAPHORE:
            await msg.edit(
                content=f"📄 Generating PDF report for **{ticker}**...",
                allowed_mentions=no_mentions,
            )
            if report_spec is not None:
                try:
                    pdf_bytes = await asyncio.to_thread(generate_pdf_from_spec_bytes, report_spec)
                except Exception as v2_err:
                    print(
                        f"WARNING: Institutional v2 PDF render failed for {ticker}: "
                        f"{redact_secrets(v2_err, _known_secrets())} — falling back to legacy markdown renderer.",
                        flush=True,
                    )
                    report_spec = None
                    pdf_bytes = await asyncio.to_thread(
                        generate_pdf_report_bytes, {"market_report": llm_output}, ticker
                    )
            else:
                pdf_bytes = await asyncio.to_thread(
                    generate_pdf_report_bytes, {"market_report": llm_output}, ticker
                )

        # The legacy renderer prints the fact-checked draft verbatim, so grounding
        # warnings only apply when the v2 ReportSpec was actually rendered.
        if report_spec is None:
            grounding_warnings = []

        # Save MD, ReportSpec JSON (when used), and PDF to local output directory
        if REPORT_ARCHIVE_KEEP > 0:
            slug = safe_ticker(ticker)
            reports_root = os.path.join(root_dir, "output", "reports")
            dt_str = datetime.now().strftime("%Y%m%d_%H%M%S")
            report_dir = os.path.join(reports_root, f"{slug}_{dt_str}")
            os.makedirs(report_dir, exist_ok=True)

            md_path = os.path.join(report_dir, f"{slug}_Research_Report.md")
            with open(md_path, "w", encoding="utf-8") as f:
                f.write(llm_output)

            if report_spec is not None:
                spec_path = os.path.join(report_dir, f"{slug}_ReportSpec.json")
                with open(spec_path, "w", encoding="utf-8") as f:
                    f.write(report_spec.model_dump_json(indent=2))

            pdf_path = os.path.join(report_dir, f"{slug}_Research_Report.pdf")
            with open(pdf_path, "wb") as f:
                f.write(pdf_bytes)

            print(f"Saved {ticker} reports to {report_dir}", flush=True)
            prune_report_archive(reports_root, REPORT_ARCHIVE_KEEP)

        # Send back to Discord BEFORE deleting the status message so upload
        # errors can still edit the status message to inform the user.
        pdf_file = discord.File(fp=io.BytesIO(pdf_bytes), filename=_report_filename(ticker))
        content = f"✅ Here is your research report for **{ticker}**:"
        if grounding_warnings:
            n = len(grounding_warnings)
            content += (
                f"\n⚠️ {n} figure{'s' if n != 1 else ''} in this PDF couldn't be matched "
                f"to the research draft (possible sign flip or invented number) — "
                f"double-check key numbers before relying on them."
            )
        await ctx.send(content=content, file=pdf_file, allowed_mentions=no_mentions)
        try:
            await msg.delete()
        except discord.HTTPException:
            pass

    except Exception as e:
        print(
            f"Error researching {ticker}:\n{redact_secrets(traceback.format_exc(), _known_secrets())}",
            flush=True,
        )
        err_text = classify_research_error(e, ticker)
        try:
            await msg.edit(content=err_text, allowed_mentions=no_mentions)
        except discord.HTTPException:
            try:
                await ctx.send(err_text, allowed_mentions=no_mentions)
            except discord.HTTPException:
                pass

if __name__ == "__main__":
    if not TOKEN:
        print("ERROR: DISCORD_BOT_TOKEN environment variable not set.")
    else:
        print("Starting bot...")
        bot.run(TOKEN)
