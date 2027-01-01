"""Repositories: list, create, settings and sharing."""

import uuid
from typing import cast

from fastapi.responses import RedirectResponse
from nicegui import ui
from nicegui.events import ValueChangeEventArguments

from ..api import EchoBookApi, Org, Permission, Repo, Share
from ..config import Settings
from ..shell import Page, attempt, confirm, fetch, icon_button, modal, no_access, section, shell

PERMISSIONS: dict[str, str] = {"read": "Can read", "write": "Can add and edit", "manage": "Manages"}
TEMPLATE_HELP = (
    "Where new books go inside the repo, e.g. {author}/{title}. Leave empty for the server's "
    "default."
)


async def _names(api: EchoBookApi) -> tuple[dict[uuid.UUID, str], list[Org]]:
    """Names of the storage locations you can use, and your organizations."""
    locations = {s.id: s.name for s in await fetch(api.storage()) or []}
    return locations, await fetch(api.orgs()) or []


def _owner(repo: Repo, orgs: dict[uuid.UUID, str]) -> str:
    if repo.owner_org_id:
        return orgs.get(repo.owner_org_id, "an organization")
    return "a person"


def register(settings: Settings) -> None:
    @ui.page("/repos")
    async def repos_page() -> RedirectResponse | None:
        page = await shell(settings, "Repositories")
        if not isinstance(page, Page):
            return page
        api, me = page.api, page.me
        locations, orgs = await _names(api)
        org_names = {o.id: o.name for o in orgs}
        my_orgs = [o for o in orgs if me.is_admin or o.my_role in ("owner", "admin")]

        def new_repo() -> None:
            with modal() as dialog, ui.card().classes("w-full").style("max-width: 520px"):
                ui.label("New repository").classes("text-h6")
                if not locations:
                    ui.label(
                        "You haven't been given space on any storage location yet. Ask an "
                        "administrator."
                    )
                    ui.button("Close", on_click=dialog.close).props("flat")
                    dialog.open()
                    return
                name = ui.input("Name").classes("w-full")
                location = ui.select(
                    {str(k): v for k, v in locations.items()},
                    label="Storage location",
                    value=str(next(iter(locations))),
                ).classes("w-full")
                owners = {"": "Me"} | {str(o.id): o.name for o in my_orgs}
                owner = ui.select(owners, label="Owner", value="").classes("w-full")
                if len(owners) == 1:
                    owner.set_visibility(False)
                description = ui.textarea("Description (optional)").classes("w-full")
                template = ui.input("Folder layout (optional)").classes("w-full")
                ui.label(TEMPLATE_HELP).classes("text-caption")

                async def save() -> None:
                    repo = await fetch(
                        api.create_repo(
                            name.value,
                            uuid.UUID(location.value),
                            org_id=uuid.UUID(owner.value) if owner.value else None,
                            description=description.value,
                            path_template=template.value or None,
                        )
                    )
                    if repo is not None:
                        dialog.close()
                        ui.navigate.to(f"/repos/{repo.id}")

                with ui.row().classes("w-full justify-end"):
                    ui.button("Cancel", on_click=dialog.close).props("flat")
                    ui.button("Create", on_click=save).mark("submit")
            dialog.open()

        with ui.column().classes("w-full q-pa-md gap-4"):
            with ui.row().classes("w-full items-center"):
                ui.label("Repositories").classes("text-h5")
                ui.space()
                ui.button("New repository", icon="create_new_folder", on_click=new_repo)
            repos = await fetch(api.repos())
            if repos is None:
                return None
            if not repos:
                ui.label("No repositories yet.")
            with ui.list().props("bordered separator").classes("w-full"):
                for repo in repos:
                    target = f"/repos/{repo.id}"
                    with ui.item(on_click=lambda t=target: ui.navigate.to(t)).props("clickable"):
                        with ui.item_section().props("avatar"):
                            ui.icon("folder_shared" if repo.owner_org_id else "folder").props(
                                'aria-hidden="true"'
                            )
                        with ui.item_section():
                            ui.item_label(repo.name)
                            where = locations.get(repo.location_id, "storage you can't see")
                            owner = (
                                "yours"
                                if repo.owner_user_id == me.id
                                else f"owned by {_owner(repo, org_names)}"
                            )
                            ui.item_label(
                                f"{PERMISSIONS[repo.my_permission]} · {owner} · on {where}"
                            ).props("caption")
                            if repo.description:
                                ui.item_label(repo.description).props("caption lines=1")
        return None

    @ui.page("/repos/{repo_id}")
    async def repo_page(repo_id: str) -> RedirectResponse | None:
        page = await shell(settings, "Repository")
        if not isinstance(page, Page):
            return page
        api = page.api
        try:
            rid = uuid.UUID(repo_id)
        except ValueError:
            no_access("There's no such repository.")
            return None
        repo = await fetch(api.repo(rid))
        if repo is None:
            no_access("You can't see this repository, or it doesn't exist.")
            return None
        manage = repo.my_permission == "manage"
        locations, orgs = await _names(api)

        with ui.column().classes("w-full q-pa-md gap-4").style("max-width: 900px"):
            with ui.row().classes("w-full items-center"):
                icon_button("arrow_back", "All repositories", lambda: ui.navigate.to("/repos"))
                title = ui.label(repo.name).classes("text-h5")
                ui.space()
                if manage:

                    async def delete_repo() -> None:
                        if await confirm(
                            f"Forget {title.text}? Its files are left on the storage location."
                        ) and await attempt(api.delete_repo(rid), "Repository removed"):
                            ui.navigate.to("/repos")

                    ui.button("Delete", icon="delete", on_click=delete_repo).props(
                        "outline color=negative"
                    )

            with section("Settings"):
                if not manage:
                    ui.label("You can see these settings; people who manage it can change them.")
                where = locations.get(repo.location_id, "a storage location")
                ui.label(f"Folder {repo.path} on {where}").classes("text-caption font-mono")
                name = ui.input("Name", value=repo.name).classes("w-full")
                description = ui.textarea("Description", value=repo.description).classes("w-full")
                template = ui.input("Folder layout", value=repo.path_template).classes("w-full")
                ui.label(TEMPLATE_HELP).classes("text-caption")
                dlna = ui.switch("Share on the local network (DLNA)", value=repo.dlna_enabled)
                dlna_note = ui.label("").classes("text-caption")

                def show_dlna(current: Repo) -> None:
                    dlna_note.text = (
                        "On, but the server has DLNA turned off, so it isn't shared yet."
                        if current.dlna_enabled and not current.dlna_active
                        else ""
                    )

                show_dlna(repo)

                async def save() -> None:
                    updated = await fetch(
                        api.update_repo(
                            rid,
                            name=name.value,
                            description=description.value,
                            path_template=template.value,
                            dlna_enabled=dlna.value,
                        )
                    )
                    if updated is not None:
                        title.text = updated.name
                        show_dlna(updated)
                        ui.notify("Saved", type="positive")

                save_button = ui.button("Save", on_click=save).mark("submit")
                if not manage:
                    for element in (name, description, template, dlna, save_button):
                        element.disable()

            if not manage:
                return None

            groups: dict[str, str] = {}
            for org in orgs:
                for group in await fetch(api.groups(org.id)) or []:
                    groups[str(group.id)] = f"{group.name} ({org.name})"

            with section("Sharing"):
                shares_body = ui.column().classes("w-full")

            async def remove(share: Share) -> None:
                if await confirm(f"Stop sharing with {share.label}?", "Stop sharing") and (
                    await attempt(api.remove_share(rid, share.id))
                ):
                    shares.refresh()

            @ui.refreshable
            async def shares() -> None:
                rows = await fetch(api.shares(rid))
                if rows is None:
                    return
                if not rows:
                    ui.label("Not shared with anyone.")
                with ui.list().props("separator").classes("w-full"):
                    for share in rows:
                        with ui.item():
                            with ui.item_section().props("avatar"):
                                ui.icon("group" if share.group_id else "person").props(
                                    'aria-hidden="true"'
                                )
                            with ui.item_section():
                                ui.item_label(share.label)
                                ui.item_label("Group" if share.group_id else "Person").props(
                                    "caption"
                                )
                            with (
                                ui.item_section().props("side"),
                                ui.row().classes("items-center no-wrap"),
                            ):

                                async def change(
                                    event: ValueChangeEventArguments[str], s: Share = share
                                ) -> None:
                                    permission = cast(Permission, event.value)
                                    if permission == s.permission:
                                        return
                                    changed = await fetch(api.update_share(rid, s.id, permission))
                                    if changed is not None:
                                        ui.notify("Saved", type="positive")
                                    shares.refresh()

                                ui.select(
                                    PERMISSIONS, value=share.permission, on_change=change
                                ).props(f'dense aria-label="What {share.label} can do"')
                                icon_button(
                                    "remove_circle",
                                    f"Stop sharing with {share.label}",
                                    lambda s=share: remove(s),
                                    color="negative",
                                )

                with ui.row().classes("w-full items-end"):
                    kind = ui.toggle({"user": "Person", "group": "Group"}, value="user")
                    username = ui.input("Username").classes("flex-grow")
                    group = ui.select(groups, label="Group", with_input=True).classes("flex-grow")
                    username.bind_visibility_from(kind, "value", value="user")
                    group.bind_visibility_from(kind, "value", value="group")
                    permission = ui.select(PERMISSIONS, value="read", label="Access")

                    async def add() -> None:
                        by_group = kind.value == "group"
                        if by_group and not group.value:
                            ui.notify("Choose a group", type="warning")
                            return
                        added = await fetch(
                            api.add_share(
                                rid,
                                username=None if by_group else username.value.strip(),
                                group_id=uuid.UUID(group.value) if by_group else None,
                                permission=permission.value,
                            )
                        )
                        if added is not None:
                            ui.notify(f"Shared with {added.label}", type="positive")
                            shares.refresh()

                    ui.button("Share", icon="share", on_click=add).mark("add-share")

            with shares_body:
                await shares()
        return None
