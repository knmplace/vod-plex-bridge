"""Fills provider details in its own task, so a catalog sync never waits for it.

New arrivals are asked for a few at once; the backlog one at a time, because each lookup can
reach the IPTV provider through Dispatcharr.
"""
import asyncio
import logging

from database import get_db

logger = logging.getLogger(__name__)

NEW_CONCURRENCY = 3
NEW_BATCH = 30
FAILURE_PAUSE_SECS = 30
IDLE_SECS = 60

_paused = False
_failures = 0


def note_failure():
    global _failures
    _failures += 1


def pause():
    global _paused
    _paused = True


def resume():
    global _paused
    _paused = False


def is_paused() -> bool:
    return _paused


async def run_batch() -> int:
    """One round: new arrivals if there are any, else one backlog movie. Returns movies waiting
    that this round took on (0 = nothing to do)."""
    import api  # api imports this module
    from scraper import NOT_ADULT
    db = await get_db()
    row = await (await db.execute(
        "SELECT COALESCE(SUM(enrich_priority = 1), 0), COUNT(*) FROM movies "
        f"WHERE provider_info_at IS NULL AND name != '' AND {NOT_ADULT}")).fetchone()
    new, waiting = row[0], row[1]
    if new:
        await api._enrich_from_provider_info(NEW_BATCH, priority_only=True, concurrency=NEW_CONCURRENCY)
        return min(new, NEW_BATCH)
    if waiting:
        await api._enrich_from_provider_info(1)
        return 1
    return 0


async def start_enrich_worker():
    while True:
        try:
            if _paused:
                await asyncio.sleep(IDLE_SECS)
                continue
            before = _failures
            took = await run_batch()
            if _failures > before:
                await asyncio.sleep(FAILURE_PAUSE_SECS)
            else:
                await asyncio.sleep(0.05 if took else IDLE_SECS)
        except Exception as e:
            logger.error(f"Provider-info worker: {e}")
            await asyncio.sleep(IDLE_SECS)
