"""Read a shared file back, with no account and no credentials.

Nothing here authenticates. Every piece named by a manifest has been marked
readable by anyone holding its id, so a plain HTTPS GET is enough — which is
what lets someone open a share without installing anything but Gstore, and
without owning a Google account at all.

That also means this cannot reuse :mod:`gstore.drive.service`: there are no
credentials to build a service from. It is stdlib HTTP, streamed straight to
disk at the right offset.

The piece checksums in the manifest are load-bearing here, not a nicety.
Unauthenticated Drive endpoints answer failures with an HTML page and a 200,
so "did 50 MB of HTML arrive" is a real failure mode. Every piece is hashed
as it lands and compared, and the whole file is checked again at the end.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import urllib.error
import urllib.request
from urllib.parse import urlencode
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable

from gstore.drive.positional_io import open_binary, pread, pwrite
from gstore.tls import ssl_context
from gstore.share.manifest import (
    Entry,
    FolderManifest,
    Manifest,
    Part,
    unseal_any,
)

log = logging.getLogger(__name__)

# No API key: this endpoint serves a file that is readable by anyone with the
# link, which is exactly what a shared piece is. Using the documented
# googleapis.com media endpoint instead would need an API key shipped in the
# app, and one key's quota would then be shared by every Gstore user alive.
PUBLIC_URL = "https://drive.google.com/uc?export=download&id={file_id}"

# Over roughly 100 MB Drive will not scan a file for viruses and serves a
# confirmation page instead of the bytes — with a 200, as HTML. Chunked
# pieces are 50 MB and never see it, but a file small enough to fit in one
# account is stored WHOLE at any size, so a shared 130 MB file hit this and a
# shared 60 MB one did not. CONFIRM_URL is what the page's own form posts to.
READ_SIZE = 1024 * 1024
CONFIRM_URL = "https://drive.usercontent.google.com/download"
DEFAULT_STREAMS = 4
MAX_STREAMS = 16

# How many of a folder's files are open at once. Every file being built needs
# its own descriptor held for the length of the transfer, and a folder can
# hold thousands -- enough to exhaust the per-process limit, which on macOS
# defaults to 256. Files are taken in batches of this size; the streams
# within a batch are still shared globally, so the parallelism does not drop.
FOLDER_BATCH = 48
STREAMS_ENV = "GSTORE_SHARE_STREAMS"
TIMEOUT_SEC = 60

_USER_AGENT = "Gstore"


class ShareUnavailable(Exception):
    """The shared file could not be read."""


class PieceCorrupt(ShareUnavailable):
    """A piece arrived but was not what the manifest promised."""


def stream_count() -> int:
    raw = os.environ.get(STREAMS_ENV)
    if raw is None:
        return DEFAULT_STREAMS
    try:
        return max(1, min(MAX_STREAMS, int(raw)))
    except ValueError:
        log.warning("%s=%r is not a number; using %d", STREAMS_ENV, raw, DEFAULT_STREAMS)
        return DEFAULT_STREAMS


def _open(url: str):
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    return urllib.request.urlopen(request, timeout=TIMEOUT_SEC, context=ssl_context())


def _confirm_url(page: bytes, file_id: str) -> str | None:
    """Rebuild the request the virus-scan page's own form would send.

    Returns None if this is some other HTML — a withdrawn share, say — so the
    caller can report that rather than retrying something that will not work.
    """
    if b"confirm" not in page:
        return None
    fields = dict(re.findall(rb'name="([^"]+)"\s+value="([^"]*)"', page))
    confirm = fields.get(b"confirm")
    if not confirm:
        return None
    query = {
        "id": fields.get(b"id", file_id.encode()).decode(),
        "export": "download",
        "confirm": confirm.decode(),
    }
    uuid = fields.get(b"uuid")
    if uuid:
        query["uuid"] = uuid.decode()
    return f"{CONFIRM_URL}?{urlencode(query)}"


# Pages Drive serves instead of bytes, and what each actually means. The
# wording is Google's and may change, so an unrecognised page is reported as
# unrecognised rather than guessed at -- and logged, because the page itself
# is the only evidence of what went wrong and the first version of this code
# threw it away. A user then got "withdrawn, or temporarily rate limited",
# which are wildly different problems with the same unhelpful sentence.
_INTERSTITIALS: tuple[tuple[bytes, str], ...] = (
    (
        b"too many users have viewed or downloaded",
        "Google is refusing this file for now: too many people have "
        "downloaded it recently. This is a limit Google puts on public "
        "files, not a problem with the share \u2014 it clears by itself, "
        "usually within a day. The link still works.",
    ),
    (
        b"can't view or download this file at this time",
        "Google will not serve this file at the moment. It is usually a "
        "temporary limit on how often a public file can be downloaded, and "
        "it clears by itself. The link still works.",
    ),
    (
        b"Sign in",
        "Google is asking whoever opens this link to sign in, which means "
        "the file is no longer public. Share it again to make a new link.",
    ),
    (
        b"access to this item",
        "Google says this file is not shared publicly any more. Share it "
        "again to make a new link.",
    ),
)


def _page_title(page: bytes) -> str:
    found = re.search(rb"<title>(.*?)</title>", page, re.S)
    return found.group(1).decode("utf-8", "replace").strip() if found else ""


def _describe_interstitial(page: bytes, file_id: str) -> str:
    """Say what Drive's page actually means, and record it either way."""
    for needle, message in _INTERSTITIALS:
        if needle.lower() in page.lower():
            log.warning(
                "Drive served an interstitial for %s: %r", file_id,
                _page_title(page) or needle.decode(),
            )
            return message

    # Unknown. Keep the evidence -- without it there is nothing to diagnose
    # from later, which is exactly the hole this function was written to fill.
    log.warning(
        "Drive served an unrecognised page for %s; title=%r first 400 bytes=%r",
        file_id, _page_title(page), page[:400],
    )
    return (
        "Google returned a web page instead of the file. The share may have "
        "been withdrawn, or Google may be limiting downloads of it for now. "
        "The details are in the log."
    )


def _is_interstitial(response) -> bool:
    """Whether this response is one of Drive's own pages, not the file.

    **Decided by the headers, never by the content.** The first version of
    this read the first byte and called anything starting with "<" an
    interstitial, which is true of Drive's pages and equally true of the
    user's own .html, .svg and .xml files. Sharing a folder of web projects
    meant every index.html and every icon in it failed with "Google returned
    a web page instead of the file" -- the file *was* the web page.

    Drive marks a real download with Content-Disposition: attachment and
    serves it as application/octet-stream whatever is inside it. Its
    interstitials carry no Content-Disposition and come back as text/html.
    That distinction is about what Drive decided to send, which is exactly
    the question being asked, and it does not care what the bytes look like.
    """
    if response.headers.get("Content-Disposition"):
        return False
    return "text/html" in (response.headers.get("Content-Type") or "").lower()


def _open_public(file_id: str):
    """Open a public file, stepping past the scan page if Drive shows one.

    Returns (response, first_block). The first block is handed back because
    the caller streaming to disk must not lose whatever has been read here.
    """
    url = PUBLIC_URL.format(file_id=file_id)
    response = _open(url)
    if not _is_interstitial(response):
        return response, response.read(READ_SIZE)

    # An interstitial is a few KB.
    page = response.read()
    response.close()

    confirm = _confirm_url(page, file_id)
    if confirm is None:
        raise ShareUnavailable(_describe_interstitial(page, file_id))

    response = _open(confirm)
    if _is_interstitial(response):
        page = response.read()
        response.close()
        raise ShareUnavailable(_describe_interstitial(page, file_id))
    return response, response.read(READ_SIZE)


def fetch_bytes(file_id: str, *, max_bytes: int | None = None) -> bytes:
    """Download a small public file whole — used for the manifest itself."""
    try:
        response, first = _open_public(file_id)
        with response:
            data = first + response.read()
        if max_bytes is not None:
            data = data[:max_bytes]
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 404):
            raise ShareUnavailable(
                "that share is no longer available — it may have been "
                "withdrawn, or the file deleted"
            ) from exc
        raise ShareUnavailable(f"could not reach the share ({exc.code})") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise ShareUnavailable(f"could not reach Google: {exc}") from exc
    return data


def load_manifest(manifest_id: str, key: bytes) -> Manifest | FolderManifest:
    """Fetch and decrypt the manifest a link points at.

    Either kind. A link for a file and a link for a folder are the same shape
    on purpose, so the recipient pastes one thing and the manifest's own
    version says what it turned out to be.
    """
    return unseal_any(fetch_bytes(manifest_id), key)


def _fetch_part(part: Part, fd: int, offset: int, should_stop) -> int:
    """Stream one piece to `offset`, verifying it; return bytes written."""
    digest = hashlib.md5()
    written = 0

    try:
        response, block = _open_public(part.drive_file_id)
        with response:
            while block:
                pwrite(fd, block, offset + written)
                digest.update(block)
                written += len(block)
                if should_stop is not None and should_stop():
                    return written
                block = response.read(READ_SIZE)
    except urllib.error.HTTPError as exc:
        raise ShareUnavailable(
            f"a piece of this file is no longer available ({exc.code})"
        ) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise ShareUnavailable(f"a piece could not be fetched: {exc}") from exc

    if should_stop is not None and should_stop():
        return written

    if written != part.size_bytes:
        raise PieceCorrupt(
            f"a piece arrived {written} bytes long, expected {part.size_bytes}"
        )
    if part.md5 and digest.hexdigest() != part.md5:
        raise PieceCorrupt("a piece did not match its checksum")
    return written


def download_shared(
    manifest: Manifest,
    dest: str | Path,
    *,
    streams: int | None = None,
    should_stop: Callable[[], bool] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> Path:
    """Rebuild a shared file at `dest`, verifying every piece and the whole.

    Like an ordinary download, the output is built in a sibling part file and
    moved into place only once the whole-file checksum passes, so `dest` never
    holds partial or unverified data.
    """
    dest = Path(dest)
    part_path = dest.with_name(dest.name + ".gstore-part")
    workers = max(1, min(MAX_STREAMS, streams or stream_count()))

    offsets, running = [], 0
    for piece in manifest.parts:
        offsets.append(running)
        running += piece.size_bytes

    fd = open_binary(part_path, os.O_RDWR | os.O_CREAT)
    done_bytes = 0
    try:
        os.ftruncate(fd, manifest.size_bytes)

        with ThreadPoolExecutor(max_workers=min(workers, len(manifest.parts))) as pool:
            futures = {
                pool.submit(_fetch_part, piece, fd, offset, should_stop): piece
                for piece, offset in zip(manifest.parts, offsets)
            }
            for future in as_completed(futures):
                done_bytes += future.result()
                if on_progress is not None:
                    on_progress(done_bytes, manifest.size_bytes)

        if should_stop is not None and should_stop():
            raise ShareUnavailable("the download was cancelled")

        if manifest.md5:
            if _file_md5(fd, manifest.size_bytes) != manifest.md5:
                raise PieceCorrupt(
                    "the rebuilt file does not match the sender's checksum"
                )
    finally:
        os.close(fd)

    os.replace(part_path, dest)
    log.info("rebuilt %r from %d piece(s)", dest.name, len(manifest.parts))
    return dest


def _file_md5(fd: int, size: int) -> str:
    """Hash the rebuilt file through the portable shim.

    Via positional_io, not os.pread: there is no os.pread on Windows, and
    reaching for it directly is what broke the build three times over.
    """
    digest = hashlib.md5()
    offset = 0
    while offset < size:
        block = pread(fd, min(READ_SIZE, size - offset), offset)
        if not block:
            break
        digest.update(block)
        offset += len(block)
    return digest.hexdigest()


def _safe_destination(root: Path, entry_path: str) -> Path:
    """Where `entry_path` lands under `root`, refusing anything outside it.

    The path was already checked when the manifest was parsed, so reaching a
    rejection here should be impossible. It is checked again anyway, against
    the *resolved* path this time: the parse-time check reasons about the
    string, and this one asks the filesystem where that string actually
    leads. They can disagree -- a symlink already sitting in the download
    directory is enough -- and the cost of being wrong is a write outside the
    folder the user chose.
    """
    root = root.resolve()
    target = (root / entry_path).resolve()
    if target != root and root not in target.parents:
        raise ShareUnavailable(
            f"the share names a file outside the chosen folder: {entry_path!r}"
        )
    return target


def download_shared_folder(
    manifest: FolderManifest,
    dest_dir: str | Path,
    *,
    streams: int | None = None,
    should_stop: Callable[[], bool] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    on_file: Callable[[str, int, int], None] | None = None,
) -> Path:
    """Rebuild a shared folder under `dest_dir`; return the folder created.

    The folder itself is created from the manifest's name, so the recipient
    picks where it goes and not what it is called.

    Pieces are fetched on one pool shared across every file rather than a
    pool per file. A folder is usually either many small files or a few large
    ones, and a per-file pool is wrong for both: it serialises the first case
    and over-subscribes the second. One flat queue of pieces is right for
    both, and makes the byte progress a single honest number.

    `on_file` reports completed files as (path, index, total) so a caller can
    say "41 of 282" alongside the bytes.
    """
    dest_dir = Path(dest_dir)
    root = _unclaimed_folder(dest_dir, _safe_folder_name(manifest.name))
    root.mkdir(parents=True)

    workers = max(1, min(MAX_STREAMS, streams or stream_count()))
    total_bytes = manifest.size_bytes
    done_bytes = 0
    completed = 0

    for batch_start in range(0, len(manifest.entries), FOLDER_BATCH):
        if should_stop is not None and should_stop():
            raise ShareUnavailable("the download was cancelled")

        batch = manifest.entries[batch_start:batch_start + FOLDER_BATCH]
        open_files: dict[str, tuple[int, Path, Path, Entry]] = {}
        jobs: list[tuple[Entry, Part, int, int]] = []

        try:
            for entry in batch:
                final = _safe_destination(root, entry.path)
                final.parent.mkdir(parents=True, exist_ok=True)
                part_path = final.with_name(final.name + ".gstore-part")
                fd = open_binary(part_path, os.O_RDWR | os.O_CREAT)
                os.ftruncate(fd, entry.size_bytes)
                open_files[entry.path] = (fd, part_path, final, entry)

                offset = 0
                for piece in entry.parts:
                    jobs.append((entry, piece, fd, offset))
                    offset += piece.size_bytes

            with ThreadPoolExecutor(
                max_workers=min(workers, max(1, len(jobs)))
            ) as pool:
                futures = {
                    pool.submit(_fetch_part, piece, fd, offset, should_stop):
                        entry.path
                    for entry, piece, fd, offset in jobs
                }
                for future in as_completed(futures):
                    done_bytes += future.result()
                    if on_progress is not None:
                        on_progress(done_bytes, total_bytes)

            if should_stop is not None and should_stop():
                raise ShareUnavailable("the download was cancelled")

            # Verify and land each file only once all of its pieces are in.
            for path, (fd, part_path, final, entry) in open_files.items():
                if entry.md5 and _file_md5(fd, entry.size_bytes) != entry.md5:
                    raise PieceCorrupt(
                        f"the rebuilt file does not match the sender's "
                        f"checksum: {path}"
                    )
                os.close(fd)
                open_files[path] = (-1, part_path, final, entry)
                os.replace(part_path, final)
                completed += 1
                if on_file is not None:
                    on_file(path, completed, manifest.file_count)
        finally:
            for fd, part_path, _final, _entry in open_files.values():
                if fd != -1:
                    os.close(fd)
                    # A part file left behind is unverified data under a name
                    # that looks like the real thing's neighbour; clear it.
                    part_path.unlink(missing_ok=True)

    log.info(
        "rebuilt folder %r: %d file(s), %d piece(s)",
        root.name, manifest.file_count, manifest.part_count,
    )
    return root


def _unclaimed_folder(parent: Path, name: str) -> Path:
    """A path under `parent` that does not exist yet.

    Nothing a share writes may land on top of something the recipient already
    has. They choose a directory, not a filename, so unlike a single-file
    download there is no save dialog to ask them about a collision -- and a
    folder share can carry hundreds of files, so asking per file is not an
    option either. Merging into an existing tree is worse still: it silently
    replaces the recipient's own work with a stranger's copy under the same
    name, which is precisely what this avoids.

    So a share that would collide takes the next free name instead, the way a
    browser handles a second download. The recipient ends up with both, and
    nothing of theirs is touched.
    """
    candidate = parent / name
    if not candidate.exists():
        return candidate
    for suffix in range(2, 1000):
        candidate = parent / f"{name} ({suffix})"
        if not candidate.exists():
            return candidate
    raise ShareUnavailable(
        f"there are already too many folders called {name!r} here; move some "
        "of them before downloading another"
    )


def _safe_folder_name(name: str) -> str:
    """A single directory name taken from a manifest, made safe to create.

    Unlike an entry path this is one segment and is never joined, so it is
    cleaned rather than refused: the sender's folder name is cosmetic, and
    failing a whole share over a colon in it would be absurd.
    """
    cleaned = "".join(
        "_" if c in '<>:"/\\|?*' or ord(c) < 32 else c for c in name
    ).strip(" .")
    return cleaned or "Shared folder"
