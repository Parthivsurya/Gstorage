"""Tests for replacing the installed app with a verified update.

This is the most destructive thing Gstore does, so the tests run the **real
helper script** against fake installations in a temp directory. The script is
the dangerous artefact — getting it wrong leaves someone with no working app
— so it is executed rather than merely inspected.

The property that matters above all: the installed copy is moved aside, never
deleted, until the replacement is in place. If the move fails, the old one
goes back. Being left on an old version is a disappointment; being left with
nothing is a disaster.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

from gstore.updater import install as install_mod
from gstore.updater.install import (
    InstallError,
    can_install,
    helper_script,
    install_target,
    stage_archive,
)

pytestmark = pytest.mark.skipif(
    sys.platform.startswith("win"),
    reason="the POSIX helper is exercised here; the .bat is generated only",
)


def _run_helper(script: str, tmp_path: Path) -> subprocess.CompletedProcess:
    path = tmp_path / "helper.sh"
    path.write_text(script)
    path.chmod(0o755)
    return subprocess.run(
        ["/bin/sh", str(path)], capture_output=True, text=True, timeout=30
    )


def _fake_app(root: Path, name: str, marker: str) -> Path:
    app = root / name
    (app / "Contents").mkdir(parents=True)
    (app / "Contents" / "version.txt").write_text(marker)
    return app


# -- knowing whether we may install at all -----------------------------------


def test_running_from_source_has_no_install_target():
    """A checkout must never be overwritten by an update."""
    assert install_target() is None
    ok, why = can_install()
    assert ok is False
    assert "from source" in why


def test_a_frozen_mac_app_resolves_to_the_bundle(monkeypatch, tmp_path):
    bundle = tmp_path / "Gstore.app"
    (bundle / "Contents" / "MacOS").mkdir(parents=True)
    monkeypatch.setattr(install_mod.sys, "frozen", True, raising=False)
    monkeypatch.setattr(
        install_mod.sys, "executable", str(bundle / "Contents/MacOS/Gstore")
    )
    monkeypatch.setattr(install_mod.sys, "platform", "darwin")

    assert install_target() == bundle


def test_a_frozen_linux_build_resolves_to_its_directory(monkeypatch, tmp_path):
    folder = tmp_path / "Gstore"
    folder.mkdir()
    monkeypatch.setattr(install_mod.sys, "frozen", True, raising=False)
    monkeypatch.setattr(install_mod.sys, "executable", str(folder / "Gstore"))
    monkeypatch.setattr(install_mod.sys, "platform", "linux")

    assert install_target() == folder


def test_an_unwritable_location_is_refused(monkeypatch, tmp_path):
    """Installing into /Applications may need rights the user has not given."""
    parent = tmp_path / "locked"
    parent.mkdir()
    bundle = parent / "Gstore.app"
    bundle.mkdir()
    monkeypatch.setattr(install_mod, "install_target", lambda: bundle)
    parent.chmod(0o500)
    try:
        ok, why = can_install()
        assert ok is False
        assert "not writable" in why
    finally:
        parent.chmod(0o755)


# -- unpacking what was downloaded -------------------------------------------


def test_a_zip_with_a_wrapping_folder_yields_it(tmp_path, monkeypatch):
    monkeypatch.setattr(install_mod.sys, "platform", "win32")
    archive = tmp_path / "Gstore-windows-x64.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("Gstore/Gstore.exe", "binary")
        zf.writestr("Gstore/_internal/base_library.zip", "libs")

    staged = stage_archive(archive, tmp_path / "work")

    assert staged.name == "Gstore"
    assert (staged / "Gstore.exe").exists()


def test_a_zip_with_no_wrapping_folder_yields_the_root(tmp_path, monkeypatch):
    """The shape Gstore's own Windows zip actually has.

    It is built from `dist/Gstore/*`, so the exe and _internal sit at the top
    with nothing around them.
    """
    monkeypatch.setattr(install_mod.sys, "platform", "win32")
    archive = tmp_path / "Gstore-windows-x64.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("Gstore.exe", "binary")
        zf.writestr("_internal/base_library.zip", "libs")

    staged = stage_archive(archive, tmp_path / "work")

    assert (staged / "Gstore.exe").is_file()
    assert staged.name != "_internal", "PyInstaller's library folder is not the app"


def test_internal_is_never_mistaken_for_the_app(tmp_path, monkeypatch):
    """The bug that overwrote a user's install.

    With no wrapper and no exe found, an earlier version fell back to "any
    directory in there" -- which is _internal, and installing that leaves a
    folder with no application in it at all.
    """
    monkeypatch.setattr(install_mod.sys, "platform", "win32")
    archive = tmp_path / "broken.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("_internal/base_library.zip", "libs")   # no exe anywhere

    with pytest.raises(InstallError, match="did not contain"):
        stage_archive(archive, tmp_path / "work")


def test_a_directory_without_the_executable_is_not_the_app(tmp_path, monkeypatch):
    monkeypatch.setattr(install_mod.sys, "platform", "win32")
    archive = tmp_path / "broken.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("docs/readme.txt", "hello")
        zf.writestr("_internal/x.dll", "lib")

    with pytest.raises(InstallError):
        stage_archive(archive, tmp_path / "work")


def test_a_tarball_yields_the_app_directory(tmp_path, monkeypatch):
    """The Linux tarball does have a wrapper: tar -C dist ... Gstore."""
    monkeypatch.setattr(install_mod.sys, "platform", "linux")
    payload = tmp_path / "Gstore"
    payload.mkdir()
    (payload / "Gstore").write_text("binary")
    archive = tmp_path / "Gstore-linux-x64.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        tf.add(payload, arcname="Gstore")

    staged = stage_archive(archive, tmp_path / "work")

    assert (staged / "Gstore").exists()


def test_an_unrecognised_archive_is_refused(tmp_path):
    archive = tmp_path / "Gstore.rar"
    archive.write_bytes(b"not an archive")

    with pytest.raises(InstallError, match="unrecognised"):
        stage_archive(archive, tmp_path / "work")


def test_a_corrupt_zip_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(install_mod.sys, "platform", "linux")
    archive = tmp_path / "Gstore-windows-x64.zip"
    archive.write_bytes(b"PK\x03\x04 and then rubbish")

    with pytest.raises(InstallError):
        stage_archive(archive, tmp_path / "work")


# -- the swap itself, running the real script --------------------------------


def test_the_swap_replaces_the_app_and_removes_the_backup(tmp_path):
    installed = _fake_app(tmp_path, "Gstore.app", "old")
    staged = _fake_app(tmp_path / "staging", "Gstore.app", "new")
    backup = installed.with_name("Gstore.app.old")

    # PID 1 never exits, so use this process's parent trick: a PID that is
    # already gone makes the wait loop fall straight through.
    dead_pid = 999_999
    result = _run_helper(
        helper_script(dead_pid, staged, installed, backup).replace(
            'open -a "%s"' % installed, "true"
        ),
        tmp_path,
    )

    assert result.returncode == 0, result.stderr
    assert (installed / "Contents" / "version.txt").read_text() == "new"
    assert not backup.exists(), "the backup should be cleaned up on success"


def test_a_failed_swap_puts_the_old_app_back(tmp_path):
    """The disaster case: never leave the user with no application."""
    installed = _fake_app(tmp_path, "Gstore.app", "old")
    missing = tmp_path / "staging" / "Gstore.app"   # never created
    backup = installed.with_name("Gstore.app.old")

    result = _run_helper(
        helper_script(999_999, missing, installed, backup).replace(
            'open -a "%s"' % installed, "true"
        ),
        tmp_path,
    )

    assert result.returncode == 1
    assert installed.exists(), "the installed app was not restored"
    assert (installed / "Contents" / "version.txt").read_text() == "old"


def test_the_helper_waits_for_the_process_to_exit(tmp_path):
    """Swapping while the app still runs is how a bundle gets corrupted."""
    installed = _fake_app(tmp_path, "Gstore.app", "old")
    staged = _fake_app(tmp_path / "staging", "Gstore.app", "new")
    backup = installed.with_name("Gstore.app.old")

    victim = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(2)"])
    script = tmp_path / "helper.sh"
    script.write_text(
        helper_script(victim.pid, staged, installed, backup).replace(
            'open -a "%s"' % installed, "true"
        )
    )
    script.chmod(0o755)
    helper = subprocess.Popen(["/bin/sh", str(script)])

    # While the victim lives, nothing may have moved.
    import time
    time.sleep(0.8)
    assert victim.poll() is None, "the victim exited too early for this test"
    assert (installed / "Contents" / "version.txt").read_text() == "old", (
        "the helper swapped while the app was still running"
    )

    victim.wait(timeout=10)
    helper.wait(timeout=20)
    assert (installed / "Contents" / "version.txt").read_text() == "new"


def test_the_windows_helper_uses_no_parenthesised_blocks(monkeypatch):
    """The bug a real install path hit.

    cmd.exe parses an if-block by scanning for its closing paren without
    fully honouring quotes, so a path like "Gstore-windows-x64 (1)" ends the
    block early -- and `rem` inside a block is a parsing bug of its own. The
    two together silently skipped the rollback. Labels have neither problem.
    """
    monkeypatch.setattr(install_mod.sys, "platform", "win32")
    script = helper_script(
        1, Path("C:/staged"), Path("C:/Downloads/Gstore-windows-x64 (1)"),
        Path("C:/Downloads/Gstore-windows-x64 (1).old"),
    )

    for line in script.splitlines():
        stripped = line.strip()
        assert not stripped.endswith("("), f"parenthesised block: {line!r}"
    assert "goto" in script, "the block-free version needs labels"
    assert ":rollback" in script


def test_the_windows_helper_survives_parentheses_in_the_path(monkeypatch):
    """Every path it writes has to come back out quoted and intact."""
    monkeypatch.setattr(install_mod.sys, "platform", "win32")
    target = Path("C:/Users/hp/Downloads/Gstore-windows-x64 (1)")
    script = helper_script(1, Path("C:/staged"), target, Path(str(target) + ".old"))

    for line in script.splitlines():
        if line.startswith(("move ", "rmdir ", "start ", "if exist", "if not exist")):
            assert line.count('"') % 2 == 0, f"unbalanced quotes: {line!r}"
    assert f'"{target}"' in script


def test_the_windows_helper_checks_the_exe_before_destroying_the_backup(
    monkeypatch
):
    """A move that reports success but lands the app nowhere useful.

    `move` into a path that still exists nests the source inside it rather
    than replacing it, which produced Gstore.exe one directory deeper than
    anything would look for it.
    """
    monkeypatch.setattr(install_mod.sys, "platform", "win32")
    app, old = Path("C:/app"), Path("C:/old")
    script = helper_script(1, Path("C:/staged"), app, old)

    guard = script.index("if not exist")
    destroy = script.index(f'rmdir /s /q "{old}"', guard)
    assert guard < destroy, "the backup is destroyed before the exe is checked"
    assert "goto rollback" in script[guard:destroy + 80]


def test_a_failed_windows_swap_puts_the_old_copy_back_and_starts_it(monkeypatch):
    monkeypatch.setattr(install_mod.sys, "platform", "win32")
    app, old = Path("C:/app"), Path("C:/old")
    script = helper_script(1, Path("C:/staged"), app, old)

    rollback = script.index(":rollback")
    section = script[rollback:]
    assert f'move "{old}" "{app}"' in section, "the old copy is not restored"
    assert "start" in section, "the user is left with nothing running"


def test_nothing_is_touched_when_the_first_move_fails(monkeypatch):
    """If the installed copy cannot even be moved aside, stop there."""
    monkeypatch.setattr(install_mod.sys, "platform", "win32")
    app, old = Path("C:/app"), Path("C:/old")
    script = helper_script(1, Path("C:/staged"), app, old)

    assert ":fail_nomove" in script
    first_move = script.index(f'move "{app}" "{old}"')
    assert "goto fail_nomove" in script[first_move:first_move + 200]


def test_no_script_destroys_the_backup_before_replacing(monkeypatch):
    """Stated once for both platforms: the old copy outlives the swap."""
    for platform in ("darwin", "linux"):
        monkeypatch.setattr(install_mod.sys, "platform", platform)
        script = helper_script(1, Path("/new"), Path("/app"), Path("/old"))
        swap = script.index('mv "/new" "/app"')
        destroy = script.index('rm -rf "/old"')
        assert swap < destroy, f"{platform}: deletes before replacing"
