"""The app shell shared by every page: theme, header, drawer, the signed-in session and helpers
for calling the API from the UI.

Tokens are kept only on this server, in NiceGUI's per-user storage (`app.storage.user`, files or
Redis on the web server, found through a signed session cookie that holds a random id). They are
never sent to the browser.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from fastapi.responses import RedirectResponse
from nicegui import app, ui

from .api import ApiError, EchoBookApi, MappingTokenStore, SignInRequired, User
from .config import Settings

# Material 3 baseline-ish palette; swap for the final brand colours.
THEME = {"primary": "#6750A4", "secondary": "#625B71", "accent": "#7D5260"}

# (label, icon, target, administrators only)
NAV = [
    ("Library", "local_library", "/", False),
    ("Upload", "upload", "/upload", False),
    ("Review", "fact_check", "/review", False),
    ("Discover", "explore", "/discover", False),
    ("Repositories", "folder_shared", "/repos", False),
    ("Organizations", "groups", "/orgs", False),
    ("Storage", "cloud", "/storage", False),
    ("Sharing", "share", "/sharing", False),
    ("Jobs", "work_history", "/jobs", False),
    ("Users", "manage_accounts", "/admin/users", True),
    ("Storage locations", "dns", "/admin/storage", True),
    ("Catalogs", "travel_explore", "/admin/catalogs", True),
]


# -- session -----------------------------------------------------------------------------------


def device_name(user_agent: str) -> str:
    """A readable name for the sessions list, e.g. "Firefox on macOS (web)"."""
    browser = next(
        (
            name
            for pattern, name in (
                (r"Edg/", "Edge"),
                (r"OPR/|Opera", "Opera"),
                (r"Firefox/", "Firefox"),
                (r"Chrome/|CriOS/", "Chrome"),
                (r"Safari/", "Safari"),
            )
            if re.search(pattern, user_agent)
        ),
        "Browser",
    )
    system = next(
        (
            name
            for pattern, name in (
                (r"iPhone|iPad", "iOS"),
                (r"Android", "Android"),
                (r"Windows", "Windows"),
                (r"Mac OS X|Macintosh", "macOS"),
                (r"CrOS", "ChromeOS"),
                (r"Linux", "Linux"),
            )
            if re.search(pattern, user_agent)
        ),
        "",
    )
    return f"{browser} on {system} (web)" if system else f"{browser} (web)"


def session_api(settings: Settings) -> EchoBookApi:
    """An API client for this browser session, closed when the page goes away. Call it while a
    page is being built."""
    client = ui.context.client
    store = MappingTokenStore(app.storage.user, session_key=str(app.storage.browser["id"]))
    agent = client.request.headers.get("user-agent", "")
    api = EchoBookApi(settings.api_url, tokens=store, device_name=device_name(agent))
    client.on_delete(api.aclose)
    return api


def safe_next(target: str | None) -> str:
    """Only same-site paths, so a crafted link can't send someone elsewhere after sign-in."""
    if not target or not target.startswith("/") or target.startswith("//") or "\\" in target:
        return "/"
    return target


def sign_in_url(path: str) -> str:
    return "/login" if path in ("", "/") else f"/login?next={quote(path, safe='/')}"


def to_sign_in() -> None:
    ui.navigate.to(sign_in_url(ui.context.client.request.url.path))


# -- calling the API from the UI ---------------------------------------------------------------


def notify_error(exc: ApiError) -> None:
    ui.notify(exc.message, type="negative", multi_line=True, close_button="Dismiss")


async def fetch[T](action: Awaitable[T]) -> T | None:
    """Await an API call. On failure show the server's message (or go to sign-in) and return
    None."""
    try:
        return await action
    except SignInRequired:
        to_sign_in()
    except ApiError as exc:
        notify_error(exc)
    return None


async def attempt(action: Awaitable[Any], success: str | None = None) -> bool:
    """Await an API call that returns nothing; True when it worked."""
    try:
        await action
    except SignInRequired:
        to_sign_in()
        return False
    except ApiError as exc:
        notify_error(exc)
        return False
    if success:
        ui.notify(success, type="positive")
    return True


# -- widgets -----------------------------------------------------------------------------------


def icon_button(
    icon: str, label: str, on_click: Callable[..., Any], *, color: str | None = None
) -> ui.button:
    """An icon-only button, labelled for screen readers and with a tooltip."""
    button = ui.button(icon=icon, on_click=on_click).props("flat round dense")
    button.props(f'aria-label="{label}"')
    if color:
        button.props(f"color={color}")
    with button:
        ui.tooltip(label)
    return button


def modal() -> ui.dialog:
    """A dialog at the top of the page (not inside whatever was clicked, which may itself be a
    dialog that is closing), removed again once it has been closed."""
    with ui.context.client.content:
        dialog = ui.dialog()
    dialog.on("hide", dialog.delete)
    return dialog


async def confirm(question: str, action: str = "Delete") -> bool:
    with modal() as dialog, ui.card().classes("max-w-md"):
        ui.label(question)
        with ui.row().classes("w-full justify-end"):
            ui.button("Cancel", on_click=lambda: dialog.submit(False)).props("flat")
            ui.button(action, on_click=lambda: dialog.submit(True)).props("color=negative")
    return bool(await dialog)


def section(title: str) -> ui.card:
    card = ui.card().classes("w-full")
    with card:
        ui.label(title).classes("text-h6")
    return card


def no_access(text: str) -> None:
    with ui.card().classes("w-full"), ui.row().classes("items-center"):
        ui.icon("lock").props('aria-hidden="true"')
        ui.label(text)


def human_bytes(size: int | None) -> str:
    if size is None:
        return "no limit"
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1000 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1000
    return f"{value:.1f} TB"  # pragma: no cover


def gb_to_bytes(value: float | None) -> int | None:
    return None if value is None else int(value * 1_000_000_000)


def bytes_to_gb(size: int | None) -> float | None:
    return None if size is None else round(size / 1_000_000_000, 3)


# -- page frame --------------------------------------------------------------------------------


@dataclass
class Page:
    api: EchoBookApi
    me: User


def frame(
    title: str,
    me: User | None = None,
    api: EchoBookApi | None = None,
    badges: dict[str, int] | None = None,
) -> None:
    """The header and drawer. `badges` puts a count on drawer entries (by target)."""
    ui.colors(**THEME)
    ui.page_title(f"{title} · EchoBook")
    drawer = ui.left_drawer(value=True).props("bordered")
    with drawer, ui.list().props('role="navigation" aria-label="Main"'):
        for label, icon, target, admin_only in NAV:
            if admin_only and (me is None or not me.is_admin):
                continue
            with ui.item(on_click=lambda t=target: ui.navigate.to(t)).props("clickable"):
                with ui.item_section().props("avatar"):
                    ui.icon(icon).props('aria-hidden="true"')
                ui.item_section(label)
                count = (badges or {}).get(target)
                if count:
                    with ui.item_section().props("side"):
                        ui.badge(str(count), color="primary").props(
                            f'aria-label="{count} waiting"'
                        ).mark(f"badge-{target}")
    with ui.header().classes("items-center"):
        icon_button("menu", "Menu", drawer.toggle, color="white")
        ui.label("EchoBook").classes("text-h6")
        ui.space()
        ui.label(title).classes("gt-xs")
        if me is not None and api is not None:
            signed_in_api = api

            async def sign_out() -> None:
                await signed_in_api.logout()
                ui.navigate.to("/login")

            account = icon_button("account_circle", f"Account: {me.label}", lambda: None)
            with account.props("color=white"), ui.menu():
                with ui.item().props("dense"):
                    ui.item_section(f"Signed in as {me.label}").classes("text-caption")
                ui.separator()
                ui.menu_item("My account", lambda: ui.navigate.to("/account"))
                ui.menu_item("Sign out", sign_out).mark("sign-out")


async def shell(settings: Settings, title: str) -> Page | RedirectResponse | None:
    """Build the frame for a signed-in page, or send the browser to sign-in. None means the
    server couldn't be reached (the page says so); the caller returns whatever isn't a Page:

        page = await shell(settings, "Title")
        if not isinstance(page, Page):
            return page
    """
    api = session_api(settings)
    path = ui.context.client.request.url.path
    if not api.signed_in:
        return RedirectResponse(sign_in_url(path))
    try:
        me = await api.me()
    except SignInRequired:
        return RedirectResponse(sign_in_url(path))
    except ApiError as exc:
        frame(title)
        with ui.card().classes("w-full"):
            ui.label("The EchoBook server can't be reached").classes("text-h6")
            ui.label(exc.message)
            ui.button("Try again", on_click=lambda: ui.navigate.reload())
        return None
    frame(title, me, api, await _badges(api))
    return Page(api, me)


async def _badges(api: EchoBookApi) -> dict[str, int]:
    """Counts for the drawer: uploads waiting for review. One small request; left out if it
    fails."""
    badges: dict[str, int] = {}
    with contextlib.suppress(ApiError):
        badges["/review"] = (await api.ingest_items(status="needs_review", limit=1)).total
    return badges
