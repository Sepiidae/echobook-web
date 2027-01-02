"""Pages. NiceGUI renders Quasar (Material Design) components."""

from collections.abc import Awaitable, Callable

from fastapi.responses import RedirectResponse
from nicegui import ui

# Ingest and library (M2).
from . import media, theme
from .config import Settings
from .pages import (
    account,
    auth,
    discover,
    home,
    opds,
    orgs,
    repos,
    review,
    speech,
    storage,
    upload,
    users,
)
from .pages import imports as import_pages
from .pages import library as library_pages
from .pages import reader as reader_pages
from .pages.jobs import register as register_jobs
from .shell import Page, shell

PageFunction = Callable[[], Awaitable[RedirectResponse | None]]


def placeholder(settings: Settings, title: str, text: str) -> PageFunction:
    async def page() -> RedirectResponse | None:
        frame = await shell(settings, title)
        if not isinstance(frame, Page):
            return frame
        with ui.card().classes("w-full"):
            ui.label(title).classes("text-h5")
            ui.label(text)
        return None

    return page


def register(settings: Settings) -> None:
    theme.setup()
    auth.register(settings)
    for module in (account, users, orgs, storage, repos):
        module.register(settings)
    register_jobs(settings)
    # Ingest and library (M2).
    media.register(settings)
    for module in (upload, review, library_pages, discover, opds, speech):
        module.register(settings)
    # Importing from other library servers.
    import_pages.register(settings)
    # Reading and listening (M3).
    reader_pages.register(settings)

    # Home and search (the shelves); Continue goes first.
    if reader_pages.continue_section not in home.SHELVES:
        home.SHELVES.insert(0, reader_pages.continue_section)
    home.register(settings)

    pages = {
        "/sharing": ("Sharing", "Share repositories with people, groups and devices (DLNA, OPDS)."),
    }
    for path, (title, text) in pages.items():
        ui.page(path)(placeholder(settings, title, text))
