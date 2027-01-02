"""My account: profile, password, two-factor sign-in, signed-in devices and reading apps."""

import uuid

import segno
from fastapi.responses import RedirectResponse
from nicegui import ui

from ..api import User
from ..config import Settings
from ..shell import Page, attempt, confirm, fetch, icon_button, modal, section, shell
from .opds import public_origin, reading_apps
from .speech import voice_preferences


def show_recovery_codes(codes: list[str]) -> None:
    with modal().props("persistent") as dialog, ui.card().classes("max-w-md"):
        ui.label("Recovery codes").classes("text-h6")
        ui.label(
            "Each code signs you in once if you lose your authenticator. Save them somewhere "
            "safe now: they won't be shown again."
        )
        text = "\n".join(codes)
        ui.code(text, language="text").classes("w-full")
        with ui.row().classes("w-full justify-end"):
            ui.button(
                "Copy",
                icon="content_copy",
                on_click=lambda: ui.clipboard.write(text),
            ).props("flat")
            ui.button("I've saved them", on_click=dialog.close)
    dialog.open()


def register(settings: Settings) -> None:
    @ui.page("/account")
    async def account_page() -> RedirectResponse | None:
        page = await shell(settings, "My account")
        if not isinstance(page, Page):
            return page
        api = page.api
        state = {"me": page.me}

        with ui.column().classes("w-full q-pa-md gap-4").style("max-width: 720px"):
            with section("Profile"):
                ui.label(f"Username: {page.me.username}").classes("text-caption")
                display = ui.input("Name", value=page.me.display_name).classes("w-full")
                email = ui.input("Email", value=page.me.email or "").classes("w-full")
                email.props("type=email autocomplete=email")

                async def save_profile() -> None:
                    me = await fetch(api.update_me(display_name=display.value, email=email.value))
                    if me is not None:
                        state["me"] = me
                        ui.notify("Profile saved", type="positive")

                ui.button("Save", on_click=save_profile)

            with section("Password"):
                ui.label("Changing your password signs out your other devices.").classes(
                    "text-caption"
                )
                current = ui.input("Current password", password=True).classes("w-full")
                current.props("autocomplete=current-password")
                new = ui.input("New password", password=True, password_toggle_button=True)
                new.classes("w-full").props("autocomplete=new-password")
                repeat = ui.input("Repeat the new password", password=True).classes("w-full")
                repeat.props("autocomplete=new-password")

                async def change_password() -> None:
                    if new.value != repeat.value:
                        ui.notify("The new passwords don't match", type="negative")
                        return
                    if await attempt(
                        api.change_password(current.value, new.value), "Password changed"
                    ):
                        current.value = new.value = repeat.value = ""
                        devices.refresh()

                ui.button("Change password", on_click=change_password)

            with section("Two-factor sign-in"):
                two_factor_body = ui.column().classes("w-full")

            @ui.refreshable
            def two_factor() -> None:
                me: User = state["me"]
                with ui.row().classes("items-center"):
                    ui.icon("verified_user" if me.mfa_enabled else "no_encryption").props(
                        'aria-hidden="true"'
                    )
                    ui.label(
                        "On: signing in needs a code from your authenticator app."
                        if me.mfa_enabled
                        else "Off: signing in needs only your password."
                    )
                if me.mfa_enabled:
                    with ui.row():
                        ui.button("Turn off", on_click=turn_off).props("outline color=negative")
                        ui.button("New recovery codes", on_click=new_codes).props("outline")
                else:
                    ui.button("Turn on", on_click=turn_on)

            async def reload_me() -> None:
                me = await fetch(api.me())
                if me is not None:
                    state["me"] = me
                two_factor.refresh()

            async def turn_on() -> None:
                setup = await fetch(api.start_totp())
                if setup is None:
                    return
                qr = segno.make(setup.otpauth_uri, error="m").svg_data_uri(scale=5, border=2)
                with modal() as dialog, ui.card().classes("max-w-md"):
                    ui.label("Turn on two-factor sign-in").classes("text-h6")
                    ui.label(
                        "Scan this code with an authenticator app, then enter the 6-digit code "
                        "it shows."
                    )
                    ui.image(qr).classes("w-56 self-center bg-white").props(
                        'alt="QR code for your authenticator app"'
                    )
                    ui.label("Can't scan it? Enter this key instead:").classes("text-caption")
                    ui.label(setup.secret).mark("totp-secret").classes(
                        "font-mono text-body2"
                    ).style("word-break: break-all")
                    code = ui.input("Code").props(
                        'autocomplete=one-time-code inputmode="numeric" autofocus'
                    )

                    async def confirm_code() -> None:
                        codes = await fetch(api.confirm_totp(code.value))
                        if codes is not None:
                            dialog.close()
                            show_recovery_codes(codes)
                            await reload_me()

                    code.on("keydown.enter", confirm_code)
                    with ui.row().classes("w-full justify-end"):
                        ui.button("Cancel", on_click=dialog.close).props("flat")
                        ui.button("Turn on", on_click=confirm_code).mark("confirm-totp")
                dialog.open()

            async def turn_off() -> None:
                with modal() as dialog, ui.card().classes("max-w-md"):
                    ui.label("Turn off two-factor sign-in").classes("text-h6")
                    password = ui.input("Password", password=True).classes("w-full")
                    password.props("autocomplete=current-password")
                    code = ui.input("Code or recovery code").classes("w-full")
                    code.props("autocomplete=one-time-code")

                    async def submit() -> None:
                        if await attempt(
                            api.disable_totp(password.value, code.value),
                            "Two-factor sign-in is off",
                        ):
                            dialog.close()
                            await reload_me()

                    with ui.row().classes("w-full justify-end"):
                        ui.button("Cancel", on_click=dialog.close).props("flat")
                        ui.button("Turn off", on_click=submit).props("color=negative")
                dialog.open()

            async def new_codes() -> None:
                with modal() as dialog, ui.card().classes("max-w-md"):
                    ui.label("New recovery codes").classes("text-h6")
                    ui.label("Your old recovery codes stop working.")
                    code = ui.input("Code from your authenticator app").classes("w-full")
                    code.props("autocomplete=one-time-code")

                    async def submit() -> None:
                        codes = await fetch(api.regenerate_recovery_codes(code.value))
                        if codes is not None:
                            dialog.close()
                            show_recovery_codes(codes)

                    with ui.row().classes("w-full justify-end"):
                        ui.button("Cancel", on_click=dialog.close).props("flat")
                        ui.button("Replace codes", on_click=submit).mark("submit")
                dialog.open()

            with two_factor_body:
                two_factor()

            with section("Signed-in devices"):
                devices_body = ui.column().classes("w-full")

            @ui.refreshable
            async def devices() -> None:
                sessions = await fetch(api.sessions())
                if sessions is None:
                    return
                if not sessions:
                    ui.label("No devices are signed in.")
                with ui.list().classes("w-full"):
                    for item in sessions:
                        with ui.item():
                            with ui.item_section():
                                ui.item_label(item.device_name or "Unnamed device")
                                ui.item_label(
                                    f"Last active {item.last_refreshed_at:%Y-%m-%d %H:%M} UTC"
                                ).props("caption")
                            with ui.item_section().props("side"):

                                async def revoke(session_id: uuid.UUID = item.id) -> None:
                                    if not await confirm(
                                        "Sign this device out? If it's this browser you'll "
                                        "have to sign in again.",
                                        "Sign out",
                                    ):
                                        return
                                    if await attempt(
                                        api.revoke_session(session_id),
                                        "Device signed out",
                                    ):
                                        devices.refresh()

                                icon_button(
                                    "logout",
                                    f"Sign out {item.device_name or 'this device'}",
                                    revoke,
                                    color="negative",
                                )

            with devices_body:
                await devices()

            await reading_apps(api, page.me, public_origin(ui.context.client.request))
            await voice_preferences(api, page.me)
        return None
