"""Ask for an install identifier off the UI thread.

One short request, once in the lifetime of an installation. It runs on its
own thread because a network call on the UI thread freezes the window, and
because the user must never wait for -- or be told about -- a service whose
only purpose is telling us how many people installed this.
"""

from __future__ import annotations

from PySide6.QtCore import QThread, Signal

from gstore.applog import get as get_logger
from gstore.install_id import register_install

log = get_logger(__name__)


class InstallCountWorker(QThread):
    """Reports the identifier so the window can show it."""

    # The id, once there is one. Not emitted when counting is off or the
    # service could not be reached -- the title then keeps its placeholder.
    got_id = Signal(str)

    def run(self) -> None:
        try:
            issued = register_install()
        except Exception:  # noqa: BLE001 - housekeeping never reaches the user
            log.exception("install count failed")
            return
        if issued:
            self.got_id.emit(issued)
