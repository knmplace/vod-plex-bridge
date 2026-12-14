# Fast Catalog Sync Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:executing-plans (inline). Steps use `- [ ]`.

**Goal:** New and removed titles reach the bridge within minutes, writing only differences.

**Architecture:** The host dump script compares a change signature and builds a snapshot only on
change. The bridge requests checks every 5 minutes, applies differences, and runs provider-info in
its own task.

**Tech Stack:** Python 3.13, FastAPI, aiosqlite, bash, pytest.

**Spec:** [2026-12-14-fast-catalog-sync-design.md](../specs/2026-12-14-fast-catalog-sync-design.md)

## Global Constraints
- No reinstall of the host agent; hand-made cron installs keep getting full snapshots.
- No new provider calls from sync; new-episode watch stays on the interval schedule.
- Check every 300 s. Mass-removal hold: > 25% of the catalog and > 200 titles.
- Provider-info: up to 3 at once for new titles, 1 at a time backlog, give up after 3 failures.
- No commit or push without asking.

## Review Focus
1. Empty or half-written snapshot: nothing is removed.
2. First run after upgrade (no signature, no `sync_sig`): full apply, no removals held wrongly, no
   flood of priority lookups.
3. No agent answering: sync still runs from the files on disk and says so.
4. Held activated title: the Daily Run's 404 path must not delete it anyway.
5. Upload fails after `dump_state.json`: signature not committed, next check resends.

## Tasks

### 1. Host script (`setup/dump_mappings.sh`, `app/setup_scripts.py`)
Served script gets `DUMP_SIGNATURE=` and `DUMP_FORCE=0|1` prepended.
- [ ] Test (`tests/test_dump_sync.py`, run the real script with fake `docker`/`curl`): unchanged +
      unforced writes only `account_credentials.json` and posts `{"changed": false}`; forced or new
      signature writes all files plus `series_metadata.json`; no `agent.conf` = full dump.
- [ ] Implement: one signature query (spec §1); `order_by` + sorted lists; `series_metadata.json`
      = `[{id,uuid,name,year,rating,genre,description,tmdb_id,logo,custom_properties,language,accounts}]`;
      self-upload with `curl -F`.

### 2. `app/dump_sync.py` (new)
Produces:
`async request_dump(force: bool) -> str` ("changed" | "unchanged" | "timeout");
`script_values() -> dict`; `async record_upload(names: list[str], state: dict | None)`;
`agent_recent() -> bool`.
- [ ] Tests: force flag reaches the served script once; `changed:false` resolves "unchanged";
      signature committed only when `category_mapping.json` arrives; any dump file missing = empty
      signature; upload accepts `series_metadata.json` and `dump_state.json`.
- [ ] Implement; `_trigger_dump_regen()` returns `request_dump(True) != "timeout"`.

### 3. Apply only differences (`scraper.py`, `stream_mapper.py`, `api.py`, `database.py`)
Columns: `movies.sync_sig TEXT`, `missing_since REAL`, `enrich_priority INTEGER`,
`provider_info_tries INTEGER`; `series.sync_sig TEXT`, `missing_since REAL`.
- [ ] Tests: second `scrape_catalog` over the same dump changes 0 rows (`db.total_changes`);
      one renamed movie writes that movie only; second stream mapping writes 0; reordered alternate
      streams write 0; category reload with same data writes no `movie_categories` rows.
- [ ] Implement: record signature over the fields `_upsert_movie` reads; one SELECT per table;
      new/changed ids marked `enrich_priority = 1` only when 500 or fewer in the run.

### 4. Removal safeguards (`app/removals.py`, new)
Produces: `plan_removals(rows, wanted: set, snapshot_at: float, guarded: bool) -> tuple[list, list, list, str]`
(remove, mark_missing ids, clear ids, warning). `rows` = dicts with `id, activated, missing_since`.
- [ ] Tests: not-activated removed at once; activated marked, removed only with a later
      `snapshot_at`; reappearing clears; > 25% and > 200 guarded = remove nothing + warning;
      unguarded (manual or selection changed) removes everything.
- [ ] Wire into `_prune_unselected_movies(db, manual=False)` and `_prune_removed_series`
      (activated shows: `deactivate_episode_ids`, then delete). `_run_catalog_refresh_counted`
      skips held ids.

### 5. Series from the snapshot (`series_scraper.py`)
- [ ] Tests: with a current `series_metadata.json` no HTTP list call is made and account names are
      stored; a second run changes 0 series rows; stale/missing file falls back to the API.
- [ ] Implement `_load_series_dump() -> list | None` (same staleness rule as movies).
      `scrape_series_catalog(max_series=0, scheduled=True)`; `scheduled=False` neither runs
      `run_watch` nor resets the schedule clock.

### 6. Check loop (`api.py`, `main.py`)
Produces: `async run_change_check() -> list[str]` (kinds synced).
- [ ] Tests: both off = no request; "unchanged" = no sync; "changed" = syncs enabled kinds without
      resetting the interval clock; a change that could not be applied (busy) is applied next time;
      pending `missing_since` forces; no recent agent = no request.
- [ ] Implement; interval and manual syncs call `request_dump(True)` first; 300 s task in `main.py`.

### 7. Provider-info worker (`app/enrich_worker.py`, new; `api.py`)
Produces: `async run_batch() -> int`, `async start_enrich_worker()`, `pause()`, `resume()`.
- [ ] Tests: priority ids run 3 at once, backlog 1; 500/timeout leaves `provider_info_at` NULL and
      stamps after the 3rd; 404 stamps at once; catalog sync finishes without calling it; stop pauses.
- [ ] Implement; remove the inline step from `_run_catalog_sync` and the Daily Run; update
      `test_enrichment.py`.

### 8. Verify and document
- [ ] `python -m pytest -q`; `bash -n`; `py_compile`; rendered page script through `node --check` if the UI changed.
- [ ] CHANGELOG 0.49.0, version bump, `docs/USER_GUIDE.md`, SESSION_SUMMARY, bead.
- [ ] Ask before commit/push; then deploy to the bridge host and measure the success criteria.
