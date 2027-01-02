"""Reading and listening: the entries proxy, the reader page, saving progress, bookmarks, the
Library's "Continue" list and the book page's Read and Listen, against a real server (the
m3-progress branch) with books built in code (tests/books.py)."""

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx2
import pytest
from nicegui.testing.user import User

from echobook_web.api import EchoBookApi, Progress, ProgressConflict
from echobook_web.media import entry_path, entry_type
from echobook_web.pages.reader import EPUB_SANDBOX, chapters, locator_text

from . import books
from .test_library import BOB_PASSWORD, Library, add_book, anonymous_browser, bob, library
from .test_pages import notified, sign_in

__all__ = ["anonymous_browser", "bob", "library"]  # fixtures used here


async def epub_book(api: EchoBookApi, library: Library) -> tuple[uuid.UUID, uuid.UUID]:
    book_id = await add_book(api, library.repo.id, [("frankenstein.epub", books.overlay_epub())])
    book = await api.book(book_id)
    return book_id, next(f.id for f in book.files if f.format == "epub")


def entry(book_id: uuid.UUID, file_id: uuid.UUID, path: str) -> str:
    return f"/media/books/{book_id}/files/{file_id}/entries/{path}"


def fire(web: User, event: str, payload: dict[str, Any]) -> None:
    """As if the browser's reader emitted a NiceGUI event (emitEvent)."""
    client = web.client
    assert client is not None
    layout = client.layout
    wanted = "".join(p if i == 0 else p.capitalize() for i, p in enumerate(event.split("-")))
    listeners = [li for li in layout._event_listeners.values() if li.type in (event, wanted)]
    assert listeners, f"nothing listens for {event}"
    with client:
        for listener in listeners:
            layout._handle_event({"listener_id": listener.id, "args": payload})


async def eventually(check: Any, what: str) -> None:
    for _ in range(200):
        if await check():
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


# -- units -------------------------------------------------------------------------------------


def test_entry_types_and_paths() -> None:
    assert entry_type("image/png") == "image/png"
    assert entry_type("audio/mpeg") == "audio/mpeg"
    assert entry_type("application/vnd.ms-opentype") == "font/otf"
    assert entry_type("font/woff2") == "font/woff2"
    for unsafe in (
        "application/xhtml+xml",
        "text/html",
        "text/css",
        "image/svg+xml",
        "application/javascript",
        "text/javascript",
        "application/smil+xml",
    ):
        assert entry_type(unsafe) == "application/octet-stream", unsafe
    assert entry_path("OEBPS/text/ch 1.xhtml") == "OEBPS/text/ch%201.xhtml"
    assert entry_path("OEBPS/a#b?.jpg") == "OEBPS/a%23b%3F.jpg"
    for bad in ("", "/etc/passwd", "a/../b", "../a", "a//b", "a/./b", "a\\b", "a\x00b", "x" * 2000):
        assert entry_path(bad) is None, bad


NOW = datetime(2026, 1, 1, tzinfo=UTC)


def test_read_and_listen_fractions_with_and_without_the_server_fields() -> None:
    def progress(**fields: Any) -> Progress:
        return Progress.model_validate({"book_id": uuid.uuid4(), "updated_at": NOW, **fields})

    epub = {"type": "epub", "href": "a.xhtml", "progression": 0, "total_progression": 0.4}
    audio = {"type": "audio", "file_id": str(uuid.uuid4()), "ms": 1000}
    # Older servers: from percent and the locator's type, and the audio position.
    assert progress(locator=epub, percent=0.4).fractions() == (0.4, None)
    assert progress(locator=audio, percent=0.2).fractions() == (None, 0.2)
    assert progress(locator=epub, percent=0.4, audio_total_seconds=30).fractions(60_000) == (
        0.4,
        0.5,
    )
    # Newer servers say: both kept, whichever moved last.
    both = progress(locator=audio, percent=0.2, read_fraction=0.7, listen_fraction=0.25)
    assert both.fractions() == (0.7, 0.25)
    assert progress().fractions() == (None, None)


def test_chapters_match_the_browser_timeline() -> None:
    files = [
        {
            "file_id": "a",
            "duration_ms": 10000,
            "name": "1.mp3",
            "chapters": [{"start": 6, "title": "B"}, {"start": 0, "title": "A"}],
        },
        {"file_id": "b", "duration_ms": 5000, "name": "2.mp3", "chapters": []},
    ]
    assert [(c["title"], c["start_ms"]) for c in chapters(files)] == [
        ("A", 0),
        ("B", 6000),
        ("2.mp3", 10000),
    ]
    assert chapters(files[1:]) == []
    assert locator_text({"type": "audio", "ms": 65000}) == "1:05"
    assert locator_text({"type": "comic", "page": 4}) == "Page 4"
    assert locator_text({"type": "epub", "total_progression": 0.256}) == "26%"
    assert locator_text(None) == ""


# -- the entries proxy -------------------------------------------------------------------------


async def test_entries_go_through_the_session_and_never_run(
    web: User, library: Library, bob: EchoBookApi, anonymous_browser: httpx2.AsyncClient
) -> None:
    """A chapter with <script> comes back as an inert download under a sandbox CSP (so it can't
    run even if opened directly); the reader shows it in a frame without allow-scripts."""
    api = library.admin
    book_id, file_id = await epub_book(api, library)
    await sign_in(web)

    chapter = await web.http_client.get(entry(book_id, file_id, "OEBPS/text/ch1.xhtml"))
    assert chapter.status_code == 200
    assert b"<script>" in chapter.content  # passed on as bytes, never as a page
    assert chapter.headers["content-type"] == "application/octet-stream"
    assert chapter.headers["content-disposition"].startswith("attachment;")
    assert chapter.headers["x-content-type-options"] == "nosniff"
    csp = chapter.headers["content-security-policy"]
    assert "sandbox" in csp and "default-src 'none'" in csp
    assert chapter.headers["cross-origin-resource-policy"] == "same-origin"
    for path in ("OEBPS/scripts/evil.js", "OEBPS/styles/book.css", "OEBPS/smil/ch1.smil"):
        answer = await web.http_client.get(entry(book_id, file_id, path))
        assert answer.status_code == 200, path
        assert answer.headers["content-type"] == "application/octet-stream", path
        assert "sandbox" in answer.headers["content-security-policy"], path

    image = await web.http_client.get(entry(book_id, file_id, "OEBPS/images/plate.png"))
    assert image.status_code == 200 and image.content == books.png()
    assert image.headers["content-type"] == "image/png"
    assert image.headers["content-disposition"].startswith("inline;")
    clip = await web.http_client.get(
        entry(book_id, file_id, "OEBPS/audio/ch1.mp3"), headers={"Range": "bytes=0-99"}
    )
    assert clip.status_code == 206 and len(clip.content) == 100
    assert clip.headers["content-type"] == "audio/mpeg"

    assert (
        await web.http_client.get(entry(book_id, file_id, "OEBPS/nope.xhtml"))
    ).status_code == 404
    escape = await web.http_client.get(entry(book_id, file_id, "OEBPS/%2E%2E/%2E%2E/etc/passwd"))
    assert escape.status_code == 400
    assert (await web.http_client.get(entry(book_id, file_id, "OEBPS//x"))).status_code == 400

    # No session: nothing. Another user: that user's own token, which can't see the book.
    url = entry(book_id, file_id, "OEBPS/text/ch1.xhtml")
    assert (await anonymous_browser.get(url)).status_code == 401
    web.find(marker="sign-out").click()
    await web.should_see("Username or email", retries=50)
    await sign_in(web, "bob", BOB_PASSWORD, expect="Welcome, Bob")
    assert (await web.http_client.get(url)).status_code == 404


async def test_reader_page_shows_an_epub_in_a_frame_that_cannot_run_scripts(
    web: User, library: Library
) -> None:
    api = library.admin
    book_id, file_id = await epub_book(api, library)
    await sign_in(web)
    await web.open(f"/read/{book_id}")
    await web.should_see(marker="reader-title")
    await web.should_see("Frankenstein")
    frame = next(iter(web.find(marker="epub-frame").elements))
    assert frame.tag == "iframe"
    assert frame.props["sandbox"] == EPUB_SANDBOX == "allow-same-origin"
    assert "allow-scripts" not in str(frame.props)
    assert frame.props["referrerpolicy"] == "no-referrer"
    await web.should_see(marker="add-highlight")
    await web.should_see(marker="reader-settings")
    # Narrated (Media Overlays): the audio bar is there, with read-along settings.
    await web.should_see(marker="player")
    await web.should_see(marker="follow")

    # The server's sync map has what the browser's read-along needs (see static/reader/core.js).
    sync = await api.sync_map(book_id)
    assert sync is not None
    first = sync["anchors"][0]
    assert first["audio"]["file_id"] == str(file_id)
    assert first["audio"]["entry"] == "OEBPS/audio/ch1.mp3"
    assert first["audio"]["ms"] == 0
    assert first["text"]["href"] == "OEBPS/text/ch1.xhtml"
    assert first["text"]["fragment"] == "s1"
    assert [a["text"]["fragment"] for a in sync["anchors"]] == ["s1", "s2", "s1", "s2"]


async def test_pdfjs_support_files_are_served_locally(web: User) -> None:
    """pdf.js loads CJK maps, fonts, the JPEG 2000 decoder and the CMYK profile from here."""
    for path in (
        "pdf.min.mjs",
        "cmaps/UniJIS-UTF16-H.bcmap",
        "standard_fonts/FoxitSerif.pfb",
        "wasm/openjpeg.wasm",
        "wasm/openjpeg_nowasm_fallback.js",
        "iccs/CGATS001Compat-v2-micro.icc",
    ):
        answer = await web.http_client.get(f"/static/echobook/vendor/pdfjs/{path}")
        assert answer.status_code == 200, path
        assert answer.content, path


async def test_reader_pages_for_comics_pdfs_and_audio(web: User, library: Library) -> None:
    api, repo = library.admin, library.repo
    comic = await add_book(api, repo.id, [("nemo.cbz", books.cbz(pages=5))])
    pdf = await add_book(api, repo.id, [("growth.pdf", books.pdf())])
    hobbit = await add_book(
        api, repo.id, [("Hobbit/01.mp3", books.mp3(100)), ("Hobbit/02.mp3", books.mp3(120))]
    )
    comic_file = (await api.book(comic)).files[0]
    pages = await api.comic_pages(comic, comic_file.id)
    assert [p.path for p in pages] == [f"page{n}.png" for n in range(1, 6)]  # natural order
    await sign_in(web)

    await web.open(f"/read/{comic}")
    await web.should_see(marker="reader-content")
    await web.should_see(marker="spread")
    await web.should_see(marker="rtl")
    await web.should_not_see(marker="player")
    await web.should_not_see(marker="epub-frame")

    await web.open(f"/read/{pdf}")
    await web.should_see(marker="reader-content")
    await web.should_see(marker="fit")
    await web.should_not_see(marker="add-highlight")

    await web.open(f"/read/{hobbit}?mode=listen")
    await web.should_see(marker="player")
    await web.should_see(marker="speed")
    await web.should_see(marker="sleep")
    await web.should_see("An Unexpected Party")
    await web.should_not_see(marker="reader-settings")

    await web.open(f"/read/{uuid.uuid4()}")
    await web.should_see("This book doesn't exist")


# -- progress ----------------------------------------------------------------------------------


async def test_progress_is_saved_through_the_session_with_stale_writes_refused(
    web: User, library: Library, anonymous_browser: httpx2.AsyncClient
) -> None:
    api = library.admin
    book_id, file_id = await epub_book(api, library)
    await sign_in(web)
    url = f"/reading/books/{book_id}/progress"
    headers = {"X-EchoBook-Reader": "1"}
    locator = {"type": "epub", "href": "OEBPS/text/ch2.xhtml", "progression": 0.5, "char": 40}
    body = {"file_id": str(file_id), "locator": locator, "percent": 0.75, "base_updated_at": None}

    assert (await web.http_client.get(url)).json() is None  # not started
    assert (await web.http_client.put(url, json=body)).status_code == 403  # no header
    assert (await anonymous_browser.put(url, json=body, headers=headers)).status_code == 401
    big = {**body, "locator": {**locator, "pad": "x" * 20_000}}
    assert (await web.http_client.put(url, json=big, headers=headers)).status_code == 413
    bad = await web.http_client.put(url, content=b"{nope", headers=headers)
    assert bad.status_code == 422
    wrong = await web.http_client.put(
        url, json={**body, "locator": {"type": "html"}}, headers=headers
    )
    assert wrong.status_code == 422

    saved = await web.http_client.put(url, json=body, headers=headers)
    assert saved.status_code == 200, saved.text
    first = saved.json()
    assert first["locator"]["char"] == 40 and first["percent"] == 0.75
    assert first["device_name"]  # the session's device, e.g. "Browser (web)"
    assert (await web.http_client.get(url)).json()["updated_at"] == first["updated_at"]

    # Another device moves on; this page, still on the old base, is refused with theirs.
    other = await api.save_progress(
        book_id,
        {
            "file_id": str(file_id),
            "locator": {"type": "epub", "href": "OEBPS/text/ch2.xhtml", "progression": 0.9},
            "percent": 0.95,
            "base_updated_at": first["updated_at"],
        },
    )
    stale = await web.http_client.put(
        url, json={**body, "base_updated_at": first["updated_at"]}, headers=headers
    )
    assert stale.status_code == 409
    current = stale.json()["current"]
    assert current["percent"] == 0.95
    assert current["device_name"] == "pytest"
    assert current["updated_at"] == other.updated_at.isoformat().replace("+00:00", "Z")
    with pytest.raises(ProgressConflict) as conflict:
        await api.save_progress(book_id, {**body, "base_updated_at": first["updated_at"]})
    assert conflict.value.current.percent == 0.95
    # Choosing "stay here": saved over theirs with their updated_at as the base.
    again = await web.http_client.put(
        url, json={**body, "base_updated_at": current["updated_at"]}, headers=headers
    )
    assert again.status_code == 200

    # The Library home offers to carry on.
    await web.open("/")
    await web.should_see(marker="continue")
    await web.should_see(marker=f"continue-{book_id}")
    await web.should_see(marker="progress-bars")

    # The X takes it off Continue, here and on every device, until there is new progress.
    web.find(marker=f"hide-{book_id}").click()
    await notified(web, "Hidden from Continue")
    await web.should_not_see(marker=f"continue-{book_id}")
    assert await api.continue_reading() == []
    await web.open("/")
    await web.should_see(marker="server-status")
    await web.should_not_see(marker=f"continue-{book_id}")
    progress = await api.progress(book_id)
    assert progress is not None and progress.hidden_at is not None


async def test_the_conflict_dialog_offers_both_places(web: User, library: Library) -> None:
    api = library.admin
    book_id, _ = await epub_book(api, library)
    await sign_in(web)
    await web.open(f"/read/{book_id}")
    await web.should_see(marker="reader-title")
    fire(
        web,
        "eb-conflict",
        {"device_name": "Pixel 8", "percent": 0.4, "locator": {"type": "pdf", "page": 12}},
    )
    await web.should_see(marker="conflict")
    await web.should_see("Pixel 8 saved a newer place in this book (Page 12)")
    await web.should_see(marker="stay-here")
    web.find(marker="continue-there").click()
    await web.should_not_see(marker="conflict")


# -- bookmarks and highlights ------------------------------------------------------------------


async def test_bookmarks_and_highlights_are_added_listed_and_deleted(
    web: User, library: Library
) -> None:
    api = library.admin
    book_id, file_id = await epub_book(api, library)
    await sign_in(web)
    await web.open(f"/read/{book_id}")
    await web.should_see(marker="bookmarks")
    await web.should_see("No bookmarks yet.")

    # The browser says where: a bookmark, then a highlight of selected text.
    fire(
        web,
        "eb-mark",
        {
            "kind": "bookmark",
            "file_id": str(file_id),
            "locator": {"type": "epub", "href": "OEBPS/text/ch1.xhtml", "total_progression": 0.25},
            "label": "Letter One",
        },
    )
    await notified(web, "Bookmark added")
    fire(
        web,
        "eb-mark",
        {
            "kind": "highlight",
            "file_id": str(file_id),
            "locator": {"type": "epub", "href": "OEBPS/text/ch1.xhtml", "char": 10},
            "end_locator": {"type": "epub", "href": "OEBPS/text/ch1.xhtml", "char": 30},
            "text": "rejoice to hear",
        },
    )
    await notified(web, "Highlight saved")
    fire(web, "eb-mark", {"kind": "bookmark", "locator": "not a locator"})  # ignored

    async def saved() -> bool:
        return len(await api.bookmarks(book_id)) == 2

    await eventually(saved, "two bookmarks")
    marks = await api.bookmarks(book_id)
    highlight = next(m for m in marks if m.kind == "highlight")
    assert highlight.end_locator == {"type": "epub", "href": "OEBPS/text/ch1.xhtml", "char": 30}
    assert highlight.text == "rejoice to hear"
    await web.should_see("Letter One")
    await web.should_see("rejoice to hear")
    await web.should_see("25%")

    web.find(marker=f"delete-mark-{highlight.id}").click()
    await notified(web, "Deleted")
    await web.should_not_see(marker=f"mark-{highlight.id}")
    assert [m.kind for m in await api.bookmarks(book_id)] == ["bookmark"]

    # Listening bookmarks on the book page.
    hobbit = await add_book(api, library.repo.id, [("Hobbit/01.mp3", books.mp3(100))], "Hobbit")
    await web.open(f"/books/{hobbit}")
    await web.should_see(marker="bookmark-audio")
    hobbit_file = (await api.book(hobbit)).files[0]
    fire(
        web,
        "eb-mark",
        {
            "kind": "bookmark",
            "file_id": str(hobbit_file.id),
            "locator": {"type": "audio", "file_id": str(hobbit_file.id), "ms": 1500},
            "label": "An Unexpected Party · 0:01",
        },
    )
    await notified(web, "Bookmark added")
    await web.should_see("An Unexpected Party · 0:01")
    (mark,) = await api.bookmarks(hobbit)
    assert mark.locator == {"type": "audio", "file_id": str(hobbit_file.id), "ms": 1500}


# -- the book page -----------------------------------------------------------------------------


async def test_book_page_read_and_listen(web: User, library: Library) -> None:
    api = library.admin
    book_id, _ = await epub_book(api, library)
    await sign_in(web)
    await web.open(f"/books/{book_id}")
    # Narrated EPUB: both, and the player (its audio is inside the EPUB).
    await web.should_see(marker="read")
    await web.should_see(marker="listen")
    await web.should_see(marker="player")
    await web.open(f"/read/{book_id}?mode=listen")
    await web.should_see(marker="reader-title")
    await web.should_see(marker="player")
