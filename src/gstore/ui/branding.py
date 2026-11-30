"""The app icon, wherever Gstore happens to be running from.

The executable's own icon is set at build time and is what a file manager
shows. It is **not** what the running window shows: the title bar, the
taskbar and the alt-tab list all come from Qt's window icon, and leaving
that unset gives a Windows user a blank placeholder beside the word Gstore.
It went unnoticed because macOS takes the Dock icon from the bundle instead,
so the one platform it was developed on looked right.
"""

from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtGui import QIcon

# Largest first: Qt scales down well and up badly, and the window icon is
# asked for at everything from 16px in a title bar to 256px in alt-tab.
_NAMES = ("gstore_logo_256.png", "gstore_logo_120.png")

# Windows groups taskbar buttons by this id and takes the group's icon from
# it. Without one, a Python-hosted app can be grouped under the interpreter
# and shown with its icon instead of ours.
APP_USER_MODEL_ID = "PKB.Gstore"

__all__ = ["app_icon", "logo_path", "claim_taskbar_identity"]


def logo_path() -> Path | None:
    """The bundled logo file, or None if this build has none."""
    here = Path(__file__).resolve()
    roots = (here.parent, here.parents[3] / "assets")
    for root in roots:
        for name in _NAMES:
            candidate = root / name
            if candidate.is_file():
                return candidate
    return None


def app_icon() -> QIcon:
    """The window icon. Empty if no logo is bundled, which Qt tolerates."""
    found = logo_path()
    return QIcon(str(found)) if found is not None else QIcon()


def claim_taskbar_identity() -> None:
    """Tell Windows this process is Gstore, not whatever is hosting it.

    No effect anywhere else, and a failure here costs only the taskbar icon,
    so it is never worth interrupting startup for.
    """
    if not sys.platform.startswith("win"):
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            APP_USER_MODEL_ID
        )
    except Exception:  # noqa: BLE001 — cosmetic, never fatal
        pass
