# Infrastructure, Services & Cost Reference

Last updated: **December 30, 2026**

This document summarizes where every component of **BarrenWuffet** and **HirkshireBathaway (`stockdb`)** runs, what each piece costs per month, and exact links to monitor usage and billing.

---

## 1. Where Every Service Is Running

Everything now runs on **one Google Cloud Always Free VM** (`barrenwuffet01`, `e2-micro`, `us-central1`, Ubuntu 26.04 LTS, 1 GB RAM + 2 GB swap, 29 GB Standard Persistent Disk), split cleanly into **two separate GitHub repos & Docker Compose stacks**:

| Service | GitHub Repo | Folder on VM | How It Runs | Purpose | Persistent Storage |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`news-bot`** | `BarrenWuffet---Discord` (`main`) | `~/barrenwuffet` | Docker container (`news-bot`, 24/7) | Polls Finviz Elite every 5 min (3h weekends), filters/rewrites headlines, posts to Discord webhooks | Docker volume `barrenwuffet_news-bot-data` (`/var/data/seen.db`) |
| **`cadbury_bot`** | `BarrenWuffet---Discord` (`main`) | `~/barrenwuffet` | Runs inside `news-bot` via hooks | Emails daily plain-text Market Recap at **16:30 ET** (weekdays) via Gmail SMTP | Shares `/var/data/seen.db` (`cadbury_*` tables) |
| **`junior-researcher-bot`** | `BarrenWuffet---Discord` (`main`) | `~/barrenwuffet` | Docker container (`junior-researcher-bot`, 24/7) | Listens for `!research <TICKER>` in Discord, queries `stockdb`, drafts report (`gemini-4-neon`), runs post-draft web-grounded fact-check (`gemini-helium` + Google Search), generates PDF via Playwright/Chromium | 3-day cache via Discord history; PDFs saved to `~/barrenwuffet/output` |
| **`stockdb` (PostgreSQL 18)** | `HirkshireBathaway---Database` (`main`) | `~/stockdb` | Docker container (`stockdb-postgres`, 24/7, `127.0.0.1:5432`) | Stores normalized stock prices, SEC EDGAR fundamentals, Finviz/Finnhub company overviews, Finnhub earnings surprises & company news (`HybridProvider`) | Docker volume `stockdb_stockdb-pgdata` (`/var/lib/postgresql`) |
| **`stockdb` Refresh Scheduler** | `HirkshireBathaway---Database` (`main`) | `~/stockdb` | Ubuntu `crontab` → `docker compose run --rm stockdb-runner` (0 MB idle RAM) | Incremental refresh weekdays at **22:00 UTC**; full split-adjusted refresh Sundays at **06:00 UTC** | Logs to `~/stockdb/refresh.log` |

*Networking:* `stockdb-postgres` is bound strictly to `127.0.0.1:5432` (not exposed to the internet). `junior-researcher-bot` connects to it internally via `DATABASE_URL` over the shared `stockdb-net` Docker network.

---

## 2. LLM Routing (Primary + Automatic Fallback)

All three AI features try **Google AI Studio** first (`https://generativelanguage.googleapis.com/v1beta/openai/`) and automatically fall back to **OpenRouter** (`https://openrouter.ai/api/v1`) on any API error, rate limit, or empty/truncated response:

| Component | Primary Provider & Model | Primary Key Env Var | Fallback Provider & Model | Fallback Key Env Var (Cap) |
| :--- | :--- | :--- | :--- | :--- |
| **News Filter** | Google AI Studio — `gemini-helium` | `GEMINI_API_KEY` | OpenRouter — `~deepseek/deepseek-pro-latest` | `OR_NewsFilterAPI` (\$5/mo cap) |
| **Cadbury Recap** | Google AI Studio — `gemini-helium` | `GEMINI_API_KEY` | OpenRouter — `~deepseek/deepseek-pro-latest` | `OR_CadburySummaryAPI` (\$5/mo cap) |
| **Junior Researcher (Draft)** | Google AI Studio — `gemini-4-neon` | `GEMINI_API_KEY` | OpenRouter — `~deepseek/deepseek-pro-latest` | `OR_JuniorResearcherAPI` (\$5/mo cap) |
| **Junior Researcher (Fact-Check)** | Google AI Studio — `gemini-helium` + Google Search Grounding | `GEMINI_API_KEY` | Falls back to unedited draft | *(none — uses `GEMINI_API_KEY` only)* |

---

## 3. Monthly Cost Breakdown

### Hosting, Market Data & LLM Costs (Before vs. Now)

| Item | Before (Render + OpenRouter + Alpha Vantage) | Now (GCP + Gemini + HybridProvider) | Notes |
| :--- | :---: | :---: | :--- |
| **`news-bot` + `junior-researcher-bot` hosting** | ~\$14.25/mo (2× Starter workers + 1 GB disk) | **\$0.00/mo** | Covered by GCP Always Free `e2-micro` (`us-central1`, 29 GB Standard Persistent Disk, no snapshot schedule) |
| **`stockdb` Postgres + Cron hosting** | ~\$7.23/mo (Render Basic-256mb Postgres) | **\$0.00/mo** | Runs in `~/stockdb` on the same Always Free `e2-micro` VM + Ubuntu `crontab` |
| **Market Data API (`stockdb`)** | ~\$50.00/mo (Alpha Vantage 75 req/min) | **\$0.00/mo** *(incremental)* | Replaced by `HybridProvider`: **Finviz Elite** (already subscribed) + **Tiingo Free** (EOD prices) + **Finnhub Free** (news & earnings surprises) + **SEC EDGAR** (10-Q/10-K financials) |
| **LLM API calls (NewsFilter, Cadbury, JuniorResearcher + Fact-Check)** | ~\$29.21/mo (`NewsFilter` was \$28.10 on `openrouter/auto`) | **\$0.00/mo** *(up to \$10 credit)* | Drawn from your **\$10/mo Google AI Pro** Gemini API credits first; OpenRouter fallback keys are hard-capped at **\$5/mo each** (90-day expiry) |
| **Render.com (cleanup reminder)** | — | **\$0.00/mo once deleted** | Suspending workers stops compute charges, but **delete** Render's `stockdb` Postgres + 1 GB `news-bot-data` disk once comfortable so Render stops billing storage |
| **Total Incremental Spend** | **~\$100.69/mo** | **\$0.00/mo** *(incremental)* | **~\$1,200/year saved** |

### Existing Paid Subscriptions (Fixed Recurring)
- **Google AI Pro** (~\$19.99/mo) — includes the **\$10/mo Google AI Studio / Gemini API developer credits** used by all bots.
- **Finviz Elite** — used by `news-bot` (news/insider CSV feeds) and `stockdb` (`HybridProvider` company overview & valuation metrics).
- *(**Alpha Vantage** ~\$50/mo — **replaced** by `HybridProvider`; safe to cancel once verified.)*

### Free Services & Data APIs (\$0/mo)
- **Google Cloud Always Free (`e2-micro`)** — VM + 29 GB Standard Persistent Disk.
- **Tiingo Free** — 30+ yrs split/dividend-adjusted EOD prices (`stockdb`; 50 req/hr, 1,000 req/day, 500 symbols/mo).
- **Finnhub Free** — 1-yr company news + earnings surprises + profile/metrics (`stockdb`; 60 req/min).
- **SEC EDGAR** — Official 10-Q/10-K financial statements (`stockdb`; 10 req/sec, no API key, requires `SEC_EDGAR_USER_AGENT`).
- **Gmail (SMTP App Password)** & **Discord** — \$0/mo.

---

## 4. Where to Check Usage, Spend & Health

### A. Google Cloud (VM Hosting & Always Free Verification)
- **Billing Overview & Invoices:** [console.cloud.google.com/billing](https://console.cloud.google.com/billing)
  - Go to **Reports** → check **Subtotal vs. Discounts/Credits** to confirm the `e2-micro` compute charge (~\$6.11) is offset by the Always Free credit to **\$0.00**.
- **Set a \$1 Budget Alert (recommended):** [console.cloud.google.com/billing/budgets](https://console.cloud.google.com/billing/budgets)
  - Create a monthly budget of **\$1** with email alerts at 50% / 90% / 100% so you're notified immediately if anything ever incurs a charge.
- **VM Instances & Browser SSH:** [console.cloud.google.com/compute/instances](https://console.cloud.google.com/compute/instances) (`barrenwuffet01` in `us-central1`).

### B. Google AI Studio & \$10/mo Gemini API Credits
- **API Keys & Usage:** [aistudio.google.com](https://aistudio.google.com/) → left sidebar → **API keys** / **Usage & Billing**.
- **Monthly \$10 Credit Balance:** [console.cloud.google.com/billing](https://console.cloud.google.com/billing) → **Credits** (shows remaining balance from your monthly \$10 promotional credit, which resets monthly and does not roll over).

### C. OpenRouter (Fallback Spend & Key Expiry)
- **Per-Key Spend & Caps:** [openrouter.ai/settings/keys](https://openrouter.ai/settings/keys)
  - Check usage against your **\$5/mo** cap on `Discord - NewsFilter`, `Discord - CadburySummary`, and `Discord - JuniorResearcher`.
  - **Reminder:** Your 3 refreshed keys expire in **90 days** (~March 30, 2027) — refresh them before expiry if you want fallback to stay active.
- **Request Activity Log:** [openrouter.ai/activity](https://openrouter.ai/activity) (if you see calls appearing here, Gemini errored or hit a rate limit and fell back to OpenRouter).

### D. Render.com (Verify \$0 After Cleanup)
- **Dashboard & Billing:** [dashboard.render.com/billing](https://dashboard.render.com/billing)
  - Confirm `news-bot`, `junior-researcher-bot`, `stockdb`, `HirkshireBathaway DB Update`, and the 1 GB disk are deleted so no storage charges continue.

### E. Quick Health Checks on the GCP VM (`barrenwuffet01`)
Click **SSH** on [Compute Engine](https://console.cloud.google.com/compute/instances) and run:

```bash
# 1. Confirm all 3 containers are running
docker ps

# 2. Check RAM, swap, and disk space
free -h && df -h /

# 3. Check recent bot logs
cd ~/barrenwuffet && docker compose logs --tail=50

# 4. Check stockdb row counts & last scheduled refresh log
cd ~/stockdb && docker compose run --rm stockdb-runner python -m stockdb.cli status
tail -n 30 ~/stockdb/refresh.log
```
