# Five-Axis Code Review & Quality Report (`BarrenWuffet - Discord`)

**Reviewed ref:** `b849fc6` (`b849fc6c9b25bedc376203b9b504d92ee13ffabb`, clean working tree on `main`)  
**Verification baseline:**
- `.venv\Scripts\python.exe -m pytest -q tests scripts/cadbury_bot/tests` → **151 passed** (7.47s)
- `scripts/cadbury_bot/verify_cadbury.py` → **22/22 passed**
- `scripts/verify_flow.py` → **20/20 passed**
- `scripts/TradingAgents/` → **0 automated tests**

---

## Critical

### 1. Unverified TLS in `EmailMailer.send()` exposes `GMAIL_APP_PASSWORD` to MITM *(Security)*
- **Location:** [scripts/cadbury_bot/mailer.py](scripts/cadbury_bot/mailer.py#L54-L56)
- **Impact:** `smtp.starttls()` is called without an SSL context. In Python's `smtplib`, `context=None` falls back to `ssl._create_stdlib_context()` (`CERT_NONE`, `check_hostname=False`), transmitting `GMAIL_APP_PASSWORD` over an unauthenticated TLS connection.
- **Remedy:** Pass `context=ssl.create_default_context()` to `smtp.starttls(...)`, and update [scripts/cadbury_bot/tests/test_mailer.py](scripts/cadbury_bot/tests/test_mailer.py) to assert `context is not None`.

### 2. Path traversal, arbitrary file overwrite/deletion, and filename collision in `local_bot.py` *(Security / Correctness)*
- **Location:** [scripts/TradingAgents/local_bot.py](scripts/TradingAgents/local_bot.py#L83-L125)
- **Impact:** `!analyze <ticker>` uppercases raw Discord input with no validation and writes/deletes `f"{ticker}_Analysis_Report.pdf"` directly in the working directory. Path separators/`..` allow overwriting or deleting arbitrary files; concurrent requests for the same ticker collide on the shared path; and if `ctx.send` raises, the file is leaked.
- **Remedy:** Validate `ticker` against `^[A-Z0-9.\-]{1,10}$` up front, render to `tempfile.NamedTemporaryFile(suffix=".pdf", delete=False)` (matching [scripts/TradingAgents/server_service.py](scripts/TradingAgents/server_service.py)), pass `filename=f"{ticker}_Analysis_Report.pdf"` to `discord.File`, and remove the temp file in a `finally:` block.

---

## Required

### 3. Unvalidated `!research` ticker input allows Discord mention injection & archive path crashes *(Security / Correctness)*
- **Location:** [scripts/JuniorResearcher/researcher_bot.py](scripts/JuniorResearcher/researcher_bot.py#L270-L300), [L450-L465](scripts/JuniorResearcher/researcher_bot.py#L450-L465)
- **Impact:** `research()` echoes raw `ticker.upper()` into `ctx.send` before querying `stockdb` — numeric Discord mentions (`<@&ROLE_ID>`, `<@USER_ID>`) survive `.upper()` and ping arbitrary users/roles. Slash tickers like `BRK/B` also crash local archiving (`FileNotFoundError`) because `report_dir` uses the unsanitized ticker in file paths.
- **Remedy:** Enforce `^[A-Z0-9.\-]{1,10}$` at the command boundary before `try_acquire`, pass `allowed_mentions=discord.AllowedMentions.none()` on bot status/error replies, and reuse a shared `safe_ticker` helper for archive paths.

### 4. Raw exception text posted to Discord leaks internals and can crash on >2000-char messages *(Security / Correctness)*
- **Location:** [scripts/JuniorResearcher/researcher_bot.py](scripts/JuniorResearcher/researcher_bot.py#L487-L492), [scripts/TradingAgents/local_bot.py](scripts/TradingAgents/local_bot.py#L129)
- **Impact:** Posting raw `{str(e)}` to public Discord channels can expose provider error payloads, internal URLs, or local paths. In `researcher_bot.py`, if `err_text` exceeds Discord's 2,000-char limit, both `msg.edit` and the `ctx.send` fallback raise `discord.HTTPException`, leaving the loading message stuck permanently.
- **Remedy:** Log full (secret-redacted) tracebacks server-side and send a short, classified, length-capped error message (`<= 300` chars) to Discord.

### 5. Unset OpenRouter API key silently leaks `OPENAI_API_KEY` to OpenRouter *(Security / Correctness)*
- **Location:** [src/filter/claude_filter.py](src/filter/claude_filter.py#L113-L127), [scripts/cadbury_bot/composer.py](scripts/cadbury_bot/composer.py#L129-L137)
- **Impact:** When `use_gemini` is `False` and `OR_NewsFilterAPI` / `OR_CadburySummaryAPI` is unset, `OpenAI(base_url=_OPENROUTER_BASE_URL, api_key=None)` falls back to `os.environ["OPENAI_API_KEY"]` inside the OpenAI SDK and sends that key to `openrouter.ai`.
- **Remedy:** Validate the dedicated OpenRouter env var inside `_get_client()` unconditionally and raise/fail closed if blank instead of passing `None` to `OpenAI(...)`.

### 6. `CadburyStore.last_sent_at()` watermark corruption drops headlines after `--date --force` and breaks `--force` resends *(Correctness)*
- **Location:** [scripts/cadbury_bot/bot.py](scripts/cadbury_bot/bot.py#L55-L113), [scripts/cadbury_bot/store.py](scripts/cadbury_bot/store.py#L133-L154)
- **Impact:** `last_sent_at()` returns `SELECT MAX(sent_at) FROM cadbury_runs`, and `mark_run(day)` always writes current UTC time. Re-sending an older date (`--date ... --force`) stamps *now* into `cadbury_runs`, causing the 16:30 ET `tick()` to drop all headlines prior to that manual run; running `--force` on today after a send uses today's own send timestamp and sends a near-empty email.
- **Remedy:** Scope `last_sent_at(before_day: str | None = None)` to `SELECT sent_at FROM cadbury_runs WHERE day < ? ORDER BY day DESC LIMIT 1` and pass `before_day=day` from `CadburyBot._send_for()`.

### 7. Missing HTTP timeouts on LLM clients can stall `news-bot` for up to ~30 minutes *(Performance / Reliability)*
- **Location:** [scripts/cadbury_bot/composer.py](scripts/cadbury_bot/composer.py#L123-L137), [scripts/TradingAgents/local_bot.py](scripts/TradingAgents/local_bot.py#L37), [scripts/TradingAgents/local_client.py](scripts/TradingAgents/local_client.py#L27)
- **Impact:** `OpenAI(...)` defaults to `timeout=600s` with retries. Because `CadburyBot.tick()` runs synchronously inside `Orchestrator.run_forever()`, a stalled Gemini/OpenRouter call freezes live news alerting.
- **Remedy:** Pass explicit `timeout=60.0` (and `max_retries=1` in `composer.py`, matching `claude_filter.py`).

### 8. OpenRouter / LM Studio empty-response crashes (`IndexError` / `None` propagation) *(Correctness)*
- **Location:** [scripts/JuniorResearcher/researcher_bot.py](scripts/JuniorResearcher/researcher_bot.py#L378-L391), [scripts/TradingAgents/local_bot.py](scripts/TradingAgents/local_bot.py#L109), [scripts/TradingAgents/local_client.py](scripts/TradingAgents/local_client.py#L67)
- **Impact:** Unlike the Gemini primary branch in `researcher_bot.py:370`, these paths index `response.choices[0].message.content` without checking for empty `choices` or `None` content.
- **Remedy:** Validate `response.choices` and `message.content` unconditionally after every completion call.

### 9. CSS/HTML injection gap in legacy v1 `{{RUNNING_HEADER_RIGHT}}` *(Security)*
- **Location:** [scripts/JuniorResearcher/pdfgenerator/generator.py](scripts/JuniorResearcher/pdfgenerator/generator.py#L749)
- **Impact:** Unlike v2 (`renderer.py:372`, `_sanitize_css_string`), v1 only replaces `"` with `'` before interpolating LLM output into `<style>`, leaving `\` escapes and `</style>` unstripped.
- **Remedy:** Extract `_sanitize_css_string` into a shared helper and apply it in `generator.py:749`.

### 10. SVG peer chart geometry bugs & accounting-parentheses grounding bypass *(Correctness)*
- **Locations:** [scripts/JuniorResearcher/pdfgenerator/charts.py](scripts/JuniorResearcher/pdfgenerator/charts.py#L89-L101), [L249-L312](scripts/JuniorResearcher/pdfgenerator/charts.py#L249-L312); [scripts/JuniorResearcher/pdfgenerator/report_agent.py](scripts/JuniorResearcher/pdfgenerator/report_agent.py#L442-L505)
- **Impact:**
  - In `charts.py`, swapped/equal bounds (`range_min >= range_max`) silently become an `N/M` badge inside a fixed `width="36"` rect; outlier range bars (`range_min > axis_max`) draw past the plot's right edge while the `//` notch floats in empty space.
  - In `report_agent.py`, parenthesized accounting negatives like `($500M)` are parsed as `+500.0`, bypassing sign-flip grounding checks; `tol = max(0.06, av * 0.006)` also allows a 40% error on small ratios (`0.15x`).
- **Remedy:** Normalize swapped/equal bounds, dynamically size N/M badge width, anchor capped outlier bars inside the plot, parse `($...)` as negative, and tighten small-value grounding tolerance (`|val| < 1.0`).

### 11. Concurrency race, unbounded queue, and unbounded payload DoS in `TradingAgents/server_service.py` *(Correctness / Security / Performance)*
- **Location:** [scripts/TradingAgents/server_service.py](scripts/TradingAgents/server_service.py#L46-L55), [L124-L148](scripts/TradingAgents/server_service.py#L124-L148)
- **Impact:** Sync FastAPI routes mutate an unlocked `PENDING_TICKERS` list concurrently (TOCTOU `IndexError` on `pop(0)`, unbounded growth), and `AnalysisSubmission.report_text` has no max length (unbounded PDF rendering OOM risk).
- **Remedy:** Guard a bounded `collections.deque` with a `threading.Lock` and constrain `report_text: str = Field(..., min_length=1, max_length=200_000)`.

### 12. YAML `model: null` becomes literal `"None"` in `cadbury_bot/config.py` *(Correctness)*
- **Location:** [scripts/cadbury_bot/config.py](scripts/cadbury_bot/config.py#L99)
- **Impact:** `str(block.get("model", ""))` turns YAML `model:` (`None`) into `"None"`, bypassing the `openrouter/auto` fallback.
- **Remedy:** Change to `str(block.get("model") or "")`.

### 13. Dependency hygiene: bloated root `requirements.txt` & unpinned `JuniorResearcher` deps *(Security / Reproducibility / Performance)*
- **Location:** [requirements.txt](requirements.txt), [scripts/JuniorResearcher/requirements.txt](scripts/JuniorResearcher/requirements.txt)
- **Impact:** Root `requirements.txt` is a 93-package `pip freeze` dump containing unused desktop GUI & browser packages (`PyAutoGUI`, `selenium`, `seleniumbase`, `behave`, `playwright`, `pytest-*`, `PyGetWindow`, etc.) installed into the lightweight `news-bot` Docker image. Conversely, `scripts/JuniorResearcher/requirements.txt` leaves `markdown` unpinned and tracks `stockdb` at floating `HEAD` (no commit SHA).
- **Remedy:** Split into minimal pinned requirements (`requirements.txt` for `news-bot`, `scripts/JuniorResearcher/requirements.txt` with `markdown==...` and `stockdb@<40-char-sha>`, and `requirements-dev.txt` for pytest).

### 14. Critical test coverage gaps *(Test Quality)*
- [scripts/cadbury_bot/tests/test_schedule.py](scripts/cadbury_bot/tests/test_schedule.py#L7-L28): `_FakeStore` omits `last_sent_at`/`kept_items_since`, so `hasattr` in `bot.py:92` bypasses the steady-state `since_last_run` path entirely (which hid Finding #6).
- Zero unit tests for `researcher_bot.py` orchestration, `cadbury_bot/config.py`, `cadbury_bot/__main__.py`, or any file in `scripts/TradingAgents/`.

---

## Optional / Consider

- **Decompose large / cross-coupled PDF modules** *(Architecture)*: [scripts/JuniorResearcher/pdfgenerator/generator.py](scripts/JuniorResearcher/pdfgenerator/generator.py) (785 lines) mixes legacy v1 markdown parsing, the shared Playwright PDF engine, and v2 entry points, causing lazy cross-imports with [scripts/JuniorResearcher/pdfgenerator/report_agent.py](scripts/JuniorResearcher/pdfgenerator/report_agent.py) (745 lines) and [scripts/JuniorResearcher/pdfgenerator/renderer.py](scripts/JuniorResearcher/pdfgenerator/renderer.py). Extract `pdf_engine.py` and `parsing.py`, and collapse the ~95 lines of duplicated sync/async OpenRouter code in `report_agent.py` by delegating sync `build_report_spec` to `asyncio.run(build_report_spec_async(...))`.
- **Cap `news_limit=1000` in `stockdb_client.py`** *(Performance / Cost)*: [scripts/JuniorResearcher/stockdb_client.py](scripts/JuniorResearcher/stockdb_client.py#L22) serializes up to 1,000 news items into Stage 1 prompts (~40k+ tokens on active tickers). Cap to ~100–150 recent items or a char budget.
- **Offload synchronous archiving/pruning off Discord's event loop** *(Performance)*: Wrap file writes and `prune_report_archive` (`shutil.rmtree`) in [scripts/JuniorResearcher/researcher_bot.py](scripts/JuniorResearcher/researcher_bot.py#L450-L470) with `await asyncio.to_thread(...)`.
- **Multi-sink partial-delivery & `_filter_failures` cleanup in `Orchestrator`** *(Correctness / Memory)*: In [src/orchestrator.py](src/orchestrator.py#L254-L269), if an item targets 2 sinks and only 1 succeeds, `delivered_to` is truthy so the failed sink is never retried (latent today because `config.yaml` maps sources 1:1 to sinks, but will surface when an urgent channel is added). Also prune stale entries in `self._filter_failures` for items no longer seen in recent polls.
- **Cap Discord 429 `retry_after` sleep** *(Reliability)*: In [src/sinks/discord.py](src/sinks/discord.py#L121-L130), clamp `retry_after` (e.g., `<= 30s`) so an extreme header cannot block `SIGTERM` handling.
- **Consistent `csv.Error` handling in `FinvizInsiderSource`** *(Correctness)*: In [src/sources/finviz_insider.py](src/sources/finviz_insider.py#L100-L101) and [L182-L183](src/sources/finviz_insider.py#L182-L183), return `None` on `csv.Error` (matching `finviz.py`) so `last_fetch_ok` stays `False`.
- **Deduplicate shared helpers** *(Architecture)*: `_redact_secrets` is duplicated between `finviz.py` and `finviz_insider.py`; `PDFReport` and prompts are duplicated across `scripts/TradingAgents/`; `kept_items_for_day` / `kept_items_since` in [scripts/cadbury_bot/store.py](scripts/cadbury_bot/store.py#L74-L125) duplicate the same query pattern (and `created_at` lacks an index).
- **v2 template polish** *(Correctness)*: Normalize punctuated `footnote_ref` values (`"[1]"`) via Pydantic validator and pad/truncate ragged `FinancialTableSpec` rows in [scripts/JuniorResearcher/pdfgenerator/renderer.py](scripts/JuniorResearcher/pdfgenerator/renderer.py#L276-L354).
- **Run Docker containers as non-root** *(Security)*: Both [Dockerfile](Dockerfile) and [Dockerfile.researcher](Dockerfile.researcher) run as `root`.
- **TradingAgents client/bot hardening** *(Security / Reliability)*: Add `@commands.cooldown` to `!analyze` in `local_bot.py`, fail fast if `TRADING_AGENTS_API_KEY` is unset in [scripts/TradingAgents/local_client.py](scripts/TradingAgents/local_client.py#L21-L37), and warn on plaintext `http://` `SERVER_URL`.
- **FYI:** [config.yaml](config.yaml#L114) commits a personal recipient email address in git; [render.yaml](render.yaml) does not yet list the newer per-component `G_*` / `OR_ReportBuilderAPI` env vars if Render is still used.

---

## Nit

- [scripts/JuniorResearcher/researcher_bot.py](scripts/JuniorResearcher/researcher_bot.py#L338-L341): Early return on missing LLM keys leaves the loading status message orphaned and mentions `GEMINI_API_KEY` instead of `G_JuniorResearcherAPI`; short-circuit `find_recent_report` when `REPORT_CACHE_DAYS <= 0` ([L104-L106](scripts/JuniorResearcher/researcher_bot.py#L104-L106)).
- [scripts/JuniorResearcher/stockdb_client.py](scripts/JuniorResearcher/stockdb_client.py#L12): Calls `load_dotenv()` on every fetch and repeats `import json` inline.
- [scripts/cadbury_bot/timeutil.py](scripts/cadbury_bot/timeutil.py#L24-L25): Log a warning when falling back from `ZoneInfo` to fixed UTC-4.
- [scripts/TradingAgents/server_service.py](scripts/TradingAgents/server_service.py#L61) & [scripts/TradingAgents/local_bot.py](scripts/TradingAgents/local_bot.py#L44): Replace deprecated `fpdf2` `ln=True` / `txt=` args with `new_x`/`new_y` / `text=`.

---

## Dead Code Identified

Verified with zero callers/references across the repository:
- [scripts/JuniorResearcher/finviz_client.py](scripts/JuniorResearcher/finviz_client.py) — entire file (36 lines; replaced by `stockdb_client.py`, imports uninstalled `yfinance`)
- [src/orchestrator.py](src/orchestrator.py#L108) — `_fetch_all()` and [L306](src/orchestrator.py#L306) — `_deliver()`
- [src/sources/finviz.py](src/sources/finviz.py#L20) — unused `import time` and `self.polite_sleep` ([L74](src/sources/finviz.py#L74), [L84](src/sources/finviz.py#L84))
- [src/config.py](src/config.py#L55-L57) — unused secret fields `Settings.gemini_api_key`, `openrouter_api_key`, `finviz_auth_token`
- [scripts/JuniorResearcher/researcher_bot.py](scripts/JuniorResearcher/researcher_bot.py#L51) — unused `REPORT_BUILDER_ENABLED`
- [scripts/JuniorResearcher/pdfgenerator/charts.py](scripts/JuniorResearcher/pdfgenerator/charts.py#L24-L29) — unused `_SURFACE`, `_WATCH_BORDER`, `_WATCH_TEXT`, `_WATCH_BG`
- [scripts/JuniorResearcher/pdfgenerator/generator.py](scripts/JuniorResearcher/pdfgenerator/generator.py#L638-L655) — unused `data["one_line_thesis"]` extraction and unused `config`/`run_metadata` params ([L720-L722](scripts/JuniorResearcher/pdfgenerator/generator.py#L720-L722), [L779-L780](scripts/JuniorResearcher/pdfgenerator/generator.py#L779-L780), [L854-L855](scripts/JuniorResearcher/pdfgenerator/generator.py#L854-L855))
- [scripts/JuniorResearcher/pdfgenerator/renderer.py](scripts/JuniorResearcher/pdfgenerator/renderer.py#L513) — unused `running_header_right` template variable
- [scripts/cadbury_bot/config.py](scripts/cadbury_bot/config.py#L11) — unused `import os`
- [scripts/TradingAgents/local_client.py](scripts/TradingAgents/local_client.py#L102) — unused `poll_process` assignment; unused `e` in `except Exception as e:` at [L91](scripts/TradingAgents/local_client.py#L91) and [scripts/TradingAgents/server_service.py](scripts/TradingAgents/server_service.py#L117)

---

## Verdict

**Request changes** — 2 **Critical** security/correctness issues (`EmailMailer` unverified TLS; `TradingAgents/local_bot.py` path traversal/collision) and 12 **Required** items across input validation, key-leak prevention, Cadbury watermark correctness, LLM timeouts, chart/grounding edge cases, dependency pinning, and test coverage should be addressed.
