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
