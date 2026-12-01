"""Combining a backup into a live index rather than overwriting it.

Restoring used to replace. That is right on a dead machine and a quiet
disaster on a working one, and the working one is not a rare case: anyone
running Gstore on two computers with the same accounts has two indexes that
drift apart, because a file uploaded on one is never recorded by the other.

Replacing then destroys the map to everything only the other index knew --
the files sit in Drive, intact, with nothing able to find them, and the next
automatic backup uploads the reduced index until the good copies are pruned.

The rule these pin down: **a merge never removes anything, and the row
already here always wins.**
"""

from __future__ import annotations

import pytest

from gstore.db.database import Database
from gstore.index.backup import export_index
from gstore.index.merge import compare, merge_backup


def _index(path, *, files=(), chunked=None, folder="Work", email="a@b.c"):
    db = Database(path).open().initialize()
    db.conn.execute(
        "INSERT INTO accounts(email, token_ref) VALUES(?, 'r')", (email,)
    )
    account = db.conn.execute("SELECT id FROM accounts").fetchone()["id"]
    parent = db.conn.execute(
        "INSERT INTO folders(name, parent_id) VALUES(?, NULL)", (folder,)
    ).lastrowid
    for name in files:
        db.conn.execute(
            "INSERT INTO files(name, size_bytes, parent_id, home_account_id,"
            " drive_file_id) VALUES(?,?,?,?,?)",
            (name, 100, parent, account, f"drive-{name}"),
        )
    if chunked:
        file_id = db.conn.execute(
            "INSERT INTO files(name, size_bytes, parent_id) VALUES(?,?,?)",
            (chunked, 150_000_000, parent),
        ).lastrowid
        for seq in range(3):
            db.conn.execute(
                "INSERT INTO chunks(file_id, sequence, account_id,"
                " drive_file_id, size_bytes) VALUES(?,?,?,?,?)",
                (file_id, seq, account, f"chunk-{chunked}-{seq}", 50_000_000),
            )
    db.conn.commit()
    return db


def _names(db):
    return sorted(r[0] for r in db.conn.execute("SELECT name FROM files"))


@pytest.fixture
def two_devices(tmp_path):
    """The real situation: one set of accounts, two machines, two indexes."""
    mac = _index(tmp_path / "mac.db",
                 files=["shared", "mac-only"], chunked="mac-big.zip")
    win = _index(tmp_path / "win.db",
                 files=["shared", "win-only"], chunked="win-big.zip")
    backup = tmp_path / "from-windows.db"
    export_index(win, backup)
    yield mac, win, backup
    mac.close()
    win.close()


# -- the thing that must never happen ----------------------------------------


def test_a_merge_keeps_what_only_this_machine_knew(two_devices):
    """The regression. A replace lost these outright."""
    mac, _win, backup = two_devices

    merge_backup(mac, backup)

    assert "mac-only" in _names(mac)
    assert "mac-big.zip" in _names(mac)


def test_a_merge_gains_what_only_the_other_machine_knew(two_devices):
    mac, _win, backup = two_devices

    merge_backup(mac, backup)

    assert "win-only" in _names(mac)
    assert "win-big.zip" in _names(mac)


def test_a_merge_never_reduces_the_file_count(two_devices):
    mac, _win, backup = two_devices
    before = len(_names(mac))

    merge_backup(mac, backup)

    assert len(_names(mac)) >= before


def test_the_comparison_says_what_a_replace_would_cost(two_devices):
    """Shown to the user before they choose, so the choice is informed."""
    mac, _win, backup = two_devices

    plan = compare(mac, backup)

    # mac-only and mac-big.zip: a replace would lose the map to both.
    assert plan.files_only_here == 2
    assert plan.files_added == 2            # win-only and win-big.zip
    assert plan.chunks_added == 3


def test_a_split_file_is_counted_in_what_a_replace_would_cost(two_devices):
    """It has no Drive id of its own, so counting those alone missed it --
    and split files are the large ones, which makes it the worst thing to
    leave out of the warning."""
    mac, _win, backup = two_devices

    plan = compare(mac, backup)

    mac.conn.execute("DELETE FROM files WHERE name = 'mac-only'")
    mac.conn.commit()
    only_the_split_file_left = compare(mac, backup)

    assert plan.files_only_here == 2
    assert only_the_split_file_left.files_only_here == 1


def test_comparing_changes_nothing(two_devices):
    mac, _win, backup = two_devices
    before = _names(mac)

    compare(mac, backup)

    assert _names(mac) == before


# -- identity comes from Drive, not from names -------------------------------


def test_a_file_both_machines_know_is_not_duplicated(two_devices):
    mac, _win, backup = two_devices

    merge_backup(mac, backup)

    count = mac.conn.execute(
        "SELECT count(*) FROM files WHERE name = 'shared'"
    ).fetchone()[0]
    assert count == 1


def test_merging_the_same_backup_twice_adds_nothing_the_second_time(
    two_devices
):
    """Idempotent, or a nervous user clicking twice doubles their index.

    The split file is the hard case: it has no Drive id of its own, so it is
    identified by one of its pieces, which do.
    """
    mac, _win, backup = two_devices
    merge_backup(mac, backup)
    after_first = _names(mac)

    second = merge_backup(mac, backup)

    assert _names(mac) == after_first
    assert second.files_added == 0
    assert second.chunks_added == 0


def test_a_split_files_pieces_come_across_once(two_devices):
    mac, _win, backup = two_devices

    merge_backup(mac, backup)
    merge_backup(mac, backup)

    pieces = mac.conn.execute(
        "SELECT count(*) FROM chunks WHERE file_id = "
        "(SELECT id FROM files WHERE name = 'win-big.zip')"
    ).fetchone()[0]
    assert pieces == 3


def test_folders_are_matched_by_path_not_by_row_id(two_devices):
    """Row ids mean nothing across two databases; the path is the folder."""
    mac, _win, backup = two_devices

    merge_backup(mac, backup)

    count = mac.conn.execute(
        "SELECT count(*) FROM folders WHERE name = 'Work'"
    ).fetchone()[0]
    assert count == 1


def test_a_nested_folder_from_the_backup_is_recreated(tmp_path):
    here = _index(tmp_path / "here.db", files=["a"])
    there = _index(tmp_path / "there.db", files=[])
    parent = there.conn.execute(
        "SELECT id FROM folders WHERE name = 'Work'"
    ).fetchone()["id"]
    child = there.conn.execute(
        "INSERT INTO folders(name, parent_id) VALUES('Deep', ?)", (parent,)
    ).lastrowid
    account = there.conn.execute("SELECT id FROM accounts").fetchone()["id"]
    there.conn.execute(
        "INSERT INTO files(name, size_bytes, parent_id, home_account_id,"
        " drive_file_id) VALUES('buried.txt', 1, ?, ?, 'drive-buried')",
        (child, account),
    )
    there.conn.commit()
    backup = tmp_path / "b.db"
    export_index(there, backup)

    merge_backup(here, backup)

    row = here.conn.execute(
        "SELECT f.name AS folder FROM files fi JOIN folders f "
        "ON f.id = fi.parent_id WHERE fi.name = 'buried.txt'"
    ).fetchone()
    assert row["folder"] == "Deep"
    here.close()
    there.close()


# -- accounts ----------------------------------------------------------------


def test_an_account_this_machine_has_keeps_its_own_row(two_devices):
    """Which means it keeps its credentials; the backup's copy has none."""
    mac, _win, backup = two_devices
    before = mac.conn.execute(
        "SELECT id, token_ref FROM accounts WHERE email = 'a@b.c'"
    ).fetchone()

    merge_backup(mac, backup)

    after = mac.conn.execute(
        "SELECT id, token_ref FROM accounts WHERE email = 'a@b.c'"
    ).fetchone()
    assert (after["id"], after["token_ref"]) == (before["id"], before["token_ref"])


def test_an_account_only_the_backup_knew_arrives_needing_a_sign_in(tmp_path):
    here = _index(tmp_path / "here.db", files=["a"], email="one@x.com")
    there = _index(tmp_path / "there.db", files=["b"], email="two@x.com")
    backup = tmp_path / "b.db"
    export_index(there, backup)

    merge_backup(here, backup)

    row = here.conn.execute(
        "SELECT status, token_ref FROM accounts WHERE email = 'two@x.com'"
    ).fetchone()
    assert row is not None, "its files would have had no home at all"
    assert row["status"] == "revoked"
    assert row["token_ref"] is None
    here.close()
    there.close()


# -- merging into nothing is the old behaviour -------------------------------


def test_merging_into_an_empty_index_restores_everything(tmp_path):
    """A new machine must be unaffected by all of this."""
    source = _index(tmp_path / "src.db",
                    files=["a", "b", "c"], chunked="big.zip")
    backup = tmp_path / "b.db"
    export_index(source, backup)
    fresh = Database(tmp_path / "fresh.db").open().initialize()

    merge_backup(fresh, backup)

    assert _names(fresh) == ["a", "b", "big.zip", "c"]
    assert fresh.conn.execute(
        "SELECT count(*) FROM chunks"
    ).fetchone()[0] == 3
    fresh.close()
    source.close()


def test_a_local_only_file_is_not_carried_between_machines(tmp_path):
    """No Drive id and no pieces: it was never uploaded, so it belongs to
    the machine that made it and cannot be fetched from anywhere else."""
    here = Database(tmp_path / "here.db").open().initialize()
    there = _index(tmp_path / "there.db", files=[])
    there.conn.execute(
        "INSERT INTO files(name, size_bytes) VALUES('never-uploaded.txt', 5)"
    )
    there.conn.commit()
    backup = tmp_path / "b.db"
    export_index(there, backup)

    merge_backup(here, backup)

    assert _names(here) == []
    here.close()
    there.close()
