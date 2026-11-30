"""Tests for removing an account without losing where its files live.

Deleting an account row is the one action in Gstore that can quietly unmap a
user's whole library. files.home_account_id and chunks.account_id are
ON DELETE SET NULL, so the row going away blanks every pointer to it — and
because re-linking inserts a new row with a new id, signing back in does not
put them back. Someone who removes an account and immediately re-adds it has
every reason to expect their files, and used to get none.

The Drive ids survive that, which is what makes the damage repairable at all.
"""

from __future__ import annotations

import pytest

from gstore.auth.accounts import AccountStore
from gstore.db.database import Database
from gstore.index.reclaim import orphan_counts, reclaim_orphans


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "idx.db").open().initialize()
    yield d
    d.close()


def _account(db, account_id: int, email: str) -> None:
    db.conn.execute(
        "INSERT INTO accounts(id, email, token_blob, token_ref) "
        "VALUES(?, ?, X'00', 'key')",
        (account_id, email),
    )
    db.conn.commit()


def _file(db, name: str, account_id: int | None, drive_id: str) -> int:
    cur = db.conn.execute(
        "INSERT INTO files(name, size_bytes, home_account_id, drive_file_id) "
        "VALUES(?, 10, ?, ?)",
        (name, account_id, drive_id),
    )
    db.conn.commit()
    return cur.lastrowid


def _chunk(db, file_id: int, seq: int, account_id: int | None, drive_id: str):
    db.conn.execute(
        "INSERT INTO chunks(file_id, sequence, account_id, drive_file_id, "
        "md5, size_bytes) VALUES(?, ?, ?, ?, 'm', 10)",
        (file_id, seq, account_id, drive_id),
    )
    db.conn.commit()


# -- removing an account -----------------------------------------------------


def test_removing_an_account_with_files_keeps_its_row(db):
    """Deleting it would blank every pointer to it."""
    _account(db, 1, "a@x.com")
    _file(db, "a.bin", 1, "DRIVE1")

    AccountStore(db).remove_account(1)

    row = db.conn.execute("SELECT * FROM accounts WHERE id = 1").fetchone()
    assert row is not None, "the row was deleted and the files are now orphans"
    assert row["status"] == "revoked"


def test_removing_clears_the_credentials(db):
    """The point of removing is that the tokens stop being on disk."""
    _account(db, 1, "a@x.com")
    _file(db, "a.bin", 1, "DRIVE1")

    AccountStore(db).remove_account(1)

    row = db.conn.execute("SELECT * FROM accounts WHERE id = 1").fetchone()
    assert row["token_blob"] is None
    assert row["token_ref"] is None


def test_the_files_keep_pointing_at_it(db):
    _account(db, 1, "a@x.com")
    _file(db, "a.bin", 1, "DRIVE1")

    AccountStore(db).remove_account(1)

    kept = db.conn.execute("SELECT home_account_id FROM files").fetchone()
    assert kept["home_account_id"] == 1, "the file lost its account"


def test_chunks_keep_pointing_at_it_too(db):
    _account(db, 1, "a@x.com")
    fid = _file(db, "big.bin", None, None)
    _chunk(db, fid, 0, 1, "CHUNK1")

    AccountStore(db).remove_account(1)

    assert db.conn.execute(
        "SELECT account_id FROM chunks"
    ).fetchone()["account_id"] == 1


def test_signing_back_in_restores_access_through_the_same_row(db):
    """The round trip a user actually performs: remove, then re-add."""
    _account(db, 1, "a@x.com")
    _file(db, "a.bin", 1, "DRIVE1")
    store = AccountStore(db)
    store.remove_account(1)

    # add_account's ON CONFLICT(email) path, without needing real credentials.
    db.conn.execute(
        "INSERT INTO accounts(email, token_ref, token_blob) VALUES('a@x.com', "
        "'key', X'01') ON CONFLICT(email) DO UPDATE SET token_ref = "
        "excluded.token_ref, token_blob = excluded.token_blob, status = 'active'"
    )
    db.conn.commit()

    row = db.conn.execute("SELECT id, status FROM accounts").fetchone()
    assert row["id"] == 1, "a second row was created; the files stay orphaned"
    assert row["status"] == "active"
    assert db.conn.execute(
        "SELECT home_account_id FROM files"
    ).fetchone()["home_account_id"] == 1


def test_an_account_nothing_refers_to_is_deleted_outright(db):
    """Keeping it would be clutter with nothing to protect."""
    _account(db, 1, "unused@x.com")

    AccountStore(db).remove_account(1)

    assert db.conn.execute("SELECT count(*) c FROM accounts").fetchone()["c"] == 0


# -- repairing an index already broken this way ------------------------------


def test_orphans_are_counted_without_changing_anything(db):
    _account(db, 2, "new@x.com")
    fid = _file(db, "a.bin", None, "DRIVE1")
    _chunk(db, fid, 0, None, "CHUNK1")

    counts = orphan_counts(db)

    assert (counts.files, counts.chunks) == (1, 1)
    assert counts.total == 2


def test_an_orphaned_file_is_reconnected_by_its_drive_id(db):
    _account(db, 2, "new@x.com")
    _file(db, "a.bin", None, "DRIVE1")

    got = reclaim_orphans(db, 2, {"DRIVE1"})

    assert got.files == 1
    assert db.conn.execute(
        "SELECT home_account_id FROM files"
    ).fetchone()["home_account_id"] == 2


def test_orphaned_chunks_are_reconnected_too(db):
    """The 20 GB case: 409 rows, none of which knows its account."""
    _account(db, 2, "new@x.com")
    fid = _file(db, "big.bin", None, None)
    for i in range(5):
        _chunk(db, fid, i, None, f"CHUNK{i}")

    got = reclaim_orphans(db, 2, {f"CHUNK{i}" for i in range(5)})

    assert got.chunks == 5
    assert db.conn.execute(
        "SELECT count(*) c FROM chunks WHERE account_id = 2"
    ).fetchone()["c"] == 5


def test_an_account_never_claims_a_file_it_does_not_hold(db):
    """Only ids the account actually reports are rewritten."""
    _account(db, 2, "new@x.com")
    _file(db, "mine.bin", None, "DRIVE1")
    _file(db, "theirs.bin", None, "DRIVE2")

    got = reclaim_orphans(db, 2, {"DRIVE1"})

    assert got.files == 1
    rows = {
        r["name"]: r["home_account_id"]
        for r in db.conn.execute("SELECT name, home_account_id FROM files")
    }
    assert rows == {"mine.bin": 2, "theirs.bin": None}


def test_a_file_that_still_has_an_account_is_left_alone(db):
    _account(db, 1, "a@x.com")
    _account(db, 2, "b@x.com")
    _file(db, "a.bin", 1, "DRIVE1")

    reclaim_orphans(db, 2, {"DRIVE1"})

    assert db.conn.execute(
        "SELECT home_account_id FROM files"
    ).fetchone()["home_account_id"] == 1, "a healthy row was stolen"


def test_nothing_to_reclaim_is_not_an_error(db):
    _account(db, 2, "new@x.com")

    assert reclaim_orphans(db, 2, set()).total == 0
    assert reclaim_orphans(db, 2, {"NOTHING"}).total == 0


def test_the_whole_recovery_end_to_end(db):
    """Delete the account the old way, then repair it back."""
    _account(db, 1, "a@x.com")
    fid = _file(db, "big.bin", None, None)
    for i in range(3):
        _chunk(db, fid, i, 1, f"CHUNK{i}")
    _file(db, "small.bin", 1, "DRIVE1")

    db.conn.execute("DELETE FROM accounts WHERE id = 1")   # the old behaviour
    db.conn.commit()
    assert orphan_counts(db).total == 4

    _account(db, 7, "a@x.com")                             # re-linked, new id
    got = reclaim_orphans(db, 7, {"DRIVE1", "CHUNK0", "CHUNK1", "CHUNK2"})

    assert (got.files, got.chunks) == (1, 3)
    assert orphan_counts(db).total == 0
