#!/bin/bash
# =============================================================================
# VOD Plex Bridge — Dispatcharr Data Dump
# =============================================================================
# Extracts stream mappings, account info, category mappings, and movie metadata from your
# Dispatcharr instance. The bridge needs these files to know which movies
# belong to which provider accounts and categories.
#
# Run this on the same host where your Dispatcharr Docker container is running.
#
# Usage:
#   bash setup/dump_mappings.sh
#
# Environment variables (override defaults):
#   DISPATCHARR_CONTAINER  Docker container name (default: dispatcharr)
#   BRIDGE_DATA_DIR        Path to the bridge's /data volume (default: ./data)
#
# Schedule via cron (every 6 hours) to keep mappings current:
#   0 */6 * * * /path/to/vod-plex-bridge/setup/dump_mappings.sh
# =============================================================================

set -eo pipefail

BRIDGE_DATA_DIR="${BRIDGE_DATA_DIR:-./data}"

# Auto-detect the Dispatcharr container when not set explicitly. A stale
# hardcoded name (e.g. after a host move) used to fail silently for months.
if [ -z "$DISPATCHARR_CONTAINER" ]; then
    DISPATCHARR_CONTAINER=$(docker ps --format '{{.Names}}' | grep -i dispatcharr | head -n 1 || true)
fi
if [ -z "$DISPATCHARR_CONTAINER" ] || ! docker inspect "$DISPATCHARR_CONTAINER" >/dev/null 2>&1; then
    echo "$(date): ERROR: Dispatcharr container '${DISPATCHARR_CONTAINER:-<none found>}' not found - dump aborted" >&2
    exit 1
fi

mkdir -p "$BRIDGE_DATA_DIR"

# Copy a file out of the container atomically so the bridge never reads a
# partially written JSON file.
copy_out() {
    # Stream via `docker exec cat` rather than `docker cp`: cp mounts the
    # container rootfs and fails ("remount-ro ... operation not permitted") on
    # LXC hosts when the container has read-only /proc or cgroup bind mounts.
    docker exec "$DISPATCHARR_CONTAINER" cat /tmp/"$1" > "$BRIDGE_DATA_DIR/.$1.tmp"
    mv -f "$BRIDGE_DATA_DIR/.$1.tmp" "$BRIDGE_DATA_DIR/$1"
}

echo "$(date): Starting Dispatcharr data dump..."
echo "  Container: $DISPATCHARR_CONTAINER"
echo "  Output dir: $BRIDGE_DATA_DIR"

# DUMP_FORCE and DUMP_SIGNATURE are set by the bridge when it serves this script. With them, a
# run that finds nothing changed stops after a few cheap queries. A hand-run copy always dumps.
AGENT_CONF="$(dirname "$0")/agent.conf"
FORCE=${DUMP_FORCE:-1}

# One Python process inside Dispatcharr does everything (starting Django is the slow part).
# It prints "STATE changed|unchanged <signature>"; the files land in the container's /tmp.
RESULT=$(docker exec -i -e DUMP_SIGNATURE="${DUMP_SIGNATURE:-}" -e DUMP_FORCE="$FORCE" \
    "$DISPATCHARR_CONTAINER" python3 - <<'PY'
import os, sys, json, hashlib, logging
logging.disable(logging.CRITICAL)
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'dispatcharr.settings')
sys.path.insert(0, '/app')
real_out = sys.stdout
sys.stdout = sys.stderr = open(os.devnull, 'w')
import django; django.setup()
from django.apps import apps
from django.db.models import Count, F, Max

Movie = apps.get_model('vod', 'Movie')
Series = apps.get_model('vod', 'Series')
M3UMovieRelation = apps.get_model('vod', 'M3UMovieRelation')
M3USeriesRelation = apps.get_model('vod', 'M3USeriesRelation')
VODCategory = apps.get_model('vod', 'VODCategory')
M3UAccount = apps.get_model('m3u', 'M3UAccount')


def write(name, data):
    with open('/tmp/' + name, 'w') as f:
        json.dump(data, f, default=str)


def signature():
    parts = []
    # Movie/Series updated_at is left out: a details lookup bumps it, which is not a new title.
    for model in (Movie, Series):
        parts.append(model.objects.aggregate(n=Count('id'), m=Max('id')))
    for model in (M3UMovieRelation, M3USeriesRelation):
        parts.append(model.objects.aggregate(n=Count('id'), m=Max('id'), u=Max('updated_at')))
    for model in (apps.get_model('vod', 'M3UVODCategoryRelation'), VODCategory):
        parts.append(model.objects.aggregate(n=Count('id'), u=Max('updated_at')))
    parts.append(list(M3UAccount.objects.filter(is_active=True).order_by('id').values_list('id', 'name')))
    return hashlib.sha1(json.dumps(parts, default=str, sort_keys=True).encode()).hexdigest()


try:
    sig = signature()
except Exception:
    sig = ''   # a Dispatcharr version with other models: always dump

account_names = dict(M3UAccount.objects.values_list('id', 'name'))
# Account names only; no credentials are exported.
write('account_credentials.json',
      {str(a.id): {'name': a.name} for a in M3UAccount.objects.filter(is_active=True).order_by('id')})

if sig and os.environ.get('DUMP_FORCE') != '1' and sig == os.environ.get('DUMP_SIGNATURE'):
    print('STATE unchanged ' + sig, file=real_out)
    sys.exit(0)

# Every query is ordered, so identical data gives identical files and the bridge sees no change.
mapping = {}
rels = (M3UMovieRelation.objects.filter(m3u_account__is_active=True)
        .order_by('movie_id', 'm3u_account_id', 'stream_id')
        .values('movie_id', 'stream_id', 'container_extension', 'm3u_account_id'))
for r in rels.iterator():
    streams = mapping.setdefault(r['movie_id'], {})
    if r['stream_id'] not in streams:
        streams[r['stream_id']] = {
            'stream_id': r['stream_id'], 'ext': r['container_extension'] or 'mkv',
            'account_id': r['m3u_account_id'],
            'account_name': account_names.get(r['m3u_account_id'], 'Unknown'),
        }
write('stream_mapping.json', {mid: list(s.values()) for mid, s in mapping.items()})

exclude_ids = set(Movie.objects.filter(name='').values_list('id', flat=True))
by_category = {}
pairs = (M3UMovieRelation.objects.filter(m3u_account__is_active=True, category__category_type='movie')
         .values_list('category_id', 'movie_id').distinct())
for cid, mid in pairs.iterator():
    if mid not in exclude_ids:
        by_category.setdefault(cid, []).append(mid)
write('category_mapping.json', [
    {'id': c.id, 'name': c.name, 'movie_ids': sorted(by_category.get(c.id, []))}
    for c in VODCategory.objects.filter(category_type='movie').order_by('name', 'id')])

# Series categories: active accounts and categories enabled on that account.
by_cat = {}
for cid, sid in (M3USeriesRelation.objects
                 .filter(m3u_account__is_active=True, category__isnull=False,
                         category__m3u_relations__m3u_account=F('m3u_account'),
                         category__m3u_relations__enabled=True)
                 .values_list('category_id', 'series_id').distinct()):
    by_cat.setdefault(cid, set()).add(sid)
names = dict(VODCategory.objects.filter(id__in=by_cat.keys()).values_list('id', 'name'))
write('series_category_mapping.json', [
    {'id': cid, 'name': names.get(cid, str(cid)), 'series_ids': sorted(sids)}
    for cid, sids in sorted(by_cat.items(), key=lambda x: (names.get(x[0], '').lower(), x[0]))])


def records(model, *extra):
    """Rows in the same shape as Dispatcharr's /api/vod/ list responses."""
    for m in model.objects.order_by('id').values(
            'id', 'uuid', 'name', 'year', 'rating', 'genre', 'description', 'tmdb_id',
            'custom_properties', 'logo__url', *extra).iterator():
        logo_url = m.pop('logo__url')
        m['uuid'] = str(m['uuid'])
        m['logo'] = {'url': logo_url} if logo_url else None
        yield m


extra = ['imdb_id'] + [f.name for f in Movie._meta.concrete_fields if f.name == 'is_adult']
write('movie_metadata.json', list(records(Movie, *extra)))

series_accounts = {}
for sid, aid in (M3USeriesRelation.objects.filter(m3u_account__is_active=True)
                 .values_list('series_id', 'm3u_account_id').distinct()):
    series_accounts.setdefault(sid, []).append(account_names.get(aid) or 'account %s' % aid)
series = []
for s in records(Series, 'language'):
    if s['id'] in series_accounts:   # like the API: only series an active account carries
        s['accounts'] = sorted(series_accounts[s['id']], key=str.lower)
        series.append(s)
write('series_metadata.json', series)
print('STATE changed ' + sig, file=real_out)
PY
)
read -r _ CHANGED SIGNATURE <<<"$(grep '^STATE ' <<<"$RESULT" | tail -n 1)"
[ -n "${CHANGED:-}" ] || { echo "$(date): ERROR: the dump inside Dispatcharr gave no result" >&2; exit 1; }

# Tell the bridge what happened (and send the series file, which older agents don't upload).
report() {
    { [ -n "${DUMP_FORCE:-}" ] && [ -f "$AGENT_CONF" ]; } || return 0
    local state="$BRIDGE_DATA_DIR/dump_state.json" changed=true
    [ "$CHANGED" = changed ] || changed=false
    printf '{"changed": %s, "signature": "%s"}' "$changed" "${SIGNATURE:-}" > "$state"
    local args=(-F "dump_state.json=@$state;type=application/json")
    [ "$CHANGED" = changed ] && args+=(-F "series_metadata.json=@$BRIDGE_DATA_DIR/series_metadata.json;type=application/json")
    (
        . "$AGENT_CONF"
        curl -fsS --max-time 120 "${args[@]}" "$BRIDGE_URL/setup/$SETUP_TOKEN/dump" >/dev/null
    ) || echo "$(date): could not report the dump result to the bridge" >&2
}

copy_out account_credentials.json
if [ "$CHANGED" = unchanged ]; then
    report
    echo "$(date): Nothing changed in Dispatcharr."
    exit 0
fi

for f in stream_mapping.json category_mapping.json series_category_mapping.json movie_metadata.json series_metadata.json; do
    copy_out "$f"
done
report
echo "$(date): Dump complete."
