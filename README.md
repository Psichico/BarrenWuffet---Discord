# News Alert Bot

A pluggable news-alert pipeline: **sources → dedupe → LLM filter → sinks**.
It polls Finviz Elite for watchlist news, uses an LLM via **OpenRouter**
(model chosen on OpenRouter's side; `openrouter/auto` by default) to keep/drop,
rewrite, and tag urgency, then routes items to Discord channels.

The architecture is deliberately modular. Adding a new **source** (X/Twitter, a
Finviz screener) or a new **sink** (Telegram, a second Discord channel) never
requires touching the filter or orchestrator — you drop in a module and add a
line of config.

```
┌──────────┐   ┌──────────┐   ┌──────────┐   ┌──────────┐
│ SOURCES  │──▶│ DEDUPE   │──▶│ FILTER   │──▶│ SINKS    │
│finviz_news│  │ SQLite   │   │ LLM      │   │#news     │
│[screener]│   │ seen ids │   │keep/drop │   │#urgent   │
│[x]       │   │          │   │+urgency  │   │[telegram]│
└──────────┘   └──────────┘   └──────────┘   └──────────┘
```

Routing: each sink's `accepts(item)` decides if it takes the item.
`#news` accepts every kept item; `#urgent` accepts only `urgency == "high"`.

## Layout

```
src/
  main.py            entrypoint — builds everything from config, runs the loop
  orchestrator.py    poll loop; wires sources → dedupe → filter → sinks
  models.py          NewsItem — the normalized unit passed between stages
  config.py          loads .env + config.yaml into a typed Settings
  dedupe.py          SeenStore (SQLite)
  sources/           Source ABC, FinvizNewsSource, screener stub, registry
  filter/            Filter ABC, ClaudeFilter
  sinks/             Sink ABC, DiscordSink, registry
tests/               pytest suite (no live network / API calls)
```

## Local development

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env      # then fill in your secrets
python -m src.main
```

Run the tests (all mocked — no network, no API key needed):

```bash
pytest -q
```

## Configuration

- **Secrets** live in `.env` (never committed): `OR_NewsFilterAPI` (OpenRouter
  key for the filter), `FINVIZ_AUTH_TOKEN`, `DISCORD_NEWS_WEBHOOK_URL`,
  `DISCORD_URGENT_WEBHOOK_URL` (v1.1), `DEDUPE_PATH`. The optional recap bolt-on
  adds `OR_CadburySummaryAPI`.
- **Tunables + interest profile** live in `config.yaml`: poll interval, the LLM
  model/prompt, watchlist, sources, sinks, dedupe pruning.

The interest profile, urgency guidance, and rewrite style in `config.yaml` are
plain English and are the heart of the filter — edit them freely, no code change.

### Adding a second Discord channel (v1.1 — config only)

1. Create a second Discord webhook, set `DISCORD_URGENT_WEBHOOK_URL`.
2. The `discord_urgent` block is already in `config.yaml` (`min_urgency: high`).

No code change: both channels use the same `DiscordSink`, and the filter already
emits the `urgency` field.

### Adding a new source later (e.g. X, Finviz screener)

1. Write `src/sources/<name>.py` implementing the `Source` interface.
2. Add one line to `src/sources/registry.py`.
3. Add a config block under `sources:` in `config.yaml`.

Nothing else changes. `FinvizScreenerSource` is stubbed in
`src/sources/finviz_screener.py` as the worked example (see plan §6.1).

### Optional: end-of-day recap email (`scripts/cadbury_bot/`)

A self-contained bolt-on that emails a plain-text "Market Recap" of the day's
flagged headlines at 16:30 ET on weekdays. Enable the `cadbury_bot:` block in
`config.yaml` and set `OR_CadburySummaryAPI` (its own OpenRouter key),
`GMAIL_ADDRESS`, and `GMAIL_APP_PASSWORD` (a Google
[App Password](https://myaccount.google.com/apppasswords)) in `.env` / the Render
dashboard. It plugs into the core through two generic `Orchestrator` hooks and
touches nothing else; `scripts/cadbury_bot/README.md` has the details and a
removal checklist. Smoke test: `python -m scripts.cadbury_bot --force`.

## Deployment (Google Cloud Platform — Always Free)

> **Migrated off Render.com:** Both `news-bot` (including `cadbury_bot`) and
> `junior-researcher-bot` now run on a **Google Cloud Always Free `e2-micro` VM**
> (`us-central1`) using Docker Compose (`docker-compose.yml` + `Dockerfile` +
> `Dockerfile.researcher`), with **Google AI Studio (`GEMINI_API_KEY`)** as the
> primary LLM and **OpenRouter (`~deepseek/deepseek-pro-latest`)** as automatic
> fallback.

- **Full setup & migration guide:** see [`DEPLOY_GCP.md`](DEPLOY_GCP.md).
- **Persistence:** `docker-compose.yml` mounts a named Docker volume
  (`news-bot-data:/var/data`) and sets `DEDUPE_PATH=/var/data/seen.db` so the
  dedupe store survives restarts and rebuilds. `warm_start: true` provides a
  secondary safety net if the DB is ever empty.
- **Database network:** `junior-researcher-bot` attaches to the external
  `stockdb-net` Docker network to talk to the separate `~/stockdb` Postgres 18
  stack on the same VM.
- **Day-2 deploy on the VM:**
  ```bash
  cd ~/barrenwuffet && git pull && docker compose up -d --build
  ```

*(Legacy `render.yaml` is kept in the repo for reference only; Render.com workers
are no longer used.)*

## Notes on the Finviz integration

`FinvizNewsSource` implements Strategy A (authenticated CSV export via
`news_export.ashx`, token from `FINVIZ_AUTH_TOKEN`). The exact endpoint path and
CSV column names are confirmed at integration time — the column mapping is
centralized in `_COLUMN_ALIASES` / `_row_to_item` in `src/sources/finviz.py` and
the endpoint is overridable via `FINVIZ_NEWS_EXPORT_URL`, so adjusting to the
real API touches only that one file. Auth failures (expired token, HTML login
page returned with 200) are logged distinctly from network errors, and the loop
always survives.
```
