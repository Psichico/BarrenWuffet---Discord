"""Tests for the Discord-free helpers used by researcher_bot.py."""

from __future__ import annotations

import os
import sys
from pathlib import Path

_JR_DIR = str(Path(__file__).resolve().parents[1] / "scripts" / "JuniorResearcher")
if _JR_DIR not in sys.path:
    sys.path.insert(0, _JR_DIR)

from bot_helpers import (  # noqa: E402
    InFlightTickers,
    classify_research_error,
    extract_chat_content,
    prune_report_archive,
    redact_secrets,
    safe_ticker,
    validate_ticker,
)


def test_in_flight_rejects_duplicate_until_released():
    guard = InFlightTickers()
    assert guard.try_acquire("NVDA") is True
    assert "NVDA" in guard
    assert guard.try_acquire("NVDA") is False
    # Other tickers are independent.
    assert guard.try_acquire("AMD") is True

    guard.release("NVDA")
    assert "NVDA" not in guard
    assert guard.try_acquire("NVDA") is True


def test_in_flight_release_is_idempotent():
    guard = InFlightTickers()
    guard.release("NVDA")  # never acquired: no error
    assert guard.try_acquire("NVDA") is True
    guard.release("NVDA")
    guard.release("NVDA")
    assert "NVDA" not in guard


def _make_report_dirs(base: Path, names: list[str]) -> None:
    for i, name in enumerate(names):
        d = base / name
        d.mkdir()
        (d / "report.pdf").write_bytes(b"%PDF")
        # Deterministic, strictly increasing mtimes (oldest first).
        os.utime(d, (1_000_000 + i, 1_000_000 + i))


def test_prune_keeps_newest_folders(tmp_path):
    _make_report_dirs(tmp_path, ["A_1", "B_2", "C_3", "D_4", "E_5"])
    (tmp_path / "notes.txt").write_text("stray file")

    removed = prune_report_archive(str(tmp_path), keep=2)

    assert sorted(Path(p).name for p in removed) == ["A_1", "B_2", "C_3"]
    remaining = sorted(p.name for p in tmp_path.iterdir())
    assert remaining == ["D_4", "E_5", "notes.txt"]


def test_prune_noop_when_under_limit(tmp_path):
    _make_report_dirs(tmp_path, ["A_1", "B_2"])
    assert prune_report_archive(str(tmp_path), keep=20) == []
    assert len(list(tmp_path.iterdir())) == 2


def test_prune_missing_dir_is_noop(tmp_path):
    assert prune_report_archive(str(tmp_path / "does-not-exist"), keep=5) == []


def test_validate_ticker_and_safe_ticker():
    assert validate_ticker("nvda") == "NVDA"
    assert validate_ticker(" brk.b ") == "BRK.B"
    assert validate_ticker("BF-B") == "BF-B"
    assert validate_ticker("0700.HK") == "0700.HK"

    # Rejects Discord mention injection, slash tickers, path traversal, dots-only, and >10 chars
    for bad in ("<@123456>", "<@&987654>", "@everyone", "BRK/B", "../etc", "..", ".", "---", "ABCDEFGHIJK", ""):
        assert validate_ticker(bad) is None

    assert safe_ticker("BRK.B") == "BRKB"
    assert safe_ticker("BF-B") == "BF-B"
    assert safe_ticker("../evil/../../") == "EVIL"
    assert safe_ticker("...") == "REPORT"


def test_redact_secrets_and_classify_research_error_capped():
    raw = (
        "Error calling https://example.com?auth=MY_FINVIZ_SECRET&api_key=KEY123 "
        "Authorization: Bearer sk-secret-999999999999 AIzaSySecretKey1234567890 custom_tok_xyz"
    )
    cleaned = redact_secrets(raw, extra_secrets=("custom_tok_xyz",))
    for secret in ("MY_FINVIZ_SECRET", "KEY123", "sk-secret-999999999999", "AIzaSySecretKey1234567890", "custom_tok_xyz"):
        assert secret not in cleaned

    huge_exc = RuntimeError("sk-secret-999999999999 " + ("X" * 5000))
    msg = classify_research_error(huge_exc, "NVDA")
    assert len(msg) <= 300
    assert "sk-secret" not in msg
    assert "XXXXX" not in msg
    assert "NVDA" in msg


def test_extract_chat_content_rejects_empty_choices_or_none_content():
    import pytest

    empty_choices = type("R", (), {"choices": []})()
    with pytest.raises(ValueError, match="empty choices"):
        extract_chat_content(empty_choices, "OpenRouter")

    none_content = type(
        "R", (), {"choices": [type("C", (), {"message": type("M", (), {"content": None})()})()]}
    )()
    with pytest.raises(ValueError, match="empty response content"):
        extract_chat_content(none_content, "OpenRouter")

    valid = type(
        "R",
        (),
        {"choices": [type("C", (), {"finish_reason": "stop", "message": type("M", (), {"content": "hello"})()})()]},
    )()
    assert extract_chat_content(valid, "OpenRouter") == ("hello", "stop")
