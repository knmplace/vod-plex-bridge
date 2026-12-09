"""Settings > Plex > Test: a library id that exists but is the wrong kind of library is flagged (VPB-8)."""
import asyncio

from test_enrichment import fresh_db  # noqa: F401
import connection  # noqa: E402
import database  # noqa: E402

LIBRARIES = [
    {"key": "1", "title": "Movies", "type": "movie"},
    {"key": "6", "title": "VOD-Movies", "type": "movie"},
    {"key": "7", "title": "VOD-TV-Series", "type": "show"},
]


class _Resp:
    status_code = 200

    def json(self):
        return {"MediaContainer": {"Directory": LIBRARIES}}


class _Client:
    async def get(self, *a, **kw):
        return _Resp()


def _values(movie_id, series_id=""):
    return {"PLEX_URL": "http://plex:32400", "PLEX_TOKEN": "t",
            "PLEX_LIBRARY_ID": movie_id, "PLEX_SERIES_LIBRARY_ID": series_id}


def _run(values):
    async def go():
        await database.init_db()
        return await connection._test_plex(_Client(), values)
    return asyncio.run(go())


def test_movie_library_id_pointing_at_a_tv_library_is_flagged(fresh_db):
    r = _run(_values("7"))
    assert r["ok"] is False
    assert "movie library 7" in r["message"] and "TV library" in r["message"]


def test_fallback_series_id_pointing_at_a_movie_library_is_flagged(fresh_db):
    r = _run(_values("6", "6"))
    assert r["ok"] is False
    assert "fallback series library 6" in r["message"] and "movie library" in r["message"]


def test_correct_ids_pass(fresh_db):
    r = _run(_values("6", "7"))
    assert r["ok"] is True and "Not found" not in r["message"] and "wrong" not in r["message"].lower()
