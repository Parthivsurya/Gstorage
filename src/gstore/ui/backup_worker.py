"""Make the automatic index backups, off the UI thread.

Runs at startup and then on a long timer. Startup matters most: whatever
state the last session ended in is captured before this one can change it.

**Nothing here may interfere with the user.** A backup that fails is logged
and forgotten -- no dialog, no error in the status line, no retry storm. The
index is still there; the copy simply was not made, and the next run will
try again. Housekeeping that interrupts a 17 GB upload to complain about
itself is worse than housekeeping that silently misses a turn.

Each worker opens its own Database, because a SQLite connection belongs to
the thread that made it.
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from gstore.applog import get as get_logger
from gstore.auth.accounts import AccountStore
from gstore.config import drive_backup_enabled, index_backup_enabled
from gstore.db import Database
from gstore.drive.folder import FolderResolver
from gstore.drive.index_backup import prune_backups, upload_backup
from gstore.index.autobackup import prepare_for_upload, write_local

log = get_logger(__name__)


class BackupWorker(QThread):
    """Write a local snapshot, then copy it to each linked account."""

    # local path written (empty if none), accounts uploaded to
    finished_summary = Signal(str, int)

    def __init__(self, parent=None, *, to_drive: bool | None = None) -> None:
        super().__init__(parent)
        # Explicit override exists for "Back up now"; otherwise the setting
        # decides.
        self._to_drive = to_drive

    def run(self) -> None:
        if not index_backup_enabled():
            self.finished_summary.emit("", 0)
            return

        db = Database().open()
        written = ""
        uploaded = 0
        try:
            try:
                written = str(write_local(db))
            except Exception:  # noqa: BLE001 - housekeeping never escapes
                log.exception("local index backup failed")

            to_drive = (
                drive_backup_enabled() if self._to_drive is None
                else self._to_drive
            )
            if to_drive:
                uploaded = self._upload(db)
        except Exception:  # noqa: BLE001
            log.exception("index backup failed")
        finally:
            db.close()
            self.finished_summary.emit(written, uploaded)

    def _upload(self, db) -> int:
        accounts = AccountStore(db)
        live = [a for a in accounts.list_accounts() if not a.is_revoked]
        if not live:
            return 0

        workdir = Path(tempfile.mkdtemp(prefix="gstore-backup-"))
        try:
            # One snapshot for every account: they all get the same complete
            # index, so making it once is both cheaper and more consistent
            # than taking a fresh one per account mid-loop.
            staged = prepare_for_upload(db, workdir)
            resolver = FolderResolver(accounts)
            done = 0
            for account in live:
                try:
                    credentials = accounts.get_credentials(account.id)
                    upload_backup(
                        credentials, staged, resolver.folder_id(account.id)
                    )
                    prune_backups(credentials)
                    done += 1
                except Exception:  # noqa: BLE001 - one bad account is not fatal
                    log.exception(
                        "index backup to %s failed", account.email
                    )
            return done
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
