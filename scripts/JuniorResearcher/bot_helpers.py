"""Small, Discord-free helpers used by researcher_bot.py (kept separate so they are unit-testable)."""

from __future__ import annotations

import asyncio
import os
import re
import shutil

import httpx
import openai

_TICKER_RE = re.compile(r"^[A-Z0-9.\-]{1,10}$")
_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9_-]")
_SECRET_RE = re.compile(
    r"(Bearer\s+|x-goog-api-key['\"\s:=]+|sk-[A-Za-z0-9_\-]{10,}|AIza[0-9A-Za-z_\-]{16,}|(?:api[_-]?key|token|auth|password)=)[^\s&'\",}]*",
    re.IGNORECASE,
)


def validate_ticker(raw: str) -> str | None:
    """Validates and normalizes a Discord ticker argument against ``^[A-Z0-9.\\-]{1,10}$``.

    Also rejects punctuation-only strings (e.g. ``.`` or ``..``) so validated
    tickers can never represent relative directory segments.
    """
    cleaned = (raw or "").strip().upper()
    if not cleaned or not _TICKER_RE.match(cleaned):
        return None
    if ".." in cleaned or not any(ch.isalnum() for ch in cleaned):
        return None
    return cleaned


def safe_ticker(ticker: str) -> str:
    """Returns a filesystem-safe slug (`[A-Za-z0-9_-]+`) for archive directories and filenames."""
    return _SAFE_SLUG_RE.sub("", str(ticker or "").strip().upper()) or "REPORT"


def redact_secrets(text: object, extra_secrets: tuple[str | None, ...] = ()) -> str:
    """Strips API keys, Bearer headers, URL auth tokens, and provided secret values from log text."""
    redacted = str(text)
    for secret in extra_secrets:
        if secret and len(secret) >= 6:
            redacted = redacted.replace(secret, "[REDACTED]")
    return _SECRET_RE.sub(
        lambda m: (
            "[REDACTED]"
            if m.group(1).startswith(("sk-", "AIza"))
            else f"{m.group(1)}[REDACTED]"
        ),
        redacted,
    )


def extract_chat_content(response, provider_name: str = "LLM") -> tuple[str, str]:
    """Validates an OpenAI-compatible ChatCompletion response and returns `(content, finish_reason)`."""
    choices = getattr(response, "choices", None) or []
    if not choices:
        raise ValueError(f"empty choices from {provider_name}")
    choice0 = choices[0]
    message = getattr(choice0, "message", None)
    content = getattr(message, "content", None) if message is not None else None
    if not content or not str(content).strip():
        raise ValueError(f"empty response content from {provider_name}")
    finish_reason = str(getattr(choice0, "finish_reason", "") or "")
    return str(content), finish_reason


def classify_research_error(exc: Exception, ticker: str) -> str:
    """Produces a safe, non-leaky Discord error message guaranteed to be <= 300 chars."""
    safe_sym = validate_ticker(ticker) or safe_ticker(ticker)[:10]
    if isinstance(exc, (openai.APITimeoutError, httpx.TimeoutException, TimeoutError, asyncio.TimeoutError)):
        reason = "an upstream AI or data request timed out"
    elif isinstance(exc, (openai.AuthenticationError, openai.PermissionDeniedError)):
        reason = "upstream LLM authentication failed"
    elif isinstance(exc, openai.RateLimitError):
        reason = "upstream LLM rate limit reached — please try again shortly"
    elif isinstance(exc, (openai.APIConnectionError, httpx.RequestError)):
        reason = "could not reach an upstream AI service"
    elif isinstance(exc, openai.APIError):
        reason = "an upstream AI provider returned an error"
    elif isinstance(exc, FileNotFoundError):
        reason = "a required report template or prompt file is missing"
    elif isinstance(exc, ValueError) and "empty" in str(exc).lower():
        reason = "the AI model returned an empty response"
    else:
        reason = "an internal error occurred while generating the report"
    msg = f"❌ Could not complete research for **{safe_sym}**: {reason}."
    return msg[:300]


class InFlightTickers:
    """Tracks tickers currently being researched so duplicate requests are rejected.

    Intended for a single asyncio event loop: `try_acquire` has no await inside,
    so check-and-add is atomic with respect to other coroutines.
    """

    def __init__(self) -> None:
        self._tickers: set[str] = set()

    def try_acquire(self, ticker: str) -> bool:
        """Marks `ticker` as in flight. Returns False if it already was."""
        if ticker in self._tickers:
            return False
        self._tickers.add(ticker)
        return True

    def release(self, ticker: str) -> None:
        self._tickers.discard(ticker)

    def __contains__(self, ticker: str) -> bool:
        return ticker in self._tickers


def prune_report_archive(base_dir: str, keep: int) -> list[str]:
    """Deletes all but the `keep` most recent report folders under `base_dir`.

    Only directories are considered (stray files are left alone). Returns the
    paths that were removed. A missing `base_dir` is a no-op.
    """
    try:
        entries = [e for e in os.scandir(base_dir) if e.is_dir()]
    except FileNotFoundError:
        return []
    entries.sort(key=lambda e: e.stat().st_mtime, reverse=True)
    removed: list[str] = []
    for stale in entries[max(0, keep):]:
        try:
            shutil.rmtree(stale.path)
            removed.append(stale.path)
        except OSError as err:
            print(f"WARNING: could not prune old report folder {stale.path}: {err}", flush=True)
    return removed
