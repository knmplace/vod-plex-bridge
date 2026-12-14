import aiosqlite
import os

DB_PATH = os.environ.get("DB_PATH", "/data/vod_bridge.db")

_db: aiosqlite.Connection | None = None


async def get_db() -> aiosqlite.Connection:
    global _db
    if _db is None:
        _db = await aiosqlite.connect(DB_PATH)
        _db.row_factory = aiosqlite.Row
        await _db.execute("PRAGMA journal_mode=WAL")
        await _db.execute("PRAGMA busy_timeout=30000")
        # WAL-safe and much faster for bulk catalog writes than the default FULL.
        await _db.execute("PRAGMA synchronous=NORMAL")
        # Truncate the WAL back to 64MB after checkpoints — without a limit it stays
        # at its peak size forever (was ~930MB after a full catalog clear).
        await _db.execute("PRAGMA journal_size_limit=67108864")
    return _db


async def init_db():
    db = await get_db()
    await db.executescript("""
        CREATE TABLE IF NOT EXISTS movies (
            id INTEGER PRIMARY KEY,
            uuid TEXT NOT NULL,
            name TEXT NOT NULL,
            year INTEGER,
            rating REAL,
            genre TEXT DEFAULT '',
            description TEXT DEFAULT '',
            tmdb_id TEXT,
            imdb_id TEXT,
            poster_url TEXT,
            cast_info TEXT DEFAULT '',
            stream_id INTEGER,
            content_type TEXT DEFAULT 'video/x-matroska',
            synced_at TEXT,
            tmdb_enriched INTEGER DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS vod_categories (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            category_type TEXT DEFAULT 'movie',
            movie_count INTEGER DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS movie_categories (
            movie_id INTEGER NOT NULL,
            category_id INTEGER NOT NULL,
            PRIMARY KEY (movie_id, category_id),
            FOREIGN KEY (movie_id) REFERENCES movies(id),
            FOREIGN KEY (category_id) REFERENCES vod_categories(id)
        );

        CREATE TABLE IF NOT EXISTS selected_categories (
            category_id INTEGER PRIMARY KEY,
            enabled INTEGER DEFAULT 1,
            created_at TEXT DEFAULT (datetime('now')),
            FOREIGN KEY (category_id) REFERENCES vod_categories(id)
        );

        CREATE TABLE IF NOT EXISTS filter_configs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            genre TEXT NOT NULL,
            limit_count INTEGER DEFAULT 30,
            sort_by TEXT DEFAULT 'rating',
            sort_order TEXT DEFAULT 'desc',
            enabled INTEGER DEFAULT 1,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS sync_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            last_catalog_sync TEXT,
            last_strm_sync TEXT,
            total_movies INTEGER DEFAULT 0,
            active_strm_count INTEGER DEFAULT 0,
            status TEXT DEFAULT 'idle',
            message TEXT DEFAULT ''
        );

        INSERT OR IGNORE INTO sync_state (id) VALUES (1);

        CREATE INDEX IF NOT EXISTS idx_movies_genre ON movies(genre);
        CREATE INDEX IF NOT EXISTS idx_movies_rating ON movies(rating);
        CREATE INDEX IF NOT EXISTS idx_movies_year ON movies(year);
        CREATE INDEX IF NOT EXISTS idx_movies_tmdb ON movies(tmdb_id);
        CREATE INDEX IF NOT EXISTS idx_movie_categories_cat ON movie_categories(category_id);
    """)

    for col in [
        "ALTER TABLE movies ADD COLUMN activated INTEGER DEFAULT 0",
        "ALTER TABLE movies ADD COLUMN file_size INTEGER",
        "ALTER TABLE movies ADD COLUMN account_id INTEGER",
        "ALTER TABLE movies ADD COLUMN account_name TEXT DEFAULT ''",
        "ALTER TABLE movies ADD COLUMN trailer_key TEXT",
        "ALTER TABLE movies ADD COLUMN language TEXT DEFAULT ''",
        "ALTER TABLE movies ADD COLUMN dead INTEGER DEFAULT 0",
        "ALTER TABLE movies ADD COLUMN dead_at TEXT",
        "ALTER TABLE sync_state ADD COLUMN lang_status TEXT DEFAULT ''",
        "ALTER TABLE movies ADD COLUMN header_data BLOB",
        "ALTER TABLE movies ADD COLUMN header_size INTEGER DEFAULT 0",
        "ALTER TABLE movies ADD COLUMN tail_data BLOB",
        "ALTER TABLE movies ADD COLUMN tail_size INTEGER DEFAULT 0",
        "ALTER TABLE movies ADD COLUMN tail_offset INTEGER DEFAULT 0",
        "ALTER TABLE movies ADD COLUMN stream_dead INTEGER DEFAULT 0",
        "ALTER TABLE movies ADD COLUMN stream_dead_count INTEGER DEFAULT 0",
        "ALTER TABLE movies ADD COLUMN stream_dead_checked_at TEXT",
        "ALTER TABLE movies ADD COLUMN duration_seconds INTEGER",
        "ALTER TABLE movies ADD COLUMN stream_bitrate_kbps INTEGER",
        "ALTER TABLE movies ADD COLUMN tmdb_searched INTEGER DEFAULT 0",
        "ALTER TABLE movies ADD COLUMN director TEXT DEFAULT ''",
        "ALTER TABLE movies ADD COLUMN country TEXT DEFAULT ''",
        "ALTER TABLE movies ADD COLUMN release_date TEXT DEFAULT ''",
        "ALTER TABLE movies ADD COLUMN added_at TEXT",
        "ALTER TABLE movies ADD COLUMN container_extension TEXT DEFAULT ''",
        "ALTER TABLE movies ADD COLUMN backdrop_url TEXT",
        "ALTER TABLE movies ADD COLUMN original_name TEXT DEFAULT ''",
        "ALTER TABLE movies ADD COLUMN alt_streams TEXT DEFAULT '[]'",
        "ALTER TABLE movies ADD COLUMN strm_folder TEXT",
        "ALTER TABLE movies ADD COLUMN catalog_refresh_note TEXT",
        "ALTER TABLE movies ADD COLUMN in_plex TEXT",
        "ALTER TABLE movies ADD COLUMN tmdb_enriched_at TEXT",
        "ALTER TABLE movies ADD COLUMN dispatcharr_hash TEXT",
        "ALTER TABLE movies ADD COLUMN tmdb_check INTEGER DEFAULT 0",
        "ALTER TABLE movies ADD COLUMN tmdb_locked INTEGER DEFAULT 0",
        "ALTER TABLE movies ADD COLUMN provider_info_at TEXT",
        "ALTER TABLE movies ADD COLUMN lang_checked_at TEXT",
    ]:
        try:
            await db.execute(col)
            await db.commit()
        except Exception:
            pass

    await db.execute("CREATE INDEX IF NOT EXISTS idx_movies_activated ON movies(activated)")
    await db.execute("CREATE INDEX IF NOT EXISTS idx_movies_account ON movies(account_id)")

    await db.executescript("""
        CREATE TABLE IF NOT EXISTS m3u_accounts (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS vod_category_accounts (
            category_id INTEGER NOT NULL,
            account_id INTEGER NOT NULL,
            PRIMARY KEY (category_id, account_id),
            FOREIGN KEY (category_id) REFERENCES vod_categories(id),
            FOREIGN KEY (account_id) REFERENCES m3u_accounts(id)
        );

        CREATE TABLE IF NOT EXISTS selected_accounts (
            account_id INTEGER PRIMARY KEY,
            enabled INTEGER DEFAULT 1,
            FOREIGN KEY (account_id) REFERENCES m3u_accounts(id)
        );
    """)
    for cat_col in [
        "ALTER TABLE vod_categories ADD COLUMN hidden INTEGER DEFAULT 0",
    ]:
        try:
            await db.execute(cat_col)
            await db.commit()
        except Exception:
            pass

    for sync_col in [
        "ALTER TABLE sync_state ADD COLUMN refresh_interval_hours INTEGER DEFAULT 0",
        "ALTER TABLE sync_state ADD COLUMN last_scheduled_refresh TEXT",
        "ALTER TABLE sync_state ADD COLUMN last_refresh_report TEXT DEFAULT ''",
    ]:
        try:
            await db.execute(sync_col)
            await db.commit()
        except Exception:
            pass

    await db.execute(
        "UPDATE sync_state SET status = 'idle', message = 'Ready' WHERE id = 1 AND status != 'idle'"
    )
    await db.commit()

    await db.executescript("""
        CREATE TABLE IF NOT EXISTS series (
            id INTEGER PRIMARY KEY,
            uuid TEXT NOT NULL,
            name TEXT NOT NULL,
            year INTEGER,
            rating REAL,
            genre TEXT DEFAULT '',
            description TEXT DEFAULT '',
            tmdb_id TEXT,
            poster_url TEXT,
            episode_count INTEGER DEFAULT 0,
            synced_at TEXT,
            category_id INTEGER,
            strm_folder TEXT
        );

        CREATE TABLE IF NOT EXISTS episodes (
            id INTEGER PRIMARY KEY,
            uuid TEXT NOT NULL,
            series_id INTEGER NOT NULL,
            name TEXT,
            description TEXT DEFAULT '',
            air_date TEXT,
            rating REAL,
            duration_secs INTEGER,
            season_number INTEGER,
            episode_number INTEGER,
            tmdb_id TEXT,
            stream_id INTEGER,
            account_id INTEGER,
            account_name TEXT DEFAULT '',
            container_extension TEXT DEFAULT '',
            alt_streams TEXT DEFAULT '[]',
            activated INTEGER DEFAULT 0,
            activated_at TEXT,
            file_size INTEGER,
            synced_at TEXT
        );

        CREATE TABLE IF NOT EXISTS series_categories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            strm_folder TEXT NOT NULL,
            plex_library_section INTEGER DEFAULT 999,
            created_at TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS series_sync_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            last_catalog_sync TEXT,
            total_series INTEGER DEFAULT 0,
            status TEXT DEFAULT 'idle',
            message TEXT DEFAULT ''
        );
        INSERT OR IGNORE INTO series_sync_state (id) VALUES (1);
        UPDATE series_sync_state SET status = 'idle', message = 'Ready' WHERE id = 1 AND status != 'idle';

        CREATE INDEX IF NOT EXISTS idx_episodes_series ON episodes(series_id);
        CREATE INDEX IF NOT EXISTS idx_episodes_activated ON episodes(activated);
        CREATE INDEX IF NOT EXISTS idx_series_category ON series(category_id);

        -- Provider (Dispatcharr) series categories, loaded from series_category_mapping.json.
        -- Separate from series_categories, which are the user's Plex destinations.
        CREATE TABLE IF NOT EXISTS series_provider_categories (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS series_provider_category_map (
            series_id INTEGER NOT NULL,
            category_id INTEGER NOT NULL,
            PRIMARY KEY (category_id, series_id)
        );

        -- The single app login, its browser sessions, and settings saved from the Settings tab.
        CREATE TABLE IF NOT EXISTS app_user (
            id INTEGER PRIMARY KEY,
            username TEXT NOT NULL,
            password_hash TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS auth_sessions (
            token TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            expires_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS app_settings (
            key TEXT PRIMARY KEY,
            value TEXT
        );

        -- The user's movie categories (Plex destinations), like series_categories.
        -- movies.category_id NULL means the Default category: the /vod/ folder and PLEX_LIBRARY_ID.
        CREATE TABLE IF NOT EXISTS user_movie_categories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            strm_folder TEXT NOT NULL,
            plex_library_section INTEGER DEFAULT 999,
            plex_library_created INTEGER DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now'))
        );
        -- Provider categories whose movies are suggested into a user category on activation.
        CREATE TABLE IF NOT EXISTS user_movie_category_sources (
            user_category_id INTEGER NOT NULL,
            vod_category_id INTEGER NOT NULL,
            PRIMARY KEY (user_category_id, vod_category_id)
        );
        -- Bytes Plex read during a scan beyond the head/tail cache (app/range_learn.py). A
        -- title keeps a few captures (see range_learn.LEARN_*). sig ties a row to the
        -- file it came from (uuid/stream/size), so a changed file makes it stale.
        CREATE TABLE IF NOT EXISTS learned_ranges (
            kind TEXT NOT NULL,
            item_id INTEGER NOT NULL,
            start INTEGER NOT NULL,
            sig TEXT NOT NULL,
            data BLOB NOT NULL,
            created_at REAL NOT NULL,
            PRIMARY KEY (kind, item_id, start)
        );
        -- Movies waiting to be activated (app/activation_queue.py). A row is deleted once the
        -- movie is activated or fails. status: pending | waiting (no free provider slot) | running.
        -- category: "auto" | "default" | a user_movie_categories id; NULL = auto only if unset.
        CREATE TABLE IF NOT EXISTS activation_queue (
            movie_id INTEGER PRIMARY KEY,
            category TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            queued_at REAL NOT NULL,
            next_check_at REAL NOT NULL DEFAULT 0,
            attempts INTEGER NOT NULL DEFAULT 0,
            note TEXT
        );
        -- Shows waiting to have episodes added (app/activation_queue.py). No provider
        -- connection is used; the row is deleted once its episodes are written.
        CREATE TABLE IF NOT EXISTS series_activation_queue (
            series_id INTEGER PRIMARY KEY,
            category_id INTEGER NOT NULL,
            episode_ids TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            queued_at REAL NOT NULL
        );
        -- Watch List (app/series_watch.py). One row per show the user overrides; shows without
        -- a row use the default mode. mode: auto (queue new episodes) | notify | off.
        -- Support tickets sent from the Tickets tab (app/tickets.py). blob = the sealed report.
        -- status: sent | unsent (Gitea unreachable; kept so it can be retried or downloaded).
        CREATE TABLE IF NOT EXISTS tickets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            number INTEGER,
            created_at TEXT,
            version TEXT,
            title TEXT,
            note TEXT,
            status TEXT,
            blob TEXT,
            error TEXT
        );
        CREATE TABLE IF NOT EXISTS series_watch_prefs (
            series_id INTEGER PRIMARY KEY,
            mode TEXT NOT NULL DEFAULT 'auto'
        );
        -- What the watcher did or noticed. UNIQUE(kind, episode_id) keeps it once-per-episode.
        -- kind: auto_added | new_available | new_season | no_category
        CREATE TABLE IF NOT EXISTS series_watch_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            series_id INTEGER NOT NULL,
            episode_id INTEGER,
            season_number INTEGER,
            episode_number INTEGER,
            kind TEXT NOT NULL,
            note TEXT,
            created_at TEXT NOT NULL,
            UNIQUE(kind, episode_id)
        );
    """)
    await db.commit()

    try:
        # The scrubbed report text the user reviewed, kept so a past ticket can be re-read in the UI.
        await db.execute("ALTER TABLE tickets ADD COLUMN report TEXT")
        await db.commit()
    except Exception:
        pass

    for series_col in [
        # First time this bridge saw the episode (set on INSERT only); the Watch List treats
        # episodes discovered after a show was activated as "new".
        "ALTER TABLE episodes ADD COLUMN discovered_at TEXT",
        "ALTER TABLE series ADD COLUMN trailer_key TEXT",
        "ALTER TABLE series_categories ADD COLUMN plex_library_created INTEGER DEFAULT 0",
        "ALTER TABLE series ADD COLUMN in_plex TEXT",
        "ALTER TABLE series ADD COLUMN tmdb_locked INTEGER DEFAULT 0",
        "ALTER TABLE series ADD COLUMN dispatcharr_hash TEXT",
        "ALTER TABLE series ADD COLUMN tmdb_check INTEGER DEFAULT 0",
        "ALTER TABLE series ADD COLUMN tmdb_enriched_at TEXT",
        "ALTER TABLE episodes ADD COLUMN in_plex TEXT",
        # Head/tail cache for episodes (cache_fill.py): Plex scans and analysis read these
        # instead of the provider. cache_account_id is the account the bytes came from.
        "ALTER TABLE episodes ADD COLUMN header_data BLOB",
        "ALTER TABLE episodes ADD COLUMN header_size INTEGER DEFAULT 0",
        "ALTER TABLE episodes ADD COLUMN tail_data BLOB",
        "ALTER TABLE episodes ADD COLUMN tail_size INTEGER DEFAULT 0",
        "ALTER TABLE episodes ADD COLUMN tail_offset INTEGER DEFAULT 0",
        "ALTER TABLE episodes ADD COLUMN cache_account_id INTEGER",
        "ALTER TABLE movies ADD COLUMN category_id INTEGER",
        # Incremental sync: hash of the last Dispatcharr record written; when a title first went
        # missing from a snapshot; new arrivals jump the provider-info queue.
        "ALTER TABLE movies ADD COLUMN sync_sig TEXT",
        "ALTER TABLE movies ADD COLUMN is_adult INTEGER DEFAULT 0",
        "ALTER TABLE movies ADD COLUMN missing_since REAL",
        "ALTER TABLE movies ADD COLUMN enrich_priority INTEGER DEFAULT 0",
        "ALTER TABLE movies ADD COLUMN provider_info_tries INTEGER DEFAULT 0",
        "ALTER TABLE series ADD COLUMN sync_sig TEXT",
        "ALTER TABLE series ADD COLUMN missing_since REAL",
        "ALTER TABLE sync_state ADD COLUMN catalog_interval_hours INTEGER DEFAULT 0",
        "ALTER TABLE sync_state ADD COLUMN last_auto_catalog_sync TEXT",
        "ALTER TABLE series_sync_state ADD COLUMN catalog_interval_hours INTEGER DEFAULT 0",
        "ALTER TABLE series_sync_state ADD COLUMN last_auto_catalog_sync TEXT",
        "ALTER TABLE series ADD COLUMN account_names TEXT",
        "ALTER TABLE series ADD COLUMN language TEXT",
        "ALTER TABLE series ADD COLUMN lang_checked INTEGER DEFAULT 0",
        # TMDB show status mapped to 'continuing' / 'ended' (series card badge).
        # status_checked = 0 queues a one-time backfill through enrich_series_from_tmdb.
        "ALTER TABLE series ADD COLUMN tmdb_status TEXT",
        "ALTER TABLE series ADD COLUMN status_checked INTEGER DEFAULT 0",
    ]:
        try:
            await db.execute(series_col)
            await db.commit()
        except Exception:
            pass
