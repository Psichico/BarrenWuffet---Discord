# BarrenWuffet — News Alert & Equity Research Bots

A suite of two containerized Python bots sharing a single repo and Docker Compose stack:

1. **`news-bot`** (`src/`) — A pluggable market-news pipeline (**sources → dedupe → LLM filter → sinks**) that polls Finviz Elite for watchlist headlines, filters/rewrites/tags urgency via LLM, and routes alerts to Discord webhooks. Includes the optional **`cadbury_bot`** (`scripts/cadbury_bot/`) bolt-on for a weekday 16:30 ET plain-text Market Recap email.
2. **`junior-researcher-bot`** (`scripts/JuniorResearcher/`) — A Discord `!research <TICKER>` bot backed by `stockdb` that runs a 3-stage pipeline: **Stage 1** equity research draft → **Stage 2** live web-grounded fact-check → **Stage 3** dedicated Report-Builder Agent (`ReportSpec` JSON + pure-Python inline SVG exhibits + Jinja2 institutional v2 PDF rendered via Playwright Chromium).

---

## Architecture & Data Flow (`news-bot`)

The news pipeline is deliberately modular. Adding a new **source** (X/Twitter, Finviz screener) or **sink** (Telegram, another Discord channel) never requires touching the filter or orchestrator — add a module, register it, and add a config block.

```
Orchestrator.run_forever()  (src/orchestrator.py) — poll loop:

  SOURCES.fetch()        DEDUPE                FILTER.process()        SINKS
  ─────────────          ──────                ────────────────        ─────
  finviz_news    ──▶  drop already-seen  ──▶   LLM: keep/drop    ──▶  for each kept item:
  [screener v2]       (SQLite seen ids)        + urgency               for each sink:
  [x future]                                   + rewrite                 if sink.accepts(item):
                                                                            sink.deliver(item)

  Routing rule: sink.accepts(item) decides membership.
    discord_news   (min_urgency=low)  -> every kept item
    discord_urgent (min_urgency=high) -> only urgency == "high"
```

- **Shared unit:** `NewsItem` (`src/models.py`) flows through every stage. Sources create it; the filter mutates `keep`/`reason`/`urgency`/`rewritten`/`story_key`; sinks read it.
- **Critical ordering rule (`orchestrator._run_once`):** `mark_seen()` happens *after* the filter runs, per batch. A crash mid-filter causes at most one duplicate later — never a silently swallowed unprocessed item.

---

## Repository Map

```
src/
  main.py              Entrypoint (`python -m src.main`). Builds components from
                       config via registries and runs the poll loop.
  orchestrator.py      Poll loop. Depends only on Source/Filter/Sink ABCs.
                       Handles warm-start, SIGTERM, per-iteration error guards,
                       dedupe ordering, and optional Cadbury hooks.
  models.py            NewsItem dataclass (id MUST be stable across polls).
  config.py            Loads .env (secrets) + config.yaml (tunables) into Settings.
  dedupe.py            SeenStore (SQLite): id-level `seen` table + content-level
                       `story_seen` table (cross-source/cross-poll duplicate suppression).
  sources/
    base.py            Source ABC (`fetch() -> list[NewsItem]`; must not raise).
    finviz.py          FinvizNewsSource (authenticated CSV export).
    finviz_screener.py Stubbed v2 example proving sources are drop-in.
    registry.py        SOURCE_REGISTRY + build_source().
  filter/
    base.py            Filter ABC (`process(items) -> items`).
    claude_filter.py   ClaudeFilter (Google AI Studio primary -> OpenRouter fallback).
                       Batches items, parses strict JSON, corrects mistagged tickers,
                       emits `story_key`, and fails closed (`keep=False`) on errors.
  sinks/
    base.py            Sink ABC (`accepts(item)` + `deliver(item) -> bool`).
    discord.py         DiscordSink: webhook POST, embeds, urgency colors, 429 retry.
    registry.py        SINK_REGISTRY (`discord_news` and `discord_urgent` share DiscordSink).

scripts/
  verify_flow.py       End-to-end DRY-RUN harness (mocked external APIs, real core).
  cadbury_bot/         Optional self-contained EOD Market Recap email bolt-on (16:30 ET).
                       Plugs in via `on_item_kept` / `post_iteration_hook`; owns its own
                       `cadbury_*` tables in seen.db. See `scripts/cadbury_bot/README.md`.
  JuniorResearcher/    Discord `!research <TICKER>` bot:
    researcher_bot.py    3-stage pipeline (Draft -> Fact-Check -> Report-Builder -> PDF).
    stockdb_client.py    Fetches company overview, fundamentals, and news from stockdb.
    pdfgenerator/
      schema.py          Pydantic v2 ReportSpec + Gemini/OpenRouter JSON Schema normalizers.
      report_agent.py    Dedicated Report-Builder Agent (OpenRouter primary -> Gemini secondary)
                         with Zero-New-Facts prompt and deterministic numeric grounding audit.
      charts.py          Pure-Python inline SVG exhibits (Peer Valuation, Balance Sheet).
      renderer.py        Autoescaped Jinja2 v2 renderer + typography/N/A/bold-cap helpers.
      generator.py       Playwright Chromium PDF export (sandboxed local fonts, 0 MB idle RAM)
                         + legacy v1 Markdown fallback renderer.
      build_report.py    Local CLI (`python -m pdfgenerator.build_report`).

tests/                 pytest suite (fully mocked — no live network or API keys needed).
config.yaml            Non-secret tunables, watchlist, and plain-English filter profile.
.env.example           Template for secrets and per-component API keys.
docker-compose.yml     Runs `news-bot` and `junior-researcher-bot` on GCP e2-micro.
Dockerfile             Container image for `news-bot`.
Dockerfile.researcher  Container image for `junior-researcher-bot` (includes Chromium).
HOW-TO-DEPLOY-GCP.md   Step-by-step GCP Always Free (`e2-micro`) deployment guide.
```

---

## Configuration Model (Secrets vs. Tunables)

| Layer | File | Committed? | Holds |
|-------|------|------------|-------|
| Secrets & keys | `.env` | **NO** | API keys, Finviz token, Discord webhooks/token, Gmail app password, DB URL |
| Tunables | `config.yaml` | Yes | Poll intervals, LLM models, interest profile, watchlist, sources/sinks, `cadbury_bot` |

Sinks never store webhook URLs in `config.yaml`; config names the env var (`webhook_env_var: DISCORD_NEWS_WEBHOOK_URL`) and the sink reads it from the environment.

### Per-Component LLM Keys

Each component supports dedicated Google AI Studio (`G_*`, falling back to shared `GEMINI_API_KEY`) and OpenRouter (`OR_*`) keys for isolated quotas and spend caps (see `.env.example`):

| Component | Primary | Fallback |
|-----------|---------|----------|
| News Filter (`src/filter/claude_filter.py`) | `G_NewsFilterAPI` (→ `GEMINI_API_KEY`) | `OR_NewsFilterAPI` |
| Cadbury Recap (`scripts/cadbury_bot/composer.py`) | `G_CadburySummaryAPI` (→ `GEMINI_API_KEY`) | `OR_CadburySummaryAPI` |
| JuniorResearcher Stage 1 (Draft) | `G_JuniorResearcherAPI` (→ `GEMINI_API_KEY`) | `OR_JuniorResearcherAPI` |
| JuniorResearcher Stage 2 (Web Fact-Check) | `G_FactCheckerAPI` (→ `GEMINI_API_KEY`) | `OR_FactCheckerAPI` |
| JuniorResearcher Stage 3 (Report-Builder Agent) | `OR_ReportBuilderAPI` (→ `OR_JuniorResearcherAPI`) | `G_ReportBuilderAPI` (→ `GEMINI_API_KEY`) |

---

## Local Development & Testing

```bash
python3 -m venv .venv
source .venv/bin/activate        # Windows PowerShell: .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

# 1. Run unit tests and end-to-end dry run (ZERO secrets required)
pytest -q
python scripts/verify_flow.py

# 2. Configure secrets and run news-bot
cp .env.example .env             # fill in your keys
python -m src.main
```

### Additional CLI Tools

```bash
# Cadbury EOD recap smoke test
python -m scripts.cadbury_bot --force
pytest -q scripts/cadbury_bot/tests
python scripts/cadbury_bot/verify_cadbury.py

# Local Report-Builder PDF CLI (supports --from-spec to iterate CSS/SVG without LLM calls)
PYTHONPATH=scripts/JuniorResearcher python -m pdfgenerator.build_report path/to/report.md --debug
```

**First-run gotcha:** `warm_start: true` in `config.yaml` intentionally marks the initial backlog seen *without* posting to Discord. To observe a live delivery on a fresh DB, temporarily set `warm_start: false` or delete `./seen.db` after the warm boot.

---

## Extending the Pipeline

- **Add a second Discord channel (config only):** Set `DISCORD_URGENT_WEBHOOK_URL` in `.env`. The `discord_urgent` block (`min_urgency: high`) is already in `config.yaml` and reuses `DiscordSink`.
- **Add a new source (e.g. X, Finviz screener):** Subclass `Source` in `src/sources/<name>.py` (emit `NewsItem`s with a stable `id`; log and return `[]` on transient errors), register it in `src/sources/registry.py`, and add a block under `sources:` in `config.yaml`. See `src/sources/finviz_screener.py` as a template.
- **Add a new sink (e.g. Telegram):** Subclass `Sink` (`accepts()` + `deliver()`) in `src/sinks/<name>.py`, register it in `src/sinks/registry.py`, and add a block under `sinks:` in `config.yaml`.
- **Tune filter behavior:** Edit `interest_profile`, `urgency_guidance`, and `rewrite_style` in `config.yaml` — plain English, no code change required.

---

## Deployment (Google Cloud Platform — Always Free)

Both `news-bot` (including `cadbury_bot`) and `junior-researcher-bot` run on a **Google Cloud Always Free `e2-micro` VM** using Docker Compose (`docker-compose.yml`).

- **Full setup & deployment guide:** see [`HOW-TO-DEPLOY-GCP.md`](HOW-TO-DEPLOY-GCP.md).
- **Persistence:** `docker-compose.yml` mounts a named Docker volume (`news-bot-data:/var/data`) with `DEDUPE_PATH=/var/data/seen.db`.
- **Database network:** `junior-researcher-bot` attaches to the external `stockdb-net` Docker network to reach the `stockdb` Postgres container on the same VM.
- **Day-2 deploy on the VM:**
  ```bash
  cd ~/barrenwuffet && git pull && docker compose up -d --build
  ```

*(Legacy `render.yaml` is kept for reference only; Render.com workers are no longer used.)*

---

## Finviz Integration Notes

`FinvizNewsSource` (`src/sources/finviz.py`) uses Strategy A (authenticated CSV export via `news_export.ashx`, token from `FINVIZ_AUTH_TOKEN`). The endpoint is overridable via `FINVIZ_NEWS_EXPORT_URL` and CSV column mapping is centralized in `_COLUMN_ALIASES` / `_row_to_item`. Auth failures (missing token, HTTP 401/403, or HTTP 200 returning an HTML login page) are logged distinctly from network errors, secrets are redacted from error logs, and the poll loop always survives.

---

## Engineering Invariants (Do Not Break)

- **`NewsItem.id` must be stable across polls** — never derive it from fetch time or randomness.
- **Sources and sinks must never raise on transient errors** — log and return `[]` / `False`.
- **`mark_seen` happens after the filter**, per batch — never before.
- **Fail closed on malformed filter responses** — default items to `keep=False` so a parse error can never flood Discord.
- **Secrets stay in `.env` / environment variables** — never commit keys or webhooks to `config.yaml` or git.
- **Keep `Orchestrator` decoupled** — it depends only on the `Source`/`Filter`/`Sink` ABCs; concrete classes are wired via registries.
- **`story_key` dedupe tradeoff** — `SeenStore.story_seen` suppresses cross-source/cross-poll duplicate stories within a 24h TTL; `story_key` intentionally omits date/time (see note in `src/filter/claude_filter.py`).
- **Verify after every change** — run `pytest -q` and `python scripts/verify_flow.py`.
