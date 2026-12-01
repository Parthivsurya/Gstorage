"""Persistence for linked Google accounts.

Credentials are serialized, Fernet-encrypted (see :mod:`gstore.auth.keystore`),
and stored in the local SQLite index. On load they are refreshed if expired and
any rotated token is written back.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

from gstore.auth import keystore
from gstore.auth.oauth import SCOPES
from gstore.db import Database


@dataclass(frozen=True)
class Account:
    id: int
    email: str
    quota_limit_bytes: int | None
    quota_used_bytes: int | None
    quota_synced_at: str | None
    status: str
    created_at: str
    # Drive id of this account's Gstore folder; None until one is created.
    drive_folder_id: str | None = None

    @property
    def is_revoked(self) -> bool:
        return self.status == "revoked"


class AccountStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    def add_account(self, credentials: Credentials, email: str) -> int:
        """Store (or re-link) an account by email; returns its row id.

        Re-linking a previously revoked account resets its status to 'active',
        which restores access to all of that account's existing files.
        """
        blob = keystore.encrypt(credentials.to_json().encode("utf-8"))
        self.db.conn.execute(
            "INSERT INTO accounts(email, token_ref, token_blob) VALUES(?, ?, ?) "
            "ON CONFLICT(email) DO UPDATE SET "
            "token_ref = excluded.token_ref, token_blob = excluded.token_blob, "
            "status = 'active'",
            (email, keystore.MASTER_KEY_NAME, blob),
        )
        self.db.conn.commit()
        row = self.db.conn.execute(
            "SELECT id FROM accounts WHERE email = ?", (email,)
        ).fetchone()
        return int(row["id"])

    def list_accounts(self) -> list[Account]:
        rows = self.db.conn.execute(
            "SELECT id, email, quota_limit_bytes, quota_used_bytes, "
            "quota_synced_at, status, created_at, drive_folder_id "
            "FROM accounts ORDER BY created_at, id"
        ).fetchall()
        return [
            Account(
                id=r["id"],
                email=r["email"],
                quota_limit_bytes=r["quota_limit_bytes"],
                quota_used_bytes=r["quota_used_bytes"],
                quota_synced_at=r["quota_synced_at"],
                status=r["status"],
                created_at=r["created_at"],
                drive_folder_id=r["drive_folder_id"],
            )
            for r in rows
        ]

    def set_status(self, account_id: int, status: str) -> None:
        """Update an account's health status ('active' | 'revoked')."""
        self.db.conn.execute(
            "UPDATE accounts SET status = ? WHERE id = ?", (status, account_id)
        )
        self.db.conn.commit()

    def drive_folder_id(self, account_id: int) -> str | None:
        """The Drive id of this account's Gstore folder, if one is known."""
        row = self.db.conn.execute(
            "SELECT drive_folder_id FROM accounts WHERE id = ?", (account_id,)
        ).fetchone()
        return None if row is None else row["drive_folder_id"]

    def set_drive_folder_id(self, account_id: int, folder_id: str | None) -> None:
        """Remember the folder to place this account's uploads in."""
        self.db.conn.execute(
            "UPDATE accounts SET drive_folder_id = ? WHERE id = ?",
            (folder_id, account_id),
        )
        self.db.conn.commit()

    def count(self) -> int:
        return int(
            self.db.conn.execute("SELECT count(*) c FROM accounts").fetchone()["c"]
        )

    def get_credentials(self, account_id: int) -> Credentials:
        """Load credentials, refreshing (and re-persisting) if expired."""
        row = self.db.conn.execute(
            "SELECT token_blob FROM accounts WHERE id = ?", (account_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"No account with id {account_id}")
        if row["token_blob"] is None:
            raise ValueError(f"Account {account_id} has no stored credentials")

        info = json.loads(keystore.decrypt(row["token_blob"]).decode("utf-8"))
        # Use the scopes actually granted to this token (stored in the blob), not
        # the app's current SCOPES: an account linked before the readonly upgrade
        # only holds drive.file, and forcing a broader scope list here would make
        # its refresh fail. `info["scopes"]` is present for tokens saved via
        # to_json(); SCOPES is only a fallback for older blobs that lack it.
        credentials = Credentials.from_authorized_user_info(
            info, scopes=info.get("scopes") or SCOPES
        )

        if not credentials.valid:
            try:
                credentials.refresh(Request())
            except RefreshError:
                # Token revoked or expired (not a transient network error, which
                # raises TransportError). Flag the account so its files show as
                # unavailable until the user re-links it.
                self.set_status(account_id, "revoked")
                raise
            self._persist_credentials(account_id, credentials)

        return credentials

    def update_quota(
        self, account_id: int, limit_bytes: int | None, used_bytes: int
    ) -> None:
        """Record the latest storageQuota snapshot for an account."""
        self.db.conn.execute(
            "UPDATE accounts SET quota_limit_bytes = ?, quota_used_bytes = ?, "
            "quota_synced_at = datetime('now') WHERE id = ?",
            (limit_bytes, used_bytes, account_id),
        )
        self.db.conn.commit()

    def remove_account(self, account_id: int) -> None:
        """Disconnect an account, keeping its row if anything still needs it.

        Deleting the row is the destructive path: files.home_account_id and
        chunks.account_id are ON DELETE SET NULL, so every file that lived
        there silently loses the record of where it lives — and re-linking
        the same account afterwards inserts a *new* row with a new id, so
        nothing reconnects. A user who removes an account and signs back in
        has every reason to expect their files back and does not get them.

        Clearing the credentials disconnects it just as completely: the
        tokens are gone from disk, which is the point of removing, and the
        row left behind is the one a later re-link updates in place, so
        access returns through the same id. A row nothing refers to is
        deleted outright, since keeping it would be clutter with no purpose.
        """
        # Share manifests count too. They are ON DELETE SET NULL as well, and
        # the manifest's account is the only thing that can delete it when a
        # share is withdrawn -- lose that and "Stop sharing" leaves a file on
        # Drive that nothing can ever remove.
        still_needed = self.db.conn.execute(
            "SELECT EXISTS("
            "  SELECT 1 FROM files WHERE home_account_id = :id"
            "  UNION ALL SELECT 1 FROM chunks WHERE account_id = :id"
            "  UNION ALL SELECT 1 FROM shares WHERE manifest_account_id = :id"
            "  UNION ALL SELECT 1 FROM folder_shares"
            "   WHERE manifest_account_id = :id"
            ") AS needed",
            {"id": account_id},
        ).fetchone()["needed"]

        if still_needed:
            self.db.conn.execute(
                "UPDATE accounts SET status = 'revoked', token_blob = NULL, "
                "token_ref = NULL WHERE id = ?",
                (account_id,),
            )
        else:
            self.db.conn.execute(
                "DELETE FROM accounts WHERE id = ?", (account_id,)
            )
        self.db.conn.commit()

    def _persist_credentials(self, account_id: int, credentials: Credentials) -> None:
        blob = keystore.encrypt(credentials.to_json().encode("utf-8"))
        self.db.conn.execute(
            "UPDATE accounts SET token_blob = ? WHERE id = ?", (blob, account_id)
        )
        self.db.conn.commit()
