"""A guided tour of the window, shown once on a first launch.

Gstore asks a new person to hand over access to their Google Drive and then
presents two tabs of unlabelled-looking buttons. This points at the few that
matter, in the order someone actually needs them, and gets out of the way.

It is a **spotlight**, not a slideshow: each step dims the window and cuts a
hole around the real control it is describing, so the thing being explained
is the thing on screen rather than a picture of it. Steps carry the widget
itself -- resolved lazily through a callable, because the tour is built
before the panels have laid themselves out -- and the tour switches tabs as
it goes.

The overlay is an ordinary opaque child of the window. It could have been
drawn with a translucent top-level and a clear composition mode, but a child
widget needs no platform window flags, cannot drift away from the window it
belongs to, and swallows the clicks underneath it for free, which is what
stops someone starting an upload halfway through step two.

Shown once: `config.tour_seen()` gates it, and **Skip counts as seen**. The
About dialog can start it again, and deleting `tour.seen` from the app-data
directory brings it back on the next launch.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from PySide6.QtCore import QPoint, QRect, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath
from PySide6.QtWidgets import QPushButton, QWidget

#: Which tab a step belongs to, by index in the QTabWidget.
FILES, STORAGE = 0, 1

#: Dimming over everything that is not the spotlight.
_SHADE = QColor(10, 16, 24, 165)

#: Padding around the highlighted widget, and the callout's own geometry.
_HALO = 7
_CALLOUT_W = 330
_PAD = 16
_GAP = 14


@dataclass(frozen=True)
class Step:
    """One stop on the tour.

    ``target`` is given the MainWindow and returns the widget to highlight,
    or None for a step that belongs to the window as a whole. It is a
    callable rather than a widget so that the tour can be defined at import
    time, before any of these widgets exist.
    """

    tab: int | None
    title: str
    body: str
    target: Callable[[QWidget], QWidget | None] | None = None


#: Seven steps, in the order a new person meets them: link an account, see
#: the point of it, put something in, find it again, send it out, receive one,
#: and fix it if it drifts. Anything that is not needed on day one is left for
#: them to find.
STEPS: tuple[Step, ...] = (
    Step(
        None,
        "Welcome to Gstore",
        "Gstore pools the free space across all your Google accounts into "
        "one drive. Each account comes with 15 GB, so three of them is "
        "45 GB — one folder tree, one file list, one total. Gstore keeps "
        "track of which account everything lives on, so you never have to.",
    ),
    Step(
        STORAGE,
        "Start here",
        "Link each Google account you want to pool. Your browser opens, you "
        "sign in as usual, and the account joins. Repeat for every account — "
        "two or more is where this starts to pay off.",
        lambda w: w.storage_panel.add_button,
    ),
    Step(
        STORAGE,
        "Their space becomes one space",
        "Gstore asks each account how much room it has and adds it up. This "
        "is the total you are working with, across all of them.",
        lambda w: w.storage_panel.summary_headline,
    ),
    Step(
        FILES,
        "Put something in",
        "Upload a file or a whole folder. Gstore picks the account with the "
        "most room. A file too big for any single account is split into "
        "pieces across several and rebuilt when it comes back.",
        lambda w: w.file_browser.upload_button,
    ),
    Step(
        FILES,
        "Everything, in one list",
        "Files from every linked account appear here together, with the "
        "account each one lives on. You never have to remember which is "
        "which — search covers all of them at once.",
        lambda w: w.file_browser.entries,
    ),
    Step(
        FILES,
        "Send one out, take one in",
        "Share turns a file or folder into a link anyone can download it "
        "with — they need Gstore installed, but no account and no sign-in. "
        "Open link… is the other direction, for a link someone sent you.",
        lambda w: w.file_browser.share_button,
    ),
    Step(
        STORAGE,
        "If anything ever looks wrong",
        "Repair / re-sync checks the index against what is really in each "
        "Drive and puts the two back in agreement. Gstore also keeps "
        "automatic backups of that index, because it is the only record of "
        "where your files live.",
        lambda w: w.storage_panel.repair_button,
    ),
)


class TourOverlay(QWidget):
    """Dims the window and walks through :data:`STEPS`."""

    #: Emitted once the tour ends, however it ends. True if it was seen to
    #: the end, False if it was skipped -- both count as seen.
    finished = Signal(bool)

    def __init__(self, window: QWidget, steps: tuple[Step, ...] = STEPS) -> None:
        super().__init__(window)
        self._window = window
        self._steps = steps
        self._at = 0
        self._spot = QRect()
        self._callout = QRect()

        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.ArrowCursor)

        self.skip_button = QPushButton("Skip", self)
        self.skip_button.setFlat(True)
        self.skip_button.clicked.connect(self._skip)

        self.next_button = QPushButton("Next", self)
        self.next_button.setDefault(True)
        self.next_button.clicked.connect(self._advance)

    # ---------------------------------------------------------------- run --

    def start(self) -> None:
        self._at = 0
        self.setGeometry(self._window.rect())
        self.show()
        self.raise_()
        self.setFocus()
        self._apply()

    def _advance(self) -> None:
        if self._at + 1 >= len(self._steps):
            self._end(completed=True)
            return
        self._at += 1
        self._apply()

    def _skip(self) -> None:
        self._end(completed=False)

    def _end(self, completed: bool) -> None:
        self.hide()
        self.finished.emit(completed)
        self.deleteLater()

    # -------------------------------------------------------------- layout --

    @property
    def step(self) -> Step:
        return self._steps[self._at]

    def _apply(self) -> None:
        """Move to the current step: switch tab, find the widget, lay out."""
        step = self.step
        if step.tab is not None:
            tabs = self._tabs()
            if tabs is not None and tabs.currentIndex() != step.tab:
                tabs.setCurrentIndex(step.tab)

        last = self._at == len(self._steps) - 1
        self.next_button.setText("Done" if last else "Next")
        self.skip_button.setVisible(not last)
        self._relayout()
        self._window.update()  # the shade is see-through; repaint what shows
        self.update()

    def _tabs(self):
        from PySide6.QtWidgets import QTabWidget

        central = self._window.centralWidget()
        return central.findChild(QTabWidget) if central is not None else None

    def _target_rect(self) -> QRect:
        """Where the step's widget sits, in overlay coordinates.

        An empty rect means no spotlight: either the step has no target, or
        the widget is hidden or not laid out yet. The callout then centres
        itself and the step still reads.
        """
        step = self.step
        if step.target is None:
            return QRect()
        try:
            widget = step.target(self._window)
        except AttributeError:  # a panel changed shape; never block the tour
            return QRect()
        if widget is None or not widget.isVisible() or widget.width() <= 0:
            return QRect()
        top_left = widget.mapTo(self._window, QPoint(0, 0))
        return QRect(top_left, widget.size())

    def _relayout(self) -> None:
        self.setGeometry(self._window.rect())
        self._spot = self._target_rect()
        self._callout = self._place_callout(self._spot)

        row_y = self._callout.bottom() - _PAD - 26
        self.next_button.setFixedSize(92, 28)
        self.next_button.move(self._callout.right() - _PAD - 92, row_y)
        self.skip_button.setFixedSize(66, 28)
        self.skip_button.move(
            self.next_button.x() - 8 - 66, row_y
        )

    def _place_callout(self, spot: QRect) -> QRect:
        """Put the callout next to the spotlight, inside the window."""
        height = _PAD * 2 + self._body_height() + 26 + 10
        if spot.isNull():
            return QRect(
                (self.width() - _CALLOUT_W) // 2,
                (self.height() - height) // 2,
                _CALLOUT_W,
                height,
            )

        below = spot.bottom() + _GAP
        above = spot.top() - _GAP - height
        if below + height <= self.height() - 8:
            top = below
        elif above >= 8:
            top = above
        else:  # a tall target, such as the file list: sit inside its bottom
            top = max(8, min(self.height() - height - 8, spot.bottom() - height))

        left = spot.center().x() - _CALLOUT_W // 2
        left = max(8, min(left, self.width() - _CALLOUT_W - 8))
        return QRect(left, top, _CALLOUT_W, height)

    def _body_height(self) -> int:
        metrics = self.fontMetrics()
        width = _CALLOUT_W - _PAD * 2
        body = metrics.boundingRect(
            QRect(0, 0, width, 10_000),
            int(Qt.TextFlag.TextWordWrap),
            self.step.body,
        ).height()
        return metrics.height() + 8 + body + 12

    # --------------------------------------------------------------- paint --

    def paintEvent(self, event) -> None:  # noqa: D102 - Qt override
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        shade = QPainterPath()
        shade.addRect(QRectF(self.rect()))
        if not self._spot.isNull():
            hole = QPainterPath()
            hole.addRoundedRect(
                QRectF(self._spot.adjusted(-_HALO, -_HALO, _HALO, _HALO)), 8, 8
            )
            shade = shade.subtracted(hole)
        painter.fillPath(shade, _SHADE)

        if not self._spot.isNull():
            painter.setPen(self.palette().accent().color())
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(
                QRectF(self._spot.adjusted(-_HALO, -_HALO, _HALO, _HALO)), 8, 8
            )

        self._paint_callout(painter)

    def _paint_callout(self, painter: QPainter) -> None:
        box = QRectF(self._callout)
        painter.setPen(self.palette().mid().color())
        painter.setBrush(self.palette().base())
        painter.drawRoundedRect(box, 10, 10)

        inner = self._callout.adjusted(_PAD, _PAD, -_PAD, -_PAD)
        painter.setPen(self.palette().text().color())

        title = QFont(self.font())
        title.setBold(True)
        painter.setFont(title)
        line = self.fontMetrics().height()
        painter.drawText(
            QRect(inner.x(), inner.y(), inner.width(), line),
            int(Qt.AlignmentFlag.AlignLeft),
            self.step.title,
        )

        painter.setFont(self.font())
        body_top = inner.y() + line + 8
        painter.drawText(
            QRect(inner.x(), body_top, inner.width(), inner.height() - line - 8),
            int(Qt.TextFlag.TextWordWrap),
            self.step.body,
        )

        painter.setPen(self.palette().placeholderText().color())
        painter.drawText(
            QRect(inner.x(), self._callout.bottom() - _PAD - 26, 120, 28),
            int(Qt.AlignmentFlag.AlignVCenter),
            f"{self._at + 1} of {len(self._steps)}",
        )

    # --------------------------------------------------------------- input --

    def resizeEvent(self, event) -> None:  # noqa: D102 - Qt override
        self._relayout()

    def keyPressEvent(self, event) -> None:  # noqa: D102 - Qt override
        key = event.key()
        if key == Qt.Key.Key_Escape:
            self._skip()
        elif key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self._advance()
        else:
            super().keyPressEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: D102 - Qt override
        # Swallowed on purpose: the window underneath must not act on a click
        # aimed at the tour.
        event.accept()
