"""Ask the counting service for an install id, once, and remember it.

Gstore has no account system and no way of knowing how many people run it.
Download counts conflate a download with a use and a reinstall with a person.
This asks a small service for one opaque identifier the first time the app
runs, keeps it in the application-data directory, and never asks again.

**What the service stores is the whole of it: the identifier and the moment
it was issued.** Not an address, not a name, not a machine, not a file, not a
version, not a country. The row is `(id, created_at)` and nothing joins to
it, because there is nothing to join. The count of rows is the count of
installations, which is the one question being asked.

The identifier is never sent anywhere again. It is not a session, not a
heartbeat and not a login: after the first run it sits on disk doing nothing,
and Gstore learns nothing further about that installation -- not whether it
is still used, not how often, not for what. Counting again later would be a
different feature with a different privacy cost, and it is deliberately not
built.

**Nothing here may delay or break the app.** It runs on its own thread after
launch, with a short timeout; if the service is slow, unreachable, or gone
for good, the app does not notice and the user is not told. A failure simply
means the next launch tries again.

Switched off with `config.install_count_enabled(False)` -- nothing is sent
and no identifier is stored. See PRIVACY.md, which describes this in the same
words.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request

from gstore.applog import get as get_logger
from gstore.config import data_dir, install_count_enabled
from gstore.tls import ssl_context

log = get_logger(__name__)

__all__ = ["ID_FILENAME", "install_id", "register_install", "valid_id"]

ENDPOINT = "https://id.gstore.iampkb.dev/v1/install"
ID_FILENAME = "install_id.txt"

# Short: this is housekeeping and the user is waiting for an application.
TIMEOUT_SEC = 6

# 16 characters from an unambiguous alphabet. The service decides the value;
# this only refuses one that is malformed, so a broken or hostile response
# cannot leave junk in the application-data directory.
_ID_RE = re.compile(r"^[0-9A-Za-z]{16}$")


def valid_id(text: str) -> bool:
    return bool(_ID_RE.match(text or ""))


def _path():
    return data_dir() / ID_FILENAME


def install_id() -> str | None:
    """The identifier for this installation, if one was ever issued."""
    path = _path()
    try:
        text = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return text if valid_id(text) else None


def register_install() -> str | None:
    """Ask for an identifier if this installation has none. Never raises.

    Returns the identifier, new or existing, or None if counting is switched
    off or the service could not be reached. Called on a background thread at
    startup; the result is not used for anything except being written down.
    """
    if not install_count_enabled():
        return None

    existing = install_id()
    if existing is not None:
        return existing

    try:
        request = urllib.request.Request(
            ENDPOINT,
            data=b"{}",
            headers={
                "Content-Type": "application/json",
                # No version, platform or anything else: the service is told
                # only that an installation exists. Adding a version here
                # later would turn a count into a profile.
                "User-Agent": "Gstore",
            },
            method="POST",
        )
        with urllib.request.urlopen(
            request, timeout=TIMEOUT_SEC, context=ssl_context()
        ) as response:
            payload = json.loads(response.read(4096).decode("utf-8"))
        issued = str(payload.get("id", ""))
    except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError) as exc:
        # Expected often enough to be unremarkable: offline first launch,
        # service down, service retired. The next launch tries again.
        log.info("install count unavailable (%s); will try next launch", type(exc).__name__)
        return None

    if not valid_id(issued):
        log.info("install count returned an unusable id; ignoring")
        return None

    try:
        _path().write_text(issued + "\n", encoding="utf-8")
    except OSError as exc:
        # Without a file it would ask again next launch and count twice, so a
        # write failure means not counting rather than counting badly.
        log.warning("could not store the install id: %s", exc)
        return None
    return issued


def forget_install_id() -> None:
    """Remove the stored identifier. Switching counting off calls this."""
    try:
        _path().unlink(missing_ok=True)
    except OSError:
        pass
