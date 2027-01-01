# Code & Architecture Review (Haqi)

### Verdict

**Hold off, rework these parts** — The pure-Python inline SVGs, local bundled fonts, and Discord channel cache are solid, lean choices. The problem is how the rest of Stage 3 is wired: an unqueued headless Chromium launch per request on a 1 GB VM, a third LLM call whose only job is re-parsing prose back into a 755-line JSON schema, and two full PDF renderers maintained side-by-side.

---

### Standard Approach vs. Current Plan

| Area | Boring Standard Fix | Real Cost & Traps Here | Call |
| :--- | :--- | :--- | :--- |
| **PDF Engine & Concurrency** | Single-slot `asyncio.Semaphore(1)` render queue + WeasyPrint (~50 MB RAM, no browser subprocess). | Each `!research` launches a fresh headless Chromium process (~250–400 MB RSS) with no concurrency lock or container memory cap on a 1 GB `e2-micro` VM shared with Postgres and `news-bot`. | **Rework** |
| **Structured Data Pipeline** | Have Stage 1/2 emit one lean (~100-line) JSON payload directly, or style Markdown cleanly into one template. | Stage 3 spends a 3rd LLM call to reverse-engineer a 755-line Pydantic schema from Stage 2 prose, then patches dropped fields with custom regexes and falls back to a 900-line legacy v1 renderer on timeout. | **Rework** |
| **Numeric Grounding** | Either fail closed on mismatched numbers or skip the check and rely on Stage 2 fact-checking. | `verify_numbers_in_source` only logs a warning and still posts the PDF; it also ignores signs (`abs()`) and allows 1000× scaling, so a negative cash flow rendered positive passes quietly. | **Fix or remove** |
| **Charts & Fonts** | Pure-Python inline SVGs + local bundled WOFF2 fonts + channel-history cache. | Avoids `matplotlib`/`numpy` bloat, flaky CDN font loads, and a separate cache DB. | **Keep** |

---

### Top Ways This Breaks in Production

1. **Two back-to-back `!research` commands crash the VM out of memory (and old PDFs slowly fill the disk).**
   - **Why:** `!research` has no `asyncio.Semaphore` and no per-ticker in-flight lock (`scripts/JuniorResearcher/researcher_bot.py:259-445`), and the container has no memory limit (`docker-compose.yml:19-35`). Two concurrent requests spin up two Chromium processes (`scripts/JuniorResearcher/pdfgenerator/generator.py:826`, `Dockerfile.researcher:28`) on a 1 GB host already running Postgres and `news-bot`. Generated files under `output/reports/` are never pruned (`scripts/JuniorResearcher/researcher_bot.py:412-425`).
   - **How to fix:** Gate PDF generation with a module-level `asyncio.Semaphore(1)` plus an in-flight ticker set, delete temporary PDFs after uploading to Discord (or keep only the latest N), and either switch to WeasyPrint or add strict container memory limits with verified swap.

2. **One person ends up maintaining two separate PDF pipelines and a growing pile of prompt/regex band-aids.**
   - **Why:** Stage 3 inlines all `$defs` from a 755-line schema (`scripts/JuniorResearcher/pdfgenerator/schema.py:630-754`) and dumps the entire schema into the user prompt whenever `:free` OpenRouter models reject strict JSON (`scripts/JuniorResearcher/pdfgenerator/report_agent.py:30-31`, `251-257`). When fields are still dropped, prose regexes backfill them (`scripts/JuniorResearcher/pdfgenerator/report_agent.py:354-413`); when Stage 3 times out at 35s or fails validation, it falls back to the 900-line v1 renderer (`scripts/JuniorResearcher/researcher_bot.py:384-409`).
   - **How to fix:** Have Stage 1/2 emit a smaller structured JSON directly (eliminating the prose→JSON re-parse round-trip), or commit to one styled Markdown template, and delete the legacy v1 renderer path in `scripts/JuniorResearcher/pdfgenerator/generator.py`.

3. **The "Zero-New-Facts" numeric audit misses sign flips and swapped metrics, and never stops a bad PDF from shipping.**
   - **Why:** `_is_number_grounded` compares against a flat bag of unsigned numbers using `abs()` and 1000× scaling (`scripts/JuniorResearcher/pdfgenerator/report_agent.py:446-457`), so turning `-$500M` free cash flow into `+$500M` or swapping revenue with debt passes cleanly. Even when `verify_numbers_in_source` flags a mismatch (`scripts/JuniorResearcher/pdfgenerator/report_agent.py:446-570`), the bot only logs a warning and still posts the PDF to Discord (`scripts/JuniorResearcher/researcher_bot.py:376-383`).
   - **How to fix:** Either preserve signs and reject/flag the report in Discord when grounding fails, or remove the log-only check so it doesn't give false confidence.

---

### When the Verdict Flips

- **Flips to "Right direction, fix these first":** The VM has `>= 2 GB` RAM (or verified `>= 2 GB` swap), you add a 1-slot `asyncio.Semaphore(1)` + in-flight ticker dedupe + report cleanup, delete the legacy v1 renderer, and use a reliable paid Stage 3 model instead of `:free` fallbacks.
- **Flips to "Don't do this — use the standard approach":** The deployment must stay strictly on 1 GB RAM with no swap under multi-user Discord bursts, or Stage 3's `:free`/schema failure rate exceeds ~15% in real runs (turning the ~4,600-line v2 stack into dead weight that constantly falls back to v1).
