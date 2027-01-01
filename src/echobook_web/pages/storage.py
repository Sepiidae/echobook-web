"""Storage: the locations you may keep repos on, and Admin → Storage locations and grants."""

import uuid

from fastapi.responses import RedirectResponse
from nicegui import ui

from ..api import EchoBookApi, Grant, Storage
from ..config import Settings
from ..shell import (
    Page,
    attempt,
    bytes_to_gb,
    confirm,
    fetch,
    gb_to_bytes,
    human_bytes,
    icon_button,
    modal,
    no_access,
    shell,
)


def health(location: Storage) -> None:
    """Health as an icon *and* words, never colour alone."""
    with ui.row().classes("items-center gap-1"):
        if location.healthy:
            ui.icon("check_circle", color="positive").props('aria-hidden="true"')
            ui.label("Working")
        else:
            ui.icon("error", color="negative").props('aria-hidden="true"')
            ui.label("Not working")


def usage(used: int, quota: int | None) -> str:
    return f"{human_bytes(used)} used of {human_bytes(quota)}"


async def principal_names(api: EchoBookApi) -> dict[uuid.UUID, str]:
    """Names for grant holders: users, organizations and their groups."""
    names: dict[uuid.UUID, str] = {}
    for user in await fetch(api.users()) or []:
        names[user.id] = f"User {user.username}"
    for org in await fetch(api.orgs()) or []:
        names[org.id] = f"Organization {org.name}"
        for group in await fetch(api.groups(org.id)) or []:
            names[group.id] = f"Group {group.name} ({org.name})"
    return names


def register(settings: Settings) -> None:
    @ui.page("/storage")
    async def my_storage_page() -> RedirectResponse | None:
        page = await shell(settings, "Storage")
        if not isinstance(page, Page):
            return page
        with ui.column().classes("w-full q-pa-md gap-4"):
            with ui.row().classes("w-full items-center"):
                ui.label("Storage").classes("text-h5")
                ui.space()
                if page.me.is_admin:
                    ui.button(
                        "Manage locations",
                        icon="dns",
                        on_click=lambda: ui.navigate.to("/admin/storage"),
                    ).props("outline")
            ui.label("Locations an administrator has given you space on, for your repos.")
            locations = await fetch(page.api.storage())
            if locations is None:
                return None
            if not locations:
                ui.label("You haven't been given space on any storage location yet.")
            for location in locations:
                with ui.card().classes("w-full"):
                    ui.label(location.name).classes("text-subtitle1")
                    health(location)
                    ui.label(usage(location.used_bytes, location.quota_bytes)).classes(
                        "text-caption"
                    )
        return None

    @ui.page("/admin/storage")
    async def storage_page() -> RedirectResponse | None:
        page = await shell(settings, "Storage locations")
        if not isinstance(page, Page):
            return page
        if not page.me.is_admin:
            no_access("Only administrators can manage storage locations.")
            return None
        api = page.api
        names = await principal_names(api)

        def add_location() -> None:
            with modal() as dialog, ui.card().classes("w-full").style("max-width: 480px"):
                ui.label("Add a storage location").classes("text-h6")
                ui.label(
                    "A folder on the server's filesystem. EchoBook checks it can write, read and "
                    "delete a small file there before adding it."
                ).classes("text-caption")
                name = ui.input("Name").classes("w-full")
                root = ui.input("Folder on the server", placeholder="/srv/books").classes("w-full")
                quota = ui.number("Quota in GB (empty for no limit)", min=0).classes("w-full")

                async def save() -> None:
                    created = await fetch(
                        api.create_storage(name.value, root.value, gb_to_bytes(quota.value))
                    )
                    if created is not None:
                        dialog.close()
                        ui.notify(f"{created.name} added", type="positive")
                        location_list.refresh()

                with ui.row().classes("w-full justify-end"):
                    ui.button("Cancel", on_click=dialog.close).props("flat")
                    ui.button("Add", on_click=save).mark("submit")
            dialog.open()

        def edit_location(location: Storage) -> None:
            with modal() as dialog, ui.card().classes("w-full").style("max-width: 480px"):
                ui.label(f"Edit {location.name}").classes("text-h6")
                name = ui.input("Name", value=location.name).classes("w-full")
                quota = ui.number(
                    "Quota in GB (empty for no limit)",
                    value=bytes_to_gb(location.quota_bytes),
                    min=0,
                ).classes("w-full")

                async def save() -> None:
                    bytes_ = gb_to_bytes(quota.value)
                    updated = await fetch(
                        api.update_storage(
                            location.id,
                            name=name.value,
                            quota_bytes=bytes_,
                            clear_quota=bytes_ is None,
                        )
                    )
                    if updated is not None:
                        dialog.close()
                        location_list.refresh()

                with ui.row().classes("w-full justify-end"):
                    ui.button("Cancel", on_click=dialog.close).props("flat")
                    ui.button("Save", on_click=save).mark("submit")
            dialog.open()

        async def recheck(location: Storage) -> None:
            checked = await fetch(api.check_storage(location.id))
            if checked is not None:
                ui.notify(
                    f"{checked.name} is working"
                    if checked.healthy
                    else f"{checked.name} isn't working: {checked.last_error or 'unknown error'}",
                    type="positive" if checked.healthy else "warning",
                )
                location_list.refresh()

        async def delete(location: Storage) -> None:
            if await confirm(
                f"Forget {location.name} and its grants? The files in it are left alone."
            ) and await attempt(api.delete_storage(location.id), f"{location.name} removed"):
                location_list.refresh()

        def grant_dialog(location: Storage, grant: Grant | None) -> None:
            with modal() as dialog, ui.card().classes("w-full").style("max-width: 480px"):
                ui.label(
                    f"Give space on {location.name}" if grant is None else "Change the quota"
                ).classes("text-h6")
                holder = None
                if grant is None:
                    holder = ui.select(
                        {str(key): label for key, label in sorted(names.items(), key=_by_label)},
                        label="User, group or organization",
                        with_input=True,
                    ).classes("w-full")
                else:
                    ui.label(_holder(grant, names))
                quota = ui.number(
                    "Quota in GB (empty for no limit)",
                    value=bytes_to_gb(grant.quota_bytes) if grant else None,
                    min=0,
                ).classes("w-full")

                async def save() -> None:
                    bytes_ = gb_to_bytes(quota.value)
                    if grant is not None:
                        ok = await fetch(
                            api.update_grant(
                                location.id,
                                grant.id,
                                quota_bytes=bytes_,
                                clear_quota=bytes_ is None,
                            )
                        )
                    else:
                        assert holder is not None
                        if not holder.value:
                            ui.notify("Choose who gets the space", type="warning")
                            return
                        target = uuid.UUID(holder.value)
                        label = names.get(target, "")
                        kind = label.split(" ", 1)[0]
                        ok = await fetch(
                            api.add_grant(
                                location.id,
                                user_id=target if kind == "User" else None,
                                group_id=target if kind == "Group" else None,
                                org_id=target if kind == "Organization" else None,
                                quota_bytes=bytes_,
                            )
                        )
                    if ok is not None:
                        dialog.close()
                        location_list.refresh()

                with ui.row().classes("w-full justify-end"):
                    ui.button("Cancel", on_click=dialog.close).props("flat")
                    ui.button("Save", on_click=save).mark("submit")
            dialog.open()

        async def remove_grant(location: Storage, grant: Grant) -> None:
            if await confirm(
                f"Take away {_holder(grant, names)}'s space on {location.name}?", "Remove"
            ) and await attempt(api.remove_grant(location.id, grant.id), "Grant removed"):
                location_list.refresh()

        @ui.refreshable
        async def location_list() -> None:
            locations = await fetch(api.storage())
            if locations is None:
                return
            for location in locations:
                with ui.card().classes("w-full"):
                    with ui.row().classes("w-full items-start"):
                        with ui.column().classes("gap-0"):
                            ui.label(location.name).classes("text-subtitle1")
                            root = (location.config or {}).get("root", "")
                            ui.label(f"{location.kind}: {root}").classes("text-caption font-mono")
                        ui.space()
                        icon_button(
                            "refresh", f"Check {location.name} again", lambda x=location: recheck(x)
                        )
                        icon_button(
                            "edit", f"Edit {location.name}", lambda x=location: edit_location(x)
                        )
                        icon_button(
                            "delete",
                            f"Remove {location.name}",
                            lambda x=location: delete(x),
                            color="negative",
                        )
                    health(location)
                    if location.last_error and not location.healthy:
                        ui.label(location.last_error).classes("text-caption")
                    checked = (
                        f"checked {location.last_checked_at:%Y-%m-%d %H:%M} UTC"
                        if location.last_checked_at
                        else "not checked yet"
                    )
                    ui.label(
                        f"{usage(location.used_bytes, location.quota_bytes)} · {checked}"
                    ).classes("text-caption")
                    if location.scope != "server":
                        continue
                    grants = await fetch(api.grants(location.id)) or []
                    with ui.expansion(f"Grants ({len(grants)})", icon="key").classes("w-full"):
                        with ui.list().classes("w-full"):
                            for grant in grants:
                                with ui.item():
                                    with ui.item_section():
                                        ui.item_label(_holder(grant, names))
                                        ui.item_label(
                                            usage(grant.used_bytes, grant.quota_bytes)
                                        ).props("caption")
                                    with ui.item_section().props("side"), ui.row():
                                        icon_button(
                                            "edit",
                                            f"Change {_holder(grant, names)}'s quota",
                                            lambda x=location, g=grant: grant_dialog(x, g),
                                        )
                                        icon_button(
                                            "remove_circle",
                                            f"Remove {_holder(grant, names)}'s grant",
                                            lambda x=location, g=grant: remove_grant(x, g),
                                            color="negative",
                                        )
                        ui.button(
                            "Give space",
                            icon="add",
                            on_click=lambda x=location: grant_dialog(x, None),
                        ).props("flat")

        with ui.column().classes("w-full q-pa-md gap-4"):
            with ui.row().classes("w-full items-center"):
                ui.label("Storage locations").classes("text-h5")
                ui.space()
                ui.button("Add location", icon="add", on_click=add_location)
            await location_list()
        return None


def _by_label(item: tuple[uuid.UUID, str]) -> str:
    return item[1].lower()


def _holder(grant: Grant, names: dict[uuid.UUID, str]) -> str:
    key = grant.user_id or grant.group_id or grant.org_id
    return names.get(key, "Unknown") if key else "Unknown"
