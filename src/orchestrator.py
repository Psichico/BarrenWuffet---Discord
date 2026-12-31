"""The poll loop: wires sources -> dedupe -> filter -> sinks. See §12.

The orchestrator only knows the Source/Filter/Sink interfaces, never the concrete
implementations — that decoupling is the whole extensibility story.
"""

from __future__ import annotations

import logging
import signal
import time
from typing import Iterable

from src.dedupe import SeenStore
from src.filter.base import Filter
from src.models import NewsItem
from src.sinks.base import Sink
from src.sources.base import Source

logger = logging.getLogger(__name__)


def _chunks(items: list, size: int) -> Iterable[list]:
    for i in range(0, len(items), size):
        yield items[i:i + size]


class Orchestrator:
    def __init__(
        self,
        sources: list[Source],
        filter_: Filter,
        sinks: list[Sink],
        store: SeenStore,
        poll_interval_seconds: int,
        batch_size: int,
        poll_interval_weekend_seconds: int = 10800,
        prune_older_than_days: int = 30,
        warm_start: bool = True,
        on_item_kept=None,
        post_iteration_hook=None,
        max_filter_retries: int = 3,
        max_delivery_retries: int = 3,
    ):
        self.sources = sources
        self.filter = filter_
        self.sinks = sinks
        self.store = store
        self.poll_interval_seconds = poll_interval_seconds
        self.poll_interval_weekend_seconds = poll_interval_weekend_seconds
        self.batch_size = batch_size
        self.prune_older_than_days = prune_older_than_days
        self.warm_start = warm_start
        # Optional, feature-agnostic extension points (both no-ops when unset):
        #   on_item_kept(item)       — called once per kept, non-duplicate item
        #   post_iteration_hook()    — called once after each poll iteration
        # Used by the optional cadbury_bot bolt-on; safe to leave in place.
        self.on_item_kept = on_item_kept
        self.post_iteration_hook = post_iteration_hook
        self.max_filter_retries = max_filter_retries
        self.max_delivery_retries = max_delivery_retries
        self._filter_failures: dict[str, int] = {}
        self._delivery_failures: dict[str, int] = {}
        self._delivery_retry_queue: dict[str, NewsItem] = {}
        # Sources that failed during warm start and must complete a warm-start
        # seed before they are allowed to deliver alerts.
        self._pending_warm_start: set[str] = set()
        self._stop = False

    # --- lifecycle --------------------------------------------------------

    def _install_signal_handlers(self) -> None:
        def handle(signum, frame):
            logger.info("Received signal %s — finishing current iteration then "
                        "exiting.", signum)
            self._stop = True
        signal.signal(signal.SIGTERM, handle)
        signal.signal(signal.SIGINT, handle)

    def run_forever(self) -> None:
        self._install_signal_handlers()

        if self.warm_start and self.store.is_empty():
            self._warm_start()

        while not self._stop:
            try:
                self._run_once()
            except Exception as e:  # one bad iteration must not kill the worker
                logger.exception("Iteration failed, continuing: %s", e)

            if self.post_iteration_hook is not None:
                try:
                    self.post_iteration_hook()
                except Exception as e:  # a hook must never kill the worker
                    logger.exception("post-iteration hook failed, continuing: %s", e)

            if self._stop:
                break
            sleep_duration = self._get_sleep_duration()
            self._sleep(sleep_duration)

        logger.info("Orchestrator stopped cleanly.")
        self.store.close()

    # --- one poll ---------------------------------------------------------

    def _fetch_all(self) -> list[NewsItem]:
        all_items: list[NewsItem] = []
        for source in self.sources:
            try:
                all_items += source.fetch()  # never raises by contract
            except Exception as e:  # defensive: honor "never crash the loop"
                logger.error("Source %s raised (contract violation): %s",
                             getattr(source, "name", source), e)
        return all_items

    def _warm_start(self) -> None:
        logger.info("Warm start: marking current items as seen WITHOUT "
                    "delivering (avoids dumping backlog to Discord).")
        total_marked = 0
        for source in self.sources:
            src_name = getattr(source, "name", str(source))
            try:
                src_items = source.fetch()
            except Exception as e:
                logger.error("Warm start: source %s raised: %s — deferring warm start",
                             src_name, e)
                self._pending_warm_start.add(src_name)
                continue
            if not getattr(source, "last_fetch_ok", True):
                logger.warning(
                    "Warm start: source %s failed to fetch — will retry warm start "
                    "before allowing delivery from this feed.", src_name,
                )
                self._pending_warm_start.add(src_name)
                continue
            self.store.mark_seen([i.id for i in src_items])
            total_marked += len(src_items)
        logger.info("Warm start complete: %d items marked seen (%d source(s) deferred).",
                    total_marked, len(self._pending_warm_start))

    def _run_once(self) -> None:
        # 1. Retry any previously kept items whose Discord delivery failed.
        if self._delivery_retry_queue:
            retry_ids = list(self._delivery_retry_queue.keys())
            logger.info("Retrying delivery for %d queued item(s).", len(retry_ids))
            for item_id in retry_ids:
                item = self._delivery_retry_queue[item_id]
                if self._attempt_delivery_with_retry(item, is_retry=True):
                    self.store.mark_seen([item.id])

        # 2. Fetch per source, remove already-seen items FIRST, then apply any
        #    per-source max_items cap so seen items never crowd out new ones.
        total_fetched = 0
        new_items: list[NewsItem] = []
        seen_in_poll: set[str] = set(self._delivery_retry_queue.keys())
        for source in self.sources:
            src_name = getattr(source, "name", str(source))
            try:
                src_items = source.fetch()
            except Exception as e:
                logger.error("Source %s raised (contract violation): %s",
                             src_name, e)
                continue
            if src_name in self._pending_warm_start:
                if getattr(source, "last_fetch_ok", True):
                    self.store.mark_seen([i.id for i in src_items])
                    self._pending_warm_start.discard(src_name)
                    logger.info(
                        "Deferred warm start complete for %s: %d items marked seen.",
                        src_name, len(src_items),
                    )
                else:
                    logger.warning(
                        "Deferred warm start for %s still failing — skipping delivery.",
                        src_name,
                    )
                continue
            total_fetched += len(src_items)
            unseen = [
                i for i in src_items
                if not self.store.has_seen(i.id) and i.id not in seen_in_poll
            ]
            max_items = getattr(source, "max_items", None)
            if max_items and len(unseen) > max_items:
                logger.info("Source %s: capping %d unseen items to %d",
                            getattr(source, "name", source), len(unseen), max_items)
                unseen = unseen[:max_items]
            for i in unseen:
                seen_in_poll.add(i.id)
                new_items.append(i)

        logger.info("Fetched %d items, %d new.", total_fetched, len(new_items))

        if new_items:
            for batch in _chunks(new_items, self.batch_size):
                self.filter.process(batch)  # sets keep/urgency/reason/rewritten
                ids_to_mark_seen: list[str] = []
                for item in batch:
                    if not item.keep:
                        if item.reason == "filter_parse_error":
                            attempts = self._filter_failures.get(item.id, 0) + 1
                            if attempts < self.max_filter_retries:
                                self._filter_failures[item.id] = attempts
                                logger.warning(
                                    "Filter error for %s (attempt %d/%d) — will retry next poll",
                                    item.headline, attempts, self.max_filter_retries,
                                )
                                continue
                            logger.error(
                                "Filter error for %s reached max retries (%d) — dropping",
                                item.headline, self.max_filter_retries,
                            )
                            self._filter_failures.pop(item.id, None)
                            ids_to_mark_seen.append(item.id)
                            continue
                        self._filter_failures.pop(item.id, None)
                        logger.info("DROPPED %s (%s)", item.headline, item.reason)
                        ids_to_mark_seen.append(item.id)
                        continue

                    self._filter_failures.pop(item.id, None)
                    if self._attempt_delivery_with_retry(item, is_retry=False):
                        ids_to_mark_seen.append(item.id)

                # mark_seen AFTER processing so a crash mid-filter or retryable
                # error doesn't permanently swallow an unprocessed item.
                if ids_to_mark_seen:
                    self.store.mark_seen(ids_to_mark_seen)

        self.store.prune(self.prune_older_than_days)
        self.store.prune_stories(self.prune_older_than_days)

    def _attempt_delivery_with_retry(self, item: NewsItem, *, is_retry: bool) -> bool:
        """Deliver ``item`` to eligible sinks with per-channel story dedupe.

        Returns True when ``item.id`` should be marked seen (either delivered,
        all accepting sinks already saw the story, no sink accepts it, or retry
        budget exhausted). Returns False when delivery failed and the item is
        queued for retry on the next poll.
        """
        story_key = item.meta.get("story_key")
        accepting_sinks = [s for s in self.sinks if s.accepts(item)]

        # Determine which accepting sinks haven't already posted this story.
        target_sinks: list[Sink] = []
        for sink in accepting_sinks:
            if story_key and self.store.has_recent_story(story_key, channel=sink.name):
                logger.info("SKIPPED duplicate story %r on sink %s for %s",
                            story_key, sink.name, item.headline)
                continue
            target_sinks.append(sink)

        if not target_sinks:
            # Either no sink accepts this item, or every accepting sink already
            # delivered this story — nothing to retry.
            self._delivery_failures.pop(item.id, None)
            self._delivery_retry_queue.pop(item.id, None)
            return True

        if not is_retry and self.on_item_kept is not None:
            # Fires once for kept, non-duplicate items regardless of whether
            # delivery below succeeds. Must never raise.
            try:
                self.on_item_kept(item)
            except Exception as e:
                logger.exception("on_item_kept hook failed, continuing: %s", e)

        delivered_to = self._deliver_to_sinks(item, target_sinks)
        if delivered_to:
            if story_key:
                for sink_name in delivered_to:
                    self.store.mark_story_seen(story_key, channel=sink_name)
            self._delivery_failures.pop(item.id, None)
            self._delivery_retry_queue.pop(item.id, None)
            return True

        # Delivery failed for all target sinks — retry up to max_delivery_retries.
        attempts = self._delivery_failures.get(item.id, 0) + 1
        if attempts < self.max_delivery_retries:
            self._delivery_failures[item.id] = attempts
            self._delivery_retry_queue[item.id] = item
            logger.warning(
                "Delivery failed for %s (attempt %d/%d) — queued for retry",
                item.headline, attempts, self.max_delivery_retries,
            )
            return False

        logger.error(
            "Delivery failed for %s after %d attempts — giving up",
            item.headline, self.max_delivery_retries,
        )
        self._delivery_failures.pop(item.id, None)
        self._delivery_retry_queue.pop(item.id, None)
        return True

    def _deliver_to_sinks(self, item: NewsItem, sinks: list[Sink]) -> list[str]:
        delivered_to: list[str] = []
        for sink in sinks:
            if sink.deliver(item):
                delivered_to.append(sink.name)
        logger.info("KEPT [%s] %s -> %s", item.urgency, item.headline, delivered_to)
        return delivered_to

    def _deliver(self, item: NewsItem) -> bool:
        accepting = [s for s in self.sinks if s.accepts(item)]
        return bool(self._deliver_to_sinks(item, accepting))

    # --- helpers (overridable for tests) ----------------------------------

    def _get_sleep_duration(self) -> int:
        import datetime
        from datetime import timedelta
        from zoneinfo import ZoneInfo

        et_tz = ZoneInfo("America/New_York")
        now_et = datetime.datetime.now(et_tz)

        weekday = now_et.weekday()  # 0=Monday, ..., 5=Saturday, 6=Sunday
        hour = now_et.hour

        # Friday after 20:00 (8 PM ET, when post-market ends) to Sunday before
        # 18:00 (6 PM ET, when futures reopen).
        is_weekend = False
        if weekday == 5:  # Saturday
            is_weekend = True
        elif weekday == 6:  # Sunday
            if hour < 18:
                is_weekend = True
        elif weekday == 4:  # Friday
            if hour >= 20:
                is_weekend = True

        if is_weekend:
            # Cap weekend sleep at Sunday 18:00 ET so futures-open alerts aren't
            # delayed by up to 3 hours.
            days_until_sunday = (6 - weekday) % 7
            reopen_et = (now_et + timedelta(days=days_until_sunday)).replace(
                hour=18, minute=0, second=0, microsecond=0
            )
            until_reopen = max(1, int((reopen_et - now_et).total_seconds()))
            return min(self.poll_interval_weekend_seconds, until_reopen)
        return self.poll_interval_seconds

    def _sleep(self, seconds: int) -> None:
        # Sleep in short slices so SIGTERM is honored promptly.
        remaining = seconds
        while remaining > 0 and not self._stop:
            step = min(1, remaining)
            time.sleep(step)
            remaining -= step
