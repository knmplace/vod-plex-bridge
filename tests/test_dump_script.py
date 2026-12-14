"""The host dump script: with a matching change signature it does no dump work; otherwise it
writes every file, and reports the result to the bridge through the agent's own settings."""
import os
import shutil
import subprocess

import pytest

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "setup", "dump_mappings.sh")
FILES = ["account_credentials.json", "category_mapping.json", "movie_metadata.json",
         "series_category_mapping.json", "series_metadata.json", "stream_mapping.json"]

# Stands in for docker: "python3 -" answers like the script inside Dispatcharr, "cat" returns a file.
FAKE_DOCKER = r'''#!/usr/bin/env bash
if [ "$1" = inspect ]; then exit 0; fi
if [ "$1" = ps ]; then echo dispatcharr; exit 0; fi
sig=""; force=""
for a in "$@"; do
    case "$a" in DUMP_SIGNATURE=*) sig=${a#*=} ;; DUMP_FORCE=*) force=${a#*=} ;; esac
done
case " $* " in
    *" python3 - "*)
        cat >/dev/null
        if [ "$force" != 1 ] && [ "$sig" = abc ]; then echo "STATE unchanged abc"; else echo "STATE changed abc"; fi ;;
    *" cat "*) echo "[]" ;;
esac
'''
FAKE_CURL = r'''#!/usr/bin/env bash
for a in "$@"; do
    case "$a" in
        *=@*) name=${a%%=@*}; file=${a#*=@}; file=${file%%;*}; cp "$file" "$SENT/$name" ;;
    esac
done
'''


def _run(tmp_path, env=None, conf=True):
    work, bin_dir, out, sent = (tmp_path / n for n in ("work", "bin", "out", "sent"))
    for d in (work, bin_dir, out, sent):
        d.mkdir()
    shutil.copy(SCRIPT, work / "dump_mappings.sh")
    if conf:
        (work / "agent.conf").write_text("BRIDGE_URL=http://bridge:8585\nSETUP_TOKEN=tok\n", newline="\n")
    for name, body in (("docker", FAKE_DOCKER), ("curl", FAKE_CURL)):
        (bin_dir / name).write_text(body, newline="\n")
        (bin_dir / name).chmod(0o755)
    full_env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "SENT": sent.as_posix(),
                "BRIDGE_DATA_DIR": out.as_posix(), "DISPATCHARR_CONTAINER": "dispatcharr", **(env or {})}
    r = subprocess.run(["bash", (work / "dump_mappings.sh").as_posix()], env=full_env,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    return sorted(os.listdir(out)), sorted(os.listdir(sent)), sent


@pytest.fixture(autouse=True)
def _bash():
    if not shutil.which("bash"):
        pytest.skip("bash is not available")


def test_unchanged_signature_skips_the_dump(tmp_path):
    out, sent, sent_dir = _run(tmp_path, {"DUMP_FORCE": "0", "DUMP_SIGNATURE": "abc"})
    assert [f for f in out if f != "dump_state.json"] == ["account_credentials.json"]
    assert sent == ["dump_state.json"]
    assert '"changed": false' in (sent_dir / "dump_state.json").read_text()


@pytest.mark.parametrize("env", [{"DUMP_FORCE": "1", "DUMP_SIGNATURE": "abc"},
                                 {"DUMP_FORCE": "0", "DUMP_SIGNATURE": "old"}])
def test_change_or_force_writes_everything(tmp_path, env):
    out, sent, sent_dir = _run(tmp_path, env)
    assert set(FILES) <= set(out)
    assert sent == ["dump_state.json", "series_metadata.json"]
    state = (sent_dir / "dump_state.json").read_text()
    assert '"changed": true' in state and '"signature": "abc"' in state


def test_without_agent_settings_or_bridge_values_it_always_dumps(tmp_path):
    out, sent, _ = _run(tmp_path, conf=False)
    assert set(FILES) <= set(out) and sent == []
