"""Combine a backup into the current index instead of replacing it.

Restoring used to overwrite. On a dead machine that is right -- there is
nothing to lose. On a machine that still has a working index it is a quiet
disaster, and the case is not rare: anyone running Gstore on a laptop and a
desktop with the same accounts has two indexes that drift apart, because a
file uploaded on one is never recorded by the other.

Replacing then destroys the map to everything only the older index knew. The
files stay in Drive, perfectly intact, with nothing left that can find them --
and the next automatic backup uploads the reduced index, so within a few
rotations the good copies are pruned and it is permanent.

Merging is right in *both* cases. Merging into an empty index gives exactly
the old replace behaviour, so a restore onto a fresh machine is unaffected;
merging into a populated one keeps what both knew.

**Identity comes from Drive, not from us.** A Drive file id is unique across
every account and every machine, so "is this the same file?" has a real
answer rather than a guess based on names. Rows whose id the target already
holds are skipped; rows it does not are added. A row with no Drive id has
never been uploaded and belongs to the machine that made it, so it is left
where it is rather than copied between indexes.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from gstore.applog import get as get_logger

log = get_logger(__name__)

__all__ = ["MergeReport", "compare", "merge_backup"]


@dataclass(frozen=True)
class MergeReport:
    """What a merge did, or what a comparison says it would do."""

    files_added: int = 0
    chunks_added: int = 0
    folders_added: int = 0
    shares_added: int = 0
    accounts_added: int = 0
    # Known only to the running index -- the rows a replace would have lost.
    files_only_here: int = 0

    @property
    def total_added(self) -> int:
        return (
            self.files_added + self.chunks_added
            + self.folders_added + self.shares_added
        )


def _folder_path(conn: sqlite3.Connection, folder_id: int | None) -> tuple[str, ...]:
    """A folder's names from the root down, which is its real identity.

    Row ids are per-database and mean nothing across two of them; the path a
    user sees is the thing that is actually the same folder.
    """
    names: list[str] = []
    seen: set[int] = set()
    current = folder_id
    while current is not None and current not in seen:
        seen.add(current)
        row = conn.execute(
            "SELECT name, parent_id FROM folders WHERE id = ?", (current,)
        ).fetchone()
        if row is None:
            break
        names.append(row["name"])
        current = row["parent_id"]
    return tuple(reversed(names))


def _drive_ids(conn: sqlite3.Connection, table: str) -> set[str]:
    return {
        r["drive_file_id"]
        for r in conn.execute(
            f"SELECT drive_file_id FROM {table} WHERE drive_file_id IS NOT NULL"
        )
    }


def _file_keys(conn: sqlite3.Connection) -> set[str]:
    """One identifier per file, whether it is whole or split.

    A whole file is its own Drive id. A split file has none -- its pieces
    carry them -- so it is keyed by its first piece, which is unique
    everywhere. Counting only `files.drive_file_id` would leave split files
    out of the comparison entirely, and they are the large ones: a warning
    that a replace costs "1 file" when the file is 17 GB in 333 pieces is
    worse than no warning.
    """
    keys = set()
    for row in conn.execute(
        "SELECT id, drive_file_id FROM files"
    ):
        if row["drive_file_id"]:
            keys.add(row["drive_file_id"])
            continue
        first = conn.execute(
            "SELECT drive_file_id FROM chunks WHERE file_id = ? "
            "AND drive_file_id IS NOT NULL ORDER BY sequence LIMIT 1",
            (row["id"],),
        ).fetchone()
        if first is not None:
            keys.add(first["drive_file_id"])
    return keys


def compare(db, backup_path: str | Path) -> MergeReport:
    """What merging this backup would add, and what only the index has.

    Reads both and changes nothing. The second number is the one that
    matters to a user deciding whether to go ahead: it is what a replace
    would have thrown away.
    """
    src = sqlite3.connect(f"file:{Path(backup_path)}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    try:
        here_files = _file_keys(db.conn)
        there_files = _file_keys(src)
        here_chunks = _drive_ids(db.conn, "chunks")
        there_chunks = _drive_ids(src, "chunks")

        here_emails = {r["email"] for r in db.conn.execute("SELECT email FROM accounts")}
        there_emails = {r["email"] for r in src.execute("SELECT email FROM accounts")}

        return MergeReport(
            files_added=len(there_files - here_files),
            chunks_added=len(there_chunks - here_chunks),
            accounts_added=len(there_emails - here_emails),
            files_only_here=len(here_files - there_files),
        )
    finally:
        src.close()


def merge_backup(db, backup_path: str | Path) -> MergeReport:
    """Add everything in the backup that this index does not already have.

    Never deletes and never overwrites: a row the target already holds wins,
    because it is the one belonging to the machine the user is sitting at.
    The whole thing runs in one transaction, so a failure leaves the index
    exactly as it was rather than half-merged.
    """
    path = Path(backup_path)
    src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    conn = db.conn
    try:
        report = compare(db, path)
        with conn:  # one transaction; rolls back on any exception
            accounts = _merge_accounts(conn, src)
            folders_added, folders = _merge_folders(conn, src)
            files, file_map = _merge_files(conn, src, accounts, folders)
            chunks = _merge_chunks(conn, src, accounts, file_map)
            shares = _merge_shares(conn, src, file_map)
    finally:
        src.close()

    # accounts_added comes from the comparison, taken before anything
    # changed; counting after the fact would have to undo its own work.
    result = MergeReport(
        files_added=files,
        chunks_added=chunks,
        folders_added=folders_added,
        shares_added=shares,
        accounts_added=report.accounts_added,
        files_only_here=report.files_only_here,
    )
    log.info(
        "merged %s: +%d file(s), +%d chunk(s), +%d folder(s), +%d share(s)",
        path.name, files, chunks, folders, shares,
    )
    return result


def _merge_accounts(conn, src) -> dict[int, int]:
    """Map the backup's account ids onto this index's, by email.

    An account present here keeps its own row -- and therefore its
    credentials. The backup's copy has none anyway, since they are stripped
    before upload.
    """
    mapping: dict[int, int] = {}
    for row in src.execute("SELECT id, email FROM accounts"):
        found = conn.execute(
            "SELECT id FROM accounts WHERE email = ?", (row["email"],)
        ).fetchone()
        if found is not None:
            mapping[row["id"]] = found["id"]
            continue
        # Linked on the other machine but not here: record it so its files
        # are not orphaned, marked revoked because we hold no token for it.
        cursor = conn.execute(
            "INSERT INTO accounts(email, token_ref, status) "
            "VALUES(?, NULL, 'revoked')",
            (row["email"],),
        )
        mapping[row["id"]] = cursor.lastrowid
    return mapping


def _merge_folders(conn, src) -> tuple[int, dict[int, int]]:
    """Recreate the backup's folder tree here, by path, parents first."""
    rows = list(src.execute("SELECT id, name, parent_id FROM folders"))
    # Shallowest first, so a parent always exists before its child.
    rows.sort(key=lambda r: len(_folder_path(src, r["id"])))

    mapping: dict[int, int] = {}
    added = 0
    for row in rows:
        parent_here = (
            mapping.get(row["parent_id"]) if row["parent_id"] is not None else None
        )
        clause = (
            "parent_id IS NULL" if parent_here is None else "parent_id = ?"
        )
        params = (row["name"],) if parent_here is None else (row["name"], parent_here)
        found = conn.execute(
            f"SELECT id FROM folders WHERE name = ? AND {clause}", params
        ).fetchone()
        if found is not None:
            mapping[row["id"]] = found["id"]
            continue
        cursor = conn.execute(
            "INSERT INTO folders(name, parent_id) VALUES(?, ?)",
            (row["name"], parent_here),
        )
        mapping[row["id"]] = cursor.lastrowid
        added += 1
    return added, mapping


def _merge_files(conn, src, accounts, folders) -> tuple[int, dict[int, int]]:
    here = _drive_ids(conn, "files")
    mapping: dict[int, int] = {}
    added = 0
    for row in src.execute(
        "SELECT id, name, parent_id, size_bytes, home_account_id, "
        "drive_file_id, md5 FROM files"
    ):
        drive_id = row["drive_file_id"]
        if drive_id and drive_id in here:
            found = conn.execute(
                "SELECT id FROM files WHERE drive_file_id = ?", (drive_id,)
            ).fetchone()
            if found is not None:
                mapping[row["id"]] = found["id"]
            continue

        if drive_id is None:
            first = src.execute(
                "SELECT drive_file_id FROM chunks WHERE file_id = ? "
                "AND drive_file_id IS NOT NULL ORDER BY sequence LIMIT 1",
                (row["id"],),
            ).fetchone()
            if first is None:
                # Never uploaded and not split: it exists only on the machine
                # that made it, and copying the row here would claim a file
                # this machine has no way to fetch.
                continue
            # A split file has no Drive id of its own -- its pieces carry
            # them. Any one piece identifies the file, because a Drive id is
            # unique everywhere. Without this, re-merging the same backup
            # inserted the file again: the dedup above cannot see a NULL.
            mine = conn.execute(
                "SELECT file_id FROM chunks WHERE drive_file_id = ?",
                (first["drive_file_id"],),
            ).fetchone()
            if mine is not None:
                mapping[row["id"]] = mine["file_id"]
                continue

        cursor = conn.execute(
            "INSERT INTO files(name, parent_id, size_bytes, home_account_id, "
            "drive_file_id, md5) VALUES(?,?,?,?,?,?)",
            (
                row["name"],
                folders.get(row["parent_id"]) if row["parent_id"] else None,
                row["size_bytes"],
                accounts.get(row["home_account_id"]),
                drive_id,
                row["md5"],
            ),
        )
        mapping[row["id"]] = cursor.lastrowid
        added += 1
    return added, mapping


def _merge_chunks(conn, src, accounts, file_map) -> int:
    here = _drive_ids(conn, "chunks")
    added = 0
    for row in src.execute(
        "SELECT file_id, sequence, account_id, drive_file_id, md5, size_bytes "
        "FROM chunks"
    ):
        if row["drive_file_id"] and row["drive_file_id"] in here:
            continue
        target_file = file_map.get(row["file_id"])
        if target_file is None:
            continue  # its file was skipped; a chunk with no file is useless
        conn.execute(
            "INSERT OR IGNORE INTO chunks(file_id, sequence, account_id, "
            "drive_file_id, md5, size_bytes) VALUES(?,?,?,?,?,?)",
            (
                target_file,
                row["sequence"],
                accounts.get(row["account_id"]),
                row["drive_file_id"],
                row["md5"],
                row["size_bytes"],
            ),
        )
        added += 1
    return added


def _merge_shares(conn, src, file_map) -> int:
    """Carry over share records for files that came across.

    A live link the other machine made is still live; without its row,
    nothing here could ever withdraw it.
    """
    names = {
        r["name"] for r in src.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    if "shares" not in names:
        return 0
    added = 0
    for row in src.execute(
        "SELECT file_id, manifest_file_id, manifest_account_id, link, "
        "part_count FROM shares"
    ):
        target_file = file_map.get(row["file_id"])
        if target_file is None:
            continue
        existing = conn.execute(
            "SELECT 1 FROM shares WHERE file_id = ?", (target_file,)
        ).fetchone()
        if existing is not None:
            continue
        conn.execute(
            "INSERT INTO shares(file_id, manifest_file_id, "
            "manifest_account_id, link, part_count) VALUES(?,?,?,?,?)",
            (
                target_file,
                row["manifest_file_id"],
                None,  # account ids differ between machines; reconcile re-links
                row["link"],
                row["part_count"],
            ),
        )
        added += 1
    return added
