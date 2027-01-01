"""Pages. NiceGUI renders Quasar (Material Design) components."""

from collections.abc import Callable

from nicegui import ui

from .api import EchoBookApi
from .config import Settings

# Material 3 baseline-ish palette; swap for the final brand colours.
THEME = {"primary": "#6750A4", "secondary": "#625B71", "accent": "#7D5260"}

NAV = [
    ("Library", "local_library", "/"),
    ("Upload", "upload", "/upload"),
    ("Review", "fact_check", "/review"),
    ("Repositories", "folder_shared", "/repos"),
    ("Storage", "cloud", "/storage"),
    ("Sharing", "share", "/sharing"),
    ("Admin", "admin_panel_settings", "/admin"),
]


def frame(title: str) -> None:
    ui.colors(**THEME)
    drawer = ui.left_drawer(value=True).props("bordered")
    with drawer:
        for label, icon, target in NAV:
            with ui.item(on_click=lambda t=target: ui.navigate.to(t)):
                with ui.item_section().props("avatar"):
                    ui.icon(icon)
                ui.item_section(label)
    with ui.header().classes("items-center"):
        ui.button(icon="menu", on_click=drawer.toggle).props("flat color=white aria-label=Menu")
        ui.label("EchoBook").classes("text-h6")
        ui.space()
        ui.label(title)


def placeholder(title: str, text: str) -> Callable[[], None]:
    def page() -> None:
        frame(title)
        with ui.card().classes("w-full"):
            ui.label(title).classes("text-h5")
            ui.label(text)

    return page


def register(settings: Settings) -> None:
    @ui.page("/")
    async def library() -> None:
        frame("Library")
        status = ui.label("Connecting to server…")
        api = EchoBookApi(settings.api_url)
        try:
            info = await api.server_info()
            status.text = f"Server {info.version}" + ("" if info.compatible else " (update needed)")
        except Exception as exc:  # shown to the user; the server may simply be down
            status.text = f"Server unreachable: {exc}"
        finally:
            await api.aclose()

    pages = {
        "/upload": (
            "Upload",
            "Drop ebooks and audiobooks here (EPUB, PDF, MOBI, AZW3, CBZ, M4B, MP3…).",
        ),
        "/review": ("Review", "Check and approve extracted metadata and covers."),
        "/repos": ("Repositories", "Your repositories and the storage they use."),
        "/storage": ("Storage", "Storage granted by an admin, or your own cloud storage."),
        "/sharing": ("Sharing", "Share repositories with people, groups and devices (DLNA, OPDS)."),
        "/admin": ("Admin", "Users, groups, organizations, sign-in providers and backups."),
    }
    for path, (title, text) in pages.items():
        ui.page(path)(placeholder(title, text))
