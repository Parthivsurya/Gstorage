"""Sharing a whole folder, and rebuilding it on the far side.

The tree lives entirely in the entries' paths, so the interesting cases are
about paths rather than transfers: arbitrary nesting costs nothing, and a
hostile path costs everything. A manifest arrives from someone else over the
network and its paths become real filesystem paths on the recipient's
machine, which is the sink a zip-slip attack aims at. Those tests are the
reason this file exists.
"""

from __future__ import annotations

import hashlib

import pytest

from gstore.db.database import Database
from gstore.index import IndexStore
from gstore.index.shares import FolderShares
from gstore.share import fetch as fetch_mod
from gstore.share.fetch import ShareUnavailable, download_shared_folder
from gstore.share.manifest import (
    FOLDER_FORMAT_VERSION,
    Entry,
    FolderManifest,
    InvalidManifest,
    Manifest,
    Part,
    check_entry_path,
    new_key,
    unseal_any,
)


@pytest.fixture
def index(tmp_path):
    db = Database(tmp_path / "idx.db").open().initialize()
    db.conn.execute(
        "INSERT INTO accounts(email, token_ref, status) "
        "VALUES('a@b.c','ref','active')"
    )
    db.conn.commit()
    yield IndexStore(db), db
    db.close()


def _entry(path: str, body: bytes, pieces: int = 1) -> Entry:
    step = max(1, len(body) // pieces)
    parts, offset = [], 0
    while offset < len(body):
        piece = body[offset:offset + step]
        parts.append(
            Part(
                drive_file_id=f"{path}:{offset}",
                md5=hashlib.md5(piece).hexdigest(),
                size_bytes=len(piece),
            )
        )
        offset += len(piece)
    return Entry(
        path=path,
        size_bytes=len(body),
        md5=hashlib.md5(body).hexdigest(),
        parts=tuple(parts),
    )


# -- the tree --------------------------------------------------------------


def test_walking_a_folder_gives_paths_below_it(index):
    store, db = index
    account = db.conn.execute("SELECT id FROM accounts").fetchone()["id"]
    root = store.get_or_create_folder("Project", None)
    src = store.get_or_create_folder("src", root)
    deep = store.get_or_create_folder("util", src)
    for name, parent in (
        ("README.md", root), ("main.py", src), ("io.py", deep)
    ):
        store.create_file(name, parent, 10, account, f"drive-{name}")

    walked = dict(store.walk_folder(root))

    # The folder's own name is absent: the recipient names the top level.
    assert set(walked) == {"README.md", "src/main.py", "src/util/io.py"}


def test_nesting_is_not_limited_by_the_format(index):
    store, db = index
    account = db.conn.execute("SELECT id FROM accounts").fetchone()["id"]
    root = store.get_or_create_folder("deep", None)
    parent = root
    for level in range(12):
        parent = store.get_or_create_folder(f"L{level}", parent)
    store.create_file("bottom.txt", parent, 10, account, "drive-bottom")

    [(path, _entry)] = store.walk_folder(root)

    assert path == "/".join(f"L{n}" for n in range(12)) + "/bottom.txt"


def test_an_empty_folder_walks_to_nothing(index):
    store, _db = index
    assert store.walk_folder(store.get_or_create_folder("Empty", None)) == []


def test_a_missing_folder_walks_to_nothing(index):
    store, _db = index
    assert store.walk_folder(9999) == []


# -- the format ------------------------------------------------------------


def test_a_folder_manifest_round_trips():
    manifest = FolderManifest(
        name="Project",
        entries=(_entry("a.txt", b"one"), _entry("src/b.bin", b"two" * 50, 3)),
    )
    key = new_key()

    back = unseal_any(manifest.seal(key), key)

    assert isinstance(back, FolderManifest)
    assert back.name == "Project"
    assert [e.path for e in back.entries] == ["a.txt", "src/b.bin"]
    assert back.file_count == 2
    assert back.size_bytes == 3 + 150


def test_a_single_file_share_still_writes_the_old_format():
    """Recipients on older builds must keep working for file links."""
    manifest = Manifest(
        name="one.bin", size_bytes=3, md5="x",
        parts=(Part("id", "m", 3),),
    )
    key = new_key()

    back = unseal_any(manifest.seal(key), key)

    assert isinstance(back, Manifest)


def test_the_link_does_not_say_which_kind_it_is():
    """One link shape for both, so a recipient needs no instructions."""
    key = new_key()
    folder = FolderManifest(name="F", entries=(_entry("a", b"x"),)).seal(key)
    single = Manifest(
        name="a", size_bytes=1, md5=None, parts=(Part("i", "m", 1),)
    ).seal(key)

    assert isinstance(unseal_any(folder, key), FolderManifest)
    assert isinstance(unseal_any(single, key), Manifest)


def test_an_old_reader_refuses_a_folder_manifest():
    """Rather than half-rebuilding a tree it cannot represent."""
    key = new_key()
    sealed = FolderManifest(name="F", entries=(_entry("a", b"x"),)).seal(key)

    with pytest.raises(InvalidManifest, match="Update Gstore"):
        Manifest.unseal(sealed, key)


def test_a_duplicate_path_is_refused():
    """On macOS and Windows these collide, silently losing a file."""
    manifest = FolderManifest(
        name="F", entries=(_entry("a.txt", b"one"), _entry("A.TXT", b"two"))
    )
    key = new_key()

    with pytest.raises(InvalidManifest, match="more than once"):
        unseal_any(manifest.seal(key), key)


def test_a_manifest_with_no_entries_is_refused():
    key = new_key()
    sealed = FolderManifest(name="F", entries=()).seal(key)

    with pytest.raises(InvalidManifest, match="no files"):
        unseal_any(sealed, key)


def test_a_size_that_disagrees_with_its_pieces_is_refused():
    bad = Entry("a.txt", 999, None, (Part("i", "m", 3),))
    key = new_key()
    sealed = FolderManifest(name="F", entries=(bad,)).seal(key)

    with pytest.raises(InvalidManifest, match="total 3 bytes"):
        unseal_any(sealed, key)


# -- hostile paths ---------------------------------------------------------
#
# The whole manifest is refused, not the one entry: a sender who put
# traversal in one path has forfeited the benefit of the doubt on the rest.


@pytest.mark.parametrize(
    "path",
    [
        "../etc/passwd",
        "../../../../.ssh/authorized_keys",
        "a/../../b",
        "/etc/passwd",
        "/",
        "C:/Windows/System32/x.dll",
        "a\\b",                      # a separator on Windows only
        "\\\\server\\share\\x",
        "",
        "./x",
        "a//b",
        "a/",
        "a/./b",
        "CON",
        "con.txt",
        "NUL/x",
        "COM1.log",
        "LPT9",
        "trailing. /x",
        "trailing /x",
        "a<b",
        "a>b",
        'a"b',
        "a|b",
        "a?b",
        "a*b",
        "a:b",
        "a\x00b",
        "a\nb",
    ],
)
def test_a_hostile_path_is_refused(path):
    with pytest.raises(InvalidManifest):
        check_entry_path(path)


@pytest.mark.parametrize(
    "path",
    [
        "a.txt",
        "src/main.py",
        "a/b/c/d/e/f.bin",
        "My Folder/report (final).pdf",
        "ünïcödé/файл.txt",
        "dot.in.name.tar.gz",
        "console.log",               # not CON
        "nullable.py",               # not NUL
    ],
)
def test_an_ordinary_path_is_accepted(path):
    assert check_entry_path(path) == path


def test_a_traversal_path_sinks_the_whole_manifest():
    key = new_key()
    sealed = FolderManifest(
        name="F",
        entries=(_entry("fine.txt", b"ok"), _entry("../escape.txt", b"bad")),
    ).seal(key)

    with pytest.raises(InvalidManifest):
        unseal_any(sealed, key)


def test_a_symlink_in_the_way_cannot_redirect_a_write(tmp_path):
    """The parse-time check reads the string; this one asks the filesystem."""
    inside, outside = tmp_path / "in", tmp_path / "out"
    inside.mkdir()
    outside.mkdir()
    (inside / "link").symlink_to(outside)

    with pytest.raises(ShareUnavailable, match="outside the chosen folder"):
        fetch_mod._safe_destination(inside, "link/payload.txt")


# -- rebuilding ------------------------------------------------------------


def _serve(monkeypatch, bodies: dict[str, bytes]) -> None:
    """Answer piece fetches from a dict instead of the network."""
    def fake_fetch_part(part, fd, offset, should_stop):
        from gstore.drive.positional_io import pwrite
        data = bodies[part.drive_file_id]
        pwrite(fd, data, offset)
        return len(data)

    monkeypatch.setattr(fetch_mod, "_fetch_part", fake_fetch_part)


def test_a_folder_is_rebuilt_with_its_tree(tmp_path, monkeypatch):
    files = {
        "README.md": b"# hello\n",
        "src/main.py": b"print('hi')\n",
        "src/util/io.py": b"x = 1\n",
        "docs/deep/deeper/note.txt": b"buried\n",
    }
    entries = tuple(_entry(p, b) for p, b in files.items())
    bodies = {
        part.drive_file_id: body
        for path, body in files.items()
        for part in _entry(path, body).parts
    }
    _serve(monkeypatch, bodies)

    root = download_shared_folder(
        FolderManifest(name="Project", entries=entries), tmp_path
    )

    assert root == tmp_path / "Project"
    for path, body in files.items():
        assert (root / path).read_bytes() == body


def test_a_split_file_inside_a_folder_is_reassembled(tmp_path, monkeypatch):
    body = bytes(range(256)) * 40
    entry = _entry("big.bin", body, pieces=4)
    assert len(entry.parts) >= 4
    _serve(monkeypatch, {
        p.drive_file_id: body[o:o + p.size_bytes]
        for p, o in zip(
            entry.parts,
            [sum(q.size_bytes for q in entry.parts[:i])
             for i in range(len(entry.parts))],
        )
    })

    root = download_shared_folder(
        FolderManifest(name="F", entries=(entry,)), tmp_path
    )

    assert (root / "big.bin").read_bytes() == body


def test_a_corrupt_piece_leaves_no_file_behind(tmp_path, monkeypatch):
    """Nothing unverified may be left under the real name or beside it."""
    entry = _entry("a.txt", b"the real bytes")
    _serve(monkeypatch, {entry.parts[0].drive_file_id: b"wrong bytes!!"})

    with pytest.raises(fetch_mod.PieceCorrupt):
        download_shared_folder(
            FolderManifest(name="F", entries=(entry,)), tmp_path
        )

    assert list((tmp_path / "F").rglob("*.gstore-part")) == []
    assert not (tmp_path / "F" / "a.txt").exists()


def test_progress_counts_bytes_across_every_file(tmp_path, monkeypatch):
    files = {f"f{n}.bin": bytes([n]) * 100 for n in range(5)}
    entries = tuple(_entry(p, b) for p, b in files.items())
    _serve(monkeypatch, {
        part.drive_file_id: body
        for path, body in files.items()
        for part in _entry(path, body).parts
    })
    seen: list[tuple[int, int]] = []

    download_shared_folder(
        FolderManifest(name="F", entries=entries), tmp_path,
        on_progress=lambda done, total: seen.append((done, total)),
    )

    assert seen[-1] == (500, 500)
    assert all(total == 500 for _done, total in seen)


def test_completed_files_are_reported_as_they_land(tmp_path, monkeypatch):
    files = {f"f{n}.bin": b"x" * 10 for n in range(3)}
    entries = tuple(_entry(p, b) for p, b in files.items())
    _serve(monkeypatch, {
        part.drive_file_id: body
        for path, body in files.items()
        for part in _entry(path, body).parts
    })
    seen: list[tuple[str, int, int]] = []

    download_shared_folder(
        FolderManifest(name="F", entries=entries), tmp_path,
        on_file=lambda path, n, total: seen.append((path, n, total)),
    )

    assert [n for _p, n, _t in seen] == [1, 2, 3]
    assert all(total == 3 for _p, _n, total in seen)


def test_a_folder_larger_than_one_batch_still_lands(tmp_path, monkeypatch):
    """Files are taken in batches to bound open descriptors."""
    count = fetch_mod.FOLDER_BATCH * 2 + 7
    files = {f"f{n:04d}.bin": f"{n}".encode() for n in range(count)}
    entries = tuple(_entry(p, b) for p, b in files.items())
    _serve(monkeypatch, {
        part.drive_file_id: body
        for path, body in files.items()
        for part in _entry(path, body).parts
    })

    root = download_shared_folder(
        FolderManifest(name="Many", entries=entries), tmp_path
    )

    assert len(list(root.glob("*.bin"))) == count
    for path, body in files.items():
        assert (root / path).read_bytes() == body


def test_the_recipient_chooses_where_it_goes(tmp_path, monkeypatch):
    entry = _entry("a.txt", b"x")
    _serve(monkeypatch, {entry.parts[0].drive_file_id: b"x"})
    chosen = tmp_path / "Downloads" / "nested"
    chosen.mkdir(parents=True)

    root = download_shared_folder(
        FolderManifest(name="Shared", entries=(entry,)), chosen
    )

    assert root == chosen / "Shared"


@pytest.mark.parametrize(
    "name", ["../../etc", "/etc", "..", ".", "  ", "", "C:\\Windows", "a/b"]
)
def test_a_hostile_folder_name_cannot_escape_the_chosen_directory(
    tmp_path, monkeypatch, name
):
    """One segment, never joined -- so cleaned rather than refused.

    Traversal needs a real separator and a bare ".." segment. Neither can
    survive, so what matters is only that the result is a direct child of
    where the recipient pointed -- not that the name looks tidy.
    """
    entry = _entry("a.txt", b"x")
    _serve(monkeypatch, {entry.parts[0].drive_file_id: b"x"})

    root = download_shared_folder(
        FolderManifest(name=name, entries=(entry,)), tmp_path
    )

    assert root.parent == tmp_path
    assert root.name not in ("", ".", "..")
    assert "/" not in root.name and "\\" not in root.name
    assert (root / "a.txt").read_bytes() == b"x"


# -- the record ------------------------------------------------------------


def test_a_folder_share_is_remembered_and_replaced(index):
    store, db = index
    folder_id = store.get_or_create_folder("P", None)
    shares = FolderShares(db)

    shares.record(
        folder_id, manifest_file_id="m1", manifest_account_id=1,
        link="L1", part_count=9, file_count=3,
    )
    shares.record(
        folder_id, manifest_file_id="m2", manifest_account_id=1,
        link="L2", part_count=10, file_count=4,
    )

    row = shares.get(folder_id)
    assert (row.link, row.file_count) == ("L2", 4)
    assert shares.shared_folder_ids() == {folder_id}


def test_forgetting_a_folder_forgets_its_share(index):
    store, db = index
    folder_id = store.get_or_create_folder("P", None)
    shares = FolderShares(db)
    shares.record(
        folder_id, manifest_file_id="m", manifest_account_id=None,
        link="L", part_count=1, file_count=1,
    )

    db.conn.execute("DELETE FROM folders WHERE id = ?", (folder_id,))
    db.conn.commit()

    assert shares.get(folder_id) is None


def test_the_folder_format_version_is_not_the_file_one():
    assert FOLDER_FORMAT_VERSION != 1


# -- never landing on top of what the recipient already has -----------------
#
# A folder download has no save dialog to ask about a collision: the recipient
# picks a directory, and the folder's name comes from the sender. Overwriting
# was the behaviour, and it silently replaced a file of the recipient's with a
# stranger's copy of the same name. These pin the fix.


def test_a_download_never_overwrites_the_recipients_files(tmp_path, monkeypatch):
    mine = tmp_path / "Project" / "src"
    mine.mkdir(parents=True)
    (mine / "main.py").write_bytes(b"MY OWN WORK")
    entry = _entry("src/main.py", b"the sender's version")
    _serve(monkeypatch, {entry.parts[0].drive_file_id: b"the sender's version"})

    root = download_shared_folder(
        FolderManifest(name="Project", entries=(entry,)), tmp_path
    )

    assert (mine / "main.py").read_bytes() == b"MY OWN WORK"
    assert root != tmp_path / "Project"
    assert (root / "src" / "main.py").read_bytes() == b"the sender's version"


def test_repeated_downloads_each_get_their_own_folder(tmp_path, monkeypatch):
    entry = _entry("a.txt", b"x")
    _serve(monkeypatch, {entry.parts[0].drive_file_id: b"x"})
    manifest = FolderManifest(name="Shared", entries=(entry,))

    landed = [
        download_shared_folder(manifest, tmp_path).name for _ in range(3)
    ]

    assert len(set(landed)) == 3, landed
    assert landed[0] == "Shared"


def test_an_existing_file_of_the_same_name_is_not_in_the_way(
    tmp_path, monkeypatch
):
    """A *file* called Project, not a folder: still must not be clobbered."""
    (tmp_path / "Project").write_bytes(b"a file, not a folder")
    entry = _entry("a.txt", b"x")
    _serve(monkeypatch, {entry.parts[0].drive_file_id: b"x"})

    root = download_shared_folder(
        FolderManifest(name="Project", entries=(entry,)), tmp_path
    )

    assert (tmp_path / "Project").read_bytes() == b"a file, not a folder"
    assert root.is_dir() and root != tmp_path / "Project"


def test_a_stray_part_file_of_the_recipients_survives(tmp_path, monkeypatch):
    """The part files cleanup deletes are only ever ones it just made."""
    theirs = tmp_path / "Shared"
    theirs.mkdir()
    (theirs / "a.txt.gstore-part").write_bytes(b"theirs, oddly named")
    entry = _entry("a.txt", b"x")
    _serve(monkeypatch, {entry.parts[0].drive_file_id: b"x"})

    download_shared_folder(
        FolderManifest(name="Shared", entries=(entry,)), tmp_path
    )

    assert (theirs / "a.txt.gstore-part").read_bytes() == b"theirs, oddly named"


# -- the share manifest is not one of the user's files ----------------------


def test_a_share_manifest_is_not_recovered_into_the_index():
    """It is app-created, so it comes back in the listing and has no row.

    Without protection a repair would add it to the Files list as a row
    called gstore-share.bin -- and folder sharing writes one per folder.
    """
    from gstore.share.publish import MANIFEST_NAME
    from gstore.ui.reconcile_worker import classify_part

    # Protected ids are skipped before classification, so a manifest never
    # reaches either the delete branch or the recover branch.
    assert classify_part(MANIFEST_NAME, "mid", {"mid"}, set()) == "keep"
    # And it is never mistaken for a part-file in the first place.
    assert classify_part(MANIFEST_NAME, "mid", set(), set()) == "keep"


# -- removing an account must not orphan a withdrawable share ---------------


def test_an_account_holding_only_a_folder_manifest_keeps_its_row(index):
    """Otherwise Stop sharing can never delete the manifest."""
    from gstore.auth.accounts import AccountStore

    store, db = index
    account_id = db.conn.execute("SELECT id FROM accounts").fetchone()["id"]
    folder_id = store.get_or_create_folder("P", None)
    FolderShares(db).record(
        folder_id, manifest_file_id="m", manifest_account_id=account_id,
        link="L", part_count=1, file_count=1,
    )

    AccountStore(db).remove_account(account_id)

    row = db.conn.execute(
        "SELECT status FROM accounts WHERE id = ?", (account_id,)
    ).fetchone()
    assert row is not None, "the row was deleted; the manifest is now orphaned"
    assert row["status"] == "revoked"
    assert FolderShares(db).get(folder_id).manifest_account_id == account_id
