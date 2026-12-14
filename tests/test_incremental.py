"""Fast catalog sync: only differences are written, removals are safeguarded, a change at
Dispatcharr triggers a sync, and provider details are filled outside the sync."""
import asyncio
import json
import time
from datetime import datetime

import pytest

from test_enrichment import _col, _fake_dispatcharr, _seed, fresh_db  # noqa: F401
import api  # noqa: E402
import database  # noqa: E402
import dump_sync  # noqa: E402
import enrich_worker  # noqa: E402
import last_change  # noqa: E402
import removals  # noqa: E402
import scraper  # noqa: E402
import series_scraper  # noqa: E402
import setup_scripts  # noqa: E402
import stream_mapper  # noqa: E402


def _movie(i, name=None):
    return {"id": i, "uuid": f"u{i}", "name": name or f"Movie {i}", "year": 2020, "rating": 5,
            "genre": "Drama", "description": "", "tmdb_id": str(i), "imdb_id": None,
            "custom_properties": {}, "logo": None}


@pytest.fixture()
def files(tmp_path, monkeypatch):
    paths = {name: str(tmp_path / name) for name in setup_scripts.DUMP_FILES}
    monkeypatch.setattr(setup_scripts, "DUMP_FILES", paths)
    monkeypatch.setattr(setup_scripts, "DUMP_TRIGGER_FILE", str(tmp_path / ".dump-trigger"))
    monkeypatch.setattr(api, "CATEGORY_MAPPING_FILE", paths["category_mapping.json"])
    monkeypatch.setattr(api, "STREAM_MAPPING_FILE", paths["stream_mapping.json"])
    monkeypatch.setattr(stream_mapper, "MAPPING_FILE", paths["stream_mapping.json"])
    monkeypatch.setenv("SERIES_METADATA_FILE", paths["series_metadata.json"])
    monkeypatch.setenv("CATEGORY_MAPPING_FILE", paths["category_mapping.json"])
    monkeypatch.setenv("SERIES_CATEGORY_MAPPING_FILE", paths["series_category_mapping.json"])
    return paths


def _write(path, data):
    with open(path, "w") as f:
        json.dump(data, f)


# ---- snapshot exchange -------------------------------------------------------------------

def test_signature_is_kept_only_once_the_snapshot_arrives(fresh_db, files):
    async def run():
        await database.init_db()
        for path in files.values():
            _write(path, [])
        await dump_sync.record_upload([], {"changed": True, "signature": "s1"})
        assert (await dump_sync.script_values())["DUMP_SIGNATURE"] == ""
        await dump_sync.record_upload(["category_mapping.json"], None)
        assert (await dump_sync.script_values())["DUMP_SIGNATURE"] == "s1"

    asyncio.run(run())


def test_force_applies_once_and_a_missing_file_clears_the_signature(fresh_db, files):
    async def run():
        await database.init_db()
        for path in files.values():
            _write(path, [])
        await dump_sync.record_upload(["category_mapping.json"], {"changed": True, "signature": "s1"})
        dump_sync.note_trigger("force")
        assert (await dump_sync.script_values())["DUMP_FORCE"] == "1"
        assert (await dump_sync.script_values())["DUMP_FORCE"] == "0"
        dump_sync.note_trigger("check")
        assert (await dump_sync.script_values())["DUMP_FORCE"] == "0"
        import os
        os.remove(files["series_metadata.json"])
        assert (await dump_sync.script_values())["DUMP_SIGNATURE"] == ""

    asyncio.run(run())


def test_request_hears_nothing_changed(fresh_db, files, monkeypatch):
    real_sleep = asyncio.sleep

    async def run():
        await database.init_db()

        async def agent(_secs):
            await dump_sync.record_upload([], {"changed": False, "signature": "s"})
            await real_sleep(0)

        monkeypatch.setattr(dump_sync.asyncio, "sleep", agent)
        assert await dump_sync.request_dump(False) == "unchanged"
        with open(setup_scripts.DUMP_TRIGGER_FILE) as f:
            assert f.read() == "check"

    asyncio.run(run())


# ---- only differences --------------------------------------------------------------------

def test_second_pass_over_the_same_movies_writes_nothing(fresh_db):
    async def run():
        db = await _seed([])
        assert sorted(await scraper.upsert_changed_movies(db, [_movie(1), _movie(2)])) == [1, 2]
        before = db.total_changes
        assert await scraper.upsert_changed_movies(db, [_movie(1), _movie(2)]) == []
        assert db.total_changes == before
        assert await scraper.upsert_changed_movies(db, [_movie(1), _movie(2, "Renamed")]) == [2]
        assert await _col(db, "name", 2) == "Renamed"
        assert await _col(db, "enrich_priority", 2) == 1

    asyncio.run(run())


def test_bulk_import_is_not_treated_as_new_arrivals(fresh_db, monkeypatch):
    monkeypatch.setattr(scraper, "PRIORITY_LIMIT", 1)

    async def run():
        db = await _seed([])
        await scraper.upsert_changed_movies(db, [_movie(1), _movie(2)])
        assert not await _col(db, "enrich_priority", 1)

    asyncio.run(run())


def test_stream_mapping_ignores_order(fresh_db, files):
    a = {"stream_id": "1", "ext": "mkv", "account_id": 1, "account_name": "A"}
    b = {"stream_id": "2", "ext": "mkv", "account_id": 2, "account_name": "B"}
    c = {"stream_id": "3", "ext": "mkv", "account_id": 3, "account_name": "C"}

    async def run():
        db = await _seed([{"id": 1}])
        _write(files["stream_mapping.json"], {"1": [a, b, c]})
        assert await stream_mapper.apply_stream_mapping_to_db() == 1
        _write(files["stream_mapping.json"], {"1": [c, b, a], "99": [a]})
        assert await stream_mapper.apply_stream_mapping_to_db() == 0

    asyncio.run(run())


def test_sync_rows_touches_only_differences(fresh_db):
    async def run():
        db = await _seed([])
        await api._sync_rows(db, "movie_categories", ("movie_id", "category_id"), {(1, 7), (2, 7)})
        before = db.total_changes
        await api._sync_rows(db, "movie_categories", ("movie_id", "category_id"), {(1, 7), (2, 7)})
        assert db.total_changes == before
        await api._sync_rows(db, "movie_categories", ("movie_id", "category_id"), {(2, 7)})
        assert db.total_changes == before + 1

    asyncio.run(run())


# ---- removals ----------------------------------------------------------------------------

def _row(i, activated=0, missing_since=None):
    return {"id": i, "activated": activated, "missing_since": missing_since}


def test_activated_title_needs_two_snapshots():
    rows = [_row(1, activated=1), _row(2)]
    remove, mark, clear, _ = removals.plan_removals(rows, set(), 100, guarded=True)
    assert [r["id"] for r in remove] == [2] and mark == [1]
    held = [_row(1, activated=1, missing_since=100)]
    assert removals.plan_removals(held, set(), 100, guarded=True)[0] == []
    assert [r["id"] for r in removals.plan_removals(held, set(), 200, guarded=True)[0]] == [1]
    assert removals.plan_removals(held, {1}, 200, guarded=True)[2] == [1]


def test_mass_loss_removes_nothing_unless_the_user_asked():
    rows = [_row(i) for i in range(1000)]
    remove, mark, _, warning = removals.plan_removals(rows, set(range(700)), 100, guarded=True)
    assert remove == [] and mark == [] and "300 of 1000" in warning
    assert len(removals.plan_removals(rows, set(range(700)), 100, guarded=False)[0]) == 300


def test_empty_snapshot_removes_nothing(fresh_db, files):
    async def run():
        db = await _seed([{"id": 1}])
        await db.execute("INSERT INTO selected_categories (category_id, enabled) VALUES (7, 1)")
        _write(files["category_mapping.json"], [])
        assert await api._prune_unselected_movies(db) == 0

    asyncio.run(run())


def test_refresh_does_not_delete_a_held_movie(fresh_db, files, monkeypatch):
    asked = []

    async def fetch(ids, progress=None):
        asked.append(set(ids))
        return {}, set(), 0

    async def nothing(*a, **k):
        return None

    monkeypatch.setattr(api, "fetch_movies", fetch)
    monkeypatch.setattr(api, "_plex_remove_movies", nothing)

    async def run():
        db = await _seed([{"id": 1, "activated": 1}, {"id": 2}])
        await db.execute("INSERT INTO selected_categories (category_id, enabled) VALUES (7, 1)")
        await db.commit()
        _write(files["category_mapping.json"], [{"id": 7, "movie_ids": [2]}])
        await api._run_catalog_refresh_counted()
        assert asked == [{2}]
        assert await _col(db, "missing_since", 1)
        assert await removals.pending()

    asyncio.run(run())


# ---- series ------------------------------------------------------------------------------

def test_series_come_from_the_snapshot_without_listing_dispatcharr(fresh_db, files, monkeypatch):
    class NoCalls:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, *a, **k):
            raise AssertionError("listed Dispatcharr")

    async def nothing(*a, **k):
        return None

    monkeypatch.setattr(series_scraper.httpx, "AsyncClient", NoCalls)
    monkeypatch.setattr(series_scraper, "enrich_series_from_tmdb", nothing)
    show = {"id": 5, "uuid": "s5", "name": "Show", "year": 2020, "rating": 0, "genre": "", "description": "",
            "tmdb_id": None, "custom_properties": {}, "logo": None, "language": "", "accounts": ["A", "B"]}

    async def run():
        db = await _seed([])
        _write(files["series_metadata.json"], [show])
        await series_scraper._scrape_series_catalog()
        row = await (await db.execute("SELECT name, account_names FROM series WHERE id = 5")).fetchone()
        assert (row["name"], row["account_names"]) == ("Show", "A, B")
        await series_scraper._scrape_series_catalog()
        msg = await (await db.execute("SELECT message FROM series_sync_state")).fetchone()
        assert "(0 new or changed)" in msg["message"]

    asyncio.run(run())


# ---- change check ------------------------------------------------------------------------

@pytest.fixture()
def check(monkeypatch):
    state = {"reply": "changed", "requests": [], "runs": [], "recent": True}

    async def request(force):
        state["requests"].append(force)
        return state["reply"]

    async def movies(*a, **k):
        state["runs"].append(("movies", k))

    async def series(*a, **k):
        state["runs"].append(("series", k))

    monkeypatch.setattr(dump_sync, "request_dump", request)
    monkeypatch.setattr(setup_scripts, "agent_recent", lambda: state["recent"])
    monkeypatch.setattr(api, "_run_catalog_sync", movies)
    monkeypatch.setattr(api, "scrape_series_catalog", series)
    monkeypatch.setattr(api, "_refresh_running", False)
    api._pending_apply.clear()
    dump_sync.take_changed()
    return state


async def _schedule(movies, series):
    await database.init_db()
    db = await database.get_db()
    await db.execute("INSERT INTO selected_categories (category_id, enabled) VALUES (7, 1)")
    await db.commit()
    await api.save_catalog_schedule(movies, series, now=datetime(2026, 1, 1))
    return db


def test_a_change_syncs_what_has_automatic_sync_on(fresh_db, check):
    async def run():
        await _schedule(0, 0)
        assert await api.run_change_check() == [] and check["requests"] == []
        await api.save_catalog_schedule(4, 0)
        check["reply"] = "unchanged"
        assert await api.run_change_check() == []
        check["reply"] = "changed"
        assert await api.run_change_check() == ["movies"]
        assert check["runs"] == [("movies", {"fresh": False, "scheduled": False})]
        check["recent"] = False
        assert await api.run_change_check() == []

    asyncio.run(run())


def test_a_change_seen_while_busy_is_applied_next_time(fresh_db, check):
    async def run():
        db = await _schedule(4, 0)
        await db.execute("UPDATE sync_state SET status = 'enriching'")
        await db.commit()
        assert await api.run_change_check() == []
        await db.execute("UPDATE sync_state SET status = 'idle'")
        await db.commit()
        check["reply"] = "unchanged"
        assert await api.run_change_check() == ["movies"]

    asyncio.run(run())


def test_a_held_removal_forces_the_next_snapshot(fresh_db, check):
    async def run():
        db = await _schedule(4, 0)
        await db.execute("INSERT INTO movies (id, uuid, name, missing_since) VALUES (1, 'u', 'M', ?)", (time.time(),))
        await db.commit()
        await api.run_change_check()
        assert check["requests"] == [True]

    asyncio.run(run())


def test_a_selection_change_is_applied_without_a_change_at_dispatcharr(fresh_db, check):
    async def run():
        db = await _schedule(4, 0)
        await api._selection_changed(db)
        check["reply"] = "unchanged"
        assert await api.run_change_check() == []
        await db.execute("INSERT INTO selected_categories (category_id, enabled) VALUES (8, 1)")
        await db.commit()
        assert await api.run_change_check() == ["movies"]

    asyncio.run(run())


def test_a_change_brought_by_another_snapshot_is_not_lost(fresh_db, files, check):
    async def run():
        await _schedule(4, 0)
        await dump_sync.record_upload(["category_mapping.json"], {"changed": True, "signature": "new"})
        check["reply"] = "unchanged"
        assert await api.run_change_check() == ["movies"]
        await dump_sync.record_upload(["category_mapping.json"], {"changed": True, "signature": "new"})
        assert await api.run_change_check() == []

    asyncio.run(run())


# ---- provider details --------------------------------------------------------------------

def test_new_arrivals_first_then_backlog_one_at_a_time(fresh_db, monkeypatch):
    calls = []
    _fake_dispatcharr(monkeypatch, {}, calls)
    enrich_worker.resume()

    async def run():
        await _seed([{"id": 1}, {"id": 2}, {"id": 3, "enrich_priority": 1}])
        assert await enrich_worker.run_batch() == 1
        assert calls == [3]
        assert await enrich_worker.run_batch() == 1
        assert calls == [3, 2]

    asyncio.run(run())


def test_a_server_error_is_retried_three_times_then_dropped(fresh_db, monkeypatch):
    calls = []
    _fake_dispatcharr(monkeypatch, {1: 500}, calls)
    enrich_worker.resume()

    async def run():
        db = await _seed([{"id": 1}])
        for attempt in (1, 2):
            await enrich_worker.run_batch()
            assert await _col(db, "provider_info_at", 1) is None, attempt
        await enrich_worker.run_batch()
        assert await _col(db, "provider_info_at", 1)
        assert await enrich_worker.run_batch() == 0

    asyncio.run(run())


def test_stop_pauses_lookups(fresh_db, monkeypatch):
    calls = []
    _fake_dispatcharr(monkeypatch, {}, calls)

    async def run():
        await _seed([{"id": 1}])
        enrich_worker.pause()
        await enrich_worker.run_batch()
        assert calls == []
        enrich_worker.resume()

    asyncio.run(run())


# ---- adult titles --------------------------------------------------------------------------

async def _adult_seed():
    db = await _seed([{"id": 1}, {"id": 2, "is_adult": 1}, {"id": 3}, {"id": 4, "tmdb_id": "9"}])
    await db.execute("INSERT INTO vod_categories (id, name, category_type) VALUES (7, 'XXX Adult', 'movie')")
    await db.executemany("INSERT INTO movie_categories (movie_id, category_id) VALUES (?, 7)", [(3,), (4,)])
    await db.commit()
    return db


def test_adult_titles_are_never_looked_up(fresh_db, monkeypatch):
    calls, searched = [], []
    _fake_dispatcharr(monkeypatch, {}, calls)
    enrich_worker.resume()

    async def search(title, year):
        searched.append(title)
        return [], True

    monkeypatch.setattr(scraper.tmdb_local, "has_credentials", lambda: True)
    monkeypatch.setattr(scraper.tmdb_local, "search_movie", search)

    async def run():
        await _adult_seed()
        assert await enrich_worker.run_batch() == 1
        assert await enrich_worker.run_batch() == 0
        assert calls == [1]
        await scraper.search_tmdb_for_missing()
        assert searched == ["Movie 1"]
        assert (await scraper.enrich_from_tmdb())["remaining"] == 0

    asyncio.run(run())


def test_adult_flag_comes_from_dispatcharr_and_leaves_other_signatures_alone(fresh_db):
    assert scraper.movie_sig(_movie(1)) == scraper.movie_sig({**_movie(1), "is_adult": False})

    async def run():
        db = await _seed([])
        await scraper.upsert_changed_movies(db, [_movie(1), {**_movie(2), "is_adult": True}])
        assert (await _col(db, "is_adult", 1), await _col(db, "is_adult", 2)) == (0, 1)

    asyncio.run(run())


# ---- header activity -----------------------------------------------------------------------

def test_activity_lists_what_is_running(fresh_db):
    async def run():
        db = await _seed([{"id": 1}])
        await db.execute("INSERT OR IGNORE INTO sync_state (id) VALUES (1)")
        await db.commit()
        api._waiting_cache.clear()
        idle = await api.activity()
        assert idle["running"] == []
        assert idle["background"] == [{"label": "Filling movie details", "detail": "1 movies waiting"}]
        await db.execute("UPDATE sync_state SET status = 'scraping', message = 'Saved 5 movies'")
        await db.execute("UPDATE series_sync_state SET status = 'scraping', message = 'Page 2'")
        await db.commit()
        busy = (await api.activity())["running"]
        assert [(i["label"], i["detail"]) for i in busy] == [("Movie sync", "Saved 5 movies"), ("Series sync", "Page 2")]

    asyncio.run(run())


def test_added_and_removed_are_counted_per_day(fresh_db):
    async def run():
        db = await _seed([{"id": 1}, {"id": 2}])
        before = await last_change.ids("movies")
        await last_change.record("movies", before)
        assert await last_change.get("movies") is None
        await db.execute("DELETE FROM movies WHERE id = 1")
        await db.execute("INSERT INTO movies (id, uuid, name) VALUES (3, 'u3', 'C')")
        await last_change.record("movies", before, datetime(2026, 1, 1, 9))
        await last_change.record("movies", {2}, datetime(2026, 1, 1, 10))
        got = await last_change.get("movies")
        assert (got["added"], got["removed"], got["at"][11:13]) == (2, 1, "10")
        await last_change.record("movies", {2}, datetime(2026, 1, 2, 9))
        assert (await last_change.get("movies"))["added"] == 1
        await last_change.record("movies", await last_change.ids("movies"), datetime(2026, 1, 3))
        assert (await last_change.get("movies"))["at"].startswith("2026-01-02")

    asyncio.run(run())
