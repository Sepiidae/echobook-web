"""The EPUB reader in a real browser (Playwright's Chromium), against the real server: things a
fake DOM can't show, such as how XHTML attributes with namespaces behave."""

from __future__ import annotations

from echobook_web.api import EchoBookApi

from . import books
from .test_layout import browser, settle, sign_in, web_process
from .test_library import add_book

__all__ = ["browser", "web_process"]  # fixtures

COVER = books.GUTENBERG_COVER
READER = "window.EchoBookReader && EchoBookReader.current"


async def gutenberg_book(admin: EchoBookApi) -> tuple[str, str]:
    location = (await admin.storage())[0]
    repo = await admin.create_repo("Gutenberg", location.id)
    book_id = await add_book(admin, repo.id, [("pg1342.epub", books.gutenberg_epub())])
    file_id = (await admin.book(book_id)).files[0].id
    return str(book_id), str(file_id)


async def open_reader(browser: object, base: str, book_id: str) -> tuple[object, object]:
    context = await browser.new_context(viewport={"width": 1024, "height": 800})  # type: ignore[attr-defined]
    await sign_in(context, base, "dark")
    page = await context.new_page()
    return context, page


async def test_gutenberg_cover_image_is_asked_for_once_at_the_right_path(
    web_process: str, admin: EchoBookApi, browser: object
) -> None:
    book_id, file_id = await gutenberg_book(admin)
    context, page = await open_reader(browser, web_process, book_id)
    entries: list[str] = []
    page.on(  # type: ignore[attr-defined]
        "request",
        lambda request: entries.append(request.url) if "/entries/" in request.url else None,
    )
    await page.goto(f"{web_process}/read/{book_id}")  # type: ignore[attr-defined]
    await settle(page)
    await page.wait_for_function(f"!!({READER} && {READER}.view && {READER}.view.index >= 0)")  # type: ignore[attr-defined]
    frame = page.frame_locator('[data-eb="frame"]')  # type: ignore[attr-defined]
    image = frame.locator("image")
    await image.wait_for(state="attached")
    await page.wait_for_load_state("networkidle")  # type: ignore[attr-defined]

    expected = f"/media/books/{book_id}/files/{file_id}/entries/OEBPS/{COVER}"
    covers = ["/" + url.split("://", 1)[1].split("/", 1)[1] for url in entries if COVER in url]
    assert covers == [expected], entries  # asked for once, at the right path
    assert not any(url.count("/entries/") > 1 for url in entries), entries
    hrefs = await image.evaluate(
        "el => [el.getAttribute('href'), el.getAttributeNS('http://www.w3.org/1999/xlink', 'href')]"
    )
    assert hrefs == [None, expected], hrefs

    # The cover is one page; the next arrow goes on to chapter 1.
    await page.get_by_role("button", name="Next page").click()  # type: ignore[attr-defined]
    await frame.locator("h1", has_text="Chapter I").wait_for()
    assert await page.evaluate(f"{READER}.view.item.path") == "OEBPS/ch1.xhtml"  # type: ignore[attr-defined]
    await context.close()  # type: ignore[attr-defined]


async def test_sanitizing_rewrites_every_resource_reference_once(
    web_process: str, admin: EchoBookApi, browser: object
) -> None:
    """The sanitiser on the Gutenberg wrapper and the other kinds of reference: each is pointed
    at the proxy once; inline images and URLs it already made are never resolved again."""
    book_id, _ = await gutenberg_book(admin)
    context, page = await open_reader(browser, web_process, book_id)
    await page.goto(f"{web_process}/read/{book_id}")  # type: ignore[attr-defined]
    await settle(page)
    result = await page.evaluate(  # type: ignore[attr-defined]
        """([wrapper]) => {
          const xhtml = '<html xmlns="http://www.w3.org/1999/xhtml"><head>'
            + '<style>h1 { background: url(img/a.png) }</style></head><body>'
            + wrapper
            + '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink">'
            + '<image href="img/b.png"/><image href="img/e.png" xlink:href="img/e.png"/></svg>'
            + '<img src="img/c.png"/><img src="data:image/png;base64,AAAA"/>'
            + '<p style="background: url(img/d.png)">x</p></body></html>';
          const doc = new DOMParser().parseFromString(xhtml, 'application/xhtml+xml');
          EchoBookEpub.sanitize(doc, 'OEBPS/wrap0000.xhtml', (p) => '/proxy/' + p);
          const xlink = 'http://www.w3.org/1999/xlink';
          return {
            images: [...doc.getElementsByTagName('image')].map(
              (el) => [el.getAttribute('href'), el.getAttributeNS(xlink, 'href')]),
            imgs: [...doc.getElementsByTagName('img')].map((el) => el.getAttribute('src')),
            style: doc.querySelector('style').textContent,
            inline: doc.querySelector('p').getAttribute('style'),
            all: new XMLSerializer().serializeToString(doc),
          };
        }""",
        [books.GUTENBERG_WRAPPER],
    )
    assert result["images"] == [
        [None, f"/proxy/OEBPS/{COVER}"],
        ["/proxy/OEBPS/img/b.png", None],
        ["/proxy/OEBPS/img/e.png", "/proxy/OEBPS/img/e.png"],
    ]
    assert result["imgs"] == ["/proxy/OEBPS/img/c.png", "data:image/png;base64,AAAA"]
    assert 'url("/proxy/OEBPS/img/a.png")' in result["style"]
    assert 'url("/proxy/OEBPS/img/d.png")' in result["inline"]
    assert result["all"].count("/proxy/") == 7
    assert "proxy/OEBPS/proxy" not in result["all"]
    await context.close()  # type: ignore[attr-defined]
