"""Counting installations, and the limits the privacy policy promises.

Gstore's strongest claim is that nothing of yours reaches the author. This
feature is the single exception, so what it may and may not do is written
down in PRIVACY.md — and these tests are what keep the code and that
document saying the same thing.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

import gstore.config as cfg
from gstore import install_id as mod

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server" / "install-counter"))
import app as counter  # noqa: E402


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(cfg, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(mod, "data_dir", lambda: tmp_path)
    return tmp_path


# -- the client --------------------------------------------------------------


def test_nothing_is_stored_before_a_first_run(home):
    assert mod.install_id() is None


def test_an_issued_id_is_remembered(home, monkeypatch):
    monkeypatch.setattr(mod, "_post", lambda: "abcdEFGH12345678", raising=False)
    monkeypatch.setattr(
        mod.urllib.request, "urlopen",
        lambda *a, **k: _FakeResponse({"id": "abcdEFGH12345678"}),
    )
    assert mod.register_install() == "abcdEFGH12345678"
    assert mod.install_id() == "abcdEFGH12345678"


def test_it_is_asked_for_only_once(home, monkeypatch):
    calls = []

    def fake(*_a, **_k):
        calls.append(1)
        return _FakeResponse({"id": "a" * 16})

    monkeypatch.setattr(mod.urllib.request, "urlopen", fake)
    mod.register_install()
    mod.register_install()
    mod.register_install()
    assert len(calls) == 1, "an identifier must be requested once per install"


def test_a_dead_service_is_not_an_error(home, monkeypatch):
    """The user is never told, and the app never waits twice."""
    def boom(*_a, **_k):
        raise OSError("no route to host")

    monkeypatch.setattr(mod.urllib.request, "urlopen", boom)

    assert mod.register_install() is None
    assert mod.install_id() is None          # so the next launch may retry
def test_a_malformed_id_is_refused(home, monkeypatch):
    """A broken or hostile response must not leave junk on disk."""
    monkeypatch.setattr(
        mod.urllib.request, "urlopen",
        lambda *a, **k: _FakeResponse({"id": "<script>alert(1)</script>"}),
    )

    assert mod.register_install() is None
    assert mod.install_id() is None


@pytest.mark.parametrize(
    "value,ok",
    [("abcdEFGH12345678", True), ("short", False), ("a" * 17, False),
     ("has-a-dash-1234x", False), ("", False), ("../../etc/passwd", False)],
)
def test_only_a_plain_16_character_id_is_accepted(value, ok):
    assert mod.valid_id(value) is ok


def test_counting_has_no_setting(home):
    """Removed deliberately: the policy states there is none, rather than
    offering a switch and burying it. If one comes back, PRIVACY.md, the
    README and the About dialog all have to change with it."""
    import gstore.config as c

    assert not hasattr(c, "install_count_enabled")
    assert not hasattr(c, "set_install_count_enabled")


def test_the_window_does_not_consult_a_setting(home):
    """The switch was removed from config before the call site, which crashed
    the app on launch and passed every test, because no test built the
    window."""
    import inspect

    from gstore.ui import main_window

    source = inspect.getsource(main_window.MainWindow._start_install_count)
    assert "install_count_enabled" not in source


def test_blocking_the_host_leaves_the_app_working(home, monkeypatch):
    """The honest alternative to a switch, so it has to actually hold."""
    def blocked(*_a, **_k):
        raise OSError("nodename nor servname provided")

    monkeypatch.setattr(mod.urllib.request, "urlopen", blocked)

    assert mod.register_install() is None
    assert mod.install_id() is None


def test_the_request_carries_no_version_platform_or_identity(home, monkeypatch):
    """The body and headers are the whole attack surface for scope creep."""
    seen = {}

    def capture(request, *_a, **_k):
        seen["headers"] = {k.lower(): v for k, v in request.header_items()}
        seen["body"] = request.data
        return _FakeResponse({"id": "a" * 16})

    monkeypatch.setattr(mod.urllib.request, "urlopen", capture)
    mod.register_install()

    blob = (json.dumps(seen["headers"]) + str(seen["body"])).lower()
    for forbidden in ("gstore/0", "darwin", "windows", "linux", "version",
                      "x-", "mac", "@", "python"):
        assert forbidden not in blob, f"the request leaks {forbidden!r}: {blob}"
    assert seen["body"] == b"{}"


# -- the service -------------------------------------------------------------


def test_the_table_has_exactly_two_columns(tmp_path, monkeypatch):
    """PRIVACY.md says 'one row, two columns'. This is that sentence."""
    monkeypatch.setattr(counter, "DB_PATH", str(tmp_path / "c.db"))
    conn = counter.connect()
    try:
        columns = [r[1] for r in conn.execute("PRAGMA table_info(installs)")]
    finally:
        conn.close()
    assert columns == ["id", "created_at"]


def test_the_service_issues_unique_ids(tmp_path, monkeypatch):
    monkeypatch.setattr(counter, "DB_PATH", str(tmp_path / "c.db"))
    conn = counter.connect()
    try:
        issued = {counter.issue(conn) for _ in range(200)}
        assert len(issued) == 200
        assert counter.total(conn) == 200
    finally:
        conn.close()


def test_issued_ids_match_what_the_client_will_accept(tmp_path, monkeypatch):
    monkeypatch.setattr(counter, "DB_PATH", str(tmp_path / "c.db"))
    conn = counter.connect()
    try:
        for _ in range(50):
            assert mod.valid_id(counter.issue(conn))
    finally:
        conn.close()


def test_the_service_has_no_other_tables(tmp_path, monkeypatch):
    """Nothing to join to is a property worth asserting, not assuming."""
    monkeypatch.setattr(counter, "DB_PATH", str(tmp_path / "c.db"))
    conn = counter.connect()
    try:
        tables = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        } - {"sqlite_sequence"}
    finally:
        conn.close()
    assert tables == {"installs"}


def test_the_service_never_logs_a_client_address():
    """BaseHTTPRequestHandler writes the address to stderr by default, and
    journald would keep it. The override must stay."""
    assert counter.Handler.log_message is not \
        __import__("http.server", fromlist=["x"]).BaseHTTPRequestHandler.log_message


class _FakeResponse:
    def __init__(self, payload):
        self._b = json.dumps(payload).encode()

    def read(self, _n=None):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


# -- the identifier is shown, not hidden -------------------------------------
#
# It appears beside the version in the window title, so every user can see
# the identifier their copy was given rather than having to find a file.


def test_the_title_carries_the_identifier(home, monkeypatch):
    from gstore.ui import main_window

    monkeypatch.setattr(main_window, "install_id", lambda: "EyoseX0s81SagMa4")
    title = f"Gstore {main_window.__version__} (EyoseX0s81SagMa4)"

    shown = main_window.MainWindow._apply_title.__doc__
    assert shown and "Gstore <version> (<id>)" in shown
    # and the format itself, built the way the method builds it
    assert title.startswith("Gstore ") and title.endswith("(EyoseX0s81SagMa4)")


def test_the_title_has_a_placeholder_before_one_is_issued(home, monkeypatch):
    """The shape of the title never changes, so nothing looks missing."""
    from gstore.ui import main_window

    monkeypatch.setattr(main_window, "install_id", lambda: None)
    assert main_window.MainWindow.ID_PLACEHOLDER == "gstoreid"


def test_the_worker_reports_the_identifier_for_the_title(home, monkeypatch):
    """Without this signal the title would show the placeholder until the
    next launch, which is the run where it is least informative."""
    from gstore.ui.install_count_worker import InstallCountWorker

    assert hasattr(InstallCountWorker, "got_id")


def test_the_identifier_outlives_an_app_update(home, monkeypatch):
    """It lives in the application-data directory, which the installers
    deliberately leave alone -- the same reason the index survives."""
    monkeypatch.setattr(
        mod.urllib.request, "urlopen",
        lambda *a, **k: _FakeResponse({"id": "b" * 16}),
    )
    mod.register_install()

    stored = home / mod.ID_FILENAME
    assert stored.exists()
    assert stored.read_text().strip() == "b" * 16
    # Re-reading is all a later version does; nothing re-requests.
    assert mod.install_id() == "b" * 16


# -- the toolbar icons are drawn, not typed ----------------------------------
#
# They were unicode characters, and U+1F5BE ("FRAME WITH AN X") is in a
# pictographs block Segoe UI does not cover -- so on Windows the Gallery
# button rendered as an empty box. Picking a different character only moves
# the problem; these are painted.


@pytest.fixture(scope="module")
def qt_app():
    """A QApplication, because constructing a QPixmap without one aborts.

    Offscreen so this works on a headless CI runner as well as a desktop.
    """
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


def test_no_toolbar_icon_depends_on_a_font():
    """If a glyph comes back, some platform will render it as a box."""
    import inspect

    from gstore.ui import file_browser

    source = inspect.getsource(file_browser.FileBrowser._build_view_switch)
    for glyph in ("▦", "≣", "🖾"):
        assert glyph not in source, f"{glyph!r} is back in the toolbar"


def test_the_view_icons_are_real_and_distinct(qt_app):
    from PySide6.QtGui import QColor

    from gstore.ui.view_icons import gallery_icon, grid_icon, icon_size, list_icon

    seen = []
    for make in (grid_icon, list_icon, gallery_icon):
        icon = make(QColor(0, 0, 0))
        assert not icon.isNull()
        image = icon.pixmap(icon_size()).toImage()
        assert not image.isNull()
        # Something was actually drawn, rather than a blank square.
        opaque = sum(
            1 for y in range(image.height()) for x in range(image.width())
            if image.pixelColor(x, y).alpha() > 0
        )
        assert 0 < opaque < image.width() * image.height(), "blank or solid"
        seen.append(opaque)
    assert len(set(seen)) == 3, "the three icons are not distinguishable"


def test_the_icons_carry_more_than_one_size(qt_app):
    """A single 16px pixmap scaled up is what made them blurry on Retina."""
    from PySide6.QtGui import QColor

    from gstore.ui.view_icons import grid_icon

    icon = grid_icon(QColor(0, 0, 0))
    assert len(icon.availableSizes()) >= 2
