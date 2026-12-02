"""The Grid / List / Gallery icons, drawn rather than typed.

These were three unicode characters. Two were safe; the third, U+1F5BE
"FRAME WITH AN X", is in a pictographs block that Segoe UI does not cover,
so on Windows the Gallery button rendered as an empty box -- a visibly
broken control in the toolbar of an app whose whole job is to look
trustworthy.

Picking a different character only moves the problem: whichever one is
chosen has to exist in the default UI font of macOS, every Windows edition
and every Linux desktop, and nothing in the symbol blocks reliably does.
Painting them removes the question. Three rectangles, five lines and a
framed box cost almost nothing to draw and look the same everywhere.

They are painted in the widget's own text colour, so they follow the
platform style and dark mode without being told about either.
"""

from __future__ import annotations

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap

__all__ = ["gallery_icon", "grid_icon", "list_icon"]

# One real pixmap per size rather than one scaled up. The first attempt set
# a device pixel ratio *and* scaled the painter, which double-applied and
# produced three solid blobs -- caught by looking at them.
_SIZES = (16, 32, 64)


def _icon(colour: QColor, draw) -> QIcon:
    """Build an icon by drawing `draw` at each size, on a 16-unit grid."""
    icon = QIcon()
    for size in _SIZES:
        pixmap = QPixmap(size, size)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.scale(size / 16.0, size / 16.0)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(colour)
        draw(painter)
        painter.end()
        icon.addPixmap(pixmap)
    return icon


def grid_icon(colour: QColor) -> QIcon:
    """Four tiles."""
    def draw(painter):
        for row in (1.5, 8.5):
            for col in (1.5, 8.5):
                painter.drawRoundedRect(QRectF(col, row, 6, 6), 1.2, 1.2)
    return _icon(colour, draw)


def list_icon(colour: QColor) -> QIcon:
    """Rows: a short marker and a long line, three times."""
    def draw(painter):
        for y in (2.5, 7.0, 11.5):
            painter.drawRoundedRect(QRectF(1.5, y, 2.5, 2.5), 0.8, 0.8)
            painter.drawRoundedRect(QRectF(5.5, y + 0.4, 9, 1.8), 0.9, 0.9)
    return _icon(colour, draw)


def gallery_icon(colour: QColor) -> QIcon:
    """One large preview with a caption bar -- the one that was broken."""
    def draw(painter):
        painter.drawRoundedRect(QRectF(1.5, 1.5, 13, 9), 1.4, 1.4)
        painter.drawRoundedRect(QRectF(1.5, 12.2, 8, 2.3), 1.0, 1.0)
    return _icon(colour, draw)


def icon_size() -> QSize:
    return QSize(16, 16)
