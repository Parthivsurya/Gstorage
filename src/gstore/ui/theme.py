"""One appearance for every platform.

Gstore used to render with whichever Qt style the host provided — ``macos``
on a Mac, ``windows11`` on Windows — so the same code produced two different
applications. Measured against each other, the gap was not mainly type size
(macOS 13pt and Windows 9pt both land within a pixel of each other, because a
point *is* a pixel on macOS) but metrics the styles choose for you:

    file-list row pitch   macOS 17px      Windows 37px
    tab strip             centred         left-aligned

Fluent pads list items for touch, which more than doubled the row height and
pushed the list past the bottom of the window, so Windows showed five rows and
a scrollbar where macOS showed eight and none.

So the style is pinned to **Fusion** on every platform and the numbers that
matter are set here. Fusion is drawn by Qt rather than by the OS, which is
what makes one set of rules land identically everywhere — and it is the only
style that renders the same offscreen as on a desktop, so screenshots taken in
CI are worth looking at.

Colours come from ``palette(...)`` rather than hex literals. The palette
follows the system light/dark setting, so a rule written once is right in both
— unlike the sixteen hardcoded light-mode colours still scattered through the
widgets, which this does not yet touch.

Sizes are logical pixels. Qt 6 multiplies them by the display scale factor on
its own, so these are correct at 100%, 125%, 150% and 200% without a single
scaling multiplier in this file.
"""

from __future__ import annotations

from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication, QStyleFactory

#: Text size, in logical pixels. macOS's default renders at exactly this, so
#: pinning it keeps the reference platform unchanged and brings Windows up by
#: a pixel. Set in pixels, not points: a point is a pixel on macOS but 4/3 of
#: one at Windows' 96 DPI, so the same point size would not match.
FONT_PX = 13

#: One row of the file list, in logical pixels. This is what the macOS style
#: produced and what the whole layout was built around — eight rows visible
#: without a scrollbar. Fluent's own value is 37, which clipped the list.
ROW_PX = 17

#: Marks the file list as being in ListMode, so the row height above applies
#: there and leaves the Grid and Gallery tiles — which size themselves from
#: the font — alone.
ROW_MODE = "rowMode"

#: The breadcrumb's own text size. One pixel under the app font, because the
#: macOS style drew buttons with a smaller control font and that is what the
#: reference screenshots show.
CRUMB_PX = 12

#: Set on each breadcrumb link: "current" for the folder being shown,
#: "link" for an ancestor you can click back to. Replaces a per-widget
#: stylesheet that carried a hardcoded light-mode blue.
CRUMB = "crumb"

#: Set on the three view-mode buttons so the stylesheet can fuse them into
#: one segmented control the way the macOS style draws them: square inner
#: corners, rounded outer ones, and a single shared border down the middle.
SEGMENT = "segment"


def _qss(accent: str, on_accent: str, disabled: str) -> str:
    """The whole appearance, with the accent colour baked in.

    ``palette(...)`` covers every other colour, so light and dark both come
    out right from one set of rules. The accent is the exception: the role
    is newer than QSS's palette() function, so it arrives as a literal --
    read from the palette at startup, which means it still follows the
    colour the user picked in macOS or Windows settings.
    """
    return f"""
/* ---------------------------------------------------------------- tabs ---
   alignment is a real QTabWidget property in QSS and the only way to centre
   a tab bar without subclassing. The segmented pill is macOS's rendering of
   an ordinary QTabBar; Fusion draws trapezoids, so it is rebuilt here.
   -------------------------------------------------------------------- */
QTabWidget::pane {{
    border: 0;
    top: 0;
}}
QTabWidget::tab-bar {{
    alignment: center;
}}
QTabBar {{
    qproperty-drawBase: 0;
}}
QTabBar::tab {{
    background: palette(base);
    color: palette(text);
    border: 1px solid palette(mid);
    padding: 4px 18px;
    margin: 0;
}}
QTabBar::tab:first {{
    border-top-left-radius: 6px;
    border-bottom-left-radius: 6px;
}}
QTabBar::tab:!first {{
    border-left: 0;
}}
QTabBar::tab:last {{
    border-top-right-radius: 6px;
    border-bottom-right-radius: 6px;
}}
QTabBar::tab:selected {{
    background: {accent};
    color: {on_accent};
    border-color: {accent};
}}

/* ----------------------------------------------------------- the lists ---
   The pinned height applies only to the file list in ListMode. Grid and
   Gallery measure their own tiles from the font and must not be touched.
   -------------------------------------------------------------------- */
QListView, QListWidget {{
    background: palette(base);
    border: 1px solid palette(mid);
    border-radius: 5px;
    outline: 0;
}}
QListView[{ROW_MODE}="list"]::item {{
    height: {ROW_PX}px;
    padding: 0 4px;
}}
QListView::item:selected {{
    background: {accent};
    color: {on_accent};
}}

/* --------------------------------------------------------- the controls ---
   min-height is the content box; padding and border make up the rest of the
   32px macOS gives a push button.
   -------------------------------------------------------------------- */
QPushButton {{
    background: palette(base);
    color: palette(button-text);
    border: 1px solid palette(mid);
    border-radius: 6px;
    min-height: 20px;
    padding: 4px 12px;
}}
QPushButton:hover:!disabled {{
    border-color: palette(dark);
}}
QPushButton:pressed {{
    background: palette(alternate-base);
}}
QPushButton:disabled {{
    color: {disabled};
}}
QPushButton:checked {{
    background: {accent};
    color: {on_accent};
    border-color: {accent};
}}

/* A flat button is a breadcrumb link, not a control: it had no frame before
   the stylesheet existed and must not grow one. */
QPushButton[flat="true"] {{
    background: transparent;
    border: 0;
    border-radius: 0;
    min-height: 0;
    padding: 0 3px;
}}
QPushButton[flat="true"]:hover:!disabled {{
    color: {accent};
}}

/* The "?" in the corner is a fixed 28x28 square; the padding above would
   squeeze its label out of it. */
QPushButton#aboutButton {{
    padding: 0;
    min-height: 0;
}}

/* Breadcrumbs. These are flat buttons dressed as text, so they inherit the
   flat rules above and only add weight and colour. */
QPushButton[{CRUMB}] {{
    text-align: left;
    padding: 2px 4px;
}}
QPushButton[{CRUMB}="current"] {{
    color: palette(text);
}}
QPushButton[{CRUMB}="link"] {{
    color: {accent};
}}

/* The three view-mode buttons read as one control. */
QPushButton[{SEGMENT}] {{
    border-radius: 0;
    padding: 4px 0;
}}
QPushButton[{SEGMENT}="first"] {{
    border-top-left-radius: 6px;
    border-bottom-left-radius: 6px;
}}
QPushButton[{SEGMENT}="middle"], QPushButton[{SEGMENT}="last"] {{
    border-left: 0;
}}
QPushButton[{SEGMENT}="last"] {{
    border-top-right-radius: 6px;
    border-bottom-right-radius: 6px;
}}

QLineEdit {{
    background: palette(base);
    border: 1px solid palette(mid);
    border-radius: 6px;
    min-height: 20px;
    padding: 3px 8px;
    selection-background-color: {accent};
    selection-color: {on_accent};
}}
QLineEdit:focus {{
    border-color: {accent};
}}
"""


def _repair_disabled(palette: QPalette) -> QColor:
    """Give the palette a disabled colour, because Fusion's has none.

    The native macOS style greys disabled text itself rather than through
    the palette, so the palette Qt hands Fusion carries Disabled ButtonText
    identical to the normal one -- pure black. Under Fusion that renders a
    disabled button exactly like an enabled one, which is how Gstore briefly
    showed a live-looking "Remove selected" with nothing selected.

    The grey is mixed from the palette's own text and window colours rather
    than written as a literal, so it comes out right in dark mode too.
    Returns it as well, for the stylesheet.
    """
    group = QPalette.ColorGroup.Disabled
    text = palette.color(QPalette.ColorGroup.Normal, QPalette.ColorRole.WindowText)
    back = palette.color(QPalette.ColorGroup.Normal, QPalette.ColorRole.Window)
    mix = 0.45  # enough contrast to read, little enough to say "off"
    grey = QColor(
        round(text.red() * mix + back.red() * (1 - mix)),
        round(text.green() * mix + back.green() * (1 - mix)),
        round(text.blue() * mix + back.blue() * (1 - mix)),
    )
    for role in (
        QPalette.ColorRole.ButtonText,
        QPalette.ColorRole.Text,
        QPalette.ColorRole.WindowText,
    ):
        palette.setColor(group, role, grey)
    return grey


def apply(app: QApplication) -> None:
    """Pin the style, the text size and the stylesheet onto ``app``.

    Call this once, immediately after constructing the QApplication and
    before any window is built. Both the real entry point and the screenshot
    tool go through here, so what CI renders is what ships.
    """
    fusion = QStyleFactory.create("Fusion")
    if fusion is not None:  # every Qt build has it; never assume
        app.setStyle(fusion)

    font = app.font()
    font.setPixelSize(FONT_PX)
    app.setFont(font)

    # Read the palette only after the style is set -- a style may replace it.
    palette = app.palette()
    accent = palette.color(QPalette.ColorRole.Accent)
    disabled = _repair_disabled(palette)
    app.setPalette(palette)
    # Accent colours are saturated enough that white is the readable choice,
    # and the palette's own HighlightedText is black here, which would be
    # unreadable on it.
    app.setStyleSheet(_qss(accent.name(), "#ffffff", disabled.name()))
