# ruff: noqa: F811 (pytest fixtures imported from test_library)
"""Discover: public-domain catalogs through the API client, the /media cover route and the
pages, against a real server whose catalog sites are faked (see `CatalogSites` in conftest.py)."""

import asyncio
import time
import uuid
from urllib.parse import parse_qs, urlsplit

import httpx
import httpx2
import pytest
from nicegui.testing.user import User

from echobook_web.api import ApiError, CatalogFormat, EchoBookApi, _entry_path
from echobook_web.media import catalog_cover_url
from echobook_web.pages.discover import add_error_text, format_label, initials, is_web_link

from .conftest import Server
from .test_library import (  # noqa: F401 (fixtures)
    BOB_PASSWORD,
    Library,
    anonymous_browser,
    bob,
    library,
    wait_item,
)
from .test_pages import notified, sign_in


async def gutenberg_ready(api: EchoBookApi, server: Server) -> None:
    """Let the fake site serve Gutenberg's catalog, and wait until the server has it."""
    server.catalogs.gutenberg_ready = True
    deadline = time.monotonic() + 30
    while True:
        try:
            await api.catalog_search("gutenberg")
            return
        except ApiError as exc:
            assert exc.status == 503, exc.message
        assert time.monotonic() < deadline, "the Gutenberg catalog never arrived"
        await asyncio.sleep(0.1)


# -- helpers -----------------------------------------------------------------------------------


def test_cover_links_map_only_the_apis_signed_cover_route() -> None:
    link = "/api/v1/catalogs/gutenberg/cover?src=https%3A%2F%2Fmirror.test%2Fa.jpg&sig=abc123"
    mapped = catalog_cover_url(link)
    assert mapped is not None and mapped.startswith("/media/catalogs/gutenberg/cover?")
    query = parse_qs(urlsplit(mapped).query)
    assert query == {"src": ["https://mirror.test/a.jpg"], "sig": ["abc123"]}
    for bad in (
        None,
        "",
        "https://elsewhere.test/api/v1/catalogs/gutenberg/cover?src=x&sig=y",
        "/api/v1/books/1/cover?src=x&sig=y",
        "/api/v1/catalogs/../cover?src=x&sig=y",
        "/api/v1/catalogs/gutenberg/cover?src=x",
    ):
        assert catalog_cover_url(bad) is None, bad


def test_formats_ids_and_errors_read_well() -> None:
    epub = CatalogFormat(
        url="u", media_type="application/epub+zip", size=1_200_000, title="EPUB3", extension=".epub"
    )
    assert format_label(epub) == "EPUB3 · 1.2 MB"
    bare = CatalogFormat(url="u", media_type="audio/mp4", extension=".m4b")
    assert format_label(bare) == "M4B"
    assert initials("Pride and Prejudice") == "PA"
    assert is_web_link("https://example.org/") and not is_web_link("javascript:alert(1)")
    assert _entry_path("jane-austen/emma") == "jane-austen/emma"
    assert _entry_path("a b") == "a%20b"
    for bad in ("../settings", "a//b", "a/./b", ""):
        with pytest.raises(ApiError):
            _entry_path(bad)
    assert add_error_text(ApiError(413, "no room")).startswith("There isn't enough space left")
    response = httpx.Response(503, json={"detail": "busy"}, headers={"Retry-After": "30"})
    error = ApiError.from_response(response)
    assert error.retry_after == 30 and error.message == "Busy"


# -- API client --------------------------------------------------------------------------------


async def test_catalogs_search_details_add_and_settings(library: Library, server: Server) -> None:
    api, repo = library.admin, library.repo
    listed = {c.slug: c for c in await api.catalogs()}
    assert {"gutenberg", "standard-ebooks", "librivox"} <= set(listed)
    assert listed["librivox"].kinds == ["audiobook"]

    with pytest.raises(ApiError) as preparing:
        await api.catalog_search("gutenberg", "austen")
    assert preparing.value.status == 503 and preparing.value.retry_after
    await gutenberg_ready(api, server)
    found = await api.catalog_search("gutenberg", "austen")
    assert found.page == 1 and any(e.id == "1342" for e in found.entries)

    book = await api.catalog_entry("gutenberg", "1342")
    assert book.title == "Pride and Prejudice" and book.formats
    assert book.cover and catalog_cover_url(book.cover)
    added = await api.catalog_add("gutenberg", "1342", repo.id, book.formats[0].url)
    assert added.format.url == book.formats[0].url
    await wait_item(api, added.item_id, "needs_review", "done")
    with pytest.raises(ApiError) as no_repo:
        await api.catalog_add("gutenberg", "1342", uuid.uuid4())
    assert no_repo.value.status in (403, 404)

    audio = await api.catalog_entry("librivox", "253")
    assert audio.kind == "audiobook" and audio.narrators and audio.duration_seconds

    settings = await api.update_catalog_settings(enabled={"librivox": False})
    assert settings.enabled["librivox"] is False
    settings = await api.update_catalog_settings(patron_email="patron@example.org")
    assert settings.standard_ebooks_patron
    settings = await api.update_catalog_settings(clear_patron=True)
    assert not settings.standard_ebooks_patron and settings.enabled["librivox"] is False
    assert settings.gutenberg_index.books
    with pytest.raises(ApiError) as off:
        await api.catalog_search("librivox", "pride")
    assert off.value.status == 404


# -- cover route -------------------------------------------------------------------------------


async def test_cover_route_needs_a_session_and_a_signed_link(
    web: User, library: Library, server: Server, anonymous_browser: httpx2.AsyncClient
) -> None:
    api = library.admin
    book = await api.catalog_entry("gutenberg", "1342")
    url = catalog_cover_url(book.cover)
    assert url is not None
    assert (await anonymous_browser.get(url)).status_code == 401
    await sign_in(web)
    cover = await web.http_client.get(url)
    assert cover.status_code == 200, cover.text
    assert cover.headers["content-type"] == "image/jpeg"
    assert cover.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in cover.headers["content-security-policy"]
    assert "private" in cover.headers["cache-control"]
    # Only links the server signed, and only its catalogs.
    forged = url.replace("cover.medium", "cover.small")
    assert (await web.http_client.get(forged)).status_code == 404
    elsewhere = "/media/catalogs/gutenberg/cover?src=https%3A%2F%2Fexample.org%2Fa.jpg&sig=x"
    assert (await web.http_client.get(elsewhere)).status_code == 404
    assert (await web.http_client.get(url.replace("gutenberg", "Bad_Slug"))).status_code == 404
    assert not any(r.url.host == "example.org" for r in server.catalogs.requests)


# -- pages -------------------------------------------------------------------------------------


async def test_discover_prepares_gutenberg_then_adds_a_book(
    web: User, library: Library, server: Server
) -> None:
    await sign_in(web)
    await web.open("/discover?catalog=gutenberg")
    await web.should_see(marker="preparing", retries=50)
    await web.should_see("Preparing the catalog")

    server.catalogs.gutenberg_ready = True
    for _ in range(100):
        web.find("Try again now").click()
        await asyncio.sleep(0.2)
        try:
            await web.should_see(marker="entry-gutenberg-1342", retries=1)
            break
        except AssertionError:
            continue
    await web.should_see(marker="entry-gutenberg-1342")
    web.find(marker="entry-gutenberg-1342").click()
    await web.should_see(marker="entry-dialog")
    await web.should_see(marker="entry-source", retries=50)
    await web.should_see("Rights")
    await web.should_see(marker="entry-format")
    await web.should_not_see(marker="badge-/review")  # nothing waiting yet
    web.find(marker="entry-add").click()
    await web.should_see(marker="added", retries=50)
    await notified(web, "then it will wait in Review before it appears in the library")
    await web.should_see(marker="added-job")
    # Followed until it is waiting in Review: a button to it, and the rail's badge counts it.
    await web.should_see(marker="review-now", retries=100)
    await web.should_see("It is waiting in Review")
    await web.should_see(marker="badge-/review", retries=50)
    badge = next(iter(web.find(marker="badge-/review").elements))
    assert badge.text == "1"  # type: ignore[attr-defined]
    queue = await library.admin.ingest_items(repo_id=library.repo.id)
    assert queue.total == 1
    web.find(marker="review-now").click()
    await web.should_see(marker="reject", retries=50)  # the item's review page


async def test_adding_to_an_auto_approving_repo_says_it_will_appear_in_the_library(
    web: User, library: Library, server: Server
) -> None:
    await library.admin.update_repo(library.repo.id, auto_approve=True)
    await gutenberg_ready(library.admin, server)
    await sign_in(web)
    await web.open("/discover?catalog=gutenberg&q=pride")
    await web.should_see(marker="entry-gutenberg-1342", retries=50)
    web.find(marker="entry-gutenberg-1342").click()
    await web.should_see(marker="entry-format", retries=50)
    web.find(marker="entry-add").click()
    await notified(web, "then it will appear in the library shortly")
    await web.should_see(marker="added-book", retries=150)
    await web.should_see("It is in the library.")


async def test_discover_shows_audiobook_details(web: User, library: Library) -> None:
    await sign_in(web)
    await web.open("/discover?catalog=librivox&q=pride")
    await web.should_see(marker="entry-librivox-253", retries=50)
    web.find(marker="entry-librivox-253").click()
    await web.should_see("Read by", retries=50)
    await web.should_see("Length")
    await web.should_see("Read the text")


async def test_catalog_settings_page(
    web: User,
    library: Library,
    bob: EchoBookApi,
) -> None:
    await sign_in(web)
    await web.open("/admin/catalogs")
    await web.should_see(marker="enable-librivox", retries=50)
    await web.should_see("No address is set.")
    web.find(marker="enable-librivox").click()
    await notified(web, "is off")
    assert (await library.admin.catalog_settings()).enabled["librivox"] is False
    web.find(marker="patron-email").type("patron@example.org")
    web.find(marker="patron-save").click()
    await web.should_see("An address is set.", retries=50)
    web.find(marker="gutenberg-refresh").click()
    await web.should_see(marker="refresh-job", retries=50)

    # Members see only what is turned on, and no settings.
    web.find(marker="sign-out").click()
    await web.should_see("Username or email", retries=50)
    await sign_in(web, "bob", BOB_PASSWORD, expect="Welcome, Bob")
    await web.open("/discover")
    await web.should_see(marker="catalog", retries=50)
    await web.should_not_see(marker="catalog-settings")
    (picker,) = web.find(marker="catalog").elements
    assert "librivox" not in picker.options
    await web.open("/admin/catalogs")
    await web.should_see("Only administrators can manage catalogs.")


async def test_discover_with_every_catalog_off(web: User, library: Library) -> None:
    await library.admin.update_catalog_settings(
        enabled={"gutenberg": False, "standard-ebooks": False, "librivox": False}
    )
    await sign_in(web)
    await web.open("/discover")
    await web.should_see(marker="no-catalogs", retries=50)
