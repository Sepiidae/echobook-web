"""Pages. NiceGUI renders Quasar (Material Design) components."""

from collections.abc import Awaitable, Callable

from fastapi.responses import RedirectResponse
from nicegui import ui

# Ingest and library (M2).
from . import media
from .api import ApiError
from .config import Settings
from .pages import account, auth, discover, orgs, repos, review, storage, upload, users
from .pages import library as library_pages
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
    auth.register(settings)
    for module in (account, users, orgs, storage, repos):
        module.register(settings)
    register_jobs(settings)
    # Ingest and library (M2).
    media.register(settings)
    for module in (upload, review, library_pages, discover):
        module.register(settings)

    @ui.page("/")
    async def library() -> RedirectResponse | None:
        page = await shell(settings, "Library")
        if not isinstance(page, Page):
            return page
        with ui.card().classes("w-full"):
            ui.label(f"Welcome, {page.me.label}").classes("text-h5")
            status = ui.label("Checking the server…").classes("text-caption")
        try:
            info = await page.api.server_info()
            status.text = f"Server {info.version}" + ("" if info.compatible else " (update needed)")
        except ApiError as exc:
            status.text = f"Server unreachable: {exc.message}"
        await library_pages.repo_index(page.api)  # M2
        return None

    pages = {
        "/sharing": ("Sharing", "Share repositories with people, groups and devices (DLNA, OPDS)."),
    }
    for path, (title, text) in pages.items():
        ui.page(path)(placeholder(settings, title, text))
