"""Count Gstore installations. Nothing else.

One table, two columns:

    installs(id TEXT PRIMARY KEY, created_at TEXT NOT NULL)

A new installation asks for an identifier, gets one, and is never heard from
again. The number of rows is the number of installations. That is the entire
product of this service, and it is the only question it was built to answer.

**What is deliberately not here**, because the app's privacy policy says it
is not: no address is recorded, no country, no platform, no version, no
timestamp finer than a second, no second request per install, no cookie, no
session, no header stored, no log line carrying a client address. There is no
second table and nothing to join to. Were an identifier ever to leak, it
would say that somebody, somewhere, installed a file manager -- which is
also all it says to us.

The deployment mirrors that: nginx is configured with `access_log off` for
this host, because an access log is an address log, and a privacy policy that
depends on nobody reading the logs is not a privacy policy.

Stdlib only. The box this runs on has 498 MB of memory and a business API
already on it; a framework would be the largest thing here by far.
"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import string
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DB_PATH = os.environ.get("GSTORE_COUNTER_DB", "/var/lib/gstore-install-counter/installs.db")
HOST = os.environ.get("GSTORE_COUNTER_HOST", "127.0.0.1")
PORT = int(os.environ.get("GSTORE_COUNTER_PORT", "8787"))

# 16 characters, unambiguous alphabet, from the system CSPRNG. 62^16 is about
# 4.8e28: collisions are not a practical concern, and the PRIMARY KEY would
# catch one anyway.
ALPHABET = string.ascii_letters + string.digits
ID_LENGTH = 16

SCHEMA = """
CREATE TABLE IF NOT EXISTS installs (
    id          TEXT PRIMARY KEY,
    created_at  TEXT NOT NULL
);
"""


def connect() -> sqlite3.Connection:
    """A connection for the calling thread only.

    One per request rather than one shared. A SQLite connection belongs to
    the thread that made it, and handing a single one to a threading server
    raises ProgrammingError on the second concurrent request -- which the
    first test of this file did, immediately. Opening is microseconds and
    this service sees a handful of requests a day, so the tidy answer and
    the cheap answer are the same.
    """
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    return conn


def new_id() -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(ID_LENGTH))


def issue(conn: sqlite3.Connection) -> str:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for _ in range(5):                      # astronomically unlikely to loop
        candidate = new_id()
        try:
            with conn:
                conn.execute(
                    "INSERT INTO installs(id, created_at) VALUES(?, ?)",
                    (candidate, now),
                )
            return candidate
        except sqlite3.IntegrityError:
            continue
    raise RuntimeError("could not allocate an id")


def total(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT count(*) FROM installs").fetchone()[0]


class Handler(BaseHTTPRequestHandler):
    server_version = "gstore-install-counter"
    sys_version = ""                        # don't advertise the Python build

    def log_message(self, *_args):
        """Silence. The default writes the client address to stderr, which
        journald would keep -- the one thing this service promises not to."""

    def _send(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):                      # noqa: N802 - BaseHTTPRequestHandler
        if self.path.rstrip("/") != "/v1/install":
            return self._send(404, {"error": "not found"})
        # The body is ignored on purpose. Accepting fields here is how a
        # counter quietly becomes analytics.
        length = min(int(self.headers.get("Content-Length") or 0), 4096)
        if length:
            self.rfile.read(length)
        try:
            conn = connect()
            try:
                self._send(200, {"id": issue(conn)})
            finally:
                conn.close()
        except Exception:                   # noqa: BLE001
            self._send(503, {"error": "unavailable"})

    def do_GET(self):                       # noqa: N802
        path = self.path.rstrip("/")
        if path == "/v1/count":
            # Public on purpose: the number is the point, and publishing it
            # is cheaper than being asked.
            try:
                conn = connect()
                try:
                    return self._send(200, {"installs": total(conn)})
                finally:
                    conn.close()
            except Exception:               # noqa: BLE001
                return self._send(503, {"error": "unavailable"})
        if path in ("/healthz", "/health"):
            return self._send(200, {"ok": True})
        self._send(404, {"error": "not found"})


def main() -> None:
    connect().close()                       # create the file and schema now
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"gstore-install-counter on {HOST}:{PORT}, db {DB_PATH}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
