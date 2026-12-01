"""Tests for reading a shared file back without any credentials.

This path has no OAuth, no googleapiclient and no retry wrapper underneath
it — just HTTP — so the checks it does itself are the only ones there are.
The important ones are about *bad* responses: an unauthenticated Drive
endpoint answers trouble with an HTML page and a 200, so "50 MB of HTML" is
a real thing that can land in the middle of a file.

The network is faked at :func:`gstore.share.fetch._open`, the one seam, with
an in-memory {file_id: bytes} store.
"""

from __future__ import annotations

import hashlib
import urllib.error
from urllib.parse import parse_qs, urlsplit

import pytest

from gstore.share import fetch as fetch_mod
from gstore.share.fetch import PieceCorrupt, ShareUnavailable, download_shared
from gstore.share.manifest import Manifest, Part


def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


class FakeResponse:
    """Drive's answer, headers included.

    The headers are the point. An earlier version of this double had none,
    so it could not tell a served file from one of Drive's own pages -- and
    neither could the code, which sniffed the first byte instead and broke
    every shared .html and .svg. A double that cannot express the real
    signal cannot catch a bug in reading it.
    """

    def __init__(self, payload: bytes, *, headers: dict | None = None):
        self._payload, self._pos = payload, 0
        self.headers = headers if headers is not None else {
            "Content-Type": "application/octet-stream",
            "Content-Disposition": 'attachment; filename="f"',
        }

    def read(self, size=None):
        if size is None:
            block, self._pos = self._payload[self._pos:], len(self._payload)
            return block
        block = self._payload[self._pos : self._pos + size]
        self._pos += len(block)
        return block

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


# What Drive actually serves for a file too big for it to scan. Reduced from a
# real capture; the form is the part that matters.
SCAN_PAGE = (
    b'<!DOCTYPE html><html><head><title>Google Drive - Virus scan warning'
    b'</title></head><body><form id="download-form" action="'
    b'https://drive.usercontent.google.com/download" method="get">'
    b'<input type="hidden" name="id" value="FILEID">'
    b'<input type="hidden" name="export" value="download">'
    b'<input type="hidden" name="confirm" value="t">'
    b'<input type="hidden" name="uuid" value="abc-123">'
    b"</form></body></html>"
)


class FakeDrive:
    """Serves public files by id, and can be told to misbehave."""

    def __init__(self):
        self.store: dict[str, bytes] = {}
        self.status_for: dict[str, int] = {}
        self.requested: list[str] = []
        # ids that answer the first request with the scan page, as a file over
        # ~100 MB does
        self.needs_confirm: set[str] = set()
        self.confirm_urls: list[str] = []
        # ids Drive answers with one of its own pages rather than the file.
        # Keyed separately from `store` because what makes a response a page
        # is the headers, not the bytes -- storing HTML as a file's content
        # now means exactly that: a file whose content is HTML.
        self.serves_page: dict[str, bytes] = {}

    def add(self, file_id: str, payload: bytes) -> Part:
        self.store[file_id] = payload
        return Part(file_id, _md5(payload), len(payload))

    def open(self, url: str, *_, **__):
        query = parse_qs(urlsplit(url).query)
        file_id = query["id"][0]
        confirmed = "confirm" in query
        if confirmed:
            self.confirm_urls.append(url)
        else:
            self.requested.append(file_id)

        if file_id in self.status_for:
            raise urllib.error.HTTPError(url, self.status_for[file_id], "no", {}, None)
        if file_id not in self.store:
            raise urllib.error.HTTPError(url, 404, "not found", {}, None)
        if file_id in self.serves_page:
            return FakeResponse(
                self.serves_page[file_id],
                headers={"Content-Type": "text/html; charset=utf-8"},
            )
        if file_id in self.needs_confirm and not confirmed:
            return FakeResponse(
                SCAN_PAGE.replace(b"FILEID", file_id.encode()),
                headers={"Content-Type": "text/html; charset=utf-8"},
            )
        return FakeResponse(self.store[file_id])


@pytest.fixture
def drive(monkeypatch):
    fake = FakeDrive()
    monkeypatch.setattr(fetch_mod, "_open", fake.open)
    return fake


def _manifest(drive, pieces, *, name="shared.bin"):
    parts = [drive.add(f"id-{i}", payload) for i, payload in enumerate(pieces)]
    whole = b"".join(pieces)
    return Manifest(name, len(whole), _md5(whole), tuple(parts)), whole


# -- the happy path --------------------------------------------------------


def test_rebuilds_a_split_file_byte_for_byte(drive, tmp_path):
    manifest, whole = _manifest(drive, [b"A" * 4096, b"B" * 4096, b"C" * 1234])
    dest = tmp_path / "out.bin"
    download_shared(manifest, dest, streams=3)
    assert dest.read_bytes() == whole


def test_pieces_land_in_the_right_order_however_they_arrive(drive, tmp_path):
    # Several streams finish out of order; offsets, not arrival, decide layout.
    pieces = [bytes([i]) * 2048 for i in range(8)]
    manifest, whole = _manifest(drive, pieces)
    dest = tmp_path / "out.bin"
    download_shared(manifest, dest, streams=8)
    assert dest.read_bytes() == whole


def test_a_whole_file_share_is_just_one_piece(drive, tmp_path):
    manifest, whole = _manifest(drive, [b"only" * 1000])
    dest = tmp_path / "out.bin"
    download_shared(manifest, dest)
    assert dest.read_bytes() == whole


def test_progress_reaches_the_full_size(drive, tmp_path):
    manifest, whole = _manifest(drive, [b"x" * 1000, b"y" * 1000])
    seen = []
    download_shared(manifest, tmp_path / "out.bin", on_progress=lambda d, t: seen.append((d, t)))
    assert seen[-1] == (len(whole), len(whole))


def test_nothing_is_fetched_with_credentials(drive, tmp_path):
    # The point of the whole feature: the recipient has no account.
    manifest, _ = _manifest(drive, [b"z" * 512])
    download_shared(manifest, tmp_path / "out.bin")
    assert drive.requested == ["id-0"]


# -- the failure paths that matter ----------------------------------------


def test_a_piece_that_does_not_match_its_checksum_is_refused(drive, tmp_path):
    manifest, _ = _manifest(drive, [b"A" * 1024, b"B" * 1024])
    drive.store["id-1"] = b"C" * 1024          # right length, wrong bytes
    with pytest.raises(PieceCorrupt, match="checksum"):
        download_shared(manifest, tmp_path / "out.bin")


def test_a_short_piece_is_refused(drive, tmp_path):
    manifest, _ = _manifest(drive, [b"A" * 1024])
    drive.store["id-0"] = b"A" * 500
    with pytest.raises(PieceCorrupt, match="bytes long"):
        download_shared(manifest, tmp_path / "out.bin")


def test_an_html_page_served_instead_of_bytes_is_caught(drive, tmp_path):
    # Drive answers a withdrawn or rate-limited share with a 200 and a page.
    manifest, _ = _manifest(drive, [b"A" * 1024])
    drive.serves_page["id-0"] = b"<!doctype html><html>Quota exceeded</html>"
    with pytest.raises(ShareUnavailable, match="web page"):
        download_shared(manifest, tmp_path / "out.bin")


def test_a_file_whose_content_is_html_downloads_normally(drive, tmp_path):
    """The regression, end to end.

    An index.html is served with Content-Disposition like anything else. It
    used to be read as one of Drive's pages because its first byte is "<",
    and a shared folder of web projects failed on every page in it.
    """
    page = b"<!doctype html><html><body>my own site</body></html>"
    manifest, _ = _manifest(drive, [page])

    out = download_shared(manifest, tmp_path / "index.html")

    assert out.read_bytes() == page


def test_a_withdrawn_share_says_so_rather_than_showing_a_status_code(drive, tmp_path):
    manifest, _ = _manifest(drive, [b"A" * 1024])
    drive.status_for["id-0"] = 404
    with pytest.raises(ShareUnavailable, match="no longer available"):
        download_shared(manifest, tmp_path / "out.bin")


def test_a_rebuilt_file_that_fails_the_whole_file_check_is_refused(drive, tmp_path):
    # Every piece passes its own checksum, but the manifest's total is wrong:
    # the one case per-piece hashes cannot catch.
    manifest, _ = _manifest(drive, [b"A" * 1024, b"B" * 1024])
    manifest = Manifest(manifest.name, manifest.size_bytes, "0" * 32, manifest.parts)
    with pytest.raises(PieceCorrupt, match="sender's checksum"):
        download_shared(manifest, tmp_path / "out.bin")


@pytest.mark.parametrize(
    "break_it",
    [
        lambda d: d.store.__setitem__("id-1", b"C" * 1024),
        lambda d: d.status_for.__setitem__("id-1", 403),
    ],
    ids=["corrupt-piece", "piece-unavailable"],
)
def test_the_destination_never_appears_unless_everything_verified(drive, tmp_path, break_it):
    manifest, _ = _manifest(drive, [b"A" * 1024, b"B" * 1024])
    break_it(drive)
    dest = tmp_path / "out.bin"
    with pytest.raises(ShareUnavailable):
        download_shared(manifest, dest)
    assert not dest.exists(), "a failed share must not leave a half-written file"


def test_cancelling_leaves_the_destination_alone(drive, tmp_path):
    manifest, _ = _manifest(drive, [b"A" * 1024, b"B" * 1024])
    dest = tmp_path / "out.bin"
    with pytest.raises(ShareUnavailable, match="cancelled"):
        download_shared(manifest, dest, should_stop=lambda: True)
    assert not dest.exists()


# -- configuration ---------------------------------------------------------


def test_stream_count_defaults_and_clamps(monkeypatch):
    monkeypatch.delenv(fetch_mod.STREAMS_ENV, raising=False)
    assert fetch_mod.stream_count() == fetch_mod.DEFAULT_STREAMS
    for raw, expected in [("1", 1), ("8", 8), ("999", fetch_mod.MAX_STREAMS), ("0", 1)]:
        monkeypatch.setenv(fetch_mod.STREAMS_ENV, raw)
        assert fetch_mod.stream_count() == expected


def test_a_nonsense_stream_count_falls_back_instead_of_crashing(monkeypatch):
    monkeypatch.setenv(fetch_mod.STREAMS_ENV, "lots")
    assert fetch_mod.stream_count() == fetch_mod.DEFAULT_STREAMS


# -- Drive's virus-scan interstitial ---------------------------------------


def test_a_file_too_big_to_scan_is_fetched_through_the_confirm_page(drive, tmp_path):
    """Over ~100 MB Drive serves a warning page instead of the bytes.

    Chunked pieces are 50 MB and never see it, but a file that fits in one
    account is stored whole at any size — so this broke sharing a 130 MB file
    while a 60 MB one worked.
    """
    manifest, whole = _manifest(drive, [b"A" * 4096])
    drive.needs_confirm.add("id-0")

    dest = tmp_path / "out.bin"
    download_shared(manifest, dest)

    assert dest.read_bytes() == whole
    assert drive.confirm_urls, "the confirm form was never followed"


def test_the_confirm_request_carries_what_the_page_asked_for(drive, tmp_path):
    manifest, _ = _manifest(drive, [b"A" * 4096])
    drive.needs_confirm.add("id-0")
    download_shared(manifest, tmp_path / "out.bin")

    url = drive.confirm_urls[0]
    assert "confirm=t" in url
    assert "uuid=abc-123" in url, "the page's uuid must be echoed back"
    assert "id=id-0" in url


def test_the_manifest_is_also_fetched_through_the_confirm_page(drive):
    # A manifest is only kilobytes so it will not normally hit this, but the
    # two fetch paths must not diverge.
    from gstore.share.fetch import fetch_bytes

    drive.add("tiny", b"payload")
    drive.needs_confirm.add("tiny")
    assert fetch_bytes("tiny") == b"payload"


def test_html_with_no_confirm_form_is_still_reported_as_unavailable(drive, tmp_path):
    # A withdrawn share returns a page too, but not one that can be stepped past.
    manifest, _ = _manifest(drive, [b"A" * 1024])
    drive.serves_page["id-0"] = (
        b"<!DOCTYPE html><html>Sorry, this file is unavailable</html>"
    )
    with pytest.raises(ShareUnavailable, match="web page"):
        download_shared(manifest, tmp_path / "out.bin")


def test_a_confirm_that_still_returns_a_page_is_not_retried_forever(drive, tmp_path):
    manifest, _ = _manifest(drive, [b"A" * 1024])
    drive.needs_confirm.add("id-0")
    # Confirming leads to the same page again rather than to the bytes.
    drive.serves_page["id-0"] = SCAN_PAGE.replace(b"FILEID", b"id-0")
    with pytest.raises(ShareUnavailable, match="web page"):
        download_shared(manifest, tmp_path / "out.bin")


# -- what Drive's interstitial actually means --------------------------------
#
# When Drive serves HTML with no confirm form, the first version of this code
# discarded the page and reported "the share may have been withdrawn, or
# temporarily rate limited" -- two unrelated problems, one sentence, and no
# record of which had happened. A user hit it and there was nothing to
# diagnose from. The page is the only evidence; it is now read and kept.

from gstore.share.fetch import _describe_interstitial, _page_title  # noqa: E402


def test_the_download_cap_is_named_as_itself():
    page = (
        b"<html><title>Google Drive - Quota exceeded</title>Sorry, you can't "
        b"view or download this file at this time. Too many users have viewed "
        b"or downloaded this file recently."
    )

    message = _describe_interstitial(page, "fid")

    assert "too many people have downloaded it" in message
    assert "clears by itself" in message
    # The important reassurance: nothing is broken and nothing need be redone.
    assert "The link still works." in message


def test_a_sign_in_page_means_it_is_no_longer_public():
    page = b"<html><title>Google Drive</title>Sign in to continue"

    message = _describe_interstitial(page, "fid")

    assert "no longer public" in message
    assert "Share it again" in message


def test_an_unrecognised_page_says_so_rather_than_guessing():
    """Google's wording changes; a wrong confident answer is worse."""
    message = _describe_interstitial(b"<html><title>New thing</title>", "fid")

    assert "may" in message
    assert "log" in message


def test_the_page_is_logged_so_there_is_something_to_diagnose_from(caplog):
    with caplog.at_level("WARNING"):
        _describe_interstitial(b"<html><title>Mystery</title>body", "abc123")

    logged = caplog.text
    assert "abc123" in logged
    assert "Mystery" in logged


def test_a_title_is_pulled_out_when_there_is_one():
    assert _page_title(b"<html><title> Spaced </title>") == "Spaced"
    assert _page_title(b"<html>no title here</html>") == ""


# -- telling Drive's page apart from the user's own HTML --------------------
#
# This decided by sniffing the first byte: anything starting with "<" was
# taken for one of Drive's interstitials. That is true of Drive's pages and
# equally true of the user's own .html, .svg and .xml files. A real shared
# folder of web projects failed on every index.html and every icon in it,
# reporting "Google returned a web page instead of the file" -- when the file
# *was* a web page. Headers decide now, because they describe what Drive
# chose to send rather than what the bytes happen to look like.

from gstore.share.fetch import _is_interstitial  # noqa: E402


class _Response:
    def __init__(self, **headers):
        self.headers = headers


def test_a_real_download_is_never_an_interstitial():
    assert not _is_interstitial(_Response(
        **{"Content-Disposition": 'attachment; filename="index.html"',
           "Content-Type": "application/octet-stream"}
    ))


def test_an_html_file_the_user_shared_is_not_an_interstitial():
    """The regression: the file is HTML, the response is still a download."""
    assert not _is_interstitial(_Response(
        **{"Content-Disposition": 'attachment; filename="page.html"',
           "Content-Type": "text/html; charset=utf-8"}
    ))


def test_an_svg_the_user_shared_is_not_an_interstitial():
    assert not _is_interstitial(_Response(
        **{"Content-Disposition": 'attachment; filename="icon.svg"',
           "Content-Type": "image/svg+xml"}
    ))


def test_drives_own_page_is_an_interstitial():
    """No Content-Disposition, served as html: Drive is talking, not sending."""
    assert _is_interstitial(
        _Response(**{"Content-Type": "text/html; charset=utf-8"})
    )


def test_a_plain_binary_response_is_not_an_interstitial():
    assert not _is_interstitial(
        _Response(**{"Content-Type": "application/octet-stream"})
    )


def test_a_response_with_no_headers_at_all_is_not_an_interstitial():
    """Unknown is not evidence of a page; treat it as the file and let the
    checksum catch a genuine problem."""
    assert not _is_interstitial(_Response())


def test_content_is_never_consulted():
    """The point of the fix, stated as a test: bytes do not decide."""
    page_like = _Response(**{"Content-Disposition": "attachment",
                             "Content-Type": "text/html"})
    assert not _is_interstitial(page_like)
