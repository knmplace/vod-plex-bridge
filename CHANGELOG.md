# Changelog

All notable changes to VOD Plex Bridge. Newest first.

Versions follow `MAJOR.MINOR.PATCH`. A minor bump (0.36 → 0.37) marks a major feature. A patch bump (0.38.0 → 0.38.1) marks an incremental change or fix. Every push to `main` publishes a `-beta.N` pre-release and the `:beta` image. A published release builds the `X.Y.Z`, `X.Y` and `latest` images.

---

## Why the jump from 0.35 to 0.38

The last stable release was **v0.35.6**, and the last pre-release was **v0.35.9-beta.1**. Versions 0.36.0 through 0.38.1 were developed and run locally, and none of them was pushed until then. **v0.38.1 was the first published release since 0.35.9.** It contains everything from 0.36.0 to 0.38.1 in one update.

The three minor bumps each mark a major feature:

| Version | Major feature |
|---|---|
| **0.36** | TV series support, redirect streaming mode, sign-in, local TMDB library, Maintenance tab |
| **0.37** | Settings tab in the app with encrypted secrets, Daily Updates tab, account menu |
| **0.38** | Multiple Dispatcharr instances, with provider accounts as a separate (future) list |

### Upgrade notes (from 0.35.x)

- **Sign-in is now required.** On first start you create the admin account on the sign-in page.
- **Settings move into the app.** On first start, the Dispatcharr URL, API key and XC values from your environment (or from earlier in-app settings) are migrated into **Settings → Dispatcharr** as the primary instance. Secrets are stored encrypted, with a key file in `DATA_DIR`, or `SETTINGS_KEY` if you set it. After migration the matching environment variables are no longer needed, but they do no harm if left in place.
- **Changing the primary Dispatcharr is risky after movies are activated.** Movie IDs differ between Dispatcharr instances. The next catalog refresh removes movies the new primary does not have, including activated ones. Switch only to the same Dispatcharr at a new address, or before you activate anything.
- **Providers (XC) are read-only for now.** See 0.38.1.
- **rclone is still required** for Plex or Jellyfin to see the bridge's movie and series folders. You install and run it separately; see the [User Guide](docs/USER_GUIDE.md). A future version is planned to have rclone built in.
- **Series need their own Plex TV library**, either per category or through the `PLEX_SERIES_LIBRARY_ID` fallback, plus an rclone mount of `/vod-series/`.

---

## [0.49.1] — 2026-12-18

### Sending a ticket works again

- **Maintenance → Tickets could not deliver reports.** The ticket inbox moved to a new address, and the old one answered with a redirect that the bridge did not follow. Reports now go to the right place and arrive as usual.
- The key the bridge uses to send tickets was replaced. Update to this version to keep sending; older versions can no longer be relied on to deliver tickets.

---

## [0.49.0] — 2026-12-14

### New titles arrive in minutes

A title added at Dispatcharr used to take hours to reach the bridge. Now, with a catalog sync schedule set, the bridge checks every 5 minutes and syncs when something changed, so it usually takes about 6 minutes.

- Syncs write only what changed. On a catalog of 100,000 movies and 19,000 series, a sync with nothing new does about 5 seconds of work instead of over 4 minutes; waiting for the fresh lists can add a minute or two.
- Every sync starts from a fresh copy of Dispatcharr's lists. The copy itself is about twice as fast.
- Titles removed at Dispatcharr are removed, **including shows that are in Plex**, which were kept until now. A title in Plex goes only after it is missing twice, and a sudden large loss removes nothing until you press **Sync**.
- Movie details are filled in the background and no longer hold up the next sync. A temporary Dispatcharr error no longer leaves a movie without details for good.
- Adult movies are no longer looked up in the background. They stay in the catalog as Dispatcharr sends them.

The light at the top of the page now names what is running (syncs, the daily run, activations, language detection). Click it for details.

The Movies and Series tabs show what was added and removed, and when.

No need to reinstall the agent on your Dispatcharr machine. The first sync after updating takes a minute or two longer, once.

---

## [0.48.1] — 2026-12-13

### Single episodes from the KNM Media app

The app can now add one episode, or any few, as the web page does, not only whole seasons.

If the app's sign-in is refused, the message now says why: the Dispatcharr your TV signs into has to be listed under **Settings > Dispatcharr**. A name and URL is enough, and your primary stays as it is.

---

## [0.48.0] — 2026-12-13

### Add to Plex from the KNM Media TV app

The bridge can now take requests from the KNM Media TV app: pick a movie or show, pick one of your libraries, and it is added the same way as from the web page, including the wait for a free provider slot. Shows can be added whole or by season, with new episodes added automatically if you want.

It is **off until you turn it on** under **Settings > KNM Media**. People sign in with their own Dispatcharr account. Dispatcharr admins are always allowed and are the only ones who can remove titles; other users are allowed one by one. A title Plex already has is not added a second time.

Nothing changes if you don't use the app. To update, redeploy the new image.

---

## [0.47.6] — 2026-12-09

This release comes from a user's report of wrong show information in Plex (ticket VPB-12). The bridge does not change video files or edit titles, posters or descriptions inside Plex, but two things it did could lead Plex to the wrong information.

### Plex libraries no longer hold the series folder and its category folders together

**What happened:** if a Plex library already had the bridge's whole series folder and you then picked that library for your series categories, the bridge added each category folder on top.

**Why it matters:** Plex scanned every file twice. From the top folder it could also take a category folder for a show, and group several different shows under the category's name.

**How it works now:** a library holds the category folders, never the folder above them. Plex looks inside each category folder and sees each show on its own, however you name the category.

```
series                        <- NOT a folder in the Plex library
├── Crime                     <- category folder: add to the library
│   ├── Show A (2003)         <- one show
│   ├── Show A Sydney (2023)  <- a separate show
│   └── Show B (2012)
└── Kids                      <- category folder: add to the library
    ├── Show C (1993)
    └── Show D (2022)
```

- Picking an existing library for a category adds that category's folder and, if the library has the folder above it, removes that one. The app tells you when it does.
- To repair a library you already have, press **Sync Plex Folders** on the Series tab. Nothing changes at startup.
- Nothing is removed while a category has no Plex library of its own, because it might only appear through the top folder. The message names the category.
- Only the bridge's own top folder is ever removed. Your other folders in the library are not touched.
- The same applies to movie categories and the movie-category folder.
- Plex may rescan the shows in a library after its folders change.

You can put several categories in one Plex library, or give each its own. In one library, Plex shows all their shows in a single list. Use separate libraries if you want to browse them separately.

### Episode names no longer repeat the show name

**What happened:** some providers name episodes like `EN - Show (US) - S01E01 - Title`. The bridge only removed a plain `Show - S01E01 - ` prefix, so the file became `Show - S01E01 - EN - Show (US) - S01E01 - Title`, and Plex could show that as the episode title.

**How it works now:** the file is `Show - S01E01 - Title`. Episodes you already activated are renamed when the app restarts, and Plex picks up the new names on its next library scan.

**To update:** pull the new image and recreate the container. Then press **Sync Plex Folders** once. No Setup tab commands need to be run again.

---

## [0.47.5] — 2026-12-08

This release comes from a first real QNAP install (tickets VPB-7 to VPB-10) and from a stale date on the Watch List. Setting up on a NAS turned up one bug that stopped the agent from ever sending anything, and several places where the app said "worked" or showed nothing without saying why.

### The Dispatcharr agent now works on a NAS without `flock`

**What happened:** on a QNAP, the Setup tab said the Dispatcharr agent "worked", but the bridge never received any lists, so every movie category showed 0 movies and nothing could be synced.

**Why:** the agent starts by taking a lock so two runs can't overlap, using the `flock` tool. QNAP's shell doesn't have `flock`. The agent treated that as "another run is busy", quit with success and did nothing. The installer then judged its first dump only by that exit code, so it printed "Dump sent to the bridge" when nothing had been sent.

**Fix:** if `flock` is missing, the agent now uses a lock folder with the running process's id, so it still runs one dump at a time, takes over a lock left behind by a run that died, and releases its own lock when it finishes. The installer now says the first dump was sent only when the agent itself reports "dump sent"; otherwise it says it failed and shows the output.

**If you installed the agent already on a NAS:** run the Setup tab's Dispatcharr command again, as root. It replaces the agent with this version.

### The Catalog tab explains why every category shows 0 movies

**What happened:** with the agent's lists missing, the category list loaded (396 names) but every count was 0, with nothing saying why. A new user can't tell this from "I haven't selected anything".

**Fix:** when categories are loaded and all of them show 0 movies, the Categories panel now says that the Dispatcharr agent hasn't sent its lists, and points to **Settings → Setup**, Step 2, with an **Open Setup** button. It goes away once the lists arrive and you reload categories.

### Plex Test catches a library id of the wrong kind

**What happened:** the movie library id defaults to `7`. On one Plex server, 7 happened to be the TV library, so the id existed and Test said nothing was wrong while the Plex VOD Library check failed.

**Fix:** **Settings → Plex → Test** now also checks the kind. A movie library id that is a TV library, or a fallback series id that is a movie library, is reported as "Wrong kind", for example "movie library 7 is a TV library, not a movie library".

### The Watch List no longer shows a "next air" date that has already passed

**What happened:** after the last Maigret episode aired and all six episodes were activated, the Watch List still showed "next air 22 Nov", weeks later.

**Why:** the next air date comes from a stored TMDB record of the whole show, which the bridge keeps for months. The episode lists refresh every few hours, but that stored record doesn't, so it still held the date from before the episode aired.

**Fix:** a stored next-air date that is already past is never shown. The bridge asks TMDB once for a fresh record of that show (and keeps it, so this is once per show) and shows the new date if there is one, and nothing otherwise.

### The ticket report shows whether categories and the agent's lists are in place

The report now includes how many movie categories are loaded, how many have movies behind them, how many are selected, and the age of each list file the agent uploads (or "missing"). Before, "0 movies" could not be told apart from "no category selected" or "agent never sent anything" without reading the log. These are counts and ages only, no names or contents.

### NAS setup wording

- The Setup card and the install guide said Plex or Jellyfin "must run as a container" on a QNAP or Synology. That was never proven. They now say a container is what we have tested, that the NAS's own Plex package may also work if it can see the mounted folder, and how to check (run `ls` on the movie folder and look for the movie file names).
- The install guide now says that on a NAS each Plex TV library should point at a series category folder, not the series folder itself, because the series folder holds one folder per category and Plex would take those for shows.

### Coming next: updated NAS setup steps, focused on QNAP

The QNAP install showed where the NAS steps in the Setup tab and the install guide are thin: the order of the steps, how to check each one worked, where each command runs (the QNAP itself versus the machine that runs Dispatcharr), and how to schedule the agent on a QNAP, which has no normal cron. A follow-up release will rewrite the NAS steps with a check after each step, built from what the real QNAP install needed. The wording changes above are a first step. The NAS steps are still marked untested until that release.

### Details
- Files changed: `app/setup_templates/dispatcharr.sh` (lock fallback, first-dump result), `app/series_watch.py` (past next-air date), `app/connection.py` (library kind check), `app/ticket_collect.py` (category and agent-file lines), `app/templates/index.html` (zero-count note, NAS wording), `INSTALL.md`, `app/main.py` (version).
- Tests: new tests for the agent without `flock` (runs and reports sent, takes over a stale lock, skips when another run is alive, releases its lock), the installer's result, the past next-air date (refetch, fresh date, no refetch for a future date), the library-kind check, the ticket report lines and the Catalog note (`tests/test_setup.py`, `tests/test_series_watch.py`, `tests/test_plex_library_test.py`, `tests/test_ticket_collect.py`, `tests/test_catalog_notice.py`). The failing ones failed before the change and pass after. Full suite: 140 passed; `test_windows_mounts_are_drive_paths` fails the same way without these changes and is left out of that count.

---

## [0.47.4] — 2026-12-08

This release rolls up the 0.47.2 and 0.47.3 changes. Those two were built and tested on a live bridge but never published on their own: while checking 0.47.3 we found the 0.47.2 refresh brought in the long episode titles behind the file-name problem below, so all three ship together as 0.47.4.

### New episodes are now picked up when the provider has them

Series Watch used to read Dispatcharr's saved copy of each show's episode list. That copy can be days out of date, so an episode that had already aired could be missing from the bridge and never auto-added. Series Watch now asks Dispatcharr to re-read each show that is still being watched (continuing shows and shows with missing episodes) before it checks for new episodes. This is a few requests per day, and only for the shows on the watch list.

- **Before:** a newly aired episode (Maigret S02E06) was not in the catalog and was never auto-added.
- **After:** the next watch run found it, queued it, and the watch list showed every show as up to date.

### Series Watch activity shows what happened to an episode

An episode the watch added used to read "Queued" in Recent activity and in the header bell forever, even after it was activated. Those lines now check the episode's current state and change to "Activated" once the episode is ready.

- **Before:** an episode that was already activated still read "Queued".
- **After:** the same line reads "Activated".

### New episodes keep one file name

With the refresh above, a new episode's title can arrive as "Show - S02E06 - Title". The episode's info file (.nfo) was saved under that long name, while its video later showed under the short name, so the two no longer matched in Plex. The bridge now strips the "Show - S02E06 - " part before naming either file, and rewriting an episode clears any older info file saved under another name.

- **Before:** `Maigret - S02E06 - Maigret - S02E06 - The Yellow Dog (2) [id].nfo`
- **After:** `Maigret - S02E06 - The Yellow Dog (2) [id].nfo`, the same pattern as the other episodes.

Episodes already saved under a long name are fixed the next time their show's files are rewritten (for example by Reactivate).

### The Plex mount warning names the file

When the red "Plex can't see some bridge titles" banner appears, it now says which file Plex failed to open, so you can tell a broken mount from one stale title.

### Details
- Files changed: `app/series_watch.py` (forced refresh, live activation state), `app/series_generator.py` (`clean_episode_title`, stale NFO cleanup), `app/plex_mounts.py` (file name in the warning), `app/templates/index.html` (Activated wording), `app/main.py` (version).
- Tests: new tests for the forced refresh, the live activation state and the file naming (`tests/test_series_watch.py`, `tests/test_episode_filenames.py`). The naming tests failed before the fix and pass after. Full suite: 127 passed, 1 failed; the failure is `test_windows_mounts_are_drive_paths`, which also fails without these changes.

---

## [0.47.1] — 2026-12-07

### QNAP and Synology in the Setup tab, and the Dispatcharr agent on a NAS

The Setup tab now has **QNAP** and **Synology** under **It runs on**. Picking one fills in sensible folders for that NAS (`/share/Container/vod-bridge...` on QNAP, `/volume1/docker/vod-bridge...` on Synology) and shows steps worded for Container Station or Container Manager. They tell you to make the folders in File Station, and say clearly that Plex or Jellyfin must run as a **container**: the NAS's own Plex package can't see the mount. **Other NAS (Docker)** keeps the steps it had before.

If Dispatcharr runs on a NAS, step 2 of the Setup tab has a new **Install folder** box (leave it blank for the usual `/opt/vod-plex-bridge`) and a short note, "Dispatcharr on a QNAP, Synology or other NAS?", with the steps. A folder on a data volume survives firmware updates; the agent's log goes in the same folder. The Dispatcharr command also copes better on a NAS: it finds `docker` in the usual QNAP and Synology places, and if the NAS has no cron service it still finishes the install and the first send, then prints the two scheduled tasks to add (every minute and every 12 hours) instead of stopping.

**Upgrading:** nothing changes for installs that are already running. To use the new options, open the Setup tab, set the options, press **Save** and copy the command again. Existing setups keep the same folders, log and schedule as before. The NAS steps are still **untested** on real QNAP and Synology hardware.

### Details
- Files changed: `app/setup_scripts.py` (`qnap`/`synology` systems and default folders, `dispatcharr_install_dir` answer), `app/setup_templates/dispatcharr.sh` (install folder, agent log and docker path kept in `agent.conf` only when needed, no-cron message, `--uninstall` also finds the folder from the cron line), `app/templates/index.html` (system list, Install folder box, NAS notes and steps), `app/main.py` (version), `tests/test_setup.py`, `INSTALL.md`, `docs/USER_GUIDE.md`, `README.md`.

---

## [0.47.0] — 2026-11-19

### Tickets: send us a troubleshooting report from inside the app

When something looks wrong, you can now send us everything we need to help, without screenshots or copy and paste.

Open **Maintenance → Tickets**.

1. Press **Collect report**. The bridge gathers its logs, the proxy activity log (including the last few archived logs, so a restart does not hide what happened), the library state (activated and dead movies, activation queues, what Plex has read and which titles have learned parts of the file, with the reason whenever learning was skipped), health history, disk and memory use, library mounts, what Plex and Jellyfin/Emby are doing (sessions, activities, library paths, scan settings, recent Plex play history and transcodes) and Dispatcharr's status.
2. **Read it before you send it.** Provider names, accounts, addresses, tokens, passwords and emails are replaced with placeholders such as `<PROVIDER-1>` and `<IP-2>`. The text you see is exactly what is sent.
3. Add a note about what you are seeing, then press **Submit ticket**. You get a ticket number like **VPB-3**. Quote it when you contact us.

The report is encrypted on your bridge before it leaves, and only we can open it. Tickets you send are listed on the right so you can refer back to the number. If we cannot be reached, the ticket is kept: use **Retry** later, or **Download** it and send the file to us.

- Tickets can be deleted from the list: press **Select** next to *Your Tickets*, tick one or more (or **All**), then **Delete**. This only removes them from your bridge; a ticket already sent stays with us, and an unsent one cannot be recovered.
- One ticket per minute, to keep accidents from flooding us.
- The report is capped at about 1.5 MB. If the logs are bigger, the oldest lines are dropped first.
- Nothing is sent until you press Submit, and no provider is contacted to build the report.

### Details
- Files changed: `app/tickets.py`, `app/ticket_collect.py`, `app/ticket_scrub.py`, `app/ticket_seal.py`, `app/log_ring.py` (all new), `app/api.py` (`/api/tickets/*`), `app/database.py` (`tickets` table), `app/main.py` (log ring, version), `app/templates/index.html` (Tickets tab).
- `tools/decrypt_ticket.py` is the maintainer-side decryptor.

---

## [0.46.3] — 2026-11-17

### Fewer Dispatcharr connections when Plex refreshes your library

**Reported by Zedan.** A Plex library refresh (not a play) could still be sent to Dispatcharr, which opens a provider connection each time. The bridge only saved a guess at the start and end of each file, and Plex reads a little more than that during a scan.

The bridge now remembers what Plex actually reads.

- The first time Plex reads past the saved start or end of a title, the bridge fetches that range once and keeps exactly what Plex took. Later refreshes get it from the bridge, with no Dispatcharr connection.
- Movies and series episodes are both covered.
- Playing a title is not affected: reads past what was kept still go to Dispatcharr as before.
- Newly activated titles now save a **1 MB** end of file (was 256 KB), because Plex's end-of-file read was larger than 256 KB.

**What to expect.** In three forced refreshes of a movie library, nothing was sent to Dispatcharr after the first pass. Plex reads a bit deeper into some titles on each refresh, so a few can still redirect once a title has used its allowance (4 captures, 32 MB). This lowers refresh connections but does not remove them. We are still looking into why Plex keeps reading deeper.

### Also in this release (0.46.2)
- **Tracearr users: update, then run Command A again from Setup.** Command A could fail with `remount-ro ... operation not permitted` because the dump script copied files out of the Dispatcharr container with `docker cp`, which breaks on LXC hosts when Tracearr's compose adds read-only mounts. The script now reads the files with `docker exec ... cat`.

### Details
- Nothing to change after updating. The new table is created on start and ranges are learned as Plex scans. Expect one extra provider connection per title the first time Plex reads past its saved ranges.
- A learned range is tied to the file (uuid, stream, size) and is dropped and learned again if the file changes.
- Episode redirects now show in the proxy log as "Episode redirecting to Dispatcharr proxy".
- Titles already activated keep their old 256 KB end of file and rely on learning.
- Files changed: `app/range_learn.py` (new, fetch/keep/serve learned ranges), `app/proxy.py` (movie and episode paths use them), `app/database.py` (`learned_ranges` table), `app/api.py` and `app/cache_fill.py` (1 MB end of file), `setup/dump_mappings.sh` (`docker exec cat`).

## [0.46.2] — 2026-11-17

### Fixed
- **The Dispatcharr setup command (Command A) failed with "The first dump failed ... remount-ro ... operation not permitted".** The dump script copied its output files out of the Dispatcharr container with `docker cp`. `docker cp` mounts the container's filesystem and re-applies every read-only bind mount the container has. On a Docker host that runs inside an LXC (for example Proxmox), that fails when the Dispatcharr container has read-only bind mounts of `/proc` or `/sys/fs/cgroup` files, so the dump could never finish. The script now streams each file with `docker exec ... cat`, which does not touch the container's mounts. Nothing else about the dump changed.
- **Seen with Tracearr.** Tracearr's compose file adds read-only bind mounts such as `/proc/meminfo -> /run/tracearr-sse-metrics-lxc-meminfo` and `/sys/fs/cgroup/* -> /run/tracearr-sse-metrics-lxc-cgroup/*` to the Dispatcharr container. The first install worked and later runs failed once Dispatcharr was recreated with those mounts. You are affected only if **both** are true: Docker runs inside an LXC, and the Dispatcharr container has read-only bind mounts like these (Tracearr is the known cause). Other setups were never affected.

### Upgrade notes
- **Existing installs:** the fixed script reaches your Dispatcharr machine when you run Command A again from **Setup**. Until you do, the scheduled dump keeps using the old script and keeps failing in the case above. After rebuilding or pulling this version, copy Command A again and run it.
- To check whether you are in the affected case, run `docker inspect <dispatcharr container> --format '{{json .Mounts}}'` and look for read-only `/proc` or `/run/*cgroup*` binds.

## [0.46.1] — 2026-11-09

### Added
- **Notification bell in the header.** It shows an unread count and, when opened, lists the last 30 days of Watch List activity (episodes added automatically, episodes available to add, shows that need a library, new seasons). Opening it marks everything read, and the read mark is kept on the server. Click an item to jump to the Series tab.
- **The Dispatcharr IP in the header is blurred by default.** The first two parts stay readable and the rest is blurred. Click it to show the full IP (and its location on hover), click again to hide it, and use the copy icon to copy it.

### Changed
- **Real Plex totals on the category bars.** The Movie Categories and Series Categories bars now show what is in your own Plex libraries next to what the bridge has activated. Movies read `Non-Bridge Movies 568 · Bridge Activated 12`. Series read `Non-Bridge Shows 108 · Episodes 2,217 · Bridge Activated 5 shows · Episodes 66`. They replace the old "In Plex: 568 movies, 108 series, 39 episodes" message, which counted only bridge catalog items that also exist in Plex, so the episode figure was far too low.
- The non-bridge counts come from the main **Movies** and **TV Shows** libraries only. Bridge, plugin and recordings libraries are left out. If your libraries have other names, set `PLEX_MAIN_MOVIE_LIBRARY` and `PLEX_MAIN_SHOW_LIBRARY`.
- The totals are saved when **Scan Plex Library** runs (and in the Daily Run), so they stay visible after a reload. Hover for the time of the last scan. They show `-` until the first scan.

## [0.46.0] — 2026-11-08

### Added
- **Series Watch List: new episodes of active shows are added automatically.** If a show is activated and a new episode appears at the provider later, the bridge now queues it for activation by itself. The check runs after every series catalog sync (about four times a day) and in the Daily Run, so a new episode gets about six looks a day. It uses Dispatcharr's cached data only and makes no provider connection.
- **Watch List panel on the Series tab** (collapsible, in table form). It lists active shows that are still gaining episodes or have aired episodes not yet activated, with the season, episodes activated against episodes aired, what each show is waiting for, and the next air date. A **Check Now** button runs the check on demand, and a Recent activity list shows what was queued.
- **Completeness is judged by episodes aired, not by show status.** The bridge compares your activated episodes with the aired episodes per season from TMDB (episode air dates, so unaired episodes are not counted as missing). A show that has Ended but has only 10 of 12 aired episodes activated stays on the list.
- **Per-show setting**: **Add automatically** (default), **Notify only**, or **Off**.
- A new season, a show with no library, and Notify-only shows are reported on the list and never queued.

### Notes
- Only episodes that first appear at the provider after a show was activated are added automatically. Episodes that were already there, and any you chose to leave out, are listed but never added behind your back.
- Each episode is handled once. If you remove an episode that was added, it is not added again.

## [0.45.2] — 2026-11-04

### Added
- **Continuing / Ended badge on series cards.** Each series card shows whether the show is still airing, using the show status from TMDB, the same information Sonarr shows. **Continuing** (green) covers TMDB's *Returning Series*, *In Production*, *Planned* and *Pilot*. **Ended** (red) covers *Ended* and *Canceled*. Shows without a TMDB match have no badge. The badge sits at the bottom right of the card, next to the language tag. Existing series get their status from the local TMDB library on the next series TMDB enrichment (after a series catalog sync or in the Daily Run), and only titles missing from it are fetched from TMDB. A show TMDB later marks as changed, for example when it is cancelled, is checked again on the next pass.

### Changed
- Episode lines in the proxy activity log now name the show, season and episode, for example "The Walking Dead - S02E05 - What Will Survive", in the same form as Now Playing. Before, they showed only the episode name.

### Fixed
- **A scheduled catalog sync no longer runs straight after a manual one.** Clicking **Sync Series Catalog** (or the movie catalog sync) didn't restart the sync schedule's clock. If a scheduled sync was due, it started as soon as yours finished, while your sync was still applying TMDB data. Any full sync now restarts the clock, and only one series sync runs at a time. A second request is ignored while one is still running.

## [0.45.1] — 2026-11-03

**0.44.0 and 0.45.0 were never released on their own.** They were developed and tested locally, and 0.45.1 is the first published release that contains them. If you're upgrading from 0.43.0, you get everything listed here, including the items marked *(0.44.0)* and *(0.45.0)*.

### Upgrade notes (from 0.43.0)
- Update the bridge image, then **run Command B again on each Plex/Jellyfin machine** (Settings → Setup). That adds the cache limit to the rclone mounts, installs the disk report timer for the disk gauge, and repairs a hand-made bridge mount whose remote went missing. Command A doesn't need to run again.
- After changing a machine's **Cache limit (GB)** later, press **Save** and run its Command B again.
- No database steps are needed. New tables and columns are added on first start, and episodes that are already active get their head/tail cache from the background queue, one short provider connection each.

### Added
- *(0.44.0)* **Shift+click** selects a range of movie cards.
- *(0.44.0)* **Activation popup.** Activating movies opens one popup with a library picker for all of them, a warning for two or more, and the free provider slots per account.
- *(0.44.0)* **Activation queue.** Movies are activated one at a time, 5 seconds apart. If no provider account has a free slot, the movie waits and is checked again every 10 minutes instead of failing. A queue pill shows progress; click it to see or remove queued movies.
- *(0.45.0)* **Activate several series at once.** Tick series cards (shift+click for a range), then **Activate** opens a wizard with one step per show and a Review step. Each step picks the library and either all seasons or the seasons and episodes you choose. Nothing is queued until **Add N episodes**. Episodes are added by a background queue, with one Plex scan per library when it finishes.
- *(0.45.0)* Series cards show provider and language tags.
- **The bridge warns when Plex can't see its folders.** Every 30 minutes, and in the Daily Run, the bridge asks Plex about each folder it serves (movies, movie categories, series) that has active titles. It checks that a Plex library uses the folder and that Plex can still read the newest file there. If the rclone mount on the Plex machine has stopped, a red banner appears at the top of every page. It names the folder and the Plex machine, and its **Show the setup command** button opens Settings → Setup at that machine's command, which restarts or repairs the mount. The Health tab shows the same live result, and the Daily Run report shows `Plex mounts: FAILED`. The check uses the Plex API and the bridge's database only; it never contacts a provider. The last result is at `GET /api/plex/mounts`, and **Check again** in the banner runs it at once.
- **Single-show view uses the wizard layout.** Clicking a series card opens the show in the Activate wizard's layout instead of the old episode table. Active episodes can be deactivated or reactivated there, and **Refresh episode list** re-reads the show from Dispatcharr.
- **Select all and shift+click ranges** for seasons and episodes in the wizard.
- **Series per page** selector (60, 100, 200 or 300), remembered by the browser.
- **Back to top** button on every page.
- **Episodes get a head/tail cache, like movies.** After episodes are added, the bridge reads the start (6 MB) and end (256 KB) of each one and stores them with its real file size. Plex's scans and analysis then read those parts from the bridge instead of the provider. The reads go one at a time through the activation queue, 5 seconds apart, before the series Plex scan (which waits at most 15 minutes for them), and only while a provider account has a free connection. Episodes played in the last 3 hours are left alone. A failed read is retried after 1 hour, 6 hours, then daily, and never marks anything dead. Episodes already active when you update are cached the same way.
- The wizard's Review step says that adding episodes opens one short provider connection per episode, with an extra warning for batches over 20 episodes.
- **Cache limit for the rclone mounts.** Each media machine's Setup card has a **Cache limit (GB)** setting (default 20 GB, shared by that machine's mounts). Command B writes it into the mounts as `--vfs-cache-max-size`. With rclone 1.64 or newer it also adds `--vfs-cache-min-free-space 5G`. The full rclone cache stays on because it lets Plex seek without opening new provider connections. Copies are still removed 10 minutes after playback stops, the oldest go first once the limit is reached, and a title that is still playing is never removed. **After changing the limit, press Save and run Command B again on that machine.** The limit only takes effect when you do, and until then the Setup and Health tabs say the machine still uses the old limit. A working hand-made rclone unit that Command B leaves alone doesn't get the limit; Command B warns about it, and `--replace` swaps it for the bridge's own.
- **Disk gauge for media machines.** Command B installs `vod-bridge-disk-report.timer`, which sends the machine's disk size, free space and rclone cache size to the bridge every 5 minutes. The cache size includes a hand-made bridge mount that Command B left in place. A gauge on the Health tab and on the machine's Setup card shows them, and turns yellow below 20% free and red below 10%. Nothing else is sent. Run Command B again on existing machines to get it.

### Changed
- **A movie's head/tail cache is refilled after a failover.** Switching to another stream, or a new UUID from Dispatcharr, clears the cache, and until now it stayed empty, so Plex's later scans reached the provider. The activation queue now refills it the same way as episodes, skipping movies that are playing or were played in the last 3 hours.
- An episode's cache is cleared when Dispatcharr gives it a new UUID, when it is deactivated, and when playback switches to a different provider account than the one the cache came from.
- Now Playing shows the show name for Plex episodes, in the same form as Jellyfin: "Show - S01E02 - Episode".

### Fixed
- **Command B (media setup) could break a hand-made rclone mount.** When it rewrote `rclone.conf`, it removed every remote named `vodbridge-movies`, `vodbridge-movies-cat` or `vodbridge-series`, including one that a separate, hand-made rclone unit used. The running mount kept working until its next start, often a reboot, and then failed on every restart while Plex showed an empty library. Command B now leaves any remote that another rclone unit uses, and its own mount takes a spare `-setup` name if needed. If a hand-made unit's bridge remote is already missing, Command B puts it back and restarts the unit, so re-running Command B repairs an affected host. Its final check also reports any rclone unit whose remote is missing from its config. This only affected hosts with a hand-made rclone unit that used one of those exact remote names. Command B is served by the bridge, so updating the bridge updates it.
- When Command B asks to replace a hand-made rclone unit that isn't working, it now shows that unit's actual `ExecStart` line (it showed `ExecStartPre` before).

## [0.43.0] — 2026-10-27

### Added
- **Scheduled catalog syncs.** **Settings → Sync schedule** sets how often the movie catalog and the series catalog sync from Dispatcharr: Off, or every 1, 2, 3, 4, 6, 8, 12 or 24 hours, each on its own. New, removed and renamed titles then show up during the day instead of waiting for the 6:00 AM Daily Run. A scheduled sync does the same work as the **Sync** button, including metadata enrichment. It is skipped while the same sync or the Daily Run is running, and starts on the next minute's check once that finishes. Saving a new interval restarts its clock, so the first sync runs one interval after you save. Both are Off by default.

## [0.42.0] — 2026-10-27

### Added
- **Titles and posters come from TMDB, for movies and series.** Dispatcharr keeps the name a title had when it was first imported, so a title imported under another language's name (for example "30 Monedas (es)") kept that name in Plex. The bridge now uses TMDB's title for anything with a TMDB ID, so names are consistent whatever languages your categories allow. Lookups use the local TMDB library first and call TMDB only on a miss. Locked titles, and titles without a TMDB ID, keep Dispatcharr's data. Show folder names never change. A renamed movie gets a new file name under the same `{tmdb-<id>}` hint, so Plex matches it to the same item on its next scan.
- **Series TMDB enrichment.** Series now get TMDB's title, poster, plot, genre and year, the same as movies. It runs after a series catalog sync and in the daily run. Every series with a TMDB ID is checked once, and again only when Dispatcharr's data for it changes. Re-syncing no longer reverts a TMDB title. An existing `tvshow.nfo` is rewritten in place when its metadata changes.

### Fixed
- **Provider posters that no longer load were kept.** A TMDB title-search match now replaces the provider's poster instead of only filling a missing one. Series on dead provider image links get TMDB's poster from series enrichment.
- **Status stuck on "Enriching..." after a catalog sync.** The sync now finishes as idle with a summary, for example `Synced … · Metadata: 120 filled from Dispatcharr, 85 updated from TMDB, 4,200 queued for the next run`.
- **Most movies never got TMDB metadata.** TMDB enrichment only checked movies whose Dispatcharr data had changed, so movies imported before that change tracking existed were never enriched. Every movie with a TMDB ID that hasn't been checked is now queued. Each run works through up to 5,000, answered from the local TMDB library first. A TMDB ID that returns 404 is checked once and not asked again. A temporary TMDB error leaves the movie queued.
- **Each sync re-asked the same 1,000 movies for provider metadata.** The provider-info pass picked movies by missing fields, and most stayed "missing" because the provider doesn't supply some of them (backdrops, for example). Each call can reach the provider through Dispatcharr, so the same movies were re-fetched on every sync. Each movie is now asked once (activated movies first, then newest), and asked again only when Dispatcharr's data for it changes. Activating a movie still fetches its stream details on demand.
- **Language detection retried the same titles every run.** Titles that TMDB doesn't have, or that have no language, are now checked once. The language is also taken from the TMDB metadata pass, so most movies don't need a separate lookup.
- TMDB title search now works through activated and newest movies first instead of in arbitrary order.

## [0.41.2] — 2026-10-26

### Added
- **Activity indicator.** A spinning pill next to **Scan Plex Library** shows what's running (activating, moving or deactivating movies or episodes) and ends with a ✓ or ✕ result. Cards and counts update without reloading the page.
- **Card Activate asks where the movie goes.** The card's **Activate** button opens a window with **Auto category**, **Default library**, every movie category, and **+ New category…**, which creates the category and its Plex library and activates the movie into it in one step.
- **Click a movie category to see its movies.** Clicking a row in **Movie Categories** (Default included) shows only the movies active in that library, like series categories. Click it again or **Back to catalog** to return.

### Changed
- **Plex matches bridge titles by TMDB ID.** Movie files and series show folders, as the bridge lists them to Plex, now carry Plex's exact-match hint, for example `The Lost Ones (2014) {tmdb-433534} [3331028].mp4` and `Verna {tmdb-480014}/`. Plex no longer guesses from title and year, which picked the wrong film when the provider's year differed from TMDB's. Titles without a TMDB ID keep the old name. Only the names Plex sees change: the bridge's STRM folders, your other Plex libraries and the `[id]` that links a file back to the bridge stay the same.
- **New logo.** The VPB logo now sits next to the app name in the top-left corner and on the sign-in page, and is used for the browser tab icon (favicon), the home-screen icons and the README.

### Fixed
- **A newly activated movie sometimes didn't appear in Plex.** The rclone mount on the Plex host caches each folder listing for a minute. A scan fired right after activation could read the old listing and find nothing new, which was more likely when the folder had just been listed. The bridge now scans again about 70 seconds later, once that cache has expired. Several activations in a row share one follow-up scan per library.
- **Slow Plex scans after activation in redirect mode.** Redirect mode sent Plex's scan reads of a movie's start and end to Dispatcharr instead of answering them from the copy saved at activation. Those reads are now served by the bridge in both modes; only playback is redirected.
- **Now Playing listed bridge movies under "Other media".** Sessions are now also matched by Plex library, so a bridge movie whose file path doesn't match still shows as a bridge title.
- The generated Command B rclone mounts now use `--timeout 30s`, so a stalled read fails and retries instead of hanging a Plex scan for the 5-minute default.

### Upgrade notes
- This release also includes 0.41.1, which was never published on its own.
- **Already-matched titles keep their Plex match.** The new names appear on the next scan, but Plex only uses the TMDB hint when it matches an item for the first time. If a title is already matched to the wrong film, use **Fix Match** in Plex and search `{tmdb-<id>}` (for example `{tmdb-433534}`), or remove it from the library and scan again. Empty the library's trash afterwards if an old entry lingers.
- To pick up `--timeout 30s` on an existing Plex/Jellyfin host, run **Command B** again from the Setup tab. Nothing else is needed.

---

## [0.41.1] — 2026-10-26

### Changed
- **Movie Categories panel is now on the Movies tab.** It sits at the top of the Movies tab, collapsible, the same way **Series Categories** sits at the top of the Series tab. Add a category there and it appears in the selection bar's picker next to **Auto category** and **Default library**. It used to be on the Catalog tab, so the Movies tab only offered Auto and Default.

---

## [0.41.0] — 2026-10-26

### Added
- **Movie categories.** Movies can now be split into categories the way series are. Each category has its own folder under `/vod-movies/<folder>/` and its own Plex Movies library, which the bridge can create for you. Set them up in the new **Movie Categories** panel (moved to the top of the Movies tab in 0.41.1). A category can list provider categories, so **Auto category** activation sends matching movies to it. Everything else stays in the **Default** library at `/vod/`, as before. A movie is only ever in one place, so it never shows up twice in Plex.
- **Category picker and Move in the Movies selection bar.** Activate into Auto, Default or a named category. **Move** sends already-active movies to another category. Cards show which category a movie is in.
- **Settings → Plex movie category mount root** (default `/mnt/vod-bridge-movies`), plus a matching folder field on each machine card in the Setup tab.
- **Jellyfin and Emby in Now Playing and Health.** Add their URL and API key under **Settings → Media servers**. Their sessions appear in **Streams → Now Playing**, tagged by server, and each server gets a Health card.
- **Every section and panel can be collapsed.** Panels start closed, and the browser remembers which ones you opened.

### Changed
- The series category table shows **Active Shows** and **Active Episodes** instead of the total series count.

### Upgrade notes
- **Run Command B again** on each Plex/Jellyfin machine (Setup tab). It adds the third rclone mount, `/mnt/vod-bridge-movies`, that category libraries point at. Existing mounts are left as they are. If Plex or Jellyfin runs in Docker, also add the `/mnt/vod-bridge-movies:/mnt/vod-bridge-movies:ro,rslave` volume line and recreate the container. See "Upgrading from 0.40 or earlier" in INSTALL.md.
- Movies that were active before the upgrade stay in the Default library. Nothing moves until you use **Move**.
- Jellyfin libraries for movie categories are still added by hand. Point a Movies library at the category's sub-folder of `/mnt/vod-bridge-movies`.

---

## [0.40.1] — 2026-10-26

### Added
- **Display size (Settings → Display).** Auto, the default, scales the whole app up on windows wider than 1920 pixels, up to 200%. Phones and normal screens stay at 100%. A fixed size from 80% to 200% can be chosen instead. The choice is saved per browser.

### Changed
- **Clear Catalog** and **Clear STRMs** now appear only on the Catalog tab.
- On phones the header wraps onto several lines, so the page no longer scrolls sideways.

---

## [0.40.0] — 2026-10-25

### Added
- **Setup tab.** A five-step guide that opens on first sign-in: bridge address, Dispatcharr host, media server machines, libraries, done. Each step has a light that turns green when the bridge confirms it worked.
- **Command A for the Dispatcharr host.** One pasted command installs a small agent with `/etc/cron.d/vod-plex-bridge`. The agent makes the mapping files and uploads them to the bridge.
  - It checks every minute whether the Daily Run or **Run Now** wants fresh files, and sends them every 12 hours anyway.
  - It no longer matters whether the bridge's data folder is on the Dispatcharr host. The old `.dump-trigger` file and hand-made cron lines still work.
- **Command B for each Plex/Jellyfin machine.** One pasted command per machine card does the rclone setup that used to be done by hand. It:
  - installs rclone and FUSE,
  - adds the `vodbridge-movies` and `vodbridge-series` remotes,
  - starts `rclone-vod-bridge-movies.service` and `rclone-vod-bridge-series.service`,
  - checks the mounts as the Plex/Jellyfin user and reports back.
  - Notes:
    - Working older mounts are left alone.
    - In a Proxmox LXC without FUSE, it says how to turn FUSE on.
    - Safe to run again.
- **Optional Rclone Manager** per machine, installed by Command B when ticked on the card first. A new **Maintenance → Rclone** sub-tab and the Health tab link to it.
- **Create Plex movie library** in Setup step 4. It makes the Movies library at the movie folder and saves its ID in Settings.
- **Filled-in manual steps** for Unraid, Windows, macOS and NAS media machines, and for Plex/Jellyfin in Docker. They are marked untested.
- **Private setup link.** The commands contain a link that can be replaced from the Setup tab; old commands then stop working.
- Screenshots and diagrams in the docs.

### Changed
- **INSTALL.md rewritten** around the Setup tab, with step-by-step Plex and Jellyfin library instructions and troubleshooting. The README quick start and the User Guide follow it.
- **Docs now say plainly that the bridge is for a few titles at a time** (2–3 movies, or one season of 10–15 episodes), and that every activation and every Plex/Jellyfin scan of a new title uses a Dispatcharr connection slot. Redirect mode is marked "use with caution", with a VPN on the Plex/Jellyfin machine recommended.
- **The compose example uses the published image** (`ghcr.io/knmplace/vod-plex-bridge`) instead of building from a clone.
- Mount roots in Settings can be Windows drive paths (for example `V:\`).
- Deleting a Plex library waits up to 60 seconds, since Plex can be slow to drop one.

### Removed
- The "rclone must be set up by hand" requirement. A manual setup is still described in INSTALL.md for anyone who'd rather not paste a command.

---

## [0.39.0] — 2026-10-25

### Added
- **Redirect targets in the proxy log.** In redirect mode, the log line now names the account and stream the playback went to, for example "via Account A, stream 1234".
  - It notes when a fallback account was used because the primary was full, and when all accounts were full.

### Changed
- **One redirect log line per playback.** Plex re-requests a title every minute or two while it buffers, and each repeat used to add another line. Now a redirect is logged once, then again only after 15 minutes of quiet, or as "Redirect switched to …" when the stream changes.

### Removed
- The **Detect Language** button in the Movies selection bar, and the API endpoint behind it. The Daily Run detects languages for new movies, and per-movie detection is still available from a movie's details.

---

## [0.38.1] — 2026-10-25

### Changed
- **Settings → Providers (XC)** is now read-only and labeled with a **Future — pending** badge.
  - Every stream runs through Dispatcharr, which holds the provider logins itself. The bridge never contacts a provider, so logins entered here would never be used.
  - The list is grayed out and has no row actions. The Add button is disabled.
  - The API refuses provider writes with a 403 error. Migrated rows are still listed.

## [0.38.0] — 2026-10-25

### Added
- **Multiple Dispatcharr instances** under Settings → Dispatcharr, each with Test, Make primary, Edit and Delete.
  - The primary instance drives catalog sync and playback.
  - The first instance you add becomes primary. Deleting the primary promotes the next one.
  - A secret left blank on edit keeps its saved value, and **Clear saved value** removes it.
- **Providers (XC)** as a separate list (name, server, login, max streams, priority, active), stored encrypted.
- A one-time migration of the earlier Dispatcharr and XC settings into these lists.

### Changed
- Settings layout is left-aligned and wider.
- The connection-mode switch is removed. Dispatcharr is always the source.
- References to compose files are removed from the UI.

## [0.37.0] — 2026-10-25

### Added
- **Settings tab** with a sidebar per service: Dispatcharr, Plex, TMDB, streaming and paths.
  - Values apply right away, without a restart, except the redirect mode.
  - Keys, tokens and passwords are encrypted at rest, are never shown again, and can be rotated.
  - Plex Test shows the series category → library mapping.
- **Daily Updates tab** under Maintenance. The Daily Run settings and history moved here.
- **Account menu** with a profile and password change.
- The Daily Run report shows TMDB enrichment by source (local library or API call) and which fields changed.
- **TMDB title search** runs inside the Daily Run (step 5a), local library first, and tries each title once.

### Changed
- UI text is brighter and larger.
- The manual "Detect All Languages" and "TMDB Search" buttons are removed, because the Daily Run covers both.
- A saved Plex token is used on the next call, with no restart needed.

## [0.36.0] — 2026-10-24

### Added
- **TV series support**: series scraping, episodes, series STRM/NFO folders and the `/vod-series/` listing for rclone.
  - Series categories, with pruning outside the selected ones.
  - Per-category Plex TV libraries.
  - Season and show cleanup.
- **Redirect streaming mode** (`REDIRECT_MODE`) issues a 302 to Dispatcharr's VOD proxy, with a per-title session cap (`MAX_CONCURRENT_PER_TITLE`). The default mode is still the proxy pipe.
- **Sign-in page**, with the account created on first run.
- **Movies tab** with redesigned cards, trailers, and genre, year and activation filters.
  - An **IN PLEX** badge from Plex presence.
  - Multi-select delete.
- **Maintenance tab**. Proxy log archives and run history can be deleted, one at a time or several at once.
- **TMDB Local** tab and a local TMDB library. Daily-run TMDB enrichment uses the local library first.
- A provider-only panel with lock/unlock. Locked titles skip language detection and TMDB search.
- Adult categories are hidden.

### Changed
- **Dispatcharr is the source of truth at import.** TMDB re-checks run only when a movie's Dispatcharr data changes, tracked by a hash.
- Metadata comes from the host dump, through one shared extraction path for catalog refresh and full sync. This removes thousands of false TMDB re-checks per run.
- The host dump script is hardened.

### Fixed
- Bulk Restore All and Delete All on Dead Movies.
- Plex removal on deactivation.
- Episode activation.

---

## [0.35.9] — 2026-07-04
### Fixed
- Reverted the upstream stall watchdog. A short gap in provider data during playback no longer marks a movie dead. Only a real 5xx from upstream does.

## [0.35.8] — 2026-07-04
### Added
- A loud warning in the Daily Run report when dump regeneration fails or times out, so a stale catalog snapshot is visible.
### Fixed
- The stream-mapping "updated" count now counts only real changes.

## [0.35.7] — 2026-07-04
### Fixed
- Orphaned STRM folders after deactivation. Movies now store a stable `strm_folder`.
- Catalog refresh now fully removes movies that are gone from Dispatcharr (Plex, STRM and database row). Dead movies that are still present get a "try restoring" note.

## [0.35.6] — 2026-07-03
### Fixed
- Several clients can stream the same movie at once.

## [0.35.5] — 2026-07-03
### Fixed
- Browse provider filter.

## [0.35.4] — 2026-07-02
### Added
- **Daily Run** at 6am: dump regen, categories, catalog, stream mapping, provider info, stream-id refresh and language detection, plus a manual Run Now.

## [0.35.3]
### Fixed
- Restoring a dead movie.

## [0.35.2]
### Changed
- Adaptive throttle peak raised to 2.3x.

## [0.35.1]
### Added
- Error screens for Plex (a short MP4 card for dead, busy or removed movies) instead of HTTP errors.
- Category removal.

## [0.34.0] — 2026-06-28
### Added
- Provider fallback: several streams per movie, with automatic failover on a 500.
- Title parsing, a sticky header, and the CI workflow (beta pre-releases and multi-arch images).

## [0.32.0]
### Added
- Safe refresh with no provider calls.
- Provider-info enrichment.
- 302 redirect mode (later reverted, then reintroduced in 0.36.0 as an option).

## [0.29.0]
### Added
- Rewritten docs, BUILD_SOP, rclone setup docs and Plex Now Playing.
- STRM files are created on activation.
- Probe throttle.

## [0.28.0 – 0.28.5] — 2026-06-27
### Added
- Proxy log archives.
- Catalog sync from the dump file.
- Category counts by provider.
- Configurable `TZ`.
- TMDB language detection, rate-limited and run in the background.

## [0.27.2]
### Fixed
- Raised the idle timeout to stop session cycling, which was getting movies blocked.

## [0.27.1] — 2026-06-26
### Added
- Singleton database connection and multi-select filters.

## [0.23.0] — 2026-06-24
### Added
- One persistent streaming connection per movie, with a wall-clock rate limiter.

## [0.17.1] — 2026-06-23
### Added
- Session reuse, endpoint routing, health checks and dead-stream management.

## [0.8.2] — 2026-06-22
### Added
- Stream caching, provider filtering and Plex auto-cleanup.
