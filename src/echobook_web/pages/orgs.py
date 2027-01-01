"""Organizations: members and roles, groups and their members, require two-factor sign-in."""

import uuid
from typing import cast

from fastapi.responses import RedirectResponse
from nicegui import ui
from nicegui.events import ValueChangeEventArguments

from ..api import Group, Member, Org, Role, User
from ..config import Settings
from ..shell import Page, attempt, confirm, fetch, icon_button, modal, no_access, section, shell

ROLES: dict[str, str] = {"member": "Member", "admin": "Admin", "owner": "Owner"}


def can_admin(org: Org, me: User) -> bool:
    return me.is_admin or org.my_role in ("owner", "admin")


def is_owner(org: Org, me: User) -> bool:
    return me.is_admin or org.my_role == "owner"


def register(settings: Settings) -> None:
    @ui.page("/orgs")
    async def orgs_page() -> RedirectResponse | None:
        page = await shell(settings, "Organizations")
        if not isinstance(page, Page):
            return page
        api = page.api

        def new_org() -> None:
            with modal() as dialog, ui.card().classes("w-full").style("max-width: 480px"):
                ui.label("New organization").classes("text-h6")
                name = ui.input("Name").classes("w-full")
                slug = ui.input("Short name for links", placeholder="book-club").classes("w-full")

                async def save() -> None:
                    org = await fetch(api.create_org(name.value, slug.value))
                    if org is not None:
                        dialog.close()
                        ui.navigate.to(f"/orgs/{org.id}")

                with ui.row().classes("w-full justify-end"):
                    ui.button("Cancel", on_click=dialog.close).props("flat")
                    ui.button("Create", on_click=save).mark("submit")
            dialog.open()

        with ui.column().classes("w-full q-pa-md gap-4"):
            with ui.row().classes("w-full items-center"):
                ui.label("Organizations").classes("text-h5")
                ui.space()
                if page.me.is_admin:
                    ui.button("New organization", icon="add", on_click=new_org)
            orgs = await fetch(api.orgs())
            if orgs is None:
                return None
            if not orgs:
                ui.label("You aren't in any organization yet.")
            with ui.list().props("bordered separator").classes("w-full"):
                for org in orgs:
                    target = f"/orgs/{org.id}"
                    with ui.item(on_click=lambda t=target: ui.navigate.to(t)).props("clickable"):
                        with ui.item_section().props("avatar"):
                            ui.icon("groups").props('aria-hidden="true"')
                        with ui.item_section():
                            ui.item_label(org.name)
                            role = ROLES.get(org.my_role or "", "Not a member")
                            mfa = " · two-factor required" if org.require_mfa else ""
                            ui.item_label(f"{org.slug} · {role}{mfa}").props("caption")
        return None

    @ui.page("/orgs/{org_id}")
    async def org_page(org_id: str) -> RedirectResponse | None:
        page = await shell(settings, "Organization")
        if not isinstance(page, Page):
            return page
        api, me = page.api, page.me
        try:
            oid = uuid.UUID(org_id)
        except ValueError:
            no_access("There's no such organization.")
            return None
        loaded = await fetch(api.org(oid))
        if loaded is None:
            no_access("You can't see this organization, or it doesn't exist.")
            return None
        state: dict[str, Org] = {"org": loaded}
        admin = can_admin(loaded, me)
        owner = is_owner(loaded, me)

        with ui.column().classes("w-full q-pa-md gap-4").style("max-width: 900px"):
            with ui.row().classes("w-full items-center"):
                icon_button("arrow_back", "All organizations", lambda: ui.navigate.to("/orgs"))
                title = ui.label(loaded.name).classes("text-h5")
                ui.space()
                if owner:

                    async def delete_org() -> None:
                        if await confirm(
                            f"Delete {state['org'].name} with its memberships and groups?"
                        ) and await attempt(api.delete_org(oid), "Organization deleted"):
                            ui.navigate.to("/orgs")

                    ui.button("Delete", icon="delete", on_click=delete_org).props(
                        "outline color=negative"
                    )

            with section("Settings"):
                name = ui.input("Name", value=loaded.name).classes("w-full")
                ui.label(f"Short name: {loaded.slug}").classes("text-caption")
                require_mfa = ui.switch(
                    "Members must use two-factor sign-in", value=loaded.require_mfa
                )
                if not owner:
                    require_mfa.disable()
                    require_mfa.tooltip("Only owners can change this")
                if not admin:
                    name.disable()

                async def save_settings() -> None:
                    updated = await fetch(
                        api.update_org(
                            oid,
                            name=name.value if admin else None,
                            require_mfa=require_mfa.value if owner else None,
                        )
                    )
                    if updated is not None:
                        state["org"] = updated
                        title.text = updated.name
                        ui.notify("Saved", type="positive")

                save = ui.button("Save", on_click=save_settings)
                if not admin:
                    save.disable()

            members_state: dict[str, list[Member]] = {"members": []}

            with section("Members"):
                members_body = ui.column().classes("w-full")

            @ui.refreshable
            async def members() -> None:
                rows = await fetch(api.members(oid))
                if rows is None:
                    return
                members_state["members"] = rows
                with ui.list().props("separator").classes("w-full"):
                    for member in rows:
                        with ui.item():
                            with ui.item_section():
                                ui.item_label(member.display_name or member.username)
                                ui.item_label(member.username).props("caption")
                            with (
                                ui.item_section().props("side"),
                                ui.row().classes("items-center no-wrap"),
                            ):

                                async def change_role(
                                    event: ValueChangeEventArguments[str], m: Member = member
                                ) -> None:
                                    role = cast(Role, event.value)
                                    if role == m.role:
                                        return
                                    changed = await fetch(api.set_role(oid, m.user_id, role))
                                    if changed is not None:
                                        ui.notify(
                                            f"{m.username} is now {ROLES[role].lower()}",
                                            type="positive",
                                        )
                                    members.refresh()

                                role_select = ui.select(
                                    ROLES, value=member.role, on_change=change_role
                                ).props(f'dense aria-label="Role of {member.username}"')
                                if not admin:
                                    role_select.disable()
                                leaving = member.user_id == me.id
                                label = (
                                    "Leave the organization"
                                    if leaving
                                    else f"Remove {member.username}"
                                )

                                async def remove(m: Member = member, leave: bool = leaving) -> None:
                                    question = (
                                        "Leave this organization?"
                                        if leave
                                        else f"Remove {m.username} from the organization?"
                                    )
                                    if await confirm(question, "Remove") and await attempt(
                                        api.remove_member(oid, m.user_id)
                                    ):
                                        if leave and not me.is_admin:
                                            ui.navigate.to("/orgs")
                                        else:
                                            members.refresh()
                                            groups.refresh()

                                button = icon_button(
                                    "person_remove", label, remove, color="negative"
                                )
                                if not (admin or leaving):
                                    button.disable()
                if admin:
                    with ui.row().classes("w-full items-end"):
                        username = ui.input("Username").classes("flex-grow")
                        role = ui.select(ROLES, value="member", label="Role")

                        async def add() -> None:
                            added = await fetch(
                                api.add_member(oid, username.value.strip(), role.value)
                            )
                            if added is not None:
                                ui.notify(f"{added.username} added", type="positive")
                                members.refresh()

                        ui.button("Add member", icon="person_add", on_click=add).mark("add-member")

            with members_body:
                await members()

            with section("Groups"):
                ui.label("Groups make sharing repos with several people easier.").classes(
                    "text-caption"
                )
                groups_body = ui.column().classes("w-full")

            async def rename_group(group: Group) -> None:
                with modal() as dialog, ui.card():
                    new_name = ui.input("Group name", value=group.name)

                    async def save() -> None:
                        if await fetch(api.rename_group(oid, group.id, new_name.value)):
                            dialog.close()
                            groups.refresh()

                    with ui.row().classes("w-full justify-end"):
                        ui.button("Cancel", on_click=dialog.close).props("flat")
                        ui.button("Rename", on_click=save).mark("submit")
                dialog.open()

            async def delete_group(group: Group) -> None:
                if await confirm(f"Delete the group {group.name}?") and await attempt(
                    api.delete_group(oid, group.id), "Group deleted"
                ):
                    groups.refresh()

            @ui.refreshable
            async def groups() -> None:
                rows = await fetch(api.groups(oid))
                if rows is None:
                    return
                if not rows:
                    ui.label("No groups yet.")
                for group in rows:
                    with ui.expansion(f"{group.name} ({group.member_count})", icon="group").classes(
                        "w-full"
                    ):
                        people = await fetch(api.group_members(oid, group.id)) or []
                        with ui.list().classes("w-full"):
                            for person in people:
                                with ui.item():
                                    with ui.item_section():
                                        ui.item_label(person.display_name or person.username)
                                    with ui.item_section().props("side"):

                                        async def take_out(
                                            g: Group = group, u: uuid.UUID = person.user_id
                                        ) -> None:
                                            if await attempt(api.remove_group_member(oid, g.id, u)):
                                                groups.refresh()

                                        button = icon_button(
                                            "remove_circle",
                                            f"Take {person.username} out of {group.name}",
                                            take_out,
                                            color="negative",
                                        )
                                        if not admin:
                                            button.disable()
                        if not admin:
                            continue
                        in_group = {p.user_id for p in people}
                        options = {
                            str(m.user_id): m.display_name or m.username
                            for m in members_state["members"]
                            if m.user_id not in in_group
                        }
                        with ui.row().classes("w-full items-end"):
                            pick = ui.select(options, label="Add a member", with_input=True)
                            pick.classes("flex-grow")

                            async def put_in(g: Group = group, p: ui.select = pick) -> None:
                                if not p.value:
                                    return
                                if await attempt(
                                    api.add_group_member(oid, g.id, uuid.UUID(p.value))
                                ):
                                    groups.refresh()

                            icon_button("person_add", f"Add to {group.name}", put_in)
                            icon_button(
                                "edit", f"Rename {group.name}", lambda g=group: rename_group(g)
                            )
                            icon_button(
                                "delete",
                                f"Delete {group.name}",
                                lambda g=group: delete_group(g),
                                color="negative",
                            )
                if admin:
                    with ui.row().classes("w-full items-end"):
                        group_name = ui.input("New group").classes("flex-grow")

                        async def create() -> None:
                            if await fetch(api.create_group(oid, group_name.value)):
                                groups.refresh()

                        ui.button("Create group", icon="add", on_click=create)

            with groups_body:
                await groups()
        return None
