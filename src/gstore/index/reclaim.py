"""Reconnect files whose account row was deleted.

`files.home_account_id` and `chunks.account_id` are ON DELETE SET NULL, so
removing an account used to blank them for everything that lived there. The
account could then be linked again and nothing reconnected: the new row got a
new id, and the old pointers were already gone.

What survives that is the thing this relies on. **The Drive file ids are
never cleared** — the index still knows a file is `1ChEQ…`, only not which
account holds it. Which account can be asked: under `drive.file` an account
lists exactly the files this app created there, so whichever one answers to
an id is the one that owns it.

So the pointer is rebuilt rather than guessed, and nothing is written for an
id no linked account claims.
"""

from __future__ import annotations

from dataclasses import dataclass

from gstore.applog import get as get_logger

log = get_logger(__name__)

__all__ = ["Reclaimed", "orphan_counts", "reclaim_orphans"]


@dataclass(frozen=True)
class Reclaimed:
    files: int
    chunks: int

    @property
    def total(self) -> int:
        return self.files + self.chunks


def orphan_counts(db) -> Reclaimed:
    """How many rows have lost their account, without touching anything."""
    files = db.conn.execute(
        "SELECT count(*) c FROM files "
        "WHERE home_account_id IS NULL AND drive_file_id IS NOT NULL"
    ).fetchone()["c"]
    chunks = db.conn.execute(
        "SELECT count(*) c FROM chunks "
        "WHERE account_id IS NULL AND drive_file_id IS NOT NULL"
    ).fetchone()["c"]
    return Reclaimed(files=files, chunks=chunks)


def reclaim_orphans(db, account_id: int, drive_ids: set[str]) -> Reclaimed:
    """Point orphaned rows at `account_id` where it holds their Drive id.

    `drive_ids` is what that account actually reports owning. Only rows whose
    id appears there are rewritten, so an account that happens to be linked
    never claims another's files.
    """
    if not drive_ids:
        return Reclaimed(0, 0)

    files = chunks = 0
    for table, column in (("files", "home_account_id"), ("chunks", "account_id")):
        rows = db.conn.execute(
            f"SELECT id, drive_file_id FROM {table} "
            f"WHERE {column} IS NULL AND drive_file_id IS NOT NULL"
        ).fetchall()
        mine = [r["id"] for r in rows if r["drive_file_id"] in drive_ids]
        if not mine:
            continue
        db.conn.executemany(
            f"UPDATE {table} SET {column} = ? WHERE id = ?",
            [(account_id, row_id) for row_id in mine],
        )
        if table == "files":
            files = len(mine)
        else:
            chunks = len(mine)

    db.conn.commit()
    if files or chunks:
        log.info(
            "reclaimed %d file(s) and %d chunk(s) onto account %s",
            files, chunks, account_id,
        )
    return Reclaimed(files=files, chunks=chunks)
