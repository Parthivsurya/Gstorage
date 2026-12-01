"""What a share link points at, and how a share link is spelled.

A 20 GB file is 409 pieces, and naming them costs about 26 KB — far past what
anyone can paste into a chat. So the list of pieces is itself uploaded to
Drive as a small file, and the link names *that*:

    https://gstore.iampkb.dev/s#<manifest-id>.<key>

Two deliberate choices in that URL.

**It is a fragment, after the ``#``.** Fragments are never sent in an HTTP
request, so the page at gstore.iampkb.dev — a static GitHub Pages site — never
learns which file is being shared, and neither does anyone logging its
traffic. The page exists only to tell someone without Gstore what to install.
That keeps the promise the privacy policy makes: no server of ours sees
anything.

**The manifest is encrypted, and the key lives only in the link.** Drive file
ids are unguessable in practice but they are not secrets, so the manifest is
sealed with a key that exists nowhere except the link text. Someone who
somehow reaches the manifest file without the link gets ciphertext, and the
ids of the pieces stay unknown.

The pieces themselves are world-readable to anyone holding their ids, which is
what makes an unauthenticated download possible at all. Encrypting the
manifest protects the ids; it does not pretend to protect the bytes. Anyone
you send the link to can read the file, and can pass that ability on.
"""

from __future__ import annotations

import base64
import json
import os
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

from cryptography.fernet import Fernet, InvalidToken

# Bumped only for a change the current reader cannot understand. A reader
# refuses a manifest newer than it knows rather than guessing.
#
# Version 1 describes one file and is still what a single-file share writes,
# deliberately: every Gstore since 0.1.3 can read it, and bumping it for all
# shares would break links for recipients on older builds who have no reason
# to be affected by a feature they are not using. A folder share writes
# version 2, which an older build refuses with a message telling the recipient
# to update -- the correct outcome, since it genuinely cannot rebuild a tree.
FORMAT_VERSION = 1
FOLDER_FORMAT_VERSION = 2

# Trailing slash deliberately: the server 301s /s to /s/, and while browsers
# do carry a fragment across a redirect, a share link is forwarded through
# chat apps and mail clients that rewrite URLs. Not depending on it costs one
# character.
SHARE_BASE_URL = "https://gstore.iampkb.dev/s/"

# Drive ids and urlsafe-base64 both draw from [A-Za-z0-9_-], so the separator
# has to come from outside that alphabet or the two halves cannot be told
# apart.
_SEP = "."


class InvalidLink(ValueError):
    """The text given is not a share link this build can read."""


class InvalidManifest(ValueError):
    """The manifest could not be decrypted, parsed, or understood."""


# -- entry paths -------------------------------------------------------------
#
# A folder manifest carries a relative path per file, and the recipient turns
# each one into a real path on their own disk. The manifest arrives from
# someone else over the network, so these strings are untrusted input on the
# most dangerous possible sink: a path that a program is about to write to.
#
# The attack is older than Gstore and has a name -- zip slip. A path of
# "../../../../.ssh/authorized_keys" in an archive, joined naively to a
# download directory, writes outside it. Absolute paths, Windows drive
# letters and UNC paths do the same thing more directly.
#
# Every path is therefore *checked and rejected*, never cleaned up and used.
# Silently rewriting a hostile path produces a file the recipient did not
# expect under a name they did not choose, which is its own bug; and no
# manifest Gstore writes can contain one, so a rejection only ever means
# something is wrong. The whole manifest is refused rather than the one entry,
# because a sender who put traversal in one path has forfeited the benefit of
# the doubt on the rest.

# Reserved device names on Windows. Opening one of these does not create a
# file; it talks to a device. They are reserved with any extension, and in
# any character case.
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{n}" for n in range(1, 10)),
    *(f"LPT{n}" for n in range(1, 10)),
}

# Characters Windows forbids outright. Checked on every platform so that a
# folder shared from Linux cannot produce a manifest no Windows recipient can
# receive -- and so the rejection happens at parse time, identically
# everywhere, rather than as a surprise mid-download on one platform.
_FORBIDDEN_CHARS = set('<>:"\\|?*') | {chr(c) for c in range(32)}

MAX_PATH_SEGMENTS = 64
MAX_PATH_LENGTH = 1024


def check_entry_path(path: str) -> str:
    """Return `path` if it is safe to join onto a download directory.

    Raises :class:`InvalidManifest` otherwise. Separators are POSIX in the
    wire format; the caller converts to the local flavour after this passes.
    """
    if not isinstance(path, str) or not path:
        raise InvalidManifest("a manifest entry has no path")
    if len(path) > MAX_PATH_LENGTH:
        raise InvalidManifest(
            f"a manifest entry path is longer than {MAX_PATH_LENGTH} characters"
        )
    if "\\" in path:
        # Backslash is a separator on Windows, so permitting it would let one
        # string mean two different trees on two platforms.
        raise InvalidManifest(
            f"a manifest entry path contains a backslash: {path!r}"
        )
    if path.startswith("/"):
        raise InvalidManifest(f"a manifest entry path is absolute: {path!r}")

    segments = path.split("/")
    if len(segments) > MAX_PATH_SEGMENTS:
        raise InvalidManifest(
            f"a manifest entry path is nested deeper than {MAX_PATH_SEGMENTS}"
        )

    for segment in segments:
        if segment in ("", ".", ".."):
            # "" catches a leading, trailing or doubled separator, which would
            # otherwise collapse and change what the path means.
            raise InvalidManifest(
                f"a manifest entry path is not a plain relative path: {path!r}"
            )
        if bad := _FORBIDDEN_CHARS.intersection(segment):
            shown = "".join(sorted(bad))
            raise InvalidManifest(
                f"a manifest entry path contains {shown!r}, which is not "
                f"allowed in a filename: {path!r}"
            )
        if segment != segment.rstrip(" ."):
            # Windows silently strips these, so "evil. " and "evil" are the
            # same file there -- a way to have two entries collide on one
            # platform and not another.
            raise InvalidManifest(
                f"a manifest entry path has a segment ending in a space or "
                f"dot: {path!r}"
            )
        if segment.split(".")[0].upper() in _WINDOWS_RESERVED:
            raise InvalidManifest(
                f"a manifest entry path uses the reserved name "
                f"{segment!r}: {path!r}"
            )
    return path


@dataclass(frozen=True)
class Part:
    """One piece of the file: a Drive id, and what should come back."""

    drive_file_id: str
    md5: str
    size_bytes: int


@dataclass(frozen=True)
class Manifest:
    """Everything needed to rebuild a shared file from public pieces."""

    name: str
    size_bytes: int
    md5: str | None
    parts: tuple[Part, ...]

    @property
    def is_split(self) -> bool:
        """True if the file was spread over several accounts."""
        return len(self.parts) > 1

    def to_json(self) -> bytes:
        """Serialise compactly.

        Parallel arrays rather than a list of objects: at 409 pieces,
        repeating the three keys costs more than the ids themselves.
        """
        doc = {
            "v": FORMAT_VERSION,
            "name": self.name,
            "size": self.size_bytes,
            "md5": self.md5,
            "ids": [p.drive_file_id for p in self.parts],
            "md5s": [p.md5 for p in self.parts],
            "sizes": [p.size_bytes for p in self.parts],
        }
        return json.dumps(doc, separators=(",", ":")).encode("utf-8")

    @classmethod
    def from_json(cls, raw: bytes) -> Manifest:
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise InvalidManifest(f"not readable as a manifest: {exc}") from exc

        if not isinstance(doc, dict):
            raise InvalidManifest("manifest is not an object")

        version = doc.get("v")
        if version != FORMAT_VERSION:
            # Forward compatibility is the recipient's problem, and guessing
            # is worse than saying so: a newer sender may have changed what
            # the fields mean.
            raise InvalidManifest(
                f"manifest format {version!r} is newer than this version of "
                f"Gstore understands (expected {FORMAT_VERSION}). Update Gstore."
            )

        try:
            ids = list(doc["ids"])
            md5s = list(doc["md5s"])
            sizes = [int(s) for s in doc["sizes"]]
            name = str(doc["name"])
            size_bytes = int(doc["size"])
        except (KeyError, TypeError, ValueError) as exc:
            raise InvalidManifest(f"manifest is missing or malformed: {exc}") from exc

        if not (len(ids) == len(md5s) == len(sizes)):
            raise InvalidManifest("manifest piece lists disagree in length")
        if not ids:
            raise InvalidManifest("manifest lists no pieces")

        total = sum(sizes)
        if total != size_bytes:
            raise InvalidManifest(
                f"manifest pieces total {total} bytes but the file is said to "
                f"be {size_bytes}"
            )

        parts = tuple(
            Part(drive_file_id=str(i), md5=str(m), size_bytes=int(s))
            for i, m, s in zip(ids, md5s, sizes)
        )
        return cls(name=name, size_bytes=size_bytes, md5=doc.get("md5"), parts=parts)

    def seal(self, key: bytes) -> bytes:
        """Encrypt for upload."""
        return Fernet(_fernet_key(key)).encrypt(self.to_json())

    @classmethod
    def unseal(cls, blob: bytes, key: bytes) -> Manifest:
        """Decrypt and parse what :meth:`seal` produced."""
        try:
            raw = Fernet(_fernet_key(key)).decrypt(blob)
        except (InvalidToken, ValueError) as exc:
            raise InvalidManifest(
                "the manifest could not be decrypted — the link may be "
                "truncated, mistyped, or for a different file"
            ) from exc
        return cls.from_json(raw)


@dataclass(frozen=True)
class Entry:
    """One file inside a shared folder, and where it belongs in the tree."""

    path: str
    size_bytes: int
    md5: str | None
    parts: tuple[Part, ...]

    @property
    def name(self) -> str:
        return self.path.rsplit("/", 1)[-1]


@dataclass(frozen=True)
class FolderManifest:
    """Everything needed to rebuild a shared folder from public pieces.

    The tree is carried entirely in the entries' paths. Nothing here records
    directories: a path of "src/util/io.py" implies both folders, and the
    receiver creates whatever is missing as it writes. That means arbitrary
    nesting costs nothing to describe, and an empty directory simply does not
    survive a share -- an acceptable trade for a format with no second kind of
    node to get wrong.
    """

    name: str
    entries: tuple[Entry, ...]

    @property
    def file_count(self) -> int:
        return len(self.entries)

    @property
    def part_count(self) -> int:
        return sum(len(e.parts) for e in self.entries)

    @property
    def size_bytes(self) -> int:
        return sum(e.size_bytes for e in self.entries)

    def to_json(self) -> bytes:
        doc = {
            "v": FOLDER_FORMAT_VERSION,
            "kind": "folder",
            "name": self.name,
            "entries": [
                {
                    "p": e.path,
                    "size": e.size_bytes,
                    "md5": e.md5,
                    "ids": [p.drive_file_id for p in e.parts],
                    "md5s": [p.md5 for p in e.parts],
                    "sizes": [p.size_bytes for p in e.parts],
                }
                for e in self.entries
            ],
        }
        return json.dumps(doc, separators=(",", ":")).encode("utf-8")

    @classmethod
    def from_json(cls, raw: bytes) -> FolderManifest:
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise InvalidManifest(f"not readable as a manifest: {exc}") from exc
        if not isinstance(doc, dict):
            raise InvalidManifest("manifest is not an object")

        version = doc.get("v")
        if version != FOLDER_FORMAT_VERSION:
            raise InvalidManifest(
                f"folder manifest format {version!r} is not one this version "
                f"of Gstore understands (expected {FOLDER_FORMAT_VERSION}). "
                "Update Gstore."
            )

        raw_entries = doc.get("entries")
        if not isinstance(raw_entries, list) or not raw_entries:
            raise InvalidManifest("folder manifest lists no files")

        entries: list[Entry] = []
        seen: set[str] = set()
        for item in raw_entries:
            if not isinstance(item, dict):
                raise InvalidManifest("a folder manifest entry is not an object")
            try:
                path = check_entry_path(str(item["p"]))
                ids = list(item["ids"])
                md5s = list(item["md5s"])
                sizes = [int(x) for x in item["sizes"]]
                size_bytes = int(item["size"])
            except (KeyError, TypeError, ValueError) as exc:
                raise InvalidManifest(
                    f"a folder manifest entry is missing or malformed: {exc}"
                ) from exc

            # Case-insensitive, because macOS and Windows both are: two
            # entries differing only in case would overwrite each other
            # there, and a receiver that silently drops one of a sender's
            # files is worse than one that refuses the share.
            folded = path.lower()
            if folded in seen:
                raise InvalidManifest(
                    f"the folder manifest lists {path!r} more than once"
                )
            seen.add(folded)

            if not (len(ids) == len(md5s) == len(sizes)):
                raise InvalidManifest(
                    f"piece lists for {path!r} disagree in length"
                )
            if not ids:
                raise InvalidManifest(f"{path!r} lists no pieces")
            total = sum(sizes)
            if total != size_bytes:
                raise InvalidManifest(
                    f"pieces for {path!r} total {total} bytes but the file is "
                    f"said to be {size_bytes}"
                )
            entries.append(
                Entry(
                    path=path,
                    size_bytes=size_bytes,
                    md5=item.get("md5"),
                    parts=tuple(
                        Part(drive_file_id=str(i), md5=str(m), size_bytes=int(z))
                        for i, m, z in zip(ids, md5s, sizes)
                    ),
                )
            )

        name = str(doc.get("name") or "Shared folder")
        return cls(name=name, entries=tuple(entries))

    def seal(self, key: bytes) -> bytes:
        return Fernet(_fernet_key(key)).encrypt(self.to_json())


def unseal_any(blob: bytes, key: bytes) -> Manifest | FolderManifest:
    """Decrypt a manifest of either kind and parse it.

    The version decides, so a recipient never has to be told in advance
    whether a link points at a file or a folder -- the link itself is the same
    shape either way.
    """
    try:
        raw = Fernet(_fernet_key(key)).decrypt(blob)
    except (InvalidToken, ValueError) as exc:
        raise InvalidManifest(
            "the manifest could not be decrypted — the link may be "
            "truncated, mistyped, or for a different file"
        ) from exc

    try:
        doc = json.loads(raw.decode("utf-8"))
        version = doc.get("v") if isinstance(doc, dict) else None
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InvalidManifest(f"not readable as a manifest: {exc}") from exc

    if version == FOLDER_FORMAT_VERSION:
        return FolderManifest.from_json(raw)
    return Manifest.from_json(raw)



def new_key() -> bytes:
    """A fresh 32-byte key for one share."""
    return os.urandom(32)


def _fernet_key(key: bytes) -> bytes:
    """Fernet wants urlsafe base64, the link carries raw bytes."""
    if len(key) != 32:
        raise ValueError(f"a share key is 32 bytes, got {len(key)}")
    return base64.urlsafe_b64encode(key)


def _b64(raw: bytes) -> str:
    """Unpadded urlsafe base64 — '=' in a URL fragment is noise."""
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def encode_link(manifest_id: str, key: bytes) -> str:
    """The URL to hand someone."""
    if not manifest_id:
        raise ValueError("a share link needs a manifest id")
    return f"{SHARE_BASE_URL}#{manifest_id}{_SEP}{_b64(key)}"


def decode_link(text: str) -> tuple[str, bytes]:
    """Pull the manifest id and key out of a pasted link.

    Deliberately forgiving about what arrives: people paste the whole URL,
    sometimes only the part after the ``#``, sometimes with a stray space or
    angle brackets from a chat client wrapping it.
    """
    candidate = text.strip().strip("<>").strip()
    if not candidate:
        raise InvalidLink("no link given")

    if "#" in candidate:
        candidate = candidate.split("#", 1)[1]
    elif "://" in candidate:
        # A URL with no fragment cannot carry a share; saying which half is
        # missing is more use than "invalid link".
        raise InvalidLink(
            "that link has no '#' part — the half after it is what identifies "
            "the file, and some apps drop it when a link is forwarded"
        )

    candidate = unquote(candidate.split("?", 1)[0]).strip().strip("/")

    if _SEP not in candidate:
        raise InvalidLink("that does not look like a Gstore share link")

    manifest_id, _, key_text = candidate.partition(_SEP)
    if not manifest_id or not key_text:
        raise InvalidLink("the share link is incomplete")

    try:
        key = _unb64(key_text)
    except (ValueError, TypeError) as exc:
        raise InvalidLink("the key in that link is not readable") from exc

    if len(key) != 32:
        raise InvalidLink("the key in that link is the wrong length — it looks truncated")

    return manifest_id, key


def looks_like_link(text: str) -> bool:
    """Cheap test for offering to open something the user pasted."""
    try:
        decode_link(text)
    except (InvalidLink, ValueError):
        return False
    return True
