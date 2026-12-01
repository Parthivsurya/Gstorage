"""Storage tab: combined-usage dashboard plus account management.

Owns the OAuth login and quota-refresh workers, since both concern the linked
accounts shown here.
"""

from __future__ import annotations

from datetime import date

from google.oauth2.credentials import Credentials
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from gstore import config
from gstore.auth.accounts import AccountStore
from gstore.db import Database
from gstore.drive.quota import aggregate
from gstore.format import human_bytes
from gstore.index import IndexStore
from gstore.drive.index_backup import download_backup, list_backups
from gstore.index.autobackup import write_local
from gstore.index.backup import InvalidBackup, export_index, import_index
from gstore.index.merge import compare, merge_backup
from gstore.ui.account_row import AccountRow
from gstore.ui.login_worker import LoginWorker
from gstore.ui.quota_worker import QuotaWorker
from gstore.ui.reconcile_worker import ReconcileWorker
from gstore.ui.backup_worker import BackupWorker
from gstore.ui.tidy_worker import TidyWorker


class StoragePanel(QWidget):
    # Emitted when the set of linked accounts changes (added/removed).
    accounts_changed = Signal()
    # Emitted when a reconcile changes the file index (prune/recover).
    index_changed = Signal()

    def __init__(self, db: Database) -> None:
        super().__init__()
        self.db = db
        self.accounts = AccountStore(db)
        self.index = IndexStore(db)
        self._login_worker: LoginWorker | None = None
        self._quota_worker: QuotaWorker | None = None
        self._reconcile_worker: ReconcileWorker | None = None
        self._tidy_worker: TidyWorker | None = None
        self._quota_errors: list[str] = []

        self._build_summary()
        self._build_account_list()
        self._build_buttons()

        self.status = QLabel("")
        self.status.setStyleSheet("color: #888;")

        layout = QVBoxLayout()
        layout.addWidget(self.summary_frame)
        layout.addWidget(self.accounts_title)
        layout.addWidget(self.account_list)
        layout.addLayout(self.button_row)
        layout.addWidget(self.auto_backup_box)
        layout.addWidget(self.status)
        self.setLayout(layout)

        self._refresh_dashboard()
        if self.accounts.count() > 0:
            self._start_quota_refresh()

    # -- widget construction --------------------------------------------------

    def _build_summary(self) -> None:
        self.summary_frame = QFrame()
        self.summary_frame.setFrameShape(QFrame.Shape.StyledPanel)

        heading = QLabel("Combined storage")
        heading.setStyleSheet("font-size: 13px; color: #888;")

        self.summary_headline = QLabel("—")
        self.summary_headline.setStyleSheet("font-size: 26px; font-weight: 700;")

        self.summary_bar = QProgressBar()
        self.summary_bar.setTextVisible(False)
        self.summary_bar.setFixedHeight(10)

        self.summary_detail = QLabel("No accounts linked yet.")
        self.summary_detail.setStyleSheet("color: #999;")

        layout = QVBoxLayout()
        layout.setContentsMargins(14, 12, 14, 12)
        layout.addWidget(heading)
        layout.addWidget(self.summary_headline)
        layout.addWidget(self.summary_bar)
        layout.addWidget(self.summary_detail)
        self.summary_frame.setLayout(layout)

    def _build_account_list(self) -> None:
        self.accounts_title = QLabel("Accounts")
        self.accounts_title.setStyleSheet(
            "font-size: 15px; font-weight: 600; margin-top: 8px;"
        )
        self.account_list = QListWidget()
        self.account_list.currentItemChanged.connect(self._update_buttons)

    def _build_buttons(self) -> None:
        self.add_button = QPushButton("Add Google account")
        self.add_button.clicked.connect(self._on_add_clicked)

        self.remove_button = QPushButton("Remove selected")
        self.remove_button.clicked.connect(self._on_remove_clicked)
        self.remove_button.setEnabled(False)

        self.refresh_button = QPushButton("Refresh usage")
        self.refresh_button.clicked.connect(self._start_quota_refresh)

        self.repair_button = QPushButton("Repair / re-sync")
        self.repair_button.setToolTip(
            "Reconcile the index with each Drive: drop files deleted elsewhere, "
            "recover app files missing from the index."
        )
        self.repair_button.clicked.connect(self._start_reconcile)

        self.tidy_button = QPushButton("Tidy up my Drive")
        self.tidy_button.setToolTip(
            "Move files Gstore uploaded before it had its own folder into the "
            "Gstore folder on each account. Metadata only — nothing is "
            "re-uploaded and share links keep working."
        )
        self.tidy_button.clicked.connect(self._start_tidy)

        self.backup_button = QPushButton("Back up index…")
        self.backup_button.setToolTip(
            "Save a snapshot of the local index — the only map of which account "
            "each file lives on — to a file you can restore later."
        )
        self.backup_button.clicked.connect(self._on_backup_clicked)

        self.restore_button = QPushButton("Restore index…")
        self.restore_button.setToolTip(
            "Replace the current index with a previously saved backup."
        )
        self.restore_button.clicked.connect(self._on_restore_clicked)

        self.restore_drive_button = QPushButton("Restore from Drive…")
        self.restore_drive_button.setToolTip(
            "Fetch the newest automatic backup from your linked accounts. "
            "Use this on a new computer, after signing in."
        )
        self.restore_drive_button.clicked.connect(self._on_restore_from_drive)

        # The whole point of an automatic backup is that it happens to people
        # who would never press a backup button, so it is on unless declined.
        self.auto_backup_box = QCheckBox("Keep a copy of the index in my Drive")
        self.auto_backup_box.setToolTip(
            "Saves the index — the only record of which account each file is "
            "on — into the Gstore folder of every linked account, so it "
            "survives this computer. Your sign-ins are never included, so "
            "restoring on a new machine means signing in again."
        )
        self.auto_backup_box.setChecked(config.drive_backup_enabled())
        self.auto_backup_box.toggled.connect(self._on_auto_backup_toggled)

        self.button_row = QHBoxLayout()
        self.button_row.addWidget(self.add_button)
        self.button_row.addWidget(self.remove_button)
        self.button_row.addWidget(self.refresh_button)
        self.button_row.addWidget(self.repair_button)
        self.button_row.addWidget(self.tidy_button)
        self.button_row.addWidget(self.backup_button)
        self.button_row.addWidget(self.restore_button)
        self.button_row.addWidget(self.restore_drive_button)
        self.button_row.addStretch()

    # -- rendering ------------------------------------------------------------

    def reload(self) -> None:
        """Re-render from the index after an external change (e.g. an upload)."""
        self._refresh_dashboard()

    def _refresh_dashboard(self) -> None:
        accounts = self.accounts.list_accounts()

        self.account_list.clear()
        for account in accounts:
            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole, account.id)
            row = AccountRow(account)
            item.setSizeHint(row.sizeHint())
            self.account_list.addItem(item)
            self.account_list.setItemWidget(item, row)

        self._render_summary(accounts)
        self._update_buttons()

    def _render_summary(self, accounts: list) -> None:
        if not accounts:
            self.summary_headline.setText("—")
            self.summary_bar.setRange(0, 100)
            self.summary_bar.setValue(0)
            self.summary_detail.setText("No accounts linked yet.")
            return

        combined = aggregate(accounts)

        if combined.synced_count == 0:
            self.summary_headline.setText("—")
            self.summary_bar.setRange(0, 0)
            self.summary_detail.setText("Fetching usage…")
            return

        if combined.total_limit is None:
            self.summary_headline.setText(
                f"{human_bytes(combined.total_used)} used · unlimited"
            )
            self.summary_bar.setRange(0, 0)
            self.summary_detail.setText(
                f"{combined.synced_count} of {len(accounts)} account(s) synced"
            )
            return

        free = combined.total_free or 0
        percent = (
            int(combined.total_used * 100 / combined.total_limit)
            if combined.total_limit > 0
            else 0
        )
        self.summary_headline.setText(f"{human_bytes(free)} free")
        self.summary_bar.setRange(0, 100)
        self.summary_bar.setValue(percent)
        self.summary_detail.setText(
            f"{human_bytes(combined.total_used)} used of "
            f"{human_bytes(combined.total_limit)}  ·  "
            f"{combined.synced_count} of {len(accounts)} account(s) synced"
        )

    def _update_buttons(self) -> None:
        self.remove_button.setEnabled(self.account_list.currentItem() is not None)

    # -- quota refresh --------------------------------------------------------

    def _start_quota_refresh(self) -> None:
        if self._quota_worker is not None:
            return
        if self.accounts.count() == 0:
            return
        self._quota_errors = []
        self.refresh_button.setEnabled(False)
        self.status.setText("Refreshing usage…")

        worker = QuotaWorker(self)
        worker.account_updated.connect(self._on_quota_updated)
        worker.account_failed.connect(self._on_quota_failed)
        worker.finished.connect(self._on_quota_finished)
        self._quota_worker = worker
        worker.start()

    def _on_quota_updated(self, account_id: int) -> None:
        self._refresh_dashboard()

    def _on_quota_failed(self, account_id: int, message: str) -> None:
        self._quota_errors.append(f"account {account_id}: {message}")
        # get_credentials may have just flagged this account revoked; re-render
        # so its row (and any dependent files) show the unavailable state.
        self._refresh_dashboard()
        self.index_changed.emit()

    def _on_quota_finished(self) -> None:
        self._quota_worker = None
        self.refresh_button.setEnabled(True)
        if self._quota_errors:
            self.status.setText(
                f"Usage updated, {len(self._quota_errors)} account(s) failed"
            )
        else:
            self.status.setText("Usage up to date")

    # -- repair / reconcile ---------------------------------------------------

    def _start_reconcile(self) -> None:
        if self._reconcile_worker is not None:
            return
        if self.accounts.count() == 0:
            self.status.setText("Link an account before repairing.")
            return
        self.repair_button.setEnabled(False)
        self.status.setText("Repairing / re-syncing…")

        worker = ReconcileWorker(self)
        worker.finished_summary.connect(self._on_reconcile_summary)
        worker.account_failed.connect(self._on_reconcile_account_failed)
        worker.finished.connect(self._on_reconcile_finished)
        self._reconcile_worker = worker
        worker.start()

    def _on_reconcile_summary(
        self, checked: int, pruned: int, recovered: int, tidied: int,
        reclaimed: int = 0, unaccounted: int = 0,
    ) -> None:
        summary = (
            f"Re-synced {checked} account(s): "
            f"{pruned} pruned, {recovered} recovered."
        )
        if reclaimed:
            summary += f" {reclaimed} reconnected to their account."
        if tidied:
            summary += f" {tidied} abandoned part-file(s) moved to Trash."
        if unaccounted:
            # Said out loud rather than quietly acted on. These are the files
            # the old cleanup would have destroyed; the user is told they
            # exist and that Gstore has deliberately left them alone.
            summary += (
                f" {unaccounted} part-file(s) not in this index were left "
                "untouched."
            )
        self.status.setText(summary)
        if pruned or recovered or reclaimed:
            self.index_changed.emit()

    def _on_reconcile_account_failed(self, email: str, message: str) -> None:
        self._quota_errors.append(f"{email}: {message}")

    def _on_reconcile_finished(self) -> None:
        self._reconcile_worker = None
        self.repair_button.setEnabled(True)

    # -- tidy up --------------------------------------------------------------

    def _start_tidy(self) -> None:
        if self._tidy_worker is not None:
            return
        if self.accounts.count() == 0:
            self.status.setText("Link an account before tidying.")
            return
        self.tidy_button.setEnabled(False)
        self.status.setText("Tidying up…")

        worker = TidyWorker(self)
        worker.finished_summary.connect(self._on_tidy_summary)
        worker.account_failed.connect(self._on_tidy_account_failed)
        worker.progress.connect(self._on_tidy_progress)
        worker.cancelled.connect(self._on_tidy_cancelled)
        worker.finished.connect(self._on_tidy_finished)
        self._tidy_worker = worker
        worker.start()

    def _on_tidy_progress(self, email: str, done: int, total: int) -> None:
        self.status.setText(f"Tidying {email}: {done} of {total}…")

    def _on_tidy_summary(self, tidied: int, moved: int, failed: int) -> None:
        if moved == 0 and failed == 0:
            self.status.setText("Nothing to tidy — every file is already in place.")
        else:
            summary = f"Moved {moved} file(s) into the Gstore folder"
            summary += f" on {tidied} account(s)." if tidied != 1 else "."
            if failed:
                summary += f" {failed} could not be moved."
            self.status.setText(summary)

    def _on_tidy_account_failed(self, email: str, message: str) -> None:
        self._quota_errors.append(f"{email}: {message}")

    def _on_tidy_cancelled(self) -> None:
        self.status.setText("Tidy-up stopped. Files already moved stay moved.")

    def _on_tidy_finished(self) -> None:
        self._tidy_worker = None
        self.tidy_button.setEnabled(True)

    # -- add account ----------------------------------------------------------

    def _on_add_clicked(self) -> None:
        if self._login_worker is not None:
            return
        self.add_button.setEnabled(False)
        self.status.setText("Opening browser for Google sign-in…")

        worker = LoginWorker(self)
        worker.succeeded.connect(self._on_login_succeeded)
        worker.failed.connect(self._on_login_failed)
        worker.finished.connect(self._on_login_finished)
        self._login_worker = worker
        worker.start()

    def _on_login_succeeded(self, credentials: Credentials, email: str) -> None:
        self.accounts.add_account(credentials, email)
        self.status.setText(f"Linked {email}")
        self._refresh_dashboard()
        self.accounts_changed.emit()
        self._start_quota_refresh()

    def _on_login_failed(self, message: str) -> None:
        QMessageBox.warning(self, "Sign-in failed", message)
        self.status.setText("Sign-in failed")

    def _on_login_finished(self) -> None:
        self._login_worker = None
        self.add_button.setEnabled(True)

    # -- remove account -------------------------------------------------------

    def _on_remove_clicked(self) -> None:
        item = self.account_list.currentItem()
        if item is None:
            return
        account_id = int(item.data(Qt.ItemDataRole.UserRole))
        row = self.account_list.itemWidget(item)
        email = row.email.text() if isinstance(row, AccountRow) else "this account"

        hosted = self.index.count_files_on_account(account_id)
        message = (
            f"Remove {email} from Gstore?\n\n"
            "This only unlinks it locally; nothing in Google Drive is deleted."
        )
        if hosted:
            # Removal orphans these files: without the account's token their bytes
            # can't be reached. Re-linking instead keeps them accessible.
            message += (
                f"\n\n⚠ {hosted} file(s) live on this account. They cannot be "
                "opened until you sign in to it again."
            )
        confirm = QMessageBox.question(self, "Remove account", message)
        if confirm == QMessageBox.StandardButton.Yes:
            self.accounts.remove_account(account_id)
            self._refresh_dashboard()
            self.accounts_changed.emit()
            if hosted:
                self.index_changed.emit()  # files just became unavailable

    # -- backup / restore -----------------------------------------------------

    def _on_backup_clicked(self) -> None:
        default_name = f"gstore-index-{date.today().isoformat()}.db"
        path, _ = QFileDialog.getSaveFileName(
            self, "Back up index", default_name, "Gstore index (*.db)"
        )
        if not path:
            return
        try:
            export_index(self.db, path)
        except Exception as exc:  # disk full, bad path, etc.
            QMessageBox.warning(self, "Backup failed", str(exc))
            self.status.setText("Backup failed")
            return
        self.status.setText(f"Index backed up to {path}")

    def _apply_backup(self, path, origin: str) -> bool:
        """Ask how to use a backup, then do it. True if the index changed.

        Merge is offered first and is the default, because replacing is only
        right when there is nothing to lose. Two machines sharing accounts
        keep two indexes that drift apart -- a file uploaded on one is never
        recorded by the other -- so replacing on the machine with the older
        backup destroys the map to everything only it knew. The files stay in
        Drive with nothing able to find them.

        Merging into an empty index does exactly what replacing did, so a
        restore onto a new machine is unaffected.
        """
        try:
            plan = compare(self.db, path)
        except Exception as exc:  # noqa: BLE001 - unreadable file, bad schema
            QMessageBox.warning(self, "Restore failed", f"{type(exc).__name__}: {exc}")
            return False

        detail = (
            f"This backup knows about {plan.files_added} file(s) and "
            f"{plan.chunks_added} piece(s) that this computer does not.\n\n"
        )
        if plan.files_only_here:
            detail += (
                f"This computer knows about {plan.files_only_here} file(s) "
                "the backup does not — most likely uploaded from another "
                "device.\n\nMerge keeps both. Replace would lose those "
                f"{plan.files_only_here}.\n\n"
            )
        detail += "Nothing in Google Drive is changed either way."

        ask = QMessageBox(self)
        ask.setIcon(QMessageBox.Icon.Question)
        ask.setText(f"Use the backup from {origin}?")
        ask.setInformativeText(detail)
        merge = ask.addButton("Merge", QMessageBox.ButtonRole.AcceptRole)
        replace = ask.addButton("Replace", QMessageBox.ButtonRole.DestructiveRole)
        ask.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        ask.setDefaultButton(merge)
        ask.exec()
        chosen = ask.clickedButton()
        if chosen not in (merge, replace):
            return False

        # Whatever happens next, the index as it stands right now is on disk
        # first. A restore the user regrets should cost a few clicks, not the
        # map to their files.
        try:
            safety = write_local(self.db)
            log_note = f" (previous index saved as {safety.name})"
        except Exception:  # noqa: BLE001 - never block a restore on this
            log_note = ""

        try:
            if chosen is merge:
                got = merge_backup(self.db, path)
                self.status.setText(
                    f"Merged {origin}: added {got.files_added} file(s), "
                    f"{got.chunks_added} piece(s).{log_note}"
                )
            else:
                import_index(self.db, path)
                self.status.setText(f"Index replaced from {origin}.{log_note}")
        except InvalidBackup as exc:
            QMessageBox.warning(self, "Restore failed", str(exc))
            return False
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(
                self, "Restore failed", f"{type(exc).__name__}: {exc}"
            )
            return False

        self._refresh_dashboard()
        self.accounts_changed.emit()
        self.index_changed.emit()
        return True

    def _on_auto_backup_toggled(self, enabled: bool) -> None:
        config.set_drive_backup_enabled(enabled)
        if enabled:
            self.status.setText("Your index will be copied to your Drive.")
            # Act on the choice now rather than at the next six-hourly tick:
            # someone who just turned this on wants a copy to exist.
            worker = BackupWorker(self, to_drive=True)
            worker.finished_summary.connect(
                lambda path, n: self.status.setText(
                    f"Index copied to {n} account(s)." if n
                    else "Index copied locally."
                )
            )
            worker.start()
            self._auto_backup_worker = worker
        else:
            self.status.setText(
                "Gstore will stop copying the index to your Drive. "
                "Copies already there are left alone."
            )

    def _on_restore_from_drive(self) -> None:
        """Fetch the newest automatic backup any linked account holds.

        Newest wins across accounts. Every account gets the same complete
        index, so they only differ by when each was written -- and the most
        recent is the one that knows about the most files.
        """
        if self.accounts.count() == 0:
            QMessageBox.information(
                self,
                "Sign in first",
                "Link the Google account that holds your backup, then try "
                "again.",
            )
            return

        best = None   # (name, account_email, file_id, credentials)
        failures = []
        for account in self.accounts.list_accounts():
            try:
                credentials = self.accounts.get_credentials(account.id)
                for item in list_backups(credentials):
                    if best is None or item["name"] > best[0]:
                        best = (item["name"], account.email, item["id"],
                                credentials)
            except Exception as exc:  # noqa: BLE001
                failures.append(f"{account.email}: {exc}")

        if best is None:
            QMessageBox.information(
                self,
                "No backup found",
                "None of your linked accounts holds an automatic index "
                "backup."
                + ("\n\nCould not check: " + "; ".join(failures)
                   if failures else ""),
            )
            return

        name, email, file_id, credentials = best
        when = name[len("gstore-index-"):-len(".db")]

        import tempfile
        from pathlib import Path

        try:
            staged = Path(tempfile.mkdtemp()) / name
            download_backup(credentials, file_id, staged)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(
                self, "Could not fetch the backup",
                f"{type(exc).__name__}: {exc}",
            )
            return

        self._apply_backup(staged, f"{email}, saved {when} UTC")

    def _on_restore_clicked(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Restore index", "", "Gstore index (*.db);;All files (*)"
        )
        if not path:
            return
        # Deliberately the same path as a Drive restore: a backup from
        # another computer is a backup from another computer however it got
        # here, and the sign-in warning and the merge choice both apply.
        if self._apply_backup(path, "that file"):
            QMessageBox.information(
                self,
                "Sign-ins are not restored",
                "If this backup came from another computer, you will need to "
                "sign in to your accounts again.\n\nNothing in Google Drive "
                "was changed.",
            )
