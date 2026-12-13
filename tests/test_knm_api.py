"""/api/knm/: off by default, Dispatcharr-key sign-in, and add/remove through the web UI's own code."""
import asyncio
import json

import pytest

from test_enrichment import fresh_db  # noqa: F401
import activation_queue  # noqa: E402
import api  # noqa: E402
import config  # noqa: E402
import database  # noqa: E402
import knm_api  # noqa: E402

PEOPLE = {"boss": {"username": "Boss", "user_level": 10}, "kid": {"username": "Kid", "user_level": 1}}


class Req:
    def __init__(self, key="", body=None):
        self.headers = {"x-dispatcharr-key": key} if key else {}
        self._body = body

    async def json(self):
        return self._body


@pytest.fixture()
def bridge(fresh_db, monkeypatch):
    async def ask(url, key):
        return PEOPLE.get(key)

    async def no_sleep(_):
        return None

    removed = []

    async def deactivate_movies(ids):
        db = await database.get_db()
        for i in ids:
            await db.execute("UPDATE movies SET activated = 0 WHERE id = ?", (i,))
        await db.commit()
        removed.append(("movie", sorted(ids)))

    async def deactivate_episodes(ids):
        removed.append(("episode", sorted(ids)))

    knm_api._users.clear()
    monkeypatch.setattr(knm_api, "_ask_dispatcharr", ask)
    monkeypatch.setattr(knm_api.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(api, "deactivate_movie_ids", deactivate_movies)
    monkeypatch.setattr(api, "deactivate_episode_ids", deactivate_episodes)
    monkeypatch.setattr(api, "load_stream_mapping", lambda: {})
    monkeypatch.setattr(config, "DISPATCHARR_URL", "http://dispatcharr.test")
    monkeypatch.setattr(config, "KNM_ALLOW", "true")
    monkeypatch.setattr(config, "KNM_USERS", "")
    return removed


def run(coro):
    async def go():
        await database.init_db()
        db = await database.get_db()
        import sources
        await db.executescript(sources.SCHEMA)
        await db.execute("INSERT INTO movies (id, uuid, name, year, tmdb_id) VALUES (1, 'a', 'EN - The Matrix', 1999, '603')")
        await db.execute("INSERT INTO movies (id, uuid, name, year, in_plex) VALUES (2, 'b', 'Heat', 1995, 'Movies')")
        await db.execute("INSERT INTO user_movie_categories (id, name, strm_folder) VALUES (7, 'Kids', 'kids')")
        await db.execute("INSERT INTO series (id, uuid, name, year, tmdb_id) VALUES (5, 's', 'Show', 2001, '42')")
        await db.execute("INSERT INTO series_categories (id, name, strm_folder) VALUES (3, 'Shows', 'shows')")
        for eid, season, num in ((10, 1, 1), (11, 1, 2), (12, 2, 1)):
            await db.execute("INSERT INTO episodes (id, uuid, series_id, season_number, episode_number, name) "
                             "VALUES (?, ?, 5, ?, ?, 'e')", (eid, f"e{eid}", season, num))
        await db.commit()
        return await coro()

    return asyncio.run(go())


def status(resp):
    return getattr(resp, "status_code", 200)


def body(resp):
    return json.loads(resp.body) if hasattr(resp, "body") else resp


async def rows(sql):
    db = await database.get_db()
    return [dict(r) for r in await (await db.execute(sql)).fetchall()]


def test_off_by_default():
    assert config.DEFAULTS["KNM_ALLOW"] == "false"


def test_switch_off_refuses_even_an_admin(bridge, monkeypatch):
    monkeypatch.setattr(config, "KNM_ALLOW", "false")

    async def go():
        r = await knm_api.me(Req("boss"))
        assert status(r) == 403 and body(r)["enabled"] is False and body(r)["app"] == "vod-plex-bridge"

    run(go)


def test_sign_in_and_allow_list(bridge, monkeypatch):
    async def go():
        assert status(await knm_api.me(Req())) == 401
        assert status(await knm_api.me(Req("wrong"))) == 401
        assert (await knm_api.me(Req("boss")))["admin"] is True
        me = await knm_api.me(Req("kid"))
        assert me["allowed"] is False and me["admin"] is False
        assert status(await knm_api.items(Req("kid"))) == 403
        monkeypatch.setattr(config, "KNM_USERS", "someone, kid")
        assert (await knm_api.me(Req("kid")))["allowed"] is True

    run(go)


def test_libraries(bridge):
    async def go():
        movie = await knm_api.libraries(Req("boss"), kind="movie")
        assert [x["id"] for x in movie["libraries"]] == ["auto", "default", "7"]
        show = await knm_api.libraries(Req("boss"), kind="show")
        assert [x["id"] for x in show["libraries"]] == ["3"]

    run(go)


def test_title_lookup_by_name_and_states(bridge):
    async def go():
        r = await knm_api.title(Req("boss"), kind="movie", title="Matrix", year="1999")
        assert r["found"] and r["title_id"] == 1 and r["state"] == "none"
        r = await knm_api.title(Req("boss"), kind="movie", id="2")
        assert r["state"] == "in_plex"
        r = await knm_api.title(Req("boss"), kind="movie", title="Nope", year="1999")
        assert r["found"] is False

    run(go)


def test_an_id_from_another_provider_list_is_not_trusted(bridge):
    async def go():
        # id 2 is Heat here; the app meant The Matrix (its number in some other list).
        r = await knm_api.title(Req("boss"), kind="movie", id="2", title="The Matrix", year="1999")
        assert r["title_id"] == 1
        r = await knm_api.title(Req("boss"), kind="movie", id="1", tmdb_id="603", title="Matrix")
        assert r["title_id"] == 1
        r = await knm_api.title(Req("boss"), kind="movie", id="1", title="Something Else", year="1980")
        assert r["found"] is False

    run(go)


def test_add_movie_queues_once_with_the_picked_library(bridge):
    async def go():
        req = {"kind": "movie", "title_id": 1, "library_id": "7"}
        assert (await knm_api.add(Req("boss", req)))["status"] == "queued"
        assert await rows("SELECT movie_id, category FROM activation_queue") == [{"movie_id": 1, "category": "7"}]
        assert (await knm_api.add(Req("boss", req)))["status"] == "already"
        t = await knm_api.title(Req("boss"), kind="movie", tmdb_id="603")
        assert t["state"] == "queued" and t["library"] == {"id": "7", "name": "Kids"}
        waiting = (await knm_api.items(Req("boss")))["waiting"]
        assert waiting[0]["library"] == "Kids"

    run(go)


def test_add_movie_needs_a_library_and_refuses_a_second_listing(bridge):
    async def go():
        assert status(await knm_api.add(Req("boss", {"kind": "movie", "title_id": 1}))) == 400
        assert status(await knm_api.add(Req("boss", {"kind": "movie", "title_id": 1, "library_id": "99"}))) == 400
        assert status(await knm_api.add(Req("boss", {"kind": "movie", "title_id": 2, "library_id": "auto"}))) == 400
        assert await rows("SELECT * FROM activation_queue") == []

    run(go)


def test_only_an_admin_removes(bridge, monkeypatch):
    monkeypatch.setattr(config, "KNM_USERS", "kid")

    async def go():
        db = await database.get_db()
        await db.execute("UPDATE movies SET activated = 1 WHERE id = 1")
        await db.commit()
        req = {"kind": "movie", "title_id": 1}
        assert status(await knm_api.remove(Req("kid", req))) == 403
        assert bridge == []
        assert (await knm_api.remove(Req("boss", req)))["status"] == "removed"
        assert bridge == [("movie", [1])]

    run(go)


def test_add_show_seasons_and_follow(bridge):
    async def go():
        req = {"kind": "show", "title_id": 5, "library_id": "3", "seasons": [1], "add_new_episodes": False}
        assert (await knm_api.add(Req("boss", req)))["status"] == "queued"
        q = await rows("SELECT category_id, episode_ids FROM series_activation_queue")
        assert q[0]["category_id"] == 3 and json.loads(q[0]["episode_ids"]) == [10, 11]
        t = await knm_api.title(Req("boss"), kind="show", tmdb_id="42")
        assert t["state"] == "queued" and t["watch_mode"] == "off"
        assert [s["total"] for s in t["seasons"]] == [2, 1]

    run(go)


def test_add_and_remove_a_single_episode(bridge):
    async def go():
        req = {"kind": "show", "title_id": 5, "library_id": "3", "episode_ids": [11], "seasons": [2],
               "add_new_episodes": False}
        assert (await knm_api.add(Req("boss", req)))["status"] == "queued"
        q = await rows("SELECT episode_ids FROM series_activation_queue")
        assert json.loads(q[0]["episode_ids"]) == [11]
        t = await knm_api.title(Req("boss"), kind="show", tmdb_id="42")
        states = {e["id"]: e["state"] for s in t["seasons"] for e in s["episodes"]}
        assert states == {10: "none", 11: "queued", 12: "none"}
        await knm_api.remove(Req("boss", {"kind": "show", "title_id": 5, "episode_ids": [11]}))
        assert await rows("SELECT * FROM series_activation_queue") == []
        assert bridge == []
        assert await rows("SELECT * FROM series_watch_prefs WHERE mode = 'off'")  # from the add, not the removal
        assert status(await knm_api.add(Req("boss", {**req, "episode_ids": []}))) == 400

    run(go)


def test_remove_show_season_keeps_the_rest_waiting(bridge):
    async def go():
        db = await database.get_db()
        await db.execute("UPDATE episodes SET activated = 1 WHERE id = 12")
        await db.commit()
        await activation_queue.queue_shows([{"series_id": 5, "category_id": 3, "episode_ids": [10, 11]}])
        r = await knm_api.remove(Req("boss", {"kind": "show", "title_id": 5, "seasons": [2]}))
        assert r["status"] == "removed" and bridge == [("episode", [12])]
        assert json.loads((await rows("SELECT episode_ids FROM series_activation_queue"))[0]["episode_ids"]) == [10, 11]
        await knm_api.remove(Req("boss", {"kind": "show", "title_id": 5}))
        assert await rows("SELECT * FROM series_activation_queue") == []

    run(go)
