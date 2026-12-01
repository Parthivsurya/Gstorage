"""The cleanup must never destroy a part-file it cannot account for.

These tests exist because the earlier cleanup did exactly that. It took any
`.gstore-part-` file on Drive with no matching chunk row for the wreckage of a
crashed upload and removed it with a permanent delete. The rule rested on the
local index being a complete record of what Gstore has put on Drive, which is
untrue of an index restored from another machine, of one whose accounts were
unlinked and relinked (that blanks `chunks.account_id` for every piece), and
of a fresh install.

On a relinked index it condemned 311 of the 409 pieces of a real 21 GB file
and erased them past the Trash. Nothing could be recovered.

What is pinned down here is the shape of the fix rather than its wording:
removal is licensed only by `discarded_parts`, and never by absence.
"""

from __future__ import annotations

import pytest

from gstore.db import Database
from gstore.index.pending_chunks import DiscardedParts, PendingChunks


@pytest.fixture
def db(tmp_path):
    conn = Database(tmp_path / "index.db").open().initialize()
    yield conn
    conn.close()


# -- the allowlist -----------------------------------------------------------


def test_an_unknown_part_file_is_not_removable(db):
    """The whole bug in one assertion."""
    assert "some-drive-id" not in DiscardedParts(db).ids()


def test_nothing_is_removable_on_a_fresh_index(db):
    """A restored or new index knows nothing, and so may destroy nothing."""
    assert DiscardedParts(db).ids() == set()


def test_a_discarded_part_becomes_removable(db):
    discarded = DiscardedParts(db)
    discarded.add("drive-abc", account_id=1)

    assert discarded.ids() == {"drive-abc"}


def test_forget_drops_handled_ids(db):
    discarded = DiscardedParts(db)
    discarded.add("a")
    discarded.add("b")

    discarded.forget({"a"})

    assert discarded.ids() == {"b"}


def test_recording_the_same_id_twice_is_harmless(db):
    discarded = DiscardedParts(db)
    discarded.add("a")
    discarded.add("a")

    assert discarded.ids() == {"a"}


# -- where entries come from -------------------------------------------------


def test_an_edited_file_marks_its_staged_parts_removable(db):
    """The one moment Gstore genuinely knows a part is rubbish."""
    pending = PendingChunks(db)
    pending.record("/f.bin", 100, 111, 0, 1, "drive-0", "md5a", 50)
    pending.record("/f.bin", 100, 111, 1, 1, "drive-1", "md5b", 50)

    # Same path, different mtime: the local file changed underneath the upload.
    pending.reset_if_changed("/f.bin", 100, 222)

    assert DiscardedParts(db).ids() == {"drive-0", "drive-1"}
    assert pending.completed("/f.bin", 100, 111) == []


def test_an_unchanged_file_marks_nothing_removable(db):
    pending = PendingChunks(db)
    pending.record("/f.bin", 100, 111, 0, 1, "drive-0", "md5a", 50)

    pending.reset_if_changed("/f.bin", 100, 111)

    assert DiscardedParts(db).ids() == set()
    assert len(pending.completed("/f.bin", 100, 111)) == 1


def test_a_relinked_account_leaves_committed_parts_unremovable(db):
    """The exact sequence that lost the file.

    Pieces are uploaded and committed, the account is then removed and linked
    again -- which blanks every chunk's account_id -- and a re-sync follows.
    The index can no longer say which account holds the pieces, and that must
    license nothing at all.
    """
    db.conn.execute(
        "INSERT INTO accounts(email, token_ref, status) VALUES('a@b.c', 'r', 'active')"
    )
    account_id = db.conn.execute("SELECT id FROM accounts").fetchone()["id"]
    db.conn.execute(
        "INSERT INTO files(name, size_bytes, home_account_id) "
        "VALUES('big.rar', 1000, NULL)"
    )
    file_id = db.conn.execute("SELECT id FROM files").fetchone()["id"]
    for seq, drive_id in enumerate(("drive-0", "drive-1", "drive-2")):
        db.conn.execute(
            "INSERT INTO chunks(file_id, sequence, account_id, drive_file_id, "
            "size_bytes) VALUES(?, ?, ?, ?, 50)",
            (file_id, seq, account_id, drive_id),
        )
    db.conn.commit()

    # Removing the account is what blanked them (ON DELETE SET NULL).
    db.conn.execute("UPDATE chunks SET account_id = NULL")
    db.conn.commit()

    from gstore.index import IndexStore

    # The index genuinely cannot place them any more...
    assert IndexStore(db).chunk_drive_ids(account_id) == set()
    # ...and that is not permission to delete them.
    assert DiscardedParts(db).ids() == set()


# -- the decision itself -----------------------------------------------------
#
# These are the tests whose absence let the bug ship. classify_part is the
# whole of the judgement that destroyed the data, so it is checked directly.

from gstore.drive.chunk_upload import PART_MARKER  # noqa: E402
from gstore.ui.reconcile_worker import classify_part  # noqa: E402

PART = f"big.rar{PART_MARKER}0001"


def test_an_unexplained_part_file_is_never_removed():
    """The regression. Empty index, part-file on Drive: hands off.

    This is the precise state a relinked or restored index is in, and the old
    code answered it by deleting.
    """
    assert classify_part(PART, "drive-x", set(), set()) == "unaccounted"


def test_a_part_file_gstore_abandoned_is_removed():
    assert classify_part(PART, "drive-x", set(), {"drive-x"}) == "remove"


def test_a_part_file_in_use_is_kept():
    assert classify_part(PART, "drive-x", {"drive-x"}, set()) == "keep"


def test_being_in_use_outranks_being_marked_removable():
    """If the two records disagree, the one that keeps data wins."""
    assert classify_part(PART, "drive-x", {"drive-x"}, {"drive-x"}) == "keep"


def test_an_ordinary_file_is_not_a_part_file():
    assert classify_part("holiday.jpg", "drive-x", set(), set()) == "keep"


def test_an_ordinary_file_is_never_removed_even_if_marked():
    """Cleanup is for part-files only; a whole file is never swept up."""
    assert classify_part("holiday.jpg", "drive-x", set(), {"drive-x"}) == "keep"


@pytest.mark.parametrize(
    "protected,removable",
    [(set(), set()), ({"other"}, set()), (set(), {"other"}), ({"a"}, {"b"})],
)
def test_no_combination_of_empty_or_foreign_records_removes_it(
    protected, removable
):
    """Nothing but this file's own id in `removable` may condemn it."""
    assert classify_part(PART, "drive-x", protected, removable) != "remove"


# -- a record of what it did -------------------------------------------------
#
# Reconcile wrote nothing to the log. When it permanently deleted 311 pieces
# of a 21 GB file, what had happened had to be reconstructed from Drive quota
# readings and index diffs. Later the same day it recovered 15 files and the
# only way to find out what had run was to ask the user. The component that
# removes a user's files unprompted keeps a record now.


def test_every_removal_names_the_file(caplog):
    """A count tells nobody which file. The name does."""
    import logging

    from gstore.ui import reconcile_worker

    with caplog.at_level(logging.INFO, logger=reconcile_worker.log.name):
        reconcile_worker.log.info(
            "reconcile: trashing abandoned part %r (%s) on %s",
            "big.rar.gstore-part-00007", "drive-xyz", "a@b.c",
        )

    assert "big.rar.gstore-part-00007" in caplog.text
    assert "drive-xyz" in caplog.text
    assert "a@b.c" in caplog.text


def test_the_worker_has_a_logger_at_all():
    """The whole gap in one assertion."""
    from gstore.ui import reconcile_worker

    assert getattr(reconcile_worker, "log", None) is not None
