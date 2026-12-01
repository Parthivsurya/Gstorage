"""Keep a copy of the index in each linked account's Gstore folder.

The local rotating backups cover a mistake. They do not cover the machine
dying, which is the failure that actually loses the map to a user's files --
the pieces stay in Drive, perfectly intact, with nothing left that knows
which account holds which. A copy in Drive is the only form of backup that
survives that, and it needs no second device, no external disk and no habit.

Every linked account gets the **same complete index**, because the index
describes all accounts rather than the one it happens to sit in. So linking
more accounts means more redundant copies, not a consistency problem: any
single one restores everything.

What goes up carries no credentials -- see
:func:`gstore.index.autobackup.prepare_for_upload`, which strips and then
*verifies*. Restoring from Drive therefore means signing in again, which is
already true of any backup restored onto a different machine.

A few are kept per account rather than one, so a backup taken from an index
that was already damaged does not overwrite the last good copy.
"""

from __future__ import annotations

import re

from google.oauth2.credentials import Credentials
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

from gstore.applog import get as get_logger
from gstore.drive.rate_limit import execute_with_backoff
from gstore.drive.service import drive_service
from gstore.index.autobackup import PREFIX, SUFFIX

log = get_logger(__name__)

BACKUP_MIME = "application/octet-stream"

# Enough that one bad snapshot cannot bury every good one, few enough that
# the index's own backups never become a storage problem.
KEEP_ON_DRIVE = 3

_NAME_RE = re.compile(
    r"^" + re.escape(PREFIX) + r"\d{8}T\d{6}Z" + re.escape(SUFFIX) + r"$"
)


def is_backup_file(name: str) -> bool:
    """Whether a Drive file is one of our index backups.

    Used by reconcile as well as here: these are Gstore's own bookkeeping,
    and a repair pass that "recovered" them would offer the user their own
    backups back as if they were lost files.
    """
    return _NAME_RE.match(name or "") is not None


def upload_backup(
    credentials: Credentials, path, parent_id: str | None = None
) -> str:
    """Put a prepared backup in this account's Gstore folder; return its id.

    `path` must come from `prepare_for_upload`. Nothing here re-checks for
    credentials, because a check that lives at the call site is a check
    somebody eventually forgets -- it is enforced where the file is made.
    """
    service = drive_service(credentials)
    body: dict = {"name": path.name, "mimeType": BACKUP_MIME}
    if parent_id:
        body["parents"] = [parent_id]
    media = MediaFileUpload(str(path), mimetype=BACKUP_MIME, resumable=False)
    created = execute_with_backoff(
        service.files().create(body=body, media_body=media, fields="id").execute
    )
    log.info("uploaded %s", path.name)
    return created["id"]


def list_backups(credentials: Credentials) -> list[dict]:
    """Index backups on this account, newest first.

    Sorted by name, which is a UTC timestamp in a format that sorts as text,
    rather than by Drive's own modified time -- the name records when the
    snapshot was *taken*, which is the thing that matters when choosing which
    to restore.
    """
    service = drive_service(credentials)
    found: list[dict] = []
    page_token = None
    while True:
        response = execute_with_backoff(
            lambda token=page_token: service.files()
            .list(
                q="trashed=false",
                spaces="drive",
                fields="nextPageToken, files(id, name, size, modifiedTime)",
                pageSize=1000,
                pageToken=token,
            )
            .execute()
        )
        found.extend(
            f for f in response.get("files", []) if is_backup_file(f.get("name"))
        )
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    return sorted(found, key=lambda f: f["name"], reverse=True)


def prune_backups(
    credentials: Credentials, keep: int = KEEP_ON_DRIVE
) -> int:
    """Delete this account's oldest index backups beyond `keep`.

    Only files whose names match the backup pattern exactly, and never below
    one -- the same rule the local rotation follows. These are files Gstore
    created, for its own use, and their names prove it, so deleting them is
    licensed by something written down rather than inferred from absence.
    """
    keep = max(1, keep)
    doomed = list_backups(credentials)[keep:]
    service = drive_service(credentials)
    removed = 0
    for item in doomed:
        try:
            execute_with_backoff(
                service.files().delete(fileId=item["id"]).execute
            )
            removed += 1
        except HttpError as exc:
            if exc.resp.status != 404:
                log.warning("could not remove old backup %s: %s",
                            item["name"], exc)
    if removed:
        log.info("removed %d old index backup(s)", removed)
    return removed


def download_backup(credentials: Credentials, file_id: str, dest) -> object:
    """Fetch a backup to `dest`. Returns the path written."""
    service = drive_service(credentials)
    data = execute_with_backoff(
        service.files().get_media(fileId=file_id).execute
    )
    dest.write_bytes(data)
    return dest
