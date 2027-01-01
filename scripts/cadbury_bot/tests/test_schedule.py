import datetime
import sqlite3

from scripts.cadbury_bot.bot import CadburyBot
from scripts.cadbury_bot.config import CadburyConfig
from scripts.cadbury_bot.store import CadburyStore


class _FakeStore:
    def __init__(self, items=None):
        self._clock = 0
        self._items = []
        for it in (items or []):
            row = dict(it)
            row.setdefault("created_at", self._next_ts())
            self._items.append(row)
        self.runs: dict[str, str] = {}
        self.pruned = 0
        self.last_limit = None

    def _next_ts(self) -> str:
        self._clock += 1
        return f"2026-08-26T12:00:{self._clock:04d}+00:00"

    def add_item(self, item: dict) -> None:
        row = dict(item)
        row.setdefault("created_at", self._next_ts())
        self._items.append(row)

    def kept_items_for_day(self, day, limit=None):
        self.last_limit = limit
        day_items = [it for it in self._items if it.get("day", day) == day]
        return list(day_items[:limit] if limit else day_items)

    def count_for_day(self, day):
        return sum(1 for it in self._items if it.get("day", day) == day)

    def last_sent_at(self, before_day=None):
        candidates = [
            (d, ts) for d, ts in self.runs.items()
            if before_day is None or d < before_day
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda pair: pair[0], reverse=True)
        return candidates[0][1]

    def kept_items_since(self, since_iso, limit=None):
        self.last_limit = limit
        rows = [it for it in self._items if it["created_at"] > since_iso]
        return list(rows[:limit] if limit else rows)

    def count_since(self, since_iso):
        return sum(1 for it in self._items if it["created_at"] > since_iso)

    def has_run(self, day):
        return day in self.runs

    def mark_run(self, day):
        self.runs[day] = self._next_ts()

    def prune(self, *a, **k):
        self.pruned += 1


class _FakeMailer:
    def __init__(self, ok=True):
        self.ok = ok
        self.sent = []

    def send(self, subject, body):
        self.sent.append((subject, body))
        return self.ok


def _compose_stub(cfg, items, when, client=None, total=None):
    return (f"BODY for {when.date().isoformat()} with {len(items)} items "
            f"(total={total})")


def _cfg(**kw):
    base = dict(enabled=True, timezone="America/New_York", send_hour=16,
                send_minute=30, subject_prefix="Market Recap")
    base.update(kw)
    return CadburyConfig(**base)


def _bot(cfg=None, store=None, mailer=None):
    cfg = cfg or _cfg()
    store = store or _FakeStore(items=[{"ticker": "NVDA"}])
    mailer = mailer or _FakeMailer()
    bot = CadburyBot(cfg=cfg, store=store, recorder=None,
                     composer=_compose_stub, mailer=mailer)
    return bot, store, mailer


WEEKDAY_LATE = datetime.datetime(2026, 8, 26, 16, 35)   # Wed 16:35
WEEKDAY_EARLY = datetime.datetime(2026, 8, 26, 16, 15)  # Wed 16:15
SATURDAY = datetime.datetime(2026, 8, 29, 17, 0)        # Sat
SUNDAY = datetime.datetime(2026, 8, 30, 17, 0)          # Sun


def test_fires_weekday_after_target():
    bot, store, mailer = _bot()
    bot.tick(now=WEEKDAY_LATE)
    assert len(mailer.sent) == 1
    assert mailer.sent[0][0] == "Market Recap — Wed, Aug 26 2026"
    assert "2026-08-26" in store.runs
    assert store.pruned == 1


def test_send_applies_digest_cap():
    cfg = _cfg(digest_max_items=25)
    store = _FakeStore(items=[{"ticker": f"T{i}"} for i in range(300)])
    bot, store, mailer = _bot(cfg=cfg, store=store)
    bot.tick(now=WEEKDAY_LATE)
    assert store.last_limit == 25                     # only the cap is fetched
    assert "total=300" in mailer.sent[0][1]           # true volume passed through


def test_not_before_target():
    bot, store, mailer = _bot()
    bot.tick(now=WEEKDAY_EARLY)
    assert mailer.sent == []
    assert not store.runs


def test_not_on_weekend():
    for when in (SATURDAY, SUNDAY):
        bot, store, mailer = _bot()
        bot.tick(now=when)
        assert mailer.sent == []


def test_only_once_per_day():
    bot, store, mailer = _bot()
    bot.tick(now=WEEKDAY_LATE)
    bot.tick(now=datetime.datetime(2026, 8, 26, 18, 0))
    bot.tick(now=datetime.datetime(2026, 8, 26, 23, 59))
    assert len(mailer.sent) == 1


def test_send_failure_does_not_mark_run():
    bot, store, mailer = _bot(mailer=_FakeMailer(ok=False))
    bot.tick(now=WEEKDAY_LATE)
    assert mailer.sent  # attempted
    assert not store.runs  # not marked -> retried next loop


def test_disabled_does_nothing():
    bot, store, mailer = _bot(cfg=_cfg(enabled=False))
    bot.tick(now=WEEKDAY_LATE)
    assert mailer.sent == []


def test_run_now_ignores_time_and_weekend():
    bot, store, mailer = _bot()
    assert bot.run_now(day="2026-08-29") is True   # a Saturday, forced by CLI
    assert len(mailer.sent) == 1


def test_run_now_respects_marker_without_force():
    store = _FakeStore(items=[{"ticker": "NVDA", "day": "2026-08-26"}])
    store.mark_run("2026-08-26")
    bot, _, mailer = _bot(store=store)
    assert bot.run_now(day="2026-08-26") is False
    assert mailer.sent == []
    assert bot.run_now(day="2026-08-26", force=True) is True


def test_backfill_older_date_does_not_corrupt_watermark_and_force_resends_today(tmp_path, monkeypatch):
    """Regression test for Finding #6 on real SQLite CadburyStore:
    1) Backfilling an older date via `--date 2026-08-20 --force` stamps current UTC
       into cadbury_runs, which must NOT drop today's earlier headlines at 16:30 ET.
    2) Running `run_now(force=True)` on today after today's recap was already sent
       must NOT use today's own `sent_at` timestamp and send an empty recap.
    """
    import scripts.cadbury_bot.bot as bot_mod

    db_path = str(tmp_path / "seen.db")
    store = CadburyStore(db_path)

    # Yesterday's recap ran at 2026-08-25T20:30:00Z
    store.mark_run("2026-08-25")
    conn = sqlite3.connect(db_path)
    conn.execute(
        "UPDATE cadbury_runs SET sent_at = ? WHERE day = ?",
        ("2026-08-25T20:30:00+00:00", "2026-08-25"),
    )
    conn.commit()

    # Old item on 2026-08-20 + two morning items on 2026-08-26
    store.record(
        item_id="old-1", day="2026-08-20", ticker="AMD",
        headline="Old AMD", rewritten=None, urgency="high", url="u0",
    )
    store.record(
        item_id="today-1", day="2026-08-26", ticker="NVDA",
        headline="Morning NVDA", rewritten=None, urgency="high", url="u1",
    )
    store.record(
        item_id="today-2", day="2026-08-26", ticker="AVGO",
        headline="Midday AVGO", rewritten=None, urgency="medium", url="u2",
    )
    conn.execute(
        "UPDATE cadbury_kept_items SET created_at = ? WHERE id = ?",
        ("2026-08-20T15:00:00+00:00", "old-1"),
    )
    conn.execute(
        "UPDATE cadbury_kept_items SET created_at = ? WHERE id IN ('today-1', 'today-2')",
        ("2026-08-26T14:00:00+00:00",),
    )
    conn.commit()
    conn.close()

    mailer = _FakeMailer()
    bot = CadburyBot(
        cfg=_cfg(prune_kept_days=3650, prune_runs_days=3650),
        store=store,
        recorder=None,
        composer=_compose_stub,
        mailer=mailer,
    )

    # Midday manual backfill of 2026-08-20 writes sent_at = NOW (> 2026-08-26T14:00Z!)
    monkeypatch.setattr(bot_mod, "et_now", lambda tz=None: datetime.datetime(2026, 8, 26, 15, 0))
    assert bot.run_now(day="2026-08-20", force=True) is True
    assert "with 1 items (total=1)" in mailer.sent[-1][1]

    # Scheduled 16:35 ET tick on 2026-08-26 must still see both today's morning items!
    bot.tick(now=WEEKDAY_LATE)
    assert len(mailer.sent) == 2
    assert "with 2 items (total=2)" in mailer.sent[-1][1]

    # Manual `--force` re-send of today (no --date) must ALSO still include both items!
    monkeypatch.setattr(bot_mod, "et_now", lambda tz=None: datetime.datetime(2026, 8, 26, 17, 5))
    assert bot.run_now(force=True) is True
    assert len(mailer.sent) == 3
    assert "with 2 items (total=2)" in mailer.sent[-1][1]
    store.close()
