"""The app shell shared by every page: the theme, the top bar (library selector, search, user
menu), the navigation rail, the signed-in session and helpers for calling the API from the UI.

Tokens are kept only on this server, in NiceGUI's per-user storage (`app.storage.user`, files or
Redis on the web server, found through a signed session cookie that holds a random id). They are
never sent to the browser.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from fastapi.responses import RedirectResponse
from nicegui import Client, app, ui

from . import __version__, theme
from .api import ApiError, EchoBookApi, MappingTokenStore, Repo, SignInRequired, User
from .config import Settings

# The navigation rail: (key, label, icon, administrators only). Library, Series and Authors are
# the selected library's; Discover is the public-domain catalogs. Collections waits for a server
# API (it is left out until then).
RAIL = [
    ("home", "Home", "home", False),
    ("library", "Library", "local_library", False),
    ("series", "Series", "collections_bookmark", False),
    ("authors", "Authors", "person", False),
    ("discover", "Discover", "explore", False),
    ("upload", "Upload", "upload", False),
    ("import", "Import", "move_to_inbox", False),
    ("review", "Review", "fact_check", False),
    ("jobs", "Jobs", "work_history", False),
    ("admin", "Admin", "admin_panel_settings", True),
]
# The settings menu in the top bar: (label, icon, target, administrators only).
MANAGE = [
    ("Repositories", "folder_shared", "/repos", False),
    ("Organizations", "groups", "/orgs", False),
    ("Storage", "cloud", "/storage", False),
    ("Sharing", "share", "/sharing", False),
    ("Users", "manage_accounts", "/admin/users", True),
    ("Storage locations", "dns", "/admin/storage", True),
    ("Catalogs", "travel_explore", "/admin/catalogs", True),
    ("Reading apps (OPDS)", "rss_feed", "/admin/opds", True),
    ("Text-to-speech", "record_voice_over", "/admin/tts", True),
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
    repos: list[Repo] = field(default_factory=list)
    repo: Repo | None = None  # the selected library, if there is one


def rail_target(key: str, repo: Repo | None) -> str:
    library = f"/library/{repo.id}" if repo else "/repos"
    return {
        "home": "/",
        "library": library,
        "series": f"{library}/series" if repo else library,
        "authors": f"{library}/authors" if repo else library,
        "discover": "/discover",
        "upload": "/upload",
        "import": "/import",
        "review": "/review",
        "jobs": "/jobs",
        "admin": "/admin/users",
    }[key]


def rail_key(path: str) -> str | None:
    """The rail entry a path belongs to."""
    if path == "/":
        return "home"
    if path.startswith("/library/"):
        if path.endswith("/series"):
            return "series"
        return "authors" if path.endswith("/authors") else "library"
    if path.startswith(("/books/", "/search", "/read/")):
        return "library"
    for key in ("discover", "upload", "import", "review", "jobs", "admin"):
        if path == f"/{key}" or path.startswith(f"/{key}/"):
            return key
    return None


def switch_target(path: str, repo_id: str) -> str:
    """Where to go when another library is chosen: the same view of it, or this page."""
    parts = path.split("/")
    if len(parts) >= 3 and parts[1] == "library":
        parts[2] = repo_id
        return "/".join(parts)
    if path.startswith(("/books/", "/read/")):
        return f"/library/{repo_id}"
    return path


def choose_repo(repo_id: object) -> None:
    app.storage.user["repo"] = str(repo_id)


def toolbar(title: str) -> ui.element:
    """The strip at the top of a page: its title, then whatever the caller adds (chips, a menu)
    inside `with`."""
    strip = ui.element("div").classes("eb-toolbar").props('role="toolbar"')
    strip.props(f'aria-label="{title}"')
    with strip:
        ui.label(title).classes("eb-title eb-ellipsis").props('role="heading" aria-level="1"')
    return strip


def frame(
    title: str,
    me: User | None = None,
    api: EchoBookApi | None = None,
    badges: dict[str, int] | None = None,
    *,
    drawer_open: bool = True,
    repos: list[Repo] | None = None,
    repo: Repo | None = None,
) -> None:
    """The top bar and the navigation rail. `badges` puts a count on rail entries (by target).
    With `drawer_open=False` the rail starts hidden (the reader, which wants the room); the menu
    button shows it, as it does on phones."""
    ui.page_title(f"{title} · EchoBook")
    dark = theme.apply()
    path = ui.context.client.request.url.path
    active = rail_key(path)
    drawer = (
        # None: Quasar decides, shown beside the page on wide screens and hidden on phones.
        ui.left_drawer(value=None if drawer_open else False, fixed=True)
        .props("width=88 breakpoint=700")
        .classes("eb-rail-drawer q-pa-none")
    )
    with drawer, ui.element("nav").classes("eb-rail").props('aria-label="Main"').mark("rail"):
        for key, label, icon, admin_only in RAIL:
            if admin_only and (me is None or not me.is_admin):
                continue
            target = rail_target(key, repo)
            item = ui.link(target=target).classes("eb-rail-item").mark(f"rail-{key}")
            if key == active:
                item.classes("eb-active").props('aria-current="page"')
            with item:
                with ui.element("span").classes("eb-rail-icon"):
                    ui.icon(icon, size="24px").props('aria-hidden="true"')
                    if target in BADGED:
                        badge = ui.badge(color="primary").props("rounded").mark(f"badge-{target}")
                        rail_badges(ui.context.client)[target] = badge
                        show_badge(badge, (badges or {}).get(target, 0))
                ui.label(label)
        ui.label(f"v{__version__}").classes("eb-rail-version").mark("version")
    with (
        ui.header().classes("eb-topbar"),
        ui.element("div").classes("q-toolbar row items-center"),
    ):
        icon_button("menu", "Show or hide the menu", drawer.toggle)
        with ui.link(target="/").classes("eb-brand").props('aria-label="EchoBook home"'):
            ui.icon("graphic_eq", size="28px").props('aria-hidden="true"')
            ui.label("EchoBook").classes("gt-xs")
        if me is not None:
            _repo_picker(repos or [], repo, path)
            search = (
                ui.input(placeholder="Search books, authors, series")
                .props('dense standout borderless clearable type=search aria-label="Search"')
                .classes("eb-search gt-xs")
                .mark("global-search")
            )
            with search.add_slot("prepend"):
                ui.icon("search").props('aria-hidden="true"')

            def go_search() -> None:
                text = str(search.value or "").strip()
                if text:
                    ui.navigate.to(f"/search?q={quote(text)}")

            search.on("keydown.enter", go_search)
            ui.space()
            icon_button("search", "Search", lambda: ui.navigate.to("/search")).classes("xs")
            manage = icon_button("settings", "Settings", lambda: None).mark("settings")
            with manage, ui.menu().props("auto-close"):
                for label, icon, target, admin_only in MANAGE:
                    if admin_only and not me.is_admin:
                        continue
                    with ui.item(on_click=lambda t=target: ui.navigate.to(t)).props("clickable"):
                        with ui.item_section().props("avatar"):
                            ui.icon(icon).props('aria-hidden="true"')
                        ui.item_section(label)
        else:
            ui.space()
        if me is not None and api is not None:
            signed_in_api = api

            async def sign_out() -> None:
                await signed_in_api.logout()
                ui.navigate.to("/login")

            def set_theme(mode: theme.ThemeMode) -> None:
                app.storage.user["theme"] = mode
                dark.value = None if mode == "auto" else mode == "dark"

            account = (
                ui.button(icon="account_circle")
                .props(f'flat no-caps aria-label="Account: {me.label.replace(chr(34), "")}"')
                .mark("account")
            )
            with account:
                ui.label(me.label).classes("gt-sm q-ml-sm eb-ellipsis").style("max-width: 140px")
            with account, ui.menu():
                with ui.item().props("dense"):
                    ui.item_section(f"Signed in as {me.label}").classes("text-caption")
                ui.separator()
                ui.menu_item("My account", lambda: ui.navigate.to("/account"))
                with ui.item().props("dense"):
                    ui.item_section("Theme").classes("text-caption")
                for mode, words in theme.MODES.items():
                    ui.menu_item(words, lambda m=mode: set_theme(m)).mark(f"theme-{mode}")
                ui.separator()
                ui.menu_item("Sign out", sign_out).mark("sign-out")


def _repo_picker(repos: list[Repo], repo: Repo | None, path: str) -> None:
    """The library selector: which repository Home, Library, Series, Authors and search show."""
    name = repo.name if repo else "No library"
    button = (
        ui.button(name, icon="local_library")
        .props(f'flat no-caps aria-label="Library: {name.replace(chr(34), "")}"')
        .classes("eb-repo-button")
        .mark("repo-picker")
    )
    button.props(f'icon-right="{"arrow_drop_down" if repos else ""}"')
    if not repos:
        button.on_click(lambda: ui.navigate.to("/repos"))
        return

    def pick(chosen: Repo) -> None:
        choose_repo(chosen.id)
        ui.navigate.to(switch_target(path, str(chosen.id)))

    with button, ui.menu().props("auto-close"):
        for one in repos:
            with (
                ui.item(on_click=lambda r=one: pick(r))
                .props("clickable")
                .mark(f"pick-repo-{one.id}")
            ):
                with ui.item_section().props("avatar"):
                    ui.icon(
                        "radio_button_checked"
                        if repo and one.id == repo.id
                        else "radio_button_unchecked"
                    ).props('aria-hidden="true"')
                ui.item_section(one.name)


def _selected(repos: list[Repo], wanted: str | None) -> Repo | None:
    """The library to show: the one asked for, else the one chosen before, else the first."""
    by_id = {str(r.id): r for r in repos}
    for key in (wanted, app.storage.user.get("repo")):
        if key and key in by_id:
            return by_id[key]
    return repos[0] if repos else None


async def shell(
    settings: Settings,
    title: str,
    *,
    drawer_open: bool = True,
    repo_id: str | None = None,
) -> Page | RedirectResponse | None:
    """Build the frame for a signed-in page, or send the browser to sign-in. None means the
    server couldn't be reached (the page says so); the caller returns whatever isn't a Page:

        page = await shell(settings, "Title")
        if not isinstance(page, Page):
            return page

    `repo_id` is the library the page shows, which becomes the selected one.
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
    repos: list[Repo] = []
    with contextlib.suppress(ApiError):
        repos = await api.repos()
    repo = _selected(repos, repo_id)
    if repo is not None and repo_id is not None and str(repo.id) == repo_id:
        choose_repo(repo.id)
    frame(
        title,
        me,
        api,
        await _badges(api),
        drawer_open=drawer_open,
        repos=repos,
        repo=repo,
    )
    return Page(api, me, repos, repo)


# Rail entries that can carry a count, and each page's badges (by client id), so a page can
# update them in place (`refresh_badges`) instead of waiting for a reload.
BADGED = ("/review",)
_RAIL_BADGES: dict[str, dict[str, ui.badge]] = {}


def rail_badges(client: Client) -> dict[str, ui.badge]:
    if client.id not in _RAIL_BADGES:
        _RAIL_BADGES[client.id] = {}
        client.on_delete(lambda: _RAIL_BADGES.pop(client.id, None))
    return _RAIL_BADGES[client.id]


def show_badge(badge: ui.badge, count: int) -> None:
    badge.set_text(str(count))
    badge.props(f'aria-label="{count} waiting"')
    badge.set_visibility(count > 0)


async def refresh_badges(api: EchoBookApi, client: Client | None = None) -> None:
    """Count again and update this page's rail badges."""
    shown = rail_badges(client or ui.context.client)
    if not shown:
        return
    counts = await _badges(api)
    for target, badge in shown.items():
        if target in counts:
            show_badge(badge, counts[target])


async def _badges(api: EchoBookApi) -> dict[str, int]:
    """Counts for the rail: uploads waiting for review. One small request; left out if it
    fails."""
    badges: dict[str, int] = {}
    with contextlib.suppress(ApiError):
        badges["/review"] = (await api.ingest_items(status="needs_review", limit=1)).total
    return badges
