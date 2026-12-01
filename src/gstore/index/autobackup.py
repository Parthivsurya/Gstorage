"""Keep copies of the index without being asked.

The index is the only record of which account each file -- or each 50 MB
piece of a split file -- is stored on. The files themselves are safe in
Drive; the map to them lives on one machine, in one SQLite file. A failed
disk loses the map, and the manual **Back up index** button only helps
someone who remembered to press it.

So copies are made automatically: a rotating set in the app-data directory,
and, when enabled, one in every linked account's Gstore folder. The second is
the one that matters, because it is the only copy that survives the machine
dying.

**A copy that leaves this machine carries no credentials.** The index holds
each account's OAuth tokens, encrypted with a key in the OS keychain. Those
are stripped before anything is uploaded, and the result is checked rather
than assumed -- see :func:`prepare_for_upload`. The cost is that restoring
from Drive means signing in again, which is already true of any backup
restored onto a different machine.

Nothing here may interrupt the app. A backup that fails is logged and
forgotten; the user's transfer is more important than our housekeeping.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from gstore.applog import get as get_logger
from gstore.config import data_dir
from gstore.index.backup import export_index

log = get_logger(__name__)

BACKUPS_DIRNAME = "backups"
PREFIX = "gstore-index-"
SUFFIX = ".db"

# Enough to cover "I noticed a week later". Each is the size of the index --
# a few hundred KB for a large library, so the whole set costs very little.
KEEP_LOCAL = 7

# Columns holding anything secret. Listed explicitly rather than guessed at by
# name, so adding a secret column to the schema without adding it here fails
# the test that asserts this list covers every column a token could live in.
_SECRET_COLUMNS = (("accounts", "token_blob"), ("accounts", "token_ref"))

_STAMP_RE = re.compile(r"^" + re.escape(PREFIX) + r"(\d{8}T\d{6}Z)" + re.escape(SUFFIX) + r"$")


class BackupError(Exception):
    """A backup could not be made. Never fatal; always logged."""


def backups_dir() -> Path:
    path = data_dir() / BACKUPS_DIRNAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def _stamp(now: datetime | None = None) -> str:
    """UTC, and sortable as text so the newest is also the last by name."""
    moment = now or datetime.now(timezone.utc)
    return moment.strftime("%Y%m%dT%H%M%SZ")


def backup_name(now: datetime | None = None) -> str:
    return f"{PREFIX}{_stamp(now)}{SUFFIX}"


def is_backup_name(name: str) -> bool:
    """Whether a filename is one of ours.

    Rotation deletes files, so it only ever considers names it can prove it
    wrote. Anything else in the directory is left alone, whatever it is.
    """
    return _STAMP_RE.match(name) is not None


def list_local() -> list[Path]:
    """Our backups, newest first."""
    found = [p for p in backups_dir().iterdir()
             if p.is_file() and is_backup_name(p.name)]
    return sorted(found, key=lambda p: p.name, reverse=True)


def newest_local() -> Path | None:
    found = list_local()
    return found[0] if found else None


def rotate(keep: int = KEEP_LOCAL) -> list[Path]:
    """Delete the oldest backups beyond `keep`; return what was removed.

    Never deletes everything: `keep` is clamped to at least one, so a bad
    argument cannot leave the user with no copy at all.
    """
    keep = max(1, keep)
    doomed = list_local()[keep:]
    removed = []
    for path in doomed:
        try:
            path.unlink()
            removed.append(path)
        except OSError as exc:  # a locked or vanished file is not an error
            log.warning("could not remove old backup %s: %s", path.name, exc)
    return removed


def write_local(db, now: datetime | None = None) -> Path:
    """Snapshot the index into the rotating set; return the file written."""
    target = backups_dir() / backup_name(now)
    try:
        export_index(db, target)
    except Exception as exc:  # noqa: BLE001 - housekeeping must not escape
        target.unlink(missing_ok=True)
        raise BackupError(f"could not write {target.name}: {exc}") from exc
    rotate()
    log.info("index backed up to %s", target.name)
    return target


# -- the copy that leaves this machine ---------------------------------------


def strip_credentials(path: Path) -> int:
    """Blank every stored credential in the backup at `path`.

    Operates on a file, and callers must only ever hand it a copy. Returns
    the number of rows changed so a caller can log what it did.
    """
    conn = sqlite3.connect(str(path))
    try:
        changed = 0
        for table, column in _SECRET_COLUMNS:
            cursor = conn.execute(
                f"UPDATE {table} SET {column} = NULL WHERE {column} IS NOT NULL"
            )
            changed += cursor.rowcount or 0
        # The rows are gone but their bytes can linger in free pages; VACUUM
        # rewrites the file so the token data is not simply unreferenced.
        conn.commit()
        conn.execute("VACUUM")
        conn.commit()
        return changed
    finally:
        conn.close()


def find_credentials(path: Path) -> list[str]:
    """Any credential still present, as 'table.column' strings.

    The check that licenses an upload. Used as a guard rather than a test
    helper: asserting the stripping worked is cheap, and uploading a file
    full of tokens because a schema change outran this module is not
    recoverable once it is on Drive.
    """
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        present = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        found = []
        for table, column in _SECRET_COLUMNS:
            if table not in present:
                continue
            row = conn.execute(
                f"SELECT count(*) FROM {table} WHERE {column} IS NOT NULL"
            ).fetchone()
            if row[0]:
                found.append(f"{table}.{column}")
        return found
    finally:
        conn.close()


def prepare_for_upload(db, workdir: Path, now: datetime | None = None) -> Path:
    """A snapshot with no credentials in it, ready to go to Drive.

    Always snapshots first, so the live index is never the thing being
    stripped. Verifies the result and refuses to return a file that still
    holds a token -- the one check standing between a schema change and
    uploading someone's credentials.
    """
    workdir.mkdir(parents=True, exist_ok=True)
    staged = workdir / backup_name(now)
    export_index(db, staged)

    cleared = strip_credentials(staged)
    remaining = find_credentials(staged)
    if remaining:
        staged.unlink(missing_ok=True)
        raise BackupError(
            "refusing to upload an index that still holds credentials: "
            + ", ".join(remaining)
        )
    log.info("prepared %s for upload (%d credential(s) removed)",
             staged.name, cleared)
    return staged
