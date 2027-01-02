"""Home: shelves of the selected library (recently added, something to rediscover), and search
across its books, authors and series.

Other features add shelves above these through `SHELVES` (the reader adds Continue): each is
called with the page's API client and draws itself, or nothing."""

from __future__ import annotations

import random
from collections.abc import Awaitable, Callable

from fastapi.responses import RedirectResponse
from nicegui import ui

from ..api import ApiError, EchoBookApi
from ..config import Settings
from ..shell import Page, fetch, shell, toolbar
from .cards import book_tile, grid, shelf, zoom_control

SHELF_SIZE = 20
SHELVES: list[Callable[[EchoBookApi], Awaitable[None]]] = []


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


async def _server_status(api: EchoBookApi) -> str:
    try:
        info = await api.server_info()
    except ApiError as exc:
        return f"Server unreachable: {exc.message}"
    return f"Server {info.version}" + ("" if info.compatible else " (update needed)")


async def home(page: Page) -> None:
    api, repo = page.api, page.repo
    with toolbar(f"Welcome, {page.me.label}"):
        ui.space()
        ui.label(await _server_status(api)).classes("text-caption").mark("server-status")
        if repo is not None:
            zoom_control()
    for draw in SHELVES:
        await draw(api)
    if repo is None:
        with ui.column().classes("q-py-lg gap-2").mark("no-libraries"):
            ui.label("No libraries yet.").classes("text-h6")
            ui.label("Create a repository to keep books in, then upload some.")
            ui.link("Repositories", "/repos")
        return
    recent = await fetch(api.books(repo.id, sort="-added", limit=SHELF_SIZE))
    if recent is None:
        return
    if not recent.items:
        with ui.column().classes("q-py-lg gap-2").mark("empty-library"):
            ui.label(f"{repo.name} has no books yet.").classes("text-h6")
            ui.link("Upload some", "/upload")
    else:
        with shelf("Recently added", "recent"):
            for book in recent.items:
                book_tile(book)
        if recent.total > 3:
            # Somewhere at random in the library, shuffled: something you may have forgotten.
            offset = random.randrange(max(1, recent.total - SHELF_SIZE + 1))
            found = await fetch(api.books(repo.id, sort="title", limit=SHELF_SIZE, offset=offset))
            if found is not None and found.items:
                picks = list(found.items)
                random.shuffle(picks)
                with shelf("Rediscover", "rediscover"):
                    for book in picks:
                        book_tile(book)
    if len(page.repos) > 1 or not recent.items:
        with ui.column().classes("w-full gap-2 q-mt-md"):
            ui.label("Your libraries").classes("text-subtitle1 text-weight-bold")
            with ui.row().classes("w-full gap-2"):
                for one in page.repos:
                    ui.link(one.name, f"/library/{one.id}").classes(
                        "eb-chip q-chip row items-center q-px-md"
                    ).mark(f"library-{one.id}")
    else:
        ui.link(f"All of {repo.name}", f"/library/{repo.id}").mark(f"library-{repo.id}")


def register(settings: Settings) -> None:
    @ui.page("/")
    async def home_page() -> RedirectResponse | None:
        page = await shell(settings, "Home")
        if not isinstance(page, Page):
            return page
        await home(page)
        return None

    @ui.page("/search")
    async def search_page(q: str = "") -> RedirectResponse | None:
        page = await shell(settings, "Search")
        if not isinstance(page, Page):
            return page
        api, repo = page.api, page.repo
        text = q.strip()
        with toolbar("Search"):
            box = (
                ui.input("Search books, authors, series", value=text)
                .props("dense outlined clearable type=search autofocus")
                .classes("col-grow")
                .style("max-width: 480px")
                .mark("search-page-input")
            )
            box.on(
                "keydown.enter",
                lambda: ui.navigate.to(f"/search?q={str(box.value or '').strip()}"),
            )
            ui.space()
            zoom_control()
        if repo is None or not text:
            ui.label(
                "Type what you're looking for." if repo else "There is no library to search yet."
            ).classes("eb-muted q-py-md")
            return None
        ui.label(f"In {repo.name}").classes("text-caption")
        authors = await fetch(api.authors(repo.id, q=text, limit=30))
        series = await fetch(api.series(repo.id, q=text, limit=30))
        for title, items, key, query in (
            ("Authors", authors.items if authors else [], "author", "author"),
            ("Series", series.items if series else [], "series", "series"),
        ):
            if not items:
                continue
            ui.label(title).classes("text-subtitle1 text-weight-bold q-mt-sm")
            with ui.row().classes("w-full gap-2").mark(f"found-{key}"):
                for one in items:
                    ui.link(
                        f"{one.name} ({one.books})", f"/library/{repo.id}?{query}={one.id}"
                    ).classes("eb-chip q-chip row items-center q-px-md").mark(f"found-{one.id}")
        found = await fetch(api.books(repo.id, q=text, limit=60))
        if found is None:
            return None
        ui.label(_plural(found.total, "book")).classes("text-subtitle1 text-weight-bold q-mt-sm")
        if not found.items and not (authors and authors.items) and not (series and series.items):
            ui.label("Nothing matches.").mark("nothing-found")
        with grid("Books found"):
            for book in found.items:
                book_tile(book)
        return None
