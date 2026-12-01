"""Reconciles the index against what actually exists in each Drive.

For every account: reconnect rows that lost their account, prune index files
whose Drive file is gone, recover Drive files missing from the index into a
"Recovered" folder, and tidy away part-files Gstore itself abandoned.

**Nothing here decides a file is rubbish because the index has not heard of
it.** An earlier version did: any `.gstore-part-` file on Drive with no
matching chunk row was taken for the wreckage of a crashed upload and
permanently deleted. The assumption underneath -- that the local index is a
complete record of what Gstore has put on Drive -- is false for an index
restored from another machine, for one whose accounts were unlinked and
relinked (which blanks every chunk's account), and for a fresh install. On
such an index the rule condemned 311 pieces of a real 21 GB file and erased
them with `files.delete`, which does not go via the Trash. There was no undo.

So removal is an allowlist now. A part-file is deleted only if Gstore recorded
it in `discarded_parts` at the moment it abandoned it, and it is moved to the
Trash rather than destroyed, so even a mistake here is recoverable. Part-files
this index cannot account for are counted and reported, never touched.
"""

from __future__ import annotations

from PySide6.QtCore import QThread, Signal

from gstore.auth.accounts import AccountStore
from gstore.db import Database
from gstore.drive.chunk_upload import PART_MARKER
from gstore.drive.delete import trash_drive_file
from gstore.drive.index_backup import is_backup_file
from gstore.drive.reconcile import list_app_files
from gstore.index import IndexStore
from gstore.index.pending_chunks import DiscardedParts, PendingChunks
from gstore.index.shares import FolderShares, Shares
from gstore.index.reclaim import reclaim_orphans

from gstore.applog import get as get_logger

log = get_logger(__name__)

_RECOVERED_FOLDER = "Recovered"


def classify_part(
    name: str, drive_id: str, protected: set[str], removable: set[str]
) -> str:
    """Decide what may be done with one file found on an account's Drive.

    Returns "keep" (not a part-file, or a part-file in use), "remove" (Gstore
    recorded this id as its own abandoned work) or "unaccounted" (a part-file
    this index cannot explain).

    Pulled out of the worker so the decision can be tested without a Drive,
    because the version of this decision that lived inline destroyed 21 GB of
    a user's data and had no test of any kind. The rule to hold on to: an id
    reaches "remove" only by appearing in `removable`. Being absent from the
    index is not evidence of anything except an incomplete index.
    """
    if PART_MARKER not in name:
        return "keep"
    if drive_id in protected:
        return "keep"
    if drive_id in removable:
        return "remove"
    return "unaccounted"


class ReconcileWorker(QThread):
    # accounts_checked, pruned, recovered, parts_tidied, reclaimed, unaccounted
    finished_summary = Signal(int, int, int, int, int, int)
    account_failed = Signal(str, str)  # email, message

    def run(self) -> None:
        db = Database().open()
        accounts = AccountStore(db)
        index = IndexStore(db)
        pending = PendingChunks(db)
        discarded = DiscardedParts(db)
        checked = pruned = recovered = tidied = reclaimed = unaccounted = 0
        try:
            # Pending chunk part-files (in-flight resumable uploads) are protected
            # from orphan cleanup on every account.
            pending_ids = pending.drive_ids()
            # The only ids cleanup is ever allowed to remove.
            removable = discarded.ids()

            # Share manifests are Gstore's own bookkeeping, not the user's
            # files: they are app-created, so they come back in the listing,
            # but they have no index row and would otherwise be "recovered"
            # into the Files list as a row called gstore-share.bin. Folder
            # sharing writes one per shared folder, so this would arrive as a
            # pile of them after a repair.
            manifest_ids = {
                row.manifest_file_id
                for row in Shares(db).list_all()
                if row.manifest_file_id
            }
            for folder_id in FolderShares(db).shared_folder_ids():
                row = FolderShares(db).get(folder_id)
                if row is not None and row.manifest_file_id:
                    manifest_ids.add(row.manifest_file_id)

            for account in accounts.list_accounts():
                try:
                    credentials = accounts.get_credentials(account.id)
                    drive_files = list_app_files(credentials)
                except Exception as exc:
                    self.account_failed.emit(account.email, str(exc))
                    continue
                checked += 1
                log.info(
                    "reconcile: %s has %d app file(s) on Drive",
                    account.email, len(drive_files),
                )

                # Before anything is pruned: reconnect rows that lost their
                # account when it was deleted. They look like files with no
                # home at all, and pruning treats them as nothing to do, so
                # they would sit unavailable forever otherwise.
                got = reclaim_orphans(db, account.id, set(drive_files))
                reclaimed += got.total

                # Prune: in the index but no longer on Drive.
                for entry in index.list_files_for_account(account.id):
                    if entry.drive_file_id and entry.drive_file_id not in drive_files:
                        # Named, not counted. A pruned row is a file the user
                        # can no longer see in Gstore, and "3 pruned" tells
                        # nobody which three.
                        log.info(
                            "reconcile: pruning %r (%s) - no longer on %s",
                            entry.name, entry.drive_file_id, account.email,
                        )
                        index.delete_file(entry.id)
                        pruned += 1

                # Chunk part-files belong to chunked files, not the files table;
                # committed and pending chunks are both legitimate.
                chunk_ids = index.chunk_drive_ids(account.id)
                protected = chunk_ids | pending_ids | manifest_ids

                # Recover: on Drive but missing from the index.
                recovered_folder_id: int | None = None
                handled: set[str] = set()
                for drive_id, meta in drive_files.items():
                    if drive_id in protected:
                        continue

                    # Gstore's own index backups, like its share manifests,
                    # are bookkeeping rather than the user's files.
                    if is_backup_file(meta.get("name", "")):
                        continue

                    verdict = classify_part(
                        meta.get("name", ""), drive_id, protected, removable
                    )
                    if verdict == "unaccounted":
                        unaccounted += 1
                        continue
                    if verdict == "remove":
                        try:
                            # The only place this component removes anything
                            # from Drive. It gets a line of its own, every
                            # time, naming the file -- the absence of exactly
                            # this line is why a 21 GB loss had to be
                            # reconstructed from quota readings.
                            log.info(
                                "reconcile: trashing abandoned part %r (%s) "
                                "on %s",
                                meta.get("name", "?"), drive_id, account.email,
                            )
                            trash_drive_file(credentials, drive_id)
                            handled.add(drive_id)
                            tidied += 1
                        except Exception:
                            log.exception(
                                "reconcile: could not trash %s", drive_id
                            )
                        continue
                    if PART_MARKER in meta.get("name", ""):
                        continue  # a part-file in use: not an index entry

                    if index.find_file_by_drive_id(account.id, drive_id) is not None:
                        continue
                    if recovered_folder_id is None:
                        recovered_folder_id = index.get_or_create_folder(
                            _RECOVERED_FOLDER, None
                        )
                    index.create_file(
                        meta.get("name", "untitled"),
                        recovered_folder_id,
                        int(meta.get("size") or 0),
                        account.id,
                        drive_id,
                        md5=meta.get("md5Checksum"),
                    )
                    log.info(
                        "reconcile: recovering %r (%s) from %s",
                        meta.get("name", "untitled"), drive_id, account.email,
                    )
                    recovered += 1

                discarded.forget(handled)

            log.info(
                "reconcile finished: %d account(s), %d pruned, %d recovered, "
                "%d part(s) trashed, %d reconnected, %d unaccounted for",
                checked, pruned, recovered, tidied, reclaimed, unaccounted,
            )
            self.finished_summary.emit(
                checked, pruned, recovered, tidied, reclaimed, unaccounted
            )
        finally:
            db.close()
