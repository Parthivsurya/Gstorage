# Gstore Privacy Policy

_Last updated: 26 November 2026_

Gstore is a local-only desktop application that pools several of your own Google
accounts into one unified virtual drive. This policy explains what data Gstore
touches and where it goes.

## The short version

Gstore runs entirely on your device. Your file data flows **directly between
your machine and Google** and never passes through, nor is stored on, any server
operated by the developer. The developer never receives your files, your account
contents, or your credentials.

There is **one** exception to "no server", and it carries nothing of yours: the
first time Gstore runs it asks a counting service for an anonymous identifier,
so the developer can tell how many people installed it. That service stores the
identifier and the time it was issued — nothing else, not even your address —
and Gstore never sends it again. It is **not optional** — see
[Counting installations](#counting-installations), which says exactly what is
stored and what cannot be learned from it.

Nothing of yours is reachable by anyone else unless you choose to share a
specific file by link — see [Sharing a file by link](#sharing-a-file-by-link).

## What Gstore accesses

When you click **Sign in with Google**, Gstore requests this Google Drive scope:

- `https://www.googleapis.com/auth/drive.file` — lets Gstore create, upload,
  download, and delete **its own files** across your accounts. It does not
  grant access to anything else in your Drive.

That is the only scope requested by default, and it is all the pooled storage,
uploads and downloads need.

### The optional full-Drive scope

- `https://www.googleapis.com/auth/drive` (full Drive access) — powers the
  local, combined **Scan Drive now** listing, which shows every file across
  your accounts including files Gstore did not create, lets you download any
  file you select, and lets you **move a selected file to Trash** on your
  request.

This scope is **opt-in and off by default.** Gstore asks for it only if you
enable it yourself, either with the `GSTORE_FULL_DRIVE` environment variable or
by creating a file named `full_drive.enabled` in Gstore's application-data
directory. Enabling it changes only the accounts you link **afterwards**: an
account already linked keeps whatever it granted until you re-link it.

Even with it enabled, Gstore only ever acts on files you explicitly pick, and a
delete from a scan moves the file to Google Drive's Trash (recoverable for
about 30 days), never a permanent erase.

All access is exercised locally from your own machine; nothing is sent to any
server operated by the developer. Gstore also reads each account's storage quota
(total / used / free space) for the combined storage view, and its email address
to label the account in the app.

## What Gstore stores, and where

Everything Gstore stores lives locally on your own computer, in your operating
system's application-data directory:

| | |
| --- | --- |
| macOS | `~/Library/Application Support/Gstore/` |
| Linux | `~/.local/share/Gstore/` |
| Windows | `%LOCALAPPDATA%\Gstore\` |

- **A local index** (SQLite database) of your folder structure and which account
  each file lives on. This is metadata only — it does not contain your file
  contents.
- **OAuth tokens** for each linked account, **encrypted at rest**. The
  encryption key is held in your operating system's keychain/credential store,
  never in plaintext on disk.
- **Transfer resume state**, so an interrupted upload or download can continue
  instead of starting over. This records the **full path on your computer** of
  the file being uploaded or the destination being downloaded to, along with its
  size, its modification time, and which pieces have already transferred. It is
  cleared when the transfer finishes.
- **Share records**, if you share a file by link (see below). Each row holds
  the link itself, which contains the key that opens it. That key is stored in
  the clear, because otherwise offering you the link a second time would mean
  re-sharing the file. It grants access only to files you have already chosen
  to make public.
- **A log file** (`gstore.log`, rotated at 2 MB and keeping three older copies).
  It records what the app did — transfers started and finished, chunk numbers,
  retries, and the text of any error — which includes **file names**. It does
  not contain file contents, tokens, or passwords. It is also echoed to the
  terminal if you launch Gstore from one. You can delete it at any time.

None of this is transmitted to the developer or to any third party.

### Files Gstore writes outside that directory

- **Partial downloads.** While a download is running, Gstore builds the file in
  a `.gstore-part` file **next to the destination you chose**, not in the
  application-data directory. It is renamed into place once the whole-file
  checksum passes, and removed if you cancel and then complete the download
  another way. If a download is abandoned, this file can remain on disk.
- **Index backups you create.** **Back up index…** on the Storage tab writes a
  copy of the index to a location you pick. That copy is the whole database,
  which includes the **encrypted** OAuth tokens. Because the encryption key
  stays in your operating system's keychain and is never written into the file,
  a backup moved to another machine cannot be used to access your accounts —
  but treat it as sensitive and store it somewhere you control.

### Automatic index backups

Gstore keeps copies of the index without being asked, because the index is the
only record of which account each of your files is stored on. Lose it and the
files are still in Drive, with nothing left that knows where.

**These copies never leave your computer.** A rotating set of the last seven
snapshots is written to the application-data directory listed above. They are
complete copies and include the **encrypted** OAuth tokens, exactly like a
backup you make by hand with **Back up index…**. Nothing is uploaded anywhere,
nothing is sent to the author, and Gstore still runs no server of its own.

Keeping a copy in your own Google Drive — so your index survives this computer
failing — is built but **not switched on**, and will arrive in a later release
with its own setting. Until then, if you want protection against losing this
machine, use **Back up index…** and keep the file somewhere else.

## Sharing a file by link

Gstore can turn a stored file into a link that anyone can download it with.
Nothing is shared unless you ask for it, file by file. This is the one feature
that makes anything of yours reachable by other people, so it is worth reading
in full before using it.

**What sharing does.** Each piece of the file is marked, on Google's side, as
readable by anyone who knows that piece's Drive identifier — the same "anyone
with the link" setting Google Drive offers. Gstore then writes the list of
those identifiers into a small file, encrypts it, and puts the key in the link.

**What this means in practice:**

- Anyone holding the link can download the file. They need no Gstore account,
  no Google account, and no sign-in of any kind.
- The link can be forwarded. Treat it as you would the file itself.
- **Stopping a share cannot recall a copy.** Withdrawing makes every piece
  private again and deletes the list, so the link stops working — but anyone
  who already downloaded the file keeps what they have.
- Only files you explicitly share are affected. Everything else stays reachable
  only by you.

**The link is not sent to us.** Everything identifying the file sits after the
`#` in the URL, and browsers never transmit that part to a website. If someone
opens a share link in a browser they reach a page explaining how to open it in
Gstore, and that page never receives the identifying half — not in a request,
not in a log, not anywhere. We operate no server that could receive it.

**What the recipient's copy of Gstore does.** It fetches the pieces straight
from Google over an ordinary web request, with no account and no credentials,
checks each one against its checksum, and verifies the rebuilt file before
saving it. Nothing about the download reaches the sender or us.

## What Gstore does NOT do

- It runs no analytics and no tracking: nothing it sends is tied to you, your
  files, your accounts, your machine, or your activity. The single thing it
  sends is described under [Counting installations](#counting-installations),
  and it is one request in the lifetime of an installation.
- It does not sell or transmit your data to anyone. Nothing of yours is made
  reachable by another person unless you share a specific file yourself, as
  described above.
- It does not read, list, or touch files in your Drive that it did not create —
  unless you have explicitly enabled the optional full-Drive scope described
  above, and then only for files you select.

## Counting installations

Gstore has no accounts and no analytics, so without this there is no way to
know whether anybody uses it. Download counts do not answer it — they count
downloads, not people, and a reinstall looks like a new person.

**What happens.** The first time Gstore runs, it makes one request to
`id.gstore.iampkb.dev` and is given a random 16-character identifier. That
identifier is written to a file in the application-data directory and
**never sent anywhere again**.

**What the service stores.** One row, two columns:

| | |
|---|---|
| the identifier | 16 random characters, generated by the service |
| the time it was issued | to the second |

That is the whole record. **No IP address is stored** — the web server in
front of it has access logging switched off entirely, and the service is not
given the client address at all. No country, no platform, no operating
system, no version, no filename, no account, no email, no machine name. There
is no second table and nothing to join to.

**What it cannot tell us.** Whether you still use Gstore, how often, what you
store, how much, or anything that happened after that first run. Counting
again later would be a different feature with a different cost, and it is
deliberately not built. The number of rows is the number of installations,
and that is all anyone can learn from it.

**There is no setting to turn this off.** It is one request, once, and it is
how the author knows whether anyone uses Gstore at all. Rather than offer a
switch and bury it, here is everything that makes it checkable:

- The identifier is **shown in the window title**, beside the version — you
  can see the one your copy was given without going looking for it.
- It is stored in `install_id.txt` in the application-data directory above.
  Delete that file and the next launch is counted again; there is no way to
  make Gstore forget it was counted, because the service already has the row.
- Blocking `id.gstore.iampkb.dev` in your hosts file or firewall works
  completely. **An installation whose request never arrives behaves exactly
  like any other** — the same path a first launch with no internet already
  takes. Nothing is retried beyond the next launch, nothing is degraded, and
  no feature depends on it.
- The service's source is public and is about a hundred and thirty lines.

**The code is public.** The service is about a hundred lines in
`server/install-counter/app.py` in the Gstore repository, and the running
total is at `https://id.gstore.iampkb.dev/v1/count` — you can see the same
number the developer does.

## Update checks

Gstore is distributed as a direct download rather than through an app store,
so it asks GitHub once at startup whether a newer version has been released.

That request is a plain, unauthenticated `GET` to GitHub's public releases
endpoint for this project. It carries **no account information, no file names,
no email address, no tokens and no identifier of any kind** — only the IP
address that every HTTP request necessarily reveals, in this case to GitHub.

**Nothing is downloaded unless you ask for it, and nothing is ever installed
for you.** If a newer version exists the app shows a notice. Pressing
**Download** on that notice fetches two files from GitHub — the build for
your operating system, and the short signature file published beside it —
and saves them in an `updates` folder inside Gstore's application-data
directory. Those requests are unauthenticated too and carry nothing about
you or your files.

Gstore then checks that signature against a key built into the app and shows
you the downloaded file. It does not open it, run it, or replace the
installed application: upgrading is still something you do yourself. If the
signature does not match, the download is discarded rather than saved, and
you are told.

Apart from Google, GitHub is the only place Gstore ever contacts. You can
switch the check off — set the `GSTORE_NO_UPDATE_CHECK` environment
variable, or create a file named `update_check.disabled` in Gstore's
application-data directory — and the app will then contact nothing but
Google. With it off, nothing is ever downloaded either.

## Third-party services

Apart from the update check described above, Gstore communicates only with
**Google's APIs**, on your behalf, using the account(s) you link. Your use of those accounts is governed by
[Google's Privacy Policy](https://policies.google.com/privacy) and the
[Google API Services User Data Policy](https://developers.google.com/terms/api-services-user-data-policy).
Gstore's use of information received from Google APIs adheres to that policy,
including its Limited Use requirements.

## Removing access, and removing everything

You can revoke Gstore's access to any account at any time from your Google
Account's [Third-party access settings](https://myaccount.google.com/permissions).
You can also remove an account inside Gstore, which deletes its stored
(encrypted) tokens from your device.

If you have shared any files, **stop sharing them before you remove anything**
— withdrawing a link needs the record that Gstore keeps locally, and deleting
that first leaves the pieces readable by anyone holding the link, with nothing
left to withdraw it. You can still make them private by hand from Google Drive.

To remove everything Gstore has written, delete:

1. the application-data directory listed above — index, tokens, resume state,
   share records, log, and any update you downloaded;
2. any leftover `.gstore-part` files beside download destinations you chose;
3. any index backups you exported yourself.

Removing those leaves nothing of Gstore's on your machine. Files already
uploaded stay in your Google accounts, where you can manage them with Drive
directly.

## Contact

Questions about this policy: **parthivsuryakb@gmail.com**
