"""What the latest syncs added and removed, shown on the Movies and Series tabs."""
import json
from datetime import datetime

from database import get_db

KEY = "LAST_CHANGE_"
TABLES = ("movies", "series")


async def ids(table: str) -> set:
    db = await get_db()
    rows = await db.execute(f"SELECT id FROM {table}")
    return {r[0] for r in await rows.fetchall()}


async def get(table: str) -> dict | None:
    db = await get_db()
    row = await (await db.execute("SELECT value FROM app_settings WHERE key = ?", (KEY + table,))).fetchone()
    return json.loads(row[0]) if row else None


async def record(table: str, before: set, now: datetime = None) -> None:
    """Compare with the ids held before a sync. A sync that changed nothing leaves the last
    figures alone; syncs on the same day add up."""
    after = await ids(table)
    added, removed = len(after - before), len(before - after)
    if not added and not removed:
        return
    now = now or datetime.now()
    last = await get(table)
    if last and last["at"][:10] == now.isoformat()[:10]:
        added, removed = added + last["added"], removed + last["removed"]
    db = await get_db()
    await db.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES (?, ?)",
                     (KEY + table, json.dumps({"at": now.isoformat(timespec="seconds"),
                                               "added": added, "removed": removed})))
    await db.commit()
