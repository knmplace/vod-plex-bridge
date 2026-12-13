# KNM Media access to the bridge (`/api/knm/`)

A TV app can add titles to Plex through the bridge. Off by default on both sides.

## Approaches considered

1. **App talks to the bridge directly** (chosen). One new API in the bridge.
2. Dispatcharr plugin as a go-between. Rejected: running a plugin action needs a Dispatcharr admin,
   plugins cannot add web routes, and users would have to install and expose one more thing.

## Turning it on

Settings > KNM Media: **Allow KNM Media** (off by default) and **Also allow these Dispatcharr users**
(usernames, comma separated). Dispatcharr admins are always allowed while the switch is on.

## Sign-in

Every request carries `X-Dispatcharr-Key: <the person's Dispatcharr API key>`. The bridge checks it with
`GET /api/accounts/users/me/` on its Dispatcharr instances (primary first). `user_level >= 10` is an admin.
No new password. Results are cached for 60 seconds. `/api/knm/` is outside the web login and does its own check.

Errors are `{"app": "vod-plex-bridge", "error": "<sentence>"}`:

| Status | Meaning |
|---|---|
| 401 | Key missing or not accepted |
| 403 | Switch is off (`"enabled": false`), this user is not allowed, or removal by a non-admin |
| 404 | Title not found |
| 400 | Bad request (the sentence says what) |
| 502 | The bridge could not reach Dispatcharr |

## Routes

### `GET /api/knm/me`
`{"app":"vod-plex-bridge","enabled":true,"allowed":true,"admin":false,"username":"..."}`
A signed-in user who is not on the list gets 200 with `"allowed": false`.

### `GET /api/knm/libraries?kind=movie|show`
`{"libraries":[{"id":"auto","name":"Auto category"},{"id":"default","name":"Default library"},{"id":"3","name":"Kids"}]}`
Movies start with `auto` and `default`, as in the web UI. Shows list only the show libraries (may be empty).
Ids are strings.

### `GET /api/knm/title?kind=movie|show&title=...&year=1999&tmdb_id=603&id=123`
`id` is the Dispatcharr id if the app has it. Match order: `id` (only when the key belongs to the primary
instance, and the row agrees with the `tmdb_id` or title sent), then `tmdb_id`, then title and year. Only
`kind` and one of those is required.

```json
{"found": true, "title_id": 123, "name": "...", "year": 1999,
 "state": "none", "library": null, "locked_library": false, "seasons": [], "watch_mode": null}
```
- `found: false` (status 200): the bridge's catalog does not have it.
- `library` is `{"id":"7","name":"Kids"}`, or null when there is none yet.
- `state`: `none` | `queued` (waiting for a free provider slot) | `active` (in Plex via the bridge) |
  `in_plex` (Plex already has it outside the bridge, so adding it would list it twice).
- Shows: `state` is `active` when any episode is active. `seasons` is
  `[{"season":1,"total":10,"active":0,"in_plex":0,"episodes":[{"id":900,"episode":1,"name":"...","state":"none"}]}]`;
  an episode's `state` is `none` | `queued` | `active` | `in_plex`. The first call for a show may take a few seconds while
  the episode list is fetched. `locked_library: true` means the show already has a library (`library`) and
  stays in it. `watch_mode` is `auto` | `notify` | `off`.

### `POST /api/knm/add`
`{"kind":"movie","title_id":123,"library_id":"auto"}`
`{"kind":"show","title_id":45,"library_id":"3","seasons":[1,2],"add_new_episodes":true}`
`seasons` omitted or null means every season. Episodes Plex already has are skipped. `add_new_episodes` is
optional: left out, the show's Watch List setting is not changed (so "notify only" stays).
`episode_ids` (from `/title`) picks single episodes; when it is sent, `seasons` is ignored.
Returns `{"status":"queued"}`, or `{"status":"already"}` when there was nothing to add.
A movie that is `in_plex` is refused with 400.

### `POST /api/knm/remove` (admin only)
`{"kind":"movie","title_id":123}` / `{"kind":"show","title_id":45,"seasons":[2]}` /
`{"kind":"show","title_id":45,"episode_ids":[900]}`
Removes it from Plex and from the waiting line. Returns `{"status":"removed"}`.

### `GET /api/knm/items`
```json
{"waiting":[{"kind":"movie","title_id":1,"name":"...","year":1999,"poster":"https://...","library":"Kids","note":""}],
 "active":[{"kind":"show","title_id":2,"name":"...","year":2001,"poster":"","library":"Shows","episodes":12}]}
```

## Not in this version
Catalog sync, providers, settings and library creation stay in the web UI.
