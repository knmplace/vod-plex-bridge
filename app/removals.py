"""Which titles to drop when a snapshot no longer lists them.

An automatic sync is careful: a title already in Plex must be missing from two snapshots, and
a sudden large loss (a half-written snapshot, a Dispatcharr refresh gone wrong) removes nothing.
A manual sync, or one after the user changed their selection, does what the snapshot says.
"""
from database import get_db

MASS_SHARE = 0.25
MASS_MIN = 200


def plan_removals(rows: list, wanted: set, snapshot_at: float, guarded: bool) -> tuple[list, list, list, str]:
    """rows: dicts with id, activated, missing_since.
    Returns (rows to remove, ids to mark missing, ids back again, warning)."""
    missing = [r for r in rows if r["id"] not in wanted]
    clear = [r["id"] for r in rows if r["id"] in wanted and r["missing_since"]]
    if guarded and len(missing) > MASS_MIN and len(missing) > MASS_SHARE * len(rows):
        return [], [], clear, (f"{len(missing)} of {len(rows)} titles are missing from the latest snapshot; "
                               "nothing was removed. Run Sync to remove them if that is right.")
    remove, mark = [], []
    for r in missing:
        if guarded and r["activated"]:
            if not r["missing_since"]:
                mark.append(r["id"])
            elif snapshot_at > r["missing_since"]:
                remove.append(r)
        else:
            remove.append(r)
    return remove, mark, clear, ""


async def apply_marks(db, table: str, mark: list, clear: list, snapshot_at: float) -> None:
    await db.executemany(f"UPDATE {table} SET missing_since = ? WHERE id = ?", [(snapshot_at, i) for i in mark])
    await db.executemany(f"UPDATE {table} SET missing_since = NULL WHERE id = ?", [(i,) for i in clear])
    await db.commit()


async def pending() -> bool:
    """A title is waiting for a second snapshot, so the next check must send one."""
    db = await get_db()
    row = await (await db.execute(
        "SELECT EXISTS(SELECT 1 FROM movies WHERE missing_since IS NOT NULL) "
        "OR EXISTS(SELECT 1 FROM series WHERE missing_since IS NOT NULL)")).fetchone()
    return bool(row[0])
