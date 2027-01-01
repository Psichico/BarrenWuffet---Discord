"""Turn the day's flagged one-liners into the recap email body (via an LLM).

LLM calls go through OpenRouter's OpenAI-compatible API; the key comes from the
``OR_CadburySummaryAPI`` env var. Reuses the lazy-client + text-extraction
pattern from ``src/filter/claude_filter.py`` (kept as a small copy rather than a
shared import, so this package stays self-contained).

Unlike ``ClaudeFilter`` — which fails *closed* (a broken response drops items) —
the recap fails *open*: on any error it emails a plain templated list, because a
recap is informational and the raw list beats sending nothing.

The caller passes an ALREADY-CAPPED list (``cfg.digest_max_items``) plus the
``total`` flagged that day, so neither the model prompt nor the fallback can ever
balloon to hundreds of lines.
"""

from __future__ import annotations

import logging
import os

from scripts.cadbury_bot.config import CadburyConfig

logger = logging.getLogger(__name__)

_FALLBACK_MAX_ROWS = 20  # hard ceiling on the raw-list fallback, whatever comes in

_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
_GEMINI_DEDICATED_KEY_ENV_VAR = "G_CadburySummaryAPI"
_GEMINI_API_KEY_ENV_VAR = "GEMINI_API_KEY"


def _resolve_gemini_api_key() -> str:
    return (
        os.environ.get(_GEMINI_DEDICATED_KEY_ENV_VAR, "").strip()
        or os.environ.get(_GEMINI_API_KEY_ENV_VAR, "").strip()
    )

_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
_API_KEY_ENV_VAR = "OR_CadburySummaryAPI"
_DEFAULT_MODEL = "openrouter/auto"  # used when cfg.model is blank
_LLM_TIMEOUT_SECONDS = 60.0
_LLM_MAX_RETRIES = 1

_SYSTEM_TEMPLATE = """\
{intro}

Today is {date}. {volume_note}

{style}
"""

_QUIET_LINE = (
    "Nothing crossed the bot's filter today — markets were quiet on the names "
    "you follow."
)


def _cashtag(ticker) -> str:
    t = (ticker or "").strip().upper()
    return f"${t}" if t else ""


def build_digest(items: list[dict]) -> str:
    """Numbered plaintext, in the given (chronological) order."""
    if not items:
        return "(no items were flagged today)"
    lines = []
    for i, it in enumerate(items, 1):
        tag = _cashtag(it.get("ticker")) or "-"
        urg = (it.get("urgency") or "low").lower()
        text = it.get("rewritten") or it.get("headline") or ""
        lines.append(f"{i}. [{tag}] {urg} — {text}")
    return "\n".join(lines)


def _volume_note(shown: int, total: int) -> str:
    if total <= shown:
        return f"{total} headline(s) were flagged."
    return (f"{total} headlines were flagged today; you are given the {shown} "
            f"highest-priority ones. Summarise the day, don't just relist them.")


def _fallback_body(items: list[dict], total: int) -> str:
    header = ("MARKETS — END-OF-DAY RECAP\n"
              "(auto-summary unavailable — showing the raw flagged list)\n\n"
              "Here's the recap, in the order it crossed today:\n")
    if not items:
        return f"{header}\n{_QUIET_LINE}\n\nSEE YOU TOMORROW."
    rows = []
    for i, it in enumerate(items[:_FALLBACK_MAX_ROWS], 1):
        tag = _cashtag(it.get("ticker"))
        lead = f"{tag} " if tag else ""
        text = it.get("rewritten") or it.get("headline") or ""
        rows.append(f"{i}. {lead}{text}")
    body = "\n".join(rows)
    hidden = total - min(len(items), _FALLBACK_MAX_ROWS)
    if hidden > 0:
        body += f"\n\n…and {hidden} more headline(s) flagged today."
    return f"{header}\n{body}\n\nSEE YOU TOMORROW."


def _extract_text(response) -> str:
    # OpenAI-compatible SDK: response.choices[0].message.content
    choices = getattr(response, "choices", None) or []
    if not choices:
        return ""
    message = getattr(choices[0], "message", None)
    content = getattr(message, "content", None) if message is not None else None
    return (content or "").strip()


def _finish_reason(response) -> str:
    choices = getattr(response, "choices", None) or []
    return getattr(choices[0], "finish_reason", "") if choices else ""


def _get_gemini_client(gemini_client):
    if gemini_client is not None:
        return gemini_client
    api_key = _resolve_gemini_api_key()
    if not api_key:
        return None
    from openai import OpenAI

    return OpenAI(
        base_url=_GEMINI_BASE_URL,
        api_key=api_key,
        timeout=_LLM_TIMEOUT_SECONDS,
        max_retries=_LLM_MAX_RETRIES,
    )


def _get_client(client):
    if client is not None:
        return client
    api_key = os.environ.get(_API_KEY_ENV_VAR, "").strip()
    if not api_key:
        raise RuntimeError(f"{_API_KEY_ENV_VAR} is not set")
    from openai import OpenAI  # lazy: SDK/key not needed until first send

    return OpenAI(
        base_url=_OPENROUTER_BASE_URL,
        api_key=api_key,
        timeout=_LLM_TIMEOUT_SECONDS,
        max_retries=_LLM_MAX_RETRIES,
    )


def _call_recap(llm_client, model: str, system: str, digest: str,
                cfg: CadburyConfig, provider: str) -> str:
    kwargs = dict(
        model=model,
        max_tokens=cfg.max_tokens,
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": digest},
        ],
    )
    effort = (getattr(cfg, "reasoning_effort", "") or "").strip().lower()
    if effort:
        if provider == "gemini":
            kwargs["reasoning_effort"] = effort
        else:
            # OpenRouter's unified knob for reasoning/"Pro" models; ignored by
            # models that don't reason.
            kwargs["extra_body"] = {"reasoning": {"effort": effort}}

    resp = llm_client.chat.completions.create(**kwargs)
    text = _extract_text(resp)
    if not text:
        raise ValueError("empty response from model")
    if _finish_reason(resp) == "length":
        # Truncated mid-recap (reasoning ate the budget, or max_tokens too
        # low). A half-list email is worse than the raw fallback.
        raise ValueError("response truncated at max_tokens")
    return text


def compose(cfg: CadburyConfig, items: list[dict], when, client=None,
            total: "int | None" = None, gemini_client=None) -> str:
    """Return the plain-text email body. Never raises.

    Tries Google AI Studio (Gemini) first when ``cfg.gemini_model`` and
    ``GEMINI_API_KEY`` (or ``gemini_client``) are present, then falls back to
    OpenRouter (``OR_CadburySummaryAPI``), and finally falls open to the raw
    flagged list.

    ``items`` is the capped list to summarise; ``total`` is how many were
    actually flagged that day (defaults to ``len(items)``).
    """
    if total is None:
        total = len(items)
    digest = build_digest(items)
    try:
        style = cfg.recap_style.replace("{max_items}", str(cfg.max_items))
        system = _SYSTEM_TEMPLATE.format(
            intro=cfg.recap_intro,
            date=when.strftime("%A, %B %d %Y"),
            volume_note=_volume_note(len(items), total),
            style=style,
        )

        gemini_model = (getattr(cfg, "gemini_model", "") or "").strip()
        use_gemini = (
            gemini_client is not None
            or (client is None and bool(gemini_model) and bool(_resolve_gemini_api_key()))
        )
        if use_gemini and gemini_model:
            g_client = _get_gemini_client(gemini_client)
            if g_client is not None:
                try:
                    return _call_recap(g_client, gemini_model, system, digest, cfg, "gemini")
                except Exception as e:
                    logger.warning(
                        "cadbury_bot: Gemini (%s) failed (%s) - falling back to OpenRouter",
                        gemini_model, e
                    )

        if client is None and use_gemini and not os.environ.get(_API_KEY_ENV_VAR, "").strip():
            raise RuntimeError(f"{_API_KEY_ENV_VAR} not set for OpenRouter fallback")

        return _call_recap(
            _get_client(client),
            cfg.model or _DEFAULT_MODEL,
            system,
            digest,
            cfg,
            "openrouter",
        )
    except Exception as e:
        logger.error("cadbury_bot: recap generation failed (%s) - sending raw "
                     "list", e)
        return _fallback_body(items, total)
