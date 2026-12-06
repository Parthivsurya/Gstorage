# Gstore install counter

Answers one question — how many people installed Gstore — and is built so it
cannot answer any other.

```
installs(id TEXT PRIMARY KEY, created_at TEXT NOT NULL)
```

A new installation asks for an identifier once, gets one, and is never heard
from again. The row count is the installation count. There is no second
table, no address, no platform, no version, and nothing to join to.

`created_at` is written in **UTC**, so a row means the same thing wherever
the box happens to live. `gstore-count` converts to **IST** when it prints,
which is the only place the timezone matters.

The code is public so the claim in [PRIVACY.md](../../PRIVACY.md) can be
checked rather than taken on trust, and the running total is public at
`/v1/count` so anyone can see the same number the author does.

## Endpoints

| | |
|---|---|
| `POST /v1/install` | → `{"id": "<16 chars>"}`, and one new row |
| `GET /v1/count` | → `{"installs": N}` |
| `GET /healthz` | → `{"ok": true}` |

## Deploying

Assumes nginx and certbot, which the target box already has.

```sh
# 1. a user that owns nothing else
sudo useradd --system --no-create-home --shell /sbin/nologin gstorecount
sudo install -d -o gstorecount -g gstorecount /var/lib/gstore-install-counter
sudo install -d /opt/gstore-install-counter
sudo install -m 0644 app.py /opt/gstore-install-counter/app.py

# 2. the service
sudo install -m 0644 gstore-install-counter.service \
    /etc/systemd/system/gstore-install-counter.service
sudo systemctl daemon-reload
sudo systemctl enable --now gstore-install-counter
curl -s localhost:8787/healthz        # {"ok": true}

# 3. DNS first, then the certificate, then the vhost
#    An A record for id.gstore.iampkb.dev -> this server must exist already.
sudo install -m 0644 nginx-id.gstore.conf \
    /etc/nginx/conf.d/id.gstore.iampkb.dev.conf
sudo certbot certonly --webroot -w /var/www/html -d id.gstore.iampkb.dev
sudo nginx -t && sudo systemctl reload nginx
```

## Things that are load-bearing, not incidental

- **`access_log off`** in the nginx vhost. An access log is an address log,
  and the privacy policy says no address is recorded. A promise that holds
  only while nobody reads the logs is not a promise.
- **`X-Forwarded-For` is not forwarded.** The service should not be able to
  see a client address even by mistake.
- **`log_message` is overridden to silence.** The stdlib handler writes the
  client address to stderr, and journald would keep it.
- **One SQLite connection per request.** A connection belongs to the thread
  that opened it; sharing one across a threading server raises
  `ProgrammingError` on the second concurrent request. It did, on the first
  test run of this file.
- **`MemoryMax=64M`** and the `Protect*` settings. This shares a 498 MB box
  with a production API and must not be able to disturb it.

## Backup

The database is one small file. It is the only thing here worth keeping:

```sh
sudo sqlite3 /var/lib/gstore-install-counter/installs.db ".backup '/tmp/installs.db'"
```
