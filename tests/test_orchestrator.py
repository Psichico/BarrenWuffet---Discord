import datetime
from datetime import timezone, timedelta
from src.orchestrator import Orchestrator

def test_get_sleep_duration_weekday(monkeypatch):
    # Wednesday 10 AM ET (July 1, 2026)
    target_dt = datetime.datetime(2026, 7, 1, 10, 0, 0, tzinfo=timezone(timedelta(hours=-4)))
    
    class FakeDatetime:
        @classmethod
        def now(cls, tz=None):
            return target_dt
            
    monkeypatch.setattr(datetime, "datetime", FakeDatetime)
    
    orch = Orchestrator(
        sources=[], filter_=None, sinks=[], store=None,
        poll_interval_seconds=300, batch_size=20
    )
    assert orch._get_sleep_duration() == 300

def test_get_sleep_duration_saturday(monkeypatch):
    # Saturday 2 PM ET (July 4, 2026)
    target_dt = datetime.datetime(2026, 7, 4, 14, 0, 0, tzinfo=timezone(timedelta(hours=-4)))
    
    class FakeDatetime:
        @classmethod
        def now(cls, tz=None):
            return target_dt
            
    monkeypatch.setattr(datetime, "datetime", FakeDatetime)
    
    orch = Orchestrator(
        sources=[], filter_=None, sinks=[], store=None,
        poll_interval_seconds=300, batch_size=20,
        poll_interval_weekend_seconds=7200
    )
    assert orch._get_sleep_duration() == 7200

def test_get_sleep_duration_friday_night(monkeypatch):
    # Friday 9 PM ET (July 3, 2026)
    target_dt = datetime.datetime(2026, 7, 3, 21, 0, 0, tzinfo=timezone(timedelta(hours=-4)))
    
    class FakeDatetime:
        @classmethod
        def now(cls, tz=None):
            return target_dt
            
    monkeypatch.setattr(datetime, "datetime", FakeDatetime)
    
    orch = Orchestrator(
        sources=[], filter_=None, sinks=[], store=None,
        poll_interval_seconds=300, batch_size=20
    )
    assert orch._get_sleep_duration() == 10800

def test_get_sleep_duration_sunday_night(monkeypatch):
    # Sunday 7 PM ET (July 5, 2026)
    target_dt = datetime.datetime(2026, 7, 5, 19, 0, 0, tzinfo=timezone(timedelta(hours=-4)))
    
    class FakeDatetime:
        @classmethod
        def now(cls, tz=None):
            return target_dt
            
    monkeypatch.setattr(datetime, "datetime", FakeDatetime)
    
    orch = Orchestrator(
        sources=[], filter_=None, sinks=[], store=None,
        poll_interval_seconds=300, batch_size=20
    )
    assert orch._get_sleep_duration() == 300


def test_filter_parse_error_retried_then_dropped(tmp_path):
    """Finding #1: filter_parse_error items are NOT marked seen immediately and
    are retried up to max_filter_retries."""
    from src.dedupe import SeenStore
    from src.filter.base import Filter
    from src.models import NewsItem
    from src.sinks.base import Sink

    class _FlakyFilter(Filter):
        def __init__(self):
            self.calls = 0

        def process(self, items):
            self.calls += 1
            for it in items:
                if self.calls == 1:
                    it.keep = False
                    it.reason = "filter_parse_error"
                else:
                    it.keep = True
                    it.urgency = "high"
                    it.reason = "earnings"
            return items

    class _Source:
        name = "s"
        def fetch(self):
            return [NewsItem(id="u1", source="s", headline="NVDA beats", url="u1")]

    class _Sink(Sink):
        name = "discord_news"
        def __init__(self):
            self.delivered = []
        def accepts(self, item):
            return True
        def deliver(self, item):
            self.delivered.append(item.id)
            return True

    store = SeenStore(str(tmp_path / "seen.db"))
    sink = _Sink()
    orch = Orchestrator(
        sources=[_Source()], filter_=_FlakyFilter(), sinks=[sink], store=store,
        poll_interval_seconds=300, batch_size=20, warm_start=False,
        max_filter_retries=3,
    )

    orch._run_once()
    assert sink.delivered == []
    assert not store.has_seen("u1")  # not permanently lost on first failure

    orch._run_once()
    assert sink.delivered == ["u1"]
    assert store.has_seen("u1")


def test_failed_delivery_retried_on_next_poll(tmp_path):
    """Finding #2: items whose Discord delivery fails are queued and retried."""
    from src.dedupe import SeenStore
    from src.filter.base import Filter
    from src.models import NewsItem
    from src.sinks.base import Sink

    class _KeepFilter(Filter):
        def process(self, items):
            for it in items:
                it.keep = True
                it.urgency = "high"
            return items

    class _OnceSource:
        name = "s"
        def __init__(self):
            self.calls = 0
        def fetch(self):
            self.calls += 1
            if self.calls == 1:
                return [NewsItem(id="u1", source="s", headline="NVDA beats", url="u1")]
            return []  # aged out of feed by poll 2

    class _FlakySink(Sink):
        name = "discord_news"
        def __init__(self):
            self.calls = 0
            self.delivered = []
        def accepts(self, item):
            return True
        def deliver(self, item):
            self.calls += 1
            if self.calls == 1:
                return False
            self.delivered.append(item.id)
            return True

    store = SeenStore(str(tmp_path / "seen.db"))
    sink = _FlakySink()
    orch = Orchestrator(
        sources=[_OnceSource()], filter_=_KeepFilter(), sinks=[sink], store=store,
        poll_interval_seconds=300, batch_size=20, warm_start=False,
        max_delivery_retries=3,
    )

    orch._run_once()
    assert sink.delivered == []
    assert not store.has_seen("u1")

    orch._run_once()
    assert sink.delivered == ["u1"]
    assert store.has_seen("u1")


def test_max_items_applied_after_removing_seen(tmp_path):
    """Finding #17: seen items do not consume the per-source max_items cap."""
    from src.dedupe import SeenStore
    from src.filter.base import Filter
    from src.models import NewsItem
    from src.sinks.base import Sink

    class _KeepFilter(Filter):
        def process(self, items):
            for it in items:
                it.keep = True
                it.urgency = "low"
            return items

    class _CappedSource:
        name = "s"
        max_items = 2
        def fetch(self):
            return [
                NewsItem(id=f"u{i}", source="s", headline=f"H{i}", url=f"u{i}")
                for i in range(5)
            ]

    class _Sink(Sink):
        name = "discord_news"
        def __init__(self):
            self.delivered = []
        def accepts(self, item):
            return True
        def deliver(self, item):
            self.delivered.append(item.id)
            return True

    store = SeenStore(str(tmp_path / "seen.db"))
    store.mark_seen(["u0", "u1", "u2"])  # first 3 already seen
    sink = _Sink()
    orch = Orchestrator(
        sources=[_CappedSource()], filter_=_KeepFilter(), sinks=[sink], store=store,
        poll_interval_seconds=300, batch_size=20, warm_start=False,
    )

    orch._run_once()
    assert sink.delivered == ["u3", "u4"]
