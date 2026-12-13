"""KNM Media (TV app) access to the bridge: /api/knm/.

Off unless "Allow KNM Media" is on. The web login does not apply here; every request carries the
person's own Dispatcharr API key, which Dispatcharr is asked about. Adding and removing go through
the same code as the web UI. Contract: docs/superpowers/specs/2026-12-13-knm-media-api-design.md
"""
import asyncio
import hashlib
import json
import logging
import time

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

import activation_queue
import api
import config
from database import get_db
from generator import parse_title
from plex_presence import normalize_title

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/knm")

APP = "vod-plex-bridge"
ADMIN_LEVEL = 10
CACHE_SECS = 60
_users: dict[str, tuple[float, dict]] = {}  # hashed key -> (expires, user)
NOT_DEAD = {"movie": "dead = 0 AND stream_dead = 0", "show": "1 = 1"}


class Refused(Exception):
    def __init__(self, status: int, message: str, **extra):
        self.response = JSONResponse(status_code=status, content={"app": APP, "error": message, **extra})


def _allowed() -> bool:
    return str(config.KNM_ALLOW).strip().lower() in ("1", "true", "yes")


async def _dispatcharr_urls() -> list[tuple[str, bool]]:
    """(url, is_primary): the primary instance first, then any other saved ones."""
    db = await get_db()
    primary = (config.DISPATCHARR_URL or "").rstrip("/")
    urls = [(primary, True)] if primary else []
    rows = await (await db.execute("SELECT url FROM dispatcharr_instances ORDER BY is_primary DESC, id")).fetchall()
    for r in rows:
        url = (r["url"] or "").rstrip("/")
        if url and url not in [u for u, _ in urls]:
            urls.append((url, False))
    return urls


async def _ask_dispatcharr(url: str, key: str) -> dict | None:
    """Who this key belongs to, or None when this Dispatcharr does not accept it."""
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(f"{url}/api/accounts/users/me/", headers={"X-API-Key": key})
    if resp.status_code != 200:
        return None
    data = resp.json()
    return data if isinstance(data, dict) and data.get("username") else None


async def _identify(key: str) -> dict:
    digest = hashlib.sha256(key.encode()).hexdigest()
    hit = _users.get(digest)
    if hit and hit[0] > time.time():
        return hit[1]
    unreachable = False
    for url, primary in await _dispatcharr_urls():
        try:
            data = await _ask_dispatcharr(url, key)
        except (httpx.HTTPError, ValueError):
            unreachable = True
            continue
        if data:
            user = {"username": data["username"], "admin": int(data.get("user_level") or 0) >= ADMIN_LEVEL,
                    "primary": primary}
            _users[digest] = (time.time() + CACHE_SECS, user)
            return user
    if unreachable:
        raise Refused(502, "The bridge could not reach Dispatcharr to check the sign-in")
    await asyncio.sleep(1)  # slows key guessing
    raise Refused(401, "No Dispatcharr listed in the bridge accepted that sign-in. Add the one the TV signs "
                       "into under Settings > Dispatcharr")


async def _user(request: Request, require_allowed: bool = True) -> dict:
    if not _allowed():
        raise Refused(403, "Allow KNM Media is off in the bridge's Settings", enabled=False)
    key = (request.headers.get("x-dispatcharr-key") or "").strip()
    if not key:
        raise Refused(401, "No Dispatcharr sign-in was sent")
    user = await _identify(key)
    listed = {u.strip().lower() for u in str(config.KNM_USERS or "").split(",") if u.strip()}
    user = {**user, "allowed": user["admin"] or user["username"].lower() in listed}
    if require_allowed and not user["allowed"]:
        raise Refused(403, "This Dispatcharr user is not allowed to use the bridge", enabled=True)
    return user


def _int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _kind(value) -> str:
    if value not in ("movie", "show"):
        raise Refused(400, "kind must be movie or show")
    return value


async def _body(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        raise Refused(400, "The request body must be JSON")
    if not isinstance(body, dict):
        raise Refused(400, "The request body must be a JSON object")
    return body


# ---- lookup ----

def _same_title(row, tmdb_id, title: str, year) -> bool:
    if tmdb_id not in (None, "", 0, "0") and row["tmdb_id"]:
        return str(row["tmdb_id"]) == str(tmdb_id)
    if not title:
        return True
    if _int(year) and row["year"] and abs(_int(year) - row["year"]) > 1:
        return False
    return normalize_title(parse_title(row["name"], row["year"])["title"]) == normalize_title(title)


async def _find(kind: str, user: dict, item_id=None, tmdb_id=None, title: str = "", year=None) -> list[dict]:
    """Catalog rows that are this title (there can be several copies of one film)."""
    db = await get_db()
    table = "movies" if kind == "movie" else "series"
    base = f"SELECT * FROM {table} WHERE {NOT_DEAD[kind]} AND "
    rows = []
    # The app's id only means the same title on the instance the catalog came from, and the app may
    # have read it from another provider list: it must agree with the name or the TMDB id sent.
    if _int(item_id) is not None and user["primary"]:
        found = await (await db.execute(base + "id = ?", (_int(item_id),))).fetchall()
        rows = [r for r in found if _same_title(r, tmdb_id, title, year)]
        if rows:
            tmdb_id = rows[0]["tmdb_id"] or tmdb_id
    if tmdb_id not in (None, "", 0, "0"):
        same = await (await db.execute(base + "tmdb_id = ?", (str(tmdb_id),))).fetchall()
        rows = list(rows) + [r for r in same if r["id"] not in {x["id"] for x in rows}]
    if not rows and title and _int(year):
        want = normalize_title(title)
        near = await (await db.execute(base + "year = ?", (_int(year),))).fetchall()
        rows = [r for r in near if normalize_title(parse_title(r["name"], r["year"])["title"]) == want]
    return [dict(r) for r in rows]


async def _movie_library(category_id) -> dict:
    if category_id is None:
        return {"id": "default", "name": "Default library"}
    db = await get_db()
    row = await (await db.execute("SELECT name FROM user_movie_categories WHERE id = ?", (category_id,))).fetchone()
    return {"id": str(category_id), "name": row["name"] if row else "Default library"}


async def _show_library(category_id) -> dict | None:
    if not category_id:
        return None
    db = await get_db()
    row = await (await db.execute("SELECT name FROM series_categories WHERE id = ?", (category_id,))).fetchone()
    return {"id": str(category_id), "name": row["name"]} if row else None


async def _queued_movie(ids: list[int]):
    db = await get_db()
    marks = ",".join("?" for _ in ids)
    return await (await db.execute(f"SELECT * FROM activation_queue WHERE movie_id IN ({marks})", ids)).fetchone()


def _answer(found: bool, **over) -> dict:
    out = {"found": found, "title_id": None, "name": "", "year": None, "state": "none", "library": None,
           "locked_library": False, "seasons": [], "watch_mode": None}
    out.update(over)
    return out


async def _movie_title(rows: list[dict]) -> dict:
    ids = [r["id"] for r in rows]
    active = next((r for r in rows if r["activated"]), None)
    queued = None if active else await _queued_movie(ids)
    row = active or next((r for r in rows if queued and r["id"] == queued["movie_id"]), rows[0])
    state, library = "none", None
    if active:
        state, library = "active", await _movie_library(active["category_id"])
    elif queued:
        state = "queued"
        if queued["category"] not in (None, "auto"):
            library = await _movie_library(_int(queued["category"]))
    elif any(r["in_plex"] for r in rows):
        state = "in_plex"
    return _answer(True, title_id=row["id"], name=row["name"], year=row["year"], state=state, library=library)


async def _queued_episodes(series_id: int) -> set[int]:
    db = await get_db()
    row = await (await db.execute(
        "SELECT episode_ids FROM series_activation_queue WHERE series_id = ?", (series_id,))).fetchone()
    return set(json.loads(row["episode_ids"] or "[]")) if row else set()


def _numbers(body: dict, name: str) -> set[int] | None:
    """An optional list of numbers from the request; None when it was not sent."""
    values = body.get(name)
    if values is None:
        return None
    if not isinstance(values, list) or not values:
        raise Refused(400, f"{name} must be a list of numbers")
    return {_int(v) for v in values}


async def _show_title(rows: list[dict]) -> dict:
    db = await get_db()
    row = rows[0]
    for r in rows:  # prefer the copy that already has episodes in Plex through the bridge
        if await (await db.execute("SELECT 1 FROM episodes WHERE series_id = ? AND activated = 1 LIMIT 1",
                                   (r["id"],))).fetchone():
            row = r
            break
    info = await activation_queue.series_activation_info(row["id"])
    if isinstance(info, JSONResponse):
        raise Refused(404, "That show is not in the bridge")
    if info["error"] and not info["episodes_total"]:
        raise Refused(502, f"The bridge could not load the episode list: {info['error']}")
    have = await (await db.execute(
        "SELECT id FROM episodes WHERE series_id = ? AND in_plex IS NOT NULL", (row["id"],))).fetchall()
    have = {r["id"] for r in have}
    waiting = await _queued_episodes(row["id"])
    seasons = [{"season": s["season_number"], "total": len(s["episodes"]),
                "active": sum(1 for e in s["episodes"] if e["activated"]),
                "in_plex": sum(1 for e in s["episodes"] if not e["activated"] and e["id"] in have),
                "episodes": [{"id": e["id"], "episode": e["episode_number"], "name": e["name"],
                              "state": "active" if e["activated"] else "in_plex" if e["id"] in have
                              else "queued" if e["id"] in waiting else "none"}
                             for e in s["episodes"]]}
               for s in info["seasons"]]
    total = info["episodes_total"]
    if info["active_total"]:
        state = "active"
    elif info["queued"]:
        state = "queued"
    elif total and sum(s["in_plex"] for s in seasons) == total:
        state = "in_plex"
    else:
        state = "none"
    mode = await (await db.execute("SELECT mode FROM series_watch_prefs WHERE series_id = ?", (row["id"],))).fetchone()
    return _answer(True, title_id=row["id"], name=row["name"], year=row["year"], state=state,
                   library=await _show_library(info["category_id"]), locked_library=info["locked"],
                   seasons=seasons, watch_mode=mode["mode"] if mode else "auto")


# ---- add / remove ----

async def _add_movie(body: dict) -> dict:
    db = await get_db()
    movie_id = _int(body.get("title_id"))
    movie = await (await db.execute(f"SELECT * FROM movies WHERE id = ? AND {NOT_DEAD['movie']}", (movie_id,))).fetchone()
    if not movie:
        raise Refused(404, "That movie is not in the bridge")
    library = str(body.get("library_id") or "")
    if not library:
        raise Refused(400, "Pick a library")
    if library not in ("auto", "default"):
        row = await (await db.execute("SELECT id FROM user_movie_categories WHERE id = ?", (_int(library),))).fetchone()
        if not row:
            raise Refused(400, "That library no longer exists")
    if movie["activated"] or await _queued_movie([movie_id]):
        return {"status": "already"}
    if movie["in_plex"]:
        raise Refused(400, "Plex already has this movie, so adding it would list it twice")
    result = await api.activate_movie_ids({"movie_ids": [movie_id], "category": library})
    if isinstance(result, JSONResponse):
        raise Refused(result.status_code, json.loads(result.body).get("error", "The bridge could not add it"))
    return {"status": "queued" if result.get("queued") else "already"}


async def _add_show(body: dict) -> dict:
    db = await get_db()
    series_id = _int(body.get("title_id"))
    if not await (await db.execute("SELECT 1 FROM series WHERE id = ?", (series_id,))).fetchone():
        raise Refused(404, "That show is not in the bridge")
    info = await activation_queue.series_activation_info(series_id)
    picked = _numbers(body, "episode_ids")
    seasons = None if picked is not None else _numbers(body, "seasons")
    have = await (await db.execute(
        "SELECT id FROM episodes WHERE series_id = ? AND in_plex IS NOT NULL", (series_id,))).fetchall()
    have = {r["id"] for r in have}
    wanted = [e["id"] for s in info["seasons"] if seasons is None or s["season_number"] in seasons
              for e in s["episodes"] if not e["activated"] and e["id"] not in have
              and (picked is None or e["id"] in picked)]
    category = info["category_id"] if info["locked"] else _int(body.get("library_id"))
    queued = 0
    if wanted:
        if category is None:
            raise Refused(400, "Pick a library")
        result = await activation_queue.queue_shows(
            [{"series_id": series_id, "category_id": category, "episode_ids": wanted}])
        if isinstance(result, JSONResponse):
            raise Refused(result.status_code, json.loads(result.body).get("error", "The bridge could not add it"))
        queued = result["queued_episodes"]
    follow = body.get("add_new_episodes")
    if isinstance(follow, bool):
        await db.execute(
            "INSERT INTO series_watch_prefs (series_id, mode) VALUES (?, ?) "
            "ON CONFLICT(series_id) DO UPDATE SET mode = excluded.mode", (series_id, "auto" if follow else "off"))
        await db.commit()
    return {"status": "queued" if queued else "already"}


async def _remove_movie(title_id: int) -> dict:
    db = await get_db()
    movie = await (await db.execute("SELECT * FROM movies WHERE id = ?", (title_id,))).fetchone()
    if not movie:
        raise Refused(404, "That movie is not in the bridge")
    ids = [title_id]
    if movie["tmdb_id"]:
        same = await (await db.execute("SELECT id FROM movies WHERE tmdb_id = ?", (movie["tmdb_id"],))).fetchall()
        ids = sorted({title_id, *(r["id"] for r in same)})
    marks = ",".join("?" for _ in ids)
    if await (await db.execute(
            f"SELECT 1 FROM activation_queue WHERE status = 'running' AND movie_id IN ({marks})", ids)).fetchone():
        raise Refused(400, "It is being added right now, try again in a minute")
    await db.execute(f"DELETE FROM activation_queue WHERE movie_id IN ({marks})", ids)
    await db.commit()
    active = await (await db.execute(f"SELECT id FROM movies WHERE activated = 1 AND id IN ({marks})", ids)).fetchall()
    if active:
        await api.deactivate_movie_ids([r["id"] for r in active])
    return {"status": "removed"}


async def _remove_show(title_id: int, body: dict) -> dict:
    db = await get_db()
    if not await (await db.execute("SELECT 1 FROM series WHERE id = ?", (title_id,))).fetchone():
        raise Refused(404, "That show is not in the bridge")
    picked = _numbers(body, "episode_ids")
    seasons = None if picked is not None else _numbers(body, "seasons")
    whole = picked is None and seasons is None
    episodes = await (await db.execute(
        "SELECT id, season_number, activated FROM episodes WHERE series_id = ?", (title_id,))).fetchall()
    chosen = {e["id"] for e in episodes if (seasons is None or (e["season_number"] or 0) in seasons)
              and (picked is None or e["id"] in picked)}
    queue = await (await db.execute(
        "SELECT * FROM series_activation_queue WHERE series_id = ?", (title_id,))).fetchone()
    if queue:
        if queue["status"] == "running":
            raise Refused(400, "It is being added right now, try again in a minute")
        left = [i for i in json.loads(queue["episode_ids"] or "[]") if not whole and i not in chosen]
        if left:
            await db.execute("UPDATE series_activation_queue SET episode_ids = ? WHERE series_id = ?",
                             (json.dumps(left), title_id))
        else:
            await db.execute("DELETE FROM series_activation_queue WHERE series_id = ?", (title_id,))
    if whole:  # taking the whole show out also stops new episodes being added
        await db.execute(
            "INSERT INTO series_watch_prefs (series_id, mode) VALUES (?, 'off') "
            "ON CONFLICT(series_id) DO UPDATE SET mode = 'off'", (title_id,))
    await db.commit()
    active = [e["id"] for e in episodes if e["activated"] and e["id"] in chosen]
    if active:
        await api.deactivate_episode_ids(active)
    return {"status": "removed"}


async def _items() -> dict:
    db = await get_db()
    waiting, active = [], []
    for r in await (await db.execute(
            "SELECT m.id, m.name, m.year, m.poster_url, q.category, q.note FROM activation_queue q "
            "JOIN movies m ON m.id = q.movie_id ORDER BY q.queued_at")).fetchall():
        picked = _int(r["category"])
        library = (await _movie_library(picked))["name"] if picked is not None else (
            "Default library" if r["category"] == "default" else "Auto category")
        waiting.append({"kind": "movie", "title_id": r["id"], "name": r["name"], "year": r["year"],
                        "poster": r["poster_url"] or "", "library": library, "note": r["note"] or ""})
    for r in await (await db.execute(
            "SELECT s.id, s.name, s.year, s.poster_url, c.name AS library FROM series_activation_queue q "
            "JOIN series s ON s.id = q.series_id LEFT JOIN series_categories c ON c.id = q.category_id "
            "ORDER BY q.queued_at")).fetchall():
        waiting.append({"kind": "show", "title_id": r["id"], "name": r["name"], "year": r["year"],
                        "poster": r["poster_url"] or "", "library": r["library"] or "", "note": ""})
    for r in await (await db.execute(
            "SELECT m.id, m.name, m.year, m.poster_url, c.name AS library FROM movies m "
            "LEFT JOIN user_movie_categories c ON c.id = m.category_id WHERE m.activated = 1 "
            "ORDER BY m.name COLLATE NOCASE")).fetchall():
        active.append({"kind": "movie", "title_id": r["id"], "name": r["name"], "year": r["year"],
                       "poster": r["poster_url"] or "", "library": r["library"] or "Default library"})
    for r in await (await db.execute(
            "SELECT s.id, s.name, s.year, s.poster_url, c.name AS library, COUNT(e.id) AS episodes FROM series s "
            "JOIN episodes e ON e.series_id = s.id AND e.activated = 1 "
            "LEFT JOIN series_categories c ON c.id = s.category_id GROUP BY s.id "
            "ORDER BY s.name COLLATE NOCASE")).fetchall():
        active.append({"kind": "show", "title_id": r["id"], "name": r["name"], "year": r["year"],
                       "poster": r["poster_url"] or "", "library": r["library"] or "", "episodes": r["episodes"]})
    return {"waiting": waiting, "active": active}


# ---- routes ----

@router.get("/me")
async def me(request: Request):
    try:
        user = await _user(request, require_allowed=False)
    except Refused as e:
        return e.response
    return {"app": APP, "enabled": True, "allowed": user["allowed"], "admin": user["admin"],
            "username": user["username"]}


@router.get("/libraries")
async def libraries(request: Request, kind: str = ""):
    try:
        await _user(request)
        _kind(kind)
    except Refused as e:
        return e.response
    db = await get_db()
    table = "user_movie_categories" if kind == "movie" else "series_categories"
    rows = await (await db.execute(f"SELECT id, name FROM {table} ORDER BY name")).fetchall()
    fixed = [{"id": "auto", "name": "Auto category"}, {"id": "default", "name": "Default library"}]
    return {"libraries": (fixed if kind == "movie" else []) + [{"id": str(r["id"]), "name": r["name"]} for r in rows]}


@router.get("/title")
async def title(request: Request, kind: str = "", title: str = "", year: str = "", tmdb_id: str = "",
                id: str = ""):
    try:
        user = await _user(request)
        _kind(kind)
        if not (id or tmdb_id or title):
            raise Refused(400, "Send id, tmdb_id or title")
        rows = await _find(kind, user, item_id=id, tmdb_id=tmdb_id, title=title, year=year)
        if not rows:
            return _answer(False)
        return await (_movie_title(rows) if kind == "movie" else _show_title(rows))
    except Refused as e:
        return e.response


@router.post("/add")
async def add(request: Request):
    try:
        user = await _user(request)
        body = await _body(request)
        kind = _kind(body.get("kind"))
        result = await (_add_movie(body) if kind == "movie" else _add_show(body))
        logger.info("KNM Media: %s added %s %s (%s)", user["username"], kind, body.get("title_id"), result["status"])
        return result
    except Refused as e:
        return e.response


@router.post("/remove")
async def remove(request: Request):
    try:
        user = await _user(request)
        if not user["admin"]:
            raise Refused(403, "Only a Dispatcharr admin can remove titles", enabled=True)
        body = await _body(request)
        kind = _kind(body.get("kind"))
        title_id = _int(body.get("title_id"))
        if title_id is None:
            raise Refused(400, "title_id is required")
        result = await (_remove_movie(title_id) if kind == "movie"
                        else _remove_show(title_id, body))
        logger.info("KNM Media: %s removed %s %s", user["username"], kind, title_id)
        return result
    except Refused as e:
        return e.response


@router.get("/items")
async def items(request: Request):
    try:
        await _user(request)
    except Refused as e:
        return e.response
    return await _items()
