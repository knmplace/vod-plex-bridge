"""Setup tab: answer validation, script rendering, and the token-guarded host routes."""
import json
import os
import subprocess
import sys
import tempfile
import time

import pytest

_TMP = tempfile.mkdtemp()
os.environ["DB_PATH"] = os.path.join(_TMP, "vod_bridge.db")
os.environ["SETTINGS_KEY"] = "test-key"
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app"))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import setup_scripts as s  # noqa: E402
from database import init_db  # noqa: E402

GOOD = {"bridge_url": "http://192.168.1.20:8585", "machines": [{"id": "m1", "servers": ["plex"], "os": "linux"}]}


def with_machine(**fields):
    return {**GOOD, "machines": [{**GOOD["machines"][0], **fields}]}


def test_answers_accept_defaults_with_a_real_address():
    a, err = s.validate_answers(GOOD)
    assert err is None
    m = a["machines"][0]
    assert m["movie_mount"] == "/mnt/vod-bridge" and m["want_series"] is True


def test_old_single_answer_set_becomes_machine_one():
    old = {"bridge_url": "http://192.168.1.20:8585", "media_server": "both", "media_os": "linux",
           "media_docker": True, "media_container": "plex", "movie_mount": "/mnt/vb"}
    a, err = s.validate_answers(old)
    assert err is None
    m = a["machines"][0]
    assert m["id"] == "m1" and m["servers"] == ["plex", "jellyfin"]
    assert m["docker"] is True and m["container"] == "plex" and m["movie_mount"] == "/mnt/vb"


def test_only_one_machine_runs_plex():
    two = {**GOOD, "machines": [{"servers": ["plex"]}, {"servers": ["plex", "emby"]}]}
    assert "one machine" in s.validate_answers(two)[1]
    a, err = s.validate_answers({**GOOD, "machines": [{"servers": ["plex"]}, {"servers": ["jellyfin", "emby"]}]})
    assert err is None and [m["id"] for m in a["machines"]] == ["m1", "m2"]


def test_machine_ids_stay_unique():
    a, _ = s.validate_answers({**GOOD, "machines": [{"id": "m2", "servers": ["plex"]},
                                                    {"id": "m2", "servers": ["jellyfin"]},
                                                    {"id": "../x", "servers": ["emby"]}]})
    ids = [m["id"] for m in a["machines"]]
    assert ids[0] == "m2" and len(set(ids)) == 3 and all(s._ID.fullmatch(i) for i in ids)


@pytest.mark.parametrize("url", ["http://localhost:8585", "http://127.0.0.1:8585", "http://0.0.0.0:8585",
                                 "192.168.1.20:8585", "http://host:8585/x", "http://a;rm -rf /:8585"])
def test_answers_reject_unreachable_or_odd_addresses(url):
    assert s.validate_answers({**GOOD, "bridge_url": url})[1]


@pytest.mark.parametrize("field,value", [
    ("movie_mount", "/mnt/$(id)"), ("movie_mount", "/mnt/../etc"), ("movie_mount", "mnt/x"),
    ("series_mount", "/mnt/a b"), ("container", "-bad"), ("servers", ["kodi"]), ("servers", []),
    ("os", "beos"), ("label", "x;id"),
])
def test_answers_reject_unsafe_values(field, value):
    assert s.validate_answers(with_machine(**{field: value}))[1]


def test_answers_reject_bad_dispatcharr_container_and_machine_counts():
    assert s.validate_answers({**GOOD, "dispatcharr_container": "x;id"})[1]
    assert s.validate_answers({**GOOD, "machines": []})[1]
    assert s.validate_answers({**GOOD, "machines": [{"servers": ["jellyfin"]}] * (s.MAX_MACHINES + 1)})[1]


def test_answers_need_movies_or_series_and_distinct_mounts():
    assert s.validate_answers(with_machine(want_movies=False, want_series="false"))[1]
    assert s.validate_answers(with_machine(series_mount="/mnt/vod-bridge/"))[1]


def test_windows_mounts_are_drive_paths():
    a, err = s.validate_answers(with_machine(os="windows", movie_mount="V:\\", series_mount="W:\\"))
    assert err is None
    assert s.validate_answers(with_machine(os="windows", movie_mount="/mnt/x"))[1]


def test_header_quotes_every_value_and_is_valid_shell():
    a, _ = s.validate_answers({**GOOD, "dispatcharr_container": "dispatcharr-IPTV2"})
    header = s.script_header(a, "tok'en")
    assert "SETUP_TOKEN='tok'\"'\"'en'" in header
    bash = subprocess.run(["bash", "-c", header + 'printf %s "$SETUP_TOKEN|$MOVIE_MOUNT|$WANT_SERIES"'],
                          capture_output=True, text=True)
    assert bash.stdout == "tok'en|/mnt/vod-bridge|1"


@pytest.mark.parametrize("script", s.SCRIPTS[:2])
@pytest.mark.parametrize("movies,series,docker,rcm", [
    (True, True, False, False), (True, False, True, True), (False, True, True, False)])
def test_rendered_scripts_are_valid_bash(script, movies, series, docker, rcm):
    a, err = s.validate_answers(with_machine(want_movies=movies, want_series=series, docker=docker,
                                             container="plex" if docker else "", rclone_manager=rcm))
    assert err is None
    with open(os.path.join(s.TEMPLATE_DIR, script)) as f:
        body = s.script_header(a, "tok") + f.read()
    assert subprocess.run(["bash", "-n"], input=body, capture_output=True, text=True).returncode == 0


def test_token_check():
    assert s.token_ok("abc", "abc")
    assert not s.token_ok("abd", "abc")
    assert not s.token_ok("", "")


def test_dump_order_drops_unknown_and_writes_categories_last():
    order = s.dump_order(["category_mapping.json", "../../etc/passwd", "stream_mapping.json"])
    assert order == ["stream_mapping.json", "category_mapping.json"]


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(s, "DUMP_FILES", {n: str(tmp_path / n) for n in s.DUMP_FILES})
    monkeypatch.setattr(s, "DUMP_TRIGGER_FILE", str(tmp_path / ".dump-trigger"))
    monkeypatch.setattr(s, "TEMPLATE_DIR", str(tmp_path))
    (tmp_path / "media.sh").write_text('echo "$BRIDGE_URL $MACHINE_ID"\n')
    app = FastAPI()
    app.include_router(s.open_router)
    app.include_router(s.router)
    with TestClient(app) as c:
        c.portal.call(init_db)
        yield c


def _setup(client):
    state = client.post("/api/setup/answers", json=GOOD).json()
    return state["commands"]["media"].split("/setup/")[1].split("/")[0], state


def test_routes_need_the_token(client):
    token, _ = _setup(client)
    assert client.get("/setup/wrong/media.sh").status_code == 403
    assert client.post("/setup/wrong/dump", files={"stream_mapping.json": b"[]"}).status_code == 403
    script = client.get(f"/setup/{token}/media.sh")
    assert script.status_code == 200 and "BRIDGE_URL=http://192.168.1.20:8585\n" in script.text
    assert client.get(f"/setup/{token}/nope.sh").status_code == 404


def test_regenerate_invalidates_old_commands(client):
    token, _ = _setup(client)
    new = client.post("/api/setup/token/regenerate").json()["commands"]["media"].split("/setup/")[1].split("/")[0]
    assert new != token
    assert client.get(f"/setup/{token}/media.sh").status_code == 403
    assert client.get(f"/setup/{new}/media.sh").status_code == 200


def test_dump_trigger_is_consumed(client):
    token, _ = _setup(client)
    open(s.DUMP_TRIGGER_FILE, "w").close()
    assert client.get(f"/setup/{token}/dump-trigger").json() == {"pending": True}
    assert client.get(f"/setup/{token}/dump-trigger").json() == {"pending": False}


def test_agent_poll_clears_the_old_cron_note(client):
    token, _ = _setup(client)
    client.post(f"/setup/{token}/report", json={"kind": "agent", "ok": True, "old_cron": True})
    client.get(f"/setup/{token}/dump-trigger")  # an older agent sends nothing
    assert client.get("/api/setup/state").json()["agent_report"]["old_cron"] is True
    client.get(f"/setup/{token}/dump-trigger?old_cron=0")
    report = client.get("/api/setup/state").json()["agent_report"]
    assert report["old_cron"] is False and report["ok"] is True


def test_dump_upload_writes_known_json_only(client):
    token, _ = _setup(client)
    bad = client.post(f"/setup/{token}/dump", files={"category_mapping.json": ("c", b"{not json")})
    assert bad.status_code == 400 and not os.path.exists(s.DUMP_FILES["category_mapping.json"])
    ok = client.post(f"/setup/{token}/dump", files={
        "category_mapping.json": ("c", b'{"1": "Movies"}'), "evil.json": ("e", b"[]")})
    assert ok.json() == {"ok": True, "files": ["category_mapping.json"]}
    with open(s.DUMP_FILES["category_mapping.json"]) as f:
        assert json.load(f) == {"1": "Movies"}
    assert client.get("/api/setup/state").json()["last_dump"]["files"] == ["category_mapping.json"]


def test_report_is_stored_and_checked(client):
    token, _ = _setup(client)
    assert client.post(f"/setup/{token}/report", json={"kind": "other"}).status_code == 400
    assert client.post(f"/setup/{token}/report", content=b"x" * (s.MAX_REPORT_BYTES + 1)).status_code == 413
    assert client.post(f"/setup/{token}/report", json={"kind": "media", "machine": "../x"}).status_code == 400
    client.post(f"/setup/{token}/report", json={"kind": "media", "ok": True, "rclone_manager": True})
    m1 = client.get("/api/setup/state").json()["machines"][0]
    assert m1["report"]["ok"] is True
    assert m1["rclone_manager_url"].endswith(":5573")


def test_scripts_are_read_whole_before_running(client):
    token, _ = _setup(client)
    text = client.get(f"/setup/{token}/media.sh").text
    assert text.startswith("#!/usr/bin/env bash\n{\n") and text.endswith("\n}\n")


def test_each_machine_has_its_own_command_and_report(client):
    two = {**GOOD, "machines": [{"id": "m1", "servers": ["plex"]},
                                {"id": "m2", "servers": ["jellyfin"], "label": "Jelly box"}]}
    state = client.post("/api/setup/answers", json=two).json()
    token = state["commands"]["media"].split("/setup/")[1].split("/")[0]
    m2 = state["machines"][1]
    assert m2["name"] == "Jelly box" and m2["command"].endswith(f"/setup/{token}/media/m2.sh | sudo bash")
    assert "MACHINE_ID=m2\n" in client.get(f"/setup/{token}/media/m2.sh").text
    assert "MACHINE_ID=m1\n" in client.get(f"/setup/{token}/media.sh").text
    assert "exit 1" in client.get(f"/setup/{token}/media/m9.sh").text
    assert client.get("/setup/wrong/media/m2.sh").status_code == 403
    client.post(f"/setup/{token}/report", json={"kind": "media", "machine": "m2", "ok": False})
    machines = client.get("/api/setup/state").json()["machines"]
    assert machines[1]["report"]["ok"] is False
    assert (machines[0]["report"] or {}).get("machine") != "m2"
    # Removing a machine drops its report.
    client.post("/api/setup/answers", json=GOOD)
    client.post("/api/setup/answers", json=two)
    assert client.get("/api/setup/state").json()["machines"][1]["report"] is None


def test_report_from_before_machines_belongs_to_machine_one(client):
    _setup(client)
    client.portal.call(s._put, s.REPORT_KEYS["media"], json.dumps({"kind": "media", "ok": True}))
    client.portal.call(s._put, s.KEY_MEDIA_REPORTS, "")
    assert client.get("/api/setup/state").json()["machines"][0]["report"]["ok"] is True


@pytest.mark.parametrize("url,env_host,expected", [
    ("http://192.168.1.30:8585/api/setup/state", "192.168.1.40", "http://192.168.1.30:8585"),
    ("http://localhost:8585/api/setup/state", "192.168.1.40", "http://192.168.1.40:8585"),
    ("http://127.0.0.1:8585/api/setup/state", "0.0.0.0", ""),
])
def test_default_bridge_url_prefers_the_address_in_the_browser(monkeypatch, url, env_host, expected):
    from starlette.requests import Request
    from urllib.parse import urlsplit
    u = urlsplit(url)
    req = Request({"type": "http", "scheme": u.scheme, "server": (u.hostname, u.port), "path": u.path,
                   "query_string": b"", "headers": [(b"host", u.netloc.encode())]})
    monkeypatch.setattr(s.config, "BRIDGE_HOST", env_host)
    monkeypatch.setattr(s.config, "BRIDGE_PORT", 8585)
    assert s._default_bridge_url(req) == expected


# ---- QNAP / Synology and the Dispatcharr agent on a NAS (0.47.1) ----

OLD_HEADER_KEYS = ["BRIDGE_URL", "SETUP_TOKEN", "DISPATCHARR_CONTAINER", "MACHINE_ID", "MEDIA_SERVERS", "MEDIA_OS",
                   "MEDIA_DOCKER", "MEDIA_CONTAINER", "WANT_MOVIES", "WANT_SERIES", "MOVIE_MOUNT", "SERIES_MOUNT",
                   "MOVIE_CAT_MOUNT", "RCLONE_MANAGER", "CACHE_MAX_GB"]


def _template(name):
    with open(os.path.join(s.TEMPLATE_DIR, name), encoding="utf-8") as f:
        return f.read()


@pytest.mark.parametrize("os_name,mounts", [
    ("qnap", ("/share/Container/vod-bridge", "/share/Container/vod-bridge-series", "/share/Container/vod-bridge-movies")),
    ("synology", ("/volume1/docker/vod-bridge", "/volume1/docker/vod-bridge-series", "/volume1/docker/vod-bridge-movies"))])
def test_qnap_and_synology_are_accepted_with_their_default_folders(os_name, mounts):
    assert s.DEFAULT_MOUNTS[os_name] == mounts
    a, err = s.validate_answers(with_machine(os=os_name, movie_mount=mounts[0], series_mount=mounts[1],
                                             movie_cat_mount=mounts[2]))
    assert err is None and a["machines"][0]["os"] == os_name
    assert s.validate_machine({"os": os_name, "servers": ["plex"]}, 1)[1] is None
    assert s._cat_mount_default({"os": os_name}) == {"movie_cat_mount": mounts[2]}


def test_existing_os_values_and_defaults_are_unchanged():
    assert s.MEDIA_OS[:5] == ("linux", "unraid", "windows", "macos", "nas")
    assert "nas" not in s.DEFAULT_MOUNTS and s._cat_mount_default({"os": "nas"}) == {}
    assert s.DEFAULT_MOUNTS["unraid"][0] == "/mnt/addons/vod-bridge"
    for os_name in ("linux", "unraid", "windows", "macos", "nas"):
        extra = {"movie_mount": "V:\\", "series_mount": "W:\\", "movie_cat_mount": "X:\\"} if os_name == "windows" else {}
        assert s.validate_machine({"os": os_name, "servers": ["plex"], **extra}, 1)[0]["os"] == os_name


@pytest.mark.parametrize("value,stored", [
    ("", ""), ("/opt/vod-plex-bridge", ""), ("/opt/vod-plex-bridge/", ""),
    ("/share/Container/vod-bridge-agent", "/share/Container/vod-bridge-agent"),
    ("/volume1/docker/vod-bridge-agent/", "/volume1/docker/vod-bridge-agent")])
def test_install_dir_accepts_default_blank_and_real_paths(value, stored):
    a, err = s.validate_answers({**GOOD, "dispatcharr_install_dir": value})
    assert err is None and a["dispatcharr_install_dir"] == stored


@pytest.mark.parametrize("value", ["opt/agent", "/opt/../etc", "/opt/my agent", "/opt/a;rm -rf x", "/opt/$HOME",
                                   "/opt/a`id`", "/", "~/agent", "/opt/a'b"])
def test_install_dir_rejects_unsafe_values(value):
    assert s.validate_answers({**GOOD, "dispatcharr_install_dir": value})[1]


def test_header_for_default_answers_is_exactly_what_it_was():
    a, _ = s.validate_answers(GOOD)
    lines = s.script_header(a, "tok").splitlines()
    assert [ln.split("=")[0] for ln in lines[2:]] == OLD_HEADER_KEYS
    assert "DISPATCHARR_INSTALL_DIR" not in "\n".join(lines)
    assert lines[0] == "#!/usr/bin/env bash" and lines[2] == "BRIDGE_URL=http://192.168.1.20:8585"


def test_header_quotes_the_install_dir():
    a, _ = s.validate_answers({**GOOD, "dispatcharr_install_dir": "/share/Container/vod-bridge-agent"})
    header = s.script_header(a, "tok")
    assert "\nDISPATCHARR_INSTALL_DIR=/share/Container/vod-bridge-agent\n" in header
    # Even a hostile value that slipped past validation stays one quoted word.
    a["dispatcharr_install_dir"] = "/x; touch /tmp/pwned"
    out = subprocess.run(["bash", "-c", s.script_header(a, "t") + 'printf %s "$DISPATCHARR_INSTALL_DIR"'],
                         capture_output=True, text=True).stdout
    assert out == "/x; touch /tmp/pwned"


def test_dispatcharr_script_default_install_is_unchanged():
    body = _template("dispatcharr.sh")
    assert 'DEFAULT_DIR=/opt/vod-plex-bridge\nINSTALL_DIR=${DISPATCHARR_INSTALL_DIR:-$DEFAULT_DIR}' in body
    assert "LOG_FILE=/var/log/vod-plex-bridge-agent.log" in body
    assert "CRON_FILE=/etc/cron.d/vod-plex-bridge" in body
    assert ("* * * * * root $INSTALL_DIR/agent.sh poll >>$LOG_FILE 2>&1\n"
            "0 */12 * * * root $INSTALL_DIR/agent.sh dump >>$LOG_FILE 2>&1\n") in body
    # agent.conf only grows keys for non-default installs / NAS docker paths.
    assert '[ "$LOG_FILE" = /var/log/vod-plex-bridge-agent.log ] ||' in body
    assert '[ -z "$DOCKER_BIN" ] ||' in body


def test_dispatcharr_script_renders_valid_bash_with_and_without_the_override():
    for extra in ({}, {"dispatcharr_install_dir": "/volume1/docker/vod-bridge-agent"}):
        a, err = s.validate_answers({**GOOD, **extra})
        assert err is None
        body = s.script_header(a, "tok") + _template("dispatcharr.sh")
        assert subprocess.run(["bash", "-n"], input=body, capture_output=True, text=True).returncode == 0
    assert "DISPATCHARR_INSTALL_DIR=/volume1/docker/vod-bridge-agent" in body


def _agent_script(tmp_path, conf):
    """The agent.sh the installer writes, plus an agent.conf as an install of any age would have."""
    body = _template("dispatcharr.sh")
    agent = body.split("<<'AGENT'\n", 1)[1].split("\nAGENT\n", 1)[0]
    (tmp_path / "agent.sh").write_text(agent + "\n", newline="\n")
    (tmp_path / "agent.conf").write_text(conf, newline="\n")
    return str(tmp_path / "agent.sh")


def test_agent_from_an_old_install_has_no_new_required_keys(tmp_path):
    old_conf = "BRIDGE_URL=http://bridge:8585\nSETUP_TOKEN=tok\nDISPATCHARR_CONTAINER=''\n"
    script = _agent_script(tmp_path, old_conf)
    # set -u would abort on an unset AGENT_LOG / DOCKER_BIN; trace shows the old log path is used.
    r = subprocess.run(["bash", "-x", script, "old-crons"], capture_output=True, text=True, cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert "LOG=/var/log/vod-plex-bridge-agent.log" in r.stderr
    assert "unbound variable" not in r.stderr


def test_agent_uses_log_and_docker_path_from_a_nas_conf(tmp_path):
    conf = ("BRIDGE_URL=http://bridge:8585\nSETUP_TOKEN=tok\nDISPATCHARR_CONTAINER=''\n"
            "AGENT_LOG=/volume1/docker/agent/agent.log\nDOCKER_BIN=/some/bin/docker\n")
    script = _agent_script(tmp_path, conf)
    r = subprocess.run(["bash", "-x", script, "old-crons"], capture_output=True, text=True, cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert "LOG=/volume1/docker/agent/agent.log" in r.stderr
    assert "/some/bin:" in r.stderr


def test_uninstall_finds_the_folder_a_cron_line_points_to(tmp_path):
    body = _template("dispatcharr.sh")
    sed = [ln for ln in body.splitlines() if "sed -n 's|" in ln][0]
    expr = sed.split("sed -n ", 1)[1].split(' "$CRON_FILE"', 1)[0]
    cron = tmp_path / "cron"
    cron.write_text("# VOD Plex Bridge agent root /nope/agent.sh\nSHELL=/bin/bash\n"
                    "* * * * * root /share/Container/vod-bridge-agent/agent.sh poll >>/x 2>&1\n"
                    "0 */12 * * * root /share/Container/vod-bridge-agent/agent.sh dump >>/x 2>&1\n", newline="\n")
    out = subprocess.run(["bash", "-c", f"sed -n {expr} '{cron.as_posix()}' | sort -u"],
                         capture_output=True, text=True).stdout
    assert out.strip() == "/share/Container/vod-bridge-agent"


def test_old_saved_answers_load_unchanged(client):
    """Answers saved by an older version (no install-dir key, any OS) load and keep every value."""
    for os_name in ("linux", "unraid", "windows", "macos", "nas"):
        machine = {"id": "m1", "servers": ["plex"], "os": os_name, "movie_mount": "/my/movies",
                   "series_mount": "/my/series", "label": "Box"}
        old = {"bridge_url": "http://192.168.1.20:8585", "dispatcharr_container": "dispatcharr-x", "machines": [machine]}
        client.portal.call(s._put, s.KEY_ANSWERS, json.dumps(old))
        got = client.portal.call(s._answers)
        assert got["bridge_url"] == old["bridge_url"] and got["dispatcharr_container"] == "dispatcharr-x"
        assert got["dispatcharr_install_dir"] == ""
        m = got["machines"][0]
        assert m["os"] == os_name and m["movie_mount"] == "/my/movies" and m["series_mount"] == "/my/series"
        assert m["label"] == "Box"
        # Same as before: only unraid/windows/macos got a category-folder default, nas still gets the Linux one.
        assert m["movie_cat_mount"] == (s.DEFAULT_MOUNTS[os_name][2] if os_name in s.DEFAULT_MOUNTS
                                        else "/mnt/vod-bridge-movies")
        # Loading must not rewrite what was stored.
        assert json.loads(client.portal.call(s._get, s.KEY_ANSWERS)) == old
    client.portal.call(s._put, s.KEY_ANSWERS, json.dumps({"bridge_url": "http://192.168.1.20:8585", "media_os": "nas"}))
    assert client.portal.call(s._answers)["machines"][0]["os"] == "nas"


def test_default_setup_serves_the_same_dispatcharr_script_as_before(client, tmp_path):
    (tmp_path / "dispatcharr.sh").write_text('echo "${DISPATCHARR_INSTALL_DIR:-default}"\n')
    token, _ = _setup(client)
    text = client.get(f"/setup/{token}/dispatcharr.sh").text
    assert "DISPATCHARR_INSTALL_DIR" not in text.split("echo", 1)[0]
    client.post("/api/setup/answers", json={**GOOD, "dispatcharr_install_dir": "/volume1/docker/vod-bridge-agent"})
    assert "\nDISPATCHARR_INSTALL_DIR=/volume1/docker/vod-bridge-agent\n" in client.get(f"/setup/{token}/dispatcharr.sh").text


# ---- The agent without flock (QNAP and other busybox NAS shells) ----
_FAKE_CURL = r'''#!/usr/bin/env bash
# Stands in for the bridge: serves a tiny dump script, accepts the upload, answers the poll.
out=""; url=""
while [ $# -gt 0 ]; do
    case "$1" in
        -o) out=$2; shift ;;
        http*) url=$1 ;;
    esac
    shift
done
case "$url" in
    */dump_mappings.sh)
        printf '%s\n' '#!/usr/bin/env bash' \
            'for f in stream_mapping.json category_mapping.json; do echo "[]" > "$BRIDGE_DATA_DIR/$f"; done' \
            'echo "{\"ok\":true}"' > "$out" ;;
    */dump-trigger*) echo '{"pending":true}' ;;
    */dump) echo '{"ok":true}' ;;
esac
'''


def _agent_with_fake_bridge(tmp_path):
    conf = "BRIDGE_URL=http://bridge:8585\nSETUP_TOKEN=tok\nDISPATCHARR_CONTAINER=dispatcharr\n"
    script = _agent_script(tmp_path, conf)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "curl").write_text(_FAKE_CURL, newline="\n")
    (bin_dir / "curl").chmod(0o755)
    env = {**os.environ, "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"], "AGENT_NO_FLOCK": "1",
           "AGENT_LOG": str(tmp_path / "agent.log")}
    return script, env


def test_agent_dumps_and_reports_sent_on_a_host_without_flock(tmp_path):
    # VPB-8: on QNAP `flock` is missing, the lock line quit with success, nothing was ever sent.
    script, env = _agent_with_fake_bridge(tmp_path)
    r = subprocess.run(["bash", script, "dump"], capture_output=True, text=True, cwd=tmp_path, env=env)
    assert "flock" not in r.stderr, r.stderr
    assert "dump sent" in r.stdout, (r.stdout, r.stderr)


def test_agent_poll_without_flock_dumps_when_the_bridge_asks(tmp_path):
    script, env = _agent_with_fake_bridge(tmp_path)
    r = subprocess.run(["bash", script, "poll"], capture_output=True, text=True, cwd=tmp_path, env=env)
    assert "bridge asked for a dump" in r.stdout and "dump sent" in r.stdout, (r.stdout, r.stderr)


def test_agent_without_flock_takes_over_a_stale_lock_and_releases_its_own(tmp_path):
    script, env = _agent_with_fake_bridge(tmp_path)
    lock = tmp_path / ".lockdir"
    lock.mkdir()
    (lock / "pid").write_text("999999\n")          # a run that died without cleaning up
    r = subprocess.run(["bash", script, "dump"], capture_output=True, text=True, cwd=tmp_path, env=env)
    assert "dump sent" in r.stdout, (r.stdout, r.stderr)
    assert not lock.exists()                         # released on exit, so the next run is not blocked


def test_agent_without_flock_skips_when_another_run_is_alive(tmp_path):
    script, env = _agent_with_fake_bridge(tmp_path)
    pidfile = tmp_path / "live.pid"
    holder = subprocess.Popen(["bash", "-c", f"echo $$ > '{pidfile.as_posix()}'; sleep 30"])
    try:
        for _ in range(50):
            if pidfile.exists() and pidfile.read_text().strip():
                break
            time.sleep(0.1)
        lock = tmp_path / ".lockdir"
        lock.mkdir()
        (lock / "pid").write_text(pidfile.read_text())
        r = subprocess.run(["bash", script, "dump"], capture_output=True, text=True, cwd=tmp_path, env=env)
        assert r.returncode == 0 and "dump sent" not in r.stdout
        assert lock.exists()                         # not ours, so left alone
    finally:
        holder.kill()


def test_installer_only_says_the_first_dump_was_sent_when_it_was():
    body = _template("dispatcharr.sh")
    # The result is judged by the agent's own "dump sent" line, not by the exit code of a pipe into tee.
    assert 'grep -q "dump sent"' in body
    assert 'if "$INSTALL_DIR/agent.sh" dump | tee -a "$LOG_FILE"; then' not in body


def test_dump_upload_takes_series_and_state(client, tmp_path):
    (tmp_path / "dump_mappings.sh").write_text("#!/bin/bash\necho\n", newline="\n")
    token, _ = _setup(client)
    r = client.post(f"/setup/{token}/dump", files={"dump_state.json": b'{"changed": false}'})
    assert r.status_code == 200 and r.json()["files"] == []
    r = client.post(f"/setup/{token}/dump", files={"series_metadata.json": b"[]"})
    assert r.json()["files"] == ["series_metadata.json"]
    script = client.get(f"/setup/{token}/dump_mappings.sh").text
    assert script.startswith("#!/bin/bash\nDUMP_SIGNATURE=") and "\nDUMP_FORCE=" in script
