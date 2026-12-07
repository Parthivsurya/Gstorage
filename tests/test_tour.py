"""The first-run guided tour.

Two things have to hold for this not to become an annoyance: it must point at
controls that actually exist, and it must stop appearing once it has been
dismissed. Both are easy to break from a distance -- renaming a button in a
panel silently breaks a step, and a wrong flag means a tour on every launch.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication, QTabWidget

import gstore.config as cfg
from gstore.db import Database
from gstore.ui import theme
from gstore.ui.tour import STEPS, TourOverlay


@pytest.fixture(scope="module")
def app():
    existing = QApplication.instance()
    instance = existing or QApplication(sys.argv[:1])
    theme.apply(instance)
    return instance


@pytest.fixture
def home(tmp_path, monkeypatch):
    """An app-data directory of our own, so the real one is never touched."""
    monkeypatch.setattr(cfg, "data_dir", lambda: tmp_path)
    return tmp_path


@pytest.fixture
def window(app, home, monkeypatch):
    """A real MainWindow, with nothing that would reach the network."""
    from gstore.ui import main_window as mw
    from gstore.ui import storage_panel as sp

    monkeypatch.setattr(sp.StoragePanel, "_start_quota_refresh", lambda self: None)
    monkeypatch.setattr(mw.MainWindow, "_start_update_check", lambda self: None)
    monkeypatch.setattr(mw.MainWindow, "_start_install_count", lambda self: None)
    monkeypatch.setattr(mw.MainWindow, "_start_backups", lambda self: None)

    db = Database(Path(tempfile.mkdtemp()) / "tour.db").open().initialize()
    win = mw.MainWindow(db)
    win.show()
    yield win
    win.close()
    db.close()


# -- the flag ----------------------------------------------------------------


def test_a_fresh_install_has_not_seen_the_tour(home):
    assert cfg.tour_seen() is False


def test_the_flag_round_trips(home):
    cfg.set_tour_seen(True)
    assert cfg.tour_seen() is True
    cfg.set_tour_seen(False)
    assert cfg.tour_seen() is False


# -- the steps ---------------------------------------------------------------


def test_every_step_points_at_a_widget_that_exists(window):
    """The guard against renaming a button and silently losing a step.

    A target that raises or returns None degrades to a centred callout, so a
    broken step is invisible at runtime -- which is exactly why it is caught
    here instead.
    """
    missing = []
    for index, step in enumerate(STEPS, 1):
        if step.target is None:
            continue
        try:
            widget = step.target(window)
        except AttributeError as exc:
            missing.append(f"step {index} ({step.title}): {exc}")
            continue
        if widget is None:
            missing.append(f"step {index} ({step.title}): resolved to None")
    assert not missing, "tour steps point at widgets that no longer exist: " + "; ".join(missing)


def test_every_step_names_a_real_tab(window):
    tabs = window.centralWidget().findChild(QTabWidget)
    for step in STEPS:
        if step.tab is not None:
            assert 0 <= step.tab < tabs.count()


def test_every_step_has_something_to_say():
    for step in STEPS:
        assert step.title.strip()
        assert len(step.body.strip()) > 40  # a sentence, not a label


def test_the_tour_does_not_claim_a_recipient_needs_no_gstore():
    """The README carried this false claim for five days. Not here.

    See gstore-public-copy-rules: a share recipient needs Gstore installed,
    just not an account of any kind.
    """
    for step in STEPS:
        text = step.body.lower()
        if "share" in text or "link" in text:
            assert "no gstore," not in text
            assert "without gstore" not in text


# -- running it --------------------------------------------------------------


def test_it_walks_every_step_and_then_ends(window):
    tour = TourOverlay(window)
    ended = []
    tour.finished.connect(lambda completed: ended.append(completed))
    tour.start()

    for expected in range(len(STEPS)):
        assert tour._at == expected
        assert not ended
        tour._advance()

    assert ended == [True]


def test_the_last_step_offers_done_and_no_skip(window):
    tour = TourOverlay(window)
    tour.start()
    for _ in range(len(STEPS) - 1):
        assert tour.next_button.text() == "Next"
        assert tour.skip_button.isVisible()
        tour._advance()
    assert tour.next_button.text() == "Done"
    assert not tour.skip_button.isVisible()


def test_skipping_reports_that_it_was_not_completed(window):
    tour = TourOverlay(window)
    ended = []
    tour.finished.connect(lambda completed: ended.append(completed))
    tour.start()
    tour._advance()
    tour._skip()
    assert ended == [False]


def test_skipping_still_counts_as_seen(window, home):
    """Dismissing it must stop it, or it is an alarm clock.

    The signal is what records the flag, so this covers the wiring in
    MainWindow rather than the overlay alone.
    """
    assert cfg.tour_seen() is False
    window.start_tour()
    window._tour._skip()
    assert cfg.tour_seen() is True


def test_finishing_counts_as_seen(window, home):
    window.start_tour()
    tour = window._tour
    for _ in range(len(STEPS)):
        tour._advance()
    assert cfg.tour_seen() is True


def test_it_does_not_start_itself_once_seen(window, home):
    cfg.set_tour_seen(True)
    window._maybe_start_tour()
    assert window._tour is None


def test_it_does_start_itself_on_a_first_run(window, home):
    assert cfg.tour_seen() is False
    window._maybe_start_tour()
    assert window._tour is not None
    window._tour._skip()


def test_asking_twice_does_not_stack_two_overlays(window, home):
    """Two overlays paint over each other and look like a repaint bug.

    They did, once, in a test harness -- and the symptom was convincing
    enough to send me chasing Qt for an afternoon.
    """
    window.start_tour()
    first = window._tour
    window.start_tour()
    assert window._tour is first


def test_a_hidden_target_degrades_to_a_centred_callout(window):
    """A step whose widget is not on screen must still read."""
    tour = TourOverlay(window)
    tour.start()
    window.file_browser.share_button.hide()
    try:
        tour._at = next(
            i for i, s in enumerate(STEPS)
            if s.target is not None and "Share" in s.body
        )
        tour._relayout()
        assert tour._spot.isNull()
        assert not tour._callout.isNull()
    finally:
        window.file_browser.share_button.show()
