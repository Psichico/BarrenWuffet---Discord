"""Small, Discord-free helpers used by researcher_bot.py (kept separate so they are unit-testable)."""

from __future__ import annotations

import os
import shutil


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
