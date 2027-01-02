"""Reading apps (OPDS): app passwords and setup help on the account page, and the admin switch.

The catalog itself is the server's (/opds and /opds/v2, on the same public origin as this web
client: the ingress sends /opds to the server). Apps sign in with the user's name and an app
password, never the account password.

A new app password is shown once, in a dialog whose contents are removed when it closes. It is
never logged (the API model holds it as a SecretStr), never put in NiceGUI storage, and never sent
again: a reload shows only the names.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

from fastapi.responses import RedirectResponse
from nicegui import ui
from starlette.requests import Request

from ..api import AppPasswordCreated, EchoBookApi, OpdsSettings, User
from ..config import Settings
from ..shell import Page, attempt, confirm, fetch, icon_button, modal, no_access, section, shell

MAX_NAME = 64  # the server's limit

# Short setup steps for popular apps: (app, where it runs, which feed, steps).
APPS: list[tuple[str, str, str, str]] = [
    (
        "KOReader",
        "Kobo, Kindle, PocketBook, Android",
        "v1",
        "Open the top menu, then Search (magnifier) → OPDS catalog → +. Paste the catalog URL, "
        "then your username and an app password.",
    ),
    (
        "Thorium Reader",
        "Windows, macOS, Linux",
        "v2",
        "Catalogs → Add OPDS feed. Give it a name and paste the catalog URL; Thorium asks for "
        "your username and an app password when you open it.",
    ),
    (
        "Panels",
        "iPhone, iPad",
        "v1",
        "Settings → Connected services → Add an OPDS server. Paste the catalog URL, then your "
        "username and an app password. Comics stream page by page.",
    ),
    (
        "Moon+ Reader",
        "Android",
        "v1",
        "My Shelf → Net Library → Add. Paste the catalog URL, then your username and an app "
        "password.",
    ),
]


def public_origin(request: Request | None) -> str:
    """This page's origin as the browser sees it, from the proxy's forwarded headers if any.
    The page corrects it from `location.origin` once the browser is connected."""
    if request is None:
        return ""
    headers = request.headers
    proto = (headers.get("x-forwarded-proto") or request.url.scheme).split(",")[0].strip()
    host = (headers.get("x-forwarded-host") or headers.get("host") or request.url.netloc).split(
        ","
    )[0]
    return f"{proto}://{host.strip()}"


def feed_urls(origin: str, opds: OpdsSettings) -> dict[str, str]:
    base = origin.rstrip("/")
    return {"v1": base + opds.feed_path, "v2": base + opds.feed_v2_path}


def copy(text: str, what: str) -> None:
    ui.clipboard.write(text)
    ui.notify(f"{what} copied")


def _when(value: object) -> str:
    return f"{value:%Y-%m-%d %H:%M} UTC" if value is not None else "never"


def show_new_password(created: AppPasswordCreated, on_close: Callable[[], Any]) -> None:
    """The password, this one time, in a dialog only Done closes; Done takes it off the page."""
    secret = created.password.get_secret_value()
    with modal().props("persistent") as dialog, ui.card().classes("max-w-md").mark("new-password"):
        ui.label(f"App password for {created.name}").classes("text-h6")
        with ui.row().classes("items-start no-wrap gap-2").props('role="alert"'):
            ui.icon("warning", color="warning").props('aria-hidden="true"')
            ui.label(
                "Copy it into the app now: it won't be shown again. It opens your library "
                "read-only to whoever has it; revoke it here if a device is lost."
            ).classes("text-body2")
        for label, value, mark in (
            ("Username", created.username, "new-username"),
            ("Password", secret, "new-password-value"),
        ):
            ui.label(label).classes("text-caption eb-muted")
            with ui.row().classes("w-full items-center no-wrap gap-2"):
                ui.label(value).classes("font-mono text-body1 min-w-0").style(
                    "word-break: break-all"
                ).mark(mark)
                icon_button(
                    "content_copy",
                    f"Copy the {label.lower()}",
                    lambda v=value, what=label: copy(v, what),
                ).mark(f"copy-{mark}")
        with ui.row().classes("w-full justify-end"):

            def done() -> None:
                dialog.close()
                dialog.clear()  # the password leaves the page now (the dialog itself on hide)
                on_close()

            ui.button("Done", on_click=done).mark("done")
    dialog.open()


async def reading_apps(api: EchoBookApi, me: User, origin: str) -> None:
    """Account page section: the feed URLs, setup steps, and the user's app passwords."""
    opds = await fetch(api.opds_settings())
    if opds is None:
        return
    with section("Reading apps (OPDS)").mark("reading-apps"):
        ui.label(
            "Reading apps such as KOReader, Thorium, Panels and Moon+ Reader can browse and "
            "download your books through OPDS. They sign in with your username and an app "
            "password: never your account password."
        ).classes("text-body2")
        if not opds.enabled:
            with ui.row().classes("items-center no-wrap gap-2").mark("opds-off"):
                ui.icon("info").props('aria-hidden="true"')
                if me.is_admin:
                    with ui.label("OPDS is off on this server. ").classes("text-body2"):
                        ui.link("Turn it on", "/admin/opds")
                else:
                    ui.label(
                        "OPDS is off on this server: ask an administrator to turn it on."
                    ).classes("text-body2")

        urls = feed_urls(origin, opds)
        labels: dict[str, ui.label] = {}
        with ui.column().classes("w-full gap-1"):
            for key, title in (("v1", "OPDS 1.2 (most apps)"), ("v2", "OPDS 2.0")):
                ui.label(title).classes("text-caption eb-muted")
                with ui.row().classes("w-full items-center no-wrap gap-2"):
                    labels[key] = (
                        ui.label(urls[key])
                        .classes("font-mono text-body2 min-w-0")
                        .style("word-break: break-all")
                        .mark(f"feed-{key}")
                    )
                    icon_button(
                        "content_copy",
                        f"Copy the {title} address",
                        lambda k=key: copy(labels[k].text, "Address"),
                    )

        async def browser_origin() -> None:
            # The origin the browser really uses (behind proxies the request may not say).
            try:
                seen = await ui.run_javascript("return window.location.origin", timeout=3)
            except Exception:
                return
            if isinstance(seen, str) and seen.startswith(("http://", "https://")):
                for key, url in feed_urls(seen, opds).items():
                    labels[key].text = url

        ui.timer(0, browser_origin, once=True)

        with (
            ui.expansion("How to set up an app", icon="help_outline").classes("w-full"),
            ui.list().classes("w-full").props("dense"),
        ):
            for app_name, where, feed, steps in APPS:
                with ui.item().classes("q-px-none"), ui.item_section():
                    ui.item_label(f"{app_name} ({where})").classes("text-weight-medium")
                    version = "OPDS 2.0" if feed == "v2" else "OPDS 1.2"
                    ui.item_label(f"{steps} Use the {version} address.").props("caption")

        ui.label("App passwords").classes("text-subtitle1 q-mt-sm")
        with ui.row().classes("w-full items-start no-wrap gap-2"):
            name = (
                ui.input(
                    "Name",
                    placeholder="e.g. KOReader on my Kobo",
                    validation={f"At most {MAX_NAME} characters": lambda v: len(v) <= MAX_NAME},
                )
                .classes("col min-w-0")
                .props(f"maxlength={MAX_NAME} autocomplete=off")
                .mark("app-name")
            )
            create = ui.button("Create", icon="add").mark("create-app-password")
        body = ui.column().classes("w-full")

        @ui.refreshable
        async def listing() -> None:
            found = await fetch(api.app_passwords())
            if found is None:
                return
            if not found:
                ui.label("No app passwords yet.").classes("text-body2 eb-muted")
                return
            with ui.list().classes("w-full").props("separator").mark("app-passwords"):
                for item in found:
                    with ui.item().classes("q-px-none").mark(f"app-{item.id}"):
                        with ui.item_section().classes("min-w-0"):
                            ui.item_label(item.name).classes("eb-ellipsis")
                            ui.item_label(
                                f"Created {_when(item.created_at)} · last used "
                                f"{_when(item.last_used_at)}"
                            ).props("caption")
                        with ui.item_section().props("side"):

                            async def revoke(
                                key: uuid.UUID = item.id, label: str = item.name
                            ) -> None:
                                if not await confirm(
                                    f"Revoke “{label}”? The app is signed out at its next request.",
                                    "Revoke",
                                ):
                                    return
                                if await attempt(api.revoke_app_password(key), "Revoked"):
                                    listing.refresh()

                            icon_button(
                                "delete", f"Revoke {item.name}", revoke, color="negative"
                            ).mark(f"revoke-{item.id}")

        async def make() -> None:
            label = (name.value or "").strip()
            if not label:
                ui.notify("Name the app password first", type="warning")
                return
            created = await fetch(api.create_app_password(label))
            if created is None:
                return
            name.value = ""
            show_new_password(created, listing.refresh)

        create.on_click(make)
        name.on("keydown.enter", make)
        with body:
            await listing()


def register(settings: Settings) -> None:
    @ui.page("/admin/opds")
    async def opds_admin_page() -> RedirectResponse | None:
        page = await shell(settings, "Reading apps (OPDS)")
        if not isinstance(page, Page):
            return page
        if not page.me.is_admin:
            no_access("Only administrators can turn OPDS on or off.")
            return None
        current = await fetch(page.api.opds_settings())
        if current is None:
            return None
        with (
            ui.column().classes("w-full q-pa-md gap-4").style("max-width: 720px"),
            section("Reading apps (OPDS)"),
        ):
            ui.label(
                "When on, everyone can connect reading apps to the catalog with an app "
                "password from their account page. Apps see exactly the books their owner "
                "can, read-only. When off, the catalog answers 404."
            ).classes("text-body2")
            switch = ui.switch("OPDS catalog", value=current.enabled).mark("opds-enabled")
            switch.props('aria-label="OPDS catalog"')
            state = ui.label().classes("text-body2").mark("opds-state")

            def describe(on: bool) -> None:
                state.text = f"The catalog is {'on' if on else 'off'}."

            describe(current.enabled)

            undoing = {"now": False}

            async def toggle(event: object) -> None:
                if undoing["now"]:
                    return
                wanted = bool(getattr(event, "value", False))
                changed = await fetch(page.api.update_opds_settings(wanted))
                if changed is None or changed.enabled != wanted:
                    undoing["now"] = True  # put it back without asking the server again
                    switch.set_value(not wanted)
                    undoing["now"] = False
                    return
                describe(changed.enabled)
                ui.notify(f"OPDS is {'on' if changed.enabled else 'off'}", type="positive")

            switch.on_value_change(toggle)
            ui.link("Set up your own reading apps", "/account").classes("text-body2")
        return None
