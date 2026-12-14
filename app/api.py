import asyncio
import json
import logging
import os
import re
import shutil
import time
import httpx
import tmdb_local
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from config import DISPATCHARR_URL, DISPATCHARR_API_KEY, STRM_OUTPUT_DIR, PLEX_URL, PLEX_TOKEN, PLEX_LIBRARY_ID, STRM_SERIES_OUTPUT_DIR, PLEX_SERIES_LIBRARY_ID, PLEX_SERIES_MOUNT_ROOT, PLEX_MOVIE_CATEGORY_MOUNT_ROOT
import media_servers
import plex_libraries
import plex_presence
import plex_mounts
import tickets
from database import get_db
from scraper import scrape_catalog, fetch_movies, enrich_from_tmdb, request_cancel, is_cancelled, search_tmdb_for_missing, _upsert_movie, upsert_changed_movies, reset_cancel, NOT_ADULT
from generator import generate_strm_files, sanitize_filename, write_strm_for_movie, parse_title, get_folder_name
import dump_sync
import removals
import last_change
import enrich_worker
import setup_scripts
from stream_mapper import apply_stream_mapping_to_db, load_stream_mapping, pick_stream_for_account
from proxy import probe_file_size, get_proxy_log, get_all_pipes, _log_event, archive_proxy_log, cleanup_old_archives, list_log_archives, get_log_archive, delete_log_archive
from health import run_health_checks, get_health_status, get_health_log, health_check_scheduler
from series_scraper import scrape_series_catalog, fetch_series_episodes, enrich_series_from_tmdb
from series_generator import write_tvshow_and_season_dirs, write_episode_nfo_batch
from redirect import _pick_episode_relation_with_capacity

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api")
_refresh_running = False


async def _probe_stream_status(url: str, headers: dict) -> httpx.Response:
    """Probe a stream URL, following only the first 301 if it stays on Dispatcharr's domain."""
    disp_host = urlparse(DISPATCHARR_URL).netloc.split(":")[0]
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(connect=10, read=15, write=10, pool=10),
        follow_redirects=False,
    ) as client:
        resp = await client.get(url, headers=headers)
        if resp.status_code in (301, 302):
            location = resp.headers.get("location", "")
            if location.startswith("/"):
                base = urlparse(DISPATCHARR_URL)
                location = f"{base.scheme}://{base.netloc}{location}"
            redirect_host = urlparse(location).netloc.split(":")[0]
            if redirect_host != disp_host:
                logger.warning("Probe blocked redirect to external host %s (expected %s)", redirect_host, disp_host)
                return resp
            resp = await client.get(location, headers=headers)
        return resp

MAINTENANCE_INTERVAL_HOURS = 24


@router.get("/status")
async def get_status():
    db = await get_db()
    try:
        row = await db.execute("SELECT * FROM sync_state WHERE id = 1")
        state = await row.fetchone()
        d = dict(state)
        return d
    finally:
        pass


@router.get("/vpn-ip")
async def get_vpn_ip():
    try:
        headers = {}
        if DISPATCHARR_API_KEY:
            headers["X-API-Key"] = DISPATCHARR_API_KEY
        async with httpx.AsyncClient(timeout=5) as client:
            r = await client.get(f"{DISPATCHARR_URL}/api/core/settings/env/", headers=headers)
            data = r.json()
            return {"ip": data.get("public_ip", ""), "country": data.get("country_name", ""), "city": data.get("city", "")}
    except Exception:
        return {"ip": "", "country": "", "city": ""}


@router.get("/providers")
async def list_providers(browse: bool = False):
    db = await get_db()
    try:
        if browse:
            rows = await db.execute(
                "SELECT DISTINCT a.id, a.name FROM m3u_accounts a "
                "JOIN movies m ON m.account_id = a.id WHERE m.name != '' ORDER BY a.name"
            )
        else:
            rows = await db.execute("SELECT id, name FROM m3u_accounts ORDER BY name")
        accounts = [dict(r) for r in await rows.fetchall()]

        sel_rows = await db.execute("SELECT account_id FROM selected_accounts WHERE enabled = 1")
        selected = {r["account_id"] for r in await sel_rows.fetchall()}

        for a in accounts:
            a["selected"] = a["id"] in selected

        return accounts
    finally:
        pass


@router.post("/providers/select")
async def select_provider(request: Request):
    data = await request.json()
    account_id = data.get("account_id")
    if not account_id:
        return JSONResponse(status_code=400, content={"error": "account_id required"})
    db = await get_db()
    try:
        await db.execute(
            "INSERT OR REPLACE INTO selected_accounts (account_id, enabled) VALUES (?, 1)",
            (account_id,),
        )
        await db.commit()
        return {"status": "ok"}
    finally:
        pass


@router.post("/providers/deselect")
async def deselect_provider(request: Request):
    data = await request.json()
    account_id = data.get("account_id")
    if not account_id:
        return JSONResponse(status_code=400, content={"error": "account_id required"})
    db = await get_db()
    try:
        await db.execute("DELETE FROM selected_accounts WHERE account_id = ?", (account_id,))
        await db.commit()
        return {"status": "ok"}
    finally:
        pass


@router.get("/categories")
async def list_categories(request: Request, browse: bool = False):
    import json as _json
    account_ids = [int(x) for x in request.query_params.getlist("account_id") if x.isdigit()]
    db = await get_db()
    try:
        if browse:
            rows = await db.execute(
                "SELECT c.id, c.name, c.category_type, COALESCE(c.hidden, 0) as hidden, "
                "COUNT(mc.movie_id) as movie_count "
                "FROM vod_categories c "
                "JOIN movie_categories mc ON c.id = mc.category_id "
                "JOIN movies m ON mc.movie_id = m.id AND m.name != '' "
                "WHERE COALESCE(c.hidden, 0) = 0 "
                "GROUP BY c.id ORDER BY c.name"
            )
            cats = [dict(r) for r in await rows.fetchall()]
        elif account_ids:
            acct_set = set(account_ids)
            placeholders = ",".join("?" for _ in account_ids)
            rows = await db.execute(
                "SELECT DISTINCT c.id, c.name, c.category_type, c.movie_count, COALESCE(c.hidden, 0) as hidden "
                "FROM vod_categories c "
                "JOIN vod_category_accounts ca ON c.id = ca.category_id "
                f"WHERE ca.account_id IN ({placeholders}) ORDER BY c.name",
                account_ids,
            )
            cats = [dict(r) for r in await rows.fetchall()]

            provider_movie_ids = None
            all_acct_rows = await db.execute("SELECT id FROM m3u_accounts")
            all_acct_ids = {r["id"] for r in await all_acct_rows.fetchall()}
            if acct_set < all_acct_ids and os.path.exists(STREAM_MAPPING_FILE):
                with open(STREAM_MAPPING_FILE) as f:
                    stream_map = _json.load(f)
                provider_movie_ids = set()
                for mid_str, info in stream_map.items():
                    entries = info if isinstance(info, list) else [info]
                    if any(e.get("account_id") in acct_set for e in entries):
                        provider_movie_ids.add(int(mid_str))

            if provider_movie_ids is not None and os.path.exists(CATEGORY_MAPPING_FILE):
                with open(CATEGORY_MAPPING_FILE) as f:
                    dump_cats = _json.load(f)
                cat_movie_map = {dc["id"]: set(dc.get("movie_ids", [])) for dc in dump_cats}
                for c in cats:
                    cat_movies = cat_movie_map.get(c["id"], set())
                    c["movie_count"] = len(cat_movies & provider_movie_ids)
        else:
            rows = await db.execute(
                "SELECT id, name, category_type, movie_count, COALESCE(hidden, 0) as hidden FROM vod_categories ORDER BY name"
            )
            cats = [dict(r) for r in await rows.fetchall()]

        sel_rows = await db.execute("SELECT category_id FROM selected_categories WHERE enabled = 1")
        selected = {r["category_id"] for r in await sel_rows.fetchall()}

        for c in cats:
            c["selected"] = c["id"] in selected

        return cats
    finally:
        pass


@router.post("/categories/select")
async def select_category(request: Request):
    data = await request.json()
    category_id = data.get("category_id")
    if not category_id:
        return JSONResponse(status_code=400, content={"error": "category_id required"})

    db = await get_db()
    try:
        await db.execute(
            "INSERT OR REPLACE INTO selected_categories (category_id, enabled) VALUES (?, 1)",
            (category_id,),
        )
        await db.commit()
        return {"status": "ok"}
    finally:
        pass


@router.post("/categories/deselect")
async def deselect_category(request: Request):
    data = await request.json()
    category_id = data.get("category_id")
    if not category_id:
        return JSONResponse(status_code=400, content={"error": "category_id required"})

    db = await get_db()
    try:
        await db.execute("DELETE FROM selected_categories WHERE category_id = ?", (category_id,))
        await db.commit()
        return {"status": "ok"}
    finally:
        pass


@router.post("/categories/hide")
async def hide_category(request: Request):
    data = await request.json()
    category_id = data.get("category_id")
    hidden = data.get("hidden", 1)
    if not category_id:
        return JSONResponse(status_code=400, content={"error": "category_id required"})

    db = await get_db()
    try:
        await db.execute("UPDATE vod_categories SET hidden = ? WHERE id = ?", (hidden, category_id))
        await db.commit()
        return {"status": "ok", "hidden": hidden}
    finally:
        pass


@router.post("/categories/remove")
async def remove_categories(request: Request):
    data = await request.json()
    category_ids = data.get("category_ids", [])
    if not category_ids:
        return JSONResponse(status_code=400, content={"error": "category_ids required"})

    db = await get_db()
    placeholders = ",".join("?" for _ in category_ids)

    rows = await db.execute(
        f"""SELECT DISTINCT mc.movie_id FROM movie_categories mc
            WHERE mc.category_id IN ({placeholders})
            AND NOT EXISTS (
                SELECT 1 FROM movie_categories mc2
                WHERE mc2.movie_id = mc.movie_id
                AND mc2.category_id NOT IN ({placeholders})
            )""",
        category_ids + category_ids,
    )
    exclusive_ids = [r["movie_id"] for r in await rows.fetchall()]

    shared_rows = await db.execute(
        f"""SELECT DISTINCT mc.movie_id FROM movie_categories mc
            WHERE mc.category_id IN ({placeholders})
            AND EXISTS (
                SELECT 1 FROM movie_categories mc2
                WHERE mc2.movie_id = mc.movie_id
                AND mc2.category_id NOT IN ({placeholders})
            )""",
        category_ids + category_ids,
    )
    shared_ids = [r["movie_id"] for r in await shared_rows.fetchall()]

    strm_removed = 0
    plex_removed = 0
    deactivated = 0

    if exclusive_ids:
        ep = ",".join("?" for _ in exclusive_ids)
        act_rows = await db.execute(
            f"SELECT id, name, year, strm_folder FROM movies WHERE id IN ({ep}) AND activated = 1",
            exclusive_ids,
        )
        activated_movies = await act_rows.fetchall()
        if activated_movies:
            act_ids = [m["id"] for m in activated_movies]
            deactivated = len(act_ids)
            plex_removed = await _plex_remove_movies(act_ids)
            strm_removed = _remove_strm_folders(activated_movies)

        await db.execute(f"DELETE FROM movie_categories WHERE movie_id IN ({ep})", exclusive_ids)
        await db.execute(f"DELETE FROM movies WHERE id IN ({ep})", exclusive_ids)

    if shared_ids:
        for cid in category_ids:
            sp = ",".join("?" for _ in shared_ids)
            await db.execute(
                f"DELETE FROM movie_categories WHERE category_id = ? AND movie_id IN ({sp})",
                [cid] + shared_ids,
            )

    await db.execute(f"DELETE FROM movie_categories WHERE category_id IN ({placeholders})", category_ids)
    await db.execute(f"DELETE FROM selected_categories WHERE category_id IN ({placeholders})", category_ids)
    await db.execute(f"DELETE FROM vod_categories WHERE id IN ({placeholders})", category_ids)

    total_row = await db.execute("SELECT COUNT(*) as cnt FROM movies")
    total = (await total_row.fetchone())["cnt"]
    act_row = await db.execute("SELECT COUNT(*) as cnt FROM movies WHERE activated = 1")
    act_total = (await act_row.fetchone())["cnt"]
    strm_count = _count_strm_folders()
    await db.execute(
        "UPDATE sync_state SET total_movies = ?, active_strm_count = ? WHERE id = 1",
        (total, strm_count),
    )
    await db.commit()

    return {
        "status": "ok",
        "categories_removed": len(category_ids),
        "movies_deleted": len(exclusive_ids),
        "movies_unlinked": len(shared_ids),
        "deactivated": deactivated,
        "strm_removed": strm_removed,
        "plex_removed": plex_removed,
        "total_movies": total,
        "total_activated": act_total,
    }




@router.post("/categories/load")
async def load_categories():
    asyncio.create_task(_load_categories_with_dump())
    return {"status": "started", "message": "Regenerating dumps and loading categories..."}


CATEGORY_MAPPING_FILE = os.environ.get("CATEGORY_MAPPING_FILE", "/data/category_mapping.json")
STREAM_MAPPING_FILE = os.environ.get("STREAM_MAPPING_FILE", "/data/stream_mapping.json")
SERIES_CATEGORY_MAPPING_FILE = os.environ.get("SERIES_CATEGORY_MAPPING_FILE", "/data/series_category_mapping.json")


async def _trigger_dump_regen():
    """A fresh snapshot, whether or not anything changed."""
    return await dump_sync.request_dump(force=True) != "timeout"


async def _load_categories_with_dump():
    db = await get_db()
    try:
        await db.execute(
            "UPDATE sync_state SET status = 'loading', message = 'Regenerating category/stream dumps...' WHERE id = 1"
        )
        await db.commit()
    finally:
        pass

    await _trigger_dump_regen()
    await _load_categories()


async def _sync_rows(db, table: str, columns: tuple, wanted: set):
    """Make `table` hold exactly `wanted`, touching only the rows that differ."""
    cols = ", ".join(columns)
    rows = await db.execute(f"SELECT {cols} FROM {table}")
    have = {tuple(r) for r in await rows.fetchall()}
    where = " AND ".join(f"{c} IS ?" for c in columns)
    await db.executemany(f"DELETE FROM {table} WHERE {where}", list(have - wanted))
    await db.executemany(f"INSERT OR REPLACE INTO {table} ({cols}) VALUES ({', '.join('?' * len(columns))})",
                         list(wanted - have))


async def _load_categories():
    import json as _json

    db = await get_db()
    try:
        await db.execute(
            "UPDATE sync_state SET status = 'loading', message = 'Fetching categories from Dispatcharr...' WHERE id = 1"
        )
        await db.commit()

        req_headers = {}
        if DISPATCHARR_API_KEY:
            req_headers["X-API-Key"] = DISPATCHARR_API_KEY

        async with httpx.AsyncClient(timeout=30.0) as client:
            # Fetch categories with account associations from live API
            cat_resp = await client.get(
                f"{DISPATCHARR_URL}/api/vod/categories/?category_type=movie",
                headers=req_headers,
            )
            if cat_resp.status_code != 200:
                raise Exception(f"Categories API returned {cat_resp.status_code}")

            api_categories = cat_resp.json()
            if isinstance(api_categories, dict) and "results" in api_categories:
                api_categories = api_categories["results"]

            # Fetch M3U account names
            acct_resp = await client.get(
                f"{DISPATCHARR_URL}/api/m3u/accounts/",
                headers=req_headers,
            )
            account_name_map = {}
            if acct_resp.status_code == 200:
                acct_data = acct_resp.json()
                acct_list = acct_data.get("results", acct_data) if isinstance(acct_data, dict) else acct_data
                if isinstance(acct_list, list):
                    for a in acct_list:
                        account_name_map[a["id"]] = a["name"]

        # Load movie-category mappings from dump file (if available)
        cat_movie_map = {}
        if os.path.exists(CATEGORY_MAPPING_FILE):
            with open(CATEGORY_MAPPING_FILE) as f:
                dump_cats = _json.load(f)
            for dc in dump_cats:
                cat_movie_map[dc["id"]] = dc.get("movie_ids", [])
            logger.info(f"Loaded movie mappings from {CATEGORY_MAPPING_FILE}: {len(cat_movie_map)} categories")

        categories, movie_pairs, account_pairs = {}, set(), set()
        account_ids = set()
        skipped_disabled = 0
        for cat in api_categories:
            cat_type = cat.get("category_type", "movie")
            if cat_type != "movie":
                continue

            acct_entries = cat.get("m3u_accounts", [])
            enabled_accts = [
                a for a in acct_entries
                if isinstance(a, dict) and a.get("enabled", True)
            ]
            if acct_entries and not enabled_accts:
                skipped_disabled += 1
                continue

            movie_ids = cat_movie_map.get(cat["id"], [])
            categories[cat["id"]] = (cat["id"], cat["name"], "movie", len(movie_ids))
            movie_pairs.update((mid, cat["id"]) for mid in movie_ids)

            for acct in enabled_accts:
                acct_id = acct.get("m3u_account") if isinstance(acct, dict) else acct
                if acct_id:
                    account_ids.add(acct_id)
                    account_pairs.add((cat["id"], acct_id))

        if skipped_disabled:
            logger.info(f"Skipped {skipped_disabled} categories disabled on all accounts")

        accounts = {(i, account_name_map.get(i, f"Account {i}")) for i in account_ids}
        await _sync_rows(db, "vod_categories", ("id", "name", "category_type", "movie_count"),
                         set(categories.values()))
        await _sync_rows(db, "movie_categories", ("movie_id", "category_id"), movie_pairs)
        await _sync_rows(db, "vod_category_accounts", ("category_id", "account_id"), account_pairs)
        await _sync_rows(db, "m3u_accounts", ("id", "name"), accounts)

        await db.commit()

        count_row = await db.execute("SELECT COUNT(*) as cnt FROM vod_categories")
        cat_count = (await count_row.fetchone())["cnt"]
        map_row = await db.execute("SELECT COUNT(*) as cnt FROM movie_categories")
        map_count = (await map_row.fetchone())["cnt"]
        acct_row = await db.execute("SELECT COUNT(*) as cnt FROM m3u_accounts")
        acct_count = (await acct_row.fetchone())["cnt"]

        if not _refresh_running:
            await db.execute(
                "UPDATE sync_state SET status = 'idle', message = ? WHERE id = 1",
                (f"Loaded {cat_count} categories, {map_count} mappings, {acct_count} providers",),
            )
            await db.commit()
        logger.info(f"Loaded {cat_count} categories, {map_count} movie mappings, {acct_count} providers")
        return {"categories": cat_count, "mappings": map_count, "providers": acct_count}
    except Exception as e:
        logger.error(f"Failed to load categories: {e}")
        await db.execute(
            "UPDATE sync_state SET status = 'error', message = ? WHERE id = 1",
            (str(e)[:500],),
        )
        await db.commit()
        raise
    finally:
        pass


async def _load_categories_counted() -> dict:
    return await _load_categories()


@router.get("/genres")
async def list_genres(min_count: int = 5):
    """Distinct individual genres across browsable movies (genre is a comma/slash list)."""
    db = await get_db()
    rows = await db.execute(
        "SELECT genre, COUNT(*) AS cnt FROM movies "
        "WHERE name != '' AND dead = 0 AND stream_dead = 0 AND genre != '' GROUP BY genre"
    )
    counts: dict[str, int] = {}
    for r in await rows.fetchall():
        for g in re.split(r"[,/|]", r["genre"]):
            g = g.strip()
            if g:
                counts[g] = counts.get(g, 0) + r["cnt"]
    genres = sorted(
        ({"genre": g, "cnt": c} for g, c in counts.items() if c >= min_count),
        key=lambda x: x["genre"].lower(),
    )
    return {"genres": genres}


_ADULT_NAME = re.compile(r"\b(adult|xxx|porn)\b|18\+", re.I)


async def _adult_category_ids(table: str) -> list[int]:
    db = await get_db()
    rows = await db.execute(f"SELECT id, name FROM {table}")
    return [r["id"] for r in await rows.fetchall() if _ADULT_NAME.search(r["name"] or "")]


@router.get("/movies")
async def list_movies(
    request: Request,
    page: int = 1,
    page_size: int = 20,
    sort_by: str = "rating",
    sort_order: str = "desc",
    search: str = "",
    activated_only: bool = False,
    activated: str = "",
    year_min: int = 0,
    year_max: int = 0,
    movie_category: str = "",
):
    account_ids = [int(x) for x in request.query_params.getlist("account_id") if x]
    category_ids = [int(x) for x in request.query_params.getlist("category_id") if x]
    languages = [x for x in request.query_params.getlist("language") if x]
    genres = [x for x in request.query_params.getlist("genre") if x]

    db = await get_db()
    try:
        sort_col = {"rating": "rating", "year": "year", "name": "name"}.get(sort_by, "rating")
        order = "DESC" if sort_order == "desc" else "ASC"
        offset = (page - 1) * page_size

        conditions = ["m.name != ''", "m.dead = 0", "m.stream_dead = 0"]
        params = []

        if activated_only or activated == "1":
            conditions.append("m.activated = 1")
        elif activated == "0":
            conditions.append("m.activated = 0")

        # A movie category's library view: its active movies ("default" = no category).
        if movie_category == "default":
            conditions.append("m.activated = 1 AND m.category_id IS NULL")
        elif movie_category.isdigit():
            conditions.append("m.activated = 1 AND m.category_id = ?")
            params.append(int(movie_category))

        if year_min:
            conditions.append("m.year >= ?")
            params.append(year_min)
        if year_max:
            conditions.append("m.year <= ?")
            params.append(year_max)

        if account_ids:
            ph = ",".join("?" for _ in account_ids)
            conditions.append(f"m.account_id IN ({ph})")
            params.extend(account_ids)

        if category_ids:
            ph = ",".join("?" for _ in category_ids)
            conditions.append(f"m.id IN (SELECT movie_id FROM movie_categories WHERE category_id IN ({ph}))")
            params.extend(category_ids)
        else:
            conditions.append(
                "m.id NOT IN ("
                "SELECT mc2.movie_id FROM movie_categories mc2 "
                "GROUP BY mc2.movie_id "
                "HAVING SUM(CASE WHEN mc2.category_id IN (SELECT id FROM vod_categories WHERE hidden = 1) THEN 1 ELSE 0 END) = COUNT(*)"
                ")"
            )

        # Adult movies stay out of Browse unless an adult category is picked in the Category filter.
        adult = await _adult_category_ids("vod_categories")
        if adult and not set(category_ids) & set(adult):
            ph = ",".join("?" for _ in adult)
            conditions.append(f"m.id NOT IN (SELECT movie_id FROM movie_categories WHERE category_id IN ({ph}))")
            params.extend(adult)

        if genres:
            conditions.append("(" + " OR ".join("m.genre LIKE ?" for _ in genres) + ")")
            params.extend(f"%{g}%" for g in genres)

        if search:
            conditions.append("m.name LIKE ?")
            params.append(f"%{search}%")

        if languages:
            has_unknown = "unknown" in languages
            known = [l for l in languages if l != "unknown"]
            sub = []
            if known:
                ph = ",".join("?" for _ in known)
                sub.append(f"m.language IN ({ph})")
                params.extend(known)
            if has_unknown:
                sub.append("(m.language = '' OR m.language IS NULL)")
            conditions.append("(" + " OR ".join(sub) + ")")

        where = " AND ".join(conditions)

        count_row = await db.execute(
            f"SELECT COUNT(*) as cnt FROM movies m WHERE {where}", params
        )
        count = (await count_row.fetchone())["cnt"]

        rows = await db.execute(
            f"SELECT m.id, m.name, m.year, m.rating, m.genre, m.tmdb_id, m.poster_url, "
            f"m.activated, m.account_id, m.account_name, m.trailer_key, m.language, "
            f"m.director, m.country, m.in_plex, m.category_id "
            f"FROM movies m WHERE {where} ORDER BY m.{sort_col} {order} LIMIT ? OFFSET ?",
            params + [page_size, offset],
        )
        movies = [dict(r) for r in await rows.fetchall()]
        return {"count": count, "page": page, "page_size": page_size, "results": movies}
    finally:
        pass


HEADER_FETCH_SIZE = 8 * 1024 * 1024   # 8MB head — gives pipe time to build buffer ahead of Plex
TAIL_FETCH_SIZE = 1024 * 1024


@router.post("/tickets/collect")
async def tickets_collect():
    return await tickets.start_collect()


@router.post("/tickets/submit")
async def tickets_submit(request: Request):
    body = await request.json()
    try:
        return await tickets.submit(str(body.get("collect_id") or ""), str(body.get("note") or ""))
    except tickets.TicketError as e:
        return JSONResponse(status_code=e.status, content={"error": str(e)})


@router.get("/tickets")
async def tickets_list():
    return await tickets.list_tickets()


@router.post("/tickets/delete")
async def tickets_delete(request: Request):
    body = await request.json()
    ids = body.get("ids")
    if not isinstance(ids, list):
        return JSONResponse({"error": "ids must be a list"}, status_code=400)
    return {"deleted": await tickets.delete_tickets(ids)}


@router.get("/tickets/{ticket_id}")
async def tickets_get(ticket_id: int):
    try:
        return await tickets.get_ticket(ticket_id)
    except tickets.TicketError as e:
        return JSONResponse(status_code=e.status, content={"error": str(e)})


@router.post("/tickets/{ticket_id}/retry")
async def tickets_retry(ticket_id: int):
    try:
        return await tickets.retry(ticket_id)
    except tickets.TicketError as e:
        return JSONResponse(status_code=e.status, content={"error": str(e)})


@router.get("/tickets/{ticket_id}/download")
async def tickets_download(ticket_id: int):
    from fastapi.responses import PlainTextResponse
    try:
        blob = await tickets.blob_for_download(ticket_id)
    except tickets.TicketError as e:
        return JSONResponse(status_code=e.status, content={"error": str(e)})
    return PlainTextResponse(blob, headers={"Content-Disposition": f'attachment; filename="ticket-{ticket_id}.txt"'})


@router.get("/proxy-log")
async def proxy_log():
    return get_proxy_log()


@router.get("/proxy-log/archives")
async def proxy_log_archives():
    return list_log_archives()


@router.get("/proxy-log/archives/{filename}")
async def proxy_log_archive_detail(filename: str):
    data = get_log_archive(filename)
    if data is None:
        return JSONResponse(status_code=404, content={"error": "Archive not found"})
    return data


@router.delete("/proxy-log/archives/{filename}")
async def proxy_log_archive_delete(filename: str):
    if not delete_log_archive(filename):
        return JSONResponse(status_code=404, content={"error": "Archive not found"})
    return {"status": "ok"}


@router.post("/proxy-log/archives/delete")
async def proxy_log_archives_delete(request: Request):
    data = await request.json()
    names = [n for n in data.get("filenames", []) if isinstance(n, str) and "/" not in n and "\\" not in n]
    deleted = sum(1 for n in names if delete_log_archive(n))
    return {"status": "ok", "deleted": deleted}


@router.post("/proxy-log/archive-now")
async def proxy_log_archive_now():
    fname = archive_proxy_log()
    if not fname:
        return {"status": "empty", "message": "No log entries to archive"}
    return {"status": "ok", "filename": fname}


@router.get("/debug/connections")
async def debug_connections():
    pipes = get_all_pipes()
    active = sum(1 for p in pipes.values() if p["started"] and not p["finished"])
    return {
        "total_pipes": len(pipes),
        "active_downloading": active,
        "pipes": pipes,
    }


@router.get("/streams/active")
async def active_streams():
    pipes = get_all_pipes()
    if not pipes:
        return {"streams": []}
    movie_ids = list(pipes.keys())
    db = await get_db()
    try:
        placeholders = ",".join("?" for _ in movie_ids)
        rows = await db.execute(
            f"SELECT id, name, year, account_name, content_type FROM movies WHERE id IN ({placeholders})",
            movie_ids,
        )
        movies = {r["id"]: dict(r) for r in await rows.fetchall()}
    finally:
        pass
    streams = []
    for mid, pipe in pipes.items():
        movie = movies.get(mid, {})
        entry = {**pipe}
        entry["movie_name"] = movie.get("name", f"Movie {mid}")
        entry["movie_year"] = movie.get("year")
        entry["account_name"] = movie.get("account_name", "Unknown")
        entry["content_type"] = movie.get("content_type", "video/x-matroska")
        if pipe["started"] and not pipe["finished"] and not pipe["error"]:
            entry["status"] = "streaming"
        elif pipe["finished"]:
            entry["status"] = "complete"
        elif pipe["error"]:
            entry["status"] = "error"
        else:
            entry["status"] = "starting"
        streams.append(entry)
    return {"streams": streams}


@router.get("/plex/sessions")
async def plex_sessions():
    sessions, error = await _plex_sessions()
    return {"sessions": sessions, "error": error} if error else {"sessions": sessions}


@router.get("/media/sessions")
async def media_sessions():
    """Now playing on Plex and on any Jellyfin/Emby server that is set up, each session tagged with its server."""
    sessions, errors, servers = [], [], []
    if PLEX_URL and PLEX_TOKEN:
        servers.append("plex")
        plex, error = await _plex_sessions()
        sessions += plex
        if error:
            errors.append(f"Plex: {error}")
    async with httpx.AsyncClient(timeout=10) as client:
        for server in media_servers.configured():
            servers.append(server)
            try:
                sessions += await media_servers.sessions(client, server)
            except Exception as e:
                logger.warning("%s sessions query failed: %s", server, e)
                errors.append(f"{media_servers.SERVERS[server]}: {e}")
    if not servers:
        errors.append("No media server set up (Settings > Plex or Media servers)")
    return {"sessions": sessions, "servers": servers, "errors": errors}


async def _plex_sessions() -> tuple[list[dict], str]:
    if not PLEX_URL or not PLEX_TOKEN:
        return [], "PLEX_URL or PLEX_TOKEN not configured"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(
                f"{PLEX_URL}/status/sessions",
                headers={"X-Plex-Token": PLEX_TOKEN, "Accept": "application/json"},
            )
            if resp.status_code != 200:
                return [], f"Plex returned {resp.status_code}"
            data = resp.json()
    except Exception as e:
        logger.warning("Plex sessions query failed: %s", e)
        return [], str(e) or type(e).__name__

    mc = data.get("MediaContainer", {})
    raw_sessions = mc.get("Metadata", [])
    bridge_sections = await _plex_bridge_sections() if raw_sessions else set()

    sessions = []
    for s in raw_sessions:
        media = s.get("Media", [{}])[0]
        parts = media.get("Part", [{}])
        file_path = parts[0].get("file", "") if parts else ""
        # Plex often leaves Part.file out of sessions, so the library is the reliable signal.
        is_bridge = ("vod-bridge" in file_path or "vod_bridge" in file_path
                     or str(s.get("librarySectionID", "")) in bridge_sections)

        player = s.get("Player", {})
        user = s.get("User", {})
        transcode = s.get("TranscodeSession", {})
        session_obj = s.get("Session", {})

        video_stream = None
        audio_stream = None
        for part in parts:
            for stream in part.get("Stream", []):
                if stream.get("streamType") == 1 and not video_stream:
                    video_stream = stream
                elif stream.get("streamType") == 2 and not audio_stream:
                    audio_stream = stream

        duration_ms = int(s.get("duration", 0))
        view_offset_ms = int(s.get("viewOffset", 0))

        title = s.get("title", "Unknown")
        if s.get("type") == "episode" and s.get("grandparentTitle"):
            # Same form as Jellyfin: "Show - S01E02 - Episode"
            title = (f"{s['grandparentTitle']} - S{int(s.get('parentIndex') or 0):02d}"
                     f"E{int(s.get('index') or 0):02d} - {title}")

        sessions.append({
            "server": "plex",
            "title": title,
            "year": s.get("year"),
            "type": s.get("type", "movie"),
            "thumb": s.get("thumb", ""),
            "state": player.get("state", "unknown"),
            "player_title": player.get("title", "Unknown Player"),
            "player_device": player.get("device", ""),
            "player_platform": player.get("platform", ""),
            "player_local": player.get("local", True),
            "player_address": player.get("remotePublicAddress") or player.get("address", ""),
            "user_title": user.get("title", "Unknown"),
            "duration_ms": duration_ms,
            "view_offset_ms": view_offset_ms,
            "progress_pct": round(view_offset_ms / duration_ms * 100, 1) if duration_ms > 0 else 0,
            "video_codec": media.get("videoCodec", ""),
            "video_resolution": media.get("videoResolution", ""),
            "audio_codec": media.get("audioCodec", ""),
            "audio_channels": media.get("audioChannels", 0),
            "video_decision": video_stream.get("decision", "") if video_stream else transcode.get("videoDecision", ""),
            "audio_decision": audio_stream.get("decision", "") if audio_stream else transcode.get("audioDecision", ""),
            "bandwidth_kbps": int(session_obj.get("bandwidth", 0)),
            "is_bridge": is_bridge,
            "file_path": file_path,
            "container": media.get("container", ""),
            "bitrate_kbps": int(media.get("bitrate", 0)),
        })

    return sessions, ""


@router.post("/movies/activate")
async def activate_movies(request: Request):
    return await activate_movie_ids(await request.json())


async def activate_movie_ids(data: dict):
    """Queue movies for activation: {movie_ids, category?}. Also used by knm_api."""
    movie_ids = data.get("movie_ids", [])
    if not movie_ids:
        return JSONResponse(status_code=400, content={"error": "movie_ids required"})

    db = await get_db()
    try:
        import json as _json
        from stream_mapper import get_alt_streams
        mapping = load_stream_mapping()
        updated_ids = 0
        for movie_id in movie_ids:
            if movie_id in mapping:
                entries = mapping[movie_id]
                row = await db.execute("SELECT account_id FROM movies WHERE id = ?", (movie_id,))
                movie = await row.fetchone()
                current_account_id = movie["account_id"] if movie else None

                info = pick_stream_for_account(entries, current_account_id)
                if not info:
                    continue

                stream_id = info.get("stream_id")
                ext = info.get("ext", "mkv")
                content_type = "video/x-matroska" if ext == "mkv" else "video/mp4"
                account_id = info.get("account_id")
                account_name = info.get("account_name", "")
                alts = get_alt_streams(entries, stream_id)
                alt_json = _json.dumps(alts) if alts else "[]"

                result = await db.execute(
                    "UPDATE movies SET stream_id = ?, content_type = ?, account_id = ?, account_name = ?, "
                    "alt_streams = ?, container_extension = ?, "
                    "header_data = NULL, header_size = 0, tail_data = NULL, tail_size = 0, tail_offset = 0 "
                    "WHERE id = ? AND (stream_id IS NULL OR stream_id != ?)",
                    (stream_id, content_type, account_id, account_name, alt_json, ext, movie_id, stream_id),
                )
                if result.rowcount > 0:
                    updated_ids += 1

        if updated_ids > 0:
            await db.commit()
            logger.info(f"Refreshed stream_ids for {updated_ids} movies before activation")

        # Movies are activated by the queue worker (activation_queue.py), one at a time,
        # only when a provider slot is free. The category is applied as each one starts.
        # Already-active movies keep their category; moving them is /movie-categories/assign.
        category = data.get("category") if "category" in data else None
        if category not in (None, "auto", "", 0, "0", "default"):
            try:
                row = await db.execute("SELECT id FROM user_movie_categories WHERE id = ?", (int(category),))
                found = await row.fetchone()
            except (TypeError, ValueError):
                found = None
            if not found:
                return JSONResponse(status_code=400, content={"error": "Category not found"})

        from activation_queue import enqueue
        queued = await enqueue(movie_ids, category)
        return {
            "status": "queued",
            "queued": queued,
            "already_active": len(movie_ids) - queued,
            "stream_ids_refreshed": updated_ids,
        }
    finally:
        pass


async def _refresh_activated_stream_ids():
    """Refresh stream_ids for activated movies. DB-only update, no provider calls."""
    mapping = load_stream_mapping()
    if not mapping:
        logger.warning("Cannot refresh stream_ids: no mapping file")
        return 0

    db = await get_db()
    try:
        rows = await db.execute(
            "SELECT id, account_id, stream_id, uuid, content_type, name, year FROM movies WHERE activated = 1"
        )
        activated = [dict(r) for r in await rows.fetchall()]

        updated = 0
        for movie in activated:
            movie_id = movie["id"]
            old_stream_id = movie["stream_id"]
            if movie_id in mapping:
                entries = mapping[movie_id]
                info = pick_stream_for_account(entries, movie["account_id"])
                if not info:
                    continue

                stream_id = info.get("stream_id")
                ext = info.get("ext", "mkv")
                content_type = "video/x-matroska" if ext == "mkv" else "video/mp4"
                account_id = info.get("account_id")
                account_name = info.get("account_name", "")

                if old_stream_id and str(old_stream_id) != str(stream_id):
                    await db.execute(
                        "UPDATE movies SET stream_id = ?, content_type = ?, account_id = ?, account_name = ? WHERE id = ?",
                        (stream_id, content_type, account_id, account_name, movie_id),
                    )
                    updated += 1
                    logger.info("Stream_id changed for activated movie %d (%s): %s -> %s (DB updated, head/tail cache retained)",
                                movie_id, movie["name"], old_stream_id, stream_id)
                else:
                    result = await db.execute(
                        "UPDATE movies SET stream_id = ?, content_type = ?, account_id = ?, account_name = ? "
                        "WHERE id = ? AND (stream_id IS NULL OR stream_id != ?)",
                        (stream_id, content_type, account_id, account_name, movie_id, stream_id),
                    )
                    if result.rowcount > 0:
                        updated += 1

        if updated > 0:
            await db.commit()
            logger.info("Refreshed stream_ids for %d activated movies (DB only, no provider calls)", updated)

        missing_rows = await db.execute(
            "SELECT id FROM movies WHERE activated = 1 AND stream_bitrate_kbps IS NULL LIMIT 50"
        )
        missing = [r["id"] for r in await missing_rows.fetchall()]
        if missing:
            logger.info("Backfilling provider info for %d activated movies (Dispatcharr API only)", len(missing))
            for mid in missing:
                await _fetch_provider_info(mid)
                await asyncio.sleep(0.1)

        return updated
    finally:
        pass


CATALOG_VALIDATE_BATCH = 500
CATALOG_VALIDATE_INTERVAL = 4 * 3600  # every 4 hours
CATALOG_VALIDATE_DELAY = 0.2  # seconds between probes
RESURRECTION_INTERVAL = 8 * 3600  # every 8 hours
RESURRECTION_BATCH = 50


async def _deactivate_dead_movie(movie_id: int, name: str, year: int | None, reason: str):
    """Immediately deactivate a movie and remove from Plex when stream is dead."""
    db = await get_db()
    try:
        row = await db.execute("SELECT strm_folder FROM movies WHERE id = ?", (movie_id,))
        prev = await row.fetchone()
        prev_strm_folder = prev["strm_folder"] if prev else None
        await db.execute("UPDATE movies SET activated = 0 WHERE id = ?", (movie_id,))
        await db.commit()
    finally:
        pass

    plex_removed = await _plex_remove_movies([movie_id])

    movie_info = {"name": name, "year": year, "strm_folder": prev_strm_folder}
    _remove_strm_folders([movie_info])

    strm_count = _count_strm_folders()
    db = await get_db()
    try:
        await db.execute("UPDATE sync_state SET active_strm_count = ? WHERE id = 1", (strm_count,))
        await db.commit()
    finally:
        pass

    logger.warning("Auto-deactivated movie %d (%s) — %s. Plex removed: %d", movie_id, name, reason, plex_removed)


async def _validate_catalog_batch():
    """Validate a batch of activated movies by probing their streams.
    Cycles through the entire activated catalog over time without hammering the provider."""
    db = await get_db()
    try:
        rows = await db.execute(
            "SELECT id, uuid, stream_id, account_id, content_type, name, year FROM movies "
            "WHERE activated = 1 AND stream_dead = 0 AND stream_id IS NOT NULL "
            "ORDER BY COALESCE(stream_dead_checked_at, '2000-01-01') ASC "
            "LIMIT ?",
            (CATALOG_VALIDATE_BATCH,),
        )
        batch = [dict(r) for r in await rows.fetchall()]
    finally:
        pass

    if not batch:
        return

    logger.info("Catalog validation: checking %d activated movies", len(batch))
    now = datetime.now(timezone.utc).isoformat()

    for movie in batch:
        movie_id = movie["id"]
        uuid = movie["uuid"]
        stream_id = movie["stream_id"]

        upstream_url = f"{DISPATCHARR_URL}/proxy/vod/movie/{uuid}?stream_id={stream_id}"
        req_headers = {"Range": "bytes=0-0"}

        try:
            resp = await _probe_stream_status(upstream_url, req_headers)

            db2 = await get_db()
            try:
                if resp.status_code >= 500:
                    await db2.execute(
                        "UPDATE movies SET stream_dead_count = COALESCE(stream_dead_count, 0) + 1, stream_dead_checked_at = ? WHERE id = ?",
                        (now, movie_id),
                    )
                    row = await db2.execute("SELECT stream_dead_count FROM movies WHERE id = ?", (movie_id,))
                    result = await row.fetchone()
                    count = result["stream_dead_count"] if result else 1

                    if count >= 3:
                        await _deactivate_dead_movie(movie_id, movie["name"], movie.get("year"), f"HTTP {resp.status_code}, strike {count}/3")
                        await db2.execute(
                            "UPDATE movies SET stream_dead = 1, stream_dead_checked_at = ? WHERE id = ?",
                            (now, movie_id),
                        )
                        logger.warning("Catalog validation: movie %d marked dead after %d strikes (hidden from browse)", movie_id, count)
                    else:
                        logger.info("Catalog validation: movie %d strike %d/3 (HTTP %d)", movie_id, count, resp.status_code)
                    await db2.commit()
                else:
                    await db2.execute(
                        "UPDATE movies SET stream_dead_count = 0, stream_dead_checked_at = ? WHERE id = ?",
                        (now, movie_id),
                    )
                    await db2.commit()
            finally:
                pass
        except Exception as e:
            logger.warning("Catalog validation: error checking movie %d: %s", movie_id, e)

        await asyncio.sleep(CATALOG_VALIDATE_DELAY)

    logger.info("Catalog validation batch complete: %d movies checked", len(batch))


async def _validate_catalog_full():
    """Full sweep of all activated movies. Runs in batches of 500 with short pauses between batches."""
    db = await get_db()
    try:
        count_row = await db.execute("SELECT COUNT(*) as cnt FROM movies WHERE activated = 1 AND stream_dead = 0 AND stream_id IS NOT NULL")
        total = (await count_row.fetchone())["cnt"]
    finally:
        pass

    logger.info("Full catalog validation started: %d activated movies to check", total)
    checked = 0
    deactivated = 0
    batch_num = 0

    while True:
        db = await get_db()
        try:
            rows = await db.execute(
                "SELECT id, uuid, stream_id, account_id, content_type, name, year FROM movies "
                "WHERE activated = 1 AND stream_dead = 0 AND stream_id IS NOT NULL "
                "ORDER BY COALESCE(stream_dead_checked_at, '2000-01-01') ASC "
                "LIMIT 500",
            )
            batch = [dict(r) for r in await rows.fetchall()]
        finally:
            pass

        if not batch:
            break

        batch_num += 1
        now = datetime.now(timezone.utc).isoformat()

        for movie in batch:
            movie_id = movie["id"]
            uuid = movie["uuid"]
            stream_id = movie["stream_id"]

            upstream_url = f"{DISPATCHARR_URL}/proxy/vod/movie/{uuid}?stream_id={stream_id}"
            req_headers = {"Range": "bytes=0-0"}

            try:
                resp = await _probe_stream_status(upstream_url, req_headers)

                db2 = await get_db()
                try:
                    if resp.status_code >= 500:
                        await db2.execute(
                            "UPDATE movies SET stream_dead_count = COALESCE(stream_dead_count, 0) + 1, stream_dead_checked_at = ? WHERE id = ?",
                            (now, movie_id),
                        )
                        row = await db2.execute("SELECT stream_dead_count FROM movies WHERE id = ?", (movie_id,))
                        result = await row.fetchone()
                        count = result["stream_dead_count"] if result else 1

                        if count >= 3:
                            await _deactivate_dead_movie(movie_id, movie["name"], movie.get("year"), f"HTTP {resp.status_code}, strike {count}/3")
                            deactivated += 1
                            await db2.execute(
                                "UPDATE movies SET stream_dead = 1, stream_dead_checked_at = ? WHERE id = ?",
                                (now, movie_id),
                            )
                            logger.warning("Full validation: movie %d marked dead after %d strikes (hidden from browse)", movie_id, count)
                        else:
                            logger.info("Full validation: movie %d strike %d/3 (HTTP %d)", movie_id, count, resp.status_code)
                    else:
                        await db2.execute(
                            "UPDATE movies SET stream_dead_count = 0, stream_dead_checked_at = ? WHERE id = ?",
                            (now, movie_id),
                        )
                    await db2.commit()
                finally:
                    pass
            except Exception as e:
                logger.warning("Full validation: error checking movie %d: %s", movie_id, e)

            await asyncio.sleep(CATALOG_VALIDATE_DELAY)

        checked += len(batch)
        logger.info("Full validation progress: %d/%d checked, %d deactivated (batch %d)", checked, total, deactivated, batch_num)
        await asyncio.sleep(5)

    logger.info("Full catalog validation complete: %d checked, %d deactivated", checked, deactivated)


async def _resurrect_dead_streams():
    """Re-check movies marked stream_dead to see if the provider restored them."""
    db = await get_db()
    try:
        rows = await db.execute(
            "SELECT id, uuid, stream_id, account_id, content_type FROM movies "
            "WHERE stream_dead = 1 AND dead = 0 AND stream_id IS NOT NULL "
            "ORDER BY COALESCE(stream_dead_checked_at, '2000-01-01') ASC "
            "LIMIT ?",
            (RESURRECTION_BATCH,),
        )
        batch = [dict(r) for r in await rows.fetchall()]
    finally:
        pass

    if not batch:
        return

    logger.info("Resurrection check: testing %d dead streams", len(batch))
    now = datetime.now(timezone.utc).isoformat()
    resurrected = 0

    for movie in batch:
        movie_id = movie["id"]
        uuid = movie["uuid"]
        stream_id = movie["stream_id"]

        upstream_url = f"{DISPATCHARR_URL}/proxy/vod/movie/{uuid}?stream_id={stream_id}"
        req_headers = {"Range": "bytes=0-0"}

        try:
            resp = await _probe_stream_status(upstream_url, req_headers)

            db2 = await get_db()
            try:
                if resp.status_code < 400:
                    await db2.execute(
                        "UPDATE movies SET stream_dead = 0, stream_dead_count = 0, stream_dead_checked_at = ? WHERE id = ?",
                        (now, movie_id),
                    )
                    resurrected += 1
                    logger.info("Resurrection: movie %d stream is alive again!", movie_id)
                else:
                    await db2.execute(
                        "UPDATE movies SET stream_dead_checked_at = ? WHERE id = ?",
                        (now, movie_id),
                    )
                await db2.commit()
            finally:
                pass
        except Exception as e:
            logger.warning("Resurrection check: error checking movie %d: %s", movie_id, e)

        await asyncio.sleep(CATALOG_VALIDATE_DELAY)

    logger.info("Resurrection check complete: %d/%d streams came back", resurrected, len(batch))


async def catalog_validation_scheduler():
    """Background task: validate activated streams every 4 hours."""
    logger.info("Catalog validation scheduler started (interval: 4h, batch: %d)", CATALOG_VALIDATE_BATCH)
    while True:
        await asyncio.sleep(CATALOG_VALIDATE_INTERVAL)
        try:
            await _validate_catalog_batch()
        except Exception as e:
            logger.error("Catalog validation scheduler error: %s", e)


async def resurrection_scheduler():
    """Background task: re-check dead streams every 8 hours."""
    logger.info("Resurrection scheduler started (interval: 8h, batch: %d)", RESURRECTION_BATCH)
    while True:
        await asyncio.sleep(RESURRECTION_INTERVAL)
        try:
            await _resurrect_dead_streams()
        except Exception as e:
            logger.error("Resurrection scheduler error: %s", e)


_CONTAINER_CONTENT_TYPE = {
    "mp4": "video/mp4",
    "mkv": "video/x-matroska",
    "avi": "video/x-msvideo",
    "ts": "video/mp2t",
}


async def _fetch_provider_info(movie_id: int):
    """Fetch rich metadata from Dispatcharr's provider-info endpoint. Dispatcharr answers
    from its own copy when it refreshed the title in the last 24h, otherwise it asks the
    provider — so any answer (even a non-200) stamps provider_info_at and the batch
    pass won't ask again until Dispatcharr's data for the movie changes.
    Pulls: bitrate, duration, genre, description, director, actors, country, release_date,
    container_extension, backdrop, cover URLs, original name."""
    try:
        url = f"{DISPATCHARR_URL}/api/vod/movies/{movie_id}/provider-info/"
        headers = {}
        if DISPATCHARR_API_KEY:
            headers["X-API-Key"] = DISPATCHARR_API_KEY
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code == 429 or resp.status_code >= 500:
                await _note_provider_info_failure(movie_id)
                return None
            if resp.status_code != 200:
                db = await get_db()
                await db.execute("UPDATE movies SET provider_info_at = ? WHERE id = ?",
                                 (datetime.now(timezone.utc).isoformat(), movie_id))
                await db.commit()
                return None
            data = resp.json()
            bitrate = data.get("bitrate")
            duration_str = data.get("duration_secs")
            duration = int(duration_str) if duration_str and str(duration_str).isdigit() else None

            genre = (data.get("genre") or "").strip()
            description = (data.get("description") or data.get("plot") or "").strip()
            director = (data.get("director") or "").strip()
            actors = (data.get("actors") or "").strip()
            country = (data.get("country") or "").strip()
            release_date = (data.get("release_date") or "").strip()
            original_name = (data.get("o_name") or "").strip()

            container_ext = (data.get("container_extension") or "").strip().lower()
            content_type = _CONTAINER_CONTENT_TYPE.get(container_ext, "")

            backdrop_paths = data.get("backdrop_path") or []
            backdrop_url = backdrop_paths[0] if isinstance(backdrop_paths, list) and backdrop_paths else ""

            cover_big = (data.get("cover_big") or "").strip()
            movie_image = (data.get("movie_image") or "").strip()

            added_ts = data.get("added")
            added_at = None
            if added_ts and str(added_ts).isdigit():
                from datetime import datetime as dt, timezone as tz
                try:
                    added_at = dt.fromtimestamp(int(added_ts), tz=tz.utc).isoformat()
                except (ValueError, OSError):
                    pass

            db = await get_db()
            try:
                await db.execute(
                    "UPDATE movies SET "
                    "stream_bitrate_kbps = COALESCE(?, stream_bitrate_kbps), "
                    "duration_seconds = COALESCE(?, duration_seconds), "
                    "genre = CASE WHEN genre IS NULL OR genre = '' THEN ? ELSE genre END, "
                    "description = CASE WHEN description IS NULL OR description = '' THEN ? ELSE description END, "
                    "director = CASE WHEN director IS NULL OR director = '' THEN ? ELSE director END, "
                    "cast_info = CASE WHEN cast_info IS NULL OR cast_info = '' THEN ? ELSE cast_info END, "
                    "country = CASE WHEN country IS NULL OR country = '' THEN ? ELSE country END, "
                    "release_date = CASE WHEN release_date IS NULL OR release_date = '' THEN ? ELSE release_date END, "
                    "added_at = COALESCE(?, added_at), "
                    "container_extension = CASE WHEN container_extension IS NULL OR container_extension = '' THEN ? ELSE container_extension END, "
                    "content_type = CASE WHEN ? != '' THEN ? ELSE content_type END, "
                    "backdrop_url = CASE WHEN backdrop_url IS NULL OR backdrop_url = '' THEN ? ELSE backdrop_url END, "
                    "original_name = CASE WHEN original_name IS NULL OR original_name = '' THEN ? ELSE original_name END, "
                    "poster_url = CASE WHEN poster_url IS NULL OR poster_url = '' THEN COALESCE(NULLIF(?, ''), NULLIF(?, '')) ELSE poster_url END, "
                    "provider_info_at = ? "
                    "WHERE id = ?",
                    (bitrate, duration, genre, description, director, actors, country, release_date,
                     added_at, container_ext, content_type, content_type, backdrop_url, original_name,
                     cover_big, movie_image, datetime.now(timezone.utc).isoformat(), movie_id),
                )
                await db.commit()
            finally:
                pass
            return {"bitrate": bitrate, "duration": duration, "stream_id": data.get("stream_id")}
    except Exception as e:
        logger.warning("Failed to fetch provider info for movie %d: %s", movie_id, e)
        await _note_provider_info_failure(movie_id)
        return None


PROVIDER_INFO_TRIES = 3


async def _note_provider_info_failure(movie_id: int):
    """A timeout, 429 or 5xx says nothing about the movie: ask again later, up to 3 times."""
    enrich_worker.note_failure()
    db = await get_db()
    await db.execute(
        "UPDATE movies SET provider_info_tries = COALESCE(provider_info_tries, 0) + 1, "
        "provider_info_at = CASE WHEN COALESCE(provider_info_tries, 0) + 1 >= ? THEN ? ELSE provider_info_at END "
        "WHERE id = ?", (PROVIDER_INFO_TRIES, datetime.now(timezone.utc).isoformat(), movie_id))
    await db.commit()


async def _try_activate_stream(movie_id: int, movie_name: str, uuid: str,
                                stream_id, content_type: str) -> dict | None:
    """Try to fetch head+tail for one stream. Returns result dict on success, None on failure."""
    from proxy import _resolve_session as resolve_session

    base_url = f"{DISPATCHARR_URL}/proxy/vod/movie/{uuid}?stream_id={stream_id}"

    result = await resolve_session(base_url, movie_id)
    if not result:
        logger.warning("Activate: session resolve failed for movie %d (%s) stream %s", movie_id, movie_name, stream_id)
        return None

    session_url, session_id = result

    disp_host = urlparse(DISPATCHARR_URL).netloc.split(":")[0]
    session_host = urlparse(session_url).netloc.split(":")[0]
    if session_host != disp_host:
        logger.error("Activate: movie %d resolved to external host %s — BLOCKED", movie_id, session_host)
        return None

    req_headers = {"Range": f"bytes=0-{HEADER_FETCH_SIZE - 1}"}

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(connect=30, read=60, write=30, pool=30),
        follow_redirects=False,
    ) as client:
        resp = await client.get(session_url, headers=req_headers)
        if resp.status_code >= 400:
            logger.warning("Activate: header fetch HTTP %d for movie %d (%s) stream %s",
                           resp.status_code, movie_id, movie_name, stream_id)
            return None

        header_bytes = resp.content
        if not header_bytes or len(header_bytes) == 0:
            logger.warning("Activate: empty header for movie %d (%s) stream %s", movie_id, movie_name, stream_id)
            return None

        file_size = None
        cr = resp.headers.get("content-range", "")
        if "/" in cr:
            total = cr.split("/")[-1]
            if total.isdigit():
                file_size = int(total)

        tail_bytes = None
        tail_offset = 0
        if file_size and file_size > TAIL_FETCH_SIZE:
            tail_offset = file_size - TAIL_FETCH_SIZE
            tail_headers = {"Range": f"bytes={tail_offset}-{file_size - 1}"}
            try:
                tail_resp = await client.get(session_url, headers=tail_headers)
                if tail_resp.status_code < 400:
                    tail_bytes = tail_resp.content
                else:
                    logger.warning("Activate: tail fetch HTTP %d for movie %d stream %s",
                                   tail_resp.status_code, movie_id, stream_id)
            except Exception as te:
                logger.warning("Activate: tail fetch error for movie %d: %s", movie_id, te)

        return {
            "header_bytes": header_bytes,
            "tail_bytes": tail_bytes,
            "tail_offset": tail_offset,
            "file_size": file_size,
            "stream_id": stream_id,
        }


async def _fetch_headers_validated(movies: list[dict], plex_scan: bool = True) -> tuple[list[int], list[int]]:
    """Fetch head+tail for each movie with provider fallback.
    Tries the primary stream first, then alt_streams on failure.
    Only marks dead if ALL streams fail."""
    import json as _json
    activated_ids = []
    failed_ids = []

    for i, movie in enumerate(movies):
        if i > 0:
            await asyncio.sleep(5)
        movie_id = movie["id"]
        movie_name = movie.get("name", "")
        try:
            uuid = movie["uuid"]
            stream_id = movie["stream_id"]
            content_type = movie.get("content_type", "video/x-matroska")

            await _fetch_provider_info(movie_id)

            streams_to_try = [{"stream_id": stream_id, "ext": movie.get("container_extension", "mkv"),
                               "account_id": movie.get("account_id"), "account_name": movie.get("account_name", "")}]
            try:
                alts = _json.loads(movie.get("alt_streams", "[]")) if movie.get("alt_streams") else []
            except (_json.JSONDecodeError, TypeError):
                alts = []
            streams_to_try.extend(alts)

            activated = False
            for attempt_idx, stream_info in enumerate(streams_to_try):
                sid = stream_info.get("stream_id", stream_id)
                if attempt_idx > 0:
                    _log_event("warn", movie_id,
                               f"Trying fallback stream {sid} ({stream_info.get('account_name', '?')}, attempt {attempt_idx + 1}/{len(streams_to_try)})",
                               movie_name=movie_name)
                    await asyncio.sleep(3)

                result = await _try_activate_stream(movie_id, movie_name, uuid, sid, content_type)
                if result:
                    ext = stream_info.get("ext", "mkv")
                    new_ct = "video/mp4" if ext == "mp4" else "video/x-matroska"
                    remaining_alts = [s for s in streams_to_try[attempt_idx + 1:]]

                    db = await get_db()
                    try:
                        await db.execute(
                            "UPDATE movies SET activated = 1, stream_dead = 0, stream_dead_count = 0, "
                            "stream_id = ?, account_id = ?, account_name = ?, content_type = ?, "
                            "container_extension = ?, alt_streams = ?, "
                            "header_data = ?, header_size = ?, "
                            "tail_data = ?, tail_size = ?, tail_offset = ?, "
                            "file_size = CASE WHEN ? IS NOT NULL THEN ? ELSE file_size END "
                            "WHERE id = ?",
                            (sid, stream_info.get("account_id"), stream_info.get("account_name", ""),
                             new_ct, ext, _json.dumps(remaining_alts),
                             result["header_bytes"], len(result["header_bytes"]),
                             result["tail_bytes"], len(result["tail_bytes"]) if result["tail_bytes"] else 0,
                             result["tail_offset"], result["file_size"], result["file_size"], movie_id),
                        )
                        await db.commit()
                        activated_ids.append(movie_id)
                        source = f" (fallback #{attempt_idx})" if attempt_idx > 0 else ""
                        logger.info("Activated movie %d (%s)%s: head=%d bytes, tail=%d bytes, file_size=%s",
                                    movie_id, movie_name, source, len(result["header_bytes"]),
                                    len(result["tail_bytes"]) if result["tail_bytes"] else 0, result["file_size"])
                        _log_event("info", movie_id, f"Activated — head+tail cached{source}",
                                   movie_name=movie_name,
                                   head_bytes=len(result["header_bytes"]),
                                   tail_bytes=len(result["tail_bytes"]) if result["tail_bytes"] else 0,
                                   file_size=result["file_size"])

                        full_row = await db.execute("SELECT * FROM movies WHERE id = ?", (movie_id,))
                        full_movie = await full_row.fetchone()
                        if full_movie:
                            await write_strm_for_movie(dict(full_movie))
                            strm_count = _count_strm_folders()
                            await db.execute("UPDATE sync_state SET active_strm_count = ? WHERE id = 1", (strm_count,))
                            await db.commit()
                    finally:
                        pass
                    activated = True
                    break

            if not activated:
                _log_event("error", movie_id,
                           f"All {len(streams_to_try)} streams failed — marking dead",
                           movie_name=movie_name)
                await _mark_activation_dead(movie_id, movie_name, movie.get("year"),
                                           f"all {len(streams_to_try)} streams failed")
                failed_ids.append(movie_id)

        except Exception as e:
            logger.error("Activate error for movie %d (%s): %s", movie_id, movie_name, e)
            _log_event("error", movie_id, f"Activate exception: {e}", movie_name=movie_name)
            await _mark_activation_dead(movie_id, movie_name, movie.get("year"), str(e))
            failed_ids.append(movie_id)

    if activated_ids and plex_scan:
        await _plex_scan_movie_sections(activated_ids)

    return activated_ids, failed_ids


async def _mark_activation_dead(movie_id: int, name: str, year: int | None, reason: str):
    """Mark a movie as dead during activation — deactivate and clean up STRM/Plex if it was previously activated."""
    db = await get_db()
    try:
        row = await db.execute("SELECT activated, strm_folder FROM movies WHERE id = ?", (movie_id,))
        prev = await row.fetchone()
        was_activated = prev and prev["activated"] == 1
        prev_strm_folder = prev["strm_folder"] if prev else None

        await db.execute(
            "UPDATE movies SET stream_dead = 1, stream_dead_count = 1, activated = 0, "
            "header_data = NULL, header_size = 0, tail_data = NULL, tail_size = 0, "
            "tail_offset = 0, stream_dead_checked_at = ? WHERE id = ?",
            (datetime.now(timezone.utc).isoformat(), movie_id),
        )
        await db.commit()
    finally:
        pass

    if was_activated:
        await _plex_remove_movies([movie_id])
        movie_info = {"name": name, "year": year, "strm_folder": prev_strm_folder}
        folder_name = _movie_folder_name(movie_info)
        live_folder = os.path.join(STRM_OUTPUT_DIR, folder_name)
        dead_folder = os.path.join(DEAD_DIR, folder_name)
        if os.path.isdir(live_folder):
            os.makedirs(DEAD_DIR, exist_ok=True)
            shutil.move(live_folder, dead_folder)
            logger.info("Moved STRM to dead: %s", folder_name)

    logger.warning("Activation failed — marked dead: movie %d (%s) — %s", movie_id, name, reason)


async def _fetch_headers(movies: list[dict]):
    """Legacy background header fetch — kept for non-activation code paths."""
    from proxy import _resolve_session as resolve_session
    for movie in movies:
        try:
            uuid = movie["uuid"]
            stream_id = movie["stream_id"]
            movie_id = movie["id"]
            content_type = movie.get("content_type", "video/x-matroska")

            await _fetch_provider_info(movie_id)

            base_url = f"{DISPATCHARR_URL}/proxy/vod/movie/{uuid}?stream_id={stream_id}"

            result = await resolve_session(base_url, movie_id)
            if not result:
                logger.warning("Header fetch: could not resolve session for movie %d", movie_id)
                _log_event("error", movie_id, "Header fetch: session resolve failed")
                continue

            session_url, session_id = result

            disp_host = urlparse(DISPATCHARR_URL).netloc.split(":")[0]
            session_host = urlparse(session_url).netloc.split(":")[0]
            if session_host != disp_host:
                logger.error("Header fetch: session URL for movie %d resolved to external host %s — BLOCKED", movie_id, session_host)
                _log_event("error", movie_id, f"Header fetch blocked: external host {session_host}")
                continue

            logger.info("Header fetch: using session %s for movie %d", session_id, movie_id)

            req_headers = {"Range": f"bytes=0-{HEADER_FETCH_SIZE - 1}"}

            async with httpx.AsyncClient(
                timeout=httpx.Timeout(connect=30, read=60, write=30, pool=30),
                follow_redirects=False,
            ) as client:
                resp = await client.get(session_url, headers=req_headers)
                if resp.status_code >= 400:
                    logger.warning("Header fetch failed for movie %d: HTTP %d", movie_id, resp.status_code)
                    _log_event("error", movie_id, f"Header fetch failed: HTTP {resp.status_code}")
                    continue

                header_bytes = resp.content

                file_size = None
                cr = resp.headers.get("content-range", "")
                if "/" in cr:
                    total = cr.split("/")[-1]
                    if total.isdigit():
                        file_size = int(total)

                tail_bytes = None
                tail_offset = 0
                if file_size and file_size > TAIL_FETCH_SIZE:
                    tail_offset = file_size - TAIL_FETCH_SIZE
                    tail_headers = {"Range": f"bytes={tail_offset}-{file_size - 1}"}
                    try:
                        tail_resp = await client.get(session_url, headers=tail_headers)
                        if tail_resp.status_code < 400:
                            tail_bytes = tail_resp.content
                            logger.info("Tail fetched: movie %d, %d bytes from offset %d (same session)", movie_id, len(tail_bytes), tail_offset)
                        else:
                            logger.warning("Tail fetch failed for movie %d: HTTP %d", movie_id, tail_resp.status_code)
                    except Exception as te:
                        logger.warning("Tail fetch error for movie %d: %s", movie_id, te)

                db = await get_db()
                try:
                    await db.execute(
                        "UPDATE movies SET header_data = ?, header_size = ?, "
                        "tail_data = ?, tail_size = ?, tail_offset = ?, "
                        "file_size = CASE WHEN file_size IS NULL OR file_size = 0 THEN ? ELSE file_size END WHERE id = ?",
                        (header_bytes, len(header_bytes), tail_bytes, len(tail_bytes) if tail_bytes else 0, tail_offset, file_size, movie_id),
                    )
                    await db.commit()
                    logger.info("Cached: movie %d, head=%d bytes, tail=%d bytes, file_size=%s",
                                movie_id, len(header_bytes), len(tail_bytes) if tail_bytes else 0, file_size)
                    _log_event("info", movie_id, "Header+tail cached",
                               head_bytes=len(header_bytes), tail_bytes=len(tail_bytes) if tail_bytes else 0, file_size=file_size)
                finally:
                    pass

        except Exception as e:
            logger.error("Header fetch error for movie %d: %s", movie.get("id"), e)
            _log_event("error", movie.get("id"), f"Header fetch exception: {e}")


@router.post("/movies/deactivate")
async def deactivate_movies(request: Request):
    data = await request.json()
    movie_ids = data.get("movie_ids", [])
    if not movie_ids:
        return JSONResponse(status_code=400, content={"error": "movie_ids required"})
    return await deactivate_movie_ids(movie_ids)


async def deactivate_movie_ids(movie_ids: list):
    """Remove movies from Plex and the bridge folders. Also used by knm_api."""
    db = await get_db()
    try:
        placeholders = ",".join("?" for _ in movie_ids)
        rows = await db.execute(
            f"SELECT id, name, year, strm_folder FROM movies WHERE id IN ({placeholders})",
            movie_ids,
        )
        movies = await rows.fetchall()
        await db.execute(
            f"UPDATE movies SET activated = 0 WHERE id IN ({placeholders})",
            movie_ids,
        )
        await db.commit()

        removed = _remove_strm_folders(movies)

        plex_removed = await _plex_remove_movies(movie_ids)

        strm_count = _count_strm_folders()
        await db.execute("UPDATE sync_state SET active_strm_count = ? WHERE id = 1", (strm_count,))
        await db.commit()

        count_row = await db.execute("SELECT COUNT(*) as cnt FROM movies WHERE activated = 1")
        total = (await count_row.fetchone())["cnt"]

        return {"status": "ok", "deactivated": len(movie_ids), "total_activated": total, "strm_removed": removed, "plex_removed": plex_removed}
    finally:
        pass


@router.post("/movies/deactivate-all")
async def deactivate_all():
    db = await get_db()
    try:
        rows = await db.execute("SELECT id FROM movies WHERE activated = 1")
        active_ids = [r["id"] for r in await rows.fetchall()]

        await db.execute("UPDATE movies SET activated = 0")
        await db.commit()

        plex_removed = await _plex_remove_movies(active_ids) if active_ids else 0

        removed = 0
        if os.path.exists(STRM_OUTPUT_DIR):
            for item in os.listdir(STRM_OUTPUT_DIR):
                full = os.path.join(STRM_OUTPUT_DIR, item)
                if os.path.isdir(full):
                    shutil.rmtree(full)
                    removed += 1
        await db.execute("UPDATE sync_state SET active_strm_count = 0 WHERE id = 1")
        await db.commit()

        return {"status": "ok", "message": f"All movies deactivated, {removed} STRM folders removed, {plex_removed} removed from Plex"}
    finally:
        pass


# Plex refuses DELETE /library/metadata/{key} (HTTP 400) while the media file
# still exists. Plex reads the bridge through an rclone mount with a ~1 min
# directory cache, so the file stays visible for a while after it is removed —
# retry every few seconds until the cache expires and Plex accepts the delete.
_PLEX_DELETE_RETRY_INTERVAL = 5
_PLEX_DELETE_GIVE_UP_SECS = 180
_plex_delete_tasks: set[asyncio.Task] = set()


async def _plex_movie_sections() -> list[str]:
    """The default movie library plus every library a movie category is linked to."""
    db = await get_db()
    rows = await db.execute(
        "SELECT DISTINCT plex_library_section FROM user_movie_categories "
        "WHERE plex_library_section IS NOT NULL AND plex_library_section != 999"
    )
    sections = ([str(PLEX_LIBRARY_ID)] if PLEX_LIBRARY_ID else []) + [str(r[0]) for r in await rows.fetchall()]
    return list(dict.fromkeys(sections))


async def _plex_bridge_sections() -> set[str]:
    """Every Plex library the bridge serves: movie libraries plus series libraries."""
    db = await get_db()
    rows = await db.execute(
        "SELECT plex_library_section FROM series_categories "
        "WHERE plex_library_section IS NOT NULL AND plex_library_section != 999"
    )
    series = [str(r[0]) for r in await rows.fetchall()] + ([str(PLEX_SERIES_LIBRARY_ID)] if PLEX_SERIES_LIBRARY_ID else [])
    return set(await _plex_movie_sections()) | set(series)


async def _plex_remove_movies(movie_ids: list[int]):
    """Queue background Plex deletion for movie_ids. Returns the number queued.
    Every movie library is searched, so it works even after the movie's row or category is gone."""
    queued = 0
    for section in await _plex_movie_sections():
        queued += await _plex_remove_items(section, movie_ids)
    return queued


async def _plex_scan_movie_sections(movie_ids: list[int]):
    """Scan the library of each category these movies are in (Default = PLEX_LIBRARY_ID)."""
    db = await get_db()
    placeholders = ",".join("?" for _ in movie_ids)
    rows = await db.execute(
        f"SELECT DISTINCT c.plex_library_section FROM movies m "
        f"LEFT JOIN user_movie_categories c ON m.category_id = c.id WHERE m.id IN ({placeholders})",
        movie_ids,
    )
    sections = {None if r[0] is None else str(r[0]) for r in await rows.fetchall()}
    for section in sections - {"999"}:
        await _plex_scan_library(section)


async def _plex_remove_episodes(episode_ids: list[int], section_id: str | None):
    """Queue background Plex deletion for episode_ids. Returns the number queued."""
    if not section_id:
        logger.warning("Episode removal: no series Plex library section configured, skipping")
        return 0
    return await _plex_remove_items(section_id, episode_ids, plex_type=4)


async def _plex_remove_items(section_id, item_ids: list[int], plex_type: int | None = None):
    """Look up the Plex items whose file ends in "[<id>].<ext>" and delete them
    in the background.

    The delete runs as a background task so callers can remove the files
    (which is what lets Plex accept the delete) without waiting on it.
    """
    if not PLEX_URL or not PLEX_TOKEN:
        logger.info("Plex URL/token not configured, skipping removal")
        return 0
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(
                f"{PLEX_URL}/library/sections/{section_id}/all",
                params={"type": plex_type} if plex_type else None,
                headers={"X-Plex-Token": PLEX_TOKEN, "Accept": "application/json"},
            )
        if resp.status_code != 200:
            logger.warning("Plex library query failed (section %s): %d", section_id, resp.status_code)
            return 0

        items = resp.json().get("MediaContainer", {}).get("Metadata", [])
        id_set = {int(i) for i in item_ids}
        to_delete = []
        for item in items:
            for part in item.get("Media", [{}])[0].get("Part", []):
                m = re.search(r'\[(\d+)\]\.\w+$', part.get("file", ""))
                if m and int(m.group(1)) in id_set:
                    to_delete.append((item["ratingKey"], item.get("title", "?")))
                    break
    except Exception as e:
        logger.warning("Plex removal lookup failed: %s", e)
        return 0

    if to_delete:
        task = asyncio.create_task(_plex_delete_items(to_delete))
        _plex_delete_tasks.add(task)
        task.add_done_callback(_plex_delete_tasks.discard)
    logger.info("Plex cleanup: %d items queued for removal (section %s)", len(to_delete), section_id)
    return len(to_delete)


async def _plex_delete_items(items: list[tuple[str, str]]):
    pending = list(items)
    deadline = time.monotonic() + _PLEX_DELETE_GIVE_UP_SECS
    async with httpx.AsyncClient(timeout=10, headers={"X-Plex-Token": PLEX_TOKEN}) as client:

        async def try_delete(rating_key, title) -> bool:
            try:
                resp = await client.delete(f"{PLEX_URL}/library/metadata/{rating_key}")
            except Exception as e:
                logger.debug("Plex delete %s (key %s) failed: %s", title, rating_key, e)
                return False
            # 404 means Plex already dropped it on its own.
            if resp.status_code in (200, 204, 404):
                logger.info("Plex: deleted %s (key %s)", title, rating_key)
                return True
            return False

        while pending:
            # The items were all removed together, so they become deletable together:
            # probe with one, and only fire the rest once it goes through.
            if await try_delete(*pending[0]):
                rest = pending[1:]
                results = await asyncio.gather(*(try_delete(*it) for it in rest))
                pending = [it for it, ok in zip(rest, results) if not ok]
                continue
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(_PLEX_DELETE_RETRY_INTERVAL)

    for rating_key, title in pending:
        logger.warning("Plex: gave up deleting %s (key %s) — file still visible to Plex", title, rating_key)
        _log_event("warning", None, f"Plex removal gave up for {title} — remove it manually or rescan the library")


# The rclone mount on the Plex host caches folder listings for 1 minute (--dir-cache-time 1m),
# so a scan fired right after activation can read a listing without the new file. Scan again
# once that cache has expired; repeated activations push the follow-up back instead of stacking.
_PLEX_RESCAN_DELAY = 70
_plex_rescan_tasks: dict[str, asyncio.Task] = {}


async def _plex_scan_library(library_id: str | None = None):
    """Trigger Plex to scan a library section for newly-activated STRM files.
    Defaults to the movies library (PLEX_LIBRARY_ID) when library_id is None."""
    section_id = library_id if library_id is not None else PLEX_LIBRARY_ID
    if not PLEX_URL or not PLEX_TOKEN:
        logger.info("Plex URL/token not configured, skipping library scan")
        return
    if not section_id:
        logger.warning("Plex library scan skipped: no library section id configured")
        return
    await _plex_refresh_section(section_id)
    key = str(section_id)
    previous = _plex_rescan_tasks.get(key)
    if previous and not previous.done():
        previous.cancel()
    _plex_rescan_tasks[key] = asyncio.create_task(_plex_rescan_later(key))


async def _plex_rescan_later(section_id: str):
    try:
        await asyncio.sleep(_PLEX_RESCAN_DELAY)
    except asyncio.CancelledError:
        return
    await _plex_refresh_section(section_id, followup=True)


async def _plex_refresh_section(section_id, followup: bool = False):
    try:
        # Token goes in a header so it doesn't end up in httpx's request log lines.
        async with httpx.AsyncClient(timeout=15, headers={"X-Plex-Token": PLEX_TOKEN}) as client:
            resp = await client.get(f"{PLEX_URL}/library/sections/{section_id}/refresh")
            if resp.status_code in (200, 204):
                logger.info("Plex library scan triggered (section %s%s)", section_id,
                            ", follow-up after mount cache expiry" if followup else "")
            else:
                logger.warning("Plex library scan trigger failed: %d", resp.status_code)
    except Exception as e:
        logger.warning("Plex library scan trigger error: %s", e)


def _movie_folder_name(movie) -> str:
    return get_folder_name(movie)


def _remove_strm_folders(movies) -> int:
    removed = 0
    for m in movies:
        folder = os.path.join(STRM_OUTPUT_DIR, _movie_folder_name(m))
        if os.path.isdir(folder):
            shutil.rmtree(folder)
            removed += 1
    return removed


def _count_strm_folders() -> int:
    if not os.path.exists(STRM_OUTPUT_DIR):
        return 0
    return sum(1 for d in os.listdir(STRM_OUTPUT_DIR)
               if not d.startswith('.') and os.path.isdir(os.path.join(STRM_OUTPUT_DIR, d)))


@router.get("/movies/activated-count")
async def activated_count():
    db = await get_db()
    try:
        row = await db.execute("SELECT COUNT(*) as cnt FROM movies WHERE activated = 1")
        return {"count": (await row.fetchone())["cnt"]}
    finally:
        pass


@router.get("/genres")
async def list_genres(category_id: int = 0):
    db = await get_db()
    try:
        if category_id:
            rows = await db.execute(
                "SELECT m.genre FROM movies m "
                "JOIN movie_categories mc ON m.id = mc.movie_id "
                "WHERE mc.category_id = ? AND m.genre != '' AND m.genre IS NOT NULL AND m.name != ''",
                (category_id,),
            )
        else:
            rows = await db.execute(
                "SELECT genre FROM movies WHERE genre != '' AND genre IS NOT NULL AND name != ''"
            )
        all_genres = await rows.fetchall()
        genre_counts = {}
        for row in all_genres:
            for g in row["genre"].split(","):
                g = g.strip()
                if g:
                    genre_counts[g] = genre_counts.get(g, 0) + 1

        sorted_genres = sorted(genre_counts.items(), key=lambda x: -x[1])
        return [{"name": g, "count": c} for g, c in sorted_genres]
    finally:
        pass


@router.get("/languages")
async def list_languages():
    db = await get_db()
    try:
        rows = await db.execute(
            "SELECT language, COUNT(*) as cnt FROM movies WHERE language != '' AND name != '' GROUP BY language ORDER BY cnt DESC"
        )
        langs = [dict(r) for r in await rows.fetchall()]
        unknown_row = await db.execute(
            "SELECT COUNT(*) as cnt FROM movies WHERE (language = '' OR language IS NULL) AND name != ''"
        )
        unknown = (await unknown_row.fetchone())["cnt"]
        if unknown > 0:
            langs.append({"language": "unknown", "cnt": unknown})
        return {"languages": langs, "unknown": unknown}
    finally:
        pass


LANG_NAMES = {
    "en": "English", "es": "Spanish", "fr": "French", "de": "German",
    "it": "Italian", "pt": "Portuguese", "nl": "Dutch", "ru": "Russian",
    "ja": "Japanese", "ko": "Korean", "zh": "Chinese", "hi": "Hindi",
    "ar": "Arabic", "tr": "Turkish", "pl": "Polish", "sv": "Swedish",
    "da": "Danish", "no": "Norwegian", "fi": "Finnish", "el": "Greek",
    "he": "Hebrew", "th": "Thai", "vi": "Vietnamese", "id": "Indonesian",
    "ms": "Malay", "tl": "Tagalog", "ro": "Romanian", "hu": "Hungarian",
    "cs": "Czech", "sk": "Slovak", "bg": "Bulgarian", "uk": "Ukrainian",
    "hr": "Croatian", "sr": "Serbian", "sl": "Slovenian", "lt": "Lithuanian",
    "lv": "Latvian", "et": "Estonian", "ka": "Georgian", "hy": "Armenian",
    "fa": "Persian", "ur": "Urdu", "bn": "Bengali", "ta": "Tamil",
    "te": "Telugu", "ml": "Malayalam", "kn": "Kannada", "mr": "Marathi",
    "gu": "Gujarati", "pa": "Punjabi", "cn": "Cantonese",
}


@router.post("/movies/detect-language-all")
async def detect_language_all():
    if not tmdb_local.has_credentials():
        return JSONResponse(status_code=400, content={"error": "TMDB API key not configured"})
    asyncio.create_task(_bulk_detect_languages())
    return {"status": "started", "message": "Bulk language detection started in background"}


_lang_detect_running = False

async def _bulk_detect_languages():
    global _lang_detect_running
    if _lang_detect_running:
        logger.info("Language detection already running, skipping")
        return
    _lang_detect_running = True
    db = await get_db()
    try:
        rows = await db.execute(
            "SELECT id, tmdb_id FROM movies WHERE tmdb_id IS NOT NULL AND tmdb_id != '' "
            "AND (language = '' OR language IS NULL) AND lang_checked_at IS NULL AND name != '' "
            f"AND COALESCE(tmdb_locked, 0) = 0 AND {NOT_ADULT} ORDER BY activated DESC, id DESC"
        )
        movies = await rows.fetchall()
        total = len(movies)
        if not total:
            await db.execute(
                "UPDATE sync_state SET lang_status = 'All languages detected' WHERE id = 1"
            )
            await db.commit()
            return

        est_minutes = max(1, round(total * 0.5 / 60))
        await db.execute(
            "UPDATE sync_state SET lang_status = ? WHERE id = 1",
            (f"Detecting languages in background: 0/{total} (~{est_minutes} min remaining)...",),
        )
        await db.commit()
        logger.info(f"Language detection started: {total} movies, estimated {est_minutes} min")

        detected = 0
        skipped = 0
        no_tmdb = 0
        import time
        start_time = time.time()

        async def fetch_lang(movie) -> bool:
            """Detect one movie's language; returns whether TMDB answered from the local store."""
            nonlocal detected, skipped, no_tmdb
            if is_cancelled():
                return True
            tmdb_id = movie['tmdb_id']
            if not tmdb_id:
                no_tmdb += 1
                return True
            for attempt in range(5):
                try:
                    data, local = await tmdb_local.fetch_title("movie", tmdb_id)
                except tmdb_local.TmdbNotFoundError:
                    await db.execute("UPDATE movies SET lang_checked_at = ? WHERE id = ?",
                                     (datetime.now(timezone.utc).isoformat(), movie["id"]))
                    skipped += 1
                    return False
                if data is None:
                    if attempt < 4:
                        await asyncio.sleep(5)
                        continue
                    skipped += 1
                    return False
                lang = data.get("original_language", "")
                # stamped either way: a title TMDB answered without a language isn't asked again
                await db.execute("UPDATE movies SET language = ?, lang_checked_at = ? WHERE id = ?",
                                 (lang, datetime.now(timezone.utc).isoformat(), movie["id"]))
                if lang:
                    detected += 1
                else:
                    skipped += 1
                return local
            skipped += 1
            return False

        for i in range(total):
            if is_cancelled():
                break
            if not await fetch_lang(movies[i]):
                await asyncio.sleep(0.5)
            processed = detected + skipped + no_tmdb
            if processed % 25 == 0 and processed > 0:
                await db.commit()
                elapsed = time.time() - start_time
                rate = processed / elapsed if elapsed > 0 else 2
                remaining = total - processed
                est_min = max(1, round(remaining / rate / 60))
                await db.execute(
                    "UPDATE sync_state SET lang_status = ? WHERE id = 1",
                    (f"Detecting languages in background: {processed}/{total} ({detected} detected, ~{est_min} min remaining)...",),
                )
                await db.commit()

        await db.commit()
        elapsed_min = round((time.time() - start_time) / 60, 1)
        status_msg = "cancelled" if is_cancelled() else "complete"
        skip_detail = f"{skipped} not found"
        if no_tmdb:
            skip_detail += f", {no_tmdb} no TMDB ID"
        await db.execute(
            "UPDATE sync_state SET lang_status = ? WHERE id = 1",
            (f"Language detection {status_msg}: {detected} detected, {skip_detail} ({elapsed_min} min)",),
        )
        await db.commit()
        logger.info(f"Bulk language detection {status_msg}: {detected} detected, {skip_detail} out of {total} in {elapsed_min} min")
    except Exception as e:
        logger.error(f"Bulk language detection failed: {e}")
        await db.execute(
            "UPDATE sync_state SET lang_status = ? WHERE id = 1",
            (f"Error: {str(e)[:200]}",),
        )
        await db.commit()
    finally:
        _lang_detect_running = False


@router.get("/catalog/summary")
async def catalog_summary():
    db = await get_db()
    try:
        cat_rows = await db.execute(
            "SELECT c.id, c.name, COALESCE(c.hidden, 0) as hidden, COUNT(mc.movie_id) as movie_count, "
            "SUM(CASE WHEN m.activated = 1 THEN 1 ELSE 0 END) as activated_count "
            "FROM vod_categories c "
            "JOIN movie_categories mc ON c.id = mc.category_id "
            "JOIN movies m ON mc.movie_id = m.id AND m.name != '' "
            "WHERE COALESCE(c.hidden, 0) = 0 "
            "GROUP BY c.id ORDER BY c.name"
        )
        categories = [dict(r) for r in await cat_rows.fetchall()]

        prov_rows = await db.execute(
            "SELECT account_name, COUNT(*) as movie_count, "
            "SUM(CASE WHEN activated = 1 THEN 1 ELSE 0 END) as activated_count "
            "FROM movies WHERE name != '' AND account_name != '' "
            "GROUP BY account_name ORDER BY movie_count DESC"
        )
        providers = [dict(r) for r in await prov_rows.fetchall()]

        lang_rows = await db.execute(
            "SELECT language, COUNT(*) as cnt FROM movies "
            "WHERE name != '' AND language != '' AND language IS NOT NULL GROUP BY language ORDER BY cnt DESC"
        )
        languages = [dict(r) for r in await lang_rows.fetchall()]

        unknown_row = await db.execute(
            "SELECT COUNT(*) as cnt FROM movies WHERE name != '' AND (language = '' OR language IS NULL)"
        )
        lang_unknown = (await unknown_row.fetchone())["cnt"]

        total_row = await db.execute("SELECT COUNT(*) as cnt FROM movies WHERE name != ''")
        total = (await total_row.fetchone())["cnt"]
        active_row = await db.execute("SELECT COUNT(*) as cnt FROM movies WHERE activated = 1")
        activated = (await active_row.fetchone())["cnt"]

        return {
            "total": total,
            "activated": activated,
            "categories": categories,
            "providers": providers,
            "languages": languages,
            "language_unknown": lang_unknown,
        }
    finally:
        pass


@router.get("/filters")
async def get_filters():
    db = await get_db()
    try:
        rows = await db.execute("SELECT * FROM filter_configs ORDER BY genre")
        return [dict(r) for r in await rows.fetchall()]
    finally:
        pass


@router.post("/filters")
async def add_filter(request: Request):
    data = await request.json()
    genre = data.get("genre", "").strip()
    if not genre:
        return JSONResponse(status_code=400, content={"error": "genre is required"})

    db = await get_db()
    try:
        existing = await db.execute("SELECT id FROM filter_configs WHERE genre = ?", (genre,))
        if await existing.fetchone():
            return JSONResponse(status_code=409, content={"error": f"Filter for '{genre}' already exists"})

        await db.execute(
            "INSERT INTO filter_configs (genre, limit_count, sort_by, sort_order) VALUES (?, ?, ?, ?)",
            (genre, data.get("limit_count", 30), data.get("sort_by", "rating"), data.get("sort_order", "desc")),
        )
        await db.commit()
        return {"status": "ok", "genre": genre}
    finally:
        pass


@router.put("/filters/{filter_id}")
async def update_filter(filter_id: int, request: Request):
    data = await request.json()
    db = await get_db()
    try:
        sets = []
        params = []
        for key in ("genre", "limit_count", "sort_by", "sort_order", "enabled"):
            if key in data:
                sets.append(f"{key} = ?")
                params.append(data[key])

        if not sets:
            return JSONResponse(status_code=400, content={"error": "No fields to update"})

        sets.append("updated_at = datetime('now')")
        params.append(filter_id)
        await db.execute(f"UPDATE filter_configs SET {', '.join(sets)} WHERE id = ?", params)
        await db.commit()
        return {"status": "ok"}
    finally:
        pass


@router.delete("/filters/{filter_id}")
async def delete_filter(filter_id: int):
    db = await get_db()
    try:
        await db.execute("DELETE FROM filter_configs WHERE id = ?", (filter_id,))
        await db.commit()
        return {"status": "ok"}
    finally:
        pass


@router.post("/sync/clear-catalog")
async def clear_catalog():
    db = await get_db()
    try:
        await db.execute("DELETE FROM movies")
        await db.execute(
            "UPDATE sync_state SET total_movies = 0, message = 'Catalog cleared', lang_status = '' WHERE id = 1"
        )
        await db.commit()
        return {"status": "ok", "message": "Catalog cleared (category mappings preserved)"}
    finally:
        pass


async def _sync_scope(category_ids: list = None, account_ids: list = None) -> tuple[list, list]:
    """Categories/providers to sync; none given means the user's selections."""
    category_ids, account_ids = category_ids or [], account_ids or []
    db = await get_db()

    if not category_ids and not account_ids:
        sel_acct_rows = await db.execute("SELECT account_id FROM selected_accounts WHERE enabled = 1")
        account_ids = [r["account_id"] for r in await sel_acct_rows.fetchall()]
        sel_cat_rows = await db.execute("SELECT category_id FROM selected_categories WHERE enabled = 1")
        category_ids = [r["category_id"] for r in await sel_cat_rows.fetchall()]

    # If all providers are selected, skip provider filter (it's redundant)
    if account_ids:
        all_acct_rows = await db.execute("SELECT id FROM m3u_accounts")
        all_acct_ids = {r["id"] for r in await all_acct_rows.fetchall()}
        if set(account_ids) >= all_acct_ids:
            account_ids = []
            logger.info("All providers selected — skipping provider filter")
    return category_ids, account_ids


@router.post("/sync/catalog")
async def trigger_catalog_sync(request: Request):
    data = {}
    try:
        data = await request.json()
    except Exception:
        pass
    max_movies = data.get("max_movies", 0)
    category_ids, account_ids = await _sync_scope(data.get("category_ids", []), data.get("account_ids", []))
    if not category_ids:
        return JSONResponse(status_code=400, content={"error": "No categories selected. Select at least one category before syncing."})

    asyncio.create_task(_run_catalog_sync(max_movies, category_ids, account_ids, manual=True))
    return {"status": "started", "message": f"Catalog sync started ({len(category_ids)} categories, {len(account_ids) if account_ids else 'all'} providers)"}


_waiting_cache: dict = {}  # the count scans the whole catalog, so it is kept for a minute


async def _details_waiting() -> int:
    now = time.monotonic()
    if not _waiting_cache or now - _waiting_cache["at"] > 60:
        db = await get_db()
        row = await (await db.execute(
            f"SELECT COUNT(*) FROM movies WHERE provider_info_at IS NULL AND name != '' AND {NOT_ADULT}")).fetchone()
        _waiting_cache.update(at=now, n=row[0])
    return _waiting_cache["n"]


@router.get("/activity")
async def activity():
    """What the bridge is doing right now, for the header. "background" work goes on for hours
    and doesn't count as busy. Local reads only."""
    import series_scraper
    import series_watch
    import activation_queue
    db = await get_db()
    running, background, error = [], [], ""

    def add(label: str, detail: str = ""):
        running.append({"label": label, "detail": detail or ""})

    row = await (await db.execute("SELECT status, message, lang_status FROM sync_state WHERE id = 1")).fetchone()
    status = row["status"] if row else "idle"
    if status == "error":
        error = row["message"] or "The last movie sync failed"
    elif status != "idle":
        add("Daily run" if _refresh_running else "Movie sync", row["message"])
    elif _refresh_running:
        add("Daily run")
    elif dump_sync.is_busy():
        add("Checking Dispatcharr for changes")
    series = await (await db.execute("SELECT status, message FROM series_sync_state WHERE id = 1")).fetchone()
    if series and series["status"] != "idle":
        add("Series sync", series["message"])
    elif series_scraper.is_scrape_running():
        add("Series sync", "Updating titles and posters")
    if series_watch._run_lock.locked():
        add("Checking for new episodes")
    if activation_queue._running:
        add("Activating", activation_queue._running.get("name", ""))
    if activation_queue._series_running:
        add("Adding episodes", activation_queue._series_running.get("name", ""))
    if _lang_detect_running:
        add("Detecting languages", (row["lang_status"] if row else "") or "")
    if not enrich_worker.is_paused():
        waiting = await _details_waiting()
        if waiting:
            background.append({"label": "Filling movie details", "detail": f"{waiting:,} movies waiting"})
    changes = {t: await last_change.get(t) for t in last_change.TABLES}
    return {"running": running, "background": background, "error": error, "changes": changes}


@router.post("/sync/stop")
async def stop_sync():
    request_cancel()
    enrich_worker.pause()
    return {"status": "ok", "message": "Stop requested"}


@router.post("/sync/refresh-activated-ids")
async def refresh_activated_ids():
    """Refresh stream_ids for all activated movies against current mapping file."""
    updated = await _refresh_activated_stream_ids()
    return {"status": "ok", "refreshed": updated, "message": f"Refreshed stream_ids for {updated} activated movies"}


@router.get("/health/status")
async def health_status():
    """Get current health status of bridge, Dispatcharr, and Plex VOD library."""
    return get_health_status()


@router.get("/health/log")
async def health_log():
    """Get timestamped health check log."""
    return {"logs": get_health_log()}


@router.post("/health/check-now")
async def trigger_health_check():
    """Manually trigger a health check (normally runs every 2 hours)."""
    result = await run_health_checks()
    return {"status": result}


@router.post("/movies/validate-catalog")
async def trigger_catalog_validation(request: Request):
    """Manually trigger a catalog validation batch. Pass {full: true} for full sweep."""
    try:
        data = await request.json()
    except Exception:
        data = {}
    full = data.get("full", False)
    if full:
        asyncio.create_task(_validate_catalog_full())
        return {"status": "started", "message": "Full catalog validation sweep started"}
    asyncio.create_task(_validate_catalog_batch())
    return {"status": "started", "message": f"Validating next {CATALOG_VALIDATE_BATCH} activated movies"}


@router.post("/movies/resurrect-check")
async def trigger_resurrection():
    """Manually trigger a resurrection check on dead streams."""
    asyncio.create_task(_resurrect_dead_streams())
    return {"status": "started", "message": f"Checking up to {RESURRECTION_BATCH} dead streams for resurrection"}


@router.get("/movies/stream-health")
async def stream_health_stats():
    """Get stream health statistics."""
    db = await get_db()
    try:
        total = await db.execute("SELECT COUNT(*) as cnt FROM movies WHERE activated = 1")
        total_count = (await total.fetchone())["cnt"]

        healthy = await db.execute("SELECT COUNT(*) as cnt FROM movies WHERE activated = 1 AND stream_dead = 0")
        healthy_count = (await healthy.fetchone())["cnt"]

        striking = await db.execute("SELECT COUNT(*) as cnt FROM movies WHERE activated = 1 AND stream_dead = 0 AND stream_dead_count > 0")
        striking_count = (await striking.fetchone())["cnt"]

        dead = await db.execute("SELECT COUNT(*) as cnt FROM movies WHERE stream_dead = 1 AND dead = 0")
        dead_count = (await dead.fetchone())["cnt"]

        never_checked = await db.execute("SELECT COUNT(*) as cnt FROM movies WHERE activated = 1 AND stream_dead_checked_at IS NULL")
        never_count = (await never_checked.fetchone())["cnt"]

        return {
            "total_activated": total_count,
            "healthy": healthy_count,
            "striking": striking_count,
            "stream_dead": dead_count,
            "never_validated": never_count,
        }
    finally:
        pass


async def _run_catalog_sync(max_movies: int = 0, category_ids: list = None, account_ids: list = None,
                            fresh: bool = True, manual: bool = False, scheduled: bool = True):
    """fresh: ask the host for a new snapshot first. manual: apply removals without the safeguards.
    scheduled=False: triggered by a change at Dispatcharr, so the interval clock is left alone."""
    if max_movies == 0 and scheduled:
        # Any full sync restarts the schedule's clock, so a scheduled sync doesn't follow a manual one.
        db = await get_db()
        await db.execute("UPDATE sync_state SET last_auto_catalog_sync = ? WHERE id = 1",
                         (datetime.now().isoformat(timespec="seconds"),))
        await db.commit()
    try:
        enrich_worker.resume()
        stale_note = ""
        if fresh:
            reset_cancel()
            await _set_status("scraping", "Asking Dispatcharr for a fresh snapshot...")
            if await dump_sync.request_dump(force=True) == "timeout":
                stale_note = " · No fresh snapshot from Dispatcharr, used the last one"
            if is_cancelled():
                await _set_status("idle", "Catalog sync cancelled")
                return
        had = await last_change.ids("movies")
        await scrape_catalog(max_movies=max_movies, category_ids=category_ids, account_ids=account_ids)
        if not is_cancelled() and max_movies == 0:
            db = await get_db()
            pruned = await _prune_unselected_movies(db, manual=manual)
            if pruned:
                await _append_sync_message(f", {pruned} removed (gone or not in selected categories/providers)")
        await last_change.record("movies", had)
        if not is_cancelled():
            await apply_stream_mapping_to_db()
        db = await get_db()
        row = await (await db.execute("SELECT status, message FROM sync_state WHERE id = 1")).fetchone()
        if row is None or row["status"] == "error":
            return
        sync_msg = row["message"] or "Sync complete"
        sync_msg += stale_note
        summary = []
        if not is_cancelled():
            await _set_status("enriching", "Searching TMDB for titles without a TMDB ID...")
            ts = await search_tmdb_for_missing()
            if ts.get("found"):
                summary.append(f"{ts['found']} matched on TMDB")
        if not is_cancelled() and tmdb_local.has_credentials():
            await _set_status("enriching", "Enriching metadata from TMDB...")
            te = await enrich_from_tmdb()
            summary.append(f"{te['changed']} updated from TMDB")
            if te.get("remaining"):
                summary.append(f"{te['remaining']} queued for the next run")
        await _set_status("idle", f"{sync_msg} · Metadata: {', '.join(summary)}" if summary else sync_msg)

        if not is_cancelled() and tmdb_local.has_credentials():
            asyncio.create_task(_bulk_detect_languages())
    except Exception as e:
        logger.error(f"Catalog sync failed: {e}")
        db = await get_db()
        try:
            await db.execute(
                "UPDATE sync_state SET status = 'error', message = ? WHERE id = 1",
                (str(e)[:500],),
            )
            await db.commit()
        finally:
            pass


@router.post("/sync/clear-strm")
async def clear_strm():
    import shutil
    from config import STRM_OUTPUT_DIR
    db = await get_db()
    try:
        if os.path.exists(STRM_OUTPUT_DIR):
            for item in os.listdir(STRM_OUTPUT_DIR):
                full = os.path.join(STRM_OUTPUT_DIR, item)
                if os.path.isdir(full):
                    shutil.rmtree(full)
            count_removed = len(os.listdir(STRM_OUTPUT_DIR))
        await db.execute(
            "UPDATE sync_state SET active_strm_count = 0, message = 'All STRM files cleared' WHERE id = 1"
        )
        await db.commit()
        return {"status": "ok", "message": "All STRM files cleared"}
    finally:
        pass


@router.post("/sync/generate")
async def trigger_generate():
    asyncio.create_task(_run_generate())
    return {"status": "started", "message": "STRM generation started in background"}


async def _run_generate():
    try:
        await generate_strm_files()
    except Exception as e:
        logger.error(f"STRM generation failed: {e}")
        db = await get_db()
        try:
            await db.execute(
                "UPDATE sync_state SET status = 'error', message = ? WHERE id = 1",
                (str(e)[:500],),
            )
            await db.commit()
        finally:
            pass


@router.post("/sync/full")
async def trigger_full_sync():
    asyncio.create_task(_run_full_sync())
    return {"status": "started", "message": "Full sync started in background"}


@router.post("/sync/mapping")
async def trigger_mapping_sync():
    asyncio.create_task(_run_mapping_sync())
    return {"status": "started", "message": "Stream mapping sync started"}


async def _run_mapping_sync():
    try:
        updated = await apply_stream_mapping_to_db()
        logger.info(f"Stream mapping applied: {updated} movies updated")
    except Exception as e:
        logger.error(f"Stream mapping sync failed: {e}")


@router.get("/schedule")
async def get_schedule():
    db = await get_db()
    try:
        row = await db.execute(
            "SELECT refresh_interval_hours, last_scheduled_refresh, last_refresh_report FROM sync_state WHERE id = 1"
        )
        result = await row.fetchone()
        return {
            "refresh_interval_hours": result["refresh_interval_hours"] if result else 0,
            "last_scheduled_refresh": result["last_scheduled_refresh"] if result else None,
            "last_refresh_report": result["last_refresh_report"] if result else "",
        }
    finally:
        pass


@router.post("/schedule")
async def set_schedule(request: Request):
    data = await request.json()
    hours = data.get("refresh_interval_hours", 0)
    if hours not in (0, 24):
        return JSONResponse(status_code=400, content={"error": "interval must be 0 (off) or 24 (daily at 6:00 AM)"})
    db = await get_db()
    try:
        await db.execute(
            "UPDATE sync_state SET refresh_interval_hours = ? WHERE id = 1", (hours,)
        )
        await db.commit()
        label = "Off" if hours == 0 else "daily at 6:00 AM"
        logger.info("Daily run schedule set to %s", label)
        return {"status": "ok", "refresh_interval_hours": hours}
    finally:
        pass


CATALOG_SYNC_INTERVALS = (0, 1, 2, 3, 4, 6, 8, 12, 24)
_CATALOG_STATE = {"movies": "sync_state", "series": "series_sync_state"}


@router.get("/schedule/catalog")
async def get_catalog_schedule():
    db = await get_db()
    out = {}
    for kind, table in _CATALOG_STATE.items():
        row = await (await db.execute(
            f"SELECT catalog_interval_hours, last_auto_catalog_sync FROM {table} WHERE id = 1")).fetchone()
        out[f"{kind}_hours"] = (row["catalog_interval_hours"] if row else 0) or 0
        out[f"{kind}_last"] = row["last_auto_catalog_sync"] if row else None
    return out


async def save_catalog_schedule(movies_hours: int, series_hours: int, now: datetime = None):
    """Saving restarts each interval's clock, so the first automatic sync is one interval from now."""
    if movies_hours not in CATALOG_SYNC_INTERVALS or series_hours not in CATALOG_SYNC_INTERVALS:
        raise ValueError(f"interval must be one of {CATALOG_SYNC_INTERVALS} hours")
    stamp = (now or datetime.now()).isoformat(timespec="seconds")
    db = await get_db()
    for table, hours in ((_CATALOG_STATE["movies"], movies_hours), (_CATALOG_STATE["series"], series_hours)):
        await db.execute(
            f"UPDATE {table} SET last_auto_catalog_sync = CASE WHEN catalog_interval_hours = ? "
            f"THEN COALESCE(last_auto_catalog_sync, ?) ELSE ? END, catalog_interval_hours = ? WHERE id = 1",
            (hours, stamp, stamp, hours))
    await db.commit()
    logger.info("Catalog sync schedule: movies every %sh, series every %sh (0 = off)", movies_hours, series_hours)


@router.post("/schedule/catalog")
async def set_catalog_schedule(request: Request):
    data = await request.json()
    try:
        await save_catalog_schedule(int(data.get("movies_hours", 0)), int(data.get("series_hours", 0)))
    except (TypeError, ValueError) as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    return await get_catalog_schedule()


def _catalog_sync_due(hours: int, last: str | None, now: datetime) -> bool:
    if not hours or not last:
        return False
    return now - datetime.fromisoformat(last) >= timedelta(hours=hours)


async def run_due_catalog_syncs(now: datetime = None) -> list[str]:
    """Run whichever catalog syncs are due, one after the other. Skips a sync that is already running."""
    now = now or datetime.now()
    sched = await get_catalog_schedule()
    db = await get_db()
    ran = []
    for kind, table in _CATALOG_STATE.items():
        if not _catalog_sync_due(sched[f"{kind}_hours"], sched[f"{kind}_last"], now):
            continue
        if await _catalog_busy(kind):
            continue
        await db.execute(f"UPDATE {table} SET last_auto_catalog_sync = ? WHERE id = 1",
                         (now.isoformat(timespec="seconds"),))
        await db.commit()
        logger.info("Scheduled %s catalog sync starting", kind)
        if kind == "movies":
            category_ids, account_ids = await _sync_scope()
            if not category_ids:
                logger.info("Scheduled movie catalog sync skipped — no categories selected")
                continue
            await _run_catalog_sync(0, category_ids, account_ids)
        else:
            await scrape_series_catalog()
        ran.append(kind)
    return ran


CHANGE_CHECK_SECS = 300
_pending_apply: set = set()  # a change was seen but that sync hasn't run yet


async def _catalog_busy(kind: str) -> bool:
    db = await get_db()
    status = (await (await db.execute(f"SELECT status FROM {_CATALOG_STATE[kind]} WHERE id = 1")).fetchone())["status"]
    if _refresh_running or status in ("scraping", "enriching", "refreshing"):
        return True
    if kind == "series":
        import series_scraper
        return series_scraper.is_scrape_running()
    return False


async def run_change_check() -> list[str]:
    """Ask the host whether Dispatcharr's catalog changed, and sync what has automatic sync on."""
    sched = await get_catalog_schedule()
    kinds = [k for k in _CATALOG_STATE if sched[f"{k}_hours"]]
    if not kinds or not setup_scripts.agent_recent() or _refresh_running:
        return []
    result = await dump_sync.request_dump(force=await removals.pending())
    if dump_sync.take_changed() or result == "changed":
        _pending_apply.update(kinds)
    value, last = await _selection(await get_db())
    if last is not None and value != last:
        _pending_apply.add("movies")
    ran = []
    for kind in kinds:
        if kind not in _pending_apply or await _catalog_busy(kind):
            continue
        _pending_apply.discard(kind)
        logger.info("Dispatcharr's catalog changed: %s sync starting", kind)
        if kind == "movies":
            category_ids, account_ids = await _sync_scope()
            if not category_ids:
                continue
            await _run_catalog_sync(0, category_ids, account_ids, fresh=False, scheduled=False)
        else:
            await scrape_series_catalog(scheduled=False, fresh=False)
        ran.append(kind)
    return ran


async def start_change_check():
    while True:
        await asyncio.sleep(CHANGE_CHECK_SECS)
        try:
            await run_change_check()
        except Exception as e:
            logger.error(f"Change check failed: {e}")


async def start_catalog_sync_scheduler():
    while True:
        await asyncio.sleep(60)
        try:
            await run_due_catalog_syncs()
        except Exception as e:
            logger.error(f"Scheduled catalog sync failed: {e}")


@router.post("/schedule/reports/delete")
async def delete_run_reports(request: Request):
    """Delete Daily Run reports, matched by their date and elapsed time."""
    import json as _json
    data = await request.json()
    keys = {(r.get("date"), r.get("elapsed")) for r in data.get("reports", []) if isinstance(r, dict)}
    db = await get_db()
    row = await (await db.execute("SELECT last_refresh_report FROM sync_state WHERE id = 1")).fetchone()
    raw = row["last_refresh_report"] if row else ""
    try:
        reports = _json.loads(raw) if raw and raw.startswith("[") else []
    except Exception:
        reports = []
    kept = [r for r in reports if (r.get("date"), r.get("elapsed")) not in keys]
    await db.execute("UPDATE sync_state SET last_refresh_report = ? WHERE id = 1", (_json.dumps(kept),))
    await db.commit()
    return {"status": "ok", "deleted": len(reports) - len(kept)}


@router.post("/sync/refresh")
async def trigger_manual_refresh():
    global _refresh_running
    if _refresh_running:
        return JSONResponse(status_code=409, content={"error": "Refresh already running"})
    _refresh_running = True
    asyncio.create_task(_run_scheduled_refresh_guarded())
    return {"status": "started", "message": "Manual catalog refresh started in background"}


async def _run_scheduled_refresh_guarded():
    global _refresh_running
    try:
        await _run_scheduled_refresh()
    finally:
        _refresh_running = False


async def _run_full_sync():
    try:
        db = await get_db()
        try:
            sel_rows = await db.execute("SELECT category_id FROM selected_categories WHERE enabled = 1")
            category_ids = [r["category_id"] for r in await sel_rows.fetchall()]
        finally:
            pass

        await scrape_catalog(category_ids=category_ids)
        if is_cancelled():
            return
        pruned = await _prune_unselected_movies(db)
        if pruned:
            await _append_sync_message(f", {pruned} removed (not in selected categories/providers)")
        await apply_stream_mapping_to_db()
        if is_cancelled():
            return
        await generate_strm_files()
    except Exception as e:
        logger.error(f"Full sync failed: {e}")
        db = await get_db()
        try:
            await db.execute(
                "UPDATE sync_state SET status = 'error', message = ? WHERE id = 1",
                (str(e)[:500],),
            )
            await db.commit()
        finally:
            pass


@router.post("/movies/{movie_id}/detect-language")
async def detect_single_language(movie_id: int):
    if not tmdb_local.has_credentials():
        return JSONResponse(status_code=400, content={"error": "TMDB API key not configured"})

    db = await get_db()
    try:
        row = await db.execute(
            "SELECT id, tmdb_id, tmdb_locked FROM movies WHERE id = ?", (movie_id,)
        )
        movie = await row.fetchone()
        if not movie:
            return JSONResponse(status_code=404, content={"error": "Movie not found"})
        if not movie["tmdb_id"]:
            return {"id": movie_id, "language": None, "message": "No TMDB ID"}
        if movie["tmdb_locked"]:
            return {"id": movie_id, "language": None, "message": "Locked to provider data"}

        tmdb_data, _ = await tmdb_local.movie_details(movie["tmdb_id"])
        if tmdb_data is None:
            return {"id": movie_id, "language": None, "message": "TMDB lookup failed"}
        lang = tmdb_data.get("original_language", "")

        await db.execute("UPDATE movies SET language = ? WHERE id = ?", (lang, movie_id))
        await db.commit()
        lang_name = LANG_NAMES.get(lang, lang)
        return {"id": movie_id, "language": lang, "language_name": lang_name}
    finally:
        pass


# --- Dead Movie System ---

DEAD_DIR = os.path.join(STRM_OUTPUT_DIR, ".dead") if STRM_OUTPUT_DIR else "/plex-vod/Movies/.dead"


@router.get("/movies/dead")
async def list_dead_movies(
    page: int = 1,
    page_size: int = 100,
    search: str = "",
):
    db = await get_db()
    try:
        conditions = ["(m.dead = 1 OR m.stream_dead = 1)", "m.name != ''"]
        params = []
        if search:
            conditions.append("m.name LIKE ?")
            params.append(f"%{search}%")
        where = " AND ".join(conditions)

        count_row = await db.execute(f"SELECT COUNT(*) as cnt FROM movies m WHERE {where}", params)
        count = (await count_row.fetchone())["cnt"]

        offset = (page - 1) * page_size
        rows = await db.execute(
            f"SELECT m.id, m.name, m.year, m.rating, m.poster_url, m.account_name, m.language, m.dead_at, m.catalog_refresh_note "
            f"FROM movies m WHERE {where} ORDER BY m.dead_at DESC LIMIT ? OFFSET ?",
            params + [page_size, offset],
        )
        movies = [dict(r) for r in await rows.fetchall()]
        return {"count": count, "page": page, "page_size": page_size, "results": movies}
    finally:
        pass


@router.post("/movies/dead/delete")
async def delete_dead_movies(request: Request):
    data = await request.json()
    movie_ids = data.get("movie_ids", [])
    if not movie_ids:
        return JSONResponse(status_code=400, content={"error": "movie_ids required"})

    db = await get_db()
    try:
        placeholders = ",".join("?" for _ in movie_ids)
        rows = await db.execute(
            f"SELECT id, name, year, strm_folder FROM movies WHERE id IN ({placeholders}) AND dead = 1",
            movie_ids,
        )
        movies = await rows.fetchall()

        removed = 0
        for m in movies:
            dead_folder = os.path.join(DEAD_DIR, _movie_folder_name(m))
            if os.path.isdir(dead_folder):
                shutil.rmtree(dead_folder)
                removed += 1

        await db.execute(
            f"DELETE FROM movies WHERE id IN ({placeholders}) AND dead = 1",
            movie_ids,
        )
        await db.execute(
            f"DELETE FROM movie_categories WHERE movie_id IN ({placeholders})",
            movie_ids,
        )
        await db.commit()

        return {"status": "ok", "deleted": len(movies), "strm_removed": removed}
    finally:
        pass


@router.post("/movies/dead/delete-all")
async def delete_all_dead():
    db = await get_db()
    try:
        rows = await db.execute("SELECT COUNT(*) FROM movies WHERE dead = 1")
        total = (await rows.fetchone())[0]

        if os.path.isdir(DEAD_DIR):
            shutil.rmtree(DEAD_DIR, ignore_errors=True)
            os.makedirs(DEAD_DIR, exist_ok=True)

        # Subquery instead of an IN (?, ?, ...) list — a large dead set used to
        # exceed SQLite's bound-variable limit and fail the whole request.
        await db.execute("DELETE FROM movie_categories WHERE movie_id IN (SELECT id FROM movies WHERE dead = 1)")
        await db.execute("DELETE FROM movies WHERE dead = 1")
        await db.commit()
        logger.info("Deleted all %d dead movies", total)
        return {"status": "ok", "deleted": total}
    finally:
        pass


@router.post("/movies/dead/restore")
async def restore_dead_movies(request: Request):
    data = await request.json()
    movie_ids = data.get("movie_ids", [])
    if not movie_ids:
        return JSONResponse(status_code=400, content={"error": "movie_ids required"})

    db = await get_db()
    try:
        placeholders = ",".join("?" for _ in movie_ids)
        rows = await db.execute(
            f"SELECT * FROM movies WHERE id IN ({placeholders}) AND dead = 1",
            movie_ids,
        )
        movies = await rows.fetchall()

        restored_strm = 0
        for m in movies:
            folder_name = _movie_folder_name(m)
            dead_folder = os.path.join(DEAD_DIR, folder_name)
            live_folder = os.path.join(STRM_OUTPUT_DIR, folder_name)
            if os.path.isdir(dead_folder):
                shutil.move(dead_folder, live_folder)
                restored_strm += 1
            elif not os.path.isdir(live_folder):
                # No dead folder to move — regenerate STRM files
                try:
                    await write_strm_for_movie(dict(m))
                    restored_strm += 1
                except Exception:
                    pass

        await db.execute(
            f"UPDATE movies SET dead = 0, dead_at = NULL, stream_dead = 0, stream_dead_count = 0, "
            f"catalog_refresh_note = NULL WHERE id IN ({placeholders})",
            movie_ids,
        )
        await db.commit()
        return {"status": "ok", "restored": len(movies), "strm_restored": restored_strm}
    finally:
        pass


@router.post("/movies/dead/restore-all")
async def restore_all_dead_movies():
    db = await get_db()
    try:
        rows = await db.execute("SELECT * FROM movies WHERE dead = 1")
        movies = await rows.fetchall()
        total = len(movies)
        if total == 0:
            return {"status": "ok", "restored": 0, "strm_restored": 0}

        restored_strm = 0
        failed = 0
        for m in movies:
            # One bad folder must not abort the whole bulk restore — that used to
            # 500 the request before the DB update ran, leaving nothing restored.
            try:
                folder_name = _movie_folder_name(m)
                dead_folder = os.path.join(DEAD_DIR, folder_name)
                live_folder = os.path.join(STRM_OUTPUT_DIR, folder_name)
                if os.path.isdir(live_folder):
                    # Already live (e.g. a duplicate row for the same title) — moving
                    # would nest the dead copy inside it, so just drop the dead copy.
                    if os.path.isdir(dead_folder):
                        shutil.rmtree(dead_folder, ignore_errors=True)
                elif os.path.isdir(dead_folder):
                    shutil.move(dead_folder, live_folder)
                    restored_strm += 1
                else:
                    await write_strm_for_movie(dict(m))
                    restored_strm += 1
            except Exception as e:
                failed += 1
                logger.warning("Restore-all: STRM restore failed for movie %s: %s", m["id"], e)

        await db.execute(
            "UPDATE movies SET dead = 0, dead_at = NULL, stream_dead = 0, stream_dead_count = 0, "
            "catalog_refresh_note = NULL WHERE dead = 1"
        )
        await db.commit()

        strm_count = _count_strm_folders()
        await db.execute("UPDATE sync_state SET active_strm_count = ? WHERE id = 1", (strm_count,))
        await db.commit()

        logger.info("Restored all %d dead movies (%d STRM folders restored, %d failed)", total, restored_strm, failed)
        return {"status": "ok", "restored": total, "strm_restored": restored_strm, "strm_failed": failed}
    finally:
        pass


@router.post("/movies/mark-dead")
async def mark_movies_dead(request: Request):
    data = await request.json()
    movie_ids = data.get("movie_ids", [])
    if not movie_ids:
        return JSONResponse(status_code=400, content={"error": "movie_ids required"})

    db = await get_db()
    try:
        placeholders = ",".join("?" for _ in movie_ids)
        rows = await db.execute(
            f"SELECT id, name, year, activated, strm_folder FROM movies WHERE id IN ({placeholders})",
            movie_ids,
        )
        movies = [dict(r) for r in await rows.fetchall()]

        all_ids = [m["id"] for m in movies]
        plex_removed = await _plex_remove_movies(all_ids)

        for m in movies:
            folder_name = _movie_folder_name(m)
            live_folder = os.path.join(STRM_OUTPUT_DIR, folder_name)
            dead_folder = os.path.join(DEAD_DIR, folder_name)
            if os.path.isdir(live_folder):
                os.makedirs(DEAD_DIR, exist_ok=True)
                shutil.move(live_folder, dead_folder)

        now = datetime.now(timezone.utc).isoformat()
        await db.execute(
            f"UPDATE movies SET dead = 1, dead_at = ?, activated = 0 WHERE id IN ({placeholders})",
            [now] + movie_ids,
        )
        strm_count = _count_strm_folders()
        await db.execute("UPDATE sync_state SET active_strm_count = ? WHERE id = 1", (strm_count,))
        await db.commit()
        logger.info("Marked %d movies dead, %d removed from Plex, %d STRM remaining", len(movies), plex_removed, strm_count)
        return {"status": "ok", "marked": len(movies), "plex_removed": plex_removed}
    finally:
        pass


@router.post("/movies/tmdb-search")
async def trigger_tmdb_search():
    """Manually trigger TMDB title search for movies missing TMDB IDs."""
    if not tmdb_local.has_credentials():
        return JSONResponse(status_code=400, content={"error": "TMDB API key not configured"})
    asyncio.create_task(_run_tmdb_search())
    return {"status": "started", "message": "TMDB title search started in background"}


@router.post("/movies/tmdb-search/reset")
async def reset_tmdb_search():
    """Reset tmdb_searched flag so failed lookups can be retried."""
    db = await get_db()
    result = await db.execute(
        "UPDATE movies SET tmdb_searched = 0 WHERE tmdb_searched = 1 AND (tmdb_id IS NULL OR tmdb_id = '')"
    )
    await db.commit()
    return {"status": "ok", "reset": result.rowcount}


async def _run_tmdb_search():
    db = await get_db()
    try:
        count_row = await db.execute(
            "SELECT COUNT(*) as cnt FROM movies WHERE (tmdb_id IS NULL OR tmdb_id = '') AND tmdb_searched = 0 AND name != '' "
            "AND COALESCE(tmdb_locked, 0) = 0"
        )
        total = (await count_row.fetchone())["cnt"]
        await db.execute(
            "UPDATE sync_state SET status = 'searching', message = ? WHERE id = 1",
            (f"TMDB search: looking up {total} movies...",),
        )
        await db.commit()
    finally:
        pass

    try:
        result = await search_tmdb_for_missing(batch_size=500)
        db = await get_db()
        await db.execute(
            "UPDATE sync_state SET status = 'idle', message = ? WHERE id = 1",
            (f"TMDB search complete: {result['found']} found, {result['not_found']} not found, {result['skipped']} skipped",),
        )
        await db.commit()
    except Exception as e:
        logger.error("TMDB search task failed: %s", e)
        db = await get_db()
        await db.execute(
            "UPDATE sync_state SET status = 'idle', message = ? WHERE id = 1",
            (f"TMDB search failed: {str(e)[:200]}",),
        )
        await db.commit()


@router.post("/movies/dead/scan")
async def trigger_dead_scan():
    asyncio.create_task(_run_dead_scan())
    return {"status": "started", "message": "Dead scan started (catalog + provider-info check)"}


async def _run_dead_scan():
    db = await get_db()
    try:
        await db.execute(
            "UPDATE sync_state SET status = 'detecting', message = 'Scanning for dead movies...' WHERE id = 1"
        )
        await db.commit()

        req_headers = {}
        if DISPATCHARR_API_KEY:
            req_headers["X-API-Key"] = DISPATCHARR_API_KEY

        live_ids = set()
        page = 1
        async with httpx.AsyncClient(timeout=30.0) as client:
            while True:
                if is_cancelled():
                    break
                resp = await client.get(
                    f"{DISPATCHARR_URL}/api/vod/movies/?page={page}&page_size=500",
                    headers=req_headers,
                )
                if resp.status_code != 200:
                    logger.error(f"Dead scan: Dispatcharr API error {resp.status_code}")
                    break
                data = resp.json()
                results = data.get("results", [])
                if not results:
                    break
                for m in results:
                    live_ids.add(m["id"])
                if not data.get("next"):
                    break
                page += 1
                await asyncio.sleep(0.05)

        if is_cancelled():
            if not _refresh_running:
                await db.execute(
                    "UPDATE sync_state SET status = 'idle', message = 'Dead scan cancelled' WHERE id = 1"
                )
                await db.commit()
            logger.info("Dead scan cancelled by user")
            return

        if not live_ids:
            await db.execute(
                "UPDATE sync_state SET status = 'error', message = 'Dead scan: could not fetch live VOD list' WHERE id = 1"
            )
            await db.commit()
            return

        await db.execute(
            "UPDATE sync_state SET message = ? WHERE id = 1",
            (f"Checking {len(live_ids)} live movies against catalog...",),
        )
        await db.commit()

        rows = await db.execute(
            "SELECT id, name, year, activated, strm_folder FROM movies WHERE dead = 0 AND name != ''"
        )
        catalog_movies = await rows.fetchall()

        # Provider-info validation for activated movies (Dispatcharr API only)
        activated_movies = [m for m in catalog_movies if m["activated"] and m["id"] in live_ids]
        provider_dead_ids = set()
        if activated_movies:
            await db.execute(
                "UPDATE sync_state SET message = ? WHERE id = 1",
                (f"Validating {len(activated_movies)} activated movies via provider-info...",),
            )
            await db.commit()
            for m in activated_movies:
                if is_cancelled():
                    break
                try:
                    url = f"{DISPATCHARR_URL}/api/vod/movies/{m['id']}/provider-info/"
                    pi_headers = dict(req_headers)
                    async with httpx.AsyncClient(timeout=10.0) as pi_client:
                        pi_resp = await pi_client.get(url, headers=pi_headers)
                        if pi_resp.status_code != 200:
                            provider_dead_ids.add(m["id"])
                            logger.warning("Dead scan: provider-info returned %d for movie %d (%s)", pi_resp.status_code, m["id"], m["name"])
                        else:
                            pi_data = pi_resp.json()
                            if not pi_data.get("stream_id"):
                                provider_dead_ids.add(m["id"])
                                logger.warning("Dead scan: no stream_id in provider-info for movie %d (%s)", m["id"], m["name"])
                except Exception as e:
                    logger.warning("Dead scan: provider-info check failed for movie %d: %s", m["id"], e)
                await asyncio.sleep(0.05)

        now = datetime.now(timezone.utc).isoformat()
        newly_dead = []
        dead_activated = []
        for m in catalog_movies:
            is_dead = m["id"] not in live_ids
            if not is_dead:
                stream_check = await db.execute(
                    "SELECT stream_dead FROM movies WHERE id = ?",
                    (m["id"],),
                )
                result = await stream_check.fetchone()
                is_dead = result and result["stream_dead"] == 1
            if not is_dead and m["id"] in provider_dead_ids:
                is_dead = True

            if is_dead:
                newly_dead.append(m)
                if m["activated"]:
                    dead_activated.append(m)

        if not newly_dead:
            if not _refresh_running:
                await db.execute(
                    "UPDATE sync_state SET status = 'idle', message = ? WHERE id = 1",
                    (f"Dead scan complete: all {len(catalog_movies)} catalog movies still live",),
                )
                await db.commit()
            logger.info(f"Dead scan: 0 dead out of {len(catalog_movies)}")
            return {"newly_dead": 0, "strm_moved": 0, "plex_removed": 0}

        dead_ids = [m["id"] for m in newly_dead]
        for did in dead_ids:
            await db.execute(
                "UPDATE movies SET dead = 1, dead_at = ?, activated = 0 WHERE id = ?",
                (now, did),
            )
        await db.commit()

        plex_removed = 0
        if dead_activated:
            plex_removed = await _plex_remove_movies([m["id"] for m in dead_activated])

        os.makedirs(DEAD_DIR, exist_ok=True)
        moved = 0
        for m in dead_activated:
            folder_name = _movie_folder_name(m)
            live_folder = os.path.join(STRM_OUTPUT_DIR, folder_name)
            dead_folder = os.path.join(DEAD_DIR, folder_name)
            if os.path.isdir(live_folder):
                shutil.move(live_folder, dead_folder)
                moved += 1

        strm_count = _count_strm_folders()
        await db.execute("UPDATE sync_state SET active_strm_count = ? WHERE id = 1", (strm_count,))
        await db.commit()

        msg = f"Dead scan: {len(newly_dead)} dead ({moved} STRM moved, {plex_removed} removed from Plex)"
        if not _refresh_running:
            await db.execute(
                "UPDATE sync_state SET status = 'idle', message = ? WHERE id = 1",
                (msg,),
            )
            await db.commit()
        logger.info(msg)
        return {"newly_dead": len(newly_dead), "strm_moved": moved, "plex_removed": plex_removed}
    except Exception as e:
        logger.error(f"Dead scan failed: {e}")
        await db.execute(
            "UPDATE sync_state SET status = 'error', message = ? WHERE id = 1",
            (str(e)[:500],),
        )
        await db.commit()
        raise
    finally:
        pass


async def _run_dead_scan_counted() -> dict:
    result = await _run_dead_scan()
    return result or {"newly_dead": 0, "strm_moved": 0, "plex_removed": 0}


async def _get_refresh_interval_hours() -> int:
    db = await get_db()
    try:
        row = await db.execute("SELECT refresh_interval_hours FROM sync_state WHERE id = 1")
        result = await row.fetchone()
        return result["refresh_interval_hours"] if result and result["refresh_interval_hours"] else 0
    except Exception:
        return 0
    finally:
        pass


async def start_dead_scan_scheduler():
    """Drives the Daily Run — wakes at 6:00 AM local time when enabled. (Name kept for compat; no longer runs dead scan.)"""
    while True:
        interval = await _get_refresh_interval_hours()
        if interval <= 0:
            await asyncio.sleep(300)
            continue

        now = datetime.now()
        next_run = now.replace(hour=6, minute=0, second=0, microsecond=0)
        if next_run <= now:
            next_run += timedelta(days=1)
        sleep_seconds = (next_run - now).total_seconds()
        await asyncio.sleep(min(sleep_seconds, 3600))
        if sleep_seconds > 3600:
            continue  # re-check hourly in case setting changed

        # Re-check setting didn't change during sleep, and we're actually at 6am
        interval = await _get_refresh_interval_hours()
        if interval <= 0 or datetime.now().hour != 6:
            continue

        if _refresh_running:
            logger.info("Daily run skipped — refresh already running")
            continue
        logger.info("Daily run starting (6:00 AM)...")
        await _run_scheduled_refresh_guarded()


LOG_ARCHIVE_INTERVAL = int(os.environ.get("LOG_ARCHIVE_INTERVAL", 4 * 3600))


async def start_log_archive_scheduler():
    while True:
        await asyncio.sleep(LOG_ARCHIVE_INTERVAL)
        try:
            archive_proxy_log()
            cleanup_old_archives()
        except Exception as e:
            logger.error(f"Log archive failed: {e}")


async def _set_status(status: str, message: str):
    db = await get_db()
    try:
        await db.execute(
            "UPDATE sync_state SET status = ?, message = ? WHERE id = 1",
            (status, message),
        )
        await db.commit()
    finally:
        pass


async def _enrich_from_provider_info(batch_size: int = 200, priority_only: bool = False, concurrency: int = 1):
    """Provider-info for movies not asked yet (new, or Dispatcharr data changed): new arrivals,
    then activated, then newest. Each call can reach the provider through Dispatcharr, so a movie
    is asked once and activation still fetches on demand. Fills bitrate, duration, genre,
    description, director, actors, country, container_extension, content_type, backdrop, poster."""
    db = await get_db()
    rows = await db.execute(
        "SELECT id FROM movies WHERE provider_info_at IS NULL AND name != '' "
        + f"AND {NOT_ADULT} " + ("AND enrich_priority = 1 " if priority_only else "")
        + "ORDER BY enrich_priority DESC, COALESCE(provider_info_tries, 0), activated DESC, id DESC LIMIT ?",
        (batch_size,),
    )
    movie_ids = [r["id"] for r in await rows.fetchall()]
    if not movie_ids:
        return 0

    limit = asyncio.Semaphore(concurrency)

    async def one(mid):
        async with limit:
            if enrich_worker.is_paused():
                return None
            return await _fetch_provider_info(mid)

    results = await asyncio.gather(*(one(m) for m in movie_ids))
    return sum(1 for r in results if r)


async def _run_scheduled_refresh():
    """Daily run cycle: dump regen → categories → catalog refresh → apply mapping → provider-info enrichment → TMDB title search (titles without a TMDB ID, each tried once) → TMDB enrichment (local library first) → activated stream_id update → language detection (new movies only, background).
    NO dead scan. Data comes from the Dispatcharr API and TMDB (local library first); provider-info
    is the only step that can reach a provider, and it only asks movies not asked before."""
    import time
    start = time.time()
    report = []

    try:
        # 1. Dump regen
        await _set_status("refreshing", "Daily run: regenerating stream dumps...")
        dump_stale = False
        try:
            ok = await _trigger_dump_regen()
            if ok:
                report.append("Dump regen: OK")
            else:
                dump_stale = True
                report.append(
                    "Dump regen: TIMED OUT — WARNING: categories/catalog/stream mapping below "
                    "used a STALE dump (host cron may be broken, check /var/log/vod-bridge-dump.log on .94)"
                )
        except Exception as e:
            dump_stale = True
            report.append(f"Dump regen: FAILED ({e}) — WARNING: steps below used a STALE dump")

        # 2. Categories
        await _set_status("refreshing", "Daily run: reloading categories...")
        try:
            cat_result = await _load_categories_counted()
            report.append(f"Categories: {cat_result['categories']} categories, {cat_result['mappings']} mappings, {cat_result['providers']} providers")
        except Exception as e:
            report.append(f"Categories: FAILED ({e})")

        # 3. Catalog refresh (Dispatcharr API only)
        await _set_status("refreshing", "Daily run: syncing catalog from Dispatcharr...")
        try:
            had = await last_change.ids("movies")
            synced, total, uuid_changes, removed = await _run_catalog_refresh_counted()
            await last_change.record("movies", had)
            parts = [f"{synced} new or changed, {total} total"]
            if uuid_changes:
                parts.append(f"{uuid_changes} UUID changes")
            if removed:
                parts.append(f"{removed} removed (gone from Dispatcharr or deselected)")
            report.append(f"Catalog: {', '.join(parts)}")
        except Exception as e:
            report.append(f"Catalog: FAILED ({e})")

        # 4. Stream mapping
        await _set_status("refreshing", "Daily run: applying stream mapping...")
        try:
            mapped = await apply_stream_mapping_to_db()
            report.append(f"Stream mapping: {mapped} updated")
        except Exception as e:
            report.append(f"Stream mapping: FAILED ({e})")

        # 5. Provider details are filled by the background worker (enrich_worker), not here
        enrich_worker.resume()
        report.append("Provider-info enrichment: runs in the background")

        # 5a. TMDB title search — titles without a TMDB ID, each searched once (local library first),
        # before enrichment so a found ID is enriched and language-tagged in this same run
        if tmdb_local.has_credentials():
            await _set_status("refreshing", "Daily run: searching TMDB for titles without a TMDB ID...")
            try:
                ts = await search_tmdb_for_missing(batch_size=2000)
                report.append(f"TMDB title search: {ts['found']} found, {ts['not_found']} not found, "
                              f"{ts['skipped']} skipped")
            except Exception as e:
                report.append(f"TMDB title search: FAILED ({e})")

        # 5b. TMDB enrichment — local TMDB library first, TMDB only on a miss
        if tmdb_local.has_credentials():
            await _set_status("refreshing", "Daily run: enriching metadata from TMDB...")
            try:
                te = await enrich_from_tmdb()
                report.append(f"TMDB enrichment: {te['enriched']} checked, {te['changed']} changed, "
                              f"{te['nfo_rewritten']} NFOs rewritten, {te['store_refreshed']} refreshed in the "
                              f"TMDB library, {te['remaining']} still pending")
                report.append(f"TMDB sources: {te['local']} answered from the local TMDB library "
                              f"({te['local_changed']} changed), {te['api']} needed a TMDB API call "
                              f"({te['api_changed']} changed), {te['not_found']} not found on TMDB")
                if te["fields"]:
                    labels = {"name": "title", "genre": "genre", "description": "description", "poster_url": "poster",
                              "imdb_id": "IMDb ID", "cast_info": "cast", "year": "year",
                              "duration_seconds": "runtime"}
                    report.append("TMDB changes: " + ", ".join(
                        f"{labels.get(k, k)} {n}" for k, n in sorted(te["fields"].items(), key=lambda kv: -kv[1])))
            except Exception as e:
                report.append(f"TMDB enrichment: FAILED ({e})")

        # 5c. Series TMDB titles/posters — Dispatcharr never renames a series after import
        if tmdb_local.has_credentials():
            await _set_status("refreshing", "Daily run: enriching series from TMDB...")
            try:
                se = await enrich_series_from_tmdb()
                report.append(f"Series TMDB enrichment: {se['enriched']} checked, {se['changed']} changed, "
                              f"{se['nfo_rewritten']} NFOs rewritten, {se['not_found']} not found, "
                              f"{se['remaining']} still pending")
            except Exception as e:
                report.append(f"Series TMDB enrichment: FAILED ({e})")

        # 5d. Series Watch List: new episodes for shows already active (Dispatcharr cache + TMDB only)
        await _set_status("refreshing", "Daily run: checking active series for new episodes...")
        try:
            import series_watch
            wr = await series_watch.run_watch()
            if wr.get("status") == "ok":
                report.append(f"Series watch: {wr['checked']} shows checked, {wr['auto_added']} new episodes queued, "
                              f"{wr['notified']} to review, {wr['new_seasons']} new seasons")
        except Exception as e:
            report.append(f"Series watch: FAILED ({e})")

        # 6. Activated stream_id refresh (DB only, no provider calls)
        await _set_status("refreshing", "Daily run: checking activated movies for stream_id changes...")
        try:
            updated = await _refresh_activated_stream_ids()
            report.append(f"Activated refresh: {updated} stream_ids changed")
        except Exception as e:
            report.append(f"Activated refresh: FAILED ({e})")

        # 7. Plex presence — Plex API only, marks titles already in a Plex library
        if plex_libraries.configured():
            try:
                pr = await plex_presence.scan()
                report.append(f"Plex presence: {pr['movies_marked']} movies, {pr['series_marked']} series, "
                              f"{pr['episodes_marked']} episodes already in Plex")
            except Exception as e:
                report.append(f"Plex presence: FAILED ({plex_libraries.describe_error(e)})")
            # 7b. Plex mounts: can Plex still read the bridge folders it mounted?
            try:
                report.append(plex_mounts.summary(await plex_mounts.check()))
            except Exception as e:
                report.append(f"Plex mounts: FAILED ({e})")

        # 8. Language detection — new movies only (missing language tag), background, TMDB API only
        if tmdb_local.has_credentials():
            asyncio.create_task(_bulk_detect_languages())
            report.append("Language detection: started in background (new movies only)")

        import json as _json
        elapsed = int(time.time() - start)
        now_local = datetime.now().strftime("%b %d, %Y %I:%M %p")
        new_entry = {"date": now_local, "elapsed": elapsed, "steps": report}

        db = await get_db()
        try:
            row = await db.execute("SELECT last_refresh_report FROM sync_state WHERE id = 1")
            result = await row.fetchone()
            raw = result["last_refresh_report"] if result else ""
            try:
                archive = _json.loads(raw) if raw and raw.startswith("[") else []
            except Exception:
                archive = []
            archive.insert(0, new_entry)
            archive = archive[:10]
            await db.execute(
                "UPDATE sync_state SET status = 'idle', message = 'Refresh complete', "
                "last_scheduled_refresh = ?, last_refresh_report = ? WHERE id = 1",
                (datetime.now(timezone.utc).isoformat(), _json.dumps(archive)),
            )
            await db.commit()
        finally:
            pass

        logger.info("Scheduled catalog refresh complete (%ds): %s", elapsed, "; ".join(report))

    except Exception as e:
        logger.error("Scheduled refresh crashed: %s", e)
        await _set_status("idle", f"Refresh failed: {e}")


_uuid_change_counter = 0


async def _wanted_movie_ids(db) -> set | None:
    """Movie ids covered by the selected categories/providers, per the dumps.

    None means the selection can't be resolved (nothing selected, or no dump),
    and callers must not prune in that case.
    """
    import json as _json
    sel_cat_rows = await db.execute("SELECT category_id FROM selected_categories WHERE enabled = 1")
    selected_cats = {r["category_id"] for r in await sel_cat_rows.fetchall()}
    if not selected_cats or not os.path.exists(CATEGORY_MAPPING_FILE):
        return None
    with open(CATEGORY_MAPPING_FILE) as f:
        dump_cats = _json.load(f)
    wanted = set()
    for dc in dump_cats:
        if dc["id"] in selected_cats:
            wanted.update(dc.get("movie_ids", []))

    # Filter by selected providers (skip if all providers selected)
    sel_acct_rows = await db.execute("SELECT account_id FROM selected_accounts WHERE enabled = 1")
    selected_accts = {r["account_id"] for r in await sel_acct_rows.fetchall()}
    if selected_accts and wanted:
        all_acct_rows = await db.execute("SELECT id FROM m3u_accounts")
        all_acct_ids = {r["id"] for r in await all_acct_rows.fetchall()}
        if not selected_accts >= all_acct_ids and os.path.exists(STREAM_MAPPING_FILE):
            with open(STREAM_MAPPING_FILE) as f:
                stream_map = _json.load(f)
            provider_movie_ids = set()
            for mid_str, info in stream_map.items():
                entries = info if isinstance(info, list) else [info]
                if any(e.get("account_id") in selected_accts for e in entries):
                    provider_movie_ids.add(int(mid_str))
            before = len(wanted)
            wanted &= provider_movie_ids
            logger.info(f"Selection: provider filter {before} -> {len(wanted)} movies")
    return wanted


async def _selection(db) -> tuple[str, str | None]:
    """The selected categories/providers, and what they were at the last prune."""
    cats = await db.execute("SELECT category_id FROM selected_categories WHERE enabled = 1 ORDER BY category_id")
    cats = [r["category_id"] for r in await cats.fetchall()]
    accts = await db.execute("SELECT account_id FROM selected_accounts WHERE enabled = 1 ORDER BY account_id")
    accts = [r["account_id"] for r in await accts.fetchall()]
    row = await (await db.execute("SELECT value FROM app_settings WHERE key = 'CATALOG_SELECTION'")).fetchone()
    return f"{cats}|{accts}", row["value"] if row else None


async def _selection_changed(db) -> bool:
    """True once after the user changes which categories/providers are selected."""
    value, last = await _selection(db)
    if value != last:
        await db.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES ('CATALOG_SELECTION', ?)", (value,))
        await db.commit()
    return last is not None and value != last


async def _prune_unselected_movies(db, manual: bool = False) -> int:
    """Remove movies outside the current category/provider selection (Plex, STRM, DB rows)."""
    selection_changed = await _selection_changed(db)
    wanted = await _wanted_movie_ids(db)
    if not wanted:
        # An empty result is far more likely a bad dump than a real "remove everything".
        return 0
    rows = await db.execute("SELECT id, name, year, strm_folder, activated, missing_since FROM movies")
    snapshot_at = os.path.getmtime(CATEGORY_MAPPING_FILE)
    stale, mark, clear, warning = removals.plan_removals(
        [dict(r) for r in await rows.fetchall()], wanted, snapshot_at,
        guarded=not (manual or selection_changed))
    await removals.apply_marks(db, "movies", mark, clear, snapshot_at)
    if warning:
        logger.warning("Movie sync: %s", warning)
        await _append_sync_message(f". WARNING: {warning}")
    if not stale:
        return 0

    activated = [m for m in stale if m["activated"]]
    if activated:
        await _plex_remove_movies([m["id"] for m in activated])
        _remove_strm_folders(activated)

    ids = [m["id"] for m in stale]
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        ph = ",".join("?" for _ in chunk)
        await db.execute(f"DELETE FROM movie_categories WHERE movie_id IN ({ph})", chunk)
        await db.execute(f"DELETE FROM movies WHERE id IN ({ph})", chunk)

    total_row = await db.execute("SELECT COUNT(*) as cnt FROM movies")
    total = (await total_row.fetchone())["cnt"]
    await db.execute(
        "UPDATE sync_state SET total_movies = ?, active_strm_count = ? WHERE id = 1",
        (total, _count_strm_folders()),
    )
    await db.commit()
    logger.info("Pruned %d movies outside the selected categories/providers (%d were activated)",
                len(stale), len(activated))
    return len(stale)


async def _append_sync_message(suffix: str):
    db = await get_db()
    row = await db.execute("SELECT message FROM sync_state WHERE id = 1")
    result = await row.fetchone()
    await db.execute("UPDATE sync_state SET message = ? WHERE id = 1",
                     (f"{(result['message'] if result else '') or ''}{suffix}",))
    await db.commit()


async def _run_catalog_refresh():
    """Re-scrape full VOD catalog from Dispatcharr to pick up new/changed movies."""
    synced, total, uuid_changes, removed = await _run_catalog_refresh_counted()
    return synced


async def _run_catalog_refresh_counted() -> tuple[int, int, int, int]:
    """Two-phase catalog refresh: update existing movies, then discover new ones in selected categories."""
    import json as _json
    global _uuid_change_counter
    _uuid_change_counter = 0

    db = await get_db()

    # --- Phase 0: Drop movies outside the current selection ---
    pruned = await _prune_unselected_movies(db)

    # --- Phase 1: Refresh existing catalog movies ---
    rows = await db.execute("SELECT id, name, year, activated, dead, strm_folder FROM movies WHERE name != ''")
    existing_movies = {r["id"]: dict(r) for r in await rows.fetchall()}
    existing_ids = list(existing_movies.keys())
    existing_id_set = set(existing_ids)
    total_target = len(existing_ids)

    await db.execute(
        "UPDATE sync_state SET status = 'scraping', message = ? WHERE id = 1",
        (f"Catalog refresh: updating 0/{total_target} existing movies...",),
    )
    await db.commit()

    # --- Phase 2 targets: movies in selected categories/providers we don't have yet ---
    cat_movie_ids = await _wanted_movie_ids(db)
    new_movie_ids = (cat_movie_ids - existing_id_set) if cat_movie_ids is not None else set()
    if cat_movie_ids is None:
        logger.info("Catalog refresh: no selected categories, skipping new movie discovery")
    elif new_movie_ids:
        logger.info(f"Catalog refresh: {len(new_movie_ids)} new movies found in selected categories")

    async def progress(msg):
        await db.execute("UPDATE sync_state SET message = ? WHERE id = 1", (f"Catalog refresh: {msg}",))
        await db.commit()

    # One pass over Dispatcharr's catalog covers both the existing and the new movies.
    # Ids outside the selection are the prune's business (it may be holding them on purpose).
    keep = existing_id_set if cat_movie_ids is None else existing_id_set & cat_movie_ids
    found, gone, failed = await fetch_movies(keep | new_movie_ids, progress)

    total_updated = 0
    removed = 0
    for movie_id in existing_ids:
        if is_cancelled():
            break
        movie_row = existing_movies[movie_id]
        if movie_id in found:
            if movie_row["dead"]:
                await db.execute(
                    "UPDATE movies SET catalog_refresh_note = ? WHERE id = ?",
                    ("Provider data refreshed — this may have been a temporary issue. Try restoring.", movie_id),
                )
        elif movie_id in gone:
            # Movie no longer exists in Dispatcharr's VOD catalog at all — remove entirely.
            if movie_row["activated"]:
                await _plex_remove_movies([movie_id])
                _remove_strm_folders([movie_row])
            await db.execute("DELETE FROM movies WHERE id = ?", (movie_id,))
            removed += 1
            logger.info(f"Catalog refresh: movie {movie_id} ({movie_row['name']}) no longer in Dispatcharr — removed from catalog")

    if not is_cancelled():
        changed = await upsert_changed_movies(db, found.values(), upsert=_upsert_movie_from_api, progress=progress)
        total_updated = len(set(changed) & existing_id_set)
        new_added = len(set(changed) - existing_id_set)
        if new_added:
            logger.info(f"Catalog refresh: added {new_added} new movies")

    await db.commit()
    if removed:
        strm_count = _count_strm_folders()
        await db.execute("UPDATE sync_state SET active_strm_count = ? WHERE id = 1", (strm_count,))
        await db.commit()

    # --- Final counts ---
    count_row = await db.execute("SELECT COUNT(*) as cnt FROM movies WHERE name != ''")
    count = (await count_row.fetchone())["cnt"]
    status = "cancelled" if is_cancelled() else "complete"
    parts = [f"{total_updated}/{total_target} updated"]
    if pruned:
        parts.append(f"{pruned} removed (category/provider deselected)")
    if removed:
        parts.append(f"{removed} removed (no longer in Dispatcharr)")
    if failed:
        parts.append(f"{failed} failed")
    if new_added:
        parts.append(f"{new_added} new")
    parts.append(f"{count} total")
    msg = f"Catalog refresh {status}: {', '.join(parts)}"
    if _refresh_running:
        await db.execute(
            "UPDATE sync_state SET total_movies = ?, message = ? WHERE id = 1",
            (count, msg),
        )
    else:
        await db.execute(
            "UPDATE sync_state SET total_movies = ?, status = 'idle', message = ? WHERE id = 1",
            (count, msg),
        )
    await db.commit()
    logger.info(f"Catalog refresh {status}: {', '.join(parts)}")

    return total_updated + new_added, count, _uuid_change_counter, removed + pruned


async def _upsert_movie_from_api(db, movie):
    """Insert or update a movie from Dispatcharr API response."""
    if await _upsert_movie(db, movie):
        global _uuid_change_counter
        _uuid_change_counter += 1


# --- Series / Episode routes (Part 2) ---

_series_cat_mapping_mtime = 0.0
_series_cat_mapping_lock = asyncio.Lock()


async def _refresh_series_provider_categories():
    """Reload provider series categories from the host dump whenever the file changes."""
    try:
        mtime = os.path.getmtime(SERIES_CATEGORY_MAPPING_FILE)
    except OSError:
        return
    if mtime == _series_cat_mapping_mtime:
        return
    # The Series tab fires several requests at once; only one may rebuild the tables.
    async with _series_cat_mapping_lock:
        if mtime != _series_cat_mapping_mtime:
            await _load_series_provider_categories(mtime)


async def _load_series_provider_categories(mtime: float):
    global _series_cat_mapping_mtime
    import json as _json

    try:
        with open(SERIES_CATEGORY_MAPPING_FILE) as f:
            categories = _json.load(f)
    except Exception as e:
        logger.warning(f"Could not read series category mapping: {e}")
        return

    db = await get_db()
    await db.execute("DELETE FROM series_provider_category_map")
    await db.execute("DELETE FROM series_provider_categories")
    await db.executemany(
        "INSERT INTO series_provider_categories (id, name) VALUES (?, ?)",
        [(c["id"], c["name"]) for c in categories],
    )
    await db.executemany(
        "INSERT OR IGNORE INTO series_provider_category_map (series_id, category_id) VALUES (?, ?)",
        [(sid, c["id"]) for c in categories for sid in c.get("series_ids", [])],
    )
    await db.commit()
    _series_cat_mapping_mtime = mtime
    logger.info(f"Loaded {len(categories)} provider series categories")


@router.get("/series/provider-categories")
async def list_series_provider_categories():
    await _refresh_series_provider_categories()
    db = await get_db()
    rows = await db.execute(
        "SELECT c.id, c.name, COUNT(s.id) as series_count "
        "FROM series_provider_categories c "
        "JOIN series_provider_category_map m ON m.category_id = c.id "
        "JOIN series s ON s.id = m.series_id AND s.name != '' "
        "GROUP BY c.id ORDER BY c.name"
    )
    return {"results": [dict(r) for r in await rows.fetchall()]}


@router.get("/series")
async def list_series(
    page: int = 1,
    page_size: int = 20,
    search: str = "",
    category_id: int = 0,
    provider_category_id: int = 0,
    activated_only: bool = False,
    activated: str = "",
):
    db = await get_db()
    offset = (page - 1) * page_size
    conditions = ["s.name != ''"]
    params = []

    if search:
        conditions.append("s.name LIKE ?")
        params.append(f"%{search}%")

    if category_id:
        conditions.append("s.category_id = ?")
        params.append(category_id)

    await _refresh_series_provider_categories()
    if provider_category_id:
        conditions.append("s.id IN (SELECT series_id FROM series_provider_category_map WHERE category_id = ?)")
        params.append(provider_category_id)

    if activated_only or activated == "1":
        conditions.append("s.id IN (SELECT series_id FROM episodes WHERE activated = 1)")
    elif activated == "0":
        conditions.append("s.id NOT IN (SELECT series_id FROM episodes WHERE activated = 1)")

    where = " AND ".join(conditions)

    count_row = await db.execute(f"SELECT COUNT(*) as cnt FROM series s WHERE {where}", params)
    count = (await count_row.fetchone())["cnt"]

    rows = await db.execute(
        f"SELECT s.*, "
        f"(SELECT COUNT(*) FROM episodes e WHERE e.series_id = s.id AND e.activated = 1) as activated_episode_count "
        f"FROM series s WHERE {where} ORDER BY s.name LIMIT ? OFFSET ?",
        params + [page_size, offset],
    )
    series = [dict(r) for r in await rows.fetchall()]
    return {"count": count, "page": page, "page_size": page_size, "results": series}


@router.get("/series/{series_id}/seasons")
async def get_series_seasons(series_id: int):
    db = await get_db()
    rows = await db.execute(
        "SELECT season_number, COUNT(*) as episode_count, "
        "SUM(CASE WHEN activated = 1 THEN 1 ELSE 0 END) as activated_count "
        "FROM episodes WHERE series_id = ? GROUP BY season_number ORDER BY season_number",
        (series_id,),
    )
    seasons = [dict(r) for r in await rows.fetchall()]
    if not seasons:
        return {"series_id": series_id, "episodes_fetched": False, "seasons": []}
    return {"series_id": series_id, "episodes_fetched": True, "seasons": seasons}


@router.get("/series/{series_id}/episodes")
async def get_series_episodes_list(series_id: int, season: int = 0):
    db = await get_db()
    if season:
        rows = await db.execute(
            "SELECT * FROM episodes WHERE series_id = ? AND season_number = ? ORDER BY episode_number",
            (series_id, season),
        )
    else:
        rows = await db.execute(
            "SELECT * FROM episodes WHERE series_id = ? ORDER BY season_number, episode_number",
            (series_id,),
        )
    episodes = [dict(r) for r in await rows.fetchall()]
    return {"series_id": series_id, "results": episodes}


@router.post("/series/{series_id}/fetch-episodes")
async def fetch_series_episodes_route(series_id: int, request: Request):
    body = await request.json() if request.headers.get("content-length", "0") != "0" else {}
    force_refresh = bool(body.get("force_refresh", False))
    relation_id = body.get("relation_id")
    result = await fetch_series_episodes(series_id, force_refresh=force_refresh, relation_id=relation_id)
    return result


@router.get("/plex/mounts")
async def plex_mounts_status():
    """Last result of the check that Plex can read the bridge folders (see plex_mounts.py)."""
    return plex_mounts.status()


@router.post("/plex/mounts/check")
async def plex_mounts_check():
    await plex_mounts.check()
    return plex_mounts.status()


@router.post("/plex/scan-presence")
async def plex_scan_presence():
    if not plex_libraries.configured():
        return JSONResponse({"error": "Plex URL/token not configured"}, status_code=400)
    try:
        return await plex_presence.scan()
    except Exception as e:
        logger.warning("Plex presence scan failed: %s", plex_libraries.describe_error(e))
        return JSONResponse({"error": plex_libraries.describe_error(e)}, status_code=502)


@router.get("/plex/library-totals")
async def plex_library_totals():
    return await plex_presence.get_totals()


def _count_series_strm_files() -> int:
    if not os.path.exists(STRM_SERIES_OUTPUT_DIR):
        return 0
    return sum(1 for _, _, files in os.walk(STRM_SERIES_OUTPUT_DIR)
               for f in files if f.endswith((".strm", ".nfo")) and f != "tvshow.nfo")


@router.get("/series/activated-count")
async def series_activated_count():
    db = await get_db()
    row = await db.execute(
        "SELECT COUNT(DISTINCT series_id) as series, COUNT(*) as episodes FROM episodes WHERE activated = 1"
    )
    r = await row.fetchone()
    cat = await (await db.execute("SELECT COUNT(*) FROM series WHERE name != ''")).fetchone()
    return {"series": r["series"], "episodes": r["episodes"], "catalog": cat[0],
            "strm_files": _count_series_strm_files()}


@router.get("/movie-categories")
async def list_movie_categories():
    db = await get_db()
    rows = await db.execute(
        "SELECT c.*, (SELECT COUNT(*) FROM movies m WHERE m.category_id = c.id AND m.activated = 1) as active_count, "
        "(SELECT GROUP_CONCAT(vod_category_id) FROM user_movie_category_sources s WHERE s.user_category_id = c.id) as sources "
        "FROM user_movie_categories c ORDER BY c.name"
    )
    results = []
    for r in await rows.fetchall():
        d = dict(r)
        d["sources"] = [int(x) for x in (d["sources"] or "").split(",") if x]
        results.append(d)
    default_row = await db.execute(
        "SELECT COUNT(*) FROM movies WHERE activated = 1 AND (category_id IS NULL OR "
        "category_id NOT IN (SELECT id FROM user_movie_categories))"
    )
    return {"results": results, "mount_root": PLEX_MOVIE_CATEGORY_MOUNT_ROOT,
            "default": {"active_count": (await default_row.fetchone())[0], "plex_library_section": PLEX_LIBRARY_ID}}


@router.get("/plex/movie-libraries")
async def list_plex_movie_libraries():
    if not plex_libraries.configured():
        return {"configured": False, "results": []}
    try:
        return {"configured": True, "mount_root": PLEX_MOVIE_CATEGORY_MOUNT_ROOT,
                "results": await plex_libraries.list_sections("movie")}
    except Exception as e:
        return JSONResponse(status_code=502, content={"error": f"Plex unreachable: {e}"})


async def _set_movie_sources(db, category_id: int, sources):
    await db.execute("DELETE FROM user_movie_category_sources WHERE user_category_id = ?", (category_id,))
    for vod_id in {int(s) for s in sources or []}:
        # A provider category feeds one user category at most.
        await db.execute("DELETE FROM user_movie_category_sources WHERE vod_category_id = ?", (vod_id,))
        await db.execute("INSERT INTO user_movie_category_sources (user_category_id, vod_category_id) VALUES (?, ?)",
                         (category_id, vod_id))


async def _set_movie_category(db, movie_ids: list[int], choice, where: str) -> str:
    """Point movie_ids (those matching `where`) at a category. choice: "auto" (from their
    provider categories, else Default), a category id, or empty/0 for Default. Returns an error or ""."""
    if not movie_ids:
        return ""
    placeholders = ",".join("?" for _ in movie_ids)
    where = f"id IN ({placeholders}) AND {where}"
    if choice == "auto":
        await db.execute(
            "UPDATE movies SET category_id = (SELECT s.user_category_id FROM movie_categories mc "
            "JOIN user_movie_category_sources s ON s.vod_category_id = mc.category_id "
            "WHERE mc.movie_id = movies.id ORDER BY s.user_category_id LIMIT 1) WHERE " + where,
            movie_ids,
        )
    else:
        category_id = None if choice in (None, "", 0, "0", "default") else int(choice)
        if category_id is not None:
            row = await db.execute("SELECT id FROM user_movie_categories WHERE id = ?", (category_id,))
            if not await row.fetchone():
                return "Category not found"
        await db.execute("UPDATE movies SET category_id = ? WHERE " + where, [category_id] + movie_ids)
    await db.commit()
    return ""


@router.post("/movie-categories")
async def create_movie_category(request: Request):
    body = await request.json()
    name = (body.get("name") or "").strip()
    strm_folder = _clean_strm_folder(body.get("strm_folder") or name)
    if not name or not strm_folder:
        return JSONResponse(status_code=400, content={"error": "name is required"})

    db = await get_db()
    dup = await db.execute("SELECT id FROM user_movie_categories WHERE strm_folder = ?", (strm_folder,))
    if await dup.fetchone():
        return JSONResponse(status_code=400, content={"error": f"Folder '{strm_folder}' is already used by another category"})

    section, created, warning = await _attach_category_to_plex(
        name, strm_folder, body.get("plex_library_section", 999), kind="movie")
    cursor = await db.execute(
        "INSERT INTO user_movie_categories (name, strm_folder, plex_library_section, plex_library_created) VALUES (?, ?, ?, ?)",
        (name, strm_folder, section, created),
    )
    await _set_movie_sources(db, cursor.lastrowid, body.get("sources"))
    await db.commit()
    return {"id": cursor.lastrowid, "name": name, "strm_folder": strm_folder,
            "plex_library_section": section, "warning": warning}


@router.put("/movie-categories/{category_id}")
async def update_movie_category(category_id: int, request: Request):
    body = await request.json()
    db = await get_db()
    row = await db.execute("SELECT * FROM user_movie_categories WHERE id = ?", (category_id,))
    existing = await row.fetchone()
    if not existing:
        return JSONResponse(status_code=404, content={"error": "Category not found"})

    name = (body.get("name") or existing["name"]).strip()
    strm_folder = _clean_strm_folder(body.get("strm_folder", existing["strm_folder"])) or existing["strm_folder"]
    requested_section = body.get("plex_library_section", existing["plex_library_section"])
    section, created, warning = existing["plex_library_section"], existing["plex_library_created"], ""

    if strm_folder != existing["strm_folder"]:
        dup = await db.execute("SELECT id FROM user_movie_categories WHERE strm_folder = ? AND id != ?",
                               (strm_folder, category_id))
        if await dup.fetchone():
            return JSONResponse(status_code=400, content={"error": f"Folder '{strm_folder}' is already used by another category"})
    if strm_folder != existing["strm_folder"] or str(requested_section) != str(existing["plex_library_section"]):
        warning = await _detach_category_from_plex(existing, kind="movie")
        section, created, attach_warning = await _attach_category_to_plex(
            name, strm_folder, requested_section, kind="movie", category_id=category_id)
        warning = warning or attach_warning

    await db.execute(
        "UPDATE user_movie_categories SET name = ?, strm_folder = ?, plex_library_section = ?, plex_library_created = ? WHERE id = ?",
        (name, strm_folder, section, created, category_id),
    )
    if "sources" in body:
        await _set_movie_sources(db, category_id, body["sources"])
    await db.commit()
    return {"id": category_id, "name": name, "strm_folder": strm_folder,
            "plex_library_section": section, "warning": warning}


@router.delete("/movie-categories/{category_id}")
async def delete_movie_category(category_id: int):
    db = await get_db()
    count_row = await db.execute("SELECT COUNT(*) FROM movies WHERE category_id = ? AND activated = 1", (category_id,))
    in_use = (await count_row.fetchone())[0]
    if in_use > 0:
        return JSONResponse(status_code=400, content={
            "error": f"Cannot delete category: {in_use} active movies are in it. Move or deactivate them first."})
    row = await db.execute("SELECT * FROM user_movie_categories WHERE id = ?", (category_id,))
    cat = await row.fetchone()
    if not cat:
        return JSONResponse(status_code=404, content={"error": "Category not found"})

    warning = await _detach_category_from_plex(cat, kind="movie")
    # Inactive movies that were in it go back to Default.
    await db.execute("UPDATE movies SET category_id = NULL WHERE category_id = ?", (category_id,))
    await db.execute("DELETE FROM user_movie_category_sources WHERE user_category_id = ?", (category_id,))
    await db.execute("DELETE FROM user_movie_categories WHERE id = ?", (category_id,))
    await db.commit()
    return {"deleted": category_id, "warning": warning}


@router.post("/movie-categories/assign")
async def assign_movie_category(request: Request):
    """Move movies to another category. Active ones leave their old Plex library and the new one is scanned."""
    body = await request.json()
    movie_ids = [int(i) for i in body.get("movie_ids", [])]
    if not movie_ids:
        return JSONResponse(status_code=400, content={"error": "movie_ids required"})
    db = await get_db()
    placeholders = ",".join("?" for _ in movie_ids)
    before = {r[0]: r[1] for r in await (await db.execute(
        f"SELECT id, category_id FROM movies WHERE id IN ({placeholders}) AND activated = 1", movie_ids)).fetchall()}

    err = await _set_movie_category(db, movie_ids, body.get("category"), "1 = 1")
    if err:
        return JSONResponse(status_code=400, content={"error": err})

    after = {r[0]: r[1] for r in await (await db.execute(
        f"SELECT id, category_id FROM movies WHERE id IN ({placeholders}) AND activated = 1", movie_ids)).fetchall()}
    moved = [mid for mid in after if after[mid] != before.get(mid)]
    if moved:
        await _plex_remove_movies(moved)
        await _plex_scan_movie_sections(moved)
    return {"status": "ok", "updated": len(movie_ids), "moved": len(moved)}


async def _other_categories(kind: str, strm_folder: str, category_id=None) -> list:
    """(name, folder as Plex sees it, linked section) for every other category of this kind."""
    table = "user_movie_categories" if kind == "movie" else "series_categories"
    db = await get_db()
    rows = await (await db.execute(f"SELECT * FROM {table}")).fetchall()
    return [(c["name"], plex_libraries.category_location(c["strm_folder"], kind), c["plex_library_section"])
            for c in rows if c["strm_folder"] != strm_folder and c["id"] != category_id]


async def _sync_category_folders(kind: str):
    if not plex_libraries.configured():
        return JSONResponse(status_code=400, content={"error": "Plex is not configured"})
    table = "user_movie_categories" if kind == "movie" else "series_categories"
    db = await get_db()
    rows = await (await db.execute(f"SELECT * FROM {table}")).fetchall()
    names = {plex_libraries.category_location(c["strm_folder"], kind): c["name"] for c in rows}
    added, errors, notes = [], [], []
    for cat in rows:
        if kind == "show":
            os.makedirs(os.path.join(STRM_SERIES_OUTPUT_DIR, cat["strm_folder"]), exist_ok=True)
        if cat["plex_library_section"] in (None, 999):
            continue
        try:
            paths, note = await plex_libraries.link_category(
                cat["plex_library_section"], plex_libraries.category_location(cat["strm_folder"], kind),
                kind, await _other_categories(kind, cat["strm_folder"]))
            added += [names.get(p, p) for p in paths]
            if note and note not in notes:
                notes.append(note)
        except Exception as e:
            errors.append(f"{cat['name']}: {plex_libraries.describe_error(e)}")
    return {"added": added, "errors": errors, "notes": notes}


@router.post("/movie-categories/sync-plex")
async def sync_movie_categories_to_plex():
    """Make sure every linked movie category's folder is a location on its Plex library."""
    return await _sync_category_folders("movie")


@router.get("/series/categories")
async def list_series_categories():
    db = await get_db()
    rows = await db.execute(
        "SELECT c.*, (SELECT COUNT(*) FROM series s WHERE s.category_id = c.id) as series_count, "
        "(SELECT COUNT(DISTINCT e.series_id) FROM episodes e JOIN series s ON s.id = e.series_id "
        " WHERE s.category_id = c.id AND e.activated = 1) as active_series_count, "
        "(SELECT COUNT(*) FROM episodes e JOIN series s ON s.id = e.series_id "
        " WHERE s.category_id = c.id AND e.activated = 1) as active_episode_count "
        "FROM series_categories c ORDER BY c.name"
    )
    return {"results": [dict(r) for r in await rows.fetchall()]}


@router.get("/plex/series-libraries")
async def list_plex_series_libraries():
    if not plex_libraries.configured():
        return {"configured": False, "results": []}
    try:
        return {"configured": True, "mount_root": PLEX_SERIES_MOUNT_ROOT,
                "results": await plex_libraries.list_show_sections()}
    except Exception as e:
        return JSONResponse(status_code=502, content={"error": f"Plex unreachable: {e}"})


def _clean_strm_folder(value: str) -> str:
    return sanitize_filename((value or "").strip().strip("/\\"))


async def _attach_category_to_plex(name: str, strm_folder: str, section, kind: str = "show",
                                   category_id: int | None = None) -> tuple[int, int, str]:
    """Returns (section_id, created_flag, warning). 999 means not linked to Plex."""
    if section in (None, "", 999, "999") or not plex_libraries.configured():
        return 999, 0, ""
    path = plex_libraries.category_location(strm_folder, kind)
    try:
        if str(section) == "new":
            prefs = plex_libraries.MOVIE_PREFS if kind == "movie" else None
            return await plex_libraries.create_section(name, path, kind=kind, prefs=prefs), 1, ""
        _, note = await plex_libraries.link_category(
            int(section), path, kind, await _other_categories(kind, strm_folder, category_id))
        return int(section), 0, note
    except Exception as e:
        logger.warning("Plex library setup failed for category %s: %s", name, plex_libraries.describe_error(e))
        return (999 if str(section) == "new" else int(section)), 0, f"Plex library not updated: {plex_libraries.describe_error(e)}"


async def _detach_category_from_plex(cat, kind: str = "show") -> str:
    section = cat["plex_library_section"]
    if section in (None, 999) or not plex_libraries.configured():
        return ""
    try:
        await plex_libraries.remove_location(
            section, plex_libraries.category_location(cat["strm_folder"], kind),
            delete_if_empty=bool(cat["plex_library_created"]),
        )
        return ""
    except Exception as e:
        logger.warning("Plex location removal failed for category %s: %s", cat["name"], plex_libraries.describe_error(e))
        return f"Plex library not updated: {plex_libraries.describe_error(e)}"


@router.post("/series/categories")
async def create_series_category(request: Request):
    body = await request.json()
    name = (body.get("name") or "").strip()
    strm_folder = _clean_strm_folder(body.get("strm_folder"))
    requested_section = body.get("plex_library_section", 999)

    if not name or not strm_folder:
        return JSONResponse(status_code=400, content={"error": "name and strm_folder are required"})

    db = await get_db()
    dup = await db.execute("SELECT id FROM series_categories WHERE strm_folder = ?", (strm_folder,))
    if await dup.fetchone():
        return JSONResponse(status_code=400, content={"error": f"Folder '{strm_folder}' is already used by another category"})

    os.makedirs(os.path.join(STRM_SERIES_OUTPUT_DIR, strm_folder), exist_ok=True)
    section, created, warning = await _attach_category_to_plex(name, strm_folder, requested_section)

    cursor = await db.execute(
        "INSERT INTO series_categories (name, strm_folder, plex_library_section, plex_library_created) VALUES (?, ?, ?, ?)",
        (name, strm_folder, section, created),
    )
    await db.commit()
    return {"id": cursor.lastrowid, "name": name, "strm_folder": strm_folder,
            "plex_library_section": section, "warning": warning}


@router.put("/series/categories/{category_id}")
async def update_series_category(category_id: int, request: Request):
    body = await request.json()
    db = await get_db()

    row = await db.execute("SELECT * FROM series_categories WHERE id = ?", (category_id,))
    existing = await row.fetchone()
    if not existing:
        return JSONResponse(status_code=404, content={"error": "Category not found"})

    name = body.get("name", existing["name"])
    strm_folder = _clean_strm_folder(body.get("strm_folder", existing["strm_folder"])) or existing["strm_folder"]
    requested_section = body.get("plex_library_section", existing["plex_library_section"])
    section, created, warning = existing["plex_library_section"], existing["plex_library_created"], ""

    if strm_folder != existing["strm_folder"] or str(requested_section) != str(existing["plex_library_section"]):
        old_dir = os.path.join(STRM_SERIES_OUTPUT_DIR, existing["strm_folder"])
        new_dir = os.path.join(STRM_SERIES_OUTPUT_DIR, strm_folder)
        if strm_folder != existing["strm_folder"]:
            if os.path.exists(new_dir):
                return JSONResponse(status_code=400, content={"error": f"Folder '{strm_folder}' already exists"})
            if os.path.isdir(old_dir):
                os.rename(old_dir, new_dir)
        os.makedirs(new_dir, exist_ok=True)
        warning = await _detach_category_from_plex(existing)
        section, created, attach_warning = await _attach_category_to_plex(
            name, strm_folder, requested_section, category_id=category_id)
        warning = warning or attach_warning

    await db.execute(
        "UPDATE series_categories SET name = ?, strm_folder = ?, plex_library_section = ?, plex_library_created = ? WHERE id = ?",
        (name, strm_folder, section, created, category_id),
    )
    await db.commit()
    return {"id": category_id, "name": name, "strm_folder": strm_folder,
            "plex_library_section": section, "warning": warning}


@router.delete("/series/categories/{category_id}")
async def delete_series_category(category_id: int):
    db = await get_db()
    count_row = await db.execute("SELECT COUNT(*) as cnt FROM series WHERE category_id = ?", (category_id,))
    in_use = (await count_row.fetchone())["cnt"]
    if in_use > 0:
        return JSONResponse(
            status_code=400,
            content={"error": f"Cannot delete category: {in_use} series are assigned to it"},
        )
    row = await db.execute("SELECT * FROM series_categories WHERE id = ?", (category_id,))
    cat = await row.fetchone()
    if not cat:
        return JSONResponse(status_code=404, content={"error": "Category not found"})

    warning = await _detach_category_from_plex(cat)
    cat_dir = os.path.join(STRM_SERIES_OUTPUT_DIR, cat["strm_folder"])
    try:
        os.rmdir(cat_dir)  # only removes it when empty
    except OSError:
        pass

    await db.execute("DELETE FROM series_categories WHERE id = ?", (category_id,))
    await db.commit()
    return {"deleted": category_id, "warning": warning}


@router.post("/series/categories/sync-plex")
async def sync_series_categories_to_plex():
    """Make sure every linked category's folder is a location on its Plex library."""
    return await _sync_category_folders("show")


@router.post("/series/scrape")
async def scrape_series_route(request: Request):
    body = await request.json() if request.headers.get("content-length", "0") != "0" else {}
    max_series = int(body.get("max_series", 0))
    asyncio.create_task(scrape_series_catalog(max_series=max_series, manual=True))
    return {"status": "started"}


@router.get("/series/sync-status")
async def series_sync_status():
    db = await get_db()
    row = await db.execute("SELECT * FROM series_sync_state WHERE id = 1")
    return dict(await row.fetchone())


async def _ensure_episode_mapping(db, episode: dict, refetched_series: set) -> dict:
    """Episodes cached before account mapping existed have no stream_id/account_id.
    Re-pull the series' episode list from Dispatcharr once and reload the row."""
    if episode.get("stream_id") or episode.get("account_id"):
        return episode
    series_id = episode.get("series_id")
    if not series_id or series_id in refetched_series:
        return episode
    refetched_series.add(series_id)
    await fetch_series_episodes(series_id)
    row = await db.execute("SELECT * FROM episodes WHERE id = ?", (episode["id"],))
    fresh = await row.fetchone()
    return dict(fresh) if fresh else episode


async def activate_episode_rows(db, episode_ids: list[int]) -> tuple[list[int], list[dict], set[int]]:
    """Mark episodes active using their stored provider mapping. No provider connection and
    no slot check: the account is picked at playback time. Returns (activated, failed, series_ids)."""
    activated, failed, series_ids = [], [], set()
    refetched_series = set()
    now = datetime.now(timezone.utc).isoformat()
    for episode_id in episode_ids:
        try:
            row = await db.execute("SELECT * FROM episodes WHERE id = ?", (episode_id,))
            episode = await row.fetchone()
            if not episode:
                failed.append({"episode_id": episode_id, "reason": "Episode not found"})
                continue
            episode = await _ensure_episode_mapping(db, dict(episode), refetched_series)
            if not (episode.get("stream_id") or episode.get("account_id")):
                failed.append({"episode_id": episode_id, "reason": "No provider stream mapped"})
                continue
            await db.execute(
                "UPDATE episodes SET activated = 1, activated_at = COALESCE(activated_at, ?) WHERE id = ?",
                (now, episode_id))
            activated.append(episode_id)
            series_ids.add(episode["series_id"])
        except Exception as e:
            logger.error("Activate error for episode %s: %s", episode_id, e)
            failed.append({"episode_id": episode_id, "reason": str(e)})
    await db.commit()
    return activated, failed, series_ids


async def write_series_files(db, series_ids, category: dict):
    """tvshow/season folders and episode NFO/STRM files for every active episode of these series."""
    for series_id in series_ids:
        series_row = await db.execute("SELECT * FROM series WHERE id = ?", (series_id,))
        series = await series_row.fetchone()
        if not series:
            continue
        series = dict(series)
        await write_tvshow_and_season_dirs(series, category)
        ep_rows = await db.execute(
            "SELECT * FROM episodes WHERE series_id = ? AND activated = 1", (series_id,)
        )
        episodes = [dict(r) for r in await ep_rows.fetchall()]
        await write_episode_nfo_batch(series, category, episodes)


def series_scan_section(category: dict) -> str | None:
    """Plex section to scan for a series category: its own section when set (999 = unset),
    else the global PLEX_SERIES_LIBRARY_ID."""
    cat_section = category.get("plex_library_section")
    if cat_section is not None and cat_section != 999:
        return str(cat_section)
    return PLEX_SERIES_LIBRARY_ID or None


@router.post("/episodes/activate")
async def activate_episodes(request: Request):
    body = await request.json()
    episode_ids = body.get("episode_ids", [])
    category_id = body.get("category_id")

    if not episode_ids:
        return JSONResponse(status_code=400, content={"error": "episode_ids is required"})
    if not category_id:
        return JSONResponse(status_code=400, content={"error": "category_id is required"})

    db = await get_db()
    cat_row = await db.execute("SELECT * FROM series_categories WHERE id = ?", (category_id,))
    category = await cat_row.fetchone()
    if not category:
        return JSONResponse(status_code=404, content={"error": "Category not found"})
    category = dict(category)

    activated, failed, series_ids = await activate_episode_rows(db, episode_ids)
    await write_series_files(db, series_ids, category)

    if activated:
        scan_library_id = series_scan_section(category)
        if scan_library_id:
            await _plex_scan_library(scan_library_id)
        else:
            logger.warning("Episode activation: no series Plex library section configured, skipping scan")

    return {"activated": activated, "failed": failed}


@router.post("/episodes/reactivate")
async def reactivate_episodes(request: Request):
    body = await request.json()
    episode_ids = body.get("episode_ids", [])
    if not episode_ids:
        return JSONResponse(status_code=400, content={"error": "episode_ids is required"})

    db = await get_db()
    activated = []
    failed = []
    touched_series_ids = set()

    refetched_series = set()
    async with httpx.AsyncClient() as client:
        for episode_id in episode_ids:
            try:
                row = await db.execute("SELECT * FROM episodes WHERE id = ?", (episode_id,))
                episode = await row.fetchone()
                if not episode:
                    failed.append({"episode_id": episode_id, "reason": "Episode not found"})
                    continue
                episode = dict(episode)
                episode = await _ensure_episode_mapping(db, episode, refetched_series)

                picked = await _pick_episode_relation_with_capacity(client, episode)
                if not picked:
                    failed.append({"episode_id": episode_id, "reason": "No provider capacity available"})
                    continue

                stream_id, account_id = picked
                account_name = episode.get("account_name", "") if account_id == episode.get("account_id") else ""

                await db.execute(
                    "UPDATE episodes SET activated = 1, stream_id = ?, account_id = ?, account_name = ?, "
                    "activated_at = ? WHERE id = ?",
                    (stream_id, account_id, account_name, datetime.now(timezone.utc).isoformat(), episode_id),
                )
                await db.commit()

                activated.append(episode_id)
                touched_series_ids.add(episode["series_id"])
            except Exception as e:
                logger.error("Reactivate error for episode %s: %s", episode_id, e)
                failed.append({"episode_id": episode_id, "reason": str(e)})

    for series_id in touched_series_ids:
        series_row = await db.execute("SELECT * FROM series WHERE id = ?", (series_id,))
        series = await series_row.fetchone()
        if not series:
            continue
        series = dict(series)

        cat_row = await db.execute("SELECT * FROM series_categories WHERE id = ?", (series.get("category_id"),))
        category = await cat_row.fetchone()
        if not category:
            continue
        category = dict(category)

        await write_tvshow_and_season_dirs(series, category)

        ep_rows = await db.execute(
            "SELECT * FROM episodes WHERE series_id = ? AND activated = 1", (series_id,)
        )
        episodes = [dict(r) for r in await ep_rows.fetchall()]
        await write_episode_nfo_batch(series, category, episodes, overwrite=True)

    # No Plex scan trigger and no deletion here — reactivate only re-picks a working
    # stream relation and regenerates NFOs for episodes that were already activated.
    return {"activated": activated, "failed": failed}


@router.post("/episodes/deactivate")
async def deactivate_episodes(request: Request):
    body = await request.json()
    episode_ids = body.get("episode_ids", [])
    if not episode_ids:
        return JSONResponse(status_code=400, content={"error": "episode_ids is required"})
    return await deactivate_episode_ids(episode_ids)


async def deactivate_episode_ids(episode_ids: list):
    """Remove episodes from Plex and the bridge folders. Also used by knm_api."""
    db = await get_db()
    deactivated = []

    for episode_id in episode_ids:
        try:
            row = await db.execute("SELECT * FROM episodes WHERE id = ?", (episode_id,))
            episode = await row.fetchone()
            if not episode:
                continue
            episode = dict(episode)

            await db.execute(
                "UPDATE episodes SET activated = 0, header_data = NULL, header_size = 0, tail_data = NULL, "
                "tail_size = 0, tail_offset = 0, cache_account_id = NULL WHERE id = ?", (episode_id,))
            await db.commit()

            series_row = await db.execute("SELECT * FROM series WHERE id = ?", (episode["series_id"],))
            series = await series_row.fetchone()
            if series:
                series = dict(series)
                cat_row = await db.execute("SELECT * FROM series_categories WHERE id = ?", (series.get("category_id"),))
                category = await cat_row.fetchone()
                if category:
                    category = dict(category)
                    from series_generator import get_series_folder_name, build_synthetic_episode_filename
                    folder_name = get_series_folder_name(series)
                    season = episode.get("season_number") or 0
                    season_dir = os.path.join(
                        STRM_SERIES_OUTPUT_DIR, category["strm_folder"], folder_name, f"Season {season:02d}"
                    )
                    filename = build_synthetic_episode_filename(episode, series)
                    base_name = os.path.splitext(filename)[0]
                    nfo_path = os.path.join(season_dir, f"{base_name}.nfo")
                    if os.path.exists(nfo_path):
                        os.remove(nfo_path)
                    # A season with no episode files left is removed; the show folder goes below once nothing is active.
                    if os.path.isdir(season_dir) and not any(
                            f.endswith((".nfo", ".strm")) for f in os.listdir(season_dir)):
                        shutil.rmtree(season_dir, ignore_errors=True)

            deactivated.append(episode_id)
        except Exception as e:
            logger.error("Deactivate error for episode %s: %s", episode_id, e)

    plex_removed = 0
    if deactivated:
        # Episodes can span categories with different Plex sections; group by section.
        placeholders = ",".join("?" for _ in deactivated)
        rows = await db.execute(
            f"""SELECT e.id, sc.plex_library_section FROM episodes e
                JOIN series s ON s.id = e.series_id
                LEFT JOIN series_categories sc ON sc.id = s.category_id
                WHERE e.id IN ({placeholders})""",
            deactivated,
        )
        by_section: dict[str, list[int]] = {}
        for r in await rows.fetchall():
            cat_section = r["plex_library_section"]
            section = str(cat_section) if cat_section not in (None, 999) else PLEX_SERIES_LIBRARY_ID
            by_section.setdefault(section, []).append(r["id"])
        for section, ids in by_section.items():
            plex_removed += await _plex_remove_episodes(ids, section)

        # A show with no active episodes left is released from its library, folder and all.
        rows = await db.execute(
            f"""SELECT s.*, sc.strm_folder AS cat_folder FROM series s
                JOIN series_categories sc ON sc.id = s.category_id
                WHERE s.id IN (SELECT series_id FROM episodes WHERE id IN ({placeholders}))
                  AND NOT EXISTS (SELECT 1 FROM episodes e WHERE e.series_id = s.id AND e.activated = 1)""",
            deactivated,
        )
        from series_generator import get_series_folder_name
        for s in await rows.fetchall():
            show_dir = os.path.join(STRM_SERIES_OUTPUT_DIR, s["cat_folder"], get_series_folder_name(s))
            shutil.rmtree(show_dir, ignore_errors=True)
            await db.execute("UPDATE series SET category_id = NULL WHERE id = ?", (s["id"],))
        await db.commit()

    return {"deactivated": deactivated, "plex_removed": plex_removed}
