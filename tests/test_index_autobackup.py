"""Automatic copies of the index, and the one rule they must never break.

The index is the only record of which account each file -- or each piece of
a split file -- lives on. Copies are therefore made without being asked, and
one of them leaves the machine, which is what makes a dead disk survivable.

That copy is also the risk. The index holds every linked account's OAuth
tokens, so uploading it unprepared would put a user's credentials in their
own Drive. These tests exist mostly to pin that down: the stripping happens
on a copy, the result is checked rather than assumed, and a file that still
holds a credential is refused rather than uploaded.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

import pytest

from gstore.db.database import Database
from gstore.drive.index_backup import is_backup_file
from gstore.index import autobackup as ab
from gstore.index.autobackup import (
    BackupError,
    backup_name,
    find_credentials,
    is_backup_name,
    prepare_for_upload,
    strip_credentials,
)

TOKEN = b"this-is-a-real-looking-oauth-token-blob"


@pytest.fixture
def home(tmp_path, monkeypatch):
    """An app-data directory of our own, so rotation cannot touch a real one."""
    monkeypatch.setattr(ab, "data_dir", lambda: tmp_path)
    return tmp_path


@pytest.fixture
def db(home):
    conn = Database(home / "gstore.db").open().initialize()
    conn.conn.execute(
        "INSERT INTO accounts(email, token_ref, token_blob) VALUES(?,?,?)",
        ("a@b.c", "keyring", TOKEN),
    )
    conn.conn.execute(
        "INSERT INTO accounts(email, token_ref, token_blob) VALUES(?,?,?)",
        ("d@e.f", "keyring", TOKEN + b"-2"),
    )
    conn.conn.commit()
    yield conn
    conn.close()


# -- credentials never leave the machine -------------------------------------


def test_a_prepared_backup_holds_no_credentials(db, home):
    staged = prepare_for_upload(db, home / "staging")

    assert find_credentials(staged) == []


def test_the_token_bytes_are_not_merely_unreferenced(db, home):
    """A deleted row can leave its bytes in a free page; VACUUM rewrites."""
    staged = prepare_for_upload(db, home / "staging")

    assert TOKEN not in staged.read_bytes()


def test_preparing_a_backup_does_not_touch_the_live_index(db, home):
    prepare_for_upload(db, home / "staging")

    assert find_credentials(home / "gstore.db") == [
        "accounts.token_blob", "accounts.token_ref"
    ]
    row = db.conn.execute("SELECT token_blob FROM accounts").fetchone()
    assert row["token_blob"] == TOKEN


def test_the_accounts_themselves_survive(db, home):
    """Stripping credentials must not strip the record of which accounts."""
    staged = prepare_for_upload(db, home / "staging")

    conn = sqlite3.connect(f"file:{staged}?mode=ro", uri=True)
    emails = sorted(r[0] for r in conn.execute("SELECT email FROM accounts"))
    conn.close()
    assert emails == ["a@b.c", "d@e.f"]


def test_a_file_that_still_holds_a_credential_is_refused(db, home, monkeypatch):
    """The guard, not the happy path: a schema change must not outrun this.

    If stripping ever silently fails, the next thing that happens must not be
    an upload.
    """
    monkeypatch.setattr(ab, "strip_credentials", lambda path: 0)

    with pytest.raises(BackupError, match="still holds credentials"):
        prepare_for_upload(db, home / "staging")


def test_nothing_is_left_on_disk_when_it_is_refused(db, home, monkeypatch):
    monkeypatch.setattr(ab, "strip_credentials", lambda path: 0)

    with pytest.raises(BackupError):
        prepare_for_upload(db, home / "staging")

    assert list((home / "staging").glob("*.db")) == []


def test_find_credentials_reports_each_column(db, home):
    """So a failure says what leaked, not merely that something did."""
    ab.export_index(db, home / "copy.db")

    assert set(find_credentials(home / "copy.db")) == {
        "accounts.token_blob", "accounts.token_ref"
    }


def test_stripping_an_index_with_no_tokens_is_harmless(db, home):
    ab.export_index(db, home / "copy.db")
    strip_credentials(home / "copy.db")

    assert strip_credentials(home / "copy.db") == 0


# -- the rotating local set --------------------------------------------------


def test_a_backup_is_written_and_found(db, home):
    written = ab.write_local(db)

    assert written.exists()
    assert ab.newest_local() == written


def test_the_oldest_are_dropped_beyond_the_limit(db, home):
    for n in range(ab.KEEP_LOCAL + 4):
        ab.write_local(db, now=datetime(2026, 1, 1, 0, n, tzinfo=timezone.utc))

    assert len(ab.list_local()) == ab.KEEP_LOCAL


def test_the_newest_is_the_one_kept(db, home):
    for n in range(ab.KEEP_LOCAL + 3):
        ab.write_local(db, now=datetime(2026, 1, 1, 0, n, tzinfo=timezone.utc))

    names = [p.name for p in ab.list_local()]
    assert names == sorted(names, reverse=True)
    assert names[0] == backup_name(
        datetime(2026, 1, 1, 0, ab.KEEP_LOCAL + 2, tzinfo=timezone.utc)
    )


def test_rotation_never_removes_every_copy(db, home):
    """A bad `keep` must not be able to leave the user with nothing."""
    ab.write_local(db)

    ab.rotate(keep=0)

    assert len(ab.list_local()) == 1


def test_rotation_only_touches_files_it_can_prove_it_wrote(db, home):
    """Deleting is licensed by a name it recognises, never by elsewhere."""
    for n in range(ab.KEEP_LOCAL + 2):
        ab.write_local(db, now=datetime(2026, 1, 1, 0, n, tzinfo=timezone.utc))
    stranger = ab.backups_dir() / "important-thing-of-the-users.db"
    stranger.write_bytes(b"not ours")

    ab.rotate()

    assert stranger.exists()


@pytest.mark.parametrize(
    "name,ours",
    [
        ("gstore-index-20261201T101500Z.db", True),
        ("gstore-index-20261201T101500Z.db.tmp", False),
        ("gstore-index-.db", False),
        ("gstore-index-notadate.db", False),
        ("gstore-share.bin", False),
        ("holiday.jpg", False),
        ("", False),
    ],
)
def test_only_our_own_names_are_recognised(name, ours):
    assert is_backup_name(name) is ours
    # The Drive side must agree, since it deletes by the same rule.
    assert is_backup_file(name) is ours


# -- not mistaken for the user's files ---------------------------------------


def test_reconcile_leaves_an_index_backup_alone():
    """It is app-created, so it comes back in the listing with no index row.

    Without this it would be "recovered" into the Files list -- the user
    being offered their own backups back as if they were lost files.
    """
    assert is_backup_file("gstore-index-20261201T101500Z.db")


# -- the setting -------------------------------------------------------------


def test_backups_are_on_by_default(tmp_path, monkeypatch):
    import gstore.config as cfg
    monkeypatch.setattr(cfg, "data_dir", lambda: tmp_path)

    assert cfg.index_backup_enabled()
    assert cfg.drive_backup_enabled()


def test_turning_local_copies_off_turns_the_drive_copy_off_too(
    tmp_path, monkeypatch
):
    """The uploaded file is made from the local snapshot; without one there
    is nothing to upload, so the weaker setting cannot outlive the stronger."""
    import gstore.config as cfg
    monkeypatch.setattr(cfg, "data_dir", lambda: tmp_path)

    cfg.set_index_backup_enabled(False)

    assert not cfg.index_backup_enabled()
    assert not cfg.drive_backup_enabled()


def test_the_drive_copy_can_be_declined_on_its_own(tmp_path, monkeypatch):
    import gstore.config as cfg
    monkeypatch.setattr(cfg, "data_dir", lambda: tmp_path)

    cfg.set_drive_backup_enabled(False)

    assert cfg.index_backup_enabled()
    assert not cfg.drive_backup_enabled()
