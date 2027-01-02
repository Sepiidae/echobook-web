"""Layout guard: the main pages, in a real browser (Playwright's Chromium), never scroll sideways.

The web client runs as its own process (as in production) against the test server. Each page is
measured at a phone width and a desktop width: `document.documentElement.scrollWidth` must not
exceed `clientWidth`. Set ECHOBOOK_SCREENSHOTS to a folder to also save a screenshot of each.

Needs Chromium for Playwright (`uv run playwright install chromium`). Without it the tests are
skipped locally; on CI (where `CI` is set) they fail instead.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx2
import pytest
from pydantic import SecretStr

from echobook_web.api import EchoBookApi
from echobook_web.importing import ImportsApi
from echobook_web.tts import Speech

from . import books
from .conftest import ADMIN, ADMIN_PASSWORD, Server
from .test_library import add_book, send, wait_item
from .test_speech import PROVIDER, spoken_epub

playwright_api = pytest.importorskip("playwright.async_api")

# name: (width, height, theme)
WIDTHS = {
    "phone": (360, 740, "dark"),
    "tablet": (768, 1024, "dark"),
    "desktop": (1280, 800, "dark"),
    "wide": (2560, 1300, "dark"),
    "desktop-light": (1280, 800, "light"),
    "phone-light": (360, 740, "light"),
}
LONG_TITLE = (
    "The Extraordinarily Long and Winding Chronicle of "
    "Supercalifragilisticexpialidociously_unbroken_words_in_a_title_that_never_ends"
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


@pytest.fixture
def web_process(server: Server, tmp_path: Path) -> Iterator[str]:
    """`echobook-web` in its own process, talking to the test server. Yields its URL."""
    port = _free_port()
    env = os.environ | {
        "ECHOBOOK_WEB_API_URL": server.url,
        "ECHOBOOK_WEB_PORT": str(port),
        "ECHOBOOK_WEB_STORAGE_SECRET": "layout test secret, not for production",
    }
    # Not a test run, as far as NiceGUI in the child is concerned.
    for name in ("NICEGUI_USER_SIMULATION", "PYTEST_CURRENT_TEST"):
        env.pop(name, None)
    log = (tmp_path / "web.log").open("w")
    process = subprocess.Popen(
        [sys.executable, "-m", "echobook_web.cli"],
        env=env,
        cwd=tmp_path,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 60
    while True:
        try:
            if httpx2.get(url + "/login", timeout=2).status_code < 500:
                break
        except httpx2.HTTPError:
            pass
        if process.poll() is not None or time.monotonic() > deadline:
            process.kill()
            raise RuntimeError("echobook-web didn't start:\n" + (tmp_path / "web.log").read_text())
        time.sleep(0.2)
    yield url
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:  # pragma: no cover
        process.kill()
    log.close()


@pytest.fixture
async def browser() -> AsyncIterator[object]:
    async with playwright_api.async_playwright() as p:
        try:
            chromium = await p.chromium.launch()
        except playwright_api.Error as exc:
            if os.environ.get("CI"):
                raise
            pytest.skip(f"Chromium for Playwright isn't installed: {exc.message.splitlines()[0]}")
        yield chromium
        await chromium.close()


@dataclass
class Seeded:
    repo_id: uuid.UUID
    book_id: uuid.UUID
    audio_id: uuid.UUID
    item_id: uuid.UUID
    import_id: uuid.UUID
    spoken_id: uuid.UUID | None = None  # a book with chapters to make an audiobook of


async def seed(admin: EchoBookApi) -> Seeded:
    """A library with a long-titled book, an audiobook and an upload waiting for review."""
    location = (await admin.storage())[0]
    repo = await admin.create_repo(
        "Fiction with a rather long library name that could push things sideways", location.id
    )
    subjects = ("Fantasy fiction", "Adventure stories", "Science fiction")
    book_id = await add_book(
        admin, repo.id, [("long.epub", books.epub(LONG_TITLE, subjects=subjects))]
    )
    for n in range(6):
        isbn = f"978-0-306-4061{n}-{n}"
        title = f"Book {n}" if n % 2 else f"A much longer title for book number {n} of the set"
        await add_book(admin, repo.id, [(f"book{n}.epub", books.epub(title, isbn))])
    hobbit = [
        ("The Hobbit/01 An Unexpected Party.mp3", books.mp3(100)),
        ("The Hobbit/02 Roast Mutton.mp3", books.mp3(120)),
    ]
    audio_id = await add_book(admin, repo.id, hobbit, "The Hobbit")
    long_name = "A_very_long_folder_name_without_any_spaces_at_all_" * 3
    item_id = await send(
        admin,
        repo.id,
        [(f"{long_name}/left.epub", books.epub(isbn="978-1-4028-9462-6"))],
        long_name,
    )
    await wait_item(admin, item_id, "needs_review")
    # Reading apps (the account page): OPDS on, and an app password with a long name.
    await admin.update_opds_settings(True)
    await admin.create_app_password("KOReader on the old Kobo Libra 2 in the kitchen drawer")
    # Something to continue (the home page's Continue cards): half read, and a third listened.
    epub_file = (await admin.book(book_id)).files[0].id
    locator = {"type": "epub", "href": "OEBPS/text/ch1.xhtml", "progression": 0.5}
    await admin.save_progress(
        book_id,
        {
            "file_id": str(epub_file),
            "locator": {**locator, "total_progression": 0.5},
            "percent": 0.5,
        },
    )
    track = (await admin.book(audio_id)).files[0].id
    await admin.save_progress(
        audio_id,
        {
            "file_id": str(track),
            "locator": {"type": "audio", "file_id": str(track), "ms": 30_000},
            "percent": 0.3,
        },
    )
    # Audiobooks: a provider (nothing is spoken: the pages only list and estimate).
    await Speech(admin).create_provider(
        {**PROVIDER, "name": "A text-to-speech provider with a long name for the card title"}
    )
    spoken_id = await add_book(admin, repo.id, [("Spoken.epub", spoken_epub())])
    # An import connection (never synced: the source isn't there).
    connection = await ImportsApi(admin).create(
        "Audiobookshelf in the living room, with a long name",
        "audiobookshelf",
        repo.id,
        {"url": "http://abs.example"},
        {"token": SecretStr("layout-test-token")},
    )
    return Seeded(repo.id, book_id, audio_id, item_id, import_id=connection.id, spoken_id=spoken_id)


def pages(s: Seeded) -> dict[str, str]:
    return {
        "home": "/",
        "library": f"/library/{s.repo_id}",
        "library-list": f"/library/{s.repo_id}?view=list",
        "authors": f"/library/{s.repo_id}/authors",
        "series": f"/library/{s.repo_id}/series",
        "book": f"/books/{s.book_id}",
        "audiobook": f"/books/{s.audio_id}",
        "read": f"/read/{s.book_id}",
        "listen": f"/read/{s.audio_id}?mode=listen",
        "read-and-listen": f"/read/{s.book_id}?mode=listen",
        "discover": "/discover",
        "upload": "/upload",
        "review": "/review",
        "review-item": f"/review/{s.item_id}",
        "jobs": "/jobs",
        "account": "/account",
        "repos": "/repos",
        "repo": f"/repos/{s.repo_id}",
        "orgs": "/orgs",
        "storage": "/storage",
        "admin-users": "/admin/users",
        "admin-storage": "/admin/storage",
        "admin-catalogs": "/admin/catalogs",
        "admin-opds": "/admin/opds",
        "admin-tts": "/admin/tts",
        "create-audiobook": f"/books/{s.spoken_id}/audiobook",
        "import": "/import",
        "import-new": "/import/new",
        "import-connection": f"/import/{s.import_id}",
        "import-records": f"/import/{s.import_id}?tab=records",
        "import-edit": f"/import/{s.import_id}/edit",
    }


async def sign_in(context: object, base: str, theme: str) -> None:
    page = await context.new_page()  # type: ignore[attr-defined]
    await page.goto(base + "/login")
    await page.get_by_label("Username or email").fill(ADMIN)
    await page.get_by_label("Password").fill(ADMIN_PASSWORD)
    await page.get_by_role("button", name="Sign in").click()
    await page.wait_for_url(base + "/", timeout=20_000)
    if theme != "dark":  # dark is the default
        await settle(page)
        await page.get_by_role("button", name="Account: Admin").click()
        await page.get_by_text("Light", exact=True).click()
        await page.wait_for_selector("body.body--light")
    await page.close()


async def settle(page: object) -> None:
    """NiceGUI draws over its websocket: wait until the page content is there and still."""
    await page.wait_for_selector(".q-page", timeout=20_000)  # type: ignore[attr-defined]
    await page.wait_for_load_state("networkidle")  # type: ignore[attr-defined]
    await page.wait_for_timeout(400)  # type: ignore[attr-defined]


async def overflow(page: object) -> dict[str, object]:
    """How far the page scrolls sideways, and the widest culprits if it does."""
    result: dict[str, object] = await page.evaluate(  # type: ignore[attr-defined]
        """() => {
          const root = document.documentElement;
          const width = root.clientWidth;
          const culprits = [];
          for (const el of document.body.querySelectorAll('*')) {
            const r = el.getBoundingClientRect();
            if (r.right > width + 1 && r.width > 0 && getComputedStyle(el).position !== 'fixed') {
              let inside = false;
              for (let p = el.parentElement; p; p = p.parentElement) {
                const s = getComputedStyle(p);
                if (['auto', 'scroll', 'hidden', 'clip'].includes(s.overflowX)) {
                  inside = true; break;
                }
              }
              if (!inside) culprits.push(
                el.tagName.toLowerCase() + '.' + [...el.classList].slice(0, 4).join('.') +
                ' right=' + Math.round(r.right));
            }
          }
          return {scroll: root.scrollWidth, client: width, culprits: culprits.slice(-6)};
        }"""
    )
    return result


async def blank_covers(page: object) -> list[str]:
    """Covers showing nothing: an image that finished loading without a picture (broken) but is
    still displayed over the initials."""
    result: list[str] = await page.evaluate(  # type: ignore[attr-defined]
        """() => [...document.querySelectorAll('.eb-cover img')]
          .filter(img => img.complete && img.naturalWidth === 0
                  && getComputedStyle(img).display !== 'none')
          .map(img => img.getAttribute('src'))"""
    )
    return result


async def zoom_overlaps(page: object) -> list[str]:
    """Clickable things the card-size control covers (it must never cover any)."""
    result: list[str] = await page.evaluate(  # type: ignore[attr-defined]
        """() => {
          const zoom = document.querySelector('.eb-zoom');
          if (!zoom || zoom.offsetParent === null) return [];
          const z = zoom.getBoundingClientRect();
          return [...document.querySelectorAll('a, button, input, [role=button], [tabindex]')]
            .filter(el => !zoom.contains(el) && !el.contains(zoom) && el.offsetParent !== null)
            .filter(el => { const r = el.getBoundingClientRect();
              return r.width > 0 && r.left < z.right && r.right > z.left
                && r.top < z.bottom && r.bottom > z.top; })
            .map(el => el.tagName.toLowerCase() + ' ' + (el.textContent || '').trim().slice(0, 30));
        }"""
    )
    return result


CONTRAST_JS = (Path(__file__).parent / "fixtures" / "contrast.js").read_text()


async def low_contrast(page: object) -> list[str]:
    """Text below WCAG AA contrast on the page (see CONTRAST_JS)."""
    result: list[str] = await page.evaluate(CONTRAST_JS)  # type: ignore[attr-defined]
    return result


@pytest.mark.parametrize("size", list(WIDTHS))
async def test_no_page_scrolls_sideways(
    size: str, web_process: str, admin: EchoBookApi, browser: object
) -> None:
    seeded = await seed(admin)
    width, height, theme = WIDTHS[size]
    context = await browser.new_context(  # type: ignore[attr-defined]
        viewport={"width": width, "height": height}, color_scheme="dark"
    )
    await sign_in(context, web_process, theme)
    shots = os.environ.get("ECHOBOOK_SCREENSHOTS")
    failures: dict[str, object] = {}
    page = await context.new_page()
    for name, path in pages(seeded).items():
        await page.goto(web_process + path)
        await settle(page)
        measured = await overflow(page)
        if int(measured["scroll"]) > int(measured["client"]):  # type: ignore[call-overload]
            failures[name] = measured
        if blank := await blank_covers(page):
            failures[f"{name}: blank covers"] = blank
        if covered := await zoom_overlaps(page):
            failures[f"{name}: zoom covers"] = covered
        if faint := await low_contrast(page):
            failures[f"{name}: low contrast"] = faint
        if shots:
            Path(shots).mkdir(parents=True, exist_ok=True)
            await page.screenshot(path=str(Path(shots) / f"{size}-{name}.png"), full_page=True)
    await context.close()
    assert not failures, f"layout or contrast problems at {width}px ({theme}): {failures}"


async def test_a_cover_that_fails_shows_the_initials(
    web_process: str, admin: EchoBookApi, browser: object
) -> None:
    """The test books' covers don't decode, and a cover the media proxy refuses (404) is no
    different: either way the card shows the title's initials, never a blank square."""
    seeded = await seed(admin)
    context = await browser.new_context(viewport={"width": 1280, "height": 800})  # type: ignore[attr-defined]
    await sign_in(context, web_process, "dark")
    page = await context.new_page()
    await page.goto(f"{web_process}/library/{seeded.repo_id}")
    await settle(page)
    card = page.locator(".eb-card").first
    image = card.locator(".eb-cover img")
    await image.evaluate(
        "img => { img.style.display = ''; img.src = '/media/books/' + "
        "'00000000-0000-0000-0000-000000000000/cover?size=thumbnail'; }"
    )
    await page.wait_for_function(
        "img => img.complete && getComputedStyle(img).display === 'none'",
        arg=await image.element_handle(),
        timeout=10_000,
    )
    assert await card.locator(".eb-initials").is_visible()
    assert (await card.locator(".eb-initials").inner_text()).strip()
    assert not await blank_covers(page)
    await context.close()
