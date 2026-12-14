"""Asking the Dispatcharr-host agent for a snapshot, and hearing back.

The bridge drops a trigger file; the agent polls, downloads the dump script (which carries the
last accepted change signature) and either uploads a new snapshot or reports "nothing changed".
"""
import asyncio
import logging
import os
import time

from database import get_db

logger = logging.getLogger(__name__)

KEY_SIG = "DUMP_SIGNATURE"
POLL_SECS = 2
WAIT_SECS = 180
# Without a polling agent only a hand-made cron can answer, and that runs every minute.
WAIT_NO_AGENT_SECS = 90
# Movies and series due together share one snapshot.
REUSE_SECS = 60

_lock = asyncio.Lock()
_force_next = False
_reply: str | None = None
_pending_sig = ""
_changed = False       # a new signature arrived that the change check hasn't acted on
_last_full = 0.0


def _setup():
    import setup_scripts  # it imports this module
    return setup_scripts


def note_trigger(content: str) -> None:
    """The agent picked up the trigger; anything but "check" wants a full snapshot."""
    global _force_next
    _force_next = content.strip() != "check"


async def _stored_signature() -> str:
    db = await get_db()
    row = await (await db.execute("SELECT value FROM app_settings WHERE key = ?", (KEY_SIG,))).fetchone()
    return row["value"] if row else ""


async def _store_signature(value: str) -> None:
    db = await get_db()
    await db.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES (?, ?)", (KEY_SIG, value))
    await db.commit()


async def script_values() -> dict:
    """Variables rendered ahead of the dump script. A missing dump file means no signature,
    so the next run sends everything."""
    global _force_next
    force, _force_next = _force_next, False
    have_all = all(os.path.exists(p) for p in _setup().DUMP_FILES.values())
    return {"DUMP_SIGNATURE": await _stored_signature() if have_all else "", "DUMP_FORCE": "1" if force else "0"}


async def record_upload(names: list, state: dict | None) -> None:
    """Called after an upload. The signature is only kept once the snapshot itself arrived
    (category_mapping.json is the agent's last file)."""
    global _reply, _pending_sig, _changed, _last_full
    if isinstance(state, dict):
        if not state.get("changed"):
            _reply = "unchanged"
            return
        _pending_sig = str(state.get("signature") or "")
    if "category_mapping.json" in names:
        sig, _pending_sig = _pending_sig, ""
        # Whoever asked (cron, the Daily Run, another sync), the change check must hear of it.
        _changed = _changed or (bool(sig) and sig != await _stored_signature())
        await _store_signature(sig)
        _last_full = time.monotonic()
        _reply = "changed"


def is_busy() -> bool:
    """A snapshot request is waiting for the host."""
    return _lock.locked()


def take_changed() -> bool:
    global _changed
    changed, _changed = _changed, False
    return changed


def _mtime(path: str) -> float:
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0


async def request_dump(force: bool) -> str:
    """'changed', 'unchanged' (only when not forced) or 'timeout'."""
    global _reply
    setup = _setup()
    mapping = setup.DUMP_FILES["category_mapping.json"]
    async with _lock:
        if force and _last_full and time.monotonic() - _last_full < REUSE_SECS:
            return "changed"
        _reply = None
        before = _mtime(mapping)
        try:
            with open(setup.DUMP_TRIGGER_FILE, "w") as f:
                f.write("force" if force else "check")
        except OSError as e:
            logger.warning("Could not request a snapshot: %s", e)
            return "timeout"
        wait = WAIT_SECS if setup.agent_recent() else WAIT_NO_AGENT_SECS
        for _ in range(int(wait / POLL_SECS)):
            await asyncio.sleep(POLL_SECS)
            if _reply:
                return _reply
            if _mtime(mapping) > before:  # a script that writes the files directly
                return "changed"
        logger.warning("No snapshot arrived within %ds", wait)
        return "timeout"
