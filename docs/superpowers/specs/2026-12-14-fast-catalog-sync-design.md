# Fast catalog sync (bead vpb-to6) — design

Approved by the product owner 2026-12-14.

## Intent
A title that reaches Dispatcharr appears in the bridge within minutes, and one that leaves it is
removed, without re-reading or rewriting the whole catalog. Released to all users.

**Non-goals:** changing how often Dispatcharr refreshes from the provider; a per-title "check now"
button (the Sync button does it); delta uploads.

**Constraints:** no reinstall of the host agent; no new provider calls from sync; older hand-made
cron installs keep working (they always send a full snapshot).

## Measured 2026-12-14 (100k movies, 19k series)
| Step | Time |
|---|---|
| Host snapshot + upload (93 MB) | ~25 s |
| Movie sync (upserts every row) | 17–28 s |
| Stream mapping (one SELECT per movie) | 11–13 s, 5k–13k rows rewritten per new snapshot |
| Series sync (API, 192 pages in series) | 3.5–4.3 min |
| Provider-info, one at a time, inside the sync | ~48 min per 1,000 |

The rewrites happen because the dump queries have no ordering, so alternate streams come out in a
different order each time.

Dispatcharr: `Movie`, `Series` and both relation models have `created_at`/`updated_at`;
`last_seen` is bumped on every refresh (ignore it); `Movie.updated_at` is also bumped by
provider-info lookups; relation `updated_at` is not. Each count/max query takes under 0.2 s.

## Approaches
1. **Signature check, full snapshot only on change, bridge diffs (chosen).** Stateless on the
   host, self-healing, removals fall out of comparing full id lists.
2. Delta upload from the host (only changed records). Least traffic, but a lost upload or a reset
   bridge needs resync logic.
3. Shorter schedule only. Simplest; keeps the full rewrite and the 4-minute series paging.

## Design

### 1. Change signature (host, `app/setup_templates/dump_mappings.sh`)
The agent downloads this script before each run, so the bridge can prepend values to it:
the last accepted signature and a force flag.

Signature = hash of: count and max id of `Movie` and `Series`; count, max id and max `updated_at`
of `M3UMovieRelation` and `M3USeriesRelation`; count and max `updated_at` of
`M3UVODCategoryRelation` and `VODCategory`; active account ids.
`Movie.updated_at` is left out on purpose.

- Unchanged and not forced: write only `account_credentials.json` (the agent fails on an empty set)
  and report "unchanged". No other dump work.
- Otherwise: full snapshot, every query ordered and every list sorted.
- The script reports `dump_state.json` (`signature`, `changed`) to the bridge itself, using
  `agent.conf` beside it. The bridge holds it as pending and commits it only when
  `category_mapping.json` arrives, so a failed upload is sent again.

### 2. Series in the snapshot
New `series_metadata.json`: the fields `_upsert_series` reads, plus the account names per series.
The script uploads it itself (the installed agent's file list is fixed). The series sync reads it
when current, and falls back to the API as today. Account tags come from the same file.

### 3. Check loop (bridge)
Every 5 minutes, for whichever of movies/series has automatic sync on, ask the agent for an
unforced dump. "Changed" runs that sync; "unchanged" does nothing. The interval schedule stays as
a forced backstop (it is what picks up metadata-only edits). Sync, Load Categories and the Daily
Run force a fresh snapshot. No agent answering: use the dump on disk and say so.

A change-triggered series sync does **not** run the new-episode watch: that forces provider
refreshes, so it stays on the interval schedule.

### 4. Apply only differences
- Movies: column `sync_sig` = hash of the Dispatcharr record (incl. uuid, rating). Load all
  (id, sync_sig) once; upsert only new or different rows.
- Category rows, stream mapping, series: same pattern, compared in memory, write differences only.
- Removals: ids in the bridge but not in the wanted set.

### 5. Removal safeguards
- **Activated** movie/series: removed only after two consecutive snapshots without it
  (`missing_since`). While any is pending, the next check is forced.
- **Mass removal:** if an automatic sync would remove more than 25% of the catalog (and more than
  200 titles) with the category/provider selection unchanged, remove nothing and warn in the sync
  status. A manual Sync applies it.

### 6. Provider-info worker
One background task, outside the sync status, so it never delays or skips a sync.
- New and changed titles (`enrich_priority = 1`) first, up to 3 at once.
- Backlog one at a time, activated first, then newest.
- A timeout, 429 or 5xx does not mark the movie as asked; back off, and give up after 3 tries.
- Stop button pauses it until the next sync.

TMDB search/enrichment stays in the sync (local-first and only touches pending rows).

## Measured after the build (100k movies, 19k series)
Full snapshot 11 s, unchanged check 1.7 s. Second sync over the same data: movies 2.2 s,
streams 1.7 s, series 0.9 s, 0 catalog rows written. First sync after upgrade about 1.5 min.

## Success
- No change at Dispatcharr: a check costs a few seconds on the host and nothing in the bridge.
- A new title is listed within about 6 minutes of reaching Dispatcharr.
- A second sync over the same snapshot writes 0 rows.
- A removed title disappears; an activated one after two snapshots.
- Enrichment running does not stop a scheduled sync.
