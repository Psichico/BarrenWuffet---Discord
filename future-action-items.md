# Things To Do

## Future Action Items

### 1. Add OpenRouter Fallback for Fact-Checker (`OR_FactCheckerAPI`)
- **Status:** Deferred (intentionally left blank in `.env` for now; Fact-Checker currently uses `G_FactCheckerAPI` via Google AI Studio with native Google Search grounding, falling back to the unedited Stage 1 draft on error).
- **When ready:**
  1. Create a dedicated capped OpenRouter key and set `OR_FactCheckerAPI` in `.env`.
  2. Review `OPENROUTER_FACT_CHECK_MODEL` in `.env` (currently defaults to `~deepseek/deepseek-v4-flash-latest` with OpenRouter's `plugins: [{"id": "web"}]` web-search plugin, wired in `scripts/JuniorResearcher/researcher_bot.py`).
  3. Test Stage 2 failover by temporarily invalidating `G_FactCheckerAPI` in a local test run and verifying live web-grounded edits succeed via OpenRouter.
  4. Remember to sync the new env var to your GCP/Docker production `.env` as well.

### 2. Review `DISABLE_FILTERING` Flag in `.env`
- **Status:** Verify before production deploy.
- **Note:** Local `.env` currently has `DISABLE_FILTERING=1` (which bypasses the News Filter LLM). Confirm whether it should be `0` for normal filtered operation.

### 3. Production Deployment Sync (GCP / Docker)
- **Status:** Pending next deploy.
- **Checklist:**
  - Copy the new per-component keys (`G_NewsFilterAPI`, `G_CadburySummaryAPI`, `G_JuniorResearcherAPI`, `G_FactCheckerAPI`, `G_ReportBuilderAPI`, `OR_ReportBuilderAPI`) and `REPORT_BUILDER_*` settings into the production `.env` on the VM.
  - Rebuild and restart `junior-researcher-bot` and `news-bot` (`docker compose up -d --build`).
  - Run `!research <TICKER>` in Discord to verify end-to-end Stage 1 → Stage 2 → Stage 3 (`OR_ReportBuilderAPI` primary → `G_ReportBuilderAPI` secondary) and confirm `*_ReportSpec.json` + v2 PDF output.
  - Optionally set `REPORT_ARCHIVE_KEEP` (default `20`; `0` = don't archive locally) in the production `.env`.
  - Smoke-test the new guards: send `!research <TICKER>` twice quickly (second should reply "already being researched"), and two different tickers back-to-back (second should show "queued" while the first renders).

---

## From Haqi Architecture Review (`review_by_haqi1.md`)

> Already done: single-slot PDF render lock, in-flight ticker dedupe, `output/reports/` pruning (`REPORT_ARCHIVE_KEEP`), sign-aware numeric grounding with a Discord warning (decision: **flag, don't block**). No container memory cap (decision: render lock is sufficient).

### 4. Check `REPORT_BUILDER_TIMEOUT_SECONDS` on the VM
- **Status:** Do next deploy (quick).
- **Problem:** Code default is **35s** (`scripts/JuniorResearcher/pdfgenerator/report_agent.py` `DEFAULT_TIMEOUT_SECONDS`), but `.env.example` recommends **75s** for `:free` OpenRouter models. If the production `.env` doesn't set it, Stage 3 likely times out and falls back to the legacy v1 renderer more often than necessary.
- **Action:** Set `REPORT_BUILDER_TIMEOUT_SECONDS=75` in the VM `.env` while Stage 3 is on a `:free` model (35s is fine for Gemini or a paid model).

### 5. Move Stage 3 (Report-Builder) off `:free` models
- **Status:** Recommended; cheap.
- **Problem:** Default `OPENROUTER_REPORT_BUILDER_MODEL` is `nvidia/nemotron-3.5-super-vl:free,openrouter/free`. Free endpoints often reject strict `json_schema`, forcing the compat path that dumps the whole schema into the prompt, and drop fields that regexes then backfill.
- **Action:** Set `OPENROUTER_REPORT_BUILDER_MODEL` to a reliable paid model with strict structured-output support (or `REPORT_BUILDER_PROVIDER=gemini`). Then watch logs for `falling back to legacy markdown renderer` and `grounding audit flagged` over ~1 week of real runs to measure the Stage 3 failure rate.

### 6. Retire the legacy v1 Markdown PDF renderer
- **Status:** Blocked on #5 + a week of logs.
- **Problem:** Two full PDF pipelines are maintained side by side (`generate_pdf_report_bytes` legacy path in `scripts/JuniorResearcher/pdfgenerator/generator.py` vs. the v2 `generate_pdf_from_spec_bytes` + `renderer.py`/`charts.py`/`schema.py` stack).
- **Action:** If v1 fallbacks are rare (< ~5% of runs) after #5, delete the legacy renderer and its two fallback branches in `researcher_bot.py`; on Stage 3 failure, post a clear error instead. If fallbacks stay above ~15%, reconsider #7 or drop v2 instead.

### 7. (Optional) Eliminate the prose → JSON re-parse round-trip
- **Status:** Only if Stage 3 stays flaky after #5.
- **Problem:** Stage 3 is a 3rd LLM call that reverse-engineers a 754-line `ReportSpec` schema from Stage 2 prose, then `_apply_ticker_meta_and_defaults` regex-backfills dropped fields.
- **Action:** Have Stage 1/2 emit a lean (~100-line) structured JSON payload directly alongside the prose, and render from that — or commit to a single styled Markdown template. Largest change of the set (touches prompts + schema + renderer).
