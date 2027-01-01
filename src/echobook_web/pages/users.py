"""Admin → Users."""

from fastapi.responses import RedirectResponse
from nicegui import ui

from ..api import User
from ..config import Settings
from ..shell import Page, attempt, confirm, fetch, icon_button, modal, no_access, shell


def register(settings: Settings) -> None:
    @ui.page("/admin")
    def admin_index() -> RedirectResponse:
        return RedirectResponse("/admin/users")

    @ui.page("/admin/users")
    async def users_page() -> RedirectResponse | None:
        page = await shell(settings, "Users")
        if not isinstance(page, Page):
            return page
        if not page.me.is_admin:
            no_access("Only administrators can manage users.")
            return None
        api, me = page.api, page.me

        def user_dialog(user: User | None) -> None:
            with modal() as dialog, ui.card().classes("w-full").style("max-width: 480px"):
                ui.label("Add a user" if user is None else f"Edit {user.username}").classes(
                    "text-h6"
                )
                username = ui.input("Username").classes("w-full")
                username.props("autocomplete=off")
                if user is not None:
                    username.value = user.username
                    username.disable()
                display = ui.input("Name", value=user.display_name if user else "")
                display.classes("w-full")
                email = ui.input("Email", value=(user.email or "") if user else "")
                email.classes("w-full").props("type=email")
                password = ui.input(
                    "Password" if user is None else "New password (leave empty to keep it)",
                    password=True,
                    password_toggle_button=True,
                ).classes("w-full")
                password.props("autocomplete=new-password")
                is_admin = ui.switch("Administrator", value=user.is_admin if user else False)
                active = ui.switch("Can sign in", value=user.is_active if user else True)
                if user is None:
                    active.set_visibility(False)
                if user is not None and user.id == me.id:
                    active.disable()  # don't lock yourself out by accident

                async def save() -> None:
                    if user is None:
                        created = await fetch(
                            api.create_user(
                                username.value,
                                password.value,
                                email=email.value,
                                display_name=display.value,
                                is_admin=is_admin.value,
                            )
                        )
                        ok = created is not None
                    else:
                        updated = await fetch(
                            api.update_user(
                                user.id,
                                display_name=display.value,
                                email=email.value,
                                is_admin=is_admin.value,
                                is_active=active.value,
                                password=password.value or None,
                            )
                        )
                        ok = updated is not None
                    if ok:
                        dialog.close()
                        ui.notify("Saved", type="positive")
                        user_list.refresh()

                with ui.row().classes("w-full justify-end"):
                    ui.button("Cancel", on_click=dialog.close).props("flat")
                    ui.button("Add" if user is None else "Save", on_click=save).mark("submit")
            dialog.open()

        async def delete(user: User) -> None:
            if await confirm(
                f"Delete {user.username}? Their own repos and sessions go too; "
                "files on storage are left alone."
            ) and await attempt(api.delete_user(user.id), f"{user.username} deleted"):
                user_list.refresh()

        @ui.refreshable
        async def user_list() -> None:
            users = await fetch(api.users())
            if users is None:
                return
            with ui.list().props("bordered separator").classes("w-full"):
                for user in users:
                    with ui.item():
                        with ui.item_section().props("avatar"):
                            ui.icon("admin_panel_settings" if user.is_admin else "person").props(
                                'aria-hidden="true"'
                            )
                        with ui.item_section():
                            ui.item_label(f"{user.label} ({user.username})")
                            facts = [user.email or "no email"]
                            if user.is_admin:
                                facts.append("administrator")
                            facts.append("two-factor on" if user.mfa_enabled else "two-factor off")
                            if not user.is_active:
                                facts.append("can't sign in")
                            ui.item_label(" · ".join(facts)).props("caption")
                        with ui.item_section().props("side"), ui.row().classes("no-wrap"):
                            icon_button(
                                "edit", f"Edit {user.username}", lambda u=user: user_dialog(u)
                            )
                            button = icon_button(
                                "delete",
                                f"Delete {user.username}",
                                lambda u=user: delete(u),
                                color="negative",
                            )
                            if user.id == me.id:
                                button.disable()

        with ui.column().classes("w-full q-pa-md gap-4"):
            with ui.row().classes("w-full items-center"):
                ui.label("Users").classes("text-h5")
                ui.space()
                ui.button("Add user", icon="person_add", on_click=lambda: user_dialog(None))
            await user_list()
        return None
