"""Tests for the Discord-free helpers used by researcher_bot.py."""

from __future__ import annotations

import os
import sys
from pathlib import Path

_JR_DIR = str(Path(__file__).resolve().parents[1] / "scripts" / "JuniorResearcher")
if _JR_DIR not in sys.path:
    sys.path.insert(0, _JR_DIR)

from bot_helpers import InFlightTickers, prune_report_archive  # noqa: E402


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
